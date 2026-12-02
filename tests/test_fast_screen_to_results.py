"""scripts/eval/fast_screen_to_results.py: screen JSONL -> search-recall input."""

import importlib.util
import json
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "eval"
    / "fast_screen_to_results.py"
)
_spec = importlib.util.spec_from_file_location("fast_screen_to_results", _PATH)
conv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(conv)


def _record(**over):
    rec = {
        "pmid": "123",
        "status": "ok",
        "title": "T",
        "signature_present": True,
        "signature_confidence": 0.9,
        "is_review": False,
        "publication_types": ["Journal Article"],
        "hosts": [{"term": "humans", "species": "Homo sapiens"}],
        "body_sites": [{"term": "stool", "region": "gut"}],
        "conditions": [{"term": "delivery mode", "category": None}],
        "latency_s": 1.2,
    }
    rec.update(over)
    return rec


def test_convert_record_keeps_free_text_tags_and_coarse_levels():
    out = conv.convert_record(_record())
    assert out["pmid"] == "123"
    assert out["has_differential_abundance"] is True
    assert out["is_review"] is False
    body = out["fields"]["body_site"]
    assert body["status"] == "PRESENT" and body["value"] == "stool"
    assert body["tags"] == [{"label": "stool", "ontology_id": "", "region": "gut"}]
    assert out["fields"]["condition"]["tags"] == [
        {"label": "delivery mode", "ontology_id": "", "category": None}
    ]
    assert out["fields"]["host_species"]["tags"] == [
        {"label": "Homo sapiens", "ontology_id": ""}
    ]


def test_convert_record_skips_failed_and_marks_empty_fields_absent():
    assert conv.convert_record(_record(status="error")) is None
    out = conv.convert_record(_record(body_sites=[], hosts=[{"term": "mice"}]))
    assert out["fields"]["body_site"]["status"] == "ABSENT"
    assert out["fields"]["host_species"]["tags"][0]["label"] == "mice"


def test_main_round_trip(tmp_path):
    src = tmp_path / "run.jsonl"
    src.write_text(
        "\n".join(json.dumps(r) for r in [_record(), _record(pmid="9", status="error")])
        + "\n",
        encoding="utf-8",
    )
    dst = tmp_path / "results.json"
    assert conv.main(["x", str(src), str(dst)]) == 0
    data = json.loads(dst.read_text(encoding="utf-8"))
    assert [r["pmid"] for r in data] == ["123"]
