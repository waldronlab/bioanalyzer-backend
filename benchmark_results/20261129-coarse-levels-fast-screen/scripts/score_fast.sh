#!/bin/bash
# Score a `screen` JSONL against both test sets at all search-recall levels.
# usage: scripts/score_fast.sh <outdir> <name>   -> <outdir>/<name>/{fresh,original}/
set -u; ROOT=$(git rev-parse --show-toplevel); OUT=$(cd "$1" && pwd); r=$2
D="docker run --rm --user $(id -u):$(id -g) -e HOME=/tmp -e PYTHONPATH=/app -e GEMINI_API_KEY=x -e NCBI_API_KEY=x -e EMAIL=x@example.com -v $ROOT:/app -v $OUT:/out -w /app bioanalyzer-package"
$D python scripts/eval/fast_screen_to_results.py "/out/$r.jsonl" "/out/$r.results.json"
for s in fresh original; do
  gt=scripts/eval/data/testset_original.ground_truth.json
  [ "$s" = fresh ] && gt=scripts/eval/data/testset_fresh_20261113.ground_truth.json
  $D python scripts/eval/bugsigdb_ground_truth_benchmark.py search-recall --results "/out/$r.results.json" \
    --ground-truth "$gt" --out "/out/$r/$s" --ancestor-cache /out/ancestors.json > /dev/null
done
