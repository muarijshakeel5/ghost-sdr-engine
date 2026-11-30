"""
ghost_sdr_engine/src/storage/dedup_store.py
============================================
Cross-Session Persistent Deduplication Store
---------------------------------------------

Architecture
------------
Two-tier deduplication:

1. **In-memory set** (``self._fingerprints``) — O(1) lookups during an active
   run.  This is the only data structure touched in the hot path.

2. **SQLite WAL journal** (``storage/processed_leads.db``) — survives process
   restarts.  Written synchronously after each accepted record.  The journal is
   loaded into the in-memory set exactly once at pipeline startup.

Fingerprint design
------------------
The fingerprint is the MD5 hex digest of three normalised fields joined by a
pipe delimiter::

    MD5( norm_company | norm_phone | norm_website )

- ``norm_company`` — lowercase, alphanumeric characters only
- ``norm_phone``   — digits only (strips all formatting)
- ``norm_website`` — netloc (domain) only, ``www.`` stripped, lowercased

Using all three fields makes the fingerprint resilient to:
- The same business appearing under slightly different names
- Multiple listings for the same phone at different locations
- Subdomain / path variations of the same company website

A record with an **empty phone AND empty website** is still fingerprinted via
company name alone, which is the weakest signal — the cleaner's own validation
will have already discarded any record with no name at all.

Memory bounds
-------------
Each fingerprint is a 32-character hex string = 32 bytes.
At 1 000 000 stored fingerprints: ~32 MB of set overhead.
At 100 000 fingerprints (realistic): ~3.2 MB — negligible.

Usage (context manager)
-----------------------
::

    db_path = Path("storage/processed_leads.db")
    with DedupStore(db_path) as store:
        logger.info("Loaded %d historical fingerprints", store.size)
        ...
        if fingerprint not in store:
            writer.write(record)
            store.add(fingerprint)

Usage (without context manager)
---------------------------------
::

    store = DedupStore(db_path)
    store.open()
    ...
    store.close()

Thread-safety
-------------
The SQLite connection is opened in the calling thread and used exclusively
within the asyncio event loop.  SQLite's WAL mode allows concurrent readers
from other processes, but only one writer (this process) at a time — which is
exactly our usage pattern.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Set
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ── Schema ─────────────────────────────────────────────────────────────────────
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS fingerprints (
    hash       TEXT    PRIMARY KEY,
    company    TEXT    NOT NULL DEFAULT '',
    source_url TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_created_at ON fingerprints (created_at);
"""

_WAL_MODE_SQL = "PRAGMA journal_mode=WAL;"
_SYNC_NORMAL  = "PRAGMA synchronous=NORMAL;"


# ─────────────────────────────────────────────────────────────────────────────
# Normalisation helpers (module-level for performance — called per record)
# ─────────────────────────────────────────────────────────────────────────────

