# Benchmark data (search-recall, PR #147)

Inputs needed to reproduce the search-recall numbers. All come from the
BugSigDB export `full_dump.csv` of 2026-08-09 12:03 UTC (CC BY 4.0,
<https://bugsigdb.org>; not committed, download from
waldronlab/BugSigDBExports).

| File | What it is |
|---|---|
| `testset_original.pmids.txt`, `testset_original.ground_truth.json` | Original 100-paper test set; copy of the repository-root `pmids.txt` / `pmids.ground_truth.json`. |
| `testset_fresh_20261113.pmids.txt`, `testset_fresh_20261113.ground_truth.json` | Fresh 100-paper test set drawn on 2026-11-13; no PMID in common with the original set. |
| `bugsigdb_condition_vocabulary.heldout200.json` | BugSigDB's Condition vocabulary (ID -> BugSigDB label) built with the rows of all 200 test papers removed, so the vocabulary step can't be helped by the test papers' own curations. |

Ground-truth files hold, per PMID, every distinct value BugSigDB curated
across that paper's experiments (`*_labels` and `*_ids` are sorted
independently; they are not positional pairs).

## Rebuild the held-out vocabulary

```bash
cat scripts/eval/data/testset_original.pmids.txt \
    scripts/eval/data/testset_fresh_20261113.pmids.txt > /tmp/all200.txt
python scripts/build_bugsigdb_condition_vocabulary.py --dump full_dump.csv \
    --exclude-pmids /tmp/all200.txt \
    -o scripts/eval/data/bugsigdb_condition_vocabulary.heldout200.json
```

(Byte-identical output needs the same export and the local ontology store,
used to drop obsolete IDs.)

## Reproduce the benchmark

Analysis: PubMed title/abstract only, MeSH terms and keywords included,
temperature 0, `gemini-2.5-flash`, held-out vocabulary. The compose file
mounts `./cache` at `/app/cache`, so the vocabulary goes there:

```bash
cp scripts/eval/data/bugsigdb_condition_vocabulary.heldout200.json cache/
# in .env: USE_FULLTEXT=0, DEFAULT_MODEL=models/gemini-2.5-flash, GEMINI_API_KEY
BUGSIGDB_CONDITION_VOCAB_PATH=/app/cache/bugsigdb_condition_vocabulary.heldout200.json \
  INCLUDE_INDEX_TERMS=1 LLM_TEMPERATURE=0 \
  docker compose up -d --force-recreate

for set in original fresh_20261113; do
  mkdir -p results/$set
  BioAnalyzer analyze --file scripts/eval/data/testset_$set.pmids.txt \
      --format json --refresh -o results/$set/results.json
  python scripts/eval/bugsigdb_ground_truth_benchmark.py search-recall \
      --results results/$set/results.json \
      --ground-truth scripts/eval/data/testset_$set.ground_truth.json \
      --out results/$set
done
```

Check that `docker exec <container> env` shows these settings before
analysing. Re-run `analyze` on PMIDs missing from `results.json` (NCBI
timeouts) and merge before scoring. `search-recall` needs network on first
use for OLS ancestors (cached in `cache/ontology_ancestors.json`); the region
and category levels are offline.

Outputs: `summary.md` / `summary.csv` / `misses.csv` (term level: top1, tags
exact, tags + ontology hierarchy) and `coarse_summary.csv`,
`coarse_filters.csv`, `coarse_misses.csv`, `coarse_unmapped_tags.csv` (body
region and condition category: recall, tag precision, per-key filter
precision).
