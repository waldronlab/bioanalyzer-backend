#!/bin/bash
# Score <outdir>/<run>-test200.jsonl at body region and condition category on both test sets.
# usage: score_test200.sh <outdir> <run> [<run> ...]   -> <outdir>/score/<run>/{fresh,original}/
set -u; ROOT=$(git rev-parse --show-toplevel); OUT=$(cd "$1" && pwd); shift
D="docker run --rm --network none --user $(id -u):$(id -g) -e HOME=/tmp -e PYTHONPATH=/app -e GEMINI_API_KEY=x -e NCBI_API_KEY=x -e EMAIL=x@example.com -v $ROOT:/app -v $OUT:/out -w /app bioanalyzer-package"
for r in "$@"; do
  $D python scripts/eval/fast_screen_to_results.py "/out/$r-test200.jsonl" "/out/$r-test200.results.json" > /dev/null
  for s in fresh original; do
    gt=scripts/eval/data/testset_original.ground_truth.json
    [ "$s" = fresh ] && gt=scripts/eval/data/testset_fresh_20261113.ground_truth.json
    $D python scripts/eval/bugsigdb_ground_truth_benchmark.py search-recall --results "/out/$r-test200.results.json" \
      --ground-truth "$gt" --out "/out/score/$r/$s" --ancestor-cache /out/ancestors.json > /dev/null
  done
done
