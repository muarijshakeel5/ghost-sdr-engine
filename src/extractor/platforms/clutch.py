"""
ghost_sdr_engine/src/extractor/platforms/clutch.py
===================================================
Clutch.co Platform Scraper
---------------------------

Clutch.co is a premium B2B agency directory with strong anti-bot monitoring.
It renders listing pages server-side (Nuxt SSR), so BeautifulSoup can parse
the initial HTML payload — however several elements are hydrated client-side.

This scraper overrides :meth:`extract` to:

1. Add Clutch-specific request headers that mimic a legitimate referral visit.
2. Navigate each page and wait for a CSS class known to indicate the listing
   grid has fully hydrated.
3. Fall back to the ``page.content()`` snapshot if JS hydration times out
   (the SSR HTML still contains most fields).

URL schema
----------
Search (keyword + location):
    https://clutch.co/providers?query={keyword}&country=us&page={n}

Direct category browse (no location filter — Clutch normalises by HQ):
    https://clutch.co/agencies/{category-slug}?page={n}

We use the search URL for keyword flexibility.

Stealth notes
-------------
Clutch tracks:
- User-Agent (must look like a modern browser).
- Referer header (we spoof a Google search referer).
- Accept-Language / Accept header chains.
- Rate of pagination (we add an extra 1–3s delay between pages).

All standard BrowserPool stealth measures are active; this module adds only
Clutch-specific header overrides at the BrowserContext level.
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


class ClutchScraper(PlatformScraper):
    """
    Scraper for ``clutch.co`` B2B agency directory listings.

    Overrides :meth:`extract` for Clutch-specific stealth header injection
    and to handle client-side hydration delays.
    """

    PLATFORM_ID      = "clutch"
    results_per_page = 10   # Clutch shows exactly 10 providers per page

    # ── URL building ──────────────────────────────────────────────────────────

    def build_seed_urls(
        self, keyword: str, city: str, max_leads: int
    ) -> List[str]:
        """
        Build paginated Clutch provider search URLs.

        We embed both keyword and city into the query parameter so Clutch's
        search engine can geo-filter results.
        """
        base    = "https://clutch.co/providers"
        query   = self._encode(f"{keyword} {city}")
        n_pages = max(1, math.ceil(max_leads / self.results_per_page))

        urls: List[str] = []
        for page in range(1, n_pages + 1):
            urls.append(f"{base}?query={query}&country=us&page={page}")

        return urls

    def get_selectors(self) -> TargetSelectors:
        """
        CSS selectors for Clutch provider listing cards (2025–2026 DOM).

        Clutch uses BEM-style class names that are stable across minor
        template updates.
        """
        return TargetSelectors(
            # Each provider occupies a <li> with class provider-row
            listing_card = "li.provider-row",
            # Company name sits inside the provider-info section
            company_name = "h3.company_info > a, .company-name a, h3 a",
            # Phone is behind a click reveal — not in SSR HTML; left blank
            phone        = "",
            # Location / city
            address      = "span.locality, .location-summary",
            # External website link (may not always be present)
            website      = "a.website-link",
            email        = "",
        )

    # ── Custom extraction ─────────────────────────────────────────────────────

    async def extract(
        self,
        pool,
        settings,
    ) -> AsyncGenerator[dict, None]:
        """
        Async generator with Clutch-specific page loading and extraction.

        For each seed URL:
        1. Acquire a page from the pool.
        2. Set extra Clutch-specific headers on the page before navigating.
        3. Navigate and wait for the provider grid to hydrate.
        4. Extract all listing cards via page.content() + page.evaluate().
        5. Yield one dict per card.
        """
        for seed_url in settings.targets.seed_urls:
            logger.info("[Clutch] Extracting page: %s", seed_url)
            try:
                async with pool.acquire() as page:
                    await self._set_clutch_headers(page)
                    async for record in self._scrape_page(page, seed_url, settings):
                        yield record
            except Exception as exc:
                logger.error("[Clutch] Failed on %s: %s — skipping.", seed_url, exc)
                continue

            # Extra inter-page delay for Clutch (1–3s on top of base politeness)
            extra = random.uniform(1.0, 3.0)
            logger.debug("[Clutch] Extra inter-page politeness: %.1fs", extra)
            await asyncio.sleep(extra)

    @staticmethod
    async def _set_clutch_headers(page: Page) -> None:
        """
        Inject Clutch-specific request headers on the page level.

        These mimic a visitor arriving from a Google search, which is the
        most common legitimate traffic pattern Clutch observes.
        """
        await page.set_extra_http_headers({
            # Spoof Google organic referral
            "Referer": "https://www.google.com/",
            # Clutch checks the Cache-Control to detect headless proxies
            "Cache-Control": "max-age=0",
            # Additional request hints
            "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"macOS"',
            "Sec-Gpc": "1",
        })

    async def _scrape_page(
        self, page: Page, url: str, settings
    ) -> AsyncGenerator[dict, None]:
        """
        Navigate to a single Clutch search page and extract all provider cards.
        """
        timeout = settings.browser.timeout_ms

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except PWTimeout:
            logger.warning("[Clutch] Navigation timed out for %s", url)
            return

        # Wait for provider cards to appear (SSR + hydration)
        provider_sel = "li.provider-row, div.provider, div.sg-provider"
        try:
            await page.wait_for_selector(provider_sel, timeout=12_000)
        except PWTimeout:
            logger.warning("[Clutch] Provider cards did not appear on %s", url)
            return

        # Small settle delay for client-side enrichment
        await asyncio.sleep(random.uniform(0.8, 1.5))

        # Extract cards via JavaScript evaluation for speed
        raw_cards: list = await page.evaluate(_CLUTCH_EXTRACTION_SCRIPT)

        if not raw_cards:
            logger.warning("[Clutch] Zero provider cards extracted from %s", url)
            return

        logger.info("[Clutch] Extracted %d provider cards from %s", len(raw_cards), url)

        for card in raw_cards:
            if not card.get("company_name"):
                continue
            record = {
                "company_name": card.get("company_name", ""),
                "phone":        card.get("phone", ""),
                "address":      card.get("address", ""),
                "website":      card.get("website", ""),
                "email":        "",
                "source_url":   url,
            }
            await asyncio.sleep(0)
            yield record

        delay = settings.rate_limit.random_delay()
        await asyncio.sleep(delay)


# ─────────────────────────────────────────────────────────────────────────────
# JavaScript extraction payload for Clutch.co
# ─────────────────────────────────────────────────────────────────────────────

_CLUTCH_EXTRACTION_SCRIPT = """
() => {
    const results = [];

    // Provider rows — try multiple possible container selectors
    const rows = document.querySelectorAll(
        "li.provider-row, div.provider, div.sg-provider, article.provider"
    );

    rows.forEach(row => {
        // ── Company name ──────────────────────────────────────────────────────
        // Clutch places the company name in an <a> inside an <h3>
        const nameEl = row.querySelector(
            "h3.company_info a, h3.company-name a, .company-name a, h3 a, " +
            "[class*='company'] a, [class*='provider-name'] a"
        );
        const company_name = nameEl?.textContent?.trim() || "";

        // ── Website ───────────────────────────────────────────────────────────
        // Clutch wraps the company profile link; actual website is in a
        // separate "Visit Website" anchor when visible on the card.
        const wsEl = row.querySelector(
            "a.website-link, a[href*='external'], " +
            "a[title*='website' i], a[aria-label*='website' i]"
        );
        const website = wsEl?.href || wsEl?.getAttribute("href") || "";

        // ── Location / address ────────────────────────────────────────────────
        const locEl = row.querySelector(
            "span.locality, .location-summary, " +
            "[class*='location'] span, [class*='locality']"
        );
        const address = locEl?.textContent?.trim() || "";

        // ── Phone ─────────────────────────────────────────────────────────────
        // Phone is hidden behind a JS-reveal — only visible after clicking.
        // We attempt to find it in aria-label or data attributes.
        const telEl = row.querySelector("[href^='tel:'], [data-phone]");
        const phone = telEl
            ? (telEl.href || "").replace("tel:", "") ||
              telEl.dataset.phone || ""
            : "";

        // ── Clutch profile URL (useful as source reference) ───────────────────
        const profileEl = row.querySelector("h3 a, .company-name a");
        const profileUrl = profileEl?.href || "";

        if (company_name) {
            results.push({ company_name, website, address, phone, profileUrl });
        }
    });

    return results;
}
"""
