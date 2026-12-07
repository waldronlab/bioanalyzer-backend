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
