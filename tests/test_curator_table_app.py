"""Candidate-paper table: the data logic (curator_table/candidate_papers.py)
directly, and the page itself (curator_table/app.py) through Streamlit's
AppTest."""

import csv
from pathlib import Path

import pytest

from curator_table import candidate_papers as cp
from scripts import feedback_aggregate

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest

APP = str(Path(__file__).resolve().parents[1] / "curator_table" / "app.py")

COLUMNS = [
    "PMID",
    "Title",
    "Year",
    "Journal",
    "Publication types",
    "Is review",
    "Likely signature",
    "Signature confidence",
    "In BugSigDB",
    "Host species",
    "Body regions",
    "Condition categories",
    "Body site tags",
    "Condition tags",
    "Host species tags",
    "Sample sources",
    "Condition tags (taxa differ)",
    "Signature in abstract",
]


def paper(pmid, **cells):
    row = dict.fromkeys(COLUMNS, "")
    row.update(PMID=pmid, Title=f"Paper {pmid}", Year="2020", Journal="Gut")
    row.update({"Is review": "no", "Likely signature": "yes", "In BugSigDB": "no"})
    row["Signature confidence"] = "0.8"
    row.update({k.replace("_", " "): v for k, v in cells.items()})
    return row


def write_csv(path, rows, columns=None):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns or COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load(tmp_path, rows, columns=None):
    return cp.rank_papers(cp.read_papers(write_csv(tmp_path / "p.csv", rows, columns)))


def pmids(df):
    return df["PMID"].tolist()


# ----------------------------- ranking


def test_ranking_follows_the_contract(tmp_path):
    df = load(
        tmp_path,
        [
            paper("1", Likely_signature="no", Signature_confidence="1"),
            paper("2", Likely_signature="", Signature_confidence="1"),
            paper("3", Signature_confidence=""),
            paper("4", Signature_confidence="0.4", Year="2024"),
            paper("9", Year="2020"),
            paper("10", Year="2020"),
            paper("5", Year="2023"),
            paper("6", Year=""),
        ],
    )
    # yes / blank / no, then confidence, year and PMID (as numbers) descending.
    assert pmids(df) == ["5", "10", "9", "6", "4", "3", "2", "1"]


def test_invalid_and_repeated_pmids_are_dropped(tmp_path):
    df = load(
        tmp_path,
        [paper("7", Signature_confidence="0.1"), paper("7"), paper(""), paper("x")],
    )
    assert pmids(df) == ["7"]
    assert df["Signature confidence"].tolist() == ["0.8"]


# ----------------------------- filters

FILTER_ROWS = [
    paper(
        "1",
        Host_species="Homo sapiens",
        Body_regions="gut; mouth",
        Condition_categories="diet; pregnancy, birth or early life",
        Sample_sources="human",
        Condition_tags="obesity",
        Year="2010",
    ),
    paper(
        "2",
        Host_species="Mus musculus",
        Body_regions="gut",
        Condition_categories="cancer",
        Sample_sources="animal; in_vitro",
        Journal="Nature",
        Year="2015",
        In_BugSigDB="yes",
    ),
    paper("3", Is_review="yes", Likely_signature="no", Year="2020"),
    paper(
        "4", Year="", In_BugSigDB="", Is_review="", Likely_signature="", Title="A (b"
    ),
]


@pytest.mark.parametrize(
    "filters, expected",
    [
        ({}, "1234"),
        ({"likely_only": True}, "12"),
        ({"hide_reviews": True}, "124"),
        ({"hide_in_bugsigdb": True}, "134"),
        ({"year_range": (2011, 2020)}, "23"),
        ({"values": {"Host species": ["Homo sapiens"]}}, "1"),
        ({"values": {"Body regions": ["mouth"]}}, "1"),
        ({"values": {"Body regions": ["mouth", "gut"]}}, "12"),
        ({"values": {"Body regions": [cp.NOT_GIVEN]}}, "34"),
        ({"values": {"Condition categories": ["diet"]}}, "1"),
        ({"values": {"Sample sources": ["in_vitro"]}}, "2"),
        (
            {"values": {"Body regions": ["gut"], "Condition categories": ["cancer"]}},
            "2",
        ),
        # Whole values only: "mou" is not a region.
        ({"values": {"Body regions": ["mou"]}}, ""),
        ({"search": "NATURE"}, "2"),
        ({"search": "obesity gut"}, "1"),
        ({"search": "paper 3"}, "3"),
        ({"search": "(b"}, "4"),
    ],
)
def test_filters(tmp_path, filters, expected):
    df = load(tmp_path, FILTER_ROWS)
    assert sorted(pmids(cp.filter_papers(df, **filters))) == list(expected)


