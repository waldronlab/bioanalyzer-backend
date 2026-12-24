"""
Tests for credential masking utility.

Tests that API keys and other sensitive credentials are properly masked
in logs and error messages.
"""

import pytest
from app.utils.credential_masking import (
    mask_credential,
    mask_string,
    mask_dict,
    safe_log_message,
    mask_exception_message,
)


class TestMaskCredential:
    """Test the mask_credential function."""

    def test_mask_long_api_key(self):
        """Test masking a long API key."""
        # Built at runtime so no key-shaped literal trips secret scanners.
        api_key = "AIza" + "0" * 36 + "xyz"
        masked = mask_credential(api_key)
        assert masked.endswith("xyz")
        assert masked.startswith("****")
        assert len(masked) > 4
        assert api_key not in masked

    def test_mask_short_value(self):
        """Test masking a short value."""
        short_key = "short"
        masked = mask_credential(short_key)
        assert masked == "****"

    def test_mask_empty_string(self):
        """Test masking an empty string."""
        assert mask_credential("") == "****"

    def test_mask_none(self):
        """Test masking None value."""
        assert mask_credential(None) == "****"

    def test_mask_custom_show_last(self):
        """Test masking with custom show_last parameter."""
        api_key = "AIzaSyD1234567890abcdef"
        masked = mask_credential(api_key, show_last=6)
        assert masked.endswith("abcdef")
        assert len(masked) == len(api_key) - 6 + 6  # All but last 6 are masked

    def test_mask_openai_key(self):
        """Test masking OpenAI API key format."""
        openai_key = "sk-1234567890abcdefghijklmnopqrstuvwxyz"
        masked = mask_credential(openai_key)
        assert masked.endswith("xyz")
        assert "sk-" not in masked or masked.count("sk-") == 0  # Should be masked


class TestMaskString:
    """Test the mask_string function."""

    def test_mask_api_key_in_text(self):
        """Test masking API key found in text."""
        text = "Error: API key AIzaSyD1234567890abcdef is invalid"
        masked = mask_string(text)
        assert "AIzaSyD1234567890abcdef" not in masked
        assert "****" in masked or "cdef" in masked

    def test_mask_multiple_keys(self):
        """Test masking multiple API keys in text."""
        text = "Keys: AIzaSyD1234567890abcdef and sk-1234567890abcdef"
        masked = mask_string(text)
        assert "AIzaSyD1234567890abcdef" not in masked
        assert "sk-1234567890abcdef" not in masked

    def test_mask_env_var_format(self):
        """Test masking environment variable format."""
        text = "GEMINI_API_KEY=AIzaSyD1234567890abcdef"
        masked = mask_string(text)
        assert "AIzaSyD1234567890abcdef" not in masked

    def test_no_mask_regular_text(self):
        """Test that regular text is not masked."""
        text = "This is a regular error message without any API keys"
        masked = mask_string(text)
        assert masked == text

    def test_mask_bearer_token(self):
        """Test masking Bearer token format."""
        text = "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        masked = mask_string(text)
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in masked


class TestMaskDict:
    """Test the mask_dict function."""

    def test_mask_api_key_in_dict(self):
        """Test masking API key in dictionary."""
        data = {"api_key": "AIzaSyD1234567890abcdef", "name": "test", "other": "value"}
        masked = mask_dict(data)
        assert masked["api_key"] != data["api_key"]
        assert masked["api_key"].startswith("****")
        assert masked["name"] == "test"  # Non-sensitive keys unchanged
        assert masked["other"] == "value"

    def test_mask_nested_dict(self):
        """Test masking in nested dictionaries."""
        data = {"config": {"api_key": "AIzaSyD1234567890abcdef", "other": "value"}}
        masked = mask_dict(data)
        assert masked["config"]["api_key"] != data["config"]["api_key"]
        assert masked["config"]["other"] == "value"

    def test_mask_multiple_key_names(self):
        """Test masking various key name formats."""
        data = {
            "api_key": "key1",
            "API_KEY": "key2",
            "secret": "secret1",
            "token": "token1",
        }
        masked = mask_dict(data)
        assert masked["api_key"].startswith("****")
        assert masked["API_KEY"].startswith("****")
        assert masked["secret"].startswith("****")
        assert masked["token"].startswith("****")


class TestSafeLogMessage:
    """Test the safe_log_message function."""

    def test_safe_log_with_api_key(self):
        """Test creating safe log message with API key."""
        api_key = "AIzaSyD1234567890abcdef"
        message = safe_log_message("API key %s failed", api_key)
        assert api_key not in message
        assert "****" in message

    def test_safe_log_with_format_string(self):
        """Test safe log message with format string."""
        api_key = "AIzaSyD1234567890abcdef"
        message = safe_log_message("Error: API key {} is invalid", api_key)
        assert api_key not in message


