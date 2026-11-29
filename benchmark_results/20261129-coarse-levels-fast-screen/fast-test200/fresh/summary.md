# Search recall

Results: 200 papers; ground truth: 100 papers.
A paper counts if ANY curated ID is found. Denominator: ground-truth papers with a curated value for the field (papers missing from the results count as misses). `all` = papers curated for all three fields, found on all three.
Host species ground truth is labels only: labels are mapped to NCBITaxon with normalize_host_species, label match is a fallback (0 curated host label(s) did not resolve).
Papers whose results lack a `tags` key (primary used as the only tag): 0.

| field | n | top1 | tags exact | tags hierarchy |
|---|---|---|---|---|
| condition | 100 | 0.270 | 0.280 | 0.280 |
| body_site | 100 | 0.080 | 0.100 | 0.100 |
| host_species | 100 | 0.960 | 0.960 | 0.960 |
| all | 100 | 0.020 | 0.020 | 0.020 |

## Region and category (coarse search levels)

Curated values (IDs and labels) and every predicted tag, with or without an ID, are mapped to a body region / condition category (app/normalization/region_category.py). A paper is found when the two sets share a key. n = papers whose curated value maps to a key. Tag precision = predicted tags whose key is among the paper's curated keys / predicted tags that map to a key.
BugSigDB curates only the comparisons that yielded signatures, so a correct tag for a site or condition the paper did study can still count as wrong: precision here is a lower bound.

| level | n | recall | tag precision | tags mapped | tags unmapped |
|---|---|---|---|---|---|
| region | 100 | 0.990 | 0.981 | 159 | 0 |
| category | 100 | 0.890 | 0.588 | 211 | 0 |

Filter view: papers a filter on the key returns (`returned`), how many of them are curated with it (`precision`), and how many of the papers curated with it it returns (`recall`, of `support`).

| level | key | support | returned | recall | precision |
|---|---|---|---|---|---|
| region | gut | 72 | 71 | 0.986 | 1.000 |
| region | mouth | 12 | 11 | 0.917 | 1.000 |
| region | airway | 6 | 7 | 1.000 | 0.857 |
| region | urogenital | 5 | 5 | 1.000 | 1.000 |
| region | skin | 4 | 4 | 1.000 | 1.000 |
| region | breast | 1 | 3 | 1.000 | 0.333 |
| region | eye | 1 | 1 | 1.000 | 1.000 |
| region | other | 1 | 1 | 1.000 | 1.000 |
| category | immune or allergic disease | 15 | 13 | 0.800 | 0.923 |
| category | cancer | 14 | 13 | 0.929 | 1.000 |
| category | infection | 13 | 16 | 0.923 | 0.750 |
| category | metabolic disease | 11 | 10 | 0.727 | 0.800 |
| category | digestive disease | 9 | 11 | 0.778 | 0.636 |
| category | drug or treatment | 8 | 27 | 0.875 | 0.259 |
| category | neurological or psychiatric | 8 | 7 | 0.875 | 1.000 |
| category | pregnancy, birth or early life | 8 | 9 | 1.000 | 0.889 |
| category | environment or lifestyle | 7 | 10 | 0.857 | 0.600 |
| category | host characteristic | 6 | 15 | 0.500 | 0.200 |
| category | other disease | 6 | 13 | 1.000 | 0.462 |
| category | diet | 4 | 7 | 1.000 | 0.571 |
| category | study design or method | 2 | 14 | 0.500 | 0.071 |
