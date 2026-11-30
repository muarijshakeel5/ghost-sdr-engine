"""
ghost_sdr_engine/src/config/settings.py
========================================
Centralised configuration loader for the Ghost SDR Engine.

Responsibilities
----------------
- Load the YAML config file (config.yaml in the project root).
- Overlay environment variables from .env (via python-dotenv).
- Expose a singleton `Settings` dataclass consumed by every module.
- Validate mandatory fields at startup so the pipeline never begins
  with a bad configuration.

Design notes
------------
- We use a dataclass rather than a plain dict so IDE auto-complete and
  type checking work across the whole codebase.
- All durations / delays are stored as floats (seconds) for asyncio
  compatibility.
- Proxy list is parsed once and stored as a list of strings to avoid
  repeated string splitting at runtime.
"""

from __future__ import annotations

import logging
import os
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from dotenv import load_dotenv

# ── Bootstrap .env before anything else reads os.environ ─────────────────────
def _find_project_root() -> Path:
    """
    Locate the project root directory reliably in both execution modes:

    1. ``python __main__.py``  — __file__ is inside the repo, walk up.
    2. ``ghost-sdr`` (pip install -e .)  — editable install; __file__ still
       points into the repo because setuptools writes a .pth file, so the
       walk-up still works.  CWD is used as the final fallback.

    The project root is identified as the first ancestor directory that
    contains a ``config.yaml`` or ``pyproject.toml`` file.
    """
    # Walk from this file's location upward, looking for a project anchor.
    here = Path(__file__).resolve()
    for parent in [here, *here.parents]:
        if (parent / "config.yaml").exists() or (parent / "pyproject.toml").exists():
            return parent
    # Final fallback: the working directory the user ran the command from.
    return Path.cwd()


_PROJECT_ROOT = _find_project_root()
load_dotenv(_PROJECT_ROOT / ".env", override=False)

logger = logging.getLogger(__name__)



# ─────────────────────────────────────────────────────────────────────────────
# Sub-configuration dataclasses
# Each maps 1-to-1 with a top-level key in config.yaml
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class TargetSelectors:
    """CSS selectors for a single target site's listing structure."""
    listing_card: str = "div.result"
    company_name: str = "a.business-name"
    phone: str        = "div.phones"
    address: str      = "div.street-address"
    website: str      = "a.track-visit-website"
    email: str        = ""


@dataclass
class TargetConfig:
    """Scraping target parameters (seed URLs, selectors, pagination)."""
    seed_urls: List[str]         = field(default_factory=list)
    selectors: TargetSelectors   = field(default_factory=TargetSelectors)
    max_pages: int               = 10
    infinite_scroll: bool        = False
    scroll_pause_seconds: float  = 1.5


@dataclass
class ConcurrencyConfig:
    """Asyncio / Playwright concurrency controls."""
    max_concurrent_pages: int = 3
    semaphore_timeout: int    = 30   # seconds


@dataclass
class RateLimitConfig:
    """Human-mimicry sleep intervals between page requests."""
    min_seconds: float = 2.0
    max_seconds: float = 5.0

    def random_delay(self) -> float:
        """Return a uniformly distributed random delay in [min, max]."""
        return random.uniform(self.min_seconds, self.max_seconds)


@dataclass
class RetryConfig:
    """Exponential backoff settings for transient failures."""
    max_attempts: int  = 5
    base_delay: float  = 1.5
    max_delay: float   = 60.0
    jitter: bool       = True


@dataclass
class BrowserConfig:
    """Playwright browser / stealth options."""
    headless: bool                = True
    slow_mo: int                  = 0        # milliseconds
    timeout_ms: int               = 30_000
    viewport_randomization: bool  = True
    viewports: List[Dict]         = field(default_factory=lambda: [
        {"width": 1366, "height": 768},
        {"width": 1440, "height": 900},
        {"width": 1920, "height": 1080},
        {"width": 1280, "height": 800},
        {"width": 1600, "height": 900},
    ])

    def random_viewport(self) -> Dict[str, int]:
        """Pick a random viewport from the pool."""
        return random.choice(self.viewports)


