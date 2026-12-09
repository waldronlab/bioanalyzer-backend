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
from datetime import datetime, timedelta, timezone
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


# State file (results/analyzed_pmids.json by default). Every key but
# "analyzed_pmids" is optional, so state files from older versions load as-is:
#
#   analyzed_pmids   PMIDs with a row in the output CSV. Only ever added after
#                    the CSV has been written, so an interrupted run can't
#                    mark a paper analyzed whose row was never saved.
#   pending_pmids    PMIDs a run picked up but hasn't recorded an outcome for
#                    yet. Written before any analysis starts; a run that is
#                    killed leaves them here and the next run picks them up,
#                    whether or not PubMed still returns them.
#   failed_attempts  {pmid: failed runs in a row}.
#   failed_at        {pmid: time of the last failure}, for --retry-interval-hours.
#   given_up         {pmid: time it was parked}. After --max-failed-runs
#                    failures a PMID waits --give-up-cooldown-days, then is
#                    tried again (and re-parked if it fails again).
#   invalid_pmids    {pmid: {"reason", "recorded_at"}}: the API rejected the
#                    PMID itself (HTTP 400, e.g. a malformed line in a
#                    --pmids-file). Never retried automatically; retried with
#                    --no-skip-analyzed.
#
# Failed, parked and pending PMIDs are retried from this file, not only when a
# later PubMed search happens to return them again: the discovery search
# covers recent papers, so a paper that failed would otherwise drop out of
# reach once it aged out of the search window.

# Defaults for the retry flags (see main()).
_MAX_FAILED_RUNS = 3
_GIVE_UP_COOLDOWN_DAYS = 30
_RETRY_INTERVAL_HOURS = 0.0  # 0 = retry on every run (daily in the workflow)
_MAX_RETRIES_PER_RUN = 100


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read_state(state_path: Path) -> dict:
    """The whole state file as a dict; {} if missing or unreadable."""
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_state_map(state_path: Path, key: str) -> dict:
    """A dict-valued entry of the state file; {} if absent (old state files)."""
    raw = _read_state(state_path).get(key, {})
    return {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}


def _load_failed_attempts(state_path: Path) -> dict[str, int]:
    """Per-PMID count of runs that failed; {} for old state files."""
    out: dict[str, int] = {}
    for pmid, count in _load_state_map(state_path, "failed_attempts").items():
        try:
            out[pmid] = int(count)
        except (TypeError, ValueError):
            continue
    return out


def _load_pending(state_path: Path) -> list[str]:
    raw = _read_state(state_path).get("pending_pmids", [])
    return [str(p) for p in raw] if isinstance(raw, list) else []


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _in_give_up_cooldown(
    given_up_at: str | None, cooldown_days: float = _GIVE_UP_COOLDOWN_DAYS
) -> bool:
    since = _parse_time(given_up_at)
    if since is None:
        return False
    return (_now() - since) < timedelta(days=cooldown_days)


def _waiting_for_retry_interval(failed_at: str | None, interval_hours: float) -> bool:
    if interval_hours <= 0:
        return False
    since = _parse_time(failed_at)
    if since is None:
        return False
    return (_now() - since) < timedelta(hours=interval_hours)