@pytest.mark.parametrize("column", cp.SEARCH_COLUMNS[1:])
def test_search_covers_every_text_column(tmp_path, column):
    df = load(tmp_path, [paper("1", **{column: "Xylo"}), paper("2")])
    assert pmids(cp.filter_papers(df, search="xylo")) == ["1"]


def test_options_are_split_on_semicolons_only(tmp_path):
    df = load(tmp_path, FILTER_ROWS)
    assert cp.column_options(df, "Condition categories") == [
        "cancer",
        "diet",
        "pregnancy, birth or early life",  # the comma is part of the name
        cp.NOT_GIVEN,
    ]


# ----------------------------- verdicts

OLD_ROW = {
    "PMID": "123",
    "curator_id": "RO",
    "overall_verdict": "Curatable",
    "comment": 'NA, "quoted"\nsecond line',
    "timestamp": "2026-07-01T00:00:00+00:00",
    "bioanalyzer_version": "1.0",
    "pred__Sample_Size": "098",
    "true__Condition": "Parkinson disease",
    "col_feedback__Condition": "Incorrect",
}


def test_verdicts_do_not_touch_old_feedback(tmp_path):
    path = write_csv(
        tmp_path / "curator_feedback.csv",
        [OLD_ROW, {**OLD_ROW, "PMID": "124"}],
        list(OLD_ROW),
    )
    for pmid, comment in (("125", "new paper"), ("125", "again"), ("124", "re-read")):
        cp.save_feedback(
            cp.upsert_feedback(
                cp.load_feedback(path),
                pmid=pmid,
                curator_id="RO",
                verdict="Uncertain",
                comment=comment,
            ),
            path,
        )
    first, updated, new = read_rows(path)
    assert first == OLD_ROW
    # The same curator's row is updated; its old columns stay.
    assert (updated["overall_verdict"], updated["comment"]) == ("Uncertain", "re-read")
    for column in list(OLD_ROW)[6:]:
        assert updated[column] == OLD_ROW[column]
        assert new[column] == ""
    assert (new["PMID"], new["comment"]) == ("125", "again")


def test_not_reviewed_is_not_a_verdict():
    assert cp.VERDICTS[0] == cp.NOT_REVIEWED
    with pytest.raises(ValueError):
        cp.upsert_feedback(
            cp.load_feedback(Path("missing/curator_feedback.csv")),
            pmid="1",
            curator_id="RO",
            verdict=cp.NOT_REVIEWED,
        )


def test_malformed_feedback_raises_instead_of_loading_shifted(tmp_path):
    path = tmp_path / "curator_feedback.csv"
    path.write_text("PMID,curator_id\n1,RO,extra\n", encoding="utf-8")
    with pytest.raises(ValueError):
        cp.load_feedback(path)


