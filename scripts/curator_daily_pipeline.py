#!/usr/bin/env python3
"""
Curator Desk daily pipeline (spec §4.3, §7.1, long-term vision).

PubMed discovery search → BioAnalyzer batch analysis → curator_desk_csv export.

Usage:
  python scripts/curator_daily_pipeline.py --max-results 50 -o results/curator_predictions.csv
  python scripts/curator_daily_pipeline.py --pmids-file existing_pmids.txt -o out.csv

Requires BioAnalyzer API (BioAnalyzer start) or set BIOANALYZER_API_URL.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))

from app.services.pubmed_queries import RECOMMENDED_DISCOVERY_QUERY, SEARCH_PRESETS
from app.services.data_retrieval import PubMedRetriever
from scripts.cli_rendering import render_results
from scripts.api_url import api_versioned_base
from app.utils.credential_masking import mask_exception_message


def _load_analyzed_pmids(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return set(str(p) for p in data.get("analyzed_pmids", []))
    except (json.JSONDecodeError, OSError):
        return set()


# A PMID that fails on this many separate runs is parked in "given_up" for
# _GIVE_UP_COOLDOWN_DAYS instead of being retried daily, so a paper the API
# cannot analyse isn't paid for every day. It is never recorded as analyzed:
# after the cooldown it gets another attempt, so no paper is skipped for
# good. (A failure can't be judged permanent from one response: an NCBI
# outage also surfaces as the API's 404.)
_MAX_FAILED_RUNS = 3
_GIVE_UP_COOLDOWN_DAYS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _load_state_map(state_path: Path, key: str) -> dict:
    """A dict-valued entry of the state file; {} if absent (old state files)."""
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8")).get(key, {})
        return {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (json.JSONDecodeError, OSError, AttributeError):
        return {}


def _load_failed_attempts(state_path: Path) -> dict[str, int]:
    """Per-PMID count of runs that failed; {} for old state files."""
    out: dict[str, int] = {}
    for pmid, count in _load_state_map(state_path, "failed_attempts").items():
        try:
            out[pmid] = int(count)
        except (TypeError, ValueError):
            continue
    return out


def _in_give_up_cooldown(given_up_at: str | None) -> bool:
    if not given_up_at:
        return False
    try:
        since = datetime.fromisoformat(given_up_at)
    except (TypeError, ValueError):
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return (_now() - since).days < _GIVE_UP_COOLDOWN_DAYS


def _save_analyzed_pmids(
    state_path: Path,
    pmids: set[str],
    failed_attempts: dict[str, int] | None = None,
    given_up: dict[str, str] | None = None,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state: dict = {
        "analyzed_pmids": sorted(pmids),
        "updated_at": _now().isoformat(),
    }
    if failed_attempts:
        state["failed_attempts"] = dict(sorted(failed_attempts.items()))
    if given_up:
        state["given_up"] = dict(sorted(given_up.items()))
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _merge_predictions(existing_csv: str, new_csv: str) -> tuple[str, int]:
    """Union of two curator-desk CSVs keyed by PMID; *new_csv* rows win.

    Runs skip PMIDs they've already analyzed, so each run's output holds only
    new papers - writing it over the file would drop every earlier paper.
    Columns follow *new_csv* (the current CSV contract); older rows missing a
    column get it blank. Returns (merged CSV text, total row count).
    """
    new_reader = csv.DictReader(io.StringIO(new_csv))
    columns = list(new_reader.fieldnames or [])
    new_rows = list(new_reader)
    new_pmids = {row.get("PMID") for row in new_rows}
    kept = [
        row
        for row in csv.DictReader(io.StringIO(existing_csv))
        if row.get("PMID") not in new_pmids
    ]
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore", restval="")
    writer.writeheader()
    writer.writerows(kept + new_rows)
    return out.getvalue(), len(kept) + len(new_rows)


def _search_pmids(preset: str, query: str | None, max_results: int) -> list[str]:
    term = (
        query.strip()
        if query
        else SEARCH_PRESETS.get(preset, RECOMMENDED_DISCOVERY_QUERY)
    )
    retriever = PubMedRetriever()
    return retriever.search(term, max_results=max_results)


def _high_confidence_ready(result: dict, min_mapping_conf: float) -> bool:
    """Papers ready for near-direct BugSigDB import (long-term zero-effort curation)."""
    fields = result.get("fields") or {}
    required = (
        "host_species",
        "body_site",
        "condition",
        "sequencing_type",
        "sample_size",
    )
    for key in required:
        field = fields.get(key) or {}
        if field.get("status") != "PRESENT":
            return False
        if key in ("host_species", "body_site", "condition"):
            try:
                if float(field.get("mapping_confidence", 0) or 0) < min_mapping_conf:
                    return False
            except (TypeError, ValueError):
                return False
    return bool(result.get("has_differential_abundance"))


def _auth_headers() -> dict[str, str]:
    """X-API-Key from BIOANALYZER_API_KEY, if set (needed when the server requires keys)."""
    api_key = os.getenv("BIOANALYZER_API_KEY")
    return {"X-API-Key": api_key} if api_key else {}


# HTTP 429 from the API's own rate limiter (default 60 req/min) is transient:
# retry a few times instead of dropping the PMID for this run.
_MAX_429_RETRIES = 3
_DEFAULT_429_WAIT_S = 10.0


def _retry_after_seconds(resp, attempt: int) -> float:
    try:
        return max(0.0, min(float(resp.headers.get("Retry-After", "")), 120.0))
    except (TypeError, ValueError, AttributeError):
        return _DEFAULT_429_WAIT_S * attempt


def _analyze_pmids(pmids: list[str], api_base: str, timeout: int) -> list[dict]:
    results: list[dict] = []
    for pmid in pmids:
        url = f"{api_base.rstrip('/')}/analyze/{pmid}"
        try:
            for attempt in range(1, _MAX_429_RETRIES + 2):
                resp = requests.get(url, timeout=timeout, headers=_auth_headers())
                if resp.status_code == 429 and attempt <= _MAX_429_RETRIES:
                    wait = _retry_after_seconds(resp, attempt)
                    print(
                        f"WARN PMID {pmid}: rate limited (429); retrying in {wait:.0f}s"
                    )
                    time.sleep(wait)
                    continue
                break
            if resp.status_code == 200:
                results.append(resp.json())
            else:
                print(f"WARN PMID {pmid}: {resp.status_code} {resp.text[:120]}")
        except requests.RequestException as exc:
            print(f"ERROR PMID {pmid}: {mask_exception_message(exc)}")
    return results


def _record_outcomes(
    state_path: Path,
    analyzed: set[str],
    new_pmids: list[str],
    analyzed_results: list[dict],
) -> None:
    """Update the state file after a run.

    Records only PMIDs the API returned a result for. Marking every requested
    PMID meant a transient failure (429, 5xx, timeout) was written to the
    state file and that paper was skipped on every later run. PMIDs dropped by
    --high-confidence-only were analysed, so they count. A PMID failing on
    _MAX_FAILED_RUNS separate runs is parked in "given_up" (not analyzed) and
    retried after _GIVE_UP_COOLDOWN_DAYS; failing again re-parks it.
    """
    succeeded = {str(r.get("pmid")) for r in analyzed_results if r.get("pmid")}
    failed_attempts = _load_failed_attempts(state_path)
    given_up = _load_state_map(state_path, "given_up")
    now = _now().isoformat()
    retry, parked = [], []
    for pmid in new_pmids:
        if pmid in succeeded:
            failed_attempts.pop(pmid, None)
            given_up.pop(pmid, None)
            analyzed.add(pmid)
            continue
        if pmid in given_up:
            # Post-cooldown attempt failed too: park it for another cooldown.
            given_up[pmid] = now
            parked.append(pmid)
            continue
        failed_attempts[pmid] = failed_attempts.get(pmid, 0) + 1
        if failed_attempts[pmid] >= _MAX_FAILED_RUNS:
            failed_attempts.pop(pmid)
            given_up[pmid] = now
            parked.append(pmid)
        else:
            retry.append(pmid)
    if retry:
        print(
            f"{len(retry)} PMID(s) failed and will be retried next run: "
            + ", ".join(retry[:20])
            + (" ..." if len(retry) > 20 else "")
        )
    if parked:
        print(
            f"{len(parked)} PMID(s) keep failing; next retry in "
            f"{_GIVE_UP_COOLDOWN_DAYS} days: " + ", ".join(parked)
        )
    _save_analyzed_pmids(state_path, analyzed, failed_attempts, given_up)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Curator Desk daily BioAnalyzer pipeline"
    )
    parser.add_argument(
        "--preset", choices=["discovery", "broad", "precision"], default="discovery"
    )
    parser.add_argument("--query", help="Override PubMed query")
    parser.add_argument("--max-results", type=int, default=50)
    parser.add_argument(
        "--pmids-file", help="Analyze PMIDs from file instead of searching"
    )
    parser.add_argument("-o", "--output", default="results/curator_predictions.csv")
    parser.add_argument("--state-file", default="results/analyzed_pmids.json")
    parser.add_argument(
        "--skip-analyzed", action=argparse.BooleanOptionalAction, default=True
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="BioAnalyzer API base (default: BIOANALYZER_API_URL or localhost)",
    )
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--high-confidence-only",
        action="store_true",
        help="Keep only rows with all 5 fields PRESENT, ontology mapping >= threshold, and DA detected",
    )
    parser.add_argument("--min-mapping-confidence", type=float, default=0.9)
    parser.add_argument(
        "--merge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Add new rows to an existing output CSV (by PMID) instead of replacing it",
    )
    args = parser.parse_args()

    import os

    # Root URL or /api/v1 base are both accepted (see scripts/api_url.py).
    api_base = api_versioned_base(args.api_url or os.getenv("BIOANALYZER_API_URL"))

    if args.pmids_file:
        pmids = [
            line.strip()
            for line in Path(args.pmids_file).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    else:
        print(f"Searching PubMed (preset={args.preset}, max={args.max_results})...")
        pmids = _search_pmids(args.preset, args.query, args.max_results)
        print(f"Found {len(pmids)} PMID(s)")

    state_path = Path(args.state_file)
    analyzed = _load_analyzed_pmids(state_path) if args.skip_analyzed else set()
    # PMIDs parked after repeated failures wait out their cooldown, unless
    # --no-skip-analyzed asks for everything to be reprocessed.
    cooling = (
        {
            p
            for p, since in _load_state_map(state_path, "given_up").items()
            if _in_give_up_cooldown(since)
        }
        if args.skip_analyzed
        else set()
    )
    new_pmids = [p for p in pmids if p not in analyzed and p not in cooling]
    if not new_pmids:
        print("No new PMIDs to analyze.")
        return 0

    print(f"Analyzing {len(new_pmids)} PMID(s) via {api_base}...")
    results = _analyze_pmids(new_pmids, api_base, args.timeout)
    analyzed_results = list(results)
    if not results:
        print("No analysis results.")
        # Still count the failures toward the retry cap; exit 1 as before.
        _record_outcomes(state_path, analyzed, new_pmids, analyzed_results)
        return 1

    if args.high_confidence_only:
        before = len(results)
        results = [
            r for r in results if _high_confidence_ready(r, args.min_mapping_confidence)
        ]
        print(
            f"High-confidence filter: {len(results)}/{before} rows "
            f"(mapping_confidence >= {args.min_mapping_confidence})"
        )
        if not results:
            print("No rows passed high-confidence filter.")
            return 1

    csv_text = render_results(results, "curator_desk_csv")
    out_path = Path(args.output)
    total = len(results)
    if args.merge and out_path.exists():
        csv_text, total = _merge_predictions(
            out_path.read_text(encoding="utf-8"), csv_text
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(csv_text, encoding="utf-8")
    print(f"Wrote {len(results)} new row(s) to {out_path} ({total} total)")

    _record_outcomes(state_path, analyzed, new_pmids, analyzed_results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
