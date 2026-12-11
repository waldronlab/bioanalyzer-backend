import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# defusedxml may not be installed in lightweight test environments
pytest.importorskip("defusedxml")

from app.services.bugsigdb_analyzer import (
    _parse_pmc_sections,
    prepare_analysis_context,
    _classify_section_title,
    _local_tag,
    _truncate,
    _build_field_result,
    _build_field_result_from_term,
    _is_low_quality_cached_result,
    _parse_json_object,
    _find_disease_phrase,
    _heuristic_payload_from_text,
    _build_curation_summary,
    _postprocess_field_results,
    _field_results_from_unified_payload,
    _avg_confidence,
    _resolve_diff_abundance,
    extract_year,
    create_empty_field_result,
    detect_differential_abundance,
    analyze_paper_simple,
    analyze_paper_with_rag,
)


def test_parse_pmc_sections_with_namespaced_title():
    xml = """<article xmlns="http://example.com">
      <body>
        <sec>
          <title>Methods</title>
          <p>Experimental details here.</p>
        </sec>
      </body>
    </article>"""

    sections = _parse_pmc_sections(xml)

    assert sections.get("METHODS") == "Experimental details here."


def test_prepare_analysis_context_respects_char_limit():
    abstract = "Abstract text " + "A" * 30
    full_text = (
        "<article><body><sec><title>Methods</title>"
        f"<p>{'B' * 100}</p></sec></body></article>"
    )

    context = prepare_analysis_context(abstract, full_text, char_limit=80)

    assert len(context) <= 80
    assert context.startswith("ABSTRACT:")


class TestClassifySectionTitle:
    def test_known_titles_map_to_canonical_sections(self):
        assert _classify_section_title("Methods") == "METHODS"
        assert _classify_section_title("Materials and Methods") == "METHODS"
        assert _classify_section_title("Results") == "RESULTS"
        assert _classify_section_title("Introduction") == "INTRODUCTION"
        assert _classify_section_title("Discussion") == "DISCUSSION"
        assert _classify_section_title("Abstract") == "ABSTRACT"

    def test_unknown_or_empty_title_is_other(self):
        assert _classify_section_title("Acknowledgements") == "OTHER"
        assert _classify_section_title("") == "OTHER"
        assert _classify_section_title(None) == "OTHER"


class TestLocalTag:
    def test_strips_namespace_prefix(self):
        assert _local_tag("{http://example.com}sec") == "sec"

    def test_passes_through_unnamespaced_tag(self):
        assert _local_tag("sec") == "sec"


class TestTruncate:
    def test_returns_unchanged_when_within_limit(self):
        assert _truncate("short text", 100) == "short text"

    def test_cuts_at_sentence_boundary_when_possible(self):
        text = "First sentence. Second sentence. " + "Filler " * 20
        result = _truncate(text, 40)
        assert result.endswith("[truncated]")
        assert len(result) <= 40

    def test_hard_cuts_when_limit_smaller_than_suffix(self):
        result = _truncate("some long text here", 5)
        assert result == "some "
        assert len(result) == 5


class TestBuildFieldResult:
    def test_present_gets_default_confidence(self):
        result = _build_field_result("Homo sapiens", "PRESENT")
        assert result["value"] == "Homo sapiens"
        assert result["status"] == "PRESENT"
        assert result["confidence"] == 0.85
        assert result["reason_if_missing"] == ""

    def test_absent_forces_empty_value_and_reason(self):
        result = _build_field_result("ignored", "ABSENT")
        assert result["value"] == ""
        assert result["confidence"] == 0.0
        assert result["reason_if_missing"] == "Information not found in the paper"

    def test_partially_present_default_confidence(self):
        result = _build_field_result("some value", "PARTIALLY_PRESENT")
        assert result["confidence"] == 0.65

    def test_explicit_confidence_overrides_default(self):
        result = _build_field_result("x", "PRESENT", confidence=0.42)
        assert result["confidence"] == 0.42

    def test_mapping_confidence_defaults_to_confidence(self):
        result = _build_field_result("x", "PRESENT", confidence=0.42)
        assert result["mapping_confidence"] == 0.42

    def test_explicit_mapping_confidence_is_independent(self):
        result = _build_field_result(
            "x", "PRESENT", confidence=0.42, mapping_confidence=0.9
        )
        assert result["mapping_confidence"] == 0.9

    def test_none_value_on_non_absent_status_is_empty_string(self):
        result = _build_field_result(None, "PARTIALLY_PRESENT")
        assert result["value"] == ""


class TestBuildFieldResultFromTerm:
    def test_builds_from_normalized_term(self):
        from app.normalization.types import NormalizedTerm

        term = NormalizedTerm(
            label="Homo sapiens",
            ontology_id="NCBITaxon:9606",
            status="PRESENT",
            mapping_confidence=1.0,
        )
        result = _build_field_result_from_term(term)
        assert result["value"] == "Homo sapiens"
        assert result["ontology_id"] == "NCBITaxon:9606"
        assert result["confidence"] == 0.85
        # Full-confidence dict match -> auto tier, no candidates needed.
        assert result["mapping_tier"] == "auto"
        assert result["mapping_candidates"] == []

    def test_review_tier_surfaces_candidates(self):
        from app.normalization.types import NormalizedTerm

        term = NormalizedTerm(
            label="Mus musculus",
            ontology_id="NCBITaxon:10090",
            status="PARTIALLY_PRESENT",
            mapping_confidence=0.9,
            candidates=(("Rattus norvegicus", "NCBITaxon:10116"),),
        )
        result = _build_field_result_from_term(term)
        assert result["mapping_tier"] == "review"
        assert result["mapping_candidates"] == [
            {"label": "Rattus norvegicus", "ontology_id": "NCBITaxon:10116"}
        ]

    def test_rejects_non_normalized_term(self):
        with pytest.raises(TypeError):
            _build_field_result_from_term({"label": "fake"})