def test_aggregate_reports_old_and_new_feedback(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "in"
    folder.mkdir()
    write_csv(folder / "old.csv", [OLD_ROW], list(OLD_ROW))
    new = dict(zip(cp.FEEDBACK_COLUMNS, ["5", "AB", "Not curatable", "", "", ""]))
    write_csv(folder / "new.csv", [new], cp.FEEDBACK_COLUMNS)
    out = tmp_path / "all.csv"
    monkeypatch.setattr(
        "sys.argv", ["x", "--input", str(folder), "-o", str(out), "--report"]
    )
    assert feedback_aggregate.main() == 0
    printed = capsys.readouterr().out
    assert "Curatable: 1" in printed and "Not curatable: 1" in printed
    assert "Condition: accuracy=0.0%" in printed
    assert len(read_rows(out)) == 2


# ----------------------------- the page


@pytest.fixture
def run_app(tmp_path, monkeypatch):
    def run(rows=None, columns=None, text=None):
        path = tmp_path / "candidate_papers.csv"
        if rows is not None:
            write_csv(path, rows, columns)
        elif text is not None:
            path.write_text(text, encoding="utf-8")
        monkeypatch.setenv("CANDIDATE_PAPERS_CSV", str(path))
        monkeypatch.setenv("FEEDBACK_DIR", str(tmp_path / "feedback"))
        at = AppTest.from_file(APP, default_timeout=60).run()
        assert not at.exception, at.exception
        return at

    return run


def by_label(widgets, start):
    [found] = [w for w in widgets if w.label.startswith(start)]
    return found


def metrics(at):
    return {m.label: m.value for m in at.metric}


def test_page_shows_all_papers_by_default(run_app):
    at = run_app(FILTER_ROWS)
    table = at.dataframe[0].value
    assert table["Title"].tolist() == ["Paper 2", "Paper 1", "A (b", "Paper 3"]
    assert table["PubMed"][0] == "https://pubmed.ncbi.nlm.nih.gov/2/"
    assert metrics(at) == {
        "Papers shown": "4 of 4",
        "Likely signature": "2",
        "Already in BugSigDB": "1",
    }
    assert table["In BugSigDB"].tolist() == ["yes", "no", "unknown", "no"]


def test_page_filters_are_connected(run_app):
    at = run_app(FILTER_ROWS)
    by_label(at.sidebar.multiselect, "Body region").set_value(["gut"])
    by_label(at.sidebar.checkbox, "Hide papers already").check()
    at.run()
    assert at.dataframe[0].value["Title"].tolist() == ["Paper 1"]
    by_label(at.sidebar.text_input, "Search").input("no such paper").run()
    assert not at.exception
    assert "No papers match" in at.warning[0].value


@pytest.mark.parametrize("column_missing", [True, False])
def test_unknown_bugsigdb_status_is_not_reported_as_no(run_app, column_missing):
    columns = [c for c in COLUMNS if c != "In BugSigDB"] if column_missing else None
    at = run_app([paper("1", In_BugSigDB="")], columns)
    assert metrics(at)["Already in BugSigDB"] == "unknown"
    assert by_label(at.sidebar.checkbox, "Hide papers already").disabled
    table = at.dataframe[0].value
    if column_missing:
        assert "In BugSigDB" not in table.columns
    else:
        assert table["In BugSigDB"].tolist() == ["unknown"]


def test_page_works_with_only_a_pmid_column(run_app):
    at = run_app([paper("1"), paper("2")], ["PMID"])
    assert metrics(at)["Papers shown"] == "2 of 2"
    assert metrics(at)["Likely signature"] == "unknown"


def test_single_year_has_no_slider(run_app):
    # st.slider raises when min == max.
    assert not run_app([paper("1"), paper("2")]).sidebar.slider
    assert run_app([paper("1"), paper("2", Year="2021")]).sidebar.slider


@pytest.mark.parametrize(
    "content, message",
    [
        ({}, "No candidate papers yet"),
        ({"text": ""}, "no papers"),
        ({"rows": []}, "no papers"),
        ({"text": "PMID,Host Species,In bsgdb\n1,Homo sapiens,No\n"}, "older"),
        ({"text": "Name\nx\n"}, "no PMID column"),
    ],
)
def test_files_without_papers_say_how_to_make_a_list(run_app, content, message):
    at = run_app(**content)
    assert message in "".join(m.value for m in [*at.info, *at.warning, *at.error])
    assert at.code[0].value.startswith("BioAnalyzer screen --query")
    assert not at.dataframe


def open_form(at, pmid="1"):
    by_label(at.selectbox, "Paper").set_value(pmid).run()
    return at


def save(at, curator="RO", verdict=None):
    # Form widgets are only committed on submit, so set them all in one run.
    by_label(at.text_input, "Curator ID").input(curator)
    if verdict:
        by_label(at.selectbox, "Is this paper").set_value(verdict)
    by_label(at.button, "Save verdict").click().run()
    assert not at.exception, at.exception


def test_page_refuses_not_reviewed_then_saves_a_verdict(run_app, tmp_path):
    saved = tmp_path / "feedback" / "curator_feedback.csv"
    at = open_form(run_app([paper("1")]))
    assert by_label(at.selectbox, "Is this paper").value == "Not reviewed"
    save(at)
    assert "choose a verdict" in at.error[0].value
    assert not saved.exists()

    save(at, verdict="Not curatable")
    [row] = read_rows(saved)
    assert list(row) == cp.FEEDBACK_COLUMNS
    assert (row["PMID"], row["curator_id"]) == ("1", "RO")
    assert row["overall_verdict"] == "Not curatable"


def test_unreadable_feedback_is_not_overwritten(run_app, tmp_path):
    saved = tmp_path / "feedback" / "curator_feedback.csv"
    saved.parent.mkdir()
    broken = b"PMID,curator_id\n1,\xff\xfe\n"
    saved.write_bytes(broken)
    at = run_app([paper("1")])
    assert "Saving is off" in at.error[0].value
    assert not at.button
    assert saved.read_bytes() == broken


def test_page_asks_only_for_a_verdict_and_comment(run_app):
    at = open_form(run_app(FILTER_ROWS))
    main = [*at.main.text_input, *at.main.text_area, *at.main.selectbox]
    assert sorted(w.label for w in main) == [
        "Comment (optional)",
        "Curator ID / initials",
        "Is this paper worth curating into BugSigDB?",
        "Paper (type to search the papers shown above)",
    ]
    assert not at.main.multiselect
    source = Path(APP).read_text(encoding="utf-8").lower()
    assert "ontology" not in source and "true__" not in source
