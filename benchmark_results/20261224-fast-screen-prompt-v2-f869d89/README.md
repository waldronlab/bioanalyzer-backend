# Fast screening with the revised prompt (2026-12-24)

This reruns the fast-mode (`BioAnalyzer screen`) benchmarks of `20261129-coarse-levels-fast-screen/` after the screening prompt changed in #147 (commit `f869d89`). The full-pipeline numbers in the earlier folders are unaffected: the change touches only `screen`.

What the revised prompt changes:
- A paper is flagged only for taxa from community profiling. Single-organism, strain-only and gene-only studies are no longer flagged.
- Unflagged papers get a confidence of 0.4 ("maybe"), 0.2 or 0.0. With the old prompt they almost always got 0.0.
- Condition tags are listed even when the paper is not flagged. Each condition tag can say whether taxa differed by it (`taxa_differ`: true, false or unknown).
- Each paper gets sample sources (human, animal, plant, environment, food, in_vitro).

Because the stricter flag misses some real papers (see Results), #147 then also changed what the CSV's `Likely signature` column means (commit `62e5e5f`). It is now the "maybe band" defined below: not a review, and either flagged or at confidence 0.4 or more. The strict flag moved to a new last column, `Signature in abstract`. This change is applied after the model call, so it needs no new runs: the maybe-band figures below are what `Likely signature` now gives.

## Design

- **Same-day comparison.** Gemini's answers drift between days. With the old prompt and the same settings, fast mode flagged 23 of Chloe's 100 No papers on 2026-11-29 and 12 on 2026-12-24. So the two prompts were both run on 2026-12-24, two runs each, alternating, on the same papers:
  - the old prompt is commit `880042e`, whose screening code is identical to `187ae66`, used for the 2026-11-29 runs;
  - the new prompt is commit `f869d89`.
- **Settings:** gemini-2.5-flash, thinking off, temperature 0, PubMed title, abstract, MeSH terms and keywords only, 8 papers in parallel.
- **Paper sets:** the same as in `20261129-coarse-levels-fast-screen/`:
  - Chloe's 374 screened papers;
  - the 300 unselected 2024 papers (same PMIDs);
  - the 43 meconium papers (same PMIDs);
  - the two 100-paper BugSigDB test sets.
- **No errors:** all 3,668 calls (917 paper records, or 898 distinct PMIDs, × 4 runs) returned a result.

| file | contents |
|---|---|
| `results.md` | All tables: signature flag vs Chloe's labels with paired McNemar tests, the unselected sample, the meconium query, the flag and recall/precision on the test sets, time and tokens |
| `test200/<run>/{fresh,original}/` | Scorer output per run (`coarse_summary.csv`, `coarse_filters.csv`) |
| `deliverables/meconium_searchable_table.csv` | The meconium searchable table, rendered from new run 1's saved output with #147's code at `62e5e5f` (so `Likely signature` is the maybe band and `Signature in abstract` the strict flag). It replaces the 2026-11-29 table. "In BugSigDB" is copied from that table. |
| `scripts/` | `run_compare.sh`, `score_test200.sh`, `summarize.py` |

## Results

The "maybe band" below means: not a review, and either flagged or at confidence 0.4 or more.

**Chloe's screened papers (245 Yes, 100 No; 28 of the No papers are reviews and never flagged).**

| | old prompt (2 runs) | new prompt (2 runs) |
|---|---|---|
| Recall of the flag alone | 96%, 96% | 93%, 94% |
| No papers flagged | 12, 12 | 8, 9 |
| Precision of the flag | 95%, 95% | 97%, 96% |
| Recall of the maybe band | 97%, 96% | 98%, 99% |
| No papers in the maybe band | 12, 12 | 12, 13 |

