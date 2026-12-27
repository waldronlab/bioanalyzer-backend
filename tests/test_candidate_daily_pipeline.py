"""scripts/candidate_daily_pipeline.py: PubMed search, fast screening and the
merge into data/candidate_papers.csv. PubMed, the LLM and BugSigDB are faked."""

import asyncio
import csv
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("defusedxml")

from scripts import candidate_daily_pipeline as daily
from scripts import curator_daily_pipeline as base

# The header in the shared contract, spelled out on purpose.
CONTRACT_HEADER = (
    "PMID,Title,Year,Journal,Publication types,Is review,Likely signature,"
    "Signature confidence,In BugSigDB,Host species,Body regions,"
    "Condition categories,Body site tags,Condition tags,Host species tags,"
    "Sample sources,Condition tags (taxa differ),Signature in abstract"
)


class FakeEUtils:
    """EUtilsClient double: ``hits`` answers ESearch; efetch returns a record
    for every PMID not in ``missing``."""

    def __init__(self, hits=()):
        self.hits = list(hits)
        self.missing = set()
        self.search_error = self.fetch_error = None
        self.terms = []

    def request(self, endpoint, params, *, post=False):
        if endpoint == "esearch.fcgi":
            if self.search_error:
                raise self.search_error
            self.terms.append(params["term"])
            return json.dumps(
                {"esearchresult": {"count": str(len(self.hits)), "idlist": self.hits}}
            )
        if self.fetch_error:
            raise self.fetch_error
        articles = "".join(
            f"<PubmedArticle><MedlineCitation><PMID>{p}</PMID><Article>"
            f"<Journal><Title>J</Title><JournalIssue><PubDate><Year>2026</Year>"
            f"</PubDate></JournalIssue></Journal><ArticleTitle>Paper {p}, a study"
            f"</ArticleTitle><Abstract><AbstractText>Text.</AbstractText></Abstract>"
            f"</Article></MedlineCitation></PubmedArticle>"
            for p in params["id"].split(",")
            if p not in self.missing
        )
        return f"<PubmedArticleSet>{articles}</PubmedArticleSet>"


class FakeLLM:
    """Answers for every paper, except: ``failing`` get a provider error,
    ``hanging`` never return, ``killed`` abort the whole run."""

    model = "test-model"

    def __init__(self):
        self.failing, self.hanging, self.killed = set(), set(), set()
        self.asked = []

    async def chat(self, messages, **kwargs):
        assert kwargs["reasoning_effort"] == "disable"
        pmid = messages[0]["content"].split("Title: Paper ")[1].split(",")[0]
        self.asked.append(pmid)
        if pmid in self.killed:
            raise KeyboardInterrupt
        if pmid in self.hanging:
            await asyncio.sleep(3600)
        if pmid in self.failing:
            return {"text": "", "error": "bad request", "error_type": "BadRequest"}
        payload = {
            "signature": {"present": True, "confidence": 0.9},
            "conditions": [{"term": "obesity", "category": None}],
        }
        return {"text": json.dumps(payload), "usage": {}}


class Env:
    def __init__(self, tmp_path):
        self.csv = tmp_path / "data" / "candidate_papers.csv"
        self.state_file = tmp_path / "data" / "candidate_papers_state.json"
        self.pubmed, self.llm = FakeEUtils(), FakeLLM()
        self.in_bugsigdb = {999}
        self.now = datetime(2026, 1, 10, 3, tzinfo=timezone.utc)

    def run(self, hits=None, *extra):
        if hits is not None:
            self.pubmed.hits = list(hits)
        self.llm.asked = []
        argv = ["-o", str(self.csv), "--state-file", str(self.state_file), *extra]
        return daily.run(daily.parse_args(argv), client=self.pubmed, llm=self.llm)

    def rows(self):
        with open(self.csv, encoding="utf-8", newline="") as fh:
            return {r["PMID"]: r for r in csv.DictReader(fh)}

    def status(self):
        return {p: r["In BugSigDB"] for p, r in self.rows().items()}

    def state(self):
        return json.loads(self.state_file.read_text("utf-8"))

    def next_day(self, days=1):
        self.now += timedelta(days=days)


