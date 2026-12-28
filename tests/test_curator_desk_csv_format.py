import csv
import io

import pytest

from scripts.cli import BioAnalyzerCLI
from scripts.cli_rendering import render_results, render_retrieval


def test_curator_desk_csv_header_and_core_fields():
    cli = BioAnalyzerCLI()
    csv_text = cli.get_curator_desk_csv_content(
        [
            {
                "pmid": "123",
                "title": "Test title",
                "journal": "Test journal",
                "publication_date": "2021-05-02",
                "has_differential_abundance": True,
                "differential_abundance_confidence": 0.92,
                "in_bugsigdb": True,
                "curation_summary": "Condition: Parkinson disease. Host: Homo sapiens.",
                "processing_time": 1.25,
                "fields": {
                    "host_species": {
                        "value": "Homo sapiens",
                        "status": "PRESENT",
                        "ontology_id": "NCBITaxon:9606",
                        "mapping_confidence": 1.0,
                        "mapping_tier": "auto",
                        "mapping_candidates": [],
                    },
                    "body_site": {
                        "value": "feces",
                        "status": "PRESENT",
                        "ontology_id": "UBERON:0001988",
                        "mapping_confidence": 1.0,
                        "mapping_tier": "auto",
                        "mapping_candidates": [],
                    },
                    "condition": {
                        "value": "Parkinson disease",
                        "status": "PRESENT",
                        "ontology_id": "EFO:0002508",
                        "mapping_confidence": 1.0,
                        "mapping_tier": "auto",
                        "mapping_candidates": [],
                    },
                    "sequencing_type": {"value": "16S", "status": "PRESENT"},
                    "sample_size": {"value": "98", "status": "PRESENT"},
                },
            }
        ]
    )

    rows = list(csv.DictReader(io.StringIO(csv_text.strip())))
    assert len(rows) == 1
    row = rows[0]

    assert row["PMID"] == "123"
    assert row["Year"] == "2021"
    assert row["Title"] == "Test title"
    assert row["Journal"] == "Test journal"
    assert row["Host Species"] == "Homo sapiens"
    assert row["Host Species Ontology ID"] == "NCBITaxon:9606"
    assert row["Host Species Ontology Candidates"] == ""
    assert row["Body Site"] == "feces"
    assert row["Body Site Ontology ID"] == "UBERON:0001988"
    assert row["Condition"] == "Parkinson disease"
    assert row["Condition Ontology ID"] == "EFO:0002508"
    assert row["Sample Size"] == "98"
    assert row["Sequencing Type"] == "16S"
    assert row["Differential Abundance"] == "Yes"
    assert row["In bsgdb"] == "Yes"
    assert row["Host Species Mapping Tier"] == "auto"
    assert row["Body Site Mapping Tier"] == "auto"
    assert row["Condition Mapping Tier"] == "auto"

    # Simplified curator-desk schema: no Status/Mapping-Confidence/Priority/
    # Summary/Processing Time/Sequencing Type Raw.
    for absent_col in (
        "Host Species Status",
        "Host Species Mapping Confidence",
        "Body Site Status",
        "Condition Status",
        "Sequencing Type Status",
        "Sequencing Type Raw",
        "Sample Size Status",
        "Priority",
        "Summary",
        "Processing Time",
    ):
        assert absent_col not in row


def test_curator_desk_csv_ontology_candidates_only_shown_when_not_auto():
    cli = BioAnalyzerCLI()
    csv_text = cli.get_curator_desk_csv_content(
        [
            {
                "pmid": "1",
                "title": "T1",
                "journal": "J1",
                "fields": {
                    "host_species": {
                        "value": "Mus musculus",
                        "status": "PARTIALLY_PRESENT",
                        "ontology_id": "NCBITaxon:10090",
                        "mapping_confidence": 0.9,
                        "mapping_tier": "review",
                        "mapping_candidates": [
                            {
                                "label": "Rattus norvegicus",
                                "ontology_id": "NCBITaxon:10116",
                            }
                        ],
                    },
                },
            },
            {
                "pmid": "2",
                "title": "T2",
                "journal": "J2",
                "fields": {
                    "host_species": {
                        "value": "Homo sapiens",
                        "status": "PRESENT",
                        "ontology_id": "NCBITaxon:9606",
                        "mapping_confidence": 1.0,
                        "mapping_tier": "auto",
                        "mapping_candidates": [],
                    },
                },
            },
        ]
    )

    rows = {r["PMID"]: r for r in csv.DictReader(io.StringIO(csv_text.strip()))}
    assert (
        rows["1"]["Host Species Ontology Candidates"]
        == "Rattus norvegicus|NCBITaxon:10116"
    )
    assert rows["2"]["Host Species Ontology Candidates"] == ""


