"""scripts/curator_daily_pipeline.py keeps earlier papers across daily runs.

Each run skips PMIDs it has already analyzed, so its own results hold only new
papers. Writing those over the output CSV used to drop every earlier paper.
"""

import csv
import io
import json
import sys

import pytest

from scripts import curator_daily_pipeline as pipeline

HEADER = "PMID,Title,Condition\r\n"


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def test_merge_keeps_old_rows_and_new_rows_win():
    existing = HEADER + "1,Old one,IBD\r\n2,Old two,CRC\r\n"
    new = HEADER + "2,New two,obesity\r\n3,New three,T2D\r\n"
    merged, total = pipeline._merge_predictions(existing, new)
    assert total == 3
    assert [(r["PMID"], r["Title"]) for r in _rows(merged)] == [
        ("1", "Old one"),
        ("2", "New two"),
        ("3", "New three"),
    ]


def test_merge_uses_new_columns_and_blanks_missing_ones():
    existing = "PMID,Title\r\n1,Old one\r\n"
    new = HEADER + "2,New two,obesity\r\n"
    merged, _ = pipeline._merge_predictions(existing, new)
    rows = _rows(merged)
    assert list(rows[0].keys()) == ["PMID", "Title", "Condition"]
    assert rows[0]["Condition"] == ""


def test_merge_into_empty_existing_file():
    merged, total = pipeline._merge_predictions("", HEADER + "1,One,IBD\r\n")
    assert total == 1
    assert _rows(merged)[0]["PMID"] == "1"


# --------------------------------------------------------------------------- #
# Two daily runs end to end (API and rendering stubbed)
# --------------------------------------------------------------------------- #


class _Resp:
    def __init__(self, pmid):
        self.status_code = 200
        self._pmid = pmid

    def json(self):
        return {"pmid": self._pmid, "title": f"Paper {self._pmid}"}


@pytest.fixture
def stubbed(monkeypatch):
    requested = []

    def fake_get(url, timeout=None, headers=None):
        pmid = url.rstrip("/").rsplit("/", 1)[-1]
        requested.append(pmid)
        return _Resp(pmid)

    def fake_render(results, fmt):
        assert fmt == "curator_desk_csv"
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["PMID", "Title"])
        for r in results:
            w.writerow([r["pmid"], r["title"]])
        return out.getvalue()

    monkeypatch.setattr(pipeline.requests, "get", fake_get)
    monkeypatch.setattr(pipeline, "render_results", fake_render)
    return requested


def _run(monkeypatch, tmp_path, pmids, *extra):
    pmids_file = tmp_path / "pmids.txt"
    pmids_file.write_text("\n".join(pmids), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "curator_daily_pipeline.py",
            "--pmids-file",
            str(pmids_file),
            "-o",
            str(tmp_path / "data" / "curator_predictions.csv"),
            "--state-file",
            str(tmp_path / "data" / "curator_analyzed_pmids.json"),
            *extra,
        ],
    )
    return pipeline.main()


def test_second_run_adds_new_papers_and_keeps_earlier_ones(
    monkeypatch, tmp_path, stubbed
):
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert _run(monkeypatch, tmp_path, ["2", "3"]) == 0

    assert stubbed == ["1", "2", "3"]  # PMID 2 wasn't paid for twice
    out = (tmp_path / "data" / "curator_predictions.csv").read_text(encoding="utf-8")
    assert [r["PMID"] for r in _rows(out)] == ["1", "2", "3"]
    state = json.loads(
        (tmp_path / "data" / "curator_analyzed_pmids.json").read_text("utf-8")
    )
    assert state["analyzed_pmids"] == ["1", "2", "3"]


def test_no_merge_restores_overwrite(monkeypatch, tmp_path, stubbed):
    _run(monkeypatch, tmp_path, ["1", "2"])
    _run(monkeypatch, tmp_path, ["3"], "--no-merge")
    out = (tmp_path / "data" / "curator_predictions.csv").read_text(encoding="utf-8")
    assert [r["PMID"] for r in _rows(out)] == ["3"]