- **The flag alone loses 5 to 7 Yes papers.** In the paired tests, p is 0.02 to 0.06 depending on the pairing. The two runs of each prompt differ by at most 1 Yes paper, so the drop is real.
- **The lost papers** are mostly abstracts that report no difference or only describe the community: dairy intake during energy restriction, gut-directed hypnotherapy, COX inhibitors in horses, the Tanzania and Botswana cohort.
  - The new prompt puts them at 0.4, so they stay in the maybe band.
  - The exception is the dairy paper, which is at 0.2 in one run.
- **No papers flagged:** 3 to 4 fewer (p = 0.12 to 0.25, not significant on its own). The maybe band passes 12–13 No papers, about as many as the old flag (12); the papers are not all the same ones.

**BugSigDB test sets (2 × 100 papers, all curated).**
- **Flag:** it finds 187 of 200 with the new prompt against 192 with the old one. The 6 papers lost in both new runs are all at 0.4, so the maybe band finds 197 of 200.
- **Region recall** stays at 0.97–1.00. The new prompt gives 14–16% fewer body-site tags (mostly a second site in the same region), and region tag precision is the same or higher: on the original set it rose from 0.92 and 0.90 to 0.96 and 0.95.
- **Category recall:**
  - fresh: 0.84 and 0.88 against 0.88 and 0.89;
  - original: 0.90 and 0.93 against 0.91 and 0.91.

  These differences are within the run-to-run spread (two runs each).
- **Category tag precision** is within about ±0.04 of the old prompt, and the number of condition-category tags rose about 7%.

**Meconium query (43 papers, 12 in BugSigDB).**
- **Curated papers:** the flag finds 10 of the 12 in both new runs; the old prompt found 10 and 9.
  - The new prompt puts the other two (29538354, 28112736) at 0.4 instead of 0.0, so the maybe band finds 12 of 12.
  - In the deliverable table, 37 papers have `Likely signature` = yes: the 12 in BugSigDB and 25 not yet curated.
- **Delivery-mode filter:** 35 papers have a delivery-mode condition tag, and 23 of them say taxa differ by it.
  - The precision of those 23 against a manual review is not reported here: the manual review of the 43 papers has not yet been checked by a second person.

**300 unselected 2024 papers (239 primary).**
- **Flagged:** 53–54% with the new prompt, against 56–57% with the old one. The maybe band (the new `Likely signature`) passes 145–147 papers (61%), so curators would see about 11 more papers per 239 than with the old flag; their precision is unknown.
- **Sample sources of flagged papers:** animal about 63, human about 46, environment 20, in_vitro 7–8, plant 3, food 2.
- **Filtering by source:** the 20 environmental papers can now be filtered out if BugSigDB does not want them.
- **Precision on unselected papers** is still unknown until Chloe labels this sample.

**Cost:** about 440 more prompt tokens per paper (2,230 against 1,790) and 25 to 60 more completion tokens (most on the meconium set). The median time per paper is about 6% longer: 0.95 s against 0.9 s.

## Using the table

With #147's code from `62e5e5f` on, filter on `Likely signature` = yes for recall: it is the maybe band, so it finds 98–99% of Chloe's Yes papers and 197 of the 200 BugSigDB test papers while passing 12–13 of her 100 No papers.
- **Reviews are excluded from it:** reviews can carry a confidence of 0.4 or more. Without that exclusion, the maybe band would pass 20–21 of Chloe's No papers.
- **`Signature in abstract` = yes** is the stricter flag (93–94% of Yes papers, 8–9 No papers), for when precision matters more than recall.

## Prompt revisions tried and not adopted

The strict flag's losses include a few papers whose abstracts do name differing taxa (for example the BugSigDB test paper 29625474, uveitis: genera reduced and increased, but not significant after FDR correction). Two revisions of the confidence scale were tried later the same day, alternating with new runs of the old and current prompts:
- old and current prompts: two runs on all four sets, plus a third run of the current prompt on Chloe's papers;
- revision C: two runs on all four sets;
- revision D: two runs on Chloe's papers and the meconium set, and one on the 2024 sample.

