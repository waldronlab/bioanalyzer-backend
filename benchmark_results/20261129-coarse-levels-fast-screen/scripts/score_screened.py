"""Signature flag vs Chloe's screening labels (Yes/No only), for the full
pipeline (results.json from 2026-11-25) and fast mode, with and without
excluding PubMed-indexed reviews. Publication types come from the fast run's
JSONL (fetched from PubMed for every paper).

usage: python3 score_screened.py full_results.json fast.jsonl labels.csv out.md
"""
import csv
import json
import sys

full_path, fast_path, labels_path, out_path = sys.argv[1:5]
labels = {r["PMID"]: r for r in csv.DictReader(open(labels_path, encoding="utf-8"))}
full = {str(r["pmid"]): r for r in json.load(open(full_path, encoding="utf-8"))}
fast = {}
for line in open(fast_path, encoding="utf-8"):
    r = json.loads(line)
    fast[str(r["pmid"])] = r
review = {p: bool(r.get("is_review")) for p, r in fast.items()}

systems = {
    "full pipeline": lambda p: bool(full.get(p, {}).get("has_differential_abundance")),
    "fast mode": lambda p: bool(fast.get(p, {}).get("signature_present")),
}


def pct(a, b):
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "n/a"


scored = [p for p, lab in labels.items() if lab["Contains signatures"] in ("Yes", "No")]
missing = [p for p in scored if p not in full or p not in fast or fast[p].get("status") != "ok"]
scored = [p for p in scored if p not in missing]
pos = [p for p in scored if labels[p]["Contains signatures"] == "Yes"]
neg = [p for p in scored if labels[p]["Contains signatures"] == "No"]
uncur = [p for p in pos if labels[p]["In BugSigDB dump"] == "no"]

out = [
    "# Signature flag vs screening labels",
    "",
    f"Scored papers (label Yes or No, present in both runs): {len(scored)} "
    f"({len(pos)} Yes, {len(neg)} No); left out for a missing result: {len(missing)}.",
    f"Reviews (PubMed publication type) among Yes: {sum(review.get(p, False) for p in pos)}, "
    f"among No: {sum(review.get(p, False) for p in neg)}.",
    "",
    "| system | reviews excluded | recall (Yes flagged) | false positives (No flagged) | precision | Yes not in BugSigDB flagged |",
    "|---|---|---|---|---|---|",
]
for name, flag in systems.items():
    for excl in (False, True):
        f = (lambda p, flag=flag, excl=excl: flag(p) and not (excl and review.get(p, False)))
        tp = sum(f(p) for p in pos)
        fp = sum(f(p) for p in neg)
        out.append(
            f"| {name} | {'yes' if excl else 'no'} | {pct(tp, len(pos))} | {pct(fp, len(neg))} "
            f"| {pct(tp, tp + fp)} | {pct(sum(f(p) for p in uncur), len(uncur))} |"
        )
agree = sum(systems["full pipeline"](p) == systems["fast mode"](p) for p in scored)
out += ["", f"Full pipeline and fast mode agree on {pct(agree, len(scored))} of scored papers."]
open(out_path, "w", encoding="utf-8").write("\n".join(out) + "\n")
print("\n".join(out))
