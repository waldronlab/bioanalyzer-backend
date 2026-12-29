# Search recall

Results: 200 papers; ground truth: 100 papers.
A paper counts if ANY curated ID is found. Denominator: ground-truth papers with a curated value for the field (papers missing from the results count as misses). `all` = papers curated for all three fields, found on all three.
Host species ground truth is labels only: labels are mapped to NCBITaxon with normalize_host_species, label match is a fallback (1 curated host label(s) did not resolve).
Papers whose results lack a `tags` key (primary used as the only tag): 0.

| field | n | top1 | tags exact | tags hierarchy |
|---|---|---|---|---|
| condition | 100 | 0.300 | 0.340 | 0.340 |
| body_site | 100 | 0.090 | 0.140 | 0.140 |
| host_species | 100 | 0.990 | 0.990 | 0.990 |
| all | 100 | 0.020 | 0.030 | 0.030 |

## Region and category (coarse search levels)

Curated values (IDs and labels) and every predicted tag, with or without an ID, are mapped to a body region / condition category (app/normalization/region_category.py). A paper is found when the two sets share a key. n = papers whose curated value maps to a key. Tag precision = predicted tags whose key is among the paper's curated keys / predicted tags that map to a key.
BugSigDB curates only the comparisons that yielded signatures, so a correct tag for a site or condition the paper did study can still count as wrong: precision here is a lower bound.

| level | n | recall | tag precision | tags mapped | tags unmapped |
|---|---|---|---|---|---|
| region | 100 | 1.000 | 0.981 | 155 | 0 |
| category | 100 | 0.940 | 0.659 | 220 | 0 |

Filter view: papers a filter on the key returns (`returned`), how many of them are curated with it (`precision`), and how many of the papers curated with it it returns (`recall`, of `support`).

| level | key | support | returned | recall | precision |
|---|---|---|---|---|---|
| region | gut | 79 | 79 | 1.000 | 1.000 |
| region | mouth | 8 | 8 | 1.000 | 1.000 |
| region | urogenital | 7 | 8 | 1.000 | 0.875 |
| region | skin | 5 | 5 | 1.000 | 1.000 |
| region | airway | 4 | 3 | 0.750 | 1.000 |
| region | eye | 2 | 2 | 1.000 | 1.000 |
| region | breast | 1 | 1 | 1.000 | 1.000 |
| region | blood | 0 | 2 |  | 0.000 |
| category | cancer | 19 | 21 | 1.000 | 0.905 |
| category | drug or treatment | 12 | 26 | 0.750 | 0.346 |
| category | host characteristic | 12 | 17 | 0.250 | 0.176 |
| category | neurological or psychiatric | 12 | 12 | 0.917 | 0.917 |
| category | other disease | 12 | 17 | 1.000 | 0.706 |
| category | diet | 10 | 9 | 0.800 | 0.889 |
| category | infection | 10 | 11 | 1.000 | 0.909 |
| category | metabolic disease | 10 | 10 | 1.000 | 1.000 |
| category | immune or allergic disease | 8 | 8 | 1.000 | 1.000 |
| category | digestive disease | 7 | 5 | 0.714 | 1.000 |
| category | pregnancy, birth or early life | 5 | 4 | 0.800 | 1.000 |
| category | study design or method | 5 | 21 | 0.800 | 0.190 |
| category | environment or lifestyle | 4 | 6 | 1.000 | 0.667 |
