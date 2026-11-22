from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from channels.slack.commands import CommandRouter
from channels.slack.transport import Redactor

ROOT = Path(__file__).resolve().parents[1]
OWNER = "UOWNER"
OPS_COMMANDS = {
    "local": ["snapshot", "export", "journey", "autoprune", "worktree", "kanban"],
    "na": ["import", "egress", "redraw", "statusbar", "battery", "timestamps", "verbose", "focus", "skin",
           "indicator", "palette", "pet", "hatch", "copy", "paste", "image", "voice", "wake",
           "subscription", "login", "topup"],
}
SECRET = "xoxb-123456789-abcdefghij"

SCHEMA = (ROOT / "scripts/memory.py").read_text(encoding="utf-8").split('SCHEMA = """')[1].split('"""')[0]


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "friday"
    (root / "config").mkdir(parents=True)
    (root / "channels/slack").mkdir(parents=True)
    shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
    for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
        shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
    exports, forwards, replies = [], [], []

    def export(path, title):
        exports.append((title, Path(path).read_text(encoding="utf-8")))

    router = CommandRouter(root, version="test", verdict=lambda *a: "", export=export, redact=Redactor().text)

    def run(text, slash=None):
        replies.clear(), forwards.clear()
        event = {"type": "message", "channel": "CWORK", "ts": "1.1", "user": OWNER, "text": text}
        router.route(event, slash, replies.append, forwards.append)
        return "\n".join(replies)

    class Env:
        pass

    e = Env()
    e.root, e.router, e.run, e.exports, e.forwards, e.replies = root, router, run, exports, forwards, replies
    return e


def make_db(root: Path, rows: bool = True) -> Path:
    path = root / "data/friday.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    if rows:
        conn.executescript(
            """
            INSERT INTO memory(kind,content,created,updated) VALUES
              ('rule','Never restart Friday without warning','2026-11-01 10:00 UTC','2026-11-01 10:00 UTC'),
              ('fact','Owner token is xoxb-123456789-abcdefghij','2026-11-02 10:00 UTC','2026-11-02 10:00 UTC');
            INSERT INTO memory(kind,content,status,created,updated) VALUES
              ('lesson','retired one','retired','2026-11-03 10:00 UTC','2026-11-03 10:00 UTC');
            INSERT INTO signals(area,severity,note,created) VALUES ('disk','high','Disk is 90% full','2026-11-04 10:00 UTC');
            INSERT INTO proposals(title,why,status,created) VALUES
              ('Add backups','safety','proposed','2026-11-04 10:00 UTC'),
              ('Rotate logs','space','approved','2026-11-04 10:00 UTC'),
              ('Old idea','x','rejected','2026-11-04 10:00 UTC');
            INSERT INTO experiments(title,hypothesis,created) VALUES ('Try X','if X then Y','2026-11-05 10:00 UTC');
            INSERT INTO changelog(ts,action,target,tier,result) VALUES ('2026-11-06 10:00 UTC','edit','config/x',2,'ok');
            """
        )
    conn.commit()
    conn.close()  # leave -wal behind only if sqlite wants it
    return path


def populate(root: Path) -> None:
    make_db(root)
    (root / "config/schedule.yaml").write_text("jobs: []\n")
    (root / "config/slack.env").write_text(f"SLACK_BOT_TOKEN={SECRET}\n")
    (root / "config/mcp.json").write_text(json.dumps({"env": {"SLACK_BOT_TOKEN": SECRET}}))
    (root / "config/leaky.yaml").write_text(f"api_key: {SECRET}\n")
    cookie = root / "data/cookies/job"
    cookie.mkdir(parents=True)
    (cookie / "cookie.json").write_text('{"name": "job"}')
    (cookie / "wip.tar.gz").write_bytes(b"\x1f\x8b binary")
    (root / "data/state").mkdir(parents=True)
    (root / "data/state/usage.json").write_text('{"x": 1}')
    (root / "data/state/job_runs").mkdir()
    (root / "data/state/job_runs/old.json").write_text("{}")


# ------------------------------------------------------------------------------------------- registry


def test_registry_tiers_and_reasons():
    entries = {e["name"]: e for e in json.loads((ROOT / "config/commands.json").read_text())}
    for name in OPS_COMMANDS["local"]:
        assert entries[name]["tier"] == "local" and entries[name]["handler"].startswith("ops_"), name
    for name in OPS_COMMANDS["na"]:
        entry = entries[name]
        assert entry["tier"] == "na", name
        reason = entry["reason"]
        assert "legacy" not in reason.lower(), name
        assert reason.startswith("Friday "), name
    for name, aliases in {"snapshot": ["snap"], "journey": ["learning", "memory-graph"], "statusbar": ["sb"],
                          "timestamps": ["ts"], "hatch": ["generate-pet"], "subscription": ["upgrade"]}.items():
        assert entries[name]["aliases"] == aliases


