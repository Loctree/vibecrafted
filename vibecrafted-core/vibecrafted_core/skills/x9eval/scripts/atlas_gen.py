#!/usr/bin/env python3
"""Delegate x9eval HTML Grading Sheet rendering to the shared x9run atlas_gen engine.

Single source of truth: vibecrafted_core/skills/x9run/scripts/atlas_gen.py.

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path


def main() -> int:
    engine = Path(__file__).resolve().parents[2] / "x9run" / "scripts" / "atlas_gen.py"
    if not engine.is_file():
        print(f"[error] Shared HTML engine not found: {engine}", file=sys.stderr)
        return 2
    namespace = runpy.run_path(str(engine))
    return int(namespace["main"]())


if __name__ == "__main__":
    raise SystemExit(main())
