#!/usr/bin/env python3
"""Compatibility entry point for an AA-only refresh.

The supported interface is ``model-manager scores fetch --provider aa``. This
wrapper uses the same domain orchestration and platformdirs-backed storage; it
never writes the retired intelligence/coding/agentic JSON shape.
"""
from __future__ import annotations

import sys

from model_manager.config import load_config
from model_manager.domain.scores import fetch_selected_scores


def main() -> int:
    results = fetch_selected_scores(load_config(), "aa")
    result = results["AA"]
    if not result.get("success"):
        print(f"CRITICAL: AA score refresh failed: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"Done. Synced {result['count']} AA models to the processed score cache.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
