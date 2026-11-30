"""
tests/test_cleaner.py
======================
Unit tests for the DataCleaner and its individual field-cleaning utilities.

Run with:
    pytest tests/test_cleaner.py -v
"""

from __future__ import annotations

import pytest

from src.cleaner.cleaner import (
    DataCleaner,
    clean_phone,
    clean_email,
    clean_url,
    clean_company_name,
    clean_address,
)


# ─────────────────────────────────────────────────────────────────────────────
# Phone tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCleanPhone:
    def test_standard_us_number(self):
        assert clean_phone("(212) 555-1234") == "+12125551234"

    def test_number_with_dashes(self):
        assert clean_phone("212-555-1234") == "+12125551234"

    def test_number_with_country_code(self):
        assert clean_phone("+1 (800) 555-0199") == "+18005550199"

    def test_junk_returns_empty(self):
        assert clean_phone("N/A") == ""

    def test_empty_string_returns_empty(self):
        assert clean_phone("") == ""

    def test_none_like_string_returns_empty(self):
        assert clean_phone("none") == ""


# ─────────────────────────────────────────────────────────────────────────────
# Email tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCleanEmail:
    def test_valid_email(self):
        result = clean_email("Test.User@Example.COM")
        assert result == "test.user@example.com"

    def test_email_embedded_in_text(self):
        result = clean_email("Contact us at sales@acme.io today!")
        assert result == "sales@acme.io"

    def test_invalid_email(self):
        assert clean_email("not-an-email") == ""

    def test_empty_returns_empty(self):
        assert clean_email("") == ""

    def test_junk_returns_empty(self):
        assert clean_email("—") == ""


# ─────────────────────────────────────────────────────────────────────────────
# URL tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCleanUrl:
    def test_full_url_preserved(self):
        result = clean_url("https://www.example.com/about")
        assert result == "https://www.example.com/about"

    def test_scheme_added_when_missing(self):
        result = clean_url("www.example.com")
        assert result.startswith("https://")

    def test_tracking_params_stripped(self):
        url = "https://example.com/page?utm_source=google&id=42"
        result = clean_url(url)
        assert "utm_source" not in result
        assert "id=42" in result

    def test_fragment_removed(self):
        result = clean_url("https://example.com/page#section1")
        assert "#" not in result

    def test_empty_returns_empty(self):
        assert clean_url("") == ""


# ─────────────────────────────────────────────────────────────────────────────
# Company name tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCleanCompanyName:
    def test_title_case_applied(self):
        assert clean_company_name("ACME CORPORATION") == "Acme Corporation"

    def test_excess_whitespace_collapsed(self):
        assert clean_company_name("  Foo   Bar  Inc  ") == "Foo Bar Inc"

    def test_junk_returns_empty(self):
        assert clean_company_name("N/A") == ""

    def test_em_dash_returns_empty(self):
        assert clean_company_name("—") == ""


# ─────────────────────────────────────────────────────────────────────────────
# DataCleaner integration tests
# ─────────────────────────────────────────────────────────────────────────────


class TestDataCleaner:
    def _make_raw(self, **overrides) -> dict:
        base = {
            "company_name": "Acme Corp",
            "phone":        "(212) 555-0100",
            "email":        "contact@acme.com",
            "website":      "https://acme.com",
            "address":      "123 Main St, New York, NY",
            "source_url":   "https://yellowpages.com",
        }
        base.update(overrides)
        return base

    def test_valid_record_passes_through(self):
        cleaner = DataCleaner()
        result = cleaner.process(self._make_raw())
        assert result is not None
        assert result["company_name"] == "Acme Corp"
        assert result["phone"] == "+12125550100"

    def test_duplicate_suppressed(self):
        cleaner = DataCleaner()
        cleaner.process(self._make_raw())           # first — accepted
        duplicate = cleaner.process(self._make_raw())  # second — suppressed
        assert duplicate is None

    def test_record_with_no_name_or_phone_discarded(self):
        cleaner = DataCleaner()
        result = cleaner.process(
            self._make_raw(company_name="", phone="")
        )
        assert result is None

    def test_stats_accumulate_correctly(self):
        cleaner = DataCleaner()
        cleaner.process(self._make_raw())            # accepted
        cleaner.process(self._make_raw())            # duplicate
        cleaner.process(self._make_raw(company_name="", phone=""))  # discarded

        stats = cleaner.stats()
        assert stats["total_processed"] == 3
        assert stats["accepted"] == 1
        assert stats["duplicates"] == 1
        assert stats["discarded"] == 1
