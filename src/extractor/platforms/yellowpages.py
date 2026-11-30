"""
ghost_sdr_engine/src/extractor/platforms/yellowpages.py
========================================================
YellowPages Platform Scraper
-----------------------------

Standard paginated business directory.  Uses the generic ListingExtractor
via the base class — no custom Playwright evaluation needed since YP renders
server-side HTML.

URL schema
----------
https://www.yellowpages.com/search
    ?search_terms={keyword}
    &geo_location_terms={city}
    &page={n}

Selectors
---------
These were verified against YellowPages' DOM in 2025-2026.  If the site
redesigns, update only the ``get_selectors`` method.

Rate notes
----------
YellowPages has moderate bot-detection.  The default 2–5s politeness delay
from config is sufficient; no additional throttle needed.
"""

from __future__ import annotations

import math
from typing import List

from src.config.settings import TargetSelectors
from src.extractor.platforms.base import PlatformScraper


class YellowPagesScraper(PlatformScraper):
    """
    Scraper for ``yellowpages.com`` business directory listings.

    One seed URL is generated per page (pagination is server-rendered).
    The base class :meth:`extract` handles the rest via BeautifulSoup.
    """

    PLATFORM_ID    = "yellowpages"
    results_per_page = 10   # YP shows ~10 organic results per page

    def build_seed_urls(
        self, keyword: str, city: str, max_leads: int
    ) -> List[str]:
        """
        Generate paginated YellowPages search URLs.

        Parameters
        ----------
        keyword   : Industry keyword, e.g. "Software Agency".
        city      : City/state string, e.g. "New York, NY".
        max_leads : Used to calculate the number of pages required.

        Returns
        -------
        List[str]
            One URL per page, e.g. page=1 through page=N.
        """
        base = "https://www.yellowpages.com/search"
        kw   = self._encode(keyword)
        loc  = self._encode(city)

        n_pages = max(1, math.ceil(max_leads / self.results_per_page))

        urls: List[str] = []
        for page in range(1, n_pages + 1):
            if page == 1:
                # YellowPages page 1 does not use the page param
                urls.append(
                    f"{base}?search_terms={kw}&geo_location_terms={loc}"
                )
            else:
                urls.append(
                    f"{base}?search_terms={kw}&geo_location_terms={loc}"
                    f"&page={page}"
                )

        return urls

    def get_selectors(self) -> TargetSelectors:
        """
        Return CSS selectors for YellowPages' listing card DOM structure.

        The selectors below target the main organic result cards.
        Sponsored / featured listings share the same card class and are
        included intentionally — the cleaner will deduplicate by phone.
        """
        return TargetSelectors(
            listing_card = "div.result",
            company_name = "a.business-name",
            phone        = "div.phones",
            address      = "div.street-address",
            website      = "a.track-visit-website",
            email        = "",   # YP does not expose emails in the listing HTML
        )
