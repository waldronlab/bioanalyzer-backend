"""Data logic for the candidate-paper table (curator_table/app.py): load, rank,
filter, and save paper verdicts. No Streamlit here, so it can be tested alone.

Every cell is read as text and kept as it is in the file, so the filtered
download has the same format as the input.
"""

from __future__ import annotations

import io
import os
import re
from pathlib import Path
from typing import Mapping, Optional, Sequence, Union

import pandas as pd

SEPARATOR = "; "
# Shown as a filter choice for papers whose cell is empty.
NOT_GIVEN = "(not given)"

SEARCH_COLUMNS = [
    "PMID",
    "Title",
    "Journal",
    "Host species",
    "Body regions",
    "Condition categories",
    "Body site tags",
    "Condition tags",
    "Host species tags",
    "Sample sources",
    "Condition tags (taxa differ)",
]
# Only in the older 20-column curator-desk export, never in a candidate list.
OLD_FORMAT_COLUMNS = {
    "Host Species",
    "Body Site",
    "Condition",
    "Sequencing Type",
    "Differential Abundance",
    "In bsgdb",
}

NOT_REVIEWED = "Not reviewed"
VERDICTS = [NOT_REVIEWED, "Curatable", "Not curatable", "Uncertain"]
FEEDBACK_COLUMNS = [
    "PMID",
    "curator_id",
    "overall_verdict",
    "comment",
    "timestamp",
    "bioanalyzer_version",
]


