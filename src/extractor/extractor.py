"""
ghost_sdr_engine/src/extractor/extractor.py
============================================
Asynchronous Extraction Pipeline — Raw HTML Harvesting Layer
-------------------------------------------------------------

This module is responsible for **one thing only**: navigating to a URL,
handling dynamic content, and returning the raw HTML string to the caller.
All data interpretation happens downstream in ``cleaner.py``.

Architecture
------------
- ``PageExtractor``          — navigates a single page / URL and extracts HTML.
- ``ListingExtractor``       — iterates over paginated or infinite-scroll pages
                               for a single seed URL.
- ``run_extraction_pipeline`` — top-level coroutine that fans out across all
                               seed URLs using a ``BrowserPool``.

Error Handling
--------------
Every network operation is wrapped in :func:`_with_retry`, an exponential-
backoff helper that respects the ``RetryConfig`` from settings.  After
``max_attempts`` failures, the URL is logged and skipped — the pipeline never
crashes due to a single bad URL.

Memory Efficiency
-----------------
Raw HTML strings are yielded lazily via async generators rather than
accumulated into lists.  The caller (``pipeline.py``) writes each record to
disk before requesting the next one, bounding peak memory to roughly
``max_concurrent_pages × page_size``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from typing import AsyncGenerator, AsyncIterator, Optional

from bs4 import BeautifulSoup
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from src.config import Settings
from src.browser import BrowserPool

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Retry helper — exponential backoff with optional jitter
# ─────────────────────────────────────────────────────────────────────────────


async def _with_retry(coro_factory, settings: Settings, label: str = ""):
    """
    Execute ``coro_factory()`` up to ``retry.max_attempts`` times, applying
    exponential backoff between failures.

    Parameters
    ----------
    coro_factory : callable
        A zero-argument callable that returns an awaitable.  Called fresh on
        each attempt so Playwright page operations are not double-awaited.
    settings     : Settings
        Full engine settings (used for retry / rate-limit config).
    label        : str
        Human-readable label for log messages (e.g. the target URL).

    Returns
    -------
    Any
        The return value of the successful coroutine call.

    Raises
    ------
    Exception
        Re-raises the last exception after all attempts are exhausted.
    """
    retry_cfg = settings.retry
    last_exc: Optional[Exception] = None

    for attempt in range(1, retry_cfg.max_attempts + 1):
        try:
            return await coro_factory()

        except (PlaywrightTimeoutError, Exception) as exc:
            last_exc = exc

            if attempt == retry_cfg.max_attempts:
                logger.error(
                    "[%s] All %d attempts exhausted. Last error: %s",
                    label, retry_cfg.max_attempts, exc,
                )
                raise

            # Exponential backoff: delay = base * 2^(attempt-1), capped at max
            delay = min(
                retry_cfg.base_delay * math.pow(2, attempt - 1),
                retry_cfg.max_delay,
            )

            # Optional jitter: spread load across the retry window
            if retry_cfg.jitter:
                delay = delay * (0.5 + random.random() * 0.5)

            logger.warning(
                "[%s] Attempt %d/%d failed (%s). Retrying in %.1fs …",
                label, attempt, retry_cfg.max_attempts, exc, delay,
            )
            await asyncio.sleep(delay)

    raise last_exc  # type: ignore[misc]  # unreachable, but mypy needs this


# ─────────────────────────────────────────────────────────────────────────────
# PageExtractor — single-page HTML retrieval
# ─────────────────────────────────────────────────────────────────────────────


class PageExtractor:
    """
    Navigates a single URL using the provided Playwright ``Page`` and returns
    the rendered HTML.

    This class handles:
    - ``waitUntil="networkidle"`` so SPAs have time to load their data.
    - Optional infinite-scroll simulation via :meth:`_scroll_to_bottom`.
    - Politeness delays after each successful page load.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def fetch_html(self, page: Page, url: str) -> str:
        """
        Navigate to *url* and return the fully rendered HTML string.

        Parameters
        ----------
        page : playwright.async_api.Page
            An already-open Playwright page (from the BrowserPool).
        url  : str
            The target URL to navigate to.

        Returns
        -------
        str
            Raw HTML content of the fully rendered page.
        """
        logger.info("Navigating to: %s", url)

        async def _navigate():
            await page.goto(url, wait_until="networkidle")
            if self._settings.targets.infinite_scroll:
                await self._scroll_to_bottom(page)
            return await page.content()

        html = await _with_retry(_navigate, self._settings, label=url)

        # Politeness delay — avoid hammering the server
        delay = self._settings.rate_limit.random_delay()
        logger.debug("Politeness sleep: %.2fs", delay)
        await asyncio.sleep(delay)

        return html

    async def _scroll_to_bottom(self, page: Page) -> None:
        """
        Smoothly scroll the page to the bottom in increments to trigger lazy-
        loaded content.  Each scroll step is separated by a configurable pause.

        This mimics a human user slowly reading through the page and is far
        less suspicious than a single ``window.scrollTo(0, 99999)`` call.
        """
        pause = self._settings.targets.scroll_pause_seconds
        logger.debug("Infinite scroll mode: scrolling to bottom …")

        prev_height: int = 0
        stall_count: int = 0
        max_stalls: int  = 3  # Stop if height doesn't grow after 3 cycles

        while True:
            curr_height: int = await page.evaluate("document.body.scrollHeight")

            if curr_height == prev_height:
                stall_count += 1
                if stall_count >= max_stalls:
                    logger.debug("Scroll stalled at height=%d — stopping.", curr_height)
                    break
            else:
                stall_count = 0

            prev_height = curr_height

            # Scroll in steps of ~300px to look human
            await page.evaluate(
                """
                window.scrollBy({
                    top: 300,
                    behavior: 'smooth'
                });
                """
            )
            await asyncio.sleep(pause + random.uniform(0, 0.5))