class TestIsLowQualityCachedResult:
    def test_true_when_all_essential_fields_absent(self):
        analysis_data = {
            "fields": {
                "host_species": {"status": "ABSENT"},
                "body_site": {"status": "ABSENT"},
                "condition": {"status": "ABSENT"},
                "sequencing_type": {"status": "ABSENT"},
                "sample_size": {"status": "ABSENT"},
            }
        }
        assert _is_low_quality_cached_result(analysis_data) is True

    def test_false_when_one_field_present(self):
        analysis_data = {
            "fields": {
                "host_species": {"status": "PRESENT"},
                "body_site": {"status": "ABSENT"},
                "condition": {"status": "ABSENT"},
                "sequencing_type": {"status": "ABSENT"},
                "sample_size": {"status": "ABSENT"},
            }
        }
        assert _is_low_quality_cached_result(analysis_data) is False

    def test_true_when_fields_missing_entirely(self):
        assert _is_low_quality_cached_result({}) is True
        assert _is_low_quality_cached_result({"fields": {}}) is True
        assert _is_low_quality_cached_result("not a dict") is True

    def test_false_when_a_tracked_field_is_missing_from_dict(self):
        # Missing key (not present at all) is treated as "can't confirm
        # ABSENT" rather than counted as ABSENT.
        analysis_data = {"fields": {"host_species": {"status": "ABSENT"}}}
        assert _is_low_quality_cached_result(analysis_data) is False


class TestParseJsonObject:
    def test_parses_clean_json(self):
        assert _parse_json_object('{"a": 1}') == {"a": 1}

    def test_extracts_json_embedded_in_prose(self):
        text = 'Here is the result: {"a": 1, "b": "two"} - hope that helps!'
        assert _parse_json_object(text) == {"a": 1, "b": "two"}

    def test_extracts_json_from_fenced_code_block(self):
        text = '```json\n{"a": 1}\n```'
        assert _parse_json_object(text) == {"a": 1}

    def test_returns_empty_dict_for_empty_input(self):
        assert _parse_json_object("") == {}
        assert _parse_json_object(None) == {}

    def test_returns_empty_dict_when_unparseable(self):
        assert _parse_json_object("not json at all") == {}


class TestFindDiseasePhrase:
    """Regression tests for the disease-vs-generic-category and
    disease-vs-healthy-comparator bugs found via
    docs/BUGSIGDB_ACCURACY_BENCHMARK.md: BioAnalyzer was extracting generic
    parent categories ("cancer" instead of "colorectal cancer") and, worse,
    "healthy" instead of the actual disease name whenever a paper compared a
    disease group against healthy controls."""

    def test_specific_disease_wins_over_generic_category_patients_with_style(self):
        text = (
            "fecal samples were collected from patients with irritable bowel syndrome"
        )
        assert _find_disease_phrase(text) == "irritable bowel syndrome"

    def test_specific_disease_wins_over_generic_category_disease_first_style(self):
        text = "we studied gut microbiota in colorectal cancer patients"
        assert _find_disease_phrase(text) == "colorectal cancer"

    def test_does_not_swallow_unrelated_preceding_clause(self):
        """Regression test: a naive unbounded regex would capture the whole
        clause preceding "patients" (e.g. "gut microbiota in colorectal
        cancer") instead of just the disease name."""
        text = "we studied gut microbiota in colorectal cancer patients compared with healthy controls"
        assert _find_disease_phrase(text) == "colorectal cancer"

    def test_excludes_methodology_verbs_from_captured_phrase(self):
        text = "we recruited rheumatoid arthritis patients from three hospitals"
        assert _find_disease_phrase(text) == "rheumatoid arthritis"

    def test_multi_word_modifier_disease_names(self):
        text = "samples were collected from non-alcoholic fatty liver disease patients"
        assert _find_disease_phrase(text) == "non-alcoholic fatty liver disease"

    def test_numeric_modifier_disease_names(self):
        text = "this study examined type 2 diabetes patients versus healthy controls"
        assert _find_disease_phrase(text) == "type 2 diabetes"

    def test_returns_none_when_no_disease_phrase_present(self):
        assert _find_disease_phrase("healthy volunteers were recruited") is None


class TestHeuristicPayloadFromText:
    def test_empty_text_returns_empty_dict(self):
        assert _heuristic_payload_from_text("") == {}
        assert _heuristic_payload_from_text("   ") == {}

    def test_detects_human_host(self):
        payload = _heuristic_payload_from_text("We recruited 30 patients with IBD.")
        assert payload["host_species_raw"] == "human"

    def test_detects_mouse_host(self):
        payload = _heuristic_payload_from_text("Mice were fed a high-fat diet.")
        assert payload["host_species_raw"] == "mouse"

    def test_mouse_host_wins_over_generic_controls_wording(self):
        """Regression test: "controls" is species-ambiguous (animal studies
        use it too, e.g. "wild-type controls") and must not outrank an
        explicit mouse/rat mention in the same text."""
        payload = _heuristic_payload_from_text(
            "Mice were compared to wild-type controls fed a high-fat diet."
        )
        assert payload["host_species_raw"] == "mouse"

    def test_detects_fecal_body_site(self):
        payload = _heuristic_payload_from_text("Stool samples were collected.")
        assert payload["body_site_raw"] == "fecal samples"

    def test_detects_disease_phrase(self):
        payload = _heuristic_payload_from_text(
            "We studied patients with chronic kidney disease over one year."
        )
        assert "disease" in (payload["condition_raw"] or "")

    def test_detects_named_condition_keyword(self):
        payload = _heuristic_payload_from_text("Subjects had type 2 diabetes.")
        assert payload["condition_raw"] == "diabetes"

    def test_disease_name_wins_over_healthy_comparator_wording(self):
        """Regression test: when a paper compares a named disease group
        against healthy controls, the disease name must be extracted, not
        "healthy" - "healthy" only describes the comparator arm. Found via
        docs/BUGSIGDB_ACCURACY_BENCHMARK.md: BioAnalyzer was predicting
        "healthy" for papers BugSigDB curators had coded as Parkinson's
        disease, IBS, etc., because the disease-name regex previously only
        tried "patients with X" phrasing and gave up to "healthy" before
        trying the short keyword list."""
        payload = _heuristic_payload_from_text(
            "Parkinson disease patients were compared to healthy controls."
        )
        assert payload["condition_raw"] == "parkinson disease"

    def test_short_keyword_wins_over_healthy_when_regex_phrase_not_found(self):
        payload = _heuristic_payload_from_text(
            "Alzheimer patients and healthy controls were enrolled."
        )
        assert payload["condition_raw"] == "alzheimer"

    def test_detects_16s_sequencing(self):
        payload = _heuristic_payload_from_text("16S rRNA gene sequencing was used.")
        assert payload["sequencing_type_raw"] == "16S rRNA gene sequencing"

    def test_detects_shotgun_sequencing(self):
        payload = _heuristic_payload_from_text("Shotgun metagenomic sequencing.")
        assert payload["sequencing_type_raw"] == "shotgun metagenomics"

    @pytest.mark.parametrize(
        "text, raw",
        [
            ("18S rRNA genes were sequenced.", "18S rRNA gene sequencing"),
            ("Fungal ITS2 amplicons were sequenced.", "ITS amplicon sequencing"),
            ("Bifidobacteria were quantified by qPCR.", "qPCR"),
        ],
    )
    def test_detects_other_bugsigdb_methods(self, text, raw):
        payload = _heuristic_payload_from_text(text)
        assert payload["sequencing_type_raw"] == raw

    def test_its_pronoun_is_not_its_sequencing(self):
        payload = _heuristic_payload_from_text(
            "The cohort and its controls were followed up."
        )
        assert payload["sequencing_type_raw"] is None

    def test_extracts_sample_size_from_n_equals(self):
        payload = _heuristic_payload_from_text("A total of n=42 were enrolled.")
        assert payload["sample_size_raw"] == 42

    def test_extracts_sample_size_from_mention(self):
        payload = _heuristic_payload_from_text("We enrolled 25 patients in total.")
        assert payload["sample_size_raw"] == 25

    def test_marks_source_as_heuristic(self):
        payload = _heuristic_payload_from_text("Some text about humans.")
        assert payload["_source"] == "heuristic"

    def test_detects_differential_abundance_signal(self):
        payload = _heuristic_payload_from_text(
            "Bacteroides was significantly enriched in cases vs controls."
        )
        assert payload["has_differential_abundance"] is True
        assert payload["differential_abundance_confidence"] > 0