@pytest.fixture
def env(tmp_path, monkeypatch):
    env = Env(tmp_path)
    monkeypatch.setattr(base, "_now", lambda: env.now)
    monkeypatch.setattr(daily, "get_bugsigdb_pmids", lambda: env.in_bugsigdb)
    return env


# --------------------------------------------------------------------------- #
# Format, merge, dedupe
# --------------------------------------------------------------------------- #


def test_header_matches_the_contract(env):
    assert ",".join(daily.COLUMNS) == CONTRACT_HEADER
    assert env.run(["1"]) == 0
    assert env.csv.read_text("utf-8").splitlines()[0] == CONTRACT_HEADER


def test_new_papers_are_added_once_and_old_rows_kept(env):
    assert env.run(["1", "2", "2"]) == 0
    before = env.rows()
    env.next_day()
    assert env.run(["2", "3"]) == 0
    assert env.llm.asked == ["3"]
    rows = env.rows()
    assert list(rows) == ["1", "2", "3"]
    assert {p: rows[p] for p in ("1", "2")} == before
    assert rows["3"]["Title"] == "Paper 3, a study"
    assert rows["3"]["Likely signature"] == "yes"
    assert env.state()["analyzed_pmids"] == ["1", "2", "3"]


def test_pmids_file_replaces_the_search(env, tmp_path):
    pmids = tmp_path / "pmids.txt"
    pmids.write_text("5\n5\nnot-a-pmid\n6\n", encoding="utf-8")
    assert env.run(None, "--pmids-file", str(pmids)) == 0
    assert list(env.rows()) == ["5", "6"]
    assert env.pubmed.terms == [] and "searched_through" not in env.state()


# --------------------------------------------------------------------------- #
# Failures
# --------------------------------------------------------------------------- #


def test_failed_and_unfetched_papers_get_no_row_and_are_retried(env):
    env.llm.failing, env.pubmed.missing = {"2"}, {"3"}
    assert env.run(["1", "2", "3"]) == 0
    assert list(env.rows()) == ["1"]
    state = env.state()
    assert state["analyzed_pmids"] == ["1"]
    assert state["failed_attempts"] == {"2": 1, "3": 1}

    # Retried although the search no longer returns them.
    env.next_day()
    env.llm.failing, env.pubmed.missing = set(), set()
    assert env.run([]) == 0
    assert sorted(env.rows()) == ["1", "2", "3"]
    assert "failed_attempts" not in env.state()


def test_repeated_failures_are_parked_then_tried_again(env):
    env.llm.failing = {"2"}
    env.run(["1", "2"])
    for _ in range(base._MAX_FAILED_RUNS - 1):
        env.next_day()
        assert env.run(["2"]) == 1  # due, and nothing could be screened
    assert "2" in env.state()["given_up"]
    env.next_day()
    assert env.run(["2"]) == 0
    assert env.llm.asked == []
    env.next_day(base._GIVE_UP_COOLDOWN_DAYS)
    env.llm.failing = set()
    assert env.run([]) == 0
    assert "2" in env.rows()


def test_failed_fetch_leaves_the_csv_alone_and_masks_the_error(env, capsys):
    env.run(["1"])
    before = env.csv.read_bytes()
    env.in_bugsigdb = {1}
    env.pubmed.fetch_error = RuntimeError("url?api_key=SECRETKEY12345 failed")
    assert env.run(["1", "2"]) == 1
    assert env.csv.read_bytes() == before
    assert env.state()["failed_attempts"] == {"2": 1}
    assert "SECRETKEY12345" not in capsys.readouterr().out
    assert "SECRETKEY12345" not in env.state_file.read_text("utf-8")


