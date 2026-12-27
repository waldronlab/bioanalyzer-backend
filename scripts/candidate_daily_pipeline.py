#!/usr/bin/env python3
"""Daily list of candidate papers for BugSigDB (data/candidate_papers.csv).

PubMed search → fast abstract screening (one LLM call per new paper) → merge
into the CSV by PMID. Run by .github/workflows/curator-daily-update.yml; needs
no API server, only NCBI and LLM access.

    python scripts/candidate_daily_pipeline.py -o /tmp/c.csv --state-file /tmp/s.json

What a run does:

1. Search PubMed (RECOMMENDED_DISCOVERY_QUERY) for records added or
   MeSH-indexed since the last completed search, less OVERLAP_DAYS. MeSH
   indexing counts because the query also matches on MeSH terms, which can be
   added after the paper itself.
2. Save *every* new hit as pending, then move the search date forward. The
   per-run limits only decide how much of the queue is screened today.
3. Screen the queue: pending papers, then earlier failures, then new hits.
4. Add a row per screened paper, refresh "In BugSigDB" on all rows, and write
   the CSV. Only then are the papers marked done.

Papers that could not be fetched or screened get no row; they are retried on
later runs. The state file, retry limit and atomic writes are the ones of
scripts/curator_daily_pipeline.py (the keys are described there), plus:

  searched_through   date (UTC) of the last completed PubMed search.

The CSV decides what is done: a paper the state file calls done but that has
no row is screened again.

Exit codes: 0 = finished, including nothing new; 1 = the search failed, an
existing file is unusable, or papers were due but none could be screened. The
CSV is never changed when the exit code is 1.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))

from app.services import fast_screen
from app.services.bugsigdb_check import get_bugsigdb_pmids
from app.services.pubmed_queries import RECOMMENDED_DISCOVERY_QUERY
from app.utils.credential_masking import mask_exception_message
from scripts import curator_daily_pipeline as base

IN_BUGSIGDB = "In BugSigDB"
_after = fast_screen.CSV_COLUMNS.index("Signature confidence") + 1
COLUMNS = (
    *fast_screen.CSV_COLUMNS[:_after],
    IN_BUGSIGDB,
    *fast_screen.CSV_COLUMNS[_after:],
)

FIRST_RUN_LOOKBACK_DAYS = 14
# Searched again on every run: records can become searchable a few days after
# their entry date. Papers already done cost nothing.
OVERLAP_DAYS = 7
MAX_PMIDS_PER_RUN = 500


class PipelineError(Exception):
    """The run can't go on; the message is shown as is."""


def read_rows(path: Path) -> dict[str, dict[str, str]]:
    """The existing CSV as {pmid: row}; {} if there is none.

    Raises PipelineError for anything that isn't an intact file in this
    format, so a damaged file is never overwritten with a shorter one.
    """
    if not path.exists():
        return {}
    problem = f"{path} is not a valid candidate-papers CSV, so nothing was changed: "
    rows: dict[str, dict[str, str]] = {}
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh, strict=True)
            if tuple(reader.fieldnames or ()) != COLUMNS:
                raise PipelineError(problem + "unexpected header")
            for row in reader:
                where = f"record ending on line {reader.line_num}"
                if None in row or None in row.values():
                    raise PipelineError(problem + f"wrong number of fields, {where}")
                pmid = row["PMID"]
                if not (pmid.isascii() and pmid.isdigit()) or pmid in rows:
                    raise PipelineError(problem + f"bad or repeated PMID, {where}")
                rows[pmid] = row
    except (csv.Error, UnicodeDecodeError) as exc:
        raise PipelineError(problem + mask_exception_message(exc)) from None
    return rows


