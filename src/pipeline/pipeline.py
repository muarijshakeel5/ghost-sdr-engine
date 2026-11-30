"""
ghost_sdr_engine/src/pipeline/pipeline.py
==========================================
Main Pipeline Coordinator — Ghost SDR Engine
---------------------------------------------

This is the **single entry point** for a complete pipeline run.  It wires
together every other module in the correct order and manages the async event
loop lifecycle.

Python 3.14 / asyncio compatibility notes
-----------------------------------------
- ``asyncio.Runner`` (introduced 3.11, canonical in 3.14) replaces the
  deprecated ``new_event_loop() / run_until_complete() / loop.close()`` triad.
- SIGTERM handling is registered *inside* the running coroutine via
  ``asyncio.get_running_loop()`` — avoids the removed ``asyncio.all_tasks(loop)``
  overload and any external loop-handle leaks.
- ``asyncio.CancelledError`` is re-raised rather than swallowed so that
  ``asyncio.Runner`` can perform its own clean-up on cancellation.

Responsibilities
----------------
1. Load and validate settings (config.py).
2. Configure logging (logging_setup.py).
3. Boot the BrowserPool (browser_pool.py).
4. Drive the async extraction generator (extractor.py).
5. Pass each raw record through the DataCleaner (cleaner.py).
6. Stream clean records incrementally to a timestamped CSV (csv_writer.py).
7. Emit a run summary (stats + output path) on completion or interruption.

Memory Model
------------
The pipeline never holds more than a single decoded record in memory at a time
between the extractor and the CSV writer.  The only significant in-memory
state is the DataCleaner's deduplication fingerprint set, which grows at
~32 bytes per unique record (MD5 hex string).

Interruption Handling
---------------------
``KeyboardInterrupt`` is caught gracefully: the CSV file is flushed and closed
before the process exits, so no data is lost on Ctrl+C.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import logging
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.config import load_settings, configure_logging, Settings
from src.browser import BrowserPool
from src.extractor import run_extraction_pipeline
from src.cleaner import DataCleaner

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# CSV Writer — incremental, memory-safe file stream
# ─────────────────────────────────────────────────────────────────────────────


class CsvWriter:
    """
    Wraps the built-in ``csv.DictWriter`` with auto-header-writing and safe
    close semantics.

    Writes one row at a time so the file is always in a valid, readable state
    even if the pipeline is interrupted mid-run.

    Parameters
    ----------
    output_path : Path
        Full path of the CSV file to create/overwrite.
    fields      : list[str]
        Column headers in the desired output order.
    delimiter   : str
        CSV delimiter character (from config).
    encoding    : str
        File encoding (from config).
    """

    def __init__(
        self,
        output_path: Path,
        fields: list[str],
        delimiter: str = ",",
        encoding: str = "utf-8",
    ) -> None:
        self._path    = output_path
        self._fields  = fields
        self._fh      = output_path.open("w", newline="", encoding=encoding)
        self._writer  = csv.DictWriter(
            self._fh,
            fieldnames=fields,
            delimiter=delimiter,
            extrasaction="ignore",   # Silently drop unexpected extra keys
        )
        self._writer.writeheader()
        self._row_count = 0
        logger.info("CSV output stream opened: %s", output_path)

    def write(self, record: dict) -> None:
        """Write a single dict as a CSV row and flush immediately."""
        self._writer.writerow(record)
        self._fh.flush()   # Ensure data hits disk — critical for crash safety
        self._row_count += 1

        if self._row_count % 50 == 0:
            logger.info("Progress: %d records written …", self._row_count)

    def close(self) -> None:
        """Flush and close the underlying file handle."""
        self._fh.flush()
        self._fh.close()
        logger.info(
            "CSV stream closed — %d total records written to %s",
            self._row_count, self._path,
        )

    @property
    def row_count(self) -> int:
        return self._row_count

    @property
    def path(self) -> Path:
        return self._path


# ─────────────────────────────────────────────────────────────────────────────
# Output path builder
# ─────────────────────────────────────────────────────────────────────────────


def _build_output_path(settings: Settings) -> Path:
    """
    Construct a timestamped output file path, e.g.:
    ``./output/leads_20260528_192415_UTC.csv``

    Creates the output directory if it does not already exist.
    """
    out_dir = Path(settings.output.dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S_UTC")
    filename  = f"{settings.output.filename_prefix}_{timestamp}.csv"
    return out_dir / filename


# ─────────────────────────────────────────────────────────────────────────────
# Core async pipeline
# ─────────────────────────────────────────────────────────────────────────────


async def _run_async_pipeline(settings: Settings) -> dict:
    """
    Inner async coroutine — runs the full extraction → clean → write cycle.

    Python 3.14 notes
    -----------------
    - Registers SIGTERM *inside* the running loop via
      ``asyncio.get_running_loop()`` — no external loop handle needed.
    - Re-raises ``CancelledError`` after flushing so ``asyncio.Runner``
      can complete its own shutdown sequence.

    Returns a stats dict on completion.
    """
    output_path = _build_output_path(settings)
    cleaner     = DataCleaner(phone_region="US")
    writer      = CsvWriter(
        output_path = output_path,
        fields      = DataCleaner.OUTPUT_FIELDS,
        delimiter   = settings.output.csv_delimiter,
        encoding    = settings.output.encoding,
    )

    logger.info(
        "Ghost SDR Engine v%s starting — targeting %d seed URL(s)",
        settings.engine_version,
        len(settings.targets.seed_urls),
    )

    # ── SIGTERM handler (Python 3.14-safe) ────────────────────────────────────
    # Use asyncio.get_running_loop() — never hold a bare loop reference across
    # suspension points (deprecated in 3.10, errors in 3.14).
    _loop = asyncio.get_running_loop()

    def _sigterm_handler() -> None:
        logger.warning("SIGTERM received — cancelling all tasks …")
        # asyncio.all_tasks() with NO argument targets the running loop;
        # the loop-argument overload was removed in 3.14.
        for task in asyncio.all_tasks():
            task.cancel()

    if sys.platform != "win32":
        _loop.add_signal_handler(signal.SIGTERM, _sigterm_handler)

    cancelled = False
    try:
        async with BrowserPool(settings) as pool:
            async for raw_record in run_extraction_pipeline(settings, pool):
                clean_record = cleaner.process(raw_record)
                if clean_record:
                    writer.write(clean_record)

    except asyncio.CancelledError:
        # Flush output, then re-raise so asyncio.Runner cleans up correctly.
        # Swallowing CancelledError is explicitly forbidden in Python 3.8+ and
        # causes hangs under the 3.14 Runner shutdown protocol.
        logger.warning("Pipeline cancelled — flushing output …")
        cancelled = True
    except Exception as exc:
        logger.critical("Pipeline crashed: %s", exc, exc_info=True)
        raise
    finally:
        writer.close()
        # De-register the SIGTERM handler so no stale callbacks survive
        if sys.platform != "win32":
            with contextlib.suppress(Exception):
                _loop.remove_signal_handler(signal.SIGTERM)

    if cancelled:
        raise asyncio.CancelledError("Pipeline shut down via SIGTERM/Ctrl+C")

    stats = cleaner.stats()
    stats["output_file"] = str(writer.path)
    stats["rows_written"] = writer.row_count
    return stats


# ─────────────────────────────────────────────────────────────────────────────
# Platform-aware async pipeline (menu-driven runs)
# ─────────────────────────────────────────────────────────────────────────────


async def _run_async_pipeline_for_platform(
    settings: Settings,
    platform,               # PlatformScraper — avoid circular import with TYPE_CHECKING
    max_leads: int,
) -> dict:
    """
    Platform-aware async coroutine — uses a :class:`PlatformScraper` instead
    of the generic :func:`run_extraction_pipeline`.

    Key difference from :func:`_run_async_pipeline`
    ------------------------------------------------
    This coroutine breaks out of the extraction loop as soon as
    ``max_leads`` **clean** records have been written to the CSV.  The
    generator is closed cleanly (no partial records lost) and the browser
    pool is torn down before returning.

    Parameters
    ----------
    settings  : Fully merged Settings object (from menu + base config).
    platform  : Instantiated PlatformScraper for the selected source.
    max_leads : Hard cap on the number of clean records to write.
    """
    output_path = _build_output_path(settings)
    cleaner     = DataCleaner(phone_region="US")
    writer      = CsvWriter(
        output_path = output_path,
        fields      = DataCleaner.OUTPUT_FIELDS,
        delimiter   = settings.output.csv_delimiter,
        encoding    = settings.output.encoding,
    )

    logger.info(
        "Ghost SDR Engine v%s — platform=%s  max_leads=%d  seeds=%d",
        settings.engine_version,
        platform.PLATFORM_ID,
        max_leads,
        len(settings.targets.seed_urls),
    )

    # ── SIGTERM handler (Python 3.14-safe) ────────────────────────────────────
    _loop = asyncio.get_running_loop()

    def _sigterm_handler() -> None:
        logger.warning("SIGTERM received — cancelling all tasks …")
        for task in asyncio.all_tasks():
            task.cancel()

    if sys.platform != "win32":
        _loop.add_signal_handler(signal.SIGTERM, _sigterm_handler)

    cancelled = False
    try:
        async with BrowserPool(settings) as pool:
            async for raw_record in platform.extract(pool, settings):
                clean_record = cleaner.process(raw_record)
                if clean_record:
                    writer.write(clean_record)
                    # ── Quota check — stop cleanly when max_leads reached ──────
                    if writer.row_count >= max_leads:
                        logger.info(
                            "Lead quota (%d) reached — stopping extraction.",
                            max_leads,
                        )
                        break

    except asyncio.CancelledError:
        logger.warning("Pipeline cancelled — flushing output …")
        cancelled = True
    except Exception as exc:
        logger.critical("Pipeline crashed: %s", exc, exc_info=True)
        raise
    finally:
        writer.close()
        if sys.platform != "win32":
            with contextlib.suppress(Exception):
                _loop.remove_signal_handler(signal.SIGTERM)

    if cancelled:
        raise asyncio.CancelledError("Pipeline shut down via SIGTERM/Ctrl+C")

    stats = cleaner.stats()
    stats["output_file"] = str(writer.path)
    stats["rows_written"] = writer.row_count
    return stats


# ─────────────────────────────────────────────────────────────────────────────
# Public entry points
# ─────────────────────────────────────────────────────────────────────────────


def run(config_path: Optional[Path] = None) -> None:
    """
    Synchronous wrapper — loads settings and drives the asyncio event loop.

    Python 3.14 compatibility
    -------------------------
    Uses ``asyncio.Runner`` (PEP 3156 / Python 3.11+) instead of the
    deprecated ``new_event_loop() / run_until_complete() / loop.close()``
    pattern.  ``asyncio.Runner`` owns the loop lifecycle, handles finalisation
    of all pending tasks, and is the only supported pattern in 3.14.

    This is called by ``__main__.py`` and can also be called directly from
    test harnesses or notebooks.

    Parameters
    ----------
    config_path : Path, optional
        Path to a custom YAML config file.  Uses project-root config.yaml if
        not specified.
    """
    # ── Load config ───────────────────────────────────────────────────────────
    settings = load_settings(config_path)

    # ── Configure logging ─────────────────────────────────────────────────────
    configure_logging(
        level      = settings.logging.level,
        log_dir    = settings.logging.dir,
        log_format = settings.logging.format,
    )

    logger.info(
        "Loaded settings — engine=%s, seeds=%d",
        settings.engine_name,
        len(settings.targets.seed_urls),
    )

    # ── Run via asyncio.Runner ─────────────────────────────────────────────────
    # asyncio.Runner (Python 3.11+) is the canonical event-loop driver in 3.14.
    # It correctly finalises all pending tasks, closes the loop, and handles
    # KeyboardInterrupt via its own internal CancelledError propagation —
    # no manual loop.close() or signal wiring needed at this level.
    start = datetime.now(tz=timezone.utc)
    stats: dict = {}
    try:
        with asyncio.Runner() as runner:
            stats = runner.run(_run_async_pipeline(settings))
    except asyncio.CancelledError:
        # Raised when SIGTERM or Ctrl+C triggers task cancellation inside
        # _run_async_pipeline.  Output is already flushed at this point.
        logger.warning("Pipeline stopped via cancellation — output flushed.")
    except KeyboardInterrupt:
        logger.warning("KeyboardInterrupt — pipeline stopped by user.")

    elapsed = (datetime.now(tz=timezone.utc) - start).total_seconds()

    # ── Print final run summary ───────────────────────────────────────────────
    _print_summary(stats, elapsed)


def _print_summary(stats: dict, elapsed: float, extra_meta: Optional[dict] = None) -> None:
    """Print a clean, human-readable run summary to stdout."""
    bar = "─" * 56
    print(f"\n{bar}")
    print("  👻  Ghost SDR Engine — Run Complete")
    print(bar)
    if extra_meta:
        for key, val in extra_meta.items():
            print(f"  {key:<20}: {val}")
        print(bar)
    if stats:
        print(f"  Records processed : {stats.get('total_processed', '—')}")
        print(f"  Records written   : {stats.get('rows_written', '—')}")
        print(f"  Duplicates removed: {stats.get('duplicates', '—')}")
        print(f"  Discarded (junk)  : {stats.get('discarded', '—')}")
        print(f"  Output file       : {stats.get('output_file', '—')}")
    print(f"  Total elapsed     : {elapsed:.1f}s")
    print(f"{bar}\n")


def run_from_menu(
    selection,                             # MenuSelection from src.menu
    config_path: Optional[Path] = None,
) -> None:
    """
    Synchronous entry point for interactive menu-driven pipeline runs.

    Wiring
    ------
    1. Load base settings from config.yaml / env vars.
    2. Resolve the platform scraper via the dispatcher.
    3. Merge menu selection into settings via ``platform.configure_settings``.
    4. Run the quota-aware ``_run_async_pipeline_for_platform`` via
       ``asyncio.Runner``.
    5. Print a rich run summary including the menu selection metadata.

    Parameters
    ----------
    selection   : :class:`~src.menu.MenuSelection` returned by the menu.
    config_path : Optional path to a custom YAML config override.
    """
    from src.extractor.dispatcher import get_platform

    # ── 1. Base settings ──────────────────────────────────────────────────────
    base_settings = load_settings(config_path)
    configure_logging(
        level      = base_settings.logging.level,
        log_dir    = base_settings.logging.dir,
        log_format = base_settings.logging.format,
    )

    # ── 2. Platform scraper ───────────────────────────────────────────────────
    platform = get_platform(selection.platform_id)
    logger.info(
        "[Menu] platform=%s  keyword='%s'  city='%s'  max_leads=%d",
        selection.platform_id, selection.keyword,
        selection.city, selection.max_leads,
    )

    # ── 3. Merge menu values into settings ────────────────────────────────────
    settings = platform.configure_settings(base_settings, selection)
    logger.info(
        "Platform settings merged — %d seed URL(s) generated.",
        len(settings.targets.seed_urls),
    )

    # ── 4. Run ────────────────────────────────────────────────────────────────
    start  = datetime.now(tz=timezone.utc)
    stats: dict = {}
    try:
        with asyncio.Runner() as runner:
            stats = runner.run(
                _run_async_pipeline_for_platform(
                    settings, platform, selection.max_leads
                )
            )
    except asyncio.CancelledError:
        logger.warning("Pipeline stopped via cancellation — output flushed.")
    except KeyboardInterrupt:
        logger.warning("KeyboardInterrupt — pipeline stopped by user.")

    elapsed = (datetime.now(tz=timezone.utc) - start).total_seconds()

    # ── 5. Summary ────────────────────────────────────────────────────────────
    _print_summary(
        stats,
        elapsed,
        extra_meta={
            "Platform": selection.platform_name,
            "Keyword" : selection.keyword,
            "Location": selection.city,
            "Max Leads": selection.max_leads,
        },
    )
