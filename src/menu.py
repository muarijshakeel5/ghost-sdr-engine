"""
ghost_sdr_engine/src/menu.py
=============================
Interactive Rich CLI Menu — Ghost SDR Engine

Renders a multi-step, colour-coded terminal menu using the `rich` library.
No editing of config.yaml required — all pipeline parameters are captured
interactively and returned as a :class:`MenuSelection` dataclass.

Flow
----
1. Clear terminal → display ASCII banner.
2. Step 1 — Platform selection table.
3. Step 2 — Industry / niche keyword prompt.
4. Step 3 — City / State prompt.
5. Step 4 — Max leads prompt.
6. Confirmation panel → user confirms or aborts.
7. Returns a :class:`MenuSelection` (or ``None`` on Exit / abort).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Optional

from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from rich import box

# ── Shared console instance (force colour even in redirected shells) ──────────
console = Console(highlight=False, force_terminal=True)


# ─────────────────────────────────────────────────────────────────────────────
# MenuSelection — the output contract returned to pipeline.py
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class MenuSelection:
    """
    Encapsulates every parameter collected from the interactive menu.

    This object is passed directly to ``run_from_menu()`` in pipeline.py and
    to the platform dispatcher so the pipeline needs zero knowledge of how
    inputs were collected.
    """
    platform_id: str    # "yellowpages" | "google_maps" | "clutch"
    platform_name: str  # Human-readable label for logging / summaries
    keyword: str        # e.g. "Software Agency"
    city: str           # e.g. "New York, NY"
    max_leads: int      # Hard cap on clean records written


# ─────────────────────────────────────────────────────────────────────────────
# Visual helpers
# ─────────────────────────────────────────────────────────────────────────────

# ANSI-safe platform metadata
_PLATFORMS = [
    {
        "id":    "yellowpages",
        "num":   "1",
        "icon":  "📒",
        "name":  "YellowPages",
        "desc":  "Paginated directory • reliable • high volume",
        "color": "bright_yellow",
    },
    {
        "id":    "google_maps",
        "num":   "2",
        "icon":  "📍",
        "name":  "Google Maps",
        "desc":  "Geo-rich SPA • infinite scroll • local focus",
        "color": "bright_cyan",
    },
    {
        "id":    "clutch",
        "num":   "3",
        "icon":  "🏢",
        "name":  "Clutch.co",
        "desc":  "B2B agency directory • high-value leads",
        "color": "bright_magenta",
    },
]

_GHOST_BANNER = r"""
  ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ███████╗██████╗ ██████╗
 ██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔════╝██╔══██╗██╔══██╗
 ██║  ███╗███████║██║   ██║███████╗   ██║       ███████╗██║  ██║██████╔╝
 ██║   ██║██╔══██║██║   ██║╚════██║   ██║       ╚════██║██║  ██║██╔══██╗
 ╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ███████║██████╔╝██║  ██║
  ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚══════╝╚═════╝ ╚═╝  ╚═╝
