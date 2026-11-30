"""
ghost_sdr_engine/__main__.py
==============================
Thin shim — delegates entirely to ``src.cli.main()``.

This file exists so the project can be run in two ways from the repo root:

    python __main__.py [OPTIONS]          # direct script execution
    python -m src.cli  [OPTIONS]          # module-style (also valid)

After ``pip install -e .`` the ``ghost-sdr`` console-script (defined in
pyproject.toml) invokes ``src.cli:main`` directly and this file is not used.
"""

from src.cli import main

if __name__ == "__main__":
    main()
