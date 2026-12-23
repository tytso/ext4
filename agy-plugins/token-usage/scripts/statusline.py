#!/usr/bin/env python3
"""Optional agy CLI /statusline wrapper displaying live token and model usage."""

from __future__ import annotations

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import token_usage  # noqa: E402


def main() -> int:
    try:
        return token_usage.main(["--statusline-stdin"])
    except Exception:
        # Never break the agy TUI status line on unexpected errors.
        print("Tokens: 0")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
