"""Summarise same-day `screen` runs of two prompt versions as Markdown.

usage: python3 summarize.py --dir DIR --labels labels.csv --full-results results.json \
         --bugsigdb meconium_table.csv [--scores SCORE_DIR] RUN [RUN ...]

A RUN is a prefix such as old1 or new2: DIR must hold <RUN>-screened374.jsonl,
<RUN>-broad300.jsonl, <RUN>-meconium.jsonl and <RUN>-test200.jsonl.
--bugsigdb is any CSV with PMID and "In BugSigDB" columns for the meconium papers.
--scores is the output directory of score_test200.sh (adds the test-set table).
Prints Markdown tables to stdout.
"""
import argparse
import collections
import csv
import json
import math
import re
import statistics

ap = argparse.ArgumentParser()
ap.add_argument("--dir", required=True)
ap.add_argument("--labels", required=True)
ap.add_argument("--full-results", required=True)
ap.add_argument("--bugsigdb", required=True)
ap.add_argument("--scores", help="directory with <RUN>/{fresh,original}/coarse_summary.csv from score_test200.sh")
ap.add_argument("runs", nargs="+")
a = ap.parse_args()

DM = re.compile(r"deliver|birth mode|c-section|cesarean|caesarean|vaginal", re.I)


def load(run, name):
    rows = [json.loads(line) for line in open(f"{a.dir}/{run}-{name}.jsonl", encoding="utf-8")]
    return {str(r["pmid"]): r for r in rows}


def pct(x, n):
    return f"{x}/{n} ({100 * x / n:.0f}%)" if n else "n/a"


def flagged(r):
    return r.get("status") == "ok" and bool(r.get("signature_present")) and not r.get("is_review")


def conf(r):
    return r.get("signature_confidence") or 0.0


def maybe(r):
    return r.get("status") == "ok" and not r.get("is_review") and (flagged(r) or conf(r) >= 0.4)