def test_failed_search_changes_nothing(env, monkeypatch, capsys):
    env.run(["1"])
    before = env.csv.read_bytes(), env.state_file.read_bytes()
    env.next_day()
    error = daily.fast_screen.EUtilsError("api_key=SECRETKEY12345 down")
    env.pubmed.search_error = error
    monkeypatch.setattr(
        daily.fast_screen.EUtilsClient, "from_env", classmethod(lambda c: env.pubmed)
    )
    argv = ["-o", str(env.csv), "--state-file", str(env.state_file)]
    assert daily.main(argv) == 1
    assert (env.csv.read_bytes(), env.state_file.read_bytes()) == before
    out = capsys.readouterr().out
    assert "EUtilsError" in out and "SECRETKEY12345" not in out


# --------------------------------------------------------------------------- #
# In BugSigDB
# --------------------------------------------------------------------------- #


def test_bugsigdb_status_is_refreshed_on_every_run(env):
    env.in_bugsigdb = {2}
    env.run(["1", "2"])
    assert env.status() == {"1": "no", "2": "yes"}
    env.in_bugsigdb = {1, 2}
    assert env.run([]) == 0  # nothing new, still refreshed
    assert env.llm.asked == []
    assert env.status() == {"1": "yes", "2": "yes"}


def test_unavailable_bugsigdb_is_unknown_never_no(env):
    env.in_bugsigdb = {2}
    env.run(["1", "2"])
    env.in_bugsigdb = set()
    env.run(["3"])
    assert env.status() == {"1": "no", "2": "yes", "3": ""}
    env.in_bugsigdb = {2}
    env.run([])
    assert env.status() == {"1": "no", "2": "yes", "3": "no"}


# --------------------------------------------------------------------------- #
# Search window
# --------------------------------------------------------------------------- #


def test_search_continues_from_the_last_one_with_overlap(env):
    env.run([])
    assert '"2025/12/27"[edat]' in env.pubmed.terms[-1]  # first run: 14 days
    assert '"2025/12/27"[mhda]' in env.pubmed.terms[-1]
    assert daily.RECOMMENDED_DISCOVERY_QUERY in env.pubmed.terms[-1]
    assert env.state()["searched_through"] == "2026-01-10"
    env.next_day(20)  # the job was off for 20 days
    env.run([])
    assert '"2026/01/03"[edat]' in env.pubmed.terms[-1]


def test_short_manual_lookback_does_not_skip_a_gap(env):
    env.run([])
    env.next_day(20)
    env.run([], "--lookback-days", "2")
    assert '"2026/01/28"[edat]' in env.pubmed.terms[-1]
    assert env.state()["searched_through"] == "2026-01-10"
    env.run([], "--lookback-days", "30")
    assert env.state()["searched_through"] == "2026-01-30"


# --------------------------------------------------------------------------- #
# Limits and interruptions
# --------------------------------------------------------------------------- #


def test_cap_queues_the_rest_ahead_of_newer_papers(env):
    assert env.run(["1", "2", "3", "4"], "--max-pmids-per-run", "2") == 0
    assert list(env.rows()) == ["1", "2"]
    assert env.state()["pending_pmids"] == ["3", "4"]
    assert "failed_attempts" not in env.state()
    env.next_day()
    env.run(["8", "9"], "--max-pmids-per-run", "3")
    assert sorted(env.llm.asked) == ["3", "4", "8"]
    assert env.state()["pending_pmids"] == ["9"]


def test_backlog_above_the_retry_limit_is_never_dropped(env):
    """The retry limit is for failed papers; it must not trim the queue, which
    is rewritten on every run."""
    hits = [str(p) for p in range(1000, 1000 + base._MAX_RETRIES_PER_RUN + 50)]
    env.run(hits, "--max-pmids-per-run", "1")
    env.next_day()
    env.run([], "--max-pmids-per-run", "1")
    assert set(env.rows()) | set(env.state()["pending_pmids"]) == set(hits)


