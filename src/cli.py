"""
ghost_sdr_engine/src/cli.py
============================
CLI entry point logic — updated for interactive menu routing.

Invocation modes
----------------
1. ``python __main__.py``                → Interactive Rich menu (no flags).
2. ``python __main__.py --config PATH``  → Run pipeline with a custom config.
3. ``python __main__.py --dry-run``      → Validate config and print, then exit.
4. ``python __main__.py --version``      → Print version string and exit.
5. ``ghost-sdr``                         → Same as mode 1 (after pip install -e .).

Routing logic
-------------
- If ``--dry-run`` is set → validate & print config, exit immediately.
- If ``--config`` is set without ``--dry-run`` → run pipeline with that config
  (bypasses menu; uses seed URLs from the YAML file).
- If **no flags** → launch the interactive Rich menu, collect inputs, then
  call ``run_from_menu()`` so the pipeline receives a dynamically built
  settings object.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ghost-sdr",
        description=(
            "👻  Ghost SDR Engine — Automated B2B Lead Generation & "
            "Enrichment Pipeline\n\n"
            "Run without flags to launch the interactive menu."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to a YAML config file (skips the interactive menu).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and print resolved settings, then exit.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="Ghost SDR Engine 1.0.0",
    )
    return parser


def main() -> None:
    """
    Primary CLI entry point.

    Routing decision tree
    ---------------------
    --dry-run          → validate config, print JSON, sys.exit(0)
    --config PATH      → run pipeline non-interactively with given YAML
    (no flags)         → launch interactive Rich menu → run_from_menu()
    """
    args = _build_parser().parse_args()

    # ── Mode 1: Dry-run ───────────────────────────────────────────────────────
    if args.dry_run:
        from src.config import load_settings, configure_logging
        settings = load_settings(args.config)
        configure_logging(settings.logging.level, settings.logging.dir)

        import dataclasses
        import json

        print("\n✅  Configuration valid. Resolved settings:\n")
        print(json.dumps(dataclasses.asdict(settings), indent=2))
        sys.exit(0)

    # ── Mode 2: Non-interactive with explicit --config ────────────────────────
    if args.config is not None:
        from src.pipeline import run
        run(config_path=args.config)
        return

    # ── Mode 3: Interactive menu (default — no flags passed) ──────────────────
    from src.menu import run_interactive_menu
    from src.pipeline import run_from_menu

    selection = run_interactive_menu()

    if selection is None:
        # User chose "Exit" or aborted the confirmation prompt.
        sys.exit(0)

    run_from_menu(selection, config_path=None)
