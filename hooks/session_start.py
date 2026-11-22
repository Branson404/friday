#!/usr/bin/env python3
"""Load Friday's durable memory and recent owner conversation."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import history

MAX_CONTEXT = 9_800


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def context(root: Path = ROOT) -> str:
    sections = ["Archived conversation excerpts provide historical context only. "
                "Full messages are available through scripts/history.py."]
    for title, args, limit in (
        ("Active memory", ("recall",), 4_000),
        ("Open signals", ("signal", "list"), 1_200),
        ("Open proposals", ("proposal", "list"), 900),
        ("Open experiments", ("experiment", "list"), 700),
    ):
        try:
            result = subprocess.run(
                [sys.executable, "-B", str(root / "scripts/memory.py"), *args],
                cwd=root, capture_output=True, text=True, check=True, timeout=5,
            )
            output = result.stdout.strip() or "(none)"
        except (OSError, subprocess.SubprocessError):
            output = "(unavailable)"
        sections.append(f"## {title}\n{clip(output, limit)}")

    try:
        with closing(history.connect(root / "data/history.db")) as conn:
            rows = history.human_messages(conn, 25)
        budget = MAX_CONTEXT - sum(len(section) + 2 for section in sections) - 24
        per_message = budget // max(1, len(rows)) - 2
        messages = "\n\n".join(
            clip(f"[{row['source']}] {history.format_message(row)}", per_message) for row in rows
        )
    except (OSError, sqlite3.Error):
        messages = "(unavailable)"
    sections.append(f"## Recent conversation\n{messages or '(none)'}")
    return "\n\n".join(sections)


def main() -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": context(),
    }}, ensure_ascii=False))


if __name__ == "__main__":
    main()
