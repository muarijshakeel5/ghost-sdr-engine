"""
tests/test_settings.py
=======================
Unit tests for the settings loader.

Run with:
    pytest tests/test_settings.py -v
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml

from src.config.settings import load_settings


@pytest.fixture()
def tmp_config(tmp_path: Path):
    """Helper fixture that writes a minimal config.yaml to a temp dir."""
    def _write(content: str) -> Path:
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(textwrap.dedent(content))
        return cfg_file
    return _write


class TestLoadSettings:
    def test_valid_config_loads(self, tmp_config):
        cfg_path = tmp_config(
            """
            targets:
              seed_urls:
                - https://example.com
            """
        )
        settings = load_settings(cfg_path)
        assert settings.targets.seed_urls == ["https://example.com"]

    def test_missing_seed_urls_raises(self, tmp_config):
        cfg_path = tmp_config(
            """
            targets:
              seed_urls: []
            """
        )
        with pytest.raises(ValueError, match="No seed URLs"):
            load_settings(cfg_path)

    def test_invalid_rate_limit_raises(self, tmp_config):
        cfg_path = tmp_config(
            """
            targets:
              seed_urls:
                - https://example.com
            rate_limit:
              min_seconds: 10.0
              max_seconds: 2.0
            """
        )
        with pytest.raises(ValueError, match="min_seconds"):
            load_settings(cfg_path)

    def test_defaults_applied_for_missing_keys(self, tmp_config):
        cfg_path = tmp_config(
            """
            targets:
              seed_urls:
                - https://example.com
            """
        )
        settings = load_settings(cfg_path)
        assert settings.concurrency.max_concurrent_pages == 3
        assert settings.retry.max_attempts == 5

    def test_random_delay_within_bounds(self, tmp_config):
        cfg_path = tmp_config(
            """
            targets:
              seed_urls:
                - https://example.com
            rate_limit:
              min_seconds: 2.0
              max_seconds: 5.0
            """
        )
        settings = load_settings(cfg_path)
        for _ in range(50):
            delay = settings.rate_limit.random_delay()
            assert 2.0 <= delay <= 5.0