@pytest.mark.parametrize("name", ["worktree", "kanban"])
def test_forwarded_prompt_files(name):
    text = (ROOT / f".claude/commands/{name}.md").read_text()
    assert text.startswith("---\ndescription: ") and "$ARGUMENTS" in text


def test_na_commands_reply_with_reason(env):
    for name in OPS_COMMANDS["na"]:
        out = env.run(f"!{name}")
        assert out.startswith("n/a on Slack/Claude Code: Friday "), name
    assert "no terminal screen" in env.run("/friday statusbar")
    assert "/status" in env.run("!sb")


# ------------------------------------------------------------------------------------------- snapshot


def test_snapshot_create_excludes_secrets_and_is_consistent(env):
    populate(env.root)
    out = env.run("!snapshot create")
    assert "Snapshot `" in out and "nothing was uploaded" in out and SECRET not in out
    files = list((env.root / "archive/snapshots").glob("friday-snapshot-*.tar.gz"))
    assert len(files) == 1 and (files[0].stat().st_mode & 0o777) == 0o600
    assert ((env.root / "archive/snapshots").stat().st_mode & 0o077) == 0
    with tarfile.open(files[0]) as tar:
        names = {n.split("/", 1)[1] for n in tar.getnames()}
        assert "manifest.json" in names
        raw = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile() and not m.name.endswith("friday.db"))
        manifest = json.loads(tar.extractfile(tar.getmembers()[-1]).read())
        db_member = next(m for m in tar.getmembers() if m.name.endswith("data/friday.db"))
        db_bytes = tar.extractfile(db_member).read()
    assert SECRET.encode() not in raw  # no archived text file carries the token (the DB copy is exempt: it is memory itself)
    assert {"data/friday.db", "config/schedule.yaml", "config/commands.json", "data/cookies/job/cookie.json",
            "data/state/usage.json"} <= names
    assert not any(n.endswith((".env", "mcp.json", "leaky.yaml", "wip.tar.gz")) for n in names)
    assert not any("job_runs" in n for n in names)
    skipped = {s["path"]: s["reason"] for s in manifest["skipped"]}
    assert "credential" in skipped["config/slack.env"] and "credential" in skipped["config/mcp.json"]
    assert "credential" in skipped["config/leaky.yaml"] and "binary" in skipped["data/cookies/job/wip.tar.gz"]
    # the archived DB is a valid database holding the rows; the memory text with the token is inside the DB copy
    copy = env.root / "copy.db"
    copy.write_bytes(db_bytes)
    with sqlite3.connect(copy) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0] == 3
    assert not list((env.root / "archive/snapshots").glob(".build-*"))


def test_snapshot_same_second_gets_distinct_id_and_full_flag(env, monkeypatch):
    populate(env.root)
    (env.root / "data/history.db").write_bytes(b"")
    c = sqlite3.connect(env.root / "data/history.db"); c.execute("CREATE TABLE t(x)"); c.commit(); c.close()
    env.run("!snapshot create")
    out = env.run("!snapshot create full")
    names = sorted(p.name for p in (env.root / "archive/snapshots").iterdir())
    assert len(names) == 2 and "chat history archive" in out
    assert env.run("!snapshot create bogus").startswith("Use /snapshot create")


def test_snapshot_list_and_empty(env):
    assert "No snapshots yet" in env.run("!snapshot")
    populate(env.root)
    env.run("!snapshot create")
    out = env.run("!snap list")
    assert "*Snapshots* (1)" in out and "archive/snapshots" in out


def test_snapshot_restore_only_stages(env):
    populate(env.root)
    env.run("!snapshot create")
    snap_id = next((env.root / "archive/snapshots").glob("*.tar.gz")).name[len("friday-snapshot-"):-len(".tar.gz")]
    live = (env.root / "data/friday.db").stat().st_mtime_ns
    (env.root / "config/schedule.yaml").write_text("jobs: [changed]\n")
    out = env.run(f"!snapshot restore {snap_id}")
    staged = env.root / "archive/snapshots" / f"restore-{snap_id}"
    assert "Nothing live was changed" in out and staged.is_dir()
    assert (staged / "config/schedule.yaml").read_text() == "jobs: []\n"
    assert (env.root / "config/schedule.yaml").read_text() == "jobs: [changed]\n"
    assert (env.root / "data/friday.db").stat().st_mtime_ns == live
    assert "already staged" in env.run(f"!snapshot restore {snap_id}")
    assert "No snapshot" in env.run("!snapshot restore 20200101T000000Z")
    assert env.run("!snapshot restore ../../etc/passwd").startswith("Use /snapshot restore")
    assert env.run("!snapshot restore").startswith("Use /snapshot restore")