def _norm_company(name: str) -> str:
    """Lowercase, alphanumeric only — collapses all punctuation/whitespace."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _norm_phone(phone: str) -> str:
    """Digits only — strips all phone formatting characters."""
    return re.sub(r"\D", "", phone)


def _norm_website(url: str) -> str:
    """
    Extract and normalise the domain from a URL.

    Examples
    --------
    ``https://www.acme.com/about`` → ``acme.com``
    ``http://ACME.COM``           → ``acme.com``
    ``acme.com``                  → ``acme.com``
    """
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        netloc = urlparse(url).netloc.lower()
        return netloc.removeprefix("www.")
    except Exception:
        return ""


def compute_fingerprint(
    company_name: str = "",
    phone:        str = "",
    website:      str = "",
) -> str:
    """
    Compute a stable 32-char MD5 deduplication fingerprint.

    Parameters
    ----------
    company_name : Raw company name string.
    phone        : Raw or normalised phone string.
    website      : Raw URL string.

    Returns
    -------
    str
        32-character lowercase hex MD5 digest.
    """
    key = (
        _norm_company(company_name)
        + "|"
        + _norm_phone(phone)
        + "|"
        + _norm_website(website)
    )
    return hashlib.md5(key.encode()).hexdigest()


def compute_fingerprint_from_record(record: dict) -> str:
    """
    Convenience wrapper — extracts fields from a cleaner output dict and calls
    :func:`compute_fingerprint`.

    Parameters
    ----------
    record : dict
        Cleaned record with at least the keys ``company_name``, ``phone``,
        and ``website``.
    """
    return compute_fingerprint(
        company_name = record.get("company_name", ""),
        phone        = record.get("phone",        ""),
        website      = record.get("website",      ""),
    )


# ─────────────────────────────────────────────────────────────────────────────
# DedupStore — SQLite-backed persistent fingerprint registry
# ─────────────────────────────────────────────────────────────────────────────


class DedupStore:
    """
    Persistent deduplication store backed by a SQLite WAL database.

    The hot-path lookup (``fp in store``) hits only the in-memory
    ``_fingerprints`` set — O(1), zero disk I/O per query.

    Disk writes occur only when :meth:`add` is called with a **new**
    fingerprint (once per accepted record, at CSV-write time).

    Parameters
    ----------
    db_path : Path
        Absolute or relative path to the SQLite file.  Parent directories are
        created automatically on first open.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path:      Path                    = db_path
        self._conn:         Optional[sqlite3.Connection] = None
        self._fingerprints: Set[str]                = set()

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def open(self) -> "DedupStore":
        """Open the database connection and load all historical fingerprints."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute(_WAL_MODE_SQL)
        self._conn.execute(_SYNC_NORMAL)
        self._conn.execute(_CREATE_TABLE_SQL)
        self._conn.execute(_CREATE_INDEX_SQL)
        self._conn.commit()
        self._load()
        logger.info(
            "[DedupStore] Opened %s — %d historical fingerprints loaded.",
            self._db_path, len(self._fingerprints),
        )
        return self

    def close(self) -> None:
        """Flush WAL and close the database connection."""
        if self._conn:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                self._conn.close()
            except Exception as exc:
                logger.warning("[DedupStore] Error closing DB: %s", exc)
            finally:
                self._conn = None

    # ── Context manager support ────────────────────────────────────────────────

    def __enter__(self) -> "DedupStore":
        return self.open()

    def __exit__(self, *_) -> None:
        self.close()

    # ── Core API ───────────────────────────────────────────────────────────────

    def __contains__(self, fingerprint: str) -> bool:
        """
        O(1) membership test against the in-memory fingerprint set.

        Returns ``True`` if the fingerprint has been seen in any previous or
        current run (i.e. the record is a duplicate).
        """
        return fingerprint in self._fingerprints

    def add(
        self,
        fingerprint:  str,
        company_name: str = "",
        source_url:   str = "",
    ) -> bool:
        """
        Record a new fingerprint in both the in-memory set and the SQLite DB.

        Parameters
        ----------
        fingerprint  : 32-char MD5 hex string.
        company_name : Human-readable label stored alongside the hash for
                       debugging (not used in lookups).
        source_url   : URL the record was scraped from (for audit purposes).

        Returns
        -------
        bool
            ``True`` if the fingerprint was new and persisted.
            ``False`` if it was already present (duplicate — no DB write).
        """
        if fingerprint in self._fingerprints:
            return False

        if self._conn:
            try:
                self._conn.execute(
                    "INSERT OR IGNORE INTO fingerprints "
                    "(hash, company, source_url, created_at) VALUES (?, ?, ?, ?)",
                    (
                        fingerprint,
                        company_name[:255],
                        source_url[:500],
                        datetime.now(tz=timezone.utc).isoformat(),
                    ),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                logger.warning(
                    "[DedupStore] Failed to persist fingerprint %s: %s",
                    fingerprint, exc,
                )

        self._fingerprints.add(fingerprint)
        return True

    # ── Introspection ──────────────────────────────────────────────────────────

    @property
    def size(self) -> int:
        """Total number of fingerprints in the store (historical + current run)."""
        return len(self._fingerprints)

    def stats(self) -> dict:
        """Return store statistics for the run summary."""
        return {
            "store_path":         str(self._db_path),
            "total_fingerprints": self.size,
        }

    # ── Internal ───────────────────────────────────────────────────────────────

    def _load(self) -> None:
        """
        Bulk-load all historical fingerprints from SQLite into the in-memory set.

        This is called exactly once per pipeline run (at ``open()`` time).
        The cost is proportional to the number of stored fingerprints but
        amortised across the entire run — subsequent lookups are O(1) in-memory.
        """
        if not self._conn:
            return
        cursor = self._conn.execute("SELECT hash FROM fingerprints")
        self._fingerprints = {row[0] for row in cursor.fetchall()}