# -----------------------------
# Candidate papers
# -----------------------------
def read_papers(source: Union[str, Path, bytes]) -> pd.DataFrame:
    """Read a candidate-papers CSV (path or uploaded bytes) as text.
    An empty file gives an empty table; a malformed one raises."""
    buf = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        df = pd.read_csv(buf, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except pd.errors.EmptyDataError:
        return pd.DataFrame()
    if not isinstance(df.index, pd.RangeIndex):
        # pandas takes the first column as the index when rows have more cells
        # than the header, which would shift every column.
        raise ValueError("rows have more cells than the header")
    return df.fillna("")


def is_old_format(df: pd.DataFrame) -> bool:
    return "Likely signature" not in df.columns and bool(
        OLD_FORMAT_COLUMNS & set(df.columns)
    )


def clean_pmid(value) -> str:
    """'123', ' 123 ' or '123.0' -> '123'; anything else -> ''."""
    match = re.fullmatch(r"\s*0*([1-9]\d{0,9})(?:\.0+)?\s*", str(value))
    return match.group(1) if match else ""


def years(df: pd.DataFrame) -> pd.Series:
    if "Year" not in df.columns:
        return pd.Series(float("nan"), index=df.index)
    return pd.to_numeric(df["Year"], errors="coerce")


def yes_no(df: pd.DataFrame, column: str) -> pd.Series:
    """'yes', 'no' or '' (unknown). A missing column is unknown, never 'no'."""
    if column not in df.columns:
        return pd.Series("", index=df.index)
    values = df[column].str.strip().str.lower()
    return values.where(values.isin(["yes", "no"]), "")


def rank_papers(df: pd.DataFrame) -> pd.DataFrame:
    """One row per valid PMID: likely signature first (yes, unknown, no), then
    confidence, year and PMID, all highest first."""
    df = df.assign(PMID=df["PMID"].map(clean_pmid))
    df = df[df["PMID"] != ""]
    confidence = (
        pd.to_numeric(df["Signature confidence"], errors="coerce")
        if "Signature confidence" in df.columns
        else pd.Series(float("nan"), index=df.index)
    )
    keys = pd.DataFrame(
        {
            "likely": yes_no(df, "Likely signature").map({"yes": 0, "": 1, "no": 2}),
            "confidence": -confidence,
            "year": -years(df),
            "pmid": -df["PMID"].astype("int64"),
        }
    )
    order = keys.sort_values(list(keys.columns), na_position="last").index
    return df.loc[order].drop_duplicates("PMID").reset_index(drop=True)


def split_values(cell: str) -> list[str]:
    """The values of a multi-value cell; [NOT_GIVEN] if it is empty."""
    values = [v.strip() for v in cell.split(SEPARATOR) if v.strip()]
    return values or [NOT_GIVEN]


def column_options(df: pd.DataFrame, column: str) -> list[str]:
    """Distinct single values of a column, A to Z, with NOT_GIVEN last."""
    if column not in df.columns:
        return []
    found = {v for cell in df[column] for v in split_values(cell)}
    return sorted(found, key=lambda v: (v == NOT_GIVEN, v.lower()))


def filter_papers(
    df: pd.DataFrame,
    *,
    search: str = "",
    values: Optional[Mapping[str, Sequence[str]]] = None,
    year_range: Optional[tuple[int, int]] = None,
    likely_only: bool = False,
    hide_reviews: bool = False,
    hide_in_bugsigdb: bool = False,
) -> pd.DataFrame:
    """Rows matching every filter, in their current order.

    search: every word must appear somewhere in SEARCH_COLUMNS.
    values: column -> chosen values; a paper matches with any one of them.
    The two hide filters drop only a clear "yes", so unknown papers stay.
    """
    keep = pd.Series(True, index=df.index)
    if search.strip():
        text = pd.Series("", index=df.index)
        for column in SEARCH_COLUMNS:
            if column in df.columns:
                text = text + "\n" + df[column].str.lower()
        for word in search.lower().split():
            keep &= text.str.contains(word, regex=False)
    for column, chosen in (values or {}).items():
        if chosen and column in df.columns:
            wanted = set(chosen)
            keep &= df[column].map(lambda c: bool(wanted & set(split_values(c))))
    if year_range:
        keep &= years(df).between(*year_range)
    if likely_only:
        keep &= yes_no(df, "Likely signature") == "yes"
    if hide_reviews:
        keep &= yes_no(df, "Is review") != "yes"
    if hide_in_bugsigdb:
        keep &= yes_no(df, "In BugSigDB") != "yes"
    return df[keep]


# -----------------------------
# Paper verdicts
# -----------------------------
def load_feedback(csv_path: Path) -> pd.DataFrame:
    """Saved verdicts, as text, with every column the file has (files from the
    old value-entry form have many more than FEEDBACK_COLUMNS).

    Raises if the file cannot be read: treating it as empty would let the next
    save overwrite it.
    """
    parquet_path = csv_path.with_suffix(".parquet")
    if csv_path.exists():
        df = read_papers(csv_path)
    elif parquet_path.exists():
        # Older versions also wrote a Parquet copy; use it if the CSV is gone.
        df = pd.read_parquet(parquet_path)
        df = df.astype(object).where(df.notna(), "").astype(str)
    else:
        df = pd.DataFrame()
    for column in FEEDBACK_COLUMNS:
        if column not in df.columns:
            df[column] = pd.Series("", index=df.index, dtype=str)
    return df


def feedback_problem(pmid: str, curator_id: str, verdict: str) -> Optional[str]:
    """Why this verdict cannot be saved, or None if it can."""
    if not clean_pmid(pmid):
        return "Please choose a paper."
    if not curator_id.strip():
        return "Please enter your curator ID or initials."
    if verdict == NOT_REVIEWED or verdict not in VERDICTS:
        return "Please choose a verdict: Curatable, Not curatable or Uncertain."
    return None


def upsert_feedback(
    existing: pd.DataFrame,
    *,
    pmid: str,
    curator_id: str,
    verdict: str,
    comment: str = "",
    version: str = "",
) -> pd.DataFrame:
    """Add a verdict, or replace this curator's earlier one for the paper.
    Other rows, and any other columns of the replaced row, are not touched."""
    problem = feedback_problem(pmid, curator_id, verdict)
    if problem:
        raise ValueError(problem)
    row = {
        "PMID": clean_pmid(pmid),
        "curator_id": curator_id.strip(),
        "overall_verdict": verdict,
        "comment": comment.strip(),
        "timestamp": pd.Timestamp.now(tz="UTC").isoformat(),
        "bioanalyzer_version": version.strip(),
    }
    same = (existing["PMID"].map(clean_pmid) == row["PMID"]) & (
        existing["curator_id"].str.strip() == row["curator_id"]
    )
    if same.any():
        out = existing.copy()
        last = out.index[same][-1]
        for column, value in row.items():
            out.loc[last, column] = value
        return out
    return pd.concat([existing, pd.DataFrame([row])], ignore_index=True).fillna("")


def save_feedback(df: pd.DataFrame, csv_path: Path) -> None:
    """Write the CSV through a temporary file, so a failed write cannot leave
    a half-written one."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = csv_path.with_name(csv_path.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, csv_path)
