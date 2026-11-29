# Search-recall benchmark, 3 repeats per set — commit fb727b5 (feat/search-recall)

Question: how often can a BugSigDB-curated study be *found* by its curated
condition / body site / host species, using PubMed data only (no full text)?

Settings (see each `*/settings.txt`): gemini-2.5-flash, temperature 0,
USE_FULLTEXT=0, INCLUDE_INDEX_TERMS=1 (MeSH + keywords), held-out BugSigDB
Condition vocabulary (`bugsigdb_condition_vocabulary.heldout200.json`, the
200 test papers' own curations removed; now in
`scripts/eval/data/`). Only uncommitted change at run time: comment deletions
in scripts/cli_rendering.py.

Test sets (both now in `scripts/eval/data/`): `fresh` =
`testset_fresh_20261113` (100 papers), `original` = `testset_original` (100
papers). All 600 analyses completed (0 missing).

Results: summary_3runs.md (mean and min-max); per-run folders hold
summary.md/csv and misses.csv. The per-run results.json files are not in the
repository (raw outputs are available on request and will be archived on
Zenodo).

Reproduce: `scripts/run_repeats.sh <out_dir>` from the repo root.
