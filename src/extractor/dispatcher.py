"""
ghost_sdr_engine/src/extractor/dispatcher.py
=============================================
Platform Dispatcher — Registry & Factory
-----------------------------------------

The dispatcher is the **only** place that knows the mapping between
``platform_id`` strings (as selected by the user in the menu) and the
concrete :class:`~src.extractor.platforms.base.PlatformScraper` subclasses.

All other modules (menu.py, pipeline.py, tests) reference platforms by their
string ID.  Adding a new platform requires only:

1. Creating ``src/extractor/platforms/myplatform.py`` with a class that
   subclasses :class:`PlatformScraper`.
2. Adding one line to ``_REGISTRY`` below.

No other file needs to change.

Usage
-----
::

    from src.extractor.dispatcher import get_platform, list_platforms

    platform = get_platform("yellowpages")
    settings = platform.configure_settings(base_settings, menu_selection)
    async for record in platform.extract(pool, settings):
        ...
"""

from __future__ import annotations

from typing import Dict, List, Type

from src.extractor.platforms.base import PlatformScraper
from src.extractor.platforms.yellowpages import YellowPagesScraper
from src.extractor.platforms.google_maps import GoogleMapsScraper
from src.extractor.platforms.clutch import ClutchScraper

# ─────────────────────────────────────────────────────────────────────────────
# Registry — map platform_id → scraper class
# ─────────────────────────────────────────────────────────────────────────────

_REGISTRY: Dict[str, Type[PlatformScraper]] = {
    YellowPagesScraper.PLATFORM_ID : YellowPagesScraper,
    GoogleMapsScraper.PLATFORM_ID  : GoogleMapsScraper,
    ClutchScraper.PLATFORM_ID      : ClutchScraper,
}


def get_platform(platform_id: str) -> PlatformScraper:
    """
    Instantiate and return the scraper for the given platform identifier.

    Parameters
    ----------
    platform_id : str
        One of the registered platform IDs (e.g. ``"yellowpages"``).

    Returns
    -------
    PlatformScraper
        A fresh instance of the corresponding scraper class.

    Raises
    ------
    ValueError
        If ``platform_id`` is not registered.
    """
    if platform_id not in _REGISTRY:
        registered = ", ".join(sorted(_REGISTRY))
        raise ValueError(
            f"Unknown platform '{platform_id}'.  "
            f"Registered platforms: {registered}"
        )
    return _REGISTRY[platform_id]()


def list_platforms() -> List[str]:
    """Return a sorted list of all registered platform IDs."""
    return sorted(_REGISTRY.keys())