| prompt | Yes flagged (of 245) | No flagged (of 100) | maybe band: Yes / No | 2024 sample: flagged / maybe band (of 239) |
|---|---|---|---|---|
| old (`880042e`) | 232, 235 | 12, 14 | 233, 236 / 12, 14 | 135, 132 / 135, 132 |
| current (`f869d89`), 3 runs | 229, 233, 228 | 8, 9, 9 | 241, 242, 242 / 12, 13, 12 | 128, 128 / 147, 147 |
| revision C | 234, 234 | 11, 13 | 240, 241 / 14, 16 | 140, 136 / 155, 153 |
| revision D | 229, 231 | 10, 10 | 238, 240 / 14, 15 | 125 / 151 (one run) |

- **Revision C** won back the strict flag's recall (234 and 234, against 228–233). But its maybe band found no more Yes papers, passed more No papers (14–16 against 12–13) and put more of the unselected sample in it (153–155 against 147).
- **Revision D** did not improve the strict flag, and its maybe band found fewer Yes papers and passed more No papers.
- **None of the maybe-band differences is significant** on its own (paired McNemar p ≥ 0.22 against each current-prompt run). The extra unselected papers may include true positives; their precision is unknown.
- **C's one significant gain** is in the strict column (p = 0.03 against one current-prompt run).

Since the maybe band is now the main column, the current prompt was kept. These extra runs are not part of `results.md`.

## Known gaps in the new prompt

Each of these was seen in both new runs:
- **A title-only record comes back empty:** 29031597, "Lower airway microbiota and mycobiota in children with severe asthma". It has no abstract, so its airway, host and condition tags are lost. Another title-only record (27474122) improved.
- **Secondary sample sites are dropped.** This is mostly right (urine, serum, brain in gut studies), but one flagged mouse study (36715883) is left with no body site at all.
- **A few flagged papers lose a host species:** 29615108 (mouse) and 37208728 (rat).
- **Unflagged papers have no host species more often.** Almost all of them profiled no microbes, so the host is correctly left out.
- **`sample_sources` errors:**
  - Some animal studies get "human", either instead of "animal" (sows in 30154758) or next to it (several mouse and cow studies).
  - Rhizosphere studies get "environment" without "plant".
  - About 1–3% of flagged papers have one of these errors.
- **Condition terms vary more between runs on the test sets:** 34% of papers differ between the two runs, against about 20% with the old prompt.
  - Most of the variation is secondary factors (age, sex, severity) coming and going.
  - The flag, the confidence, the regions and the host species are as stable as with the old prompt, or more so.

## Reproduce

Prerequisites:
- the `bioanalyzer-package` Docker image is built (`BioAnalyzer build`);
- `.env` holds `GEMINI_API_KEY`, `NCBI_API_KEY` and `EMAIL`;
- the 2026-11-25 full-pipeline `results.json` has been downloaded from the Zenodo archive (https://doi.org/10.5281/zenodo.24651448; path inside the archive: `20261125-signature-screened-fb727b5/results.json`).

From the repo root of this branch:

```bash
F=benchmark_results/20261224-fast-screen-prompt-v2-f869d89
OUT=/path/to/empty/dir
git worktree add --detach ../oldprompt 880042e   # old prompt
git worktree add --detach ../newprompt f869d89   # new prompt
$F/scripts/run_compare.sh ../oldprompt ../newprompt $OUT
$F/scripts/score_test200.sh $OUT old1 old2 new1 new2
python3 $F/scripts/summarize.py --dir $OUT --scores $OUT/score \
  --labels benchmark_results/20261125-signature-screened-fb727b5/labels.csv \
  --full-results /path/to/20261125-signature-screened-fb727b5/results.json \
  --bugsigdb benchmark_results/20261129-coarse-levels-fast-screen/deliverables/meconium_searchable_table.csv \
  old1 old2 new1 new2 > $OUT/results.md
```

`results.md` in this folder is that output with a four-line header added. The raw per-paper JSONL of these runs is not in the repository and is not yet on Zenodo.