def test_snapshot_restore_latest_and_tampered_archive(env):
    populate(env.root)
    env.run("!snapshot create")
    archive = next((env.root / "archive/snapshots").glob("*.tar.gz"))
    snap_id = archive.name[len("friday-snapshot-"):-len(".tar.gz")]
    # rebuild the archive with a changed file so its checksum no longer matches the manifest
    with tarfile.open(archive) as src:
        members = [(m, src.extractfile(m).read()) for m in src.getmembers()]
    with tarfile.open(archive, "w:gz") as dst:
        for member, content in members:
            if member.name.endswith("config/schedule.yaml"):
                content = b"tampered"
                member.size = len(content)
            dst.addfile(member, io.BytesIO(content))
    out = env.run("!snapshot restore latest")
    assert "could not be verified" in out
    assert not (env.root / "archive/snapshots" / f"restore-{snap_id}").exists()


def test_snapshot_restore_rejects_path_traversal(env):
    populate(env.root)
    directory = env.root / "archive/snapshots"
    directory.mkdir(parents=True)
    snap_id = "20260101T000000Z"
    prefix = f"friday-snapshot-{snap_id}"
    evil = b"pwned"
    import hashlib

    manifest = {"id": snap_id, "files": [{"path": "../evil.txt", "sha256": hashlib.sha256(evil).hexdigest()}], "skipped": []}
    with tarfile.open(directory / f"{prefix}.tar.gz", "w:gz") as tar:
        for name, content in ((f"{prefix}/manifest.json", json.dumps(manifest).encode()), (f"{prefix}/../evil.txt", evil)):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    out = env.run(f"!snapshot restore {snap_id}")
    assert "could not be verified" in out
    assert not (directory / "evil.txt").exists() and not (env.root / "archive/evil.txt").exists()
    assert not (directory / f"restore-{snap_id}").exists()


def test_snapshot_prune_is_dry_run(env):
    directory = env.root / "archive/snapshots"
    directory.mkdir(parents=True)
    for day in range(1, 9):
        (directory / f"friday-snapshot-2026010{day}T000000Z.tar.gz").write_bytes(b"x" * 10)
    out = env.run("!snapshot prune")
    assert "Dry run" in out and "3 older" in out and "never delete backups" in out
    assert len(list(directory.iterdir())) == 8
    for path in list(directory.iterdir())[:4]:
        path.unlink()
    assert "Nothing to prune" in env.run("!snapshot prune")


# ------------------------------------------------------------------------------------------- export


def test_export_memory_uploads_redacted_json(env):
    make_db(env.root)
    out = env.run("!export memory")
    assert "Exported memory to your DM" in out
    (title, body), = env.exports
    assert title.startswith("friday-memory-") and title.endswith(".json")
    data = json.loads(body)
    assert len(data["memory"]) == 3 and len(data["signals"]) == 1 and len(data["changelog"]) == 1
    assert SECRET not in body and "[redacted]" in body
    assert not list((env.root / "runtime").glob("slack-export-*"))


def test_export_help_and_missing_db(env):
    assert "/export memory" in env.run("!export")
    assert "No memory database" in env.run("!export memory")
    assert env.exports == []


# ------------------------------------------------------------------------------------------- journey


def test_journey_summary_redacts_and_routes_changes(env):
    make_db(env.root)
    out = env.run("!journey")
    assert "2 active memories" in out and "rule 1" in out and "1 signals" in out and "1 proposals waiting" in out
    assert "#1 [rule]" in out and "retired one" not in out and SECRET not in out
    assert "edit config/x" in out
    assert env.run("!learning") == out and env.run("!memory-graph list") == out
    assert env.run("!journey edit 1") == ""
    assert env.forwards[0]["type"] == "command" and env.forwards[0]["name"] == "memory"
    assert "#1" in env.forwards[0]["args"] and "Change nothing" in env.forwards[0]["args"]
    env.run("!journey delete #2")
    assert "confirm before retiring" in env.forwards[0]["args"]
    assert env.run("!journey delete abc").startswith("Use /journey delete")
    assert env.forwards == []
    assert env.run("!journey bogus").startswith("Use /journey")


def test_journey_without_database(env):
    assert "No memory database" in env.run("!journey")


# ------------------------------------------------------------------------------------------- autoprune