def test_runtime_limit_keeps_finished_papers(env):
    env.llm.hanging = {"2"}
    assert env.run(["1", "2", "3"], "--max-runtime-minutes", "0.01") == 0
    assert list(env.rows()) == ["1", "3"]
    state = env.state()
    assert state["pending_pmids"] == ["2"]
    assert "failed_attempts" not in state


def test_killed_run_loses_no_paper(env):
    env.run(["1"])
    before = env.csv.read_bytes()
    env.next_day()
    env.llm.killed = {"3"}
    with pytest.raises(KeyboardInterrupt):
        env.run(["2", "3"])
    assert env.csv.read_bytes() == before
    assert env.state()["pending_pmids"] == ["2", "3"]
    env.llm.killed = set()
    assert env.run([]) == 0
    assert sorted(env.rows()) == ["1", "2", "3"]


def test_failed_csv_write_keeps_the_old_file_and_the_queue(env, monkeypatch):
    env.run(["1"])
    before = env.csv.read_bytes()
    real = base.os.replace

    def disk_full(src, dst):
        if str(dst).endswith(".csv"):
            raise OSError(28, "No space left on device")
        return real(src, dst)

    with monkeypatch.context() as m:
        m.setattr(base.os, "replace", disk_full)
        with pytest.raises(OSError):
            env.run(["2"])
    assert env.csv.read_bytes() == before
    assert env.state()["analyzed_pmids"] == ["1"]
    assert env.state()["pending_pmids"] == ["2"]
    assert [p for p in env.csv.parent.iterdir() if p.suffix == ".tmp"] == []


def test_csv_decides_what_is_done(env):
    env.run(["1", "2"])
    state = env.state()
    # Killed after the CSV was written, before the state was.
    env.state_file.write_text(
        json.dumps({**state, "analyzed_pmids": [], "pending_pmids": ["1", "2"]})
    )
    assert env.run([]) == 0
    assert env.llm.asked == [] and "pending_pmids" not in env.state()
    # The reverse: marked done, but the row is gone.
    lines = env.csv.read_text("utf-8").splitlines(keepends=True)
    env.csv.write_text("".join(lines[:2]), encoding="utf-8")
    assert env.run([]) == 0
    assert env.llm.asked == ["2"] and list(env.rows()) == ["1", "2"]


# --------------------------------------------------------------------------- #
# Damaged files
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "damage",
    [
        lambda t: "",
        lambda t: t.replace("In BugSigDB,", "", 1),
        lambda t: t.replace("Title,Year", "Year,Title", 1),
        lambda t: t[: t.rindex(",")] + "\r\n",  # last field cut off
        lambda t: t + t.splitlines()[1] + "\r\n",  # repeated PMID
        lambda t: t + '"unclosed',
        lambda t: t.replace("\r\n1,", "\r\nPMC1,"),
        lambda t: t + "\udcff",
    ],
    ids="empty no-column order truncated repeated quote pmid encoding".split(),
)
def test_damaged_csv_stops_the_run_untouched(env, damage):
    env.run(["1"])
    text = env.csv.read_bytes().decode("utf-8")
    env.csv.write_bytes(damage(text).encode("utf-8", "surrogateescape"))
    before = env.csv.read_bytes(), env.state_file.read_bytes()
    with pytest.raises(daily.PipelineError, match="nothing was changed"):
        env.run(["2"])
    assert env.llm.asked == []
    assert (env.csv.read_bytes(), env.state_file.read_bytes()) == before


@pytest.mark.parametrize("content", ["", "{", "[]"])
def test_damaged_state_stops_the_run(env, content):
    env.run(["1"])
    env.state_file.write_text(content)
    with pytest.raises(daily.PipelineError, match="not a valid state file"):
        env.run(["2"])
    assert env.state_file.read_text() == content
