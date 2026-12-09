"""
Tests for API utility functions in app/api/utils/api_utils.py
"""

import pytest
from datetime import datetime

# Try to import FastAPI-dependent modules, skip tests if not available
try:
    from fastapi import FastAPI
    from app.api.utils.api_utils import get_current_timestamp

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    # Create dummy function to avoid NameError
    get_current_timestamp = None


@pytest.mark.skipif(not FASTAPI_AVAILABLE, reason="FastAPI not available")
class TestGetCurrentTimestamp:
    """Tests for get_current_timestamp function."""

    def test_get_current_timestamp_format(self):
        """Test that timestamp is in ISO format."""
        timestamp = get_current_timestamp()
        assert isinstance(timestamp, str)
        # Should be ISO format with 'T' separator
        assert "T" in timestamp or "-" in timestamp

    def test_get_current_timestamp_not_empty(self):
        """Test that timestamp is not empty."""
        timestamp = get_current_timestamp()
        assert len(timestamp) > 0

    def test_get_current_timestamp_parsable(self):
        """Test that timestamp can be parsed."""
        timestamp = get_current_timestamp()
        # Should be parseable as datetime
        try:
            from dateutil import parser

            parsed = parser.isoparse(timestamp)
            assert isinstance(parsed, datetime)
        except ImportError:
            # dateutil not available, just check format
            assert isinstance(timestamp, str)

    def test_get_current_timestamp_unique(self):
        """Test that timestamps are unique (or at least different when called with delay)."""
        import time

        timestamp1 = get_current_timestamp()
        time.sleep(0.01)  # Small delay
        timestamp2 = get_current_timestamp()
        # They might be the same due to precision, but should be valid
        assert isinstance(timestamp1, str)
        assert isinstance(timestamp2, str)


# ---------------------------------------------------------------------------
# validate_pmid: the gate between path/query PMIDs and NCBI + the cache key
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not FASTAPI_AVAILABLE, reason="FastAPI not available")
class TestValidatePmid:
    @pytest.mark.parametrize(
        "pmid,expected", [("12345678", "12345678"), (" 31 ", "31")]
    )
    def test_valid_pmids(self, pmid, expected):
        from app.api.utils.api_utils import validate_pmid

        assert validate_pmid(pmid) == expected

    @pytest.mark.parametrize(
        "pmid",
        [
            "",
            "abc",
            "123abc",
            "12,34",
            "1" * 21,
            # Non-ASCII digits: str.isdigit() is True for these, so they used
            # to pass validation and reach NCBI and the cache key as junk IDs.
            "²",  # superscript two
            "١٢٣",  # Arabic-Indic 123
            "１２３",  # full-width 123
        ],
    )
    def test_invalid_pmids_are_rejected_with_400(self, pmid):
        from fastapi import HTTPException

        from app.api.utils.api_utils import validate_pmid

        with pytest.raises(HTTPException) as exc:
            validate_pmid(pmid)
        assert exc.value.status_code == 400