def test_run_with_nothing_new_leaves_files_alone(monkeypatch, tmp_path, stubbed):
    _run(monkeypatch, tmp_path, ["1"])
    csv_path = tmp_path / "data" / "curator_predictions.csv"
    before = csv_path.read_text(encoding="utf-8")
    assert _run(monkeypatch, tmp_path, ["1"]) == 0
    assert csv_path.read_text(encoding="utf-8") == before


# --------------------------------------------------------------------------- #
# Failed PMIDs are retried on the next run, not recorded as analyzed
# --------------------------------------------------------------------------- #


class _ErrResp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = "error"


@pytest.fixture
def flaky(monkeypatch):
    """API stub: PMIDs in `failing` return the given status; others succeed."""
    state = {"failing": {}, "requested": [], "sleeps": []}

    def fake_get(url, timeout=None, headers=None):
        pmid = url.rstrip("/").rsplit("/", 1)[-1]
        state["requested"].append(pmid)
        if pmid in state["failing"]:
            return _ErrResp(*state["failing"][pmid])
        return _Resp(pmid)

    def fake_render(results, fmt):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["PMID", "Title"])
        for r in results:
            w.writerow([r["pmid"], r["title"]])
        return out.getvalue()

    monkeypatch.setattr(pipeline.requests, "get", fake_get)
    monkeypatch.setattr(pipeline, "render_results", fake_render)
    monkeypatch.setattr(pipeline.time, "sleep", state["sleeps"].append)
    return state


def _state(tmp_path):
    return json.loads(
        (tmp_path / "data" / "curator_analyzed_pmids.json").read_text("utf-8")
    )["analyzed_pmids"]


def test_failed_pmid_is_not_marked_analyzed_and_is_retried(
    monkeypatch, tmp_path, flaky
):
    flaky["failing"] = {"2": (500,)}
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert _state(tmp_path) == ["1"]

    # Next day the API is healthy: PMID 2 is retried, PMID 1 is not re-paid.
    flaky["failing"] = {}
    flaky["requested"].clear()
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert flaky["requested"] == ["2"]
    assert _state(tmp_path) == ["1", "2"]
    out = (tmp_path / "data" / "curator_predictions.csv").read_text(encoding="utf-8")
    assert [r["PMID"] for r in _rows(out)] == ["1", "2"]


def test_rate_limited_pmid_is_retried_within_the_run(monkeypatch, tmp_path, flaky):
    calls = {"n": 0}
    real_get = pipeline.requests.get

    def get_429_once(url, timeout=None, headers=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ErrResp(429, {"Retry-After": "7"})
        return real_get(url, timeout=timeout, headers=headers)

    monkeypatch.setattr(pipeline.requests, "get", get_429_once)
    assert _run(monkeypatch, tmp_path, ["1"]) == 0
    assert flaky["sleeps"] == [7.0]
    assert _state(tmp_path) == ["1"]


def test_persistent_429_gives_up_and_leaves_pmid_for_next_run(
    monkeypatch, tmp_path, flaky
):
    flaky["failing"] = {"2": (429,)}
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert len(flaky["sleeps"]) == pipeline._MAX_429_RETRIES
    assert _state(tmp_path) == ["1"]


def test_repeatedly_failing_pmid_is_parked_not_dropped(monkeypatch, tmp_path, flaky):
    """After _MAX_FAILED_RUNS failed runs a PMID waits out a cooldown instead
    of being retried daily, but it is never recorded as analyzed: once the
    cooldown passes it is attempted again, so no paper is skipped for good."""
    from datetime import datetime, timedelta, timezone

    clock = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    monkeypatch.setattr(pipeline, "_now", lambda: clock["now"])

    flaky["failing"] = {"2": (404,)}
    for run in range(1, pipeline._MAX_FAILED_RUNS + 1):
        flaky["requested"].clear()
        # Run 1 analyses PMID 1 too (exit 0); later runs have only the
        # failing PMID left, so nothing is analysed and the run exits 1.
        expected_exit = 0 if run == 1 else 1
        assert _run(monkeypatch, tmp_path, ["1", "2"]) == expected_exit
        assert "2" in flaky["requested"], f"run {run} should still retry PMID 2"
        clock["now"] += timedelta(days=1)

    state_file = tmp_path / "data" / "curator_analyzed_pmids.json"
    state = json.loads(state_file.read_text())
    assert state["analyzed_pmids"] == ["1"]  # never marked analyzed
    assert "2" in state["given_up"]

    # Inside the cooldown: not requested.
    flaky["requested"].clear()
    _run(monkeypatch, tmp_path, ["1", "2"])
    assert flaky["requested"] == []

    # After the cooldown, and the paper is now analysable: it gets in.
    clock["now"] += timedelta(days=pipeline._GIVE_UP_COOLDOWN_DAYS)
    flaky["failing"] = {}
    flaky["requested"].clear()
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert flaky["requested"] == ["2"]
    state = json.loads(state_file.read_text())
    assert state["analyzed_pmids"] == ["1", "2"]
    assert "given_up" not in state


def test_no_skip_analyzed_ignores_the_cooldown(monkeypatch, tmp_path, flaky):
    state_file = tmp_path / "data" / "curator_analyzed_pmids.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        json.dumps(
            {
                "analyzed_pmids": [],
                "given_up": {"2": datetime_now_iso()},
            }
        ),
        encoding="utf-8",
    )
    _run(monkeypatch, tmp_path, ["2"], "--no-skip-analyzed")
    assert flaky["requested"] == ["2"]


