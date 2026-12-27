# Candidate-paper table: design

## Purpose

A high-recall, searchable list of PubMed papers likely to be curatable into
BugSigDB. A change belongs here if it helps someone find or filter papers. If it
only makes a final curation value more exact, it does not. That is why the
earlier forms for values and ontology terms were removed.

## Input file

A UTF-8 CSV with one row per PMID, by default `data/candidate_papers.csv`:

`PMID, Title, Year, Journal, Publication types, Is review, Likely signature,
Signature confidence, In BugSigDB, Host species, Body regions, Condition
categories, Body site tags, Condition tags, Host species tags, Sample sources,
Condition tags (taxa differ), Signature in abstract`

- `BioAnalyzer screen -o` writes this file without `In BugSigDB`. Only `PMID` is
  required; other columns may be missing.
- Cells with several values join them with `"; "`.
- Yes/no columns hold `yes`, `no` or blank. Blank or missing means unknown and
  is never shown or counted as "no".
- The older 20-column curator-desk CSV is not displayed. The page shows the
  command that makes the new file.

## Behaviour

- **Ranking:** likely signature (yes, unknown, no), then confidence, year and
  PMID, each highest first.
- **Default view:** all papers, because a hidden paper cannot be found.
- **Unknown values:** the two "hide" filters remove only a clear `yes`.
- **Download:** the filtered rows, in the input format.

## Verdicts

Saved in `results/curator_feedback.csv`: `PMID, curator_id, overall_verdict,
comment, timestamp, bioanalyzer_version`. There is one row per PMID and curator.

- Files from the old form also have `pred__`, `true__` and `col_feedback__`
  columns. These are kept as they are and left blank for new papers. If a
  curator saves a new verdict for a paper they reviewed in the old form, only
  the six columns above change in that row.
- The old form had "Curatable" selected by default, so an old "Curatable" may
  not be a deliberate choice.
- If the file cannot be read, saving is turned off so it is not overwritten.
- The old form also wrote `curator_feedback.parquet`. It is no longer updated,
  and is read only when the CSV does not exist.

`python scripts/feedback_aggregate.py --input results/curator_feedback.csv --report`
counts papers per verdict. Given a folder, it combines every CSV in it.

## Limits

The whole file is loaded into memory, which suits lists of thousands of papers.
Two people saving at the same moment can overwrite each other's verdict, so
run one copy per person or avoid saving at the same time.