class TestMaskExceptionMessage:
    """Test the mask_exception_message function."""

    def test_mask_exception_with_api_key(self):
        """Test masking exception message containing API key."""
        error_msg = "API key AIzaSyD1234567890abcdef is invalid"
        exc = ValueError(error_msg)
        masked = mask_exception_message(exc)
        assert "AIzaSyD1234567890abcdef" not in masked
        assert "invalid" in masked  # Non-sensitive parts should remain

    def test_mask_exception_without_credentials(self):
        """Test masking exception without credentials."""
        exc = ValueError("Regular error message")
        masked = mask_exception_message(exc)
        assert "Regular error message" in masked

    def test_mask_exception_with_env_var(self):
        """Test masking exception with environment variable."""
        error_msg = "GEMINI_API_KEY=AIzaSyD1234567890abcdef not found"
        exc = ValueError(error_msg)
        masked = mask_exception_message(exc)
        assert "AIzaSyD1234567890abcdef" not in masked


class TestRealWorldScenarios:
    """Test real-world scenarios where credentials might be exposed."""

    def test_error_message_with_full_key(self):
        """Test error message that might contain full API key."""
        error = "Authentication failed with key: AIzaSyD1234567890abcdef"
        masked = mask_string(error)
        assert "AIzaSyD1234567890abcdef" not in masked

    def test_log_message_with_key(self):
        """Test log message that might contain API key."""
        log_msg = (
            "Request failed: {'api_key': 'AIzaSyD1234567890abcdef', 'status': 'error'}"
        )
        masked = mask_string(log_msg)
        assert "AIzaSyD1234567890abcdef" not in masked

    def test_traceback_with_key(self):
        """Test traceback that might contain API key."""
        traceback_text = """
        File "test.py", line 10, in function
            api_key = "AIzaSyD1234567890abcdef"
        ValueError: Invalid API key
        """
        masked = mask_string(traceback_text)
        assert "AIzaSyD1234567890abcdef" not in masked


class TestProviderKeyShapes:
    """Regression: hyphenated provider keys and quoted key=value forms.

    `sk-[0-9A-Za-z]{16,}` stopped at the first hyphen, so Anthropic
    ("sk-ant-api03-...") and OpenAI project ("sk-proj-...") keys were passed
    through mask_exception_message() unmasked into logs and HTTP error text.
    """

    # Built at runtime so no key-shaped literal trips secret scanners.
    ANTHROPIC_KEY = "sk-" + "ant-api03-" + "Ab1_Cd2-" * 6 + "Zz9"
    OPENAI_PROJECT_KEY = "sk-" + "proj-" + "Q1w2_E3r4-" * 5 + "T5y6"

    def test_anthropic_key_is_masked(self):
        msg = f"AuthenticationError: invalid x-api-key {self.ANTHROPIC_KEY}"
        masked = mask_string(msg)
        assert self.ANTHROPIC_KEY not in masked
        assert "ant-api03-Ab1" not in masked
        assert masked.startswith("AuthenticationError: invalid x-api-key ")

    def test_openai_project_key_is_masked(self):
        masked = mask_exception_message(
            ValueError(f"Incorrect API key provided: {self.OPENAI_PROJECT_KEY}.")
        )
        assert self.OPENAI_PROJECT_KEY not in masked
        assert "proj-Q1w2" not in masked

    def test_plain_openai_key_still_masked(self):
        key = "sk-" + "1234567890abcdefghijklmnop"
        assert key not in mask_string(f"key {key} rejected")

    def test_hyphenated_words_are_not_over_masked(self):
        # "sk-" inside an ordinary word must not trigger key masking now that
        # hyphens are allowed in the key body.
        text = "used a risk-adjusted-regression-model and a task-specific-pipeline"
        assert mask_string(text) == text

    @pytest.mark.parametrize(
        "template",
        [
            'api_key="{v}"',
            "api_key='{v}'",
            '{{"api_key": "{v}"}}',
            "token={v}",
        ],
    )
    def test_quoted_and_json_key_value_forms_are_masked(self, template):
        value = "abcDEF123/ghiJKL456+mnoPQR789=="
        masked = mask_string(template.format(v=value))
        assert value not in masked
        # Not even the leading part of a base64-ish value survives.
        assert "abcDEF123/" not in masked