def datetime_now_iso():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def test_failure_count_resets_on_success_and_old_state_files_load(
    monkeypatch, tmp_path, flaky
):
    state_file = tmp_path / "data" / "curator_analyzed_pmids.json"
    state_file.parent.mkdir(parents=True)
    # A state file written before failed_attempts existed.
    state_file.write_text(json.dumps({"analyzed_pmids": ["1"]}), encoding="utf-8")

    flaky["failing"] = {"2": (500,)}
    # PMID 1 is already analysed and PMID 2 fails: nothing new, exit 1.
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 1
    assert json.loads(state_file.read_text())["failed_attempts"] == {"2": 1}

    flaky["failing"] = {}
    assert _run(monkeypatch, tmp_path, ["2"]) == 0
    state = json.loads(state_file.read_text())
    assert state["analyzed_pmids"] == ["1", "2"]
    assert "failed_attempts" not in state


# --------------------------------------------------------------------------- #
# Recovery from the state file, not only from the PubMed search (2026-12)
# --------------------------------------------------------------------------- #
#
# The daily search covers recent papers. A PMID that failed was retried only
# if a later search returned it again, so once it aged out of the search
# window it was never analysed and never reported.

from datetime import datetime, timedelta, timezone


def _search_run(monkeypatch, tmp_path, search_results, *extra):
    """One run in search mode (the workflow's mode), PubMed stubbed."""
    monkeypatch.setattr(pipeline, "_search_pmids", lambda *a: list(search_results))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "curator_daily_pipeline.py",
            "-o",
            str(tmp_path / "data" / "curator_predictions.csv"),
            "--state-file",
            str(tmp_path / "data" / "curator_analyzed_pmids.json"),
            *extra,
        ],
    )
    return pipeline.main()


def _full_state(tmp_path):
    return json.loads(
        (tmp_path / "data" / "curator_analyzed_pmids.json").read_text("utf-8")
    )


def _csv_pmids(tmp_path):
    out = (tmp_path / "data" / "curator_predictions.csv").read_text(encoding="utf-8")
    return [r["PMID"] for r in _rows(out)]


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(pipeline, "_now", lambda: state["now"])
    return state