def test_autoprune_reports_old_files_and_deletes_nothing(env):
    old = env.root / "data/state/job_runs/abc/old.json"
    new = env.root / "data/state/job_runs/abc/new.json"
    old.parent.mkdir(parents=True)
    old.write_text("x" * 2048), new.write_text("y")
    stamp = time.time() - 40 * 86400
    os.utime(old, (stamp, stamp))
    scratch = env.root / "data/scratch/dir/file"
    scratch.parent.mkdir(parents=True)
    scratch.write_text("z")
    os.utime(scratch, (stamp, stamp))
    out = env.run("!autoprune")
    assert "dry run" in out and "Nothing is deleted" in out
    assert "Scheduled job results" in out and "2 files" in out and "1 old" in out
    assert "Scratch space" in out and "Service logs" not in out
    assert "30+ days" in out and "30" in out
    assert "60+ days" in env.run("!autoprune 60") and "1 old" not in env.run("!autoprune 60").split("Scheduled")[1].split("\n")[0]
    assert "Never considered" in out
    assert old.exists() and new.exists() and scratch.exists()


@pytest.mark.parametrize("word", ["on", "off", "later"])
def test_autoprune_switches_are_honest(env, word):
    out = env.run(f"!autoprune {word}")
    assert "never deletes on its own" in out and word in out


def test_autoprune_rejects_garbage(env):
    assert env.run("!autoprune -5").startswith("Use /autoprune")
    assert env.run("!autoprune status").startswith("*Prune report")


# ------------------------------------------------------------------------------------------- worktree


@pytest.fixture
def git_run(monkeypatch):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    return run


def test_worktree_list_and_dry_run(env, git_run):
    prefix = ["git", "-C", str(env.root), "worktree"]
    list_args = [*prefix, "list"]
    prune_args = [*prefix, "prune", "--dry-run", "-v"]
    listing = subprocess.CompletedProcess(list_args, 0, f"{env.root} abc123 [main]\n", "")
    git_run.side_effect = [listing, listing, subprocess.CompletedProcess(prune_args, 0, "", "")]
    out = env.run("!worktree")
    assert "*Git worktrees*" in out and str(env.root) in out
    assert env.run("!worktree list") == out
    assert "Nothing to prune" in env.run("!worktree prune --dry-run")
    assert [call.args[0] for call in git_run.call_args_list] == [list_args, list_args, prune_args]
    assert env.forwards == []


def test_worktree_forwards_changes_and_validates(env, git_run):
    assert env.run("!worktree new feature-x") == ""
    assert env.forwards == [{**env.forwards[0], "type": "command", "name": "worktree", "args": "new feature-x"}]
    env.run("!worktree new")
    assert env.forwards[0]["args"] == "new"
    env.run("!worktree prune")
    assert env.forwards[0]["args"] == "prune"
    for bad in ("!worktree new ../x", "!worktree new a b", "!worktree remove x", "!worktree list extra"):
        assert env.run(bad).startswith("Use /worktree") and env.forwards == []
    git_run.assert_not_called()


def test_worktree_not_a_repo(env, git_run):
    args = ["git", "-C", str(env.root), "worktree", "list"]
    git_run.return_value = subprocess.CompletedProcess(args, 128, "", "fatal: not a git repository")
    assert "not a git repository" in env.run("!worktree")
    assert git_run.call_args.args[0] == args


# ------------------------------------------------------------------------------------------- kanban


def test_kanban_board_from_backlog(env):
    make_db(env.root)
    out = env.run("!kanban")
    assert "no separate task board" in out
    assert "*Inbox · open signals* (1)" in out and "S#1 [disk/high]" in out
    assert "*Proposed · waiting for your decision* (1)" in out and "P#1 Add backups" in out
    assert "*Approved · in progress* (1)" in out and "P#2 Rotate logs" in out
    assert "E#1 Try X" in out and "[rejected] Old idea" in out
    assert env.run("/kanban show") == out and env.forwards == []


def test_kanban_other_subcommands_go_to_claude(env):
    make_db(env.root)
    assert env.run("/friday kanban add look at disk growth") == ""
    assert env.forwards[0]["name"] == "kanban" and env.forwards[0]["args"] == "add look at disk growth"
    env.run("!kanban approve P1")
    assert env.forwards[0]["args"] == "approve P1"


def test_kanban_empty_and_missing_db(env):
    assert "No backlog yet" in env.run("!kanban")
    make_db(env.root, rows=False)
    assert "(empty)" in env.run("!kanban")


def test_snapshot_warns_when_memory_db_looks_credentialed(env):
    populate(env.root)  # memory row #2 contains a token-shaped string
    assert "may contain credential-like text" in env.run("!snapshot create")