class TestBuildCurationSummary:
    def test_includes_present_fields_only(self):
        field_results = {
            "condition": {"status": "PRESENT", "value": "IBD"},
            "host_species": {"status": "PRESENT", "value": "Homo sapiens"},
            "body_site": {"status": "ABSENT", "value": ""},
        }
        summary = _build_curation_summary(field_results)
        assert "Condition: IBD." in summary
        assert "Host: Homo sapiens." in summary
        assert "Body site" not in summary

    def test_empty_field_results_returns_empty_string(self):
        assert _build_curation_summary({}) == ""


class TestPostprocessFieldResults:
    def test_patches_absent_host_species_when_text_mentions_humans(self):
        field_results = {
            "host_species": {
                "value": "",
                "status": "ABSENT",
                "confidence": 0.0,
            }
        }
        result = _postprocess_field_results(
            field_results, "30 patients were enrolled in this study."
        )
        assert result["host_species"]["status"] == "PRESENT"
        assert result["host_species"]["value"] == "Homo sapiens"
        assert result["host_species"]["ontology_id"] == "NCBITaxon:9606"

    def test_leaves_present_host_species_untouched(self):
        field_results = {
            "host_species": {
                "value": "Mus musculus",
                "status": "PRESENT",
                "confidence": 0.9,
                "ontology_id": "NCBITaxon:10090",
            }
        }
        result = _postprocess_field_results(field_results, "patients with disease")
        assert result["host_species"]["value"] == "Mus musculus"

    def test_no_change_when_no_human_mention(self):
        field_results = {
            "host_species": {"value": "", "status": "ABSENT", "confidence": 0.0}
        }
        result = _postprocess_field_results(field_results, "bacterial culture media")
        assert result["host_species"]["status"] == "ABSENT"

    def test_does_not_force_human_when_text_mentions_mouse(self):
        """Regression test: an ABSENT host_species must not get force-patched
        to "Homo sapiens" just because the text says "controls" - mouse/rat
        studies use that word too, and an explicit animal mention in the same
        text should block the human-assumption patch."""
        field_results = {
            "host_species": {"value": "", "status": "ABSENT", "confidence": 0.0}
        }
        result = _postprocess_field_results(
            field_results,
            "Mice were compared to wild-type controls fed a high-fat diet.",
        )
        assert result["host_species"]["status"] == "ABSENT"

    def test_handles_missing_field_keys_gracefully(self):
        result = _postprocess_field_results({}, "patients with disease")
        assert isinstance(result, dict)

    def test_fills_absent_condition_from_disease_phrase(self):
        field_results = {
            "condition": {"value": "", "status": "ABSENT", "confidence": 0.0}
        }
        result = _postprocess_field_results(
            field_results, "patients with rheumatoid arthritis were enrolled"
        )
        # BugSigDB's label for MONDO:0008383 (bugsigdb_vocabulary.py)
        assert result["condition"]["value"] == "Rheumatoid arthritis"
        assert result["condition"]["status"] != "ABSENT"

    def test_does_not_clobber_a_present_condition_with_a_shorter_unrelated_phrase(
        self,
    ):
        """Regression test: the postprocess step used to unconditionally
        overwrite a PRESENT condition whenever ANY "patients with X" phrase
        appeared anywhere in the text - a comorbidity mentioned once in
        passing (e.g. an exclusion-criteria aside) could clobber a perfectly
        good, more specific LLM extraction. It should now only override when
        the newly found phrase is more specific (longer) than what's already
        there."""
        field_results = {
            "condition": {
                "value": "colorectal cancer",
                "status": "PRESENT",
                "confidence": 0.9,
                "ontology_id": "MONDO:0005575",
            }
        }
        # "diabetes" (found via the unrelated aside) is shorter than the
        # existing "colorectal cancer" - must not overwrite.
        result = _postprocess_field_results(
            field_results,
            "colorectal cancer diagnosis was confirmed via colonoscopy. "
            "Notably, one patient with diabetes was excluded from the cohort.",
        )
        assert result["condition"]["value"] == "colorectal cancer"

    def test_upgrades_present_condition_to_a_more_specific_phrase(self):
        field_results = {
            "condition": {"value": "cancer", "status": "PRESENT", "confidence": 0.5}
        }
        result = _postprocess_field_results(
            field_results, "patients with colorectal cancer were recruited"
        )
        assert result["condition"]["value"] == "Colorectal cancer"

    def test_does_not_replace_a_non_disease_condition_with_an_unrelated_disease(
        self,
    ):
        """BugSigDB's Condition is the factor the compared groups differ by,
        often not a disease. A "patients with X" phrase elsewhere in the
        paper is not a more specific version of "diet" and must not
        replace it, even though it is longer."""
        field_results = {
            "condition": {"value": "diet", "status": "PRESENT", "confidence": 0.8}
        }
        result = _postprocess_field_results(
            field_results,
            "Patients with ulcerative colitis were randomised to two diets.",
        )
        assert result["condition"]["value"] == "diet"

    def test_condition_upgrade_recomputes_mapping_tier_not_stale_auto(self):
        """CRITICAL-adjacent regression: this branch swaps in a NEW
        ontology_id (from the newly-found, more specific disease phrase) but
        used to leave whatever mapping_tier was already in the dict
        untouched. If the OLD ontology_id had legitimately earned "auto",
        that label would silently carry over onto the NEW ontology_id, which
        tier_for() never actually graded - the same "auto"-tier safety
        invariant as the heuristic-fallback issue, via a second path.
        mapping_tier must be recomputed for the new term, not inherited."""
        from app.normalization.types import NormalizedTerm

        field_results = {
            "condition": {
                "value": "cancer",
                "status": "PRESENT",
                "confidence": 0.5,
                "ontology_id": "MONDO:OLD-FAKE-EXACT-MATCH",
                "mapping_tier": "auto",
                "mapping_candidates": [],
            }
        }
        # A live/ambiguous-lookup-style term (confidence < 1.0) can never
        # legitimately grade "auto" - see tiering.py::ground()'s early
        # mapping_confidence check, which never touches the ontology store.
        new_term = NormalizedTerm(
            label="colorectal cancer",
            ontology_id="MONDO:NEW-LIVE-LOOKUP",
            status="PRESENT",
            mapping_confidence=0.6,
        )
        with patch(
            "app.services.bugsigdb_analyzer.field_extraction.normalize_condition",
            return_value=new_term,
        ):
            result = _postprocess_field_results(
                field_results, "patients with colorectal cancer were recruited"
            )

        assert result["condition"]["ontology_id"] == "MONDO:NEW-LIVE-LOOKUP"
        assert result["condition"]["mapping_tier"] == "review"


