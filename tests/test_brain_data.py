from __future__ import annotations

import ast
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from conftest import HISTORY_SCHEMA

from hooks import session_start
from scripts import memory

ROOT = Path(__file__).resolve().parents[1]


def build_history(path: Path) -> None:
    """An archive with 29 owner notes, a tool call, an empty reply, and a cron session."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(HISTORY_SCHEMA)
        conn.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (("session/a", "slack", "D123", "Hello", 100, 500, "model", 31),
             ("cron", "cron", None, None, 90, 500, "model", 1)),
        )
        rows = [(n, "session/a", "user", f"note{n:02d} " + "hello " * 200, None, 200 + n) for n in range(1, 30)]
        rows += [(100, "session/a", "tool", "tool-text", "Bash", 600),
                 (101, "session/a", "assistant", "", None, 601),
                 (103, "cron", "user", "cron-text", None, 601)]
        conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
        conn.commit()


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(script), *args], cwd=ROOT,
                          text=True, capture_output=True, check=True)


def test_memory_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "friday.db"
    monkeypatch.setattr(memory, "DB", db)

    def mem(*args: str) -> str:
        monkeypatch.setattr(sys, "argv", ["memory.py", *args])
        memory.main()
        return capsys.readouterr().out

    assert "(no memories)" in mem("recall")
    assert not db.exists()
    assert "saved memory #1" in mem("remember", "understanding", "early notes", "--key", "plan")
    assert "plan: early notes" in mem("recall", "--kind", "understanding")
    assert "updated memory #1" in mem("update", "1", "revised notes")
    assert "revised notes" in mem("recall", "--q", "revised")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT old_content FROM memory_history").fetchone() == ("early notes",)
    assert "retired" in mem("forget", "1")
    assert "signal #1" in mem("signal", "add", "testing", "low", "first signal")
    assert "first signal" in mem("signal", "list")
    assert "proposal #1" in mem("proposal", "add", "test idea", "--signals", "1")
    assert "test idea" in mem("proposal", "list")
    assert "approved" in mem("proposal", "decide", "1", "approved")
    assert "closed" in mem("signal", "close", "1", "done")
    assert "experiment #1" in mem("experiment", "add", "test plan", "--hypothesis", "it works",
                                    "--success", "green", "--kill", "fails")
    assert "test plan" in mem("experiment", "list")
    assert "won" in mem("experiment", "close", "1", "won", "confirmed")
    assert "test plan" not in mem("experiment", "list")
    assert "logged" in mem("log", "test", "target")
    assert "target" in mem("log", "list", "1")
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_session_start_sections_and_recent_human_messages(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    memory_file = scripts / "memory.py"
    shutil.copyfile(ROOT / "scripts/memory.py", memory_file)
    run_script(memory_file, "remember", "rule", "fixture memory")
    run_script(memory_file, "signal", "add", "fixture", "low", "fixture signal")
    run_script(memory_file, "proposal", "add", "fixture proposal")
    run_script(memory_file, "experiment", "add", "fixture experiment", "--hypothesis", "condition",
               "--success", "yes", "--kill", "no")
    build_history(tmp_path / "data/history.db")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    shutil.copyfile(ROOT / "hooks/session_start.py", hooks / "session_start.py")
    shutil.copyfile(ROOT / "scripts/history.py", scripts / "history.py")
    hook = json.loads(run_script(hooks / "session_start.py").stdout)["hookSpecificOutput"]
    assert hook["hookEventName"] == "SessionStart"
    text = hook["additionalContext"]
    assert "Recent conversation" in text
    for item in ("fixture memory", "fixture signal", "fixture proposal", "fixture experiment"):
        assert item in text
    assert "note05" in text and "note29" in text
    assert text.count("[slack]") == 25
    assert not any(excluded in text for excluded in ("note04", "tool-text", "cron-text"))
    assert len(text) <= session_start.MAX_CONTEXT


def test_project_scripts_and_settings() -> None:
    files = list((ROOT / "scripts").glob("*.py"))
    files += list((ROOT / ".claude/skills").rglob("*.py"))
    files += list((ROOT / ".claude/skills").rglob("*.md"))
    for path in files:
        content = path.read_text()
        assert "~/.friday" not in content, path
        if path.suffix == ".py":
            ast.parse(content, filename=str(path), feature_version=(3, 12))
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    assert settings["model"] == "claude-sonnet-5-5"
    assert settings["effortLevel"] == "high"
    assert settings["enabledPlugins"] == {}
    assert set(settings["hooks"]) == {"SessionStart"} and "permissions" not in settings
    guard = settings["guard"]  # the old guard, one section of this file, loaded only when guard.enabled is true
    assert guard["enabled"] is False and "pretool_guard.py" in guard["hook"]["command"]
    assert "Bash(python3 scripts/memory.py *)" not in guard["permissions"]["allow"]
