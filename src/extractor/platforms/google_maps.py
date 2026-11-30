"""
ghost_sdr_engine/src/extractor/platforms/google_maps.py
========================================================
Google Maps Platform Scraper — v2 (Fixed scroll engine)
---------------------------------------------------------

Root causes of the 22-record cap (v1) and their fixes
------------------------------------------------------

Problem 1 — Wrong scroll primitive
    ``feed.scrollBy({ top: 600, behavior: 'smooth' })`` is a *relative*
    scroll using the browser's animation scheduler.  After the browser
    receives the command, the animated scroll runs asynchronously and
    ``asyncio.sleep(pause)`` returns *before* the DOM has settled.  The next
    iteration therefore reads the same card count and increments
    ``stall_strikes`` prematurely.

    Fix: ``feed.scrollTop = feed.scrollHeight`` performs an *absolute*
    synchronous jump to the bottom of the feed's current content.  The
    JavaScript engine processes this inline and returns only after the
    property assignment completes — no scheduler involved.

Problem 2 — Blind sleep, no DOM-ready signal
    ``await asyncio.sleep(pause)`` timed out before Google Maps had finished
    appending new ``[role='article']`` elements to the DOM, causing the card
    count to appear unchanged (triggering a false stall).

    Fix: ``page.wait_for_function(count_expr, timeout=5_000)`` polls the DOM
    count until it exceeds the pre-scroll value *or* times out.  This turns
    the arbitrary sleep into an explicit readiness signal — the next scroll
    begins only when new content is confirmed or the timeout fires.

Problem 3 — max_scrolls capped by max_pages
    ``max_scrolls = max(3, settings.targets.max_pages)`` derived the scroll
    budget from the *page count*, not the *lead quota*.  For 100 leads with
    ``results_per_page = 20``, ``max_pages`` was ``ceil(100/20) = 5``, giving
    only 5 scroll iterations × ~4 new cards each = ~22 cards.

    Fix: scroll budget is now derived from the *lead quota* directly::

        max_scrolls = math.ceil(quota / _BATCH_SIZE) + _SCROLL_BUFFER

    ``_BATCH_SIZE`` (7) is a conservative estimate of new cards loaded per
    scroll action.  ``_SCROLL_BUFFER`` (5) adds headroom for stalls.

Problem 4 — No end-of-list detection
    The loop never checked whether Google Maps had exhausted its results,
    wasting scroll cycles and potentially triggering bot-detection.

    Fix: After each scroll settle, the DOM is inspected for Google's native
    end-of-results sentinel — a ``<div>`` containing the exact text
    "You've reached the end of the list." — and the loop exits immediately.

Stealth considerations
-----------------------
- Each Maps session uses a unique BrowserContext (handled by BrowserPool).
- Consent / cookie banners are auto-dismissed before scrolling begins.
- Random micro-delays are injected between scroll operations.
- The ``_dismiss_consent`` helper probes multiple known consent-button
  selectors silently, without raising if none match.

URL schema
----------
``https://www.google.com/maps/search/{url-encoded keyword + city}/``

Single URL per session — all pagination is handled via scroll.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from typing import AsyncGenerator, List

from playwright.async_api import Page, TimeoutError as PWTimeout

from src.config.settings import TargetSelectors
from src.extractor.platforms.base import PlatformScraper

logger = logging.getLogger(__name__)

# ── Scroll engine constants ────────────────────────────────────────────────────

# Conservative estimate of *new* cards loaded after a single scroll-to-bottom.
# Google Maps loads roughly 7–9 new cards per scroll event.
_BATCH_SIZE: int = 7

# Extra scroll iterations added on top of the quota-derived minimum, to
# account for stalls and partial batches.
_SCROLL_BUFFER: int = 5

# Maximum consecutive scroll attempts that produce no new cards before we
# declare the feed exhausted.
_MAX_STALL_STRIKES: int = 4

# How long (ms) to wait for the card count to increase after a scroll.
# Google Maps typically appends new cards within 1.5–3s on a stable connection.
_DOM_SETTLE_TIMEOUT_MS: int = 5_000

# Snippet of the sentinel text Google Maps injects at the true end of results.
_END_OF_LIST_TEXT: str = "You've reached the end of the list"


class GoogleMapsScraper(PlatformScraper):
    """
    Scraper for Google Maps search results.

    Overrides :meth:`extract` with full Playwright-native evaluation because
    Maps renders zero server-side HTML that BeautifulSoup can parse.

    The scroll engine in :meth:`_scroll_until_quota` is the core fix from v1.
    It drives the feed to the absolute bottom on each iteration and uses
    ``page.wait_for_function`` as the DOM-ready signal.
    """

    PLATFORM_ID      = "google_maps"
    results_per_page = 20   # cards visible after a full scroll cycle

    # ── URL building ──────────────────────────────────────────────────────────

    def build_seed_urls(
        self, keyword: str, city: str, max_leads: int
    ) -> List[str]:
        """
        Return a single Maps search URL.  All pagination is handled via
        scroll — there is no page=N parameter on Google Maps.

        ``max_leads`` is passed through to ``configure_settings`` which stores
        it in ``settings.targets.max_pages`` (repurposed as the lead quota for
        this platform).
        """
        query = self._encode(f"{keyword} {city}")
        return [f"https://www.google.com/maps/search/{query}/"]

    def get_selectors(self) -> TargetSelectors:
        """
        Placeholder — not used by the overridden :meth:`extract`.
        Required for :meth:`configure_settings` compatibility.
        """
        return TargetSelectors(
            listing_card = "[role='article']",
            company_name = "",
            phone        = "",
            address      = "",
            website      = "",
            email        = "",
        )

    # ── Custom extraction ─────────────────────────────────────────────────────

    async def extract(
        self,
        pool,
        settings,
    ) -> AsyncGenerator[dict, None]:
        """
        Async generator — navigates Maps, scrolls until the quota is met or
        the feed is exhausted, then yields one raw dict per business card.
        """
        for seed_url in settings.targets.seed_urls:
            logger.info("[GoogleMaps] Extraction session started: %s", seed_url)
            async with pool.acquire() as page:
                async for record in self._scrape_feed(page, seed_url, settings):
                    yield record

    async def _scrape_feed(
        self, page: Page, url: str, settings
    ) -> AsyncGenerator[dict, None]:
        """
        Full extraction pipeline for a single Maps search URL.

        Phases
        ------
        1. Navigate and wait for ``div[role='feed']``.
        2. Dismiss consent / cookie banner (silent on failure).
        3. Scroll the feed to exhaustion or quota (see :meth:`_scroll_until_quota`).
        4. Bulk-extract card data via one ``page.evaluate()`` round-trip.
        5. Yield each non-empty record to the pipeline.
        """
        timeout = settings.browser.timeout_ms

        # ── Phase 1: Navigate ──────────────────────────────────────────────────
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except PWTimeout:
            logger.warning("[GoogleMaps] Navigation timeout — skipping %s", url)
            return

        # ── Phase 2: Consent banner ────────────────────────────────────────────
        await self._dismiss_consent(page)

        # ── Phase 3: Wait for feed to appear ──────────────────────────────────
        try:
            await page.wait_for_selector("div[role='feed']", timeout=15_000)
        except PWTimeout:
            logger.warning("[GoogleMaps] Feed panel absent — skipping %s", url)
            return

        # ── Phase 4: Drive scroll until quota or end-of-list ──────────────────
        # max_pages is repurposed as the per-session lead quota for Maps.
        quota      = settings.targets.max_pages * self.results_per_page
        final_count = await self._scroll_until_quota(page, quota, settings)
        logger.info(
            "[GoogleMaps] Scroll complete — %d cards in DOM for %s",
            final_count, url,
        )

        # ── Phase 5: Bulk extraction ───────────────────────────────────────────
        raw_cards: list = await page.evaluate(_GMAPS_EXTRACTION_SCRIPT)

        if not raw_cards:
            logger.warning("[GoogleMaps] Zero cards extracted from %s", url)
            return

        logger.info(
            "[GoogleMaps] Parsed %d business cards from %s",
            len(raw_cards), url,
        )

        for card in raw_cards:
            if not card.get("company_name"):
                continue
            yield {
                "company_name": card.get("company_name", ""),
                "phone":        card.get("phone",        ""),
                "address":      card.get("address",      ""),
                "website":      card.get("website",      ""),
                "email":        "",
                "source_url":   url,
            }
            # Yield to the event loop between cards so the pipeline's
            # max_leads quota check can break the generator cleanly.
            await asyncio.sleep(0)

        # Politeness pause before releasing the page back to the pool.
        await asyncio.sleep(settings.rate_limit.random_delay())

    # ── Scroll engine ─────────────────────────────────────────────────────────

    async def _scroll_until_quota(
        self, page: Page, quota: int, settings
    ) -> int:
        """
        Scroll the Maps feed panel until either ``quota`` cards are loaded
        or the native end-of-list sentinel is detected.

        Returns the total card count visible in the DOM at termination.
        """
        max_scrolls   = math.ceil(quota / _BATCH_SIZE) + _SCROLL_BUFFER
        stall_strikes = 0

        for scroll_i in range(max_scrolls):

            # ── a. End-of-list sentinel check ─────────────────────────────────
            end_reached: bool = await page.evaluate(
                f"""
                () => {{
                    const feed = document.querySelector("div[role='feed']");
                    return feed
                        ? feed.textContent.includes("{_END_OF_LIST_TEXT}")
                        : false;
                }}
                """
            )
            if end_reached:
                logger.info(
                    "[GoogleMaps] End-of-results sentinel detected "
                    "after %d scrolls.", scroll_i,
                )
                break

            # ── b. Read current card count ─────────────────────────────────────
            curr_count: int = await page.evaluate(
                "document.querySelectorAll(\"[role='feed'] [role='article']\").length"
            )

            logger.debug(
                "[GoogleMaps] Scroll %d/%d — cards: %d  stalls: %d",
                scroll_i + 1, max_scrolls, curr_count, stall_strikes,
            )

            # ── c. Quota satisfied ─────────────────────────────────────────────
            if curr_count >= quota:
                logger.info(
                    "[GoogleMaps] Card quota (%d) reached after %d scrolls.",
                    quota, scroll_i,
                )
                break

            # ── d. Scroll to absolute bottom ───────────────────────────────────
            await page.evaluate(
                r"""
                () => {
                    const feed = document.querySelector("div[role='feed']");
                    if (feed) {
                        feed.scrollTop = feed.scrollHeight;
                    } else {
                        window.scrollTo(0, document.body.scrollHeight);
                    }
                }
                """
            )

            # ── e. Wait for DOM to reflect new content ─────────────────────────
            try:
                await page.wait_for_function(
                    f"document.querySelectorAll(\"[role='feed'] [role='article']\").length > {curr_count}",
                    timeout=_DOM_SETTLE_TIMEOUT_MS,
                )
                stall_strikes = 0
            except PWTimeout:
                stall_strikes += 1
                logger.debug(
                    "[GoogleMaps] No new cards after scroll %d "
                    "(stall %d/%d).",
                    scroll_i + 1, stall_strikes, _MAX_STALL_STRIKES,
                )
                if stall_strikes >= _MAX_STALL_STRIKES:
                    logger.info(
                        "[GoogleMaps] Feed stalled for %d consecutive scrolls "
                        "— assuming exhausted.",
                        _MAX_STALL_STRIKES,
                    )
                    break

            # ── f. Jittered micro-delay ────────────────────────────────────────
            await asyncio.sleep(random.uniform(0.4, 1.1))

        return await page.evaluate(
            "document.querySelectorAll(\"[role='feed'] [role='article']\").length"
        )

    # ── Consent banner helper ─────────────────────────────────────────────────

    @staticmethod
    async def _dismiss_consent(page: Page) -> None:
        """
        Attempt to dismiss Google's consent / cookie dialog if present.
        """
        consent_selectors = [
            "button[aria-label='Accept all']",
            "button[aria-label='Reject all']",
            "form[action*='consent'] button",
            "#L2AGLb",
            ".tHlp8d",
        ]
        for sel in consent_selectors:
            try:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=2_000):
                    await btn.click()
                    await asyncio.sleep(0.8)
                    logger.debug("[GoogleMaps] Consent dismissed via: %s", sel)
                    return
            except Exception:
                continue


# ─────────────────────────────────────────────────────────────────────────────
# JavaScript extraction payload (Optimized for Telephone Elements and Cleaning)
# ─────────────────────────────────────────────────────────────────────────────

_GMAPS_EXTRACTION_SCRIPT = r"""
() => {
    const results = [];
    const cards = document.querySelectorAll("[role='feed'] [role='article']");

    cards.forEach(card => {
        // ── 1. Company Name ───────────────────────────────────────────────────
        const anchor    = card.querySelector("a[href*='/maps/place/']");
        const ariaLabel = anchor?.getAttribute("aria-label")?.trim() || "";
        const headingEl = card.querySelector("[role='heading'], .qBF1Pd, .fontHeadlineSmall, h2, h3");
        const company_name = ariaLabel || headingEl?.textContent?.trim() || "";

        // ── 2. Explicit Phone Link Targeting ──────────────────────────────────
        // Rather than general span scanning, isolate links with custom tracking attributes
        const phoneAnchor = card.querySelector("a[data-item-id^='phone:tel:']");
        let phone = "";
        if (phoneAnchor) {
            const rawPhoneId = phoneAnchor.getAttribute("data-item-id");
            phone = rawPhoneId.replace("phone:tel:", "").trim();
        }

        // ── 3. Address Text Parsing ───────────────────────────────────────────
        const detailSpans = Array.from(card.querySelectorAll("button span, font span, div span"));
        let address = "";
        
        const candidateSpans = detailSpans
            .map(s => s.textContent.trim())
            .filter(t => t.length > 3 && t !== company_name);

        for (let text of candidateSpans) {
            // Strip structural separator artifacts instantly
            let cleanedText = text.replace(/^[·\s\u00B7]+/g, "").trim();
            
            // Validate address pattern rules
            if (cleanedText.length > 5 && 
                /[0-9]/.test(cleanedText) && 
                /Ave|St|Rd|Blvd|Dr|Ln|Way|Pkwy|Pl|Ct|Hwy|Route|Floor|Suite|#|Box/i.test(cleanedText)) {
                address = cleanedText;
                break;
            }
        }

        // If strict span search missed it, extract and sanitize via generic text block fallback
        if (!address) {
            const genericSpans = Array.from(card.querySelectorAll("span")).map(s => s.textContent.trim());
            const fallback = genericSpans.find(t => t.length > 5 && /[0-9]/.test(t) && /^[·\s\u00B7]/.test(t));
            if (fallback) {
                address = fallback.replace(/^[·\s\u00B7]+/g, "").trim();
            }
        }

        // ── 4. Phone Pattern Fallback (If direct link attribute was missing) ───
        if (!phone) {
            const spans = Array.from(card.querySelectorAll("span")).map(s => s.textContent.trim());
            phone = spans.find(t => {
                const cleaned = t.replace(/[\s\-\(\)\+]/g, "");
                return cleaned.length >= 7 && cleaned.length <= 15 && /^\+?[0-9]+$/.test(cleaned);
            }) || "";
        }

        // ── 5. Website Anchor ─────────────────────────────────────────────────
        const links   = Array.from(card.querySelectorAll("a[href]"));
        const website = links
            .map(a => a.href)
            .find(h =>
                h &&
                h.startsWith("http") &&
                !h.includes("google.com") &&
                !h.includes("maps/place") &&
                !h.includes("maps/search")
            ) || "";

        if (company_name) {
            results.push({ company_name, address, phone, website });
        }
    });

    return results;
}
"""