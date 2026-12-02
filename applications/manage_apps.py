#!/usr/bin/env python3
"""Unified multi-application lifecycle entrypoint."""
from __future__ import annotations

from pathlib import Path
import sys

APPLICATIONS_ROOT = Path(__file__).resolve().parent
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_cli import run_multi_app_cli

if __name__ == "__main__":
    raise SystemExit(run_multi_app_cli())