def mcnemar(b, c):
    """Exact two-sided McNemar p-value for discordant counts b and c."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * p)


runs = a.runs
data = {r: {s: load(r, s) for s in ("screened374", "broad300", "meconium", "test200")} for r in runs}
labels = {r["PMID"].strip(): r["Contains signatures"].strip() for r in csv.DictReader(open(a.labels, encoding="utf-8"))}
full = {str(r["pmid"]): r for r in json.load(open(a.full_results, encoding="utf-8"))}
in_bsdb = {r["PMID"]: r["In BugSigDB"] == "yes" for r in csv.DictReader(open(a.bugsigdb, encoding="utf-8"))}
out = []
p = out.append


def table(header, rows):
    p("| " + " | ".join(header) + " |")
    p("|" + "---|" * len(header))
    for row in rows:
        p("| " + " | ".join(str(x) for x in row) + " |")
    p("")


# ---------------------------------------------------------------- screened
first = data[runs[0]]["screened374"]
pos = sorted(x for x in first if labels.get(x) == "Yes")
neg = sorted(x for x in first if labels.get(x) == "No")
reviews_neg = sum(1 for x in neg if first[x].get("is_review"))
p("## Signature flag vs Chloe's labels")
p("")
p(f"{len(pos)} Yes and {len(neg)} No papers ({reviews_neg} of the No papers are reviews, which are never flagged). "
  "\"Maybe band\" = flagged, or unflagged with confidence 0.4 or more.")
p("")
rows = []
full_flag = lambda x: bool(full.get(x, {}).get("has_differential_abundance")) and not first[x].get("is_review")
tp = sum(full_flag(x) for x in pos)
fp = sum(full_flag(x) for x in neg)
rows.append(["full pipeline (2026-11-25, for reference)", pct(tp, len(pos)), fp, f"{100 * tp / (tp + fp):.0f}%",
             "-", "-", "-", "-"])
for r in runs:
    d = data[r]["screened374"]
    tp = sum(flagged(d[x]) for x in pos)
    fp = sum(flagged(d[x]) for x in neg)
    c1p = sum(flagged(d[x]) and conf(d[x]) >= 1.0 for x in pos)
    c1n = sum(flagged(d[x]) and conf(d[x]) >= 1.0 for x in neg)
    mp = sum(maybe(d[x]) for x in pos)
    mn = sum(maybe(d[x]) for x in neg)
    unfl = [v for v in d.values() if v.get("status") == "ok" and not v.get("is_review") and not v.get("signature_present")]
    tagged = sum(1 for v in unfl if v.get("conditions"))
    rows.append([r, pct(tp, len(pos)), fp, f"{100 * tp / (tp + fp):.0f}%", f"{pct(c1p, len(pos))} / {c1n}",
                 f"{pct(mp, len(pos))} / {mn}", pct(tagged, len(unfl)),
                 sum(1 for v in d.values() if v.get("status") != "ok")])
table(["run", "recall (Yes flagged)", f"No flagged (of {len(neg)})", "precision",
       "confidence 1.0 only: recall / No", "maybe band: recall / No",
       "unflagged primary papers with condition tags (all 374 papers)",
       "errors"], rows)

olds = [r for r in runs if r.startswith("old")]
news = [r for r in runs if r.startswith("new")]
p("Paired exact McNemar tests, old run vs new run (discordant papers: old only / new only, p):")
p("")
rows = []
for o in olds:
    for n in news:
        do, dn = data[o]["screened374"], data[n]["screened374"]
        cells = [f"{o} vs {n}"]
        for test, ids in ((flagged, neg), (flagged, pos), (maybe, pos)):
            b = sum(test(do[x]) and not test(dn[x]) for x in ids)
            c = sum(test(dn[x]) and not test(do[x]) for x in ids)
            cells.append(f"{b} / {c}, p = {mcnemar(b, c):.2f}")
        rows.append(cells)
for grp in (olds, news):
    if len(grp) == 2:
        d1, d2 = data[grp[0]]["screened374"], data[grp[1]]["screened374"]
        cells = [f"{grp[0]} vs {grp[1]} (same prompt)"]
        for test, ids in ((flagged, neg), (flagged, pos), (maybe, pos)):
            b = sum(test(d1[x]) and not test(d2[x]) for x in ids)
            c = sum(test(d2[x]) and not test(d1[x]) for x in ids)
            cells.append(f"{b} / {c}, p = {mcnemar(b, c):.2f}")
        rows.append(cells)
table(["pair", "No papers flagged", "Yes papers flagged", "Yes papers in maybe band"], rows)

# ---------------------------------------------------------------- broad300
p("## 300 random 2024 microbiome papers (no labels)")
p("")
rows = []
for r in runs:
    d = data[r]["broad300"]
    ok = [v for v in d.values() if v.get("status") == "ok"]
    prim = [v for v in ok if not v.get("is_review")]
    fl = [v for v in prim if v.get("signature_present")]
    unfl = [v for v in prim if not v.get("signature_present")]
    src = collections.Counter(s for v in fl for s in v.get("sample_sources") or [])
    rows.append([r, len(prim), pct(len(fl), len(prim)), sum(conf(v) >= 0.8 for v in fl), sum(conf(v) >= 1.0 for v in fl),
                 pct(sum(1 for v in unfl if v.get("conditions")), len(unfl)),
                 ", ".join(f"{k} {c}" for k, c in src.most_common()) or "(field absent)"])
table(["run", "primary papers", "flagged", "flagged, confidence >= 0.8", "flagged, confidence 1.0",
       "unflagged with condition tags", "sample sources of flagged papers"], rows)

# ---------------------------------------------------------------- meconium
p("## Meconium query (43 papers)")
p("")
n_bsdb = sum(in_bsdb.values())
rows = []
for r in runs:
    d = data[r]["meconium"]
    fl = [x for x in d if flagged(d[x])]
    any_dm = [x for x in d if any(DM.search(c["term"]) for c in d[x].get("conditions") or [])]
    differ_dm = [x for x in d if any(DM.search(c["term"]) and c.get("taxa_differ") is True
                                     for c in d[x].get("conditions") or [])]
    rows.append([r, len(fl), f"{sum(in_bsdb.get(x, False) for x in fl)}/{n_bsdb}",
                 sum(not in_bsdb.get(x, False) for x in fl), len(any_dm),
                 len(differ_dm) if news and r in news else "(field absent)"])
table(["run", "flagged", "flagged among those in BugSigDB", "flagged, not in BugSigDB",
       "papers with a delivery-mode condition tag", "... where taxa differ by it"], rows)

# ---------------------------------------------------------------- tokens
p("## Time and tokens per paper (medians)")
p("")
rows = []
for s in ("screened374", "broad300", "meconium", "test200"):
    for r in runs:
        ok = [v for v in data[r][s].values() if v.get("status") == "ok"]
        med = lambda k: statistics.median(v[k] for v in ok if v.get(k) is not None)
        rows.append([s, r, len(ok), f"{med('latency_s'):.1f}", int(med("prompt_tokens")), int(med("completion_tokens"))])
table(["set", "run", "papers", "s/paper", "prompt tokens", "completion tokens"], rows)
p("## 200 BugSigDB test papers: signature flag")
p("")
p("All 200 papers are curated in BugSigDB, so every unflagged primary paper is a miss.")
p("")
rows = []
for r in runs:
    d = data[r]["test200"]
    rows.append([r, sum(flagged(v) for v in d.values()), sum(maybe(v) for v in d.values()),
                 sum(1 for v in d.values() if v.get("is_review"))])
table(["run", "flagged", "maybe band (flagged, or confidence >= 0.4)", "reviews"], rows)

if a.scores:
    p("## 200 BugSigDB test papers: recall and tag precision at body region and condition category")
    p("")
    rows = []
    for ts in ("fresh", "original"):
        for r in runs:
            summ = {row["level"]: row for row in csv.DictReader(open(f"{a.scores}/{r}/{ts}/coarse_summary.csv"))}
            rg, ct = summ["region"], summ["category"]
            rows.append([ts, r, f"{float(rg['recall']):.2f}", f"{float(rg['tag_precision']):.2f}", rg["tags"],
                         f"{float(ct['recall']):.2f}", f"{float(ct['tag_precision']):.2f}", ct["tags"]])
    table(["test set", "run", "region recall", "region tag precision", "region tags",
           "category recall", "category tag precision", "category tags"], rows)
print("\n".join(out))