def test_format_csv_is_an_alias_for_curator_desk_csv():
    """`--format csv` must be THE curator-facing schema, not a different,
    older format - this is the exact confusion (predictions.csv not matching
    curator_table_r's columns) that motivated collapsing the two names."""
    results = [
        {
            "pmid": "42",
            "title": "T",
            "journal": "J",
            "fields": {
                "host_species": {
                    "value": "Homo sapiens",
                    "status": "PRESENT",
                    "ontology_id": "NCBITaxon:9606",
                    "mapping_confidence": 1.0,
                    "mapping_tier": "auto",
                    "mapping_candidates": [],
                },
            },
        }
    ]
    assert render_results(results, "csv") == render_results(results, "curator_desk_csv")
    csv_cols = next(csv.DictReader(io.StringIO(render_results(results, "csv")))).keys()
    assert "Host Species Ontology ID" in csv_cols
    assert "Host Species Status" not in csv_cols


def test_curator_desk_csv_flags_ungrounded_condition_as_none_not_blank():
    """A condition label the LLM produced but nothing could ground to a real
    EFO/MONDO term (mapping_tier "none") must be visibly distinct from a
    field with no extraction attempt at all, not just an empty cell next to
    an empty Ontology ID column."""
    results = [
        {
            "pmid": "99",
            "title": "T",
            "journal": "J",
            "fields": {
                "condition": {
                    "value": "some rare unlisted disease",
                    "status": "PARTIALLY_PRESENT",
                    "ontology_id": "",
                    "mapping_confidence": 0.5,
                    "mapping_tier": "none",
                    "mapping_candidates": [],
                },
            },
        }
    ]
    row = next(csv.DictReader(io.StringIO(render_results(results, "csv"))))
    assert row["Condition"] == "some rare unlisted disease"
    assert row["Condition Ontology ID"] == ""
    assert row["Condition Mapping Tier"] == "none"
    # Fields with no mapping_tier key at all (sequencing_type/sample_size
    # never set one) still default to explicit "none", never a blank cell.
    assert row["Host Species Mapping Tier"] == "none"
    assert row["Body Site Mapping Tier"] == "none"


def test_render_table_shows_ungrounded_warning_only_for_ontology_fields():
    results = [
        {
            "pmid": "99",
            "title": "T",
            "journal": "J",
            "fields": {
                "condition": {
                    "value": "some rare unlisted disease",
                    "status": "PARTIALLY_PRESENT",
                    "ontology_id": "",
                    "mapping_tier": "none",
                },
                "host_species": {
                    "value": "Homo sapiens",
                    "status": "PRESENT",
                    "ontology_id": "NCBITaxon:9606",
                    "mapping_tier": "auto",
                },
                "sequencing_type": {"value": "16S", "status": "PRESENT"},
                # ABSENT + mapping_tier "none" (its natural default, since
                # nothing was ever extracted to ground) must NOT warn - the
                # "❌ ABSENT" status already says everything there is to say.
                "body_site": {"value": "", "status": "ABSENT", "mapping_tier": "none"},
            },
        }
    ]
    table = render_results(results, "table")
    assert table.count("UNGROUNDED") == 1


def test_render_table_shows_paper_wording_for_unmapped_sequencing_type():
    def table_for(sequencing_type):
        results = [{"pmid": "7", "fields": {"sequencing_type": sequencing_type}}]
        return render_results(results, "table")

    # A stated method with no BugSigDB value is blank - show what the
    # paper said so the blank isn't mistaken for "nothing found".
    table = table_for(
        {
            "value": "",
            "status": "PARTIALLY_PRESENT",
            "raw": "RNA-seq metatranscriptomics",
        }
    )
    assert "Not a BugSigDB sequencing type" in table
    assert "RNA-seq metatranscriptomics" in table

    for mapped_or_absent in (
        {"value": "WMS", "status": "PRESENT", "raw": "shotgun metagenomics"},
        {"value": "", "status": "ABSENT", "raw": ""},
    ):
        assert "Not a BugSigDB sequencing type" not in table_for(mapped_or_absent)