def render_rows(rows: dict[str, dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(rows.values())
    return out.getvalue()


def refresh_in_bugsigdb(rows: dict[str, dict[str, str]]) -> None:
    """Set "In BugSigDB" on every row, since papers are curated over time.

    get_bugsigdb_pmids() returns an empty set when the export can't be loaded.
    That means unknown, not "no": every row then keeps what it had.
    """
    known = get_bugsigdb_pmids()
    if not known:
        print(f'WARN BugSigDB export not available; "{IN_BUGSIGDB}" left as it was')
        return
    for pmid, row in rows.items():
        row[IN_BUGSIGDB] = "yes" if int(pmid) in known else "no"


def check_state(path: Path) -> None:
    """The shared helpers read a damaged state file as empty, which here would
    silently drop the pending papers."""
    if path.exists():
        try:
            valid = isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
        except ValueError:
            valid = False
        if not valid:
            raise PipelineError(
                f"{path} is not a valid state file, so nothing was changed. "
                "Restore it from git, or delete it to start over."
            )


def _searched_through(state_path: Path) -> date | None:
    when = base._parse_time(base._read_state(state_path).get("searched_through"))
    return when.date() if when else None


def search_window_query(since: date) -> str:
    """The discovery query, limited to records added to PubMed ([edat]) or
    MeSH-indexed ([mhda]) on or after *since*."""
    window = " OR ".join(
        f'"{since:%Y/%m/%d}"[{field}] : "3000/12/31"[{field}]'
        for field in ("edat", "mhda")
    )
    return f"({RECOMMENDED_DISCOVERY_QUERY}) AND ({window})"


def screen(
    pmids: list[str], *, client: Any, llm: Any, max_minutes: float
) -> list[dict[str, Any]]:
    """Results for the papers finished within *max_minutes* (0 = no limit).

    Calls still running at the limit are cancelled; those papers are in no
    result, so they stay pending.
    """
    results: list[dict[str, Any]] = []

    def on_result(result: dict[str, Any]) -> None:
        results.append(result)
        if result["status"] != fast_screen.STATUS_OK:
            print(f"WARN PMID {result['pmid']}: {result['error']}")

    async def run() -> None:
        # Thinking off, as `BioAnalyzer screen` does by default: same results
        # in the benchmarks at about a fifth of the tokens.
        await asyncio.wait_for(
            fast_screen.screen_pmids(
                pmids,
                client=client,
                llm=llm,
                reasoning_effort="disable",
                on_result=on_result,
            ),
            timeout=max_minutes * 60 if max_minutes > 0 else None,
        )

    try:
        asyncio.run(run())
    except asyncio.TimeoutError:
        print(
            f"--max-runtime-minutes {max_minutes:g} reached: "
            f"{len(pmids) - len(results)} paper(s) left pending for the next run"
        )
    return results


def run(args: argparse.Namespace, *, client: Any = None, llm: Any = None) -> int:
    csv_path, state_path = Path(args.output), Path(args.state_file)
    check_state(state_path)
    rows = read_rows(csv_path)
    done = set(rows)

    client = client or fast_screen.EUtilsClient.from_env()
    today = base._now().date()
    previous = _searched_through(state_path)
    searched_through = previous
    if args.pmids_file:
        text = Path(args.pmids_file).read_text(encoding="utf-8")
        found = fast_screen.select_pmids(text.split())
        print(f"{len(found)} PMID(s) in {args.pmids_file}")
    else:
        if args.lookback_days:
            since = today - timedelta(days=args.lookback_days)
        elif previous:
            since = previous - timedelta(days=OVERLAP_DAYS)
        else:
            since = today - timedelta(days=FIRST_RUN_LOOKBACK_DAYS)
        found = fast_screen.search_all_pmids(client, search_window_query(since))
        print(f"PubMed: {len(found)} matching paper(s) added or indexed since {since}")
        # A manual look-back that starts after the last search leaves a gap,
        # which the next normal run must still cover.
        if previous is None or since <= previous:
            searched_through = today

    # Pending and failed papers first, so none is starved by newer ones.
    queue = base._retry_candidates(
        state_path,
        exclude=done,
        interval_hours=base._RETRY_INTERVAL_HOURS,
        cooldown_days=base._GIVE_UP_COOLDOWN_DAYS,
        limit=base._MAX_RETRIES_PER_RUN,
    )
    lost = sorted(base._load_analyzed_pmids(state_path) - done, key=int)
    if lost:
        print(f"WARN {len(lost)} paper(s) marked done have no row; screening again")
    skip = (
        done
        | set(queue)
        | base._held_back_pmids(
            state_path,
            interval_hours=base._RETRY_INTERVAL_HOURS,
            cooldown_days=base._GIVE_UP_COOLDOWN_DAYS,
        )
    )
    queue += [p for p in dict.fromkeys(lost + found) if p not in skip]

    # Every hit is saved before the search date moves, and before any
    # screening, so a run killed at any point loses no paper.
    base._save_analyzed_pmids(
        state_path,
        done,
        base._load_failed_attempts(state_path),
        base._load_state_map(state_path, "given_up"),
        pending=queue,
        failed_at=base._load_state_map(state_path, "failed_at"),
        invalid=base._load_state_map(state_path, "invalid_pmids"),
    )
    if searched_through != previous:
        state = base._read_state(state_path)
        state["searched_through"] = searched_through.isoformat()
        base._write_state_atomically(state_path, state)

    cap = args.max_pmids_per_run
    todo = queue[:cap] if cap > 0 else queue
    print(f"{len(queue)} paper(s) to screen, {len(todo)} in this run")

    attempted: list[str] = []
    screened: list[dict[str, Any]] = []
    if todo:
        if llm is None:
            llm = fast_screen.default_llm()
        results = screen(
            todo, client=client, llm=llm, max_minutes=args.max_runtime_minutes
        )
        attempted = [r["pmid"] for r in results]
        screened = [r for r in results if r["status"] == fast_screen.STATUS_OK]
        print(json.dumps(fast_screen.summarize(results)))
        if not screened:
            print("ERROR No paper could be screened; the CSV is unchanged.")
            base._record_outcomes(state_path, done, attempted, [])
            return 1

    for result in screened:
        rows[result["pmid"]] = {**fast_screen.csv_row(result), IN_BUGSIGDB: ""}
    if rows:
        refresh_in_bugsigdb(rows)
        base._write_text_atomically(csv_path, render_rows(rows))
        print(f"{csv_path}: {len(screened)} new, {len(rows)} paper(s) in total")
    if attempted:
        base._record_outcomes(state_path, done, attempted, screened)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find candidate papers for BugSigDB and add them to a CSV"
    )
    parser.add_argument("-o", "--output", default="data/candidate_papers.csv")
    parser.add_argument("--state-file", default="data/candidate_papers_state.json")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=0,
        help="Search this many days back; 0 (default) = since the last search, "
        f"or {FIRST_RUN_LOOKBACK_DAYS} days on the first run",
    )
    parser.add_argument(
        "--pmids-file", help="Screen the PMIDs in this file instead of searching"
    )
    parser.add_argument(
        "--max-pmids-per-run",
        type=int,
        default=MAX_PMIDS_PER_RUN,
        help="Screen at most this many papers; the rest stay pending. "
        "0 = no limit (default: %(default)s)",
    )
    parser.add_argument(
        "--max-runtime-minutes",
        type=float,
        default=0,
        help="Stop screening after this long and save what is done; "
        "0 = no limit (default)",
    )
    args = parser.parse_args(argv)
    if min(args.lookback_days, args.max_pmids_per_run, args.max_runtime_minutes) < 0:
        parser.error("limits can't be negative")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except PipelineError as exc:
        print(f"ERROR {exc}")
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {mask_exception_message(exc)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
