"""
ghost_sdr_engine/src/browser/browser_pool.py
=============================================
Stealth Browser Pool — Playwright Async Implementation
------------------------------------------------------

This module is the **only** place in the codebase that touches Playwright
directly.  All other modules receive a ``Page`` object and remain
framework-agnostic.

Key design decisions
--------------------
1. **Context-per-task isolation** — Each scraping coroutine receives its own
   ``BrowserContext`` so cookies, session state, and local storage never bleed
   across concurrent tasks.

2. **Fingerprint randomisation** — User-Agent strings, viewport dimensions,
   Accept-Language headers, and platform hints are randomised on each new
   context to reduce the odds of fingerprint-based blocking.

3. **Semaphore-guarded concurrency** — A single ``asyncio.Semaphore`` caps the
   number of live Playwright pages.  This is the primary backpressure mechanism
   that prevents RAM exhaustion.

4. **Graceful teardown** — The public ``BrowserPool`` is an async context
   manager; enter it with ``async with BrowserPool(settings) as pool:``.
   All contexts and the browser process are closed cleanly on exit.

Usage
-----
    async with BrowserPool(settings) as pool:
        async with pool.acquire() as page:
            await page.goto("https://example.com")
            html = await page.content()
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from contextlib import asynccontextmanager
from typing import AsyncIterator, List, Optional

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from src.config import Settings

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Curated stealth user-agent pool
# These represent common desktop browser strings across Win / macOS / Linux.
# Rotate regularly as UA lists age quickly.
# ─────────────────────────────────────────────────────────────────────────────
_USER_AGENTS: List[str] = [
    # Chrome 124 on macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36",

    # Chrome 124 on Windows 11
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36",

    # Firefox 125 on Windows 10
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) "
    "Gecko/20100101 Firefox/125.0",

    # Firefox 125 on Ubuntu Linux
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:125.0) "
    "Gecko/20100101 Firefox/125.0",

    # Safari 17 on macOS Sonoma
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.4.1 Safari/605.1.15",

    # Edge 124 on Windows 11
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",

    # Chrome 123 on Linux
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36",
]

# Corresponding Accept-Language headers (mirrors the UA locale pools)
_ACCEPT_LANGUAGES: List[str] = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.8,en-US;q=0.6",
    "en-US,en;q=0.9,fr;q=0.7",
    "en-CA,en;q=0.8",
]


def _random_ua() -> str:
    """Pick a random User-Agent string from the stealth pool."""
    return random.choice(_USER_AGENTS)


def _random_accept_language() -> str:
    return random.choice(_ACCEPT_LANGUAGES)


def _build_extra_headers(ua: str) -> dict:
    """
    Construct a minimal set of 'normal' request headers that a real browser
    would send, keyed off the User-Agent so they remain internally consistent.
    """
    return {
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;"
            "q=0.9,image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": _random_accept_language(),
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }


# ─────────────────────────────────────────────────────────────────────────────
# BrowserPool
# ─────────────────────────────────────────────────────────────────────────────


class BrowserPool:
    """
    Manages a shared Playwright Chromium browser instance and enforces the
    maximum concurrent page limit via an asyncio Semaphore.

    Lifecycle
    ---------
    The pool is designed to be used as an **async context manager**::

        async with BrowserPool(settings) as pool:
            async with pool.acquire() as page:
                ...

    Thread-safety
    -------------
    This class is designed for **single-threaded asyncio** use only.
    Do not share an instance across threads.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._semaphore: Optional[asyncio.Semaphore] = None

    # ── Async context manager ─────────────────────────────────────────────────

    async def __aenter__(self) -> "BrowserPool":
        await self._start()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self._stop()

    # ── Startup / teardown ────────────────────────────────────────────────────

    async def _start(self) -> None:
        """Launch Playwright and Chromium, create the semaphore."""
        logger.info("Starting Playwright / Chromium browser …")
        self._playwright = await async_playwright().start()

        br_cfg = self._settings.browser
        proxy_cfg = self._settings.proxy

        # Resolve proxy for the browser-level connection.
        # Individual contexts can override this per-request if needed.
        proxy_server: Optional[dict] = None
        if proxy_cfg.enabled and proxy_cfg.proxies:
            raw = proxy_cfg.next_proxy()
            if raw:
                proxy_server = {"server": raw}

        self._browser = await self._playwright.chromium.launch(
            headless=br_cfg.headless,
            slow_mo=br_cfg.slow_mo,
            proxy=proxy_server,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-accelerated-2d-canvas",
                "--no-first-run",
                "--no-zygote",
                "--disable-gpu",
            ],
        )

        self._semaphore = asyncio.Semaphore(
            self._settings.concurrency.max_concurrent_pages
        )
        logger.info(
            "Browser pool ready — max_concurrent_pages=%d",
            self._settings.concurrency.max_concurrent_pages,
        )

    async def _stop(self) -> None:
        """Cleanly close the browser and stop Playwright."""
        if self._browser:
            await self._browser.close()
            logger.info("Chromium browser closed.")
        if self._playwright:
            await self._playwright.stop()
            logger.info("Playwright stopped.")

    # ── Page acquisition ──────────────────────────────────────────────────────

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Page]:
        """
        Async context manager that yields a single stealth-configured
        ``Page`` object.  Blocks until the semaphore slot is available.

        The BrowserContext (and therefore the Page) is destroyed when the
        context manager exits, ensuring complete session isolation.

        Example
        -------
        ::

            async with pool.acquire() as page:
                await page.goto(url)
                html = await page.content()
        """
        assert self._semaphore is not None, "BrowserPool not started."
        assert self._browser is not None,   "BrowserPool not started."

        br_cfg = self._settings.browser

        # Block here if we're already at max concurrency.
        async with self._semaphore:
            ua = _random_ua()
            viewport = (
                br_cfg.random_viewport()
                if br_cfg.viewport_randomization
                else {"width": 1366, "height": 768}
            )

            logger.debug(
                "Acquiring page — UA=%.60s…  viewport=%s", ua, viewport
            )

            # Each task gets a completely isolated browser context.
            context: BrowserContext = await self._browser.new_context(
                user_agent=ua,
                viewport=viewport,
                extra_http_headers=_build_extra_headers(ua),
                java_script_enabled=True,
                # Ignore HTTPS errors on misconfigured target sites.
                ignore_https_errors=True,
            )

            # Inject the anti-detection script into every frame before any
            # page script runs.  This patches the most common automation
            # telltales exposed by navigator.webdriver.
            await context.add_init_script(_ANTI_DETECTION_SCRIPT)

            page: Page = await context.new_page()
            page.set_default_timeout(br_cfg.timeout_ms)

            try:
                yield page
            finally:
                # Always close the context — even if the caller raised.
                with contextlib.suppress(Exception):
                    await context.close()
                logger.debug("Page and context released.")


# ─────────────────────────────────────────────────────────────────────────────
# Anti-detection init script
# Injected into every page before any page JavaScript runs.
# ─────────────────────────────────────────────────────────────────────────────

_ANTI_DETECTION_SCRIPT = """
// ── Patch navigator.webdriver ─────────────────────────────────────────────
Object.defineProperty(navigator, 'webdriver', {
    get: () => undefined,
});

// ── Patch navigator.plugins (empty in headless Chrome) ────────────────────
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5],   // Non-empty, like a real browser
});

// ── Patch navigator.languages ─────────────────────────────────────────────
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US', 'en'],
});

// ── Patch Chrome runtime (missing in headless) ────────────────────────────
window.chrome = {
    runtime: {},
};

// ── Patch permissions API ─────────────────────────────────────────────────
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) =>
    parameters.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : originalQuery(parameters);
"""
