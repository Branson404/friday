#!/usr/bin/env python3
"""Read the migrated Friday conversation archive."""
from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data/history.db"


def connect(path: Path = DB) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def timestamp(value: float | None) -> str:
    if value is None:
        return "unknown time"
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def human_messages(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Return the newest visible Slack exchanges in chronological order."""
    rows = conn.execute(
        """SELECT m.*, s.source FROM messages m JOIN sessions s ON s.id = m.session_id
           WHERE s.source = 'slack' AND m.role IN ('user', 'assistant')
             AND m.tool_name IS NULL AND trim(m.content) <> ''
           ORDER BY m.timestamp DESC, m.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return rows[::-1]


def format_message(row: sqlite3.Row) -> str:
    role = row["role"]
    if row["tool_name"]:
        role = f"{role}, tool: {row['tool_name']}"
    return f"{timestamp(row['timestamp'])} [{role}] {row['content'] or ''}"


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list").add_argument("--source")
    commands.add_parser("show").add_argument("id")
    search = commands.add_parser("search")
    search.add_argument("query", help="FTS5 search expression")
    search.add_argument("--limit", type=positive_int, default=20)
    commands.add_parser("tail", help="Show recent Slack exchanges").add_argument("n", type=positive_int)
    args = parser.parse_args()
    try:
        with closing(connect(args.db)) as conn:
            if args.command == "list":
                rows = conn.execute(
                    """SELECT * FROM sessions WHERE (? IS NULL OR source = ?)
                       ORDER BY started_at DESC, id""",
                    (args.source, args.source),
                )
                for row in rows:
                    print(f"{row['id']}  {row['source']}  {timestamp(row['started_at'])}  "
                          f"({row['message_count']} messages)  {row['title'] or '(untitled)'}")
            elif args.command == "show":
                session = conn.execute("SELECT * FROM sessions WHERE id = ?", (args.id,)).fetchone()
                if session is None:
                    parser.exit(1, "No such session.\n")
                print(f"{session['title'] or session['id']} [{session['source']}]")
                for row in conn.execute(
                    "SELECT * FROM messages WHERE session_id = ? ORDER BY timestamp, id",
                    (args.id,),
                ):
                    print(format_message(row))
            elif args.command == "search":
                for row in conn.execute(
                    """SELECT m.*, snippet(messages_fts, 0, '[', ']', ' … ', 22) AS excerpt
                       FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid
                       WHERE messages_fts MATCH ? ORDER BY rank, m.timestamp DESC, m.id DESC
                       LIMIT ?""",
                    (args.query, args.limit),
                ):
                    print(f"{row['session_id']} {timestamp(row['timestamp'])} "
                          f"[{row['role']}] {row['excerpt']}")
            else:
                for row in human_messages(conn, args.n):
                    print(f"[{row['source']}] {format_message(row)}")
    except sqlite3.Error:
        parser.exit(1, "History query failed. Check the database and FTS5 query syntax.\n")


if __name__ == "__main__":
    main()