def _write_text_atomically(path: Path, text: str) -> None:
    """Replace *path* with *text* in one step.

    Written to a temporary file in the same directory and moved over the old
    one, so a crash, kill or full disk mid-write leaves the previous file
    intact instead of a truncated one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _write_state_atomically(state_path: Path, state: dict) -> None:
    """Replace the state file in one step (see _write_text_atomically).

    A truncated state file would load as empty and make the next run
    re-analyze every paper.
    """
    _write_text_atomically(state_path, json.dumps(state, indent=2))


def _save_analyzed_pmids(
    state_path: Path,
    pmids: set[str],
    failed_attempts: dict[str, int] | None = None,
    given_up: dict[str, str] | None = None,
    *,
    pending: list[str] | None = None,
    failed_at: dict[str, str] | None = None,
    invalid: dict[str, dict] | None = None,
) -> None:
    # Start from the existing file so keys this version doesn't know about
    # survive; the keys managed here are rewritten (and dropped when empty).
    state = _read_state(state_path)
    state.update({"analyzed_pmids": sorted(pmids), "updated_at": _now().isoformat()})
    for key, value in (
        ("pending_pmids", sorted(set(pending or []))),
        ("failed_attempts", dict(sorted((failed_attempts or {}).items()))),
        ("failed_at", dict(sorted((failed_at or {}).items()))),
        ("given_up", dict(sorted((given_up or {}).items()))),
        ("invalid_pmids", dict(sorted((invalid or {}).items()))),
    ):
        if value:
            state[key] = value
        else:
            state.pop(key, None)
    _write_state_atomically(state_path, state)


def _retry_candidates(
    state_path: Path,
    *,
    exclude: set[str],
    interval_hours: float,
    cooldown_days: float,
    limit: int,
) -> list[str]:
    """PMIDs from the state file due for another attempt, oldest first.

    Pending PMIDs (an earlier run was interrupted) always come first, then
    failed PMIDs past --retry-interval-hours, then parked PMIDs past the
    cooldown. Up to *limit* failed/parked PMIDs are taken per run.
    """
    pending = [p for p in _load_pending(state_path) if p not in exclude]
    failed_at = _load_state_map(state_path, "failed_at")
    failed = [
        p
        for p in _load_failed_attempts(state_path)
        if p not in exclude
        and not _waiting_for_retry_interval(failed_at.get(p), interval_hours)
    ]
    given_up = _load_state_map(state_path, "given_up")
    parked = [
        p
        for p, since in given_up.items()
        if p not in exclude and not _in_give_up_cooldown(since, cooldown_days)
    ]
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    failed.sort(key=lambda p: _parse_time(failed_at.get(p)) or epoch)
    parked.sort(key=lambda p: _parse_time(given_up.get(p)) or epoch)
    queued: list[str] = []
    for pmid in pending + (failed + parked)[: max(0, limit)]:
        if pmid not in queued:
            queued.append(pmid)
    return queued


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


def _analyze_pmids(
    pmids: list[str],
    api_base: str,
    timeout: int,
    failures: dict[str, str] | None = None,
    deadline: float | None = None,
) -> list[dict]:
    """Results for the PMIDs the API analysed; *failures* gets {pmid: reason} for the rest.

    With *deadline* (a time.monotonic() value), no new PMID is started after
    it; PMIDs not started appear in neither the results nor *failures*.
    """
    results: list[dict] = []
    failures = {} if failures is None else failures
    for pmid in pmids:
        if deadline is not None and time.monotonic() >= deadline:
            break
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
                failures[pmid] = f"HTTP {resp.status_code}"
                print(f"WARN PMID {pmid}: {resp.status_code} {resp.text[:120]}")
        except requests.RequestException as exc:
            failures[pmid] = type(exc).__name__
            print(f"ERROR PMID {pmid}: {mask_exception_message(exc)}")
    return results


def _record_outcomes(
    state_path: Path,
    analyzed: set[str],
    new_pmids: list[str],
    analyzed_results: list[dict],
    failures: dict[str, str] | None = None,
    *,
    max_failed_runs: int = _MAX_FAILED_RUNS,
    cooldown_days: float = _GIVE_UP_COOLDOWN_DAYS,
) -> None:
    """Update the state file after a run (call only once the CSV is written).

    Records only PMIDs the API returned a result for. Marking every requested
    PMID meant a transient failure (429, 5xx, timeout) was written to the
    state file and that paper was skipped on every later run. PMIDs dropped by
    --high-confidence-only were analysed, so they count. A PMID failing on
    *max_failed_runs* separate runs is parked in "given_up" (not analyzed) and
    retried after *cooldown_days*; failing again re-parks it. An HTTP 400 is
    the API rejecting the PMID itself, which retrying can't fix: it goes to
    "invalid_pmids" instead.
    """
    failures = failures or {}
    succeeded = {str(r.get("pmid")) for r in analyzed_results if r.get("pmid")}
    failed_attempts = _load_failed_attempts(state_path)
    failed_at = _load_state_map(state_path, "failed_at")
    given_up = _load_state_map(state_path, "given_up")
    invalid = _load_state_map(state_path, "invalid_pmids")
    pending = [p for p in _load_pending(state_path) if p not in set(new_pmids)]
    now = _now().isoformat()
    retry, parked, rejected = [], [], []
    for pmid in new_pmids:
        if pmid in succeeded:
            for record in (failed_attempts, failed_at, given_up, invalid):
                record.pop(pmid, None)
            analyzed.add(pmid)
            continue
        if failures.get(pmid) == "HTTP 400":
            for record in (failed_attempts, failed_at, given_up):
                record.pop(pmid, None)
            invalid[pmid] = {"reason": "HTTP 400", "recorded_at": now}
            rejected.append(pmid)
            continue
        invalid.pop(pmid, None)
        failed_at[pmid] = now
        if pmid in given_up:
            # Post-cooldown attempt failed too: park it for another cooldown.
            given_up[pmid] = now
            parked.append(pmid)
            continue
        failed_attempts[pmid] = failed_attempts.get(pmid, 0) + 1
        if failed_attempts[pmid] >= max_failed_runs:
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
            f"{cooldown_days:g} days: " + ", ".join(parked)
        )
    if rejected:
        print(
            f"{len(rejected)} PMID(s) rejected by the API as invalid (HTTP 400); "
            "not retried: " + ", ".join(rejected)
        )
    _save_analyzed_pmids(
        state_path,
        analyzed,
        failed_attempts,
        given_up,
        pending=pending,
        failed_at=failed_at,
        invalid=invalid,
    )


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
    retry = parser.add_argument_group(
        "retrying failed PMIDs",
        "Failed, parked and interrupted PMIDs are kept in --state-file and "
        "retried from there even when PubMed no longer returns them.",
    )
    retry.add_argument(
        "--retry-failed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also analyze due PMIDs from the state file's retry queue (default: on)",
    )
    retry.add_argument(
        "--retry-interval-hours",
        type=float,
        default=_RETRY_INTERVAL_HOURS,
        help="Wait at least this long after a failure before retrying "
        "(default: 0, i.e. the next run)",
    )
    retry.add_argument(
        "--max-failed-runs",
        type=int,
        default=_MAX_FAILED_RUNS,
        help="Failed runs before a PMID is parked (default: %(default)s)",
    )
    retry.add_argument(
        "--give-up-cooldown-days",
        type=float,
        default=_GIVE_UP_COOLDOWN_DAYS,
        help="How long a parked PMID waits before its next attempt "
        "(default: %(default)s)",
    )
    retry.add_argument(
        "--max-retries-per-run",
        type=int,
        default=_MAX_RETRIES_PER_RUN,
        help="Most failed/parked PMIDs retried per run, oldest first; interrupted "
        "(pending) PMIDs are always retried (default: %(default)s)",
    )
    limits = parser.add_argument_group(
        "bounding a run",
        "PMIDs left over by these limits stay in pending_pmids and are analysed "
        "first on the next run.",
    )
    limits.add_argument(
        "--max-pmids-per-run",
        type=int,
        default=0,
        help="Analyse at most this many PMIDs (new, pending and retried "
        "together); 0 = no limit (default)",
    )
    limits.add_argument(
        "--max-runtime-minutes",
        type=float,
        default=0,
        help="Start no new PMID after this many minutes, then write the CSV and "
        "state as usual; 0 = no limit (default)",
    )
    args = parser.parse_args()
    if args.max_failed_runs < 1:
        parser.error("--max-failed-runs must be at least 1")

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
    if args.skip_analyzed:
        # Parked PMIDs wait out their cooldown, failed ones their retry
        # interval, and PMIDs the API rejected as invalid aren't retried;
        # --no-skip-analyzed asks for everything to be reprocessed.
        failed_at = _load_state_map(state_path, "failed_at")
        held_back = (
            {
                p
                for p, since in _load_state_map(state_path, "given_up").items()
                if _in_give_up_cooldown(since, args.give_up_cooldown_days)
            }
            | {
                p
                for p in _load_failed_attempts(state_path)
                if _waiting_for_retry_interval(
                    failed_at.get(p), args.retry_interval_hours
                )
            }
            | set(_load_state_map(state_path, "invalid_pmids"))
        )
    else:
        held_back = set()
    new_pmids: list[str] = []
    for p in pmids:
        if p not in analyzed and p not in held_back and p not in new_pmids:
            new_pmids.append(p)
    if args.retry_failed:
        queued = _retry_candidates(
            state_path,
            exclude=analyzed | set(new_pmids),
            interval_hours=args.retry_interval_hours,
            cooldown_days=args.give_up_cooldown_days,
            limit=args.max_retries_per_run,
        )
        if queued:
            print(
                f"Retrying {len(queued)} PMID(s) from {state_path} "
                "(failed or interrupted earlier)"
            )
            new_pmids.extend(queued)
    if not new_pmids:
        print("No new PMIDs to analyze.")
        return 0

    # Record the work before doing it: if this run is killed, the next run
    # finds these PMIDs in pending_pmids instead of losing any that PubMed
    # stops returning. Successes are only marked analyzed after the CSV is
    # written (_record_outcomes below).
    _save_analyzed_pmids(
        state_path,
        _load_analyzed_pmids(state_path),
        _load_failed_attempts(state_path),
        _load_state_map(state_path, "given_up"),
        pending=_load_pending(state_path) + new_pmids,
        failed_at=_load_state_map(state_path, "failed_at"),
        invalid=_load_state_map(state_path, "invalid_pmids"),
    )

    failures: dict[str, str] = {}
    to_process = (
        new_pmids[: args.max_pmids_per_run]
        if args.max_pmids_per_run > 0
        else list(new_pmids)
    )
    if len(to_process) < len(new_pmids):
        print(
            f"--max-pmids-per-run {args.max_pmids_per_run}: "
            f"{len(new_pmids) - len(to_process)} PMID(s) left pending for later runs"
        )
    # Only PMIDs that were actually attempted get an outcome; the rest stay
    # pending. Filled in after the analysis loop.
    attempted: list[str] = []

    def record(analyzed_results: list[dict]) -> None:
        # Union with the file: under --no-skip-analyzed `analyzed` starts
        # empty, and saving just this run's PMIDs dropped every earlier one
        # from the file, so the next normal run re-analyzed them all.
        _record_outcomes(
            state_path,
            analyzed | _load_analyzed_pmids(state_path),
            attempted,
            analyzed_results,
            failures,
            max_failed_runs=args.max_failed_runs,
            cooldown_days=args.give_up_cooldown_days,
        )

    print(f"Analyzing {len(to_process)} PMID(s) via {api_base}...")
    deadline = (
        time.monotonic() + args.max_runtime_minutes * 60
        if args.max_runtime_minutes > 0
        else None
    )
    results = _analyze_pmids(to_process, api_base, args.timeout, failures, deadline)
    analyzed_results = list(results)
    succeeded = {str(r.get("pmid")) for r in results if r.get("pmid")}
    attempted.extend(p for p in to_process if p in succeeded or p in failures)
    if len(attempted) < len(to_process):
        print(
            f"--max-runtime-minutes {args.max_runtime_minutes:g} reached: "
            f"{len(to_process) - len(attempted)} PMID(s) left pending for the next run"
        )
    if not results:
        print("No analysis results.")
        # Still count the failures toward the retry cap; exit 1 as before.
        record(analyzed_results)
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
            # They were analysed (just filtered out): record them, or every
            # later run pays to analyse them again.
            record(analyzed_results)
            return 1

    csv_text = render_results(results, "curator_desk_csv")
    out_path = Path(args.output)
    total = len(results)
    if args.merge and out_path.exists():
        csv_text, total = _merge_predictions(
            out_path.read_text(encoding="utf-8"), csv_text
        )
    # Atomic, like the state file: the workflow commits these files even after
    # a failed or timed-out run, so a half-written CSV must never be left in
    # place (curator-desk publishes whatever is on main).
    _write_text_atomically(out_path, csv_text)
    print(f"Wrote {len(results)} new row(s) to {out_path} ({total} total)")

    record(analyzed_results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
