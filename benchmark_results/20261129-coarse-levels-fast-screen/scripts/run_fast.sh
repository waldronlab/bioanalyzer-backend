#!/bin/bash
# Run `screen` in the bioanalyzer-package image from the repo root.
# usage: scripts/run_fast.sh <outdir> <name> <screen args...>  -> <outdir>/<name>.{csv,jsonl,log}
# Paths after --pmids-file must be under <outdir> and given as /out/<file>.
set -u; ROOT=$(git rev-parse --show-toplevel); OUT=$(cd "$1" && pwd); name=$2; shift 2
docker run --rm --env-file "$ROOT/.env" --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONPATH=/app \
  -v "$ROOT:/app" -v "$OUT:/out" -w /app bioanalyzer-package \
  python scripts/cli.py screen "$@" -o "/out/$name.csv" --jsonl "/out/$name.jsonl" > "$OUT/$name.log" 2>&1
echo "$name exit=$? rows=$(wc -l < "$OUT/$name.jsonl")"
