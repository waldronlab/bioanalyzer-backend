"""Convert `BioAnalyzer screen` JSONL output into the results.json shape that
`bugsigdb_ground_truth_benchmark.py search-recall` scores.

Fast screening has no ontology IDs (mapping is a separate offline step), so
every tag is free text: body-site tags keep the model's region, condition tags
its category, and host tags use the scientific name when the model gave one.
The signature flag and publication-type fields are carried over so the same
file can be scored against screening labels.

Usage:
  python scripts/eval/fast_screen_to_results.py run.jsonl results.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


def _field(tags: List[Dict[str, Any]]) -> Dict[str, Any]:
    first = tags[0]["label"] if tags else ""
    return {
        "status": "PRESENT" if tags else "ABSENT",
        "value": first,
        "ontology_id": "",
        "tags": tags,
    }


def convert_record(rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One screen JSONL record -> one analysis-style result (None if failed)."""
    if rec.get("status") != "ok":
        return None
    body = [
        {"label": s["term"], "ontology_id": "", "region": s.get("region")}
        for s in rec.get("body_sites") or []
        if s.get("term")
    ]
    cond = [
        {"label": c["term"], "ontology_id": "", "category": c.get("category")}
        for c in rec.get("conditions") or []
        if c.get("term")
    ]
    host = [
        {"label": h.get("species") or h["term"], "ontology_id": ""}
        for h in rec.get("hosts") or []
        if h.get("term") or h.get("species")
    ]
    return {
        "pmid": str(rec["pmid"]),
        "title": rec.get("title", ""),
        "fields": {
            "body_site": _field(body),
            "condition": _field(cond),
            "host_species": _field(host),
        },
        "has_differential_abundance": bool(rec.get("signature_present")),
        "differential_abundance_confidence": rec.get("signature_confidence"),
        "publication_types": rec.get("publication_types") or [],
        "is_review": bool(rec.get("is_review")),
        "processing_time": rec.get("latency_s"),
    }


def main(argv: List[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    records = [
        json.loads(line)
        for line in Path(argv[1]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    results = [r for r in (convert_record(rec) for rec in records) if r]
    Path(argv[2]).write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"{len(results)} of {len(records)} records converted")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
