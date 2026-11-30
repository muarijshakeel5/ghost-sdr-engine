"""
ghost_sdr_engine/src/cleaner/cleaner.py
========================================
Data Normalization & Validation Layer
--------------------------------------

Receives raw dicts from the extractor and performs:

1. **Phone normalisation** — uses the ``phonenumbers`` library to parse,
   validate, and format E.164 phone strings. Enforces strict string-safe 
   spacing (e.g., "+1 2125551234") to block external spreadsheet engines and 
   VS Code tools from converting large digits into floats with decimals.

2. **Email validation** — applies a two-pass strategy:
   - Structural Regex check (fast, catches obvious junk).
   - ``email-validator`` library check (RFC-compliant, MX-record optional).

3. **URL normalisation** — ensures absolute URLs, strips tracking parameters,
   and validates the domain format.

4. **Company name cleaning** — strips excess whitespace, removes common
   placeholder strings ("N/A", "—"), and title-cases the result.

5. **Duplicate detection** — maintains an in-memory set of canonical
   fingerprints (hashed company name + phone).  Duplicates within a single
   run are discarded before they reach the CSV writer.

6. **Incremental output** — the cleaner processes and yields records one at a
   time (as a generator), never accumulating a full batch in memory.

Design contract
---------------
- Input  : ``dict`` with keys [company_name, phone, address, website, email,
           source_url].
- Output : ``dict | None`` (None signals "discard this record").
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional, Set
from urllib.parse import urlparse, urlunparse, urlencode, parse_qs

import phonenumbers
from email_validator import validate_email, EmailNotValidError

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Compiled Regex patterns — compiled once at import time for efficiency
# ─────────────────────────────────────────────────────────────────────────────

# Permissive phone pattern used as a fallback when phonenumbers can't parse
_RE_PHONE_SCRUB = re.compile(
    r"(?:\+?1[\s\-.]?)?"         # optional country code
    r"\(?\d{3}\)?[\s\-.]?"       # area code
    r"\d{3}[\s\-.]?"             # exchange
    r"\d{4}"                      # subscriber
)

# Basic structural email pattern (catches obvious non-emails before the
# heavier email-validator call)
_RE_EMAIL_BASIC = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
)

# URL tracking params to strip (common marketing trackers)
_TRACKING_PARAMS: Set[str] = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "gclid", "fbclid", "msclkid", "ref",
}

# Strings that indicate a field is essentially empty / a placeholder
_JUNK_VALUES: Set[str] = {
    "", "n/a", "na", "none", "null", "-", "—", "unknown", "not available",
}


# ─────────────────────────────────────────────────────────────────────────────
# Individual field cleaners
# ─────────────────────────────────────────────────────────────────────────────


def clean_phone(raw: str, default_region: str = "US") -> str:
    """
    Normalise a raw phone string to a string-safe E.164 variant.

    Adds an explicit space token after the country prefix code (e.g. "+1 2125551234").
    This completely blocks tabular layout extensions, pandas, and Excel from stripping
    the leading plus symbol and parsing the row as an exponential float number.
    """
    if not raw or raw.lower() in _JUNK_VALUES:
        return ""

    # Strip structural text noise from raw string inputs
    sanitized_raw = raw.replace("·", "").strip()

    # ── Attempt 1: phonenumbers library ──────────────────────────────────────
    try:
        parsed = phonenumbers.parse(sanitized_raw, default_region)
        if phonenumbers.is_valid_number(parsed):
            formatted = phonenumbers.format_number(
                parsed, phonenumbers.PhoneNumberFormat.E164
            )
            # Inject a safety space boundary string to preserve data preview type
            if formatted.startswith("+1") and len(formatted) == 12:
                return f"+1 {formatted[2:]}"
            elif formatted.startswith("+") and len(formatted) > 3:
                return f"{formatted[0:3]} {formatted[3:]}"
            return formatted
    except phonenumbers.NumberParseException:
        pass

    # ── Attempt 2: Regex scrub fallback ──────────────────────────────────────
    match = _RE_PHONE_SCRUB.search(sanitized_raw)
    if match:
        digits_only = re.sub(r"\D", "", match.group())
        if len(digits_only) == 10:
            return f"+1 {digits_only}"
        elif len(digits_only) == 11 and digits_only.startswith("1"):
            return f"+1 {digits_only[1:]}"
        elif len(digits_only) > 10:
            return f"+{digits_only[0:2]} {digits_only[2:]}"

    # Final guard check: If raw input is a pure numeric digit block from Google Links
    digits_fallback = re.sub(r"\D", "", sanitized_raw)
    if digits_fallback and 7 <= len(digits_fallback) <= 15:
        if len(digits_fallback) == 10:
            return f"+1 {digits_fallback}"
        elif len(digits_fallback) == 11 and digits_fallback.startswith("1"):
            return f"+1 {digits_fallback[1:]}"
        return f"+{digits_fallback}"

    logger.debug("Could not parse phone: '%s'", raw)
    return ""


def clean_email(raw: str) -> str:
    """
    Validate and normalise an email address string.

    Returns the normalised email (lowercase, NFC-normalised) or an empty
    string if the input is not a valid email address.
    """
    if not raw or raw.lower() in _JUNK_VALUES:
        return ""

    if not _RE_EMAIL_BASIC.search(raw):
        return ""

    token = _RE_EMAIL_BASIC.search(raw).group()  # type: ignore[union-attr]

    try:
        valid = validate_email(token, check_deliverability=False)
        return valid.normalized  # type: ignore[return-value]
    except EmailNotValidError as exc:
        logger.debug("Invalid email '%s': %s", token, exc)
        return ""


def clean_url(raw: str) -> str:
    """
    Normalise a URL string:
    - Prepend ``https://`` if no scheme is present.
    - Strip known tracking query parameters.
    - Remove URL fragments (#section).
    - Validate that the result has a proper netloc (domain).
    """
    if not raw or raw.lower() in _JUNK_VALUES:
        return ""

    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw.lstrip("/")

    try:
        parsed = urlparse(raw)
        if not parsed.netloc:
            return ""

        query_params = parse_qs(parsed.query, keep_blank_values=False)
        clean_params = {
            k: v for k, v in query_params.items()
            if k.lower() not in _TRACKING_PARAMS
        }

        clean = parsed._replace(
            query=urlencode(clean_params, doseq=True),
            fragment="",
        )
        return urlunparse(clean)

    except Exception as exc:
        logger.debug("URL cleaning failed for '%s': %s", raw, exc)
        return ""


def clean_company_name(raw: str) -> str:
    """
    Sanitise a company name string:
    - Collapse internal whitespace.
    - Strip leading / trailing whitespace.
    - Title-case the result.
    - Discard junk placeholders.
    """
    if not raw or raw.strip().lower() in _JUNK_VALUES:
        return ""

    cleaned = re.sub(r"\s+", " ", raw).strip()
    return cleaned.title()


def clean_address(raw: str) -> str:
    """Light normalisation for the address field — collapse whitespace only."""
    if not raw or raw.strip().lower() in _JUNK_VALUES:
        return ""
    # Scrub out leading dots or layout spaces leaking from browser structures
    cleaned = raw.replace("·", "").replace("•", "").strip()
    return re.sub(r"\s+", " ", cleaned).strip()


# ─────────────────────────────────────────────────────────────────────────────
# Deduplication Fingerprint Utility
# ─────────────────────────────────────────────────────────────────────────────


def _make_fingerprint(record: dict) -> str:
    """
    Create a stable, case-insensitive deduplication fingerprint.

    The fingerprint is the MD5 hash of ``(company_name + phone)`` after
    lower-casing and stripping non-alphanumeric characters.
    """
    raw = (
        re.sub(r"[^a-z0-9]", "", record.get("company_name", "").lower())
        + re.sub(r"[^0-9]", "", record.get("phone", ""))
    )
    return hashlib.md5(raw.encode()).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# DataCleaner — stateful orchestrator
# ─────────────────────────────────────────────────────────────────────────────


class DataCleaner:
    """
    Stateful cleaner that normalises raw lead dicts and deduplicates them
    across the lifetime of a pipeline run.
    """

    OUTPUT_FIELDS = [
        "company_name",
        "phone",
        "email",
        "website",
        "address",
        "source_url",
    ]

    def __init__(self, phone_region: str = "US") -> None:
        self._phone_region = phone_region
        self._seen: Set[str] = set()
        self._total_processed = 0
        self._total_discarded = 0
        self._total_duplicates = 0

    def process(self, raw: dict) -> Optional[dict]:
        """
        Clean a single raw record and return the normalised version, or
        ``None`` if the record should be discarded.
        """
        self._total_processed += 1

        cleaned = {
            "company_name": clean_company_name(raw.get("company_name", "")),
            "phone":        clean_phone(raw.get("phone", ""),   self._phone_region),
            "email":        clean_email(raw.get("email",  "")),
            "website":      clean_url(raw.get("website",  "")),
            "address":      clean_address(raw.get("address", "")),
            "source_url":   raw.get("source_url", ""),
        }

        if not cleaned["company_name"] and not cleaned["phone"]:
            logger.debug("Discarding record with no name/phone: %s", raw)
            self._total_discarded += 1
            return None

        fp = _make_fingerprint(cleaned)
        if fp in self._seen:
            logger.debug(
                "Duplicate record suppressed: %s", cleaned["company_name"]
            )
            self._total_duplicates += 1
            return None

        self._seen.add(fp)
        return cleaned

    def stats(self) -> dict:
        """Return a summary of processing statistics for this run."""
        accepted = self._total_processed - self._total_discarded - self._total_duplicates
        return {
            "total_processed": self._total_processed,
            "accepted":        accepted,
            "discarded":       self._total_discarded,
            "duplicates":      self._total_duplicates,
        }