def test_curator_desk_csv_sequencing_type_uses_bugsigdb_values_only():
    # The curator-desk CSV carries BugSigDB's value (or a blank), never the
    # paper's raw wording - Levi's simplified schema has no raw column.
    results = [
        {
            "pmid": "8",
            "fields": {
                "sequencing_type": {
                    "value": "",
                    "status": "PARTIALLY_PRESENT",
                    "raw": "RNA-seq metatranscriptomics",
                }
            },
        },
        {
            "pmid": "9",
            "fields": {"sequencing_type": {"value": "16S; WMS", "status": "PRESENT"}},
        },
    ]
    rows = list(csv.DictReader(io.StringIO(render_results(results, "csv"))))
    assert [r["Sequencing Type"] for r in rows] == ["", "16S; WMS"]
    assert "RNA-seq" not in render_results(results, "csv")


def test_render_xml_includes_ontology_id_and_mapping_tier_for_ontology_fields_only():
    results = [
        {
            "pmid": "99",
            "title": "T",
            "journal": "J",
            "fields": {
                "condition": {
                    "value": "some rare unlisted disease",
                    "status": "PARTIALLY_PRESENT",
                    "ontology_id": "",
                    "mapping_tier": "none",
                },
                "sequencing_type": {"value": "16S", "status": "PRESENT"},
            },
        }
    ]
    xml = render_results(results, "xml")
    assert "<MappingTier>none</MappingTier>" in xml
    assert "<OntologyId>" in xml
    # sequencing_type has no ontology concept - no OntologyId/MappingTier
    # inside its own <SequencingType> block.
    seq_block = xml.split("<SequencingType>")[1].split("</SequencingType>")[0]
    assert "OntologyId" not in seq_block
    assert "MappingTier" not in seq_block


def test_format_detailed_csv_is_the_separate_status_inclusive_export():
    """--format detailed_csv is the older, distinct format kept only for
    scripts/eval/confusion_matrix_analysis.py - it must NOT match --format csv."""
    results = [
        {
            "pmid": "42",
            "title": "T",
            "journal": "J",
            "fields": {
                "host_species": {"value": "Homo sapiens", "status": "PRESENT"},
                "sequencing_type": {"value": "16S", "status": "PRESENT"},
            },
        }
    ]
    detailed = render_results(results, "detailed_csv")
    row = next(csv.DictReader(io.StringIO(detailed)))
    assert row["Host Species Status"] == "PRESENT"
    assert row["Sequencing Type"] == "16S"
    assert detailed != render_results(results, "csv")


# curator-desk reads this file from another repository: the exact order is the
# contract, and tests that read rows by name do not notice a swap.
CURATOR_DESK_HEADER = (
    "PMID,Year,Title,Journal,"
    "Host Species,Host Species Ontology ID,Host Species Ontology Candidates,"
    "Body Site,Body Site Ontology ID,Body Site Ontology Candidates,"
    "Condition,Condition Ontology ID,Condition Ontology Candidates,"
    "Sample Size,Sequencing Type,Differential Abundance,In bsgdb,"
    "Host Species Mapping Tier,Body Site Mapping Tier,Condition Mapping Tier"
)


def test_curator_desk_csv_header_is_exactly_the_contract():
    text = render_results([], "curator_desk_csv")
    assert text.splitlines() == [CURATOR_DESK_HEADER]


@pytest.mark.parametrize(
    "value",
    ['=HYPERLINK("http://evil.invalid","x")', "+1+1", "-1+1", "@SUM(A1)", " =1+1"],
)
@pytest.mark.parametrize("fmt", ["curator_desk_csv", "detailed_csv"])
def test_paper_text_cannot_become_a_spreadsheet_formula(fmt, value):
    text = render_results(
        [{"pmid": "1", "title": value, "fields": {"condition": {"value": value}}}], fmt
    )
    (row,) = csv.DictReader(io.StringIO(text))
    assert row["Title"] == "'" + value
    assert row["Condition"] == "'" + value


def test_retrieval_csv_escapes_formulas():
    text = render_retrieval([{"pmid": "1", "title": "=1+1", "authors": ["@a"]}], "csv")
    (row,) = csv.DictReader(io.StringIO(text))
    assert (row["Title"], row["Authors"]) == ("'=1+1", "'@a")


@pytest.mark.parametrize("value", ["feces", "-5", "+3.2", "", "16S", "IL-6 = high", 7])
def test_ordinary_cells_are_not_changed(value):
    text = render_results([{"pmid": "1", "title": value}], "curator_desk_csv")
    (row,) = csv.DictReader(io.StringIO(text))
    assert row["Title"] == str(value)