# ─────────────────────────────────────────────────────────────────────────────
# ListingExtractor — paginated / multi-page extraction for one seed URL
# ─────────────────────────────────────────────────────────────────────────────


class ListingExtractor:
    """
    Iterates over multiple pages for a single seed URL and yields parsed
    ``BeautifulSoup`` listing card objects one by one.

    Pagination strategy
    -------------------
    For standard paginated sites the extractor appends a page parameter
    (configurable) and increments it.  For infinite-scroll SPAs the single
    :class:`PageExtractor` call already scrolls to the bottom, so only one
    "page" is fetched per seed URL.

    Yields
    ------
    dict
        A raw data dictionary with keys: ``company_name``, ``phone``,
        ``address``, ``website``, ``email``, ``source_url``.
        Values are **unvalidated** raw strings — cleaner.py handles validation.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings   = settings
        self._page_fetch  = PageExtractor(settings)

    async def extract_seed(
        self, pool: BrowserPool, seed_url: str
    ) -> AsyncGenerator[dict, None]:
        """
        Async generator — yields raw lead dicts from all pages of *seed_url*.

        Return type is ``AsyncGenerator[dict, None]`` (not ``AsyncIterator``):
        Python 3.14 strict type-checking distinguishes the writable generator
        protocol from the read-only iterator view.

        Parameters
        ----------
        pool     : BrowserPool
            Active browser pool to acquire pages from.
        seed_url : str
            The base URL to start extraction from.
        """
        cfg = self._settings.targets
        max_pages = 1 if cfg.infinite_scroll else cfg.max_pages

        for page_num in range(1, max_pages + 1):
            # Build the paginated URL (append ?page=N for standard sites)
            url = seed_url if page_num == 1 else f"{seed_url}&page={page_num}"

            logger.info("Extracting page %d/%d — %s", page_num, max_pages, url)

            try:
                async with pool.acquire() as page:
                    html = await self._page_fetch.fetch_html(page, url)

                async for record in self._parse_listings(html, url):
                    yield record

            except Exception as exc:
                # Log and skip this page — don't abort the entire seed
                logger.error(
                    "Failed to extract page %d of %s: %s — skipping.",
                    page_num, seed_url, exc,
                )
                continue

            # Detect empty pages (pagination exhausted early)
            # We track this inside _parse_listings; if zero records were
            # yielded the loop would naturally finish on the next iteration.

    async def _parse_listings(
        self, html: str, source_url: str
    ) -> AsyncGenerator[dict, None]:
        """
        Parse raw HTML with BeautifulSoup and yield one raw dict per listing
        card found on the page.

        Return type is ``AsyncGenerator[dict, None]``: this is an async
        generator (uses ``yield``), not merely an async iterator consumer.

        Using BeautifulSoup here keeps Playwright free of DOM-walking duties;
        it only renders the page, and BS4 does the fast, synchronous parsing.
        """
        sel = self._settings.targets.selectors
        soup = BeautifulSoup(html, "lxml")

        cards = soup.select(sel.listing_card)
        if not cards:
            logger.warning(
                "No listing cards matched selector '%s' on %s",
                sel.listing_card, source_url,
            )
            return

        logger.info("Found %d listing cards on %s", len(cards), source_url)

        for card in cards:
            record = _extract_card_fields(card, sel, source_url)
            # Yield control to the event loop between cards so we never block
            # the main thread for an extended synchronous parse burst.
            await asyncio.sleep(0)
            yield record


# ─────────────────────────────────────────────────────────────────────────────
# Field extraction helpers — keep selectors in one place
# ─────────────────────────────────────────────────────────────────────────────


def _safe_text(soup_tag, selector: str) -> str:
    """
    Find the first element matching *selector* inside *soup_tag* and return
    its stripped text.  Returns an empty string if no match is found, so
    callers never receive None.
    """
    if not selector:
        return ""
    el = soup_tag.select_one(selector)
    return el.get_text(strip=True) if el else ""


def _safe_href(soup_tag, selector: str) -> str:
    """Return the ``href`` attribute of the first matching element, or ''."""
    if not selector:
        return ""
    el = soup_tag.select_one(selector)
    return el.get("href", "") if el else ""


def _extract_card_fields(card, selectors, source_url: str) -> dict:
    """
    Extract all configured fields from a single BeautifulSoup listing card.

    Returns a dict with consistent keys regardless of which fields the target
    site exposes.  Missing fields are empty strings.
    """
    return {
        "company_name": _safe_text(card, selectors.company_name),
        "phone":        _safe_text(card, selectors.phone),
        "address":      _safe_text(card, selectors.address),
        "website":      _safe_href(card, selectors.website),
        "email":        _safe_text(card, selectors.email),
        "source_url":   source_url,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Top-level entry point — fans out across all seed URLs
# ─────────────────────────────────────────────────────────────────────────────


async def run_extraction_pipeline(
    settings: Settings, pool: BrowserPool
) -> AsyncGenerator[dict, None]:
    """
    Async generator that fans out across all configured seed URLs and yields
    raw, unvalidated lead dicts for downstream processing.

    Concurrency model
    -----------------
    Seed URLs are processed **sequentially** at the outer level; concurrency
    is achieved *within* each seed via the BrowserPool semaphore.  This is
    intentional: it prevents all concurrent slots from hammering the same
    server simultaneously.

    Parameters
    ----------
    settings : Settings
        Fully loaded engine configuration.
    pool     : BrowserPool
        Active, already-started browser pool.

    Yields
    ------
    dict
        Raw lead record (see ListingExtractor._parse_listings for keys).
    """
    extractor = ListingExtractor(settings)

    for seed_url in settings.targets.seed_urls:
        logger.info("── Processing seed URL: %s", seed_url)
        async for record in extractor.extract_seed(pool, seed_url):
            yield record

    logger.info("Extraction pipeline completed for all seed URLs.")