class TestFieldResultsFromUnifiedPayload:
    def test_maps_all_five_fields(self):
        payload = {
            "host_species_raw": "human",
            "body_site_raw": "fecal samples",
            "condition_raw": "diabetes",
            "sequencing_type_raw": "16S rRNA gene sequencing",
            "sample_size_raw": 42,
        }
        results = _field_results_from_unified_payload(payload)
        assert set(results.keys()) == {
            "host_species",
            "body_site",
            "condition",
            "sequencing_type",
            "sample_size",
        }
        assert results["host_species"]["status"] == "PRESENT"

    def test_heuristic_source_caps_confidence(self):
        payload = {
            "host_species_raw": "human",
            "_source": "heuristic",
        }
        results = _field_results_from_unified_payload(payload)
        if results["host_species"]["status"] == "PRESENT":
            assert results["host_species"]["confidence"] <= 0.75
        elif results["host_species"]["status"] == "PARTIALLY_PRESENT":
            assert results["host_species"]["confidence"] <= 0.60

    def test_empty_payload_yields_all_absent(self):
        results = _field_results_from_unified_payload({})
        for field in results.values():
            assert field["status"] == "ABSENT"

    def test_sequencing_type_is_a_bugsigdb_value(self):
        payload = {"sequencing_type_raw": "shotgun metagenomic sequencing"}
        results = _field_results_from_unified_payload(payload)
        assert results["sequencing_type"]["value"] == "WMS"
        assert results["sequencing_type"]["status"] == "PRESENT"

    def test_sequencing_type_without_bugsigdb_value_keeps_raw(self):
        payload = {"sequencing_type_raw": "RNA-seq metatranscriptomics"}
        seq = _field_results_from_unified_payload(payload)["sequencing_type"]
        assert seq["value"] == ""
        assert seq["status"] == "PARTIALLY_PRESENT"
        assert seq["raw"] == "RNA-seq metatranscriptomics"
        assert seq["reason_if_missing"] == ""

    def test_heuristic_source_downgrades_auto_tier_to_review(self):
        """CRITICAL (docs/CRITICAL_HIGH_ISSUES.md): a regex keyword match
        never runs the LLM verification step the "auto" tier (which skips
        curator review) depends on - the heuristic path must never reach it,
        even when the raw guess happens to be an exact static-dict match."""
        payload = {
            "host_species_raw": "human",
            "_source": "heuristic",
        }
        results = _field_results_from_unified_payload(payload)
        assert results["host_species"]["mapping_tier"] == "review"

    def test_llm_source_keeps_auto_tier(self):
        """Sanity check for the fix above: a non-heuristic payload with the
        same exact-match value must still be allowed to reach "auto" - the
        fix downgrades only heuristic-sourced fields, not every field."""
        payload = {"host_species_raw": "human"}
        results = _field_results_from_unified_payload(payload)
        assert results["host_species"]["mapping_tier"] == "auto"


_EVIDENCE = (
    "METHODS: We enrolled 40 patients with celiac disease and 38 healthy controls."
)


