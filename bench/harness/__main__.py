"""Точка входа `python -m bench.harness` (эквивалент `python -m bench`)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
