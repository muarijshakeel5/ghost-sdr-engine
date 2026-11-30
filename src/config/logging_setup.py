"""
ghost_sdr_engine/src/config/logging_setup.py
=============================================
Configures the root logger for the entire Ghost SDR Engine.

Features
--------
- Coloured console output via ``colorlog``.
- Rotating file handler so logs do not grow without bound.
- A single call to :func:`configure_logging` is made from ``pipeline.py``
  before any worker coroutines are started.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    import colorlog  # type: ignore
    _HAS_COLORLOG = True
except ImportError:
    _HAS_COLORLOG = False


def configure_logging(
    level: str = "INFO",
    log_dir: str = "./logs",
    log_format: str = "%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    max_bytes: int = 10 * 1024 * 1024,   # 10 MB per file
    backup_count: int = 5,
) -> None:
    """
    Set up console + rotating-file logging for the Ghost SDR Engine.

    Parameters
    ----------
    level        : Logging level string (DEBUG / INFO / WARNING / ERROR).
    log_dir      : Directory where log files are written.
    log_format   : Log record format string.
    max_bytes    : Maximum size of each log file before rotation.
    backup_count : Number of rotated backup files to retain.
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    # ── Ensure log directory exists ───────────────────────────────────────────
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    log_file = Path(log_dir) / "ghost_sdr.log"

    handlers: list[logging.Handler] = []

    # ── Rotating file handler (plain text, no colour codes) ───────────────────
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(log_format))
    handlers.append(file_handler)

    # ── Console handler (coloured if colorlog is available) ───────────────────
    if _HAS_COLORLOG:
        console_handler = colorlog.StreamHandler(sys.stdout)
        console_handler.setFormatter(
            colorlog.ColoredFormatter(
                "%(log_color)s" + log_format,
                log_colors={
                    "DEBUG":    "cyan",
                    "INFO":     "green",
                    "WARNING":  "yellow",
                    "ERROR":    "red",
                    "CRITICAL": "bold_red",
                },
            )
        )
    else:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(logging.Formatter(log_format))

    handlers.append(console_handler)

    # ── Apply to root logger ──────────────────────────────────────────────────
    logging.basicConfig(level=numeric_level, handlers=handlers, force=True)

    # Silence overly verbose third-party loggers that would otherwise clutter
    # the output during normal runs.
    for noisy_lib in ("playwright", "asyncio", "urllib3", "httpcore"):
        logging.getLogger(noisy_lib).setLevel(logging.WARNING)

    logging.getLogger(__name__).info(
        "Logging initialised — level=%s, file=%s", level.upper(), log_file
    )