def test_failed_pmid_is_retried_after_it_leaves_the_search(
    monkeypatch, tmp_path, flaky, clock
):
    flaky["failing"] = {"2": (503,)}
    assert _search_run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert _full_state(tmp_path)["failed_attempts"] == {"2": 1}

    # Next day: the API has recovered but PubMed no longer returns PMID 2.
    clock["now"] += timedelta(days=1)
    flaky["failing"] = {}
    flaky["requested"].clear()
    assert _search_run(monkeypatch, tmp_path, ["3"]) == 0
    assert flaky["requested"] == ["3", "2"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2", "3"]
    assert "failed_attempts" not in state and "failed_at" not in state
    assert _csv_pmids(tmp_path) == ["1", "3", "2"]


def test_parked_pmid_is_retried_after_cooldown_without_the_search(
    monkeypatch, tmp_path, flaky, clock
):
    flaky["failing"] = {"2": (404,)}
    for _ in range(pipeline._MAX_FAILED_RUNS):
        _search_run(monkeypatch, tmp_path, ["2"])
        clock["now"] += timedelta(days=1)
    assert "2" in _full_state(tmp_path)["given_up"]

    # Inside the cooldown it is not retried, searched for or not.
    flaky["requested"].clear()
    _search_run(monkeypatch, tmp_path, [])
    assert flaky["requested"] == []

    clock["now"] += timedelta(days=pipeline._GIVE_UP_COOLDOWN_DAYS)
    flaky["failing"] = {}
    assert _search_run(monkeypatch, tmp_path, []) == 0
    assert flaky["requested"] == ["2"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["2"]
    assert "given_up" not in state


def test_retry_intervals_are_configurable(monkeypatch, tmp_path, flaky, clock):
    flags = ("--retry-interval-hours", "48", "--give-up-cooldown-days", "5")
    flags += ("--max-failed-runs", "2")
    flaky["failing"] = {"2": (500,)}
    _search_run(monkeypatch, tmp_path, ["2"], *flags)

    clock["now"] += timedelta(days=1)  # < 48 h: wait, even though searched again
    flaky["requested"].clear()
    _search_run(monkeypatch, tmp_path, ["2"], *flags)
    assert flaky["requested"] == []

    clock["now"] += timedelta(days=1)  # 48 h: second failure parks it (cap 2)
    _search_run(monkeypatch, tmp_path, [], *flags)
    assert flaky["requested"] == ["2"]
    assert "2" in _full_state(tmp_path)["given_up"]

    clock["now"] += timedelta(days=4)  # inside the 5-day cooldown
    flaky["requested"].clear()
    _search_run(monkeypatch, tmp_path, [], *flags)
    assert flaky["requested"] == []

    clock["now"] += timedelta(days=1)
    _search_run(monkeypatch, tmp_path, [], *flags)
    assert flaky["requested"] == ["2"]


def test_retry_queue_can_be_turned_off(monkeypatch, tmp_path, flaky, clock):
    flaky["failing"] = {"2": (500,)}
    _search_run(monkeypatch, tmp_path, ["1", "2"])
    flaky["requested"].clear()
    _search_run(monkeypatch, tmp_path, ["3"], "--no-retry-failed")
    assert flaky["requested"] == ["3"]
    assert _full_state(tmp_path)["failed_attempts"] == {"2": 1}  # still kept


def test_retries_per_run_are_capped_oldest_first(monkeypatch, tmp_path, flaky, clock):
    flaky["failing"] = {p: (500,) for p in ("1", "2", "3")}
    for pmid in ("1", "2", "3"):
        _search_run(monkeypatch, tmp_path, [pmid], "--no-retry-failed")
        clock["now"] += timedelta(hours=1)
    flaky["failing"] = {}
    flaky["requested"].clear()
    _search_run(monkeypatch, tmp_path, [], "--max-retries-per-run", "2")
    assert flaky["requested"] == ["1", "2"]
    assert _full_state(tmp_path)["failed_attempts"] == {"3": 1}


def test_invalid_pmid_is_recorded_and_not_retried(monkeypatch, tmp_path, flaky):
    flaky["failing"] = {"12x": (400,)}
    _run(monkeypatch, tmp_path, ["1", "12x"])
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1"]  # never marked analyzed
    assert state["invalid_pmids"]["12x"]["reason"] == "HTTP 400"
    assert "failed_attempts" not in state

    flaky["requested"].clear()
    _run(monkeypatch, tmp_path, ["1", "12x"])
    assert flaky["requested"] == []

    # Explicitly reprocessing everything still tries it.
    _run(monkeypatch, tmp_path, ["12x"], "--no-skip-analyzed")
    assert flaky["requested"] == ["12x"]


class _Interrupted(BaseException):
    """Stands in for the run being killed (SIGTERM, job timeout)."""


def test_interrupted_run_is_resumed_even_if_search_moves_on(
    monkeypatch, tmp_path, flaky, clock
):
    real_get = pipeline.requests.get

    def dies_on_pmid_3(url, timeout=None, headers=None):
        if url.endswith("/3"):
            raise _Interrupted()
        return real_get(url, timeout=timeout, headers=headers)

    monkeypatch.setattr(pipeline.requests, "get", dies_on_pmid_3)
    with pytest.raises(_Interrupted):
        _search_run(monkeypatch, tmp_path, ["1", "2", "3", "4"])

    state = _full_state(tmp_path)
    # Nothing was marked analyzed (no CSV was written), and nothing was lost.
    assert state["analyzed_pmids"] == []
    assert state["pending_pmids"] == ["1", "2", "3", "4"]
    assert not (tmp_path / "data" / "curator_predictions.csv").exists()

    # The next search returns none of them; the pending ones still get done.
    monkeypatch.setattr(pipeline.requests, "get", real_get)
    flaky["requested"].clear()
    clock["now"] += timedelta(days=1)
    assert _search_run(monkeypatch, tmp_path, ["9"]) == 0
    assert flaky["requested"] == ["9", "1", "2", "3", "4"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2", "3", "4", "9"]
    assert "pending_pmids" not in state
    assert sorted(_csv_pmids(tmp_path)) == ["1", "2", "3", "4", "9"]


def test_interruption_during_retry_keeps_the_failure_history(
    monkeypatch, tmp_path, flaky, clock
):
    flaky["failing"] = {"2": (500,)}
    _search_run(monkeypatch, tmp_path, ["1", "2"])
    clock["now"] += timedelta(days=1)

    def killed(url, timeout=None, headers=None):
        raise _Interrupted()

    monkeypatch.setattr(pipeline.requests, "get", killed)
    with pytest.raises(_Interrupted):
        _search_run(monkeypatch, tmp_path, [])
    state = _full_state(tmp_path)
    assert state["failed_attempts"] == {"2": 1}
    assert state["pending_pmids"] == ["2"]
    assert state["analyzed_pmids"] == ["1"]


def test_state_file_is_replaced_atomically(monkeypatch, tmp_path, flaky):
    _run(monkeypatch, tmp_path, ["1"])
    state_file = tmp_path / "data" / "curator_analyzed_pmids.json"
    before = state_file.read_text("utf-8")

    def disk_full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pipeline.os, "replace", disk_full)
    with pytest.raises(OSError):
        _run(monkeypatch, tmp_path, ["2"])
    assert state_file.read_text("utf-8") == before  # old state intact
    assert [p.name for p in state_file.parent.iterdir() if p.suffix == ".tmp"] == []


def test_older_state_files_load_and_unknown_keys_survive(monkeypatch, tmp_path, flaky):
    state_file = tmp_path / "data" / "curator_analyzed_pmids.json"
    state_file.parent.mkdir(parents=True)
    # The format main has always written, plus a key from some other tool.
    state_file.write_text(
        json.dumps(
            {
                "analyzed_pmids": ["1"],
                "updated_at": "2026-11-01T03:00:00+00:00",
                "note": "kept",
            }
        ),
        encoding="utf-8",
    )
    assert _run(monkeypatch, tmp_path, ["1", "2"]) == 0
    assert flaky["requested"] == ["2"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2"]
    assert state["note"] == "kept"


def test_no_skip_analyzed_keeps_earlier_analyzed_pmids(monkeypatch, tmp_path, flaky):
    _run(monkeypatch, tmp_path, ["1", "2"])
    _run(monkeypatch, tmp_path, ["3"], "--no-skip-analyzed")
    # Saving only this run's PMIDs used to drop 1 and 2 from the file, so the
    # next normal run paid to analyse them again.
    assert _state(tmp_path) == ["1", "2", "3"]
    flaky["requested"].clear()
    _run(monkeypatch, tmp_path, ["1", "2", "3"])
    assert flaky["requested"] == []


def test_high_confidence_run_with_no_rows_still_records_analysed_pmids(
    monkeypatch, tmp_path, flaky
):
    assert _run(monkeypatch, tmp_path, ["1"], "--high-confidence-only") == 1
    assert _state(tmp_path) == ["1"]
    flaky["requested"].clear()
    _run(monkeypatch, tmp_path, ["1"], "--high-confidence-only")
    assert flaky["requested"] == []  # not paid for again


def test_csv_is_replaced_atomically(monkeypatch, tmp_path, flaky):
    """The workflow commits the CSV even after a failed run, so a half-written
    CSV must never replace the old one (curator-desk publishes it)."""
    _run(monkeypatch, tmp_path, ["1"])
    csv_path = tmp_path / "data" / "curator_predictions.csv"
    before = csv_path.read_text("utf-8")
    real_replace = pipeline.os.replace

    def fail_for_csv(src, dst):
        if str(dst).endswith(".csv"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)

    monkeypatch.setattr(pipeline.os, "replace", fail_for_csv)
    with pytest.raises(OSError):
        _run(monkeypatch, tmp_path, ["2"])
    assert csv_path.read_text("utf-8") == before
    assert [p.name for p in csv_path.parent.iterdir() if p.suffix == ".tmp"] == []
    # PMID 2's row was never saved, so it isn't marked analyzed: retried later.
    assert _state(tmp_path) == ["1"]


# --------------------------------------------------------------------------- #
# Bounding a run (round 4): left-over PMIDs stay pending, never "failed"
# --------------------------------------------------------------------------- #


def test_max_pmids_per_run_defers_the_rest(monkeypatch, tmp_path, flaky):
    assert (
        _run(
            monkeypatch, tmp_path, ["1", "2", "3", "4", "5"], "--max-pmids-per-run", "2"
        )
        == 0
    )
    assert flaky["requested"] == ["1", "2"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2"]
    assert state["pending_pmids"] == ["3", "4", "5"]
    assert "failed_attempts" not in state  # deferred, not failed

    # Next run (search moved on): the deferred ones are done first.
    flaky["requested"].clear()
    assert _run(monkeypatch, tmp_path, [], "--max-pmids-per-run", "2") == 0
    assert flaky["requested"] == ["3", "4"]
    flaky["requested"].clear()
    _run(monkeypatch, tmp_path, [])
    assert flaky["requested"] == ["5"]
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2", "3", "4", "5"]
    assert "pending_pmids" not in state
    assert _csv_pmids(tmp_path) == ["1", "2", "3", "4", "5"]


def test_runtime_limit_stops_starting_papers_and_still_publishes(
    monkeypatch, tmp_path, flaky
):
    clock = {"t": 1000.0}
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: clock["t"])
    real_get = pipeline.requests.get

    def slow_get(url, timeout=None, headers=None):
        clock["t"] += 40 * 60  # each paper "takes" 40 minutes
        return real_get(url, timeout=timeout, headers=headers)

    monkeypatch.setattr(pipeline.requests, "get", slow_get)
    rc = _run(
        monkeypatch, tmp_path, ["1", "2", "3", "4"], "--max-runtime-minutes", "85"
    )
    # 0, 40, 80 minutes: started; at 120 the limit has passed.
    assert rc == 0
    assert flaky["requested"] == ["1", "2", "3"]
    assert _csv_pmids(tmp_path) == ["1", "2", "3"]  # what was done is written
    state = _full_state(tmp_path)
    assert state["analyzed_pmids"] == ["1", "2", "3"]
    assert state["pending_pmids"] == ["4"]
    assert "failed_attempts" not in state


def test_no_limits_by_default(monkeypatch, tmp_path, flaky):
    _run(monkeypatch, tmp_path, [str(i) for i in range(1, 8)])
    assert len(flaky["requested"]) == 7