"""


def _clear() -> None:
    """Clear the terminal cross-platform."""
    os.system("cls" if sys.platform == "win32" else "clear")


def _print_banner() -> None:
    """Render the Ghost SDR Engine ASCII banner in the terminal."""
    banner_text = Text(_GHOST_BANNER, style="bold bright_green")
    subtitle = Text(
        "  👻  Automated B2B Lead Generation & Enrichment Pipeline  ·  v1.0.0",
        style="dim white",
        justify="center",
    )
    console.print(Align.center(banner_text))
    console.print(Align.center(subtitle))
    console.print()
    console.print(
        Rule(title="[bold green]STEALTH MODE ACTIVE[/bold green]", style="green"),
    )
    console.print()


def _step_header(step: int, total: int, title: str) -> None:
    """Print a coloured step indicator panel."""
    label = Text(f"  Step {step} of {total}  ·  {title}  ", style="bold white")
    console.print(
        Panel(
            Align.center(label),
            border_style="bright_green",
            padding=(0, 2),
        )
    )
    console.print()


def _print_platform_table() -> None:
    """Render the coloured platform selection table."""
    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold bright_green",
        border_style="green",
        padding=(0, 2),
        expand=False,
    )
    table.add_column("#",        style="bold white",  width=4,  justify="center")
    table.add_column("Platform", style="bold",        width=24)
    table.add_column("Notes",    style="dim white",   width=40)

    for p in _PLATFORMS:
        table.add_row(
            f"[bold white]{p['num']}[/bold white]",
            f"[{p['color']}]{p['icon']}  {p['name']}[/{p['color']}]",
            p["desc"],
        )

    # Exit row
    table.add_row(
        "[bold red]4[/bold red]",
        "[dim red]✕  Exit[/dim red]",
        "",
    )

    console.print(Align.center(table))
    console.print()


def _confirmation_panel(selection: MenuSelection) -> None:
    """Render a summary panel before launching the pipeline."""
    console.print()
    console.print(Rule(style="bright_green"))

    summary = Table(box=box.SIMPLE, show_header=False, padding=(0, 2))
    summary.add_column("Key",   style="bold bright_green", width=16)
    summary.add_column("Value", style="white")

    platform_meta = next(p for p in _PLATFORMS if p["id"] == selection.platform_id)
    summary.add_row("Platform",  f"{platform_meta['icon']}  {selection.platform_name}")
    summary.add_row("Keyword",   selection.keyword)
    summary.add_row("Location",  selection.city)
    summary.add_row("Max Leads", str(selection.max_leads))

    console.print(
        Panel(
            Align.center(summary),
            title="[bold bright_green]  👻  Pipeline Configuration  [/bold bright_green]",
            border_style="bright_green",
            padding=(1, 4),
        )
    )
    console.print()


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────


def run_interactive_menu() -> Optional[MenuSelection]:
    """
    Drive the full 4-step interactive menu and return a :class:`MenuSelection`.

    Returns ``None`` if the user chooses "Exit" at Step 1 or aborts the
    confirmation prompt.

    This function is intentionally **synchronous** — it runs before the
    asyncio event loop is started and keeps the interactive prompts simple.
    """
    _clear()
    _print_banner()

    # ── Step 1: Platform selection ─────────────────────────────────────────────
    _step_header(1, 4, "Select Target Sourcing Platform")
    _print_platform_table()

    while True:
        raw = Prompt.ask(
            "  [bold bright_green]Choice[/bold bright_green]",
            choices=["1", "2", "3", "4"],
            console=console,
        )
        choice = int(raw)
        if choice == 4:
            console.print("\n[dim]Goodbye.[/dim]\n")
            return None
        if 1 <= choice <= 3:
            platform = _PLATFORMS[choice - 1]
            break

    console.print(
        f"\n  ✓ Selected: [{platform['color']}]{platform['icon']}  "
        f"{platform['name']}[/{platform['color']}]\n"
    )

    # ── Step 2: Keyword ────────────────────────────────────────────────────────
    console.print()
    _step_header(2, 4, "Industry / Niche Keyword")
    console.print(
        "  [dim]Examples: Software Agency · Real Estate · Dental Clinic · "
        "Marketing Agency[/dim]\n"
    )
    keyword = Prompt.ask(
        "  [bold bright_green]Keyword[/bold bright_green]",
        console=console,
    ).strip()
    while not keyword:
        console.print("  [red]Keyword cannot be empty.[/red]")
        keyword = Prompt.ask(
            "  [bold bright_green]Keyword[/bold bright_green]",
            console=console,
        ).strip()

    # ── Step 3: Location ───────────────────────────────────────────────────────
    console.print()
    _step_header(3, 4, "Target City / State")
    console.print(
        "  [dim]Examples: New York, NY · Austin, TX · Chicago, IL · London, UK[/dim]\n"
    )
    city = Prompt.ask(
        "  [bold bright_green]City / State[/bold bright_green]",
        console=console,
    ).strip()
    while not city:
        console.print("  [red]Location cannot be empty.[/red]")
        city = Prompt.ask(
            "  [bold bright_green]City / State[/bold bright_green]",
            console=console,
        ).strip()

    # ── Step 4: Max leads ──────────────────────────────────────────────────────
    console.print()
    _step_header(4, 4, "Maximum Leads to Extract")
    console.print(
        "  [dim]Pipeline stops as soon as this many clean, deduplicated "
        "records are written.[/dim]\n"
    )
    max_leads = IntPrompt.ask(
        "  [bold bright_green]Max Leads[/bold bright_green]",
        default=100,
        console=console,
    )
    while max_leads < 1:
        console.print("  [red]Must be at least 1.[/red]")
        max_leads = IntPrompt.ask(
            "  [bold bright_green]Max Leads[/bold bright_green]",
            default=100,
            console=console,
        )

    # ── Confirmation ───────────────────────────────────────────────────────────
    selection = MenuSelection(
        platform_id   = platform["id"],
        platform_name = platform["name"],
        keyword       = keyword,
        city          = city,
        max_leads     = max_leads,
    )
    _confirmation_panel(selection)

    confirmed = Confirm.ask(
        "  [bold bright_green]Launch pipeline?[/bold bright_green]",
        default=True,
        console=console,
    )
    console.print()

    if not confirmed:
        console.print("[dim]Aborted — no data written.[/dim]\n")
        return None

    console.print(
        "[bold bright_green]  🚀  Starting extraction engine …[/bold bright_green]\n"
    )
    return selection
