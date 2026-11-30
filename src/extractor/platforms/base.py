"""
ghost_sdr_engine/src/extractor/platforms/base.py
=================================================
Abstract Base Class — PlatformScraper
--------------------------------------

Every platform scraper must inherit from this class and implement the three
abstract methods.  The base class provides:

- A default :meth:`extract` async generator that delegates to
  :class:`~src.extractor.extractor.ListingExtractor` using the selectors
  returned by :meth:`get_selectors`.  Platforms with custom DOM structures
  (Google Maps, Clutch) override :meth:`extract` entirely.

- :meth:`configure_settings` — merges platform-specific values (seed URLs,
  selectors, page count) into a copy of the base :class:`Settings` object
  so the pipeline always receives a fully-typed configuration.

Contract
--------
Inputs  → keyword (str), city (str), max_leads (int)
Outputs → async generator of raw dicts with keys:
          company_name, phone, email, website, address, source_url
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, AsyncGenerator, List
from urllib.parse import quote_plus

if TYPE_CHECKING:
    from src.config.settings import Settings, TargetSelectors
    from src.browser.browser_pool import BrowserPool
    from src.menu import MenuSelection


class PlatformScraper(ABC):
    """
    Abstract base for all platform-specific scrapers.

    Subclasses must implement:
    - :meth:`PLATFORM_ID`    — unique string identifier
    - :meth:`build_seed_urls` — return list of paginated start URLs
    - :meth:`get_selectors`   — return a populated TargetSelectors dataclass
    - :meth:`results_per_page` — approx results returned per page/scroll
    """

    # Subclasses override this class-level constant.
    PLATFORM_ID: str = "base"

    # ── Abstract interface ────────────────────────────────────────────────────

    @abstractmethod
    def build_seed_urls(
        self, keyword: str, city: str, max_leads: int
    ) -> List[str]:
        """
        Generate the ordered list of paginated / scroll URLs to crawl.

        Parameters
        ----------
        keyword   : Industry keyword entered by the user.
        city      : City / state string entered by the user.
        max_leads : Maximum clean leads requested — used to cap page count.
        """

    @abstractmethod
    def get_selectors(self) -> "TargetSelectors":
        """
        Return a TargetSelectors dataclass populated with CSS selectors for
        this platform's listing card structure.
        """

    @property
    def results_per_page(self) -> int:
        """Approximate number of raw listings returned per page/scroll."""
        return 10  # conservative default; override per-platform

    # ── Settings integration ─────────────────────────────────────────────────

    def configure_settings(
        self,
        base: "Settings",
        selection: "MenuSelection",
    ) -> "Settings":
        """
        Produce a copy of *base* with all target-specific fields replaced by
        values derived from the user's menu selection.

        This is the single merge point between interactive input and the
        typed Settings tree consumed by the pipeline.

        Parameters
        ----------
        base      : The Settings object loaded from config.yaml / env vars.
        selection : The MenuSelection returned by the interactive menu.
        """
        import dataclasses
        from src.config.settings import TargetConfig

        seed_urls = self.build_seed_urls(
            selection.keyword, selection.city, selection.max_leads
        )
        max_pages = max(
            1,
            math.ceil(selection.max_leads / max(self.results_per_page, 1)),
        )

        new_target = TargetConfig(
            seed_urls            = seed_urls,
            selectors            = self.get_selectors(),
            max_pages            = max_pages,
            infinite_scroll      = False,   # each platform manages its own scroll
            scroll_pause_seconds = 1.5,
        )

        # Dataclass replace — produces a shallow copy with one field swapped.
        return dataclasses.replace(base, targets=new_target)

    # ── Default extraction (delegates to generic extractor) ──────────────────

    async def extract(
        self,
        pool: "BrowserPool",
        settings: "Settings",
    ) -> AsyncGenerator[dict, None]:
        """
        Default async generator — uses the generic :class:`ListingExtractor`.

        Platforms with highly dynamic DOM structures (Google Maps, Clutch)
        override this method with custom Playwright evaluation logic.

        Yields
        ------
        dict
            Raw, unvalidated lead record.
        """
        from src.extractor.extractor import ListingExtractor

        extractor = ListingExtractor(settings)
        for seed_url in settings.targets.seed_urls:
            async for record in extractor.extract_seed(pool, seed_url):
                yield record

    # ── URL encoding helpers (available to all subclasses) ───────────────────

    @staticmethod
    def _encode(text: str) -> str:
        """URL-encode a free-text string for query parameter use."""
        return quote_plus(text.strip())
