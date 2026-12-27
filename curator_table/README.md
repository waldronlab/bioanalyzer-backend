# BioAnalyzer candidate-paper table

A Streamlit page for finding PubMed papers that are likely worth curating into
BugSigDB. It shows a ranked list you can search and filter. You can record a
verdict on a paper; there is nowhere to enter curation values.

## Start

1. Make a list of candidate papers, from the project folder:

   ```bash
   BioAnalyzer screen --query "meconium AND microbiome" -o data/candidate_papers.csv
   ```

2. Open the table, then go to http://localhost:8501:

   ```bash
   BioAnalyzer run table               # --port 8502 to use another port
   ```

   Without Docker, run `streamlit run curator_table/app.py` from the project
   folder.

`BioAnalyzer run table` runs in Docker and only sees files inside the project
folder. For a CSV stored elsewhere, choose **Upload CSV** in the sidebar.

## Settings

Environment variables read by the app:

| Variable | Default | Meaning |
|---|---|---|
| `CANDIDATE_PAPERS_CSV` | `data/candidate_papers.csv` | List to open |
| `FEEDBACK_DIR` | `results` | Folder for `curator_feedback.csv` |
| `BIOANALYZER_VERSION` | empty | Saved with each verdict |

With `BioAnalyzer run table`, set them in the project's `.env` file; variables
set only in your shell are not passed to the container.

## Files

- `app.py`: the page.
- `candidate_papers.py`: loading, ranking, filtering and saving, without
  Streamlit.
- Tests: `tests/test_curator_table_app.py`.

See the [user guide](../docs/CURATOR_TABLE_USER_GUIDE.md) for how to use the
page and the [design notes](../docs/CURATOR_TABLE_DESIGN.md) for the file
formats.
