# Search recall at body region and condition category

Both test sets (100 papers each). Full pipeline: the 3 runs at fb727b5 (2026-11-22), rescored at the new levels, mean (min-max). Fast mode: `BioAnalyzer screen`, one LLM call per abstract, thinking off, no ontology lookups, one run.

| set | system | region recall | region tag precision | category recall | category tag precision | condition tags per paper |
|---|---|---|---|---|---|---|
| fresh | full pipeline | 0.99 (0.99-1.00) | 0.97 (0.97-0.97) | 0.89 (0.88-0.89) | 0.75 (0.74-0.78) | 1.4 |
| fresh | fast mode | 0.99 | 0.98 | 0.89 | 0.59 | 2.1 |
| original | full pipeline | 0.98 (0.98-0.98) | 0.95 (0.94-0.96) | 0.95 (0.94-0.95) | 0.77 (0.76-0.78) | 1.6 |
| original | fast mode | 1.00 | 0.98 | 0.94 | 0.66 | 2.2 |

Tag precision counts a tag as wrong when BugSigDB did not curate that region/category for the paper. BugSigDB curates only comparisons that produced signatures, so this is a lower bound. Region recall is high partly because 75% of papers are gut studies; the per-filter table below is more informative.

## Per filter (both sets pooled): what a researcher filtering on one value gets

| level | value | curated papers | full: returned | full: precision | full: recall | fast: returned | fast: precision | fast: recall |
|---|---|---|---|---|---|---|---|---|
| region | gut | 151 | 150 | 1.00 | 0.99 | 150 | 1.00 | 0.99 |
| region | mouth | 20 | 17 | 1.00 | 0.85 | 19 | 1.00 | 0.95 |
| region | urogenital | 12 | 12 | 1.00 | 1.00 | 13 | 0.92 | 1.00 |
| region | airway | 10 | 10 | 0.90 | 0.90 | 10 | 0.90 | 0.90 |
| region | skin | 9 | 9 | 0.89 | 0.93 | 9 | 1.00 | 1.00 |
| region | eye | 3 | 3 | 1.00 | 1.00 | 3 | 1.00 | 1.00 |
| region | breast | 2 | 4 | 0.50 | 1.00 | 4 | 0.50 | 1.00 |
| region | other | 1 | 3 | 0.38 | 1.00 | 1 | 1.00 | 1.00 |
| region | blood | 0 | 5 | 0.00 | - | 2 | 0.00 | - |
| category | cancer | 33 | 34 | 0.94 | 0.98 | 34 | 0.94 | 0.97 |
| category | infection | 23 | 26 | 0.82 | 0.94 | 27 | 0.81 | 0.96 |
| category | immune or allergic disease | 23 | 21 | 0.98 | 0.91 | 21 | 0.95 | 0.87 |
| category | metabolic disease | 21 | 18 | 0.95 | 0.83 | 20 | 0.90 | 0.86 |
| category | drug or treatment | 20 | 31 | 0.36 | 0.55 | 53 | 0.30 | 0.80 |
| category | neurological or psychiatric | 20 | 22 | 0.88 | 0.95 | 19 | 0.95 | 0.90 |
| category | other disease | 18 | 20 | 0.85 | 0.94 | 30 | 0.60 | 1.00 |
| category | host characteristic | 18 | 13 | 0.38 | 0.28 | 32 | 0.19 | 0.33 |
| category | digestive disease | 16 | 16 | 0.76 | 0.77 | 16 | 0.75 | 0.75 |
| category | diet | 14 | 16 | 0.69 | 0.79 | 16 | 0.75 | 0.86 |
| category | pregnancy, birth or early life | 13 | 8 | 1.00 | 0.62 | 13 | 0.92 | 0.92 |
| category | environment or lifestyle | 11 | 13 | 0.68 | 0.82 | 16 | 0.62 | 0.91 |
| category | study design or method | 7 | 10 | 0.39 | 0.57 | 35 | 0.14 | 0.71 |
