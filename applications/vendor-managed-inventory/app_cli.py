#!/usr/bin/env python3
"""Unified 5-stage lifecycle entrypoint for vendor-managed-inventory."""
from __future__ import annotations

from pathlib import Path
import sys

APPLICATIONS_ROOT = Path(__file__).resolve().parents[1]
if str(APPLICATIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATIONS_ROOT))

from common.app_cli import run_single_app_cli

if __name__ == "__main__":
    raise SystemExit(run_single_app_cli("vendor-managed-inventory"))
