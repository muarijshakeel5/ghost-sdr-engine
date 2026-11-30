# 👻 Ghost SDR Engine

> **Automated B2B Lead Generation & Enrichment Pipeline**  
> A production-grade, async-first scraping engine built for scale, stealth, and reliability.

---

## Architecture Overview

```
ghost-sdr-engine/
├── __main__.py              # CLI entry point  (python -m ghost_sdr_engine)
├── config.yaml              # Default configuration (edit to target your sites)
├── .env.example             # Environment variable template
├── requirements.txt         # Python dependencies
├── pyproject.toml           # Build system & tooling config
│
└── src/
    ├── config/
    │   ├── settings.py      # Typed dataclass config loader (YAML + env vars)
    │   └── logging_setup.py # Rotating file + coloured console logging
    │
    ├── browser/
    │   └── browser_pool.py  # Stealth Playwright pool with semaphore concurrency
    │
    ├── extractor/
    │   └── extractor.py     # Async page fetcher, scroller, BS4 parser
    │
    ├── cleaner/
    │   └── cleaner.py       # Phone/email/URL normalisation + deduplication
    │
    └── pipeline/
        └── pipeline.py      # Main coordinator — wires all modules together
```

### Data Flow

```
Seed URLs (config.yaml)
        │
        ▼
┌───────────────────┐     asyncio.Semaphore
│   BrowserPool     │◄────(max N pages live)
│  (Playwright)     │
└────────┬──────────┘
         │  Raw HTML (yielded lazily — never batched)
         ▼
┌───────────────────┐
│  ListingExtractor │  BeautifulSoup4 DOM parsing
│  (extractor.py)   │  Infinite-scroll support
└────────┬──────────┘
         │  Raw dict per listing
         ▼
┌───────────────────┐
│   DataCleaner     │  Phone → E.164   Email → RFC-5321
│   (cleaner.py)    │  URL  → clean    Dedup fingerprint
└────────┬──────────┘
         │  Clean dict (or None → discard)
         ▼
┌───────────────────┐
│    CsvWriter      │  Incremental row-by-row flush
│   (pipeline.py)   │  Crash-safe — data on disk immediately
└───────────────────┘
         │
         ▼
   output/leads_YYYYMMDD_HHMMSS_UTC.csv
```

---

## Quickstart

### 1. Clone & create virtual environment

```bash
git clone https://github.com/yourname/ghost-sdr-engine.git
cd ghost-sdr-engine

python3 -m venv .venv
source .venv/bin/activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt

# Install Playwright's Chromium binary (one-time setup)
playwright install chromium
```

### 3. Configure your target

Edit `config.yaml`:

```yaml
targets:
  seed_urls:
    - "https://www.yellowpages.com/search?search_terms=marketing+agency&geo_location_terms=Austin%2C+TX"
  selectors:
    listing_card: "div.result"
    company_name: "a.business-name"
    phone:        "div.phones"
    address:      "div.street-address"
    website:      "a.track-visit-website"
  max_pages: 5
```

Or copy `.env.example` → `.env` and set `SEED_URLS` for quick overrides without touching the YAML.

### 4. Dry-run to validate config

```bash
python -m ghost_sdr_engine --dry-run
```

### 5. Run the pipeline

```bash
python -m ghost_sdr_engine
# or with a custom config:
python -m ghost_sdr_engine --config /path/to/my_config.yaml
```

Output CSV lands in `./output/leads_<timestamp>_UTC.csv`.

---

## Configuration Reference

| Key | Default | Description |
|-----|---------|-------------|
| `targets.seed_urls` | `[]` | List of starting URLs to scrape |
| `targets.max_pages` | `10` | Max paginated pages per seed URL |
| `targets.infinite_scroll` | `false` | Enable SPA infinite-scroll simulation |
| `concurrency.max_concurrent_pages` | `3` | Max simultaneous Playwright pages |
| `rate_limit.min_seconds` | `2.0` | Min sleep between page requests |
| `rate_limit.max_seconds` | `5.0` | Max sleep between page requests |
| `retry.max_attempts` | `5` | Max retry attempts per request |
| `retry.base_delay` | `1.5` | Base exponential backoff delay (s) |
| `browser.headless` | `true` | Run Chromium headless |
| `proxy.enabled` | `false` | Enable proxy rotation |
| `proxy.proxies` | `[]` | List of proxy URLs |

---

## Stealth Features

| Feature | Implementation |
|---------|---------------|
| **User-Agent rotation** | 7 curated modern browser UAs, randomised per context |
| **Viewport randomisation** | 5 common resolutions, randomly assigned |
| **navigator.webdriver patch** | Init script injected before any page JS runs |
| **Chrome runtime spoof** | Patches `window.chrome.runtime` (absent in headless) |
| **Realistic headers** | `Accept`, `Accept-Language`, `Sec-Fetch-*` headers included |
| **Human scroll simulation** | 300px incremental scroll steps with random micro-pauses |
| **Politeness delays** | Randomised 2–5s sleep between each page navigation |
| **Context isolation** | Each page gets its own BrowserContext (no cookie bleed) |

---

## Running Tests

```bash
pytest tests/ -v
```

---

## Output Schema

| Column | Example | Notes |
|--------|---------|-------|
| `company_name` | `Acme Software Inc` | Title-cased, whitespace-normalised |
| `phone` | `+12125551234` | E.164 international format |
| `email` | `contact@acme.com` | RFC-validated, lowercase |
| `website` | `https://acme.com` | Absolute URL, tracking params stripped |
| `address` | `123 Main St, New York, NY` | Whitespace-normalised |
| `source_url` | `https://yellowpages.com/…` | Original seed/page URL for provenance |

---

## Engineering Principles

- **Async-first** — `asyncio` throughout; no blocking I/O on the event loop.
- **Memory-bounded** — lazy async generators prevent large HTML batches in RAM.
- **Crash-safe** — CSV writer flushes after every row; Ctrl+C closes cleanly.
- **Exponential backoff** — configurable per-site retry with jitter.
- **Zero globals** — all state flows through `Settings` and explicit parameters.
- **Fully typed** — dataclasses + type annotations for IDE support.

---

## License

MIT © 2026 — Ghost SDR Engine Contributors