class TestConditionEvidenceAndProvenance:
    """The extraction prompt asks for condition_comparison / conditions /
    condition_evidence / condition_confidence. They are carried on the
    condition FieldDict, and "auto" (no curator review) requires evidence."""

    def _payload(self, **overrides):
        payload = {
            "condition_comparison": "celiac disease patients vs healthy controls",
            "conditions": ["celiac disease", "gluten-free diet adherence"],
            "condition_raw": "celiac disease",
            "condition_evidence": _EVIDENCE,
            "condition_confidence": 1.0,
        }
        payload.update(overrides)
        return payload

    def test_carries_comparison_evidence_alternatives_and_confidence(self):
        cond = _field_results_from_unified_payload(self._payload())["condition"]
        assert cond["value"] == "Celiac disease"
        assert cond["comparison"] == "celiac disease patients vs healthy controls"
        assert cond["evidence"] == _EVIDENCE
        assert cond["alternatives"] == ["celiac disease", "gluten-free diet adherence"]
        assert all(isinstance(a, str) for a in cond["alternatives"])
        assert cond["llm_confidence"] == 1.0
        assert cond["source"] == "llm"
        # Evidence-backed, confident exact match may still be auto-accepted.
        assert cond["mapping_tier"] == "auto"
        # Existing keys are untouched.
        for key in (
            "value",
            "status",
            "confidence",
            "ontology_id",
            "mapping_confidence",
            "reason_if_missing",
            "mapping_tier",
            "mapping_candidates",
            "raw",
        ):
            assert key in cond

    def test_missing_new_keys_do_not_break_and_cap_tier(self):
        """An older-style payload (condition_raw only) still maps, but
        without evidence it can no longer skip curator review."""
        cond = _field_results_from_unified_payload({"condition_raw": "celiac disease"})[
            "condition"
        ]
        assert cond["value"] == "Celiac disease"
        assert cond["status"] == "PRESENT"
        assert cond["evidence"] == ""
        assert cond["comparison"] == ""
        assert cond["alternatives"] == ["celiac disease"]
        assert cond["llm_confidence"] is None
        assert cond["mapping_tier"] == "review"

    @pytest.mark.parametrize("bad_evidence", [None, "", "   ", 42])
    def test_no_evidence_caps_tier_at_review(self, bad_evidence):
        cond = _field_results_from_unified_payload(
            self._payload(condition_evidence=bad_evidence)
        )["condition"]
        assert cond["evidence"] == ""
        assert cond["mapping_tier"] == "review"

    @pytest.mark.parametrize("low", [0.4, 0.2, 0.0, "0.49"])
    def test_low_llm_confidence_caps_tier_at_review(self, low):
        cond = _field_results_from_unified_payload(
            self._payload(condition_confidence=low)
        )["condition"]
        assert cond["mapping_tier"] == "review"

    @pytest.mark.parametrize("junk", ["high", None, True, float("nan"), [1]])
    def test_invalid_llm_confidence_is_none_and_caps_tier(self, junk):
        cond = _field_results_from_unified_payload(
            self._payload(condition_confidence=junk)
        )["condition"]
        assert cond["llm_confidence"] is None
        assert cond["mapping_tier"] == "review"

    def test_llm_confidence_is_clamped(self):
        cond = _field_results_from_unified_payload(
            self._payload(condition_confidence=7)
        )["condition"]
        assert cond["llm_confidence"] == 1.0

    def test_cap_only_affects_condition(self):
        results = _field_results_from_unified_payload(
            self._payload(host_species_raw="human", condition_evidence=None)
        )
        assert results["condition"]["mapping_tier"] == "review"
        assert results["host_species"]["mapping_tier"] == "auto"

    def test_condition_raw_falls_back_to_first_condition(self):
        cond = _field_results_from_unified_payload(
            self._payload(condition_raw=None, conditions=["asthma", "season"])
        )["condition"]
        assert cond["value"] == "Asthma"
        assert cond["alternatives"] == ["asthma", "season"]

    def test_condition_raw_kept_first_and_alternatives_deduplicated(self):
        cond = _field_results_from_unified_payload(
            self._payload(
                condition_raw="celiac disease",
                conditions=["season", "Celiac disease", "", None, 3, "season"],
            )
        )["condition"]
        assert cond["value"] == "Celiac disease"
        assert cond["alternatives"] == ["celiac disease", "season"]

    def test_conditions_given_as_a_string(self):
        cond = _field_results_from_unified_payload(
            self._payload(condition_raw=None, conditions="asthma")
        )["condition"]
        assert cond["value"] == "Asthma"
        assert cond["alternatives"] == ["asthma"]

    def test_overlong_evidence_is_truncated(self):
        cond = _field_results_from_unified_payload(
            self._payload(condition_evidence="METHODS: " + "x" * 1000)
        )["condition"]
        assert len(cond["evidence"]) <= 300
        assert cond["evidence"].endswith("...")

    def test_absent_condition_still_carries_evidence(self):
        """A purely descriptive study: condition null, evidence says why."""
        cond = _field_results_from_unified_payload(
            self._payload(
                condition_raw=None,
                conditions=[],
                condition_evidence="METHODS: We describe the gut microbiota of 20 adults.",
            )
        )["condition"]
        assert cond["status"] == "ABSENT"
        assert cond["evidence"].startswith("METHODS:")
        assert cond["alternatives"] == []

    def test_llm_payload_marks_every_field_source_llm(self):
        results = _field_results_from_unified_payload(self._payload())
        assert {f["source"] for f in results.values()} == {"llm"}

    def test_heuristic_payload_marks_every_field_and_caps_tier(self):
        payload = _heuristic_payload_from_text(
            "Fecal samples from 40 patients with rheumatoid arthritis were "
            "analysed by 16S rRNA gene sequencing."
        )
        assert payload["_source"] == "heuristic"
        results = _field_results_from_unified_payload(payload)
        assert {f["source"] for f in results.values()} == {"heuristic"}
        assert all(f["mapping_tier"] != "auto" for f in results.values())
        # Even an exact vocabulary match from the regex fallback is reviewed.
        assert results["condition"]["value"] == "Rheumatoid arthritis"
        assert results["condition"]["mapping_tier"] == "review"


