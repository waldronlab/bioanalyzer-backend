# Signature flag vs screening labels (374 papers screened by Chloe)

Labels: Chloe screened these papers for whether they contain microbial signatures and shared the list in a spreadsheet; most are from 2018. Only Yes/No papers are scored (29 Maybe, ? or blank are left out). Full pipeline: 2026-11-25 run at fb727b5. Fast mode: `BioAnalyzer screen`, thinking off.

Scored papers (label Yes or No, present in both runs): 345 (245 Yes, 100 No); left out for a missing result: 0.
Reviews (PubMed publication type) among Yes: 0, among No: 28.

| system | reviews excluded | recall (Yes flagged) | false positives (No flagged) | precision | Yes not in BugSigDB flagged |
|---|---|---|---|---|---|
| full pipeline | no | 235/245 (96%) | 23/100 (23%) | 235/258 (91%) | 170/180 (94%) |
| full pipeline | yes | 235/245 (96%) | 17/100 (17%) | 235/252 (93%) | 170/180 (94%) |
| fast mode | no | 238/245 (97%) | 31/100 (31%) | 238/269 (88%) | 173/180 (96%) |
| fast mode | yes | 238/245 (97%) | 23/100 (23%) | 238/261 (91%) | 173/180 (96%) |

Full pipeline and fast mode agree on 324/345 (94%) of scored papers.

## Fast mode: confidence threshold (reviews excluded)

| flag AND confidence >= | recall | false positives | precision |
|---|---|---|---|
| 0.0 | 238/245 (97%) | 23/100 (23%) | 91% |
| 0.8 | 235/245 (96%) | 20/100 (20%) | 92% |
| 1.0 | 192/245 (78%) | 5/100 (5%) | 97% |

Confidence takes 0.6, 0.8 or 1.0 when flagged; 1.0 means named taxa with statistics.

## Fast mode: thinking on vs off

| | recall | false positives (reviews excluded) | median s/paper | median completion tokens |
|---|---|---|---|---|
| thinking off (default) | 238/245 | 23/100 | 1.2 | 162 |
| thinking on | 238/245 | 23/100 | 6.8 | 1382 |
