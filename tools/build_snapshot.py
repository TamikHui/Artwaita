#!/usr/bin/env python3
"""The builder of the Art Institute of Chicago's snapshot, under its old name (see sources/aic.py)."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources"))

from aic import build, main, raw_records  # noqa: E402

__all__ = ["build", "main", "raw_records"]

if __name__ == "__main__":
    main()