class TestPostprocessConditionProvenance:
    def test_regex_fill_is_marked_and_never_auto(self):
        """Rheumatoid arthritis is an exact vocabulary match that the LLM
        path would grade "auto"; filled in by the regex it must be reviewed."""
        field_results = {
            "condition": {
                "value": "",
                "status": "ABSENT",
                "confidence": 0.0,
                "source": "llm",
                "evidence": "",
            }
        }
        result = _postprocess_field_results(
            field_results, "patients with rheumatoid arthritis were enrolled"
        )
        cond = result["condition"]
        assert cond["value"] == "Rheumatoid arthritis"
        assert cond["source"] == "regex"
        assert cond["mapping_tier"] == "review"

    def test_regex_upgrade_is_marked_and_never_auto(self):
        field_results = {
            "condition": {"value": "cancer", "status": "PRESENT", "confidence": 0.5}
        }
        result = _postprocess_field_results(
            field_results, "patients with colorectal cancer were recruited"
        )
        assert result["condition"]["value"] == "Colorectal cancer"
        assert result["condition"]["source"] == "regex"
        assert result["condition"]["mapping_tier"] == "review"

    @pytest.mark.parametrize(
        "current,text",
        [
            ("periodontitis", "patients with severe periodontitis were enrolled"),
            ("epilepsy", "patients with drug-resistant epilepsy were enrolled"),
            ("melanoma", "patients with stage iv melanoma were enrolled"),
            ("asthma", "patients with refractory asthma were enrolled"),
        ],
    )
    def test_qualifier_only_phrase_does_not_override_llm_value(self, current, text):
        """The prompt tells the LLM to drop severity/stage/resistance
        qualifiers; the regex must not add them back as "more specific"."""
        field_results = {
            "condition": {
                "value": current,
                "status": "PRESENT",
                "confidence": 0.85,
                "source": "llm",
            }
        }
        result = _postprocess_field_results(field_results, text)
        assert result["condition"]["value"] == current
        assert result["condition"]["source"] == "llm"

    def test_regex_does_not_touch_an_untouched_llm_condition(self):
        field_results = {
            "condition": {
                "value": "Celiac disease",
                "status": "PRESENT",
                "confidence": 0.85,
                "mapping_tier": "auto",
                "source": "llm",
            }
        }
        result = _postprocess_field_results(
            field_results, "Biopsies were taken from children with celiac disease."
        )
        assert result["condition"]["mapping_tier"] == "auto"
        assert result["condition"]["source"] == "llm"

    def test_host_species_patch_is_marked_regex(self):
        field_results = {
            "host_species": {"value": "", "status": "ABSENT", "confidence": 0.0}
        }
        result = _postprocess_field_results(field_results, "40 participants")
        assert result["host_species"]["value"] == "Homo sapiens"
        assert result["host_species"]["source"] == "regex"


class TestAvgConfidence:
    def test_averages_confidence_values(self):
        field_results = {
            "a": {"confidence": 1.0},
            "b": {"confidence": 0.0},
        }
        assert _avg_confidence(field_results) == 0.5

    def test_empty_returns_zero(self):
        assert _avg_confidence({}) == 0.0


class TestResolveDiffAbundance:
    def test_uses_payload_values_when_present(self):
        payload = {
            "has_differential_abundance": True,
            "differential_abundance_confidence": 0.8,
        }
        has_da, conf = _resolve_diff_abundance(payload, "irrelevant fallback text")
        assert has_da is True
        assert conf == 0.8

    def test_falls_back_to_heuristic_on_bad_payload_types(self):
        payload = {
            "has_differential_abundance": True,
            "differential_abundance_confidence": "not-a-number",
        }
        has_da, conf = _resolve_diff_abundance(
            payload, "Species X was significantly enriched, p<0.01."
        )
        assert isinstance(has_da, bool)
        assert isinstance(conf, float)


class TestExtractYear:
    def test_extracts_four_digit_year(self):
        assert extract_year("2023 Jan 15") == 2023

    def test_extracts_year_from_1900s(self):
        assert extract_year("1998-05-01") == 1998

    def test_returns_none_when_no_year_found(self):
        assert extract_year("no date here") is None

    def test_handles_non_string_input(self):
        assert extract_year(2021) == 2021
        assert extract_year(None) is None


class TestCreateEmptyFieldResult:
    def test_returns_safe_absent_result(self):
        result = create_empty_field_result("host_species")
        assert result["status"] == "ABSENT"
        assert result["confidence"] == 0.0
        assert result["reason_if_missing"] == "Analysis failed or timed out"


class TestDetectDifferentialAbundance:
    def test_empty_text_returns_false(self):
        has_da, conf = detect_differential_abundance("")
        assert has_da is False
        assert conf == 0.0

    def test_strong_signal_detected(self):
        has_da, conf = detect_differential_abundance(
            "Bacteroides was significantly enriched and Firmicutes depleted, FDR < 0.05."
        )
        assert has_da is True
        assert conf >= 0.6

    def test_weak_signal_alone_not_classified_as_differential(self):
        has_da, conf = detect_differential_abundance(
            "We measured relative abundance and community structure."
        )
        assert has_da is False
        assert 0.0 < conf < 0.6

    def test_no_signal_returns_zero_confidence(self):
        has_da, conf = detect_differential_abundance("This text has no relevant terms.")
        assert has_da is False
        assert conf == 0.0

    def test_score_is_clamped_to_valid_range(self):
        has_da, conf = detect_differential_abundance(
            "significantly different, enriched, depleted, upregulated, downregulated, "
            "FDR, adjusted p-value, compared to, versus, increase, decrease, "
            "differential abundance " * 3
        )
        assert 0.0 <= conf <= 1.0


def _make_mock_retriever(
    title="A Test Paper", abstract="Abstract about 30 human patients.", full_text=""
):
    retriever = MagicMock()
    retriever.get_texts_for_analysis_async = AsyncMock(
        return_value={
            "title": title,
            "abstract": abstract,
            "full_text": full_text,
            "publication_date": "2023-05-01",
            "journal": "Test Journal",
            "authors": ["A. Author"],
        }
    )
    return retriever


def _make_mock_cache_manager(cached_result=None, cache_valid=False):
    cache_manager = MagicMock()
    cache_manager.get_analysis_result.return_value = cached_result
    cache_manager.is_cache_valid.return_value = cache_valid
    cache_manager.store_analysis_result.return_value = None
    return cache_manager


