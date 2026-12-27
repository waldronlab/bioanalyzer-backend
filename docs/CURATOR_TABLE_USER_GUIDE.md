# Candidate-paper table: user guide

Use this table to find PubMed papers that are likely worth curating into
BugSigDB, and to record whether a paper was worth it. You do not enter or
correct curation values here; curation itself happens in BugSigDB.

To start the table, see [curator_table/README.md](../curator_table/README.md).

## Find papers

The most promising papers are at the top. Nothing is hidden until you choose a
filter in the sidebar.

- **Search** finds papers that contain all of your words in the title, journal,
  PMID or tags. For example, `obesity children`.
- **Only papers with a likely signature** keeps papers whose abstract suggests
  that some microbes differ between groups. It is meant to miss few papers, so
  expect some that turn out not to be curatable.
- **Hide reviews** and **Hide papers already in BugSigDB** remove only papers
  known to be one. Papers with unknown status stay.
- **Host species, Body region, Condition category, Sample source**: if you
  choose several values in one filter, a paper needs only one of them. A paper
  must pass every filter you use. `(not given)` finds papers with no value.
- **Year range** hides papers without a year once you move it.

Click a PMID to open the paper in PubMed. Click a column header to sort.
**Download these papers** saves the rows you see as a CSV.

## What the columns mean

| Column | Meaning |
|---|---|
| Likely signature | The paper probably reports microbes that differ between groups |
| Signature confidence | How sure BioAnalyzer is, from 0 to 1 |
| In BugSigDB | `yes`, `no`, or `unknown` if it could not be checked |
| Body regions, Condition categories | Broad groups, for filtering |
| Tags | Words taken from the paper's record, for searching |
| Condition tags (taxa differ) | Conditions for which microbes were reported to differ |
| Sample sources | Where samples came from, such as human, animal or food |
| Signature in abstract | A stricter version of Likely signature |

BioAnalyzer fills these in from the abstract, not the full text. They can be
wrong or incomplete, so do not copy them into BugSigDB.

## Record a verdict

1. Under **Record a verdict**, choose the paper. The list contains the papers
   shown in the table; type a PMID or title words to find one.
2. Enter your curator ID or initials. Use the same one every time.
3. Choose a verdict:
   - **Curatable**: worth curating into BugSigDB.
   - **Not curatable**: not suitable, for example no differing microbes.
   - **Uncertain**: you looked, but cannot tell.
4. Add a comment if it helps, such as why the paper is not suitable.
5. Click **Save verdict**.

The form starts at **Not reviewed**, which cannot be saved. Saving again for the
same paper with the same curator ID replaces your earlier verdict and comment.

Your verdicts show how well the list picks out papers worth curating.

## If something looks wrong

- **No candidate papers yet**: the list has not been made, or the path is
  wrong. The page shows the command to run.
- **This is the older curation file**: that file has one value per field. Make a
  new list with the command shown.
- **Saving is off**: the saved verdicts could not be read. Ask your coordinator
  to repair or move the file; nothing in it has been changed.
