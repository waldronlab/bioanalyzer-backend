# Coarse search levels, fast screening, and the signature flag (2026-11-29)

Results for the changes requested in the review of PR #147. Code: branch `feat/search-recall` at `187ae66`.

> **The fast-mode results here describe the earlier screening prompt.** The prompt changed in #147 at `f869d89`; see `../20261224-fast-screen-prompt-v2-f869d89/` for same-day reruns of the old and new prompts and a meconium table that replaces `deliverables/meconium_searchable_table.csv`. Fast-mode numbers from different days are not comparable: the same old prompt flagged 23 of Chloe's 100 No papers here and 12 on 2026-12-24. The full-pipeline numbers and the blind labelling sheet are unaffected.

| file | what it answers |
|---|---|
| `coarse_summary.md` | Recall and precision at body region and condition category, full pipeline vs fast mode, per filter |
| `signature_screened.md` | Signature flag vs Chloe's labels on 374 screened papers; reviews excluded; confidence threshold; thinking on vs off |
| `unscreened_sample.md` | What the flag does on 300 random 2024 microbiome papers nobody selected |
| `runtime.md` | Time per step of the current pipeline; time and tokens per paper in fast mode |
| `deliverables/meconium_searchable_table.csv` | The searchable table for `meconium AND ((birth mode) OR (delivery mode)) AND (microbiome OR microbiota)` (43 papers) |
| `deliverables/unscreened_sample_300_for_labeling.csv` | Blind labelling sheet for the 300 unscreened papers (no BioAnalyzer output in it) |
| `fast-test200/`, `full-rescored/` | Scorer output per test set (`search-recall`), including per-filter tables and misses |

## Settings

- gemini-2.5-flash, temperature 0, PubMed title + abstract + MeSH terms + keywords only.
- Fast mode: `BioAnalyzer screen`, thinking off (`--reasoning-effort disable`, the default), 8 papers in parallel, no ontology lookups.
- Full pipeline numbers are the 2026-11-22 runs (3 per test set, commit `fb727b5`, held-out Condition vocabulary) rescored at the new levels. They predate this PR's body-site fixes; they were not re-run.
- Test sets and the held-out vocabulary: `scripts/eval/data/` (see its README).
- The fast-mode test-set scores come from one run with the final prompt; the table-first category rule was applied to that run's saved model answers with `scripts/recoerce.py` (no new LLM calls). The screened, unscreened and meconium runs used the final code directly.

## Reproduce

From the repo root, with `.env` holding `GEMINI_API_KEY`, `NCBI_API_KEY` and `EMAIL`, and an output directory `OUT` holding `test200.txt` (both `scripts/eval/data/*.pmids.txt`) and the screened PMIDs:

```bash
B=benchmark_results/20261129-coarse-levels-fast-screen/scripts
$B/run_fast.sh $OUT test200 --pmids-file /out/test200.txt
$B/score_fast.sh $OUT test200
$B/run_fast.sh $OUT screened374 --pmids-file /out/screened374.txt
python3 $B/score_screened.py <full-pipeline results.json> $OUT/screened374.jsonl \
  benchmark_results/20261125-signature-screened-fb727b5/labels.csv $OUT/signature.md
$B/run_fast.sh $OUT broad300 --query '(microbiome OR microbiota) AND 2024[pdat] AND hasabstract' --sample 300 --seed 20261129
$B/run_fast.sh $OUT meconium --query 'meconium AND ((birth mode) OR (delivery mode)) AND (microbiome OR microbiota)'
```

LLM output varies slightly between runs. The raw per-paper outputs (JSONL and results.json) are not in the repository (about 0.9 MB compressed); they are archived on Zenodo, together with the results.json files of the 20261122 and 20261125 runs: https://doi.org/10.5281/zenodo.24651448
