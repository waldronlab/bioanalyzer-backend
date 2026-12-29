# Unscreened sample: what the flag does on papers nobody selected

Query: `(microbiome OR microbiota) AND 2024[pdat] AND hasabstract` (31,156 hits on 2026-11-29). Random sample of 300 with seed 20261129. Fast mode, thinking off.

No labels yet, so this shows how many papers the flag passes, not whether they are right. A blind labelling sheet for the same 300 papers is in `deliverables/`.

| | papers |
|---|---|
| sampled | 300 |
| reviews (PubMed publication type), excluded | 61/300 (20%) |
| primary papers flagged | 151/300 (50%) |
| flagged with confidence >= 0.8 | 139/300 (46%) |
| flagged with confidence 1.0 (named taxa with statistics) | 84/300 (28%) |
| already in BugSigDB | 1 |

Among flagged primary papers:

- hosts: Homo sapiens 48, Mus musculus 29, Rattus norvegicus 6, Bos taurus 6, mice 3
- body regions: gut 96, other 36, urogenital 6, mouth 4, skin 3, airway 3, blood 2
- condition categories: drug or treatment 52, environment or lifestyle 42, other disease 27, diet 25, study design or method 21, infection 15, digestive disease 14, metabolic disease 11, host characteristic 9, neurological or psychiatric 9, cancer 6, immune or allergic disease 5, pregnancy, birth or early life 3

151 of the 239 primary papers (63%) are flagged. On the 374 screened papers the same settings flag 97% of Yes and 23% of No papers, but those papers were pre-selected, so their false-positive rate need not carry over. Chloe's labels on this sample will give the precision of the flag on unselected papers, which is the number that decides whether it can run on ~30,000 papers a year.

"other" region here is mostly non-host samples (soil, water, food, cell culture), which fall outside the body regions.