@dataclass
class ProxyConfig:
    """Proxy rotation settings."""
    enabled: bool            = False
    rotation_strategy: str   = "round_robin"
    proxies: List[str]       = field(default_factory=list)
    _index: int              = field(default=0, init=False, repr=False)

    def next_proxy(self) -> Optional[str]:
        """
        Return the next proxy string using the configured strategy.
        Returns None if proxies are disabled or the list is empty.
        """
        if not self.enabled or not self.proxies:
            return None

        if self.rotation_strategy == "random":
            return random.choice(self.proxies)

        # Default: round-robin
        proxy = self.proxies[self._index % len(self.proxies)]
        self._index += 1
        return proxy


@dataclass
class OutputConfig:
    """CSV output file settings."""
    dir: str             = "./output"
    filename_prefix: str = "leads"
    csv_delimiter: str   = ","
    encoding: str        = "utf-8"


@dataclass
class LoggingConfig:
    """Runtime logging configuration."""
    level: str  = "INFO"
    dir: str    = "./logs"
    format: str = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"


# ─────────────────────────────────────────────────────────────────────────────
# Master Settings dataclass
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Settings:
    """
    Top-level, fully-typed configuration for the Ghost SDR Engine.

    Instantiate via :func:`load_settings` to ensure environment variables
    and YAML defaults are merged correctly.
    """
    engine_name: str          = "Ghost SDR Engine"
    engine_version: str       = "1.0.0"

    targets: TargetConfig     = field(default_factory=TargetConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    rate_limit: RateLimitConfig    = field(default_factory=RateLimitConfig)
    retry: RetryConfig             = field(default_factory=RetryConfig)
    browser: BrowserConfig         = field(default_factory=BrowserConfig)
    proxy: ProxyConfig             = field(default_factory=ProxyConfig)
    output: OutputConfig           = field(default_factory=OutputConfig)
    logging: LoggingConfig         = field(default_factory=LoggingConfig)


# ─────────────────────────────────────────────────────────────────────────────
# Loader
# ─────────────────────────────────────────────────────────────────────────────


def _deep_get(d: dict, *keys, default=None):
    """Safely traverse nested dict keys without KeyError."""
    for key in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(key, default)
    return d


def load_settings(config_path: Optional[Path] = None) -> Settings:
    """
    Load, merge, and validate engine configuration.

    Resolution order (later values win):
    1. Hardcoded dataclass defaults.
    2. config.yaml values.
    3. Environment variables from .env / shell.

    Parameters
    ----------
    config_path : Path, optional
        Path to a YAML config file.  Defaults to ``<project_root>/config.yaml``.

    Returns
    -------
    Settings
        A fully populated, validated Settings instance.

    Raises
    ------
    FileNotFoundError
        If ``config_path`` is provided but does not exist.
    ValueError
        If mandatory settings (e.g. seed URLs) are absent and not overridden
        by environment variables.
    """
    if config_path is None:
        config_path = _PROJECT_ROOT / "config.yaml"

    raw: dict = {}
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        logger.debug("Loaded config from %s", config_path)
    else:
        logger.warning("config.yaml not found at %s — using defaults.", config_path)

    # ── Engine metadata ───────────────────────────────────────────────────────
    engine_name    = _deep_get(raw, "engine", "name",    default="Ghost SDR Engine")
    engine_version = _deep_get(raw, "engine", "version", default="1.0.0")

    # ── Target settings ───────────────────────────────────────────────────────
    target_raw = raw.get("targets", {})

    # Env var SEED_URLS takes precedence over config.yaml seeds.
    env_seeds = os.environ.get("SEED_URLS", "")
    seed_urls: List[str] = (
        [s.strip() for s in env_seeds.split(",") if s.strip()]
        if env_seeds
        else target_raw.get("seed_urls", [])
    )

    sel_raw = target_raw.get("selectors", {})
    selectors = TargetSelectors(
        listing_card = sel_raw.get("listing_card", "div.result"),
        company_name = sel_raw.get("company_name", "a.business-name"),
        phone        = sel_raw.get("phone",        "div.phones"),
        address      = sel_raw.get("address",      "div.street-address"),
        website      = sel_raw.get("website",      "a.track-visit-website"),
        email        = sel_raw.get("email",        ""),
    )

    targets = TargetConfig(
        seed_urls           = seed_urls,
        selectors           = selectors,
        max_pages           = target_raw.get("max_pages", 10),
        infinite_scroll     = target_raw.get("infinite_scroll", False),
        scroll_pause_seconds= target_raw.get("scroll_pause_seconds", 1.5),
    )

    # ── Concurrency ───────────────────────────────────────────────────────────
    conc_raw = raw.get("concurrency", {})
    concurrency = ConcurrencyConfig(
        max_concurrent_pages = int(
            os.environ.get("MAX_CONCURRENT_PAGES",
                           conc_raw.get("max_concurrent_pages", 3))
        ),
        semaphore_timeout = conc_raw.get("semaphore_timeout", 30),
    )

    # ── Rate limiting ─────────────────────────────────────────────────────────
    rl_raw = raw.get("rate_limit", {})
    rate_limit = RateLimitConfig(
        min_seconds = float(os.environ.get("RATE_LIMIT_MIN",
                            rl_raw.get("min_seconds", 2.0))),
        max_seconds = float(os.environ.get("RATE_LIMIT_MAX",
                            rl_raw.get("max_seconds", 5.0))),
    )

    # ── Retry / backoff ───────────────────────────────────────────────────────
    retry_raw = raw.get("retry", {})
    retry = RetryConfig(
        max_attempts = retry_raw.get("max_attempts", 5),
        base_delay   = retry_raw.get("base_delay",   1.5),
        max_delay    = retry_raw.get("max_delay",    60.0),
        jitter       = retry_raw.get("jitter",       True),
    )

    # ── Browser / stealth ─────────────────────────────────────────────────────
    br_raw = raw.get("browser", {})
    browser = BrowserConfig(
        headless              = br_raw.get("headless", True),
        slow_mo               = br_raw.get("slow_mo",  0),
        timeout_ms            = br_raw.get("timeout_ms", 30_000),
        viewport_randomization= br_raw.get("viewport_randomization", True),
        viewports             = br_raw.get("viewports", BrowserConfig().viewports),
    )

    # ── Proxy ─────────────────────────────────────────────────────────────────
    proxy_raw = raw.get("proxy", {})
    env_proxies = os.environ.get("PROXY_LIST", "")
    proxy_list: List[str] = (
        [p.strip() for p in env_proxies.split(",") if p.strip()]
        if env_proxies
        else proxy_raw.get("proxies", [])
    )
    proxy = ProxyConfig(
        enabled           = proxy_raw.get("enabled", bool(proxy_list)),
        rotation_strategy = proxy_raw.get("rotation_strategy", "round_robin"),
        proxies           = proxy_list,
    )

    # ── Output ────────────────────────────────────────────────────────────────
    out_raw = raw.get("output", {})
    output = OutputConfig(
        dir             = os.environ.get("OUTPUT_DIR",
                          out_raw.get("dir", "./output")),
        filename_prefix = out_raw.get("filename_prefix", "leads"),
        csv_delimiter   = out_raw.get("csv_delimiter", ","),
        encoding        = out_raw.get("encoding", "utf-8"),
    )

    # ── Logging ───────────────────────────────────────────────────────────────
    log_raw = raw.get("logging", {})
    logging_cfg = LoggingConfig(
        level  = log_raw.get("level", "INFO"),
        dir    = os.environ.get("LOG_DIR", log_raw.get("dir", "./logs")),
        format = log_raw.get("format",
                 "%(asctime)s [%(levelname)s] %(name)s — %(message)s"),
    )

    settings = Settings(
        engine_name    = engine_name,
        engine_version = engine_version,
        targets        = targets,
        concurrency    = concurrency,
        rate_limit     = rate_limit,
        retry          = retry,
        browser        = browser,
        proxy          = proxy,
        output         = output,
        logging        = logging_cfg,
    )

    _validate(settings)
    return settings


def _validate(settings: Settings) -> None:
    """
    Raise ValueError for obviously broken configurations so the operator
    knows immediately rather than discovering the issue mid-run.
    """
    if not settings.targets.seed_urls:
        raise ValueError(
            "No seed URLs configured.  Add entries under targets.seed_urls "
            "in config.yaml or set the SEED_URLS environment variable."
        )
    if settings.rate_limit.min_seconds > settings.rate_limit.max_seconds:
        raise ValueError(
            "rate_limit.min_seconds must be <= rate_limit.max_seconds."
        )
    if settings.concurrency.max_concurrent_pages < 1:
        raise ValueError("max_concurrent_pages must be >= 1.")
