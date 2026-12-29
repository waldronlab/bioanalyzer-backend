#!/bin/bash
# Run `screen` with two code versions on the same four paper sets, interleaved, two runs each.
# usage: run_compare.sh <old-worktree> <new-worktree> <outdir>
#   -> <outdir>/{old,new}{1,2}-{meconium,screened374,broad300,test200}.{csv,jsonl,log}
# Run from the repo root of the new worktree; .env there must hold GEMINI_API_KEY, NCBI_API_KEY and EMAIL.
set -u; ROOT=$(git rev-parse --show-toplevel); OLD=$(cd "$1" && pwd); NEW=$(cd "$2" && pwd)
mkdir -p "$3"; OUT=$(cd "$3" && pwd); B=$ROOT/benchmark_results
cat "$ROOT"/scripts/eval/data/*.pmids.txt > "$OUT/test200.txt"
python3 -c 'import csv,sys; [print(r["PMID"].strip()) for r in csv.DictReader(open(sys.argv[1]))]' \
  "$B/20261125-signature-screened-fb727b5/labels.csv" > "$OUT/screened374.txt"
cut -d, -f1 "$B/20261129-coarse-levels-fast-screen/deliverables/unscreened_sample_300_for_labeling.csv" | tail -n +2 > "$OUT/broad300.txt"
cut -d, -f1 "$B/20261129-coarse-levels-fast-screen/deliverables/meconium_searchable_table.csv" | tail -n +2 > "$OUT/meconium.txt"
run() { # worktree name set
  docker run --rm --env-file "$ROOT/.env" --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONPATH=/app \
    -v "$1:/app" -v "$OUT:/out" -w /app bioanalyzer-package \
    python scripts/cli.py screen --pmids-file "/out/$3.txt" -o "/out/$2-$3.csv" --jsonl "/out/$2-$3.jsonl" > "$OUT/$2-$3.log" 2>&1
  echo "$2-$3 exit=$? rows=$(wc -l < "$OUT/$2-$3.jsonl")"
}
for set in meconium screened374 broad300 test200; do run "$NEW" new1 $set; run "$OLD" old1 $set; done
for set in meconium screened374 broad300 test200; do run "$OLD" old2 $set; run "$NEW" new2 $set; done
