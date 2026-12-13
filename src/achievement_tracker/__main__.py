"""Allow ``python -m achievement_tracker ...`` (used by portable USB bundles)."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
