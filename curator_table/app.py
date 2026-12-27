#!/usr/bin/env python3
"""
BioAnalyzer candidate papers
============================
Streamlit table for finding PubMed papers worth curating into BugSigDB:
ranked, searchable, filterable. The only input is a verdict on a whole paper.

Run:      BioAnalyzer run table   (or: streamlit run curator_table/app.py)
Input:    the CSV written by `BioAnalyzer screen -o data/candidate_papers.csv`
Feedback: results/curator_feedback.csv (one row per PMID + curator_id)

The data logic is in candidate_papers.py, next to this file.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

import pandas as pd
import streamlit as st

# Appended, not put first: this folder also holds app.py, which would hide the
# project's own `app` package from anything imported later.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.append(_HERE)

import candidate_papers as cp  # noqa: E402

# -----------------------------
# Config (env overrides)
# -----------------------------
CONFIG = {
    "papers_csv": os.getenv("CANDIDATE_PAPERS_CSV", "data/candidate_papers.csv"),
    "feedback_dir": Path(os.getenv("FEEDBACK_DIR", "results")),
    "curator_id_default": os.getenv("USER") or os.getenv("USERNAME", ""),
    "bioanalyzer_version": os.getenv("BIOANALYZER_VERSION", ""),
}
FEEDBACK_CSV = CONFIG["feedback_dir"] / "curator_feedback.csv"
SCREEN_COMMAND = (
    'BioAnalyzer screen --query "meconium AND microbiome" -o data/candidate_papers.csv'
)

logger = logging.getLogger(__name__)

# label -> multi-value column
VALUE_FILTERS = {
    "Host species": "Host species",
    "Body region": "Body regions",
    "Condition category": "Condition categories",
    "Sample source": "Sample sources",
}
TABLE_COLUMNS = [
    "PubMed",
    "Title",
    "Year",
    "Likely signature",
    "Host species",
    "Body regions",
    "Condition categories",
    "In BugSigDB",
    "Signature confidence",
    "Is review",
    "Body site tags",
    "Condition tags",
    "Condition tags (taxa differ)",
    "Host species tags",
    "Sample sources",
    "Journal",
    "Publication types",
    "Signature in abstract",
]


def pubmed_url(pmid: str) -> str:
    return f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"


@st.cache_data(show_spinner=False)
def _read_path(path: str, mtime: float, size: int) -> pd.DataFrame:
    # mtime and size are in the cache key so an updated file is read again.
    return cp.read_papers(path)


def _show_screen_command() -> None:
    st.markdown("To make a list of candidate papers, run this in the project folder:")
    st.code(SCREEN_COMMAND, language="bash")


def load_papers() -> Optional[pd.DataFrame]:
    """The ranked papers, or None after telling the user why there are none."""
    st.sidebar.header("Data source")
    mode = st.sidebar.radio(
        "Choose input mode", options=["Use file path", "Upload CSV"], index=0
    )
    try:
        if mode == "Upload CSV":
            uploaded = st.sidebar.file_uploader("Upload candidate papers", type=["csv"])
            if uploaded is None:
                st.info("Upload a candidate-papers CSV to begin.")
                _show_screen_command()
                return None
            raw = cp.read_papers(uploaded.getvalue())
        else:
            path = Path(
                st.sidebar.text_input("Path to CSV", value=CONFIG["papers_csv"]).strip()
            )
            if not path.is_file():
                st.info(f"No candidate papers yet: there is no file at `{path}`.")
                _show_screen_command()
                return None
            stat = path.stat()
            raw = _read_path(str(path), stat.st_mtime, stat.st_size)
    except Exception as e:
        # Only the type: this app runs standalone and cannot import the
        # project's credential masking for the message text.
        logger.error("Could not read candidate papers (%s)", type(e).__name__)
        st.error("Could not read this file. Is it a CSV file saved as UTF-8?")
        return None

    if cp.is_old_format(raw):
        st.warning(
            "This is the older curation file, with one value per field. "
            "This page now needs a list of candidate papers."
        )
        _show_screen_command()
        return None
    if not raw.empty and "PMID" not in raw.columns:
        st.error("This file has no PMID column, so it is not a candidate-papers CSV.")
        _show_screen_command()
        return None
    papers = raw if raw.empty else cp.rank_papers(raw)
    if papers.empty:
        st.info("This file has no papers in it.")
        _show_screen_command()
        return None
    if len(papers) < len(raw):
        st.caption(
            f"Skipped {len(raw) - len(papers)} row(s) with a repeated or invalid PMID."
        )
    return papers


def _yes_no_checkbox(label: str, papers: pd.DataFrame, column: str) -> bool:
    """A filter checkbox, switched off when the file has no data for it."""
    usable = bool((cp.yes_no(papers, column) != "").any())
    return st.sidebar.checkbox(label, disabled=not usable) and usable


def render_filters(papers: pd.DataFrame) -> pd.DataFrame:
    st.sidebar.header("Filters")
    search = st.sidebar.text_input(
        "Search",
        placeholder="e.g. obesity children",
        help="Finds papers with all of these words in the title, journal, PMID or tags.",
    )
    likely_only = _yes_no_checkbox(
        "Only papers with a likely signature", papers, "Likely signature"
    )
    hide_reviews = _yes_no_checkbox("Hide reviews", papers, "Is review")
    hide_in_bugsigdb = _yes_no_checkbox(
        "Hide papers already in BugSigDB", papers, "In BugSigDB"
    )
    in_bugsigdb = cp.yes_no(papers, "In BugSigDB")
    unknown = int((in_bugsigdb == "").sum())
    if unknown == len(papers):
        st.sidebar.caption("This file does not say which papers are in BugSigDB.")
    elif unknown:
        st.sidebar.caption(
            f"Not known for {unknown} paper(s); those are never hidden by this filter."
        )

    values = {}
    for label, column in VALUE_FILTERS.items():
        options = cp.column_options(papers, column)
        if options:
            values[column] = st.sidebar.multiselect(label, options=options)

    year_range = None
    known_years = cp.years(papers).dropna()
    # st.slider raises when min == max, and one year leaves nothing to filter.
    if known_years.nunique() > 1:
        full = (int(known_years.min()), int(known_years.max()))
        chosen = st.sidebar.slider("Year range", *full, full)
        # At full range the filter is off, so papers without a year stay.
        year_range = chosen if chosen != full else None

    return cp.filter_papers(
        papers,
        search=search,
        values=values,
        year_range=year_range,
        likely_only=likely_only,
        hide_reviews=hide_reviews,
        hide_in_bugsigdb=hide_in_bugsigdb,
    )


def render_table(papers: pd.DataFrame, shown: pd.DataFrame) -> None:
    likely = cp.yes_no(shown, "Likely signature")
    in_bugsigdb = cp.yes_no(shown, "In BugSigDB")
    unknown = in_bugsigdb.eq("").all()
    for box, (label, value) in zip(
        st.columns(3),
        [
            ("Papers shown", f"{len(shown)} of {len(papers)}"),
            (
                "Likely signature",
                "unknown" if likely.eq("").all() else int((likely == "yes").sum()),
            ),
            (
                "Already in BugSigDB",
                "unknown" if unknown else int((in_bugsigdb == "yes").sum()),
            ),
        ],
    ):
        box.metric(label, value)
    if shown.empty:
        st.warning("No papers match your filters.")
        return

    view = shown.assign(PubMed=shown["PMID"].map(pubmed_url))
    if "In BugSigDB" in view.columns:
        view["In BugSigDB"] = in_bugsigdb.replace("", "unknown")
    for column in ("Year", "Signature confidence"):
        if column in view.columns:  # numbers, so clicking the header sorts them
            view[column] = pd.to_numeric(view[column], errors="coerce")
    st.dataframe(
        view[[c for c in TABLE_COLUMNS if c in view.columns]],
        hide_index=True,
        height=600,
        column_config={
            "PubMed": st.column_config.LinkColumn(
                "PubMed", display_text=r"nih\.gov/(\d+)/", width="small"
            ),
            "Title": st.column_config.TextColumn(width="medium"),
            "Year": st.column_config.NumberColumn(format="%d"),
        },
    )
    st.caption(
        "Most promising papers first. Click a column header to sort, or a PMID to "
        "open the paper in PubMed."
    )
    st.download_button(
        f"Download these {len(shown)} papers (CSV)",
        data=shown.to_csv(index=False),
        file_name="candidate_papers_filtered.csv",
        mime="text/csv",
    )


def render_feedback(shown: pd.DataFrame) -> None:
    st.subheader("Record a verdict")
    try:
        feedback = cp.load_feedback(FEEDBACK_CSV)
    except Exception as e:
        logger.error("Could not read %s (%s)", FEEDBACK_CSV, type(e).__name__)
        st.error(
            f"Could not read `{FEEDBACK_CSV}`. Saving is off so that the verdicts "
            "in it are not lost. Repair or move the file, then reload this page."
        )
        return

    titles = (
        dict(zip(shown["PMID"], shown["Title"])) if "Title" in shown.columns else {}
    )
    pmid = st.selectbox(
        "Paper (type to search the papers shown above)",
        options=[""] + shown["PMID"].tolist(),
        format_func=lambda p: f"{p}  {titles.get(p, '')}" if p else "Choose a paper",
    )
    if pmid:
        st.markdown(f"[Open {pmid} in PubMed]({pubmed_url(pmid)})")
        earlier = feedback[feedback["PMID"].map(cp.clean_pmid) == pmid]
        if not earlier.empty:
            st.caption(
                "Verdicts already saved for this paper. Saving again with the same "
                "curator ID replaces that curator's verdict and comment."
            )
            st.dataframe(
                earlier[cp.FEEDBACK_COLUMNS],
                hide_index=True,
            )
        # Keys include the PMID so a new paper starts with an empty form.
        with st.form("feedback_form"):
            curator_id = st.text_input(
                "Curator ID / initials", value=CONFIG["curator_id_default"]
            )
            verdict = st.selectbox(
                "Is this paper worth curating into BugSigDB?",
                options=cp.VERDICTS,
                key=f"verdict_{pmid}",
            )
            comment = st.text_area("Comment (optional)", key=f"comment_{pmid}")
            submitted = st.form_submit_button("Save verdict")
        if submitted:
            problem = cp.feedback_problem(pmid, curator_id, verdict)
            if problem:
                st.error(problem)
            else:
                feedback = cp.upsert_feedback(
                    feedback,
                    pmid=pmid,
                    curator_id=curator_id,
                    verdict=verdict,
                    comment=comment,
                    version=CONFIG["bioanalyzer_version"],
                )
                try:
                    cp.save_feedback(feedback, FEEDBACK_CSV)
                except OSError as e:
                    logger.error(
                        "Could not write %s (%s)", FEEDBACK_CSV, type(e).__name__
                    )
                    st.error(f"Not saved: could not write to `{FEEDBACK_CSV}`.")
                    return
                st.success(f"Saved: {pmid} is {verdict} ({curator_id.strip()}).")

    with st.expander(f"All saved verdicts ({len(feedback)})"):
        if feedback.empty:
            st.write("None yet.")
            return
        st.dataframe(
            feedback.sort_values("timestamp", ascending=False)[cp.FEEDBACK_COLUMNS],
            hide_index=True,
        )
        st.download_button(
            "Download verdicts (CSV)",
            data=feedback.to_csv(index=False),
            file_name=FEEDBACK_CSV.name,
            mime="text/csv",
        )


def main() -> None:
    st.set_page_config(page_title="BioAnalyzer candidate papers", layout="wide")
    st.title("Candidate papers for BugSigDB")
    st.markdown(
        "Find PubMed papers that are likely worth curating. The tags come from the "
        "abstract and are for searching; they are not curation values."
    )
    papers = load_papers()
    if papers is None:
        return
    shown = render_filters(papers)
    render_table(papers, shown)
    st.divider()
    render_feedback(shown)


if __name__ == "__main__":
    main()