def _make_mock_unified_qa(json_text='{"host_species_raw": "human"}'):
    qa = MagicMock()
    qa.chat = AsyncMock(return_value={"text": json_text})
    return qa


@pytest.mark.asyncio
class TestAnalyzePaperSimple:
    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_full_pipeline_on_cache_miss(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager(cached_result=None)
        mock_get_retriever.return_value = _make_mock_retriever()
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_simple("12345678")

        assert result is not None
        assert result["pmid"] == "12345678"
        assert result["title"] == "A Test Paper"
        assert result["fields"]["host_species"]["status"] == "PRESENT"
        assert "curation_summary" in result
        assert result["model_used"]

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_valid_good_quality_cache_without_calling_llm(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        cached = {
            "timestamp": "2024-01-01T00:00:00",
            "analysis_data": {
                "pmid": "12345678",
                "fields": {"host_species": {"status": "PRESENT"}},
            },
        }
        mock_get_cache.return_value = _make_mock_cache_manager(
            cached_result=cached, cache_valid=True
        )
        mock_retriever = _make_mock_retriever()
        mock_get_retriever.return_value = mock_retriever
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_simple("12345678")

        assert result == cached["analysis_data"]
        mock_retriever.get_texts_for_analysis_async.assert_not_called()

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_recomputes_when_cache_is_low_quality(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        cached = {
            "timestamp": "2024-01-01T00:00:00",
            "analysis_data": {
                "pmid": "12345678",
                "fields": {
                    key: {"status": "ABSENT"}
                    for key in (
                        "host_species",
                        "body_site",
                        "condition",
                        "sequencing_type",
                        "sample_size",
                    )
                },
            },
        }
        mock_get_cache.return_value = _make_mock_cache_manager(
            cached_result=cached, cache_valid=True
        )
        mock_retriever = _make_mock_retriever()
        mock_get_retriever.return_value = mock_retriever
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_simple("12345678")

        mock_retriever.get_texts_for_analysis_async.assert_called_once()
        assert result["fields"]["host_species"]["status"] == "PRESENT"

    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever", return_value=None)
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_when_retriever_unavailable(
        self, mock_get_cache, mock_get_retriever
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        result = await analyze_paper_simple("12345678")
        assert result is None

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_when_no_title_or_abstract(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(title="", abstract="")
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_simple("12345678")

        assert result is None

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_falls_back_to_heuristic_on_empty_llm_payload(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(
            abstract="A study of 50 patients with diabetes using 16S rRNA sequencing."
        )
        mock_get_qa.return_value = _make_mock_unified_qa(json_text="not valid json")

        result = await analyze_paper_simple("12345678")

        assert result is not None
        assert result["fields"]["host_species"]["status"] == "PRESENT"
        # CRITICAL (docs/CRITICAL_HIGH_ISSUES.md): this is the exact scenario
        # that used to reach mapping_tier="auto" purely from a keyword match
        # ("patients") with the LLM never having run at all - end-to-end
        # proof through the real public entry point, not just the internal
        # helper functions.
        assert result["fields"]["host_species"]["mapping_tier"] == "review"

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=True)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_in_bugsigdb_true_even_when_field_extraction_fails(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        """A PMID present in BugSigDB must report in_bugsigdb=True regardless
        of whether curation-field extraction itself succeeds - the two are
        independent facts about the paper. Reuses the empty/invalid LLM
        payload setup that forces the heuristic-fallback extraction path."""
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(
            abstract="A study of 50 patients with diabetes using 16S rRNA sequencing."
        )
        mock_get_qa.return_value = _make_mock_unified_qa(json_text="not valid json")

        result = await analyze_paper_simple("12345678")

        assert result is not None
        assert result["in_bugsigdb"] is True

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_force_refresh_bypasses_valid_cache(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        cached = {
            "timestamp": "2024-01-01T00:00:00",
            "analysis_data": {"pmid": "12345678", "fields": {}},
        }
        mock_get_cache.return_value = _make_mock_cache_manager(
            cached_result=cached, cache_valid=True
        )
        mock_retriever = _make_mock_retriever()
        mock_get_retriever.return_value = mock_retriever
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_simple("12345678", force_refresh=True)

        mock_retriever.get_texts_for_analysis_async.assert_called_once()
        assert result["pmid"] == "12345678"

    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_on_unexpected_exception(self, mock_get_cache):
        mock_get_cache.side_effect = RuntimeError("boom")
        result = await analyze_paper_simple("12345678")
        assert result is None


@pytest.mark.asyncio
class TestAnalyzePaperWithRag:
    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_use_rag_false_still_produces_result(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever()
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_with_rag("12345678", use_rag=False)

        assert result is not None
        assert result["pmid"] == "12345678"
        assert result["rag_enabled"] is False

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_short_full_text_skips_chunking_but_still_succeeds(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(full_text="short")
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_with_rag("12345678", use_rag=True)

        assert result is not None
        assert result["rag_enabled"] is True

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=True)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_in_bugsigdb_true_even_when_field_extraction_fails(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        """Same independence guarantee as the v1 pipeline: a PMID present in
        BugSigDB reports in_bugsigdb=True regardless of extraction outcome.
        Also doubles as the v2/RAG pipeline's end-to-end proof for the
        CRITICAL auto-tier fix (docs/CRITICAL_HIGH_ISSUES.md): invalid LLM
        JSON forces the heuristic fallback on the default mock abstract
        ("...30 human patients."), which must not reach mapping_tier="auto"."""
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(full_text="short")
        mock_get_qa.return_value = _make_mock_unified_qa(json_text="not valid json")

        result = await analyze_paper_with_rag("12345678", use_rag=True)

        assert result is not None
        assert result["in_bugsigdb"] is True
        assert result["fields"]["host_species"]["mapping_tier"] == "review"

    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever", return_value=None)
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_when_retriever_unavailable(
        self, mock_get_cache, mock_get_retriever
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        result = await analyze_paper_with_rag("12345678")
        assert result is None

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_when_no_content(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever(title="", abstract="")
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_with_rag("12345678")

        assert result is None

    @patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
    @patch("app.services.bugsigdb_analyzer.get_unified_qa")
    @patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_rag_config_as_plain_dict(
        self, mock_get_cache, mock_get_retriever, mock_get_qa, mock_in_bugsigdb
    ):
        mock_get_cache.return_value = _make_mock_cache_manager()
        mock_get_retriever.return_value = _make_mock_retriever()
        mock_get_qa.return_value = _make_mock_unified_qa()

        result = await analyze_paper_with_rag(
            "12345678", rag_config={"enabled": True, "rerank_method": "keyword"}
        )

        assert result is not None
        assert result["rag_config_used"]["rerank_method"] == "keyword"

    @patch("app.services.bugsigdb_analyzer.get_cache_manager")
    async def test_returns_none_on_unexpected_exception(self, mock_get_cache):
        mock_get_cache.side_effect = RuntimeError("boom")
        result = await analyze_paper_with_rag("12345678")
        assert result is None


class TestNonObjectAndNonStringLLMOutput:
    """Regression: valid-but-wrong-shape JSON from the LLM crashed the paper.

    `_parse_json_object` returned whatever json.loads gave (list/str/int), and
    `payload["_source"] = ...` then raised TypeError; list/number values in
    `*_raw` fields raised TypeError inside the normalizers.
    """

    @pytest.mark.parametrize("raw", ['"n/a"', "42", "true", "null", "[1, 2]"])
    def test_non_object_json_yields_empty_payload(self, raw):
        assert _parse_json_object(raw) == {}

    def test_object_inside_array_is_recovered(self):
        assert _parse_json_object('[{"host_species_raw": "human"}]') == {
            "host_species_raw": "human"
        }

    def test_list_and_number_raw_values_are_coerced_not_crashing(self):
        from app.services.bugsigdb_analyzer.field_extraction import (
            _field_results_from_unified_payload,
        )

        fields = _field_results_from_unified_payload(
            {
                "host_species_raw": ["human", "mouse"],
                "body_site_raw": ["feces"],
                "condition_raw": ["Crohn's disease", "ulcerative colitis"],
                "sequencing_type_raw": ["16S rRNA"],
                "sample_size_raw": 120,
            }
        )
        # Same as the prompt's string forms: "human and mouse", conditions[0].
        expected = _field_results_from_unified_payload(
            {
                "host_species_raw": "human and mouse",
                "body_site_raw": "feces",
                "condition_raw": "Crohn's disease",
                "sequencing_type_raw": "16S rRNA",
                "sample_size_raw": "120",
            }
        )
        for key in ("host_species", "body_site", "condition", "sequencing_type"):
            assert fields[key]["value"] == expected[key]["value"], key
            assert fields[key]["status"] == expected[key]["status"], key
        assert fields["sample_size"]["value"] == "120"

    @pytest.mark.parametrize("junk", [True, {"a": 1}, [], [None, ""]])
    def test_valueless_raw_values_become_absent(self, junk):
        from app.services.bugsigdb_analyzer.field_extraction import (
            _field_results_from_unified_payload,
        )

        fields = _field_results_from_unified_payload({"host_species_raw": junk})
        assert fields["host_species"]["status"] == "ABSENT"


class TestHumanHostOverrideGuard:
    """Regression: the "assume human" override only checked for mouse/rat, so a
    study of another animal that mentions "controls"/"subjects" got Homo
    sapiens (PRESENT, NCBITaxon:9606) when the LLM left host ABSENT."""

    ABSENT = {
        "host_species": {
            "value": "",
            "status": "ABSENT",
            "confidence": 0.0,
            "mapping_tier": "none",
        }
    }

    @pytest.mark.parametrize(
        "text",
        [
            "Zebrafish larvae were reared; control groups were compared.",
            "Weaned piglets and control subjects were sampled.",
            "Faecal samples from guinea pigs and controls were sequenced.",
            "Broiler chickens were compared with control birds.",
            "Rhesus macaques and control animals were studied.",
            "Golden hamsters were infected; controls were mock-treated.",
        ],
    )
    def test_non_human_studies_are_not_forced_to_human(self, text):
        result = _postprocess_field_results(dict(self.ABSENT), text)
        assert result["host_species"]["status"] == "ABSENT"

    def test_human_override_is_review_tier_not_ungrounded(self):
        result = _postprocess_field_results(
            dict(self.ABSENT), "30 patients and 20 healthy controls were enrolled."
        )
        host = result["host_species"]
        assert host["value"] == "Homo sapiens"
        assert host["ontology_id"] == "NCBITaxon:9606"
        assert host["mapping_tier"] == "review"

    @pytest.mark.parametrize(
        "text",
        [
            # Food, pet and disease words must not block the human fallback:
            # recall on human studies matters more for this tool.
            "Participants who ate chicken and drank cow's milk were compared "
            "with controls.",
            "Dog ownership was recorded for all patients.",
            "Patients hospitalised during the swine flu pandemic were enrolled.",
            "Unlike murine models, our 40 human subjects showed no change.",
        ],
    )
    def test_human_studies_mentioning_animals_keep_the_fallback(self, text):
        result = _postprocess_field_results(dict(self.ABSENT), text)
        assert result["host_species"]["value"] == "Homo sapiens"

    def test_patients_in_text_without_animals_still_patched(self):
        result = _postprocess_field_results(
            dict(self.ABSENT), "Stool from volunteers was sequenced."
        )
        assert result["host_species"]["value"] == "Homo sapiens"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("We enrolled subjects (n = 1,234) and used 16S.", 1234),
        ("A cohort of 1,234 participants and 20 controls.", 1234),
        ("Twelve patients (n = 12) were sequenced.", 12),
        # A well-formed comma number is read whole at any size (it used to be
        # cut to its first group, 129); plain digit runs keep the 5-digit cap.
        ("Population-based cohort (n = 129,155) and 40 patients.", 129155),
    ],
)
def test_heuristic_sample_size_keeps_thousands_separators(text, expected):
    """Regression: `\\d{1,5}\\b` read "n = 1,234" as 1 and "1,234 participants"
    as 234 in the regex fallback."""
    from app.services.bugsigdb_analyzer.field_extraction import (
        _heuristic_payload_from_text,
    )

    assert _heuristic_payload_from_text(text)["sample_size_raw"] == expected
