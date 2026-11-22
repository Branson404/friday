"""Ops commands for Slack: snapshot, export, journey, autoprune, worktree, kanban.

Everything here is read-only against live state except `snapshot create`, which only ever adds a new
archive under archive/snapshots/ (a directory Friday's guard hook protects from shell deletion). Nothing
here deletes, restores in place, or sends data anywhere except `export memory`, which uploads a redacted
JSON copy to the owner's own DM (the same route /save uses).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

Reply = Callable[[str], None]

SNAPSHOT_DIR = Path("archive/snapshots")
SNAPSHOT_KEEP = 5
SNAPSHOT_ID = re.compile(r"\d{8}T\d{6}Z(?:-\d{1,3})?")
SNAPSHOT_FILE = re.compile(r"friday-snapshot-(\d{8}T\d{6}Z(?:-\d{1,3})?)\.tar\.gz")
TEXT_SUFFIXES = {".json", ".md", ".yaml", ".yml", ".toml", ".txt"}
MAX_TEXT_BYTES = 5 * 1024 * 1024
# Config files whose name suggests credentials are never archived (mcp.json carries tokens in its env block).
SECRET_NAME = re.compile(r"env|secret|token|credential|key|mcp|pem|passw", re.I)
SCAN_BUDGET_SECONDS = 2.0
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
RECORD_ID = re.compile(r"\d{1,9}")

_snapshot_lock = threading.Lock()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def clip(text: object, width: int = 110) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


# --------------------------------------------------------------------------------------------- snapshots


def snapshot_files(root: Path) -> list[tuple[str, Path]]:
    """(relative path, source) pairs of text files worth archiving. Allowlist only; secrets never listed."""
    found: list[tuple[str, Path]] = []

    def add_dir(directory: Path, *, recursive: bool) -> None:
        if not directory.is_dir():
            return
        walker = directory.rglob("*") if recursive else directory.glob("*")
        for path in sorted(walker):
            if path.is_symlink() or not path.is_file():
                continue
            found.append((path.relative_to(root).as_posix(), path))

    add_dir(root / "config", recursive=False)
    add_dir(root / "data/cookies", recursive=True)
    add_dir(root / "data/state", recursive=False)
    return found


def classify(rel: str, path: Path, redact: Callable[[str], str]) -> tuple[bytes | None, str]:
    """Return (content, "") when the file may be archived, else (None, reason)."""
    name = path.name
    if SECRET_NAME.search(name):
        return None, "name looks like a credential file"
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return None, "not a plain text file (binary or work-in-progress payload)"
    try:
        if path.stat().st_size > MAX_TEXT_BYTES:
            return None, "larger than 5 MB"
        content = path.read_bytes()
    except OSError:
        return None, "unreadable"
    text = content.decode("utf-8", errors="replace")
    if redact(text) != text:
        return None, "contains text that looks like a credential"
    return content, ""


def add_bytes(tar: tarfile.TarFile, arcname: str, content: bytes, mtime: float) -> None:
    info = tarfile.TarInfo(arcname)
    info.size, info.mtime, info.mode = len(content), int(mtime), 0o600
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, io.BytesIO(content))


def backup_database(source: Path, destination: Path) -> str:
    """Consistent copy via SQLite's backup API (never a raw copy of a live WAL database)."""
    with closing(read_only(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
        check = dst.execute("PRAGMA integrity_check").fetchone()[0]
    return str(check)


def build_snapshot(
    root: Path, target: Path, redact: Callable[[str], str], *, full: bool = False, snap_id: str
) -> dict[str, Any]:
    """Write a .tar.gz snapshot to `target` (opened exclusively by the caller's path) and return its manifest."""
    prefix = f"friday-snapshot-{snap_id}"
    files: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    warnings: list[str] = []
    now = time.time()
    scratch_parent = target.parent
    with tempfile.TemporaryDirectory(dir=scratch_parent, prefix=".build-") as scratch:
        databases: list[tuple[str, Path]] = []
        for rel in ("data/friday.db", *(("data/history.db",) if full else ())):
            source = root / rel
            if not source.is_file():
                skipped.append({"path": rel, "reason": "does not exist"})
                continue
            copy = Path(scratch) / Path(rel).name
            check = backup_database(source, copy)
            if check != "ok":
                skipped.append({"path": rel, "reason": f"integrity check on the copy said {check!r}"})
                continue
            databases.append((rel, copy))
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as tar:
                for rel, copy in databases:
                    content = copy.read_bytes()
                    if rel == "data/friday.db" and redact(content.decode("latin-1")) != content.decode("latin-1"):
                        warnings.append("the memory database may contain credential-like text; it is archived as-is, keep the file private")
                    add_bytes(tar, f"{prefix}/{rel}", content, now)
                    files.append({"path": rel, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
                for rel, source in snapshot_files(root):
                    content, reason = classify(rel, source, redact)
                    if content is None:
                        skipped.append({"path": rel, "reason": reason})
                        continue
                    add_bytes(tar, f"{prefix}/{rel}", content, source.stat().st_mtime)
                    files.append({"path": rel, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
                manifest = {
                    "id": snap_id,
                    "created": utcnow().isoformat(timespec="seconds"),
                    "full": full,
                    "files": files,
                    "skipped": skipped,
                    "warnings": warnings,
                }
                add_bytes(tar, f"{prefix}/manifest.json", json.dumps(manifest, indent=2).encode(), now)
        except BaseException:
            target.unlink(missing_ok=True)  # only ever our own half-written file
            raise
    return manifest


def snapshot_entries(directory: Path) -> list[tuple[str, Path]]:
    if not directory.is_dir():
        return []
    found = []
    for path in directory.iterdir():
        match = SNAPSHOT_FILE.fullmatch(path.name)
        if match and path.is_file():
            found.append((match.group(1), path))
    return sorted(found, reverse=True)


def stage_snapshot(archive: Path, destination: Path, snap_id: str) -> list[str]:
    """Extract into a new staging directory only. Regular files only; paths are validated; hashes verified."""
    prefix = f"friday-snapshot-{snap_id}/"
    destination.mkdir(mode=0o700)
    written: list[str] = []
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = {m.name: m for m in tar.getmembers()}
            manifest_member = members.get(prefix + "manifest.json")
            if manifest_member is None:
                raise ValueError("no manifest")
            manifest = json.loads(tar.extractfile(manifest_member).read())  # type: ignore[union-attr]
            expected = {item["path"]: item["sha256"] for item in manifest["files"]}
            for name, member in members.items():
                rel = name[len(prefix):] if name.startswith(prefix) else ""
                parts = Path(rel).parts
                if not rel or rel == "manifest.json":
                    continue
                if not member.isreg() or Path(rel).is_absolute() or ".." in parts:
                    raise ValueError(f"unsafe member {name!r}")
                content = tar.extractfile(member).read()  # type: ignore[union-attr]
                if expected.get(rel) != hashlib.sha256(content).hexdigest():
                    raise ValueError(f"checksum mismatch for {rel}")
                out = destination / rel
                out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                written.append(rel)
            (destination / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    except BaseException:
        # Remove only the staging directory this call just created.
        for path in sorted(destination.rglob("*"), reverse=True):
            path.unlink() if path.is_file() or path.is_symlink() else path.rmdir()
        destination.rmdir()
        raise
    return written


# --------------------------------------------------------------------------------------------- autoprune


def scan_age(directory: Path, cutoff: float, deadline: float) -> dict[str, Any]:
    result = {"files": 0, "bytes": 0, "old_files": 0, "old_bytes": 0, "partial": False, "present": directory.is_dir()}
    if not result["present"]:
        return result
    stack = [directory]
    while stack:
        if time.monotonic() > deadline:
            result["partial"] = True
            break
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        result["files"] += 1
                        result["bytes"] += info.st_size
                        if info.st_mtime < cutoff:
                            result["old_files"] += 1
                            result["old_bytes"] += info.st_size
        except OSError:
            continue
    return result


PRUNE_TARGETS = (
    ("Scheduled job results", "data/state/job_runs"),
    ("Scratch space", "data/scratch"),
    ("Claude session logs (chat)", "runtime/claude/projects"),
    ("Claude session logs (scheduled jobs)", "runtime/scheduler-claude/projects"),
    ("Temporary files", "runtime/tmp"),
    ("Service logs", "logs"),
)


# --------------------------------------------------------------------------------------------- register


def register(router: Any) -> dict[str, Callable[[str, str, Reply], None]]:
    root: Path = router.root
    snapshots = root / SNAPSHOT_DIR
    db_path = root / "data/friday.db"

    # ---- snapshot -------------------------------------------------------------------------------

    def snapshot(args: str, user: str, reply: Reply) -> None:
        action, _, rest = args.strip().partition(" ")
        action, rest = action.lower(), rest.strip()
        if action in ("", "list", "ls"):
            snapshot_list(reply, hint=not action)
        elif action in ("create", "new", "now"):
            if rest.lower() not in ("", "full"):
                reply("Use /snapshot create or /snapshot create full.")
                return
            snapshot_create(reply, full=rest.lower() == "full")
        elif action == "restore":
            snapshot_restore(rest, reply)
        elif action == "prune":
            snapshot_prune(reply)
        else:
            reply("Use /snapshot list, /snapshot create [full], /snapshot restore <id|latest> or /snapshot prune.")

    def snapshot_list(reply: Reply, *, hint: bool) -> None:
        entries = snapshot_entries(snapshots)
        if not entries:
            reply("No snapshots yet. `/snapshot create` makes one (memory database, config, cookies, state).")
            return
        lines = [f"`{snap_id}` · {human_size(path.stat().st_size)}" for snap_id, path in entries[:10]]
        more = f"\n…and {len(entries) - 10} older." if len(entries) > 10 else ""
        tail = "\n`/snapshot create` makes a new one." if hint else ""
        reply(f"*Snapshots* ({len(entries)}) in `{SNAPSHOT_DIR}/` on the server:\n" + "\n".join(lines) + more + tail)

    def snapshot_create(reply: Reply, *, full: bool) -> None:
        if not _snapshot_lock.acquire(blocking=False):
            reply("A snapshot is already being made. Try again in a few seconds.")
            return
        try:
            snapshots.parent.mkdir(mode=0o700, exist_ok=True)
            snapshots.mkdir(mode=0o700, exist_ok=True)
            base = utcnow().strftime("%Y%m%dT%H%M%SZ")
            snap_id, counter = base, 0
            while (snapshots / f"friday-snapshot-{snap_id}.tar.gz").exists():
                counter += 1
                snap_id = f"{base}-{counter}"
            target = snapshots / f"friday-snapshot-{snap_id}.tar.gz"
            manifest = build_snapshot(root, target, router.redact, full=full, snap_id=snap_id)
        finally:
            _snapshot_lock.release()
        skipped = manifest["skipped"]
        lines = [
            f"Snapshot `{snap_id}` saved: {len(manifest['files'])} files, {human_size(target.stat().st_size)}.",
            f"Location: `{SNAPSHOT_DIR}/friday-snapshot-{snap_id}.tar.gz` on the server (owner-only permissions; nothing was uploaded).",
            "Includes the memory database (consistent SQLite copy)" + (" and the chat history archive" if full else "")
            + ", config (no `.env`, no `mcp.json`), cookies' text files and job state.",
        ]
        if skipped:
            lines.append(f"Left out {len(skipped)} on purpose: " + "; ".join(
                f"`{item['path']}` ({item['reason']})" for item in skipped[:6]) + ("; …" if len(skipped) > 6 else ""))
        lines += [f"Note: {warning}." for warning in manifest.get("warnings", [])]
        lines.append("Restore is a two-step: `/snapshot restore " + snap_id + "` stages it for inspection; applying it needs your confirmation.")
        reply("\n".join(lines))

    def snapshot_restore(ident: str, reply: Reply) -> None:
        entries = snapshot_entries(snapshots)
        if ident.lower() == "latest" and entries:
            ident = entries[0][0]
        if not SNAPSHOT_ID.fullmatch(ident):
            reply("Use /snapshot restore <id> (see /snapshot list) or /snapshot restore latest.")
            return
        archive = dict(entries).get(ident)
        if archive is None:
            reply(f"No snapshot `{ident}`. See /snapshot list.")
            return
        staging = snapshots / f"restore-{ident}"
        if staging.exists():
            reply(f"Snapshot `{ident}` is already staged at `{SNAPSHOT_DIR}/restore-{ident}/`. Nothing live was changed.")
            return
        try:
            written = stage_snapshot(archive, staging, ident)
        except (OSError, ValueError, tarfile.TarError, KeyError):
            reply(f"Snapshot `{ident}` could not be verified or staged, so I did nothing. Check it on the server.")
            return
        reply(
            f"Staged snapshot `{ident}` ({len(written)} files, checksums verified) at `{SNAPSHOT_DIR}/restore-{ident}/`.\n"
            "*Nothing live was changed.* Applying it overwrites the memory database and config, so it needs your "
            f"explicit yes: tell me \"apply snapshot {ident}\" and I will back up the current state first, "
            "show what differs, and ask you to confirm."
        )

    def snapshot_prune(reply: Reply) -> None:
        entries = snapshot_entries(snapshots)
        old = entries[SNAPSHOT_KEEP:]
        if not old:
            reply(f"Nothing to prune: {len(entries)} snapshot(s), and I would keep the newest {SNAPSHOT_KEEP}.")
            return
        total = sum(path.stat().st_size for _, path in old)
        reply(
            f"*Dry run.* Keeping the newest {SNAPSHOT_KEEP}, {len(old)} older snapshot(s) ({human_size(total)}) could go: "
            + ", ".join(f"`{snap_id}`" for snap_id, _ in old[:8]) + ("…" if len(old) > 8 else "")
            + ".\nI never delete backups on my own. If you want some removed, tell me which ids in chat."
        )

    # ---- export ---------------------------------------------------------------------------------

    def export(args: str, user: str, reply: Reply) -> None:
        topic = args.strip().lower()
        if topic != "memory":
            reply(
                "*Export*\n• `/export memory` sends a JSON copy of memory, signals, proposals, experiments and the change log "
                "to your DM (credential-looking text is redacted).\n• Full backups stay on the server: `/snapshot create`.\n"
                "• A chat transcript: `/save <json|md|html> <history-id>`."
            )
            return
        if not db_path.is_file():
            reply("No memory database yet, so there is nothing to export.")
            return
        dump: dict[str, Any] = {"exported": utcnow().isoformat(timespec="seconds")}
        with closing(read_only(db_path)) as conn:
            for table, order in (("memory", "id"), ("memory_history", "id"), ("signals", "id"), ("proposals", "id"),
                                 ("experiments", "id"), ("changelog", "id")):
                try:
                    dump[table] = [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]  # noqa: S608
                except sqlite3.Error:
                    dump[table] = []
        text = router.redact(json.dumps(dump, indent=2, ensure_ascii=False))
        directory = root / "runtime"
        directory.mkdir(exist_ok=True)
        title = f"friday-memory-{utcnow().strftime('%Y%m%dT%H%M%SZ')}.json"
        with tempfile.TemporaryDirectory(dir=directory, prefix="slack-export-") as temporary:
            path = Path(temporary) / title
            path.write_text(text, encoding="utf-8")
            router.export(path, title)
        counts = ", ".join(f"{len(dump[t])} {t}" for t in ("memory", "signals", "proposals", "experiments", "changelog"))
        reply(f"Exported memory to your DM ({counts}).")

    # ---- journey --------------------------------------------------------------------------------

    def journey(args: str, user: str, reply: Reply) -> None:
        action, _, rest = args.strip().partition(" ")
        action, rest = action.lower(), rest.strip()
        if action in ("edit", "delete", "remove", "forget"):
            if not RECORD_ID.fullmatch(rest.lstrip("#")):
                reply(f"Use /journey {action} <memory id>, for example `/journey {action} 12`.")
                return
            number = rest.lstrip("#")
            if action == "edit":
                router.forward_command("memory", f"Show memory #{number} and ask me what the new text should be. Change nothing until I answer.")
            else:
                router.forward_command("memory", f"Show memory #{number} and ask me to confirm before retiring it (memory.py forget). Retire nothing until I confirm.")
            return
        if action not in ("", "list", "show"):
            reply("Use /journey, /journey edit <id> or /journey delete <id>.")
            return
        if not db_path.is_file():
            reply("No memory database yet.")
            return
        try:
            with closing(read_only(db_path)) as conn:
                kinds = conn.execute("SELECT kind, COUNT(*) n FROM memory WHERE status='active' GROUP BY kind ORDER BY kind").fetchall()
                recent = conn.execute("SELECT * FROM memory WHERE status='active' ORDER BY updated DESC, id DESC LIMIT 8").fetchall()
                signals = conn.execute("SELECT COUNT(*) FROM signals WHERE status='open'").fetchone()[0]
                proposals = conn.execute("SELECT COUNT(*) FROM proposals WHERE status='proposed'").fetchone()[0]
                experiments = conn.execute("SELECT COUNT(*) FROM experiments WHERE status='open'").fetchone()[0]
                changes = conn.execute("SELECT * FROM changelog ORDER BY id DESC LIMIT 5").fetchall()
        except sqlite3.Error:
            reply("I could not read the memory database.")
            return
        total = sum(row["n"] for row in kinds)
        breakdown = ", ".join("%s %d" % (r["kind"], r["n"]) for r in kinds)
        lines = [
            f"*Memory journey* · {total} active memories" + (f" ({breakdown})" if kinds else ""),
            f"Open: {signals} signals · {proposals} proposals waiting · {experiments} experiments",
            "*Latest memories*",
        ]
        lines += [f"• #{r['id']} [{r['kind']}] {clip(r['content'])} _({r['updated']})_" for r in recent] or ["• (none)"]
        if changes:
            lines.append("*Recent changes*")
            lines += [f"• #{r['id']} {r['ts']} {r['action']} {clip(r['target'], 60)}" + (f" → {clip(r['result'], 50)}" if r["result"] else "")
                      for r in changes]
        lines.append("Details: `/memory`. Change one: `/journey edit <id>` or `/journey delete <id>` (I ask before changing).")
        reply(router.redact("\n".join(lines)))

    # ---- autoprune ------------------------------------------------------------------------------

    def autoprune(args: str, user: str, reply: Reply) -> None:
        word = args.strip().lower().split()
        days = 30
        if word and word[0] in ("on", "off", "later"):
            reply(
                "Friday has no automatic pruning and never deletes on its own, so there is nothing to switch "
                f"`{word[0]}`. `/autoprune` reports what is old. To clean something up, tell me exactly what to delete "
                "and confirm in chat."
            )
            return
        if word and word[0] not in ("status", "dry-run"):
            if not re.fullmatch(r"\d{1,4}", word[0]) or int(word[0]) < 1:
                reply("Use /autoprune [status] or /autoprune <days> (default 30).")
                return
            days = int(word[0])
        elif len(word) > 1 and re.fullmatch(r"\d{1,4}", word[1]) and int(word[1]) >= 1:
            days = int(word[1])
        cutoff = time.time() - days * 86400
        deadline = time.monotonic() + SCAN_BUDGET_SECONDS
        lines = [f"*Prune report (dry run)* · files not touched for {days}+ days. Nothing is deleted."]
        old_total = 0
        partial = False
        for label, rel in PRUNE_TARGETS:
            stats = scan_age(root / rel, cutoff, deadline)
            partial |= stats["partial"]
            if not stats["present"]:
                continue
            old_total += stats["old_bytes"]
            lines.append(
                f"• {label} (`{rel}`): {stats['files']} files, {human_size(stats['bytes'])}; "
                f"{stats['old_files']} old ({human_size(stats['old_bytes'])})"
            )
        lines.append(f"Could free about {human_size(old_total)}." + (" (scan hit its time limit; figures are partial)" if partial else ""))
        lines.append("Never considered: memory, chat history archive, cookies, snapshots. To delete anything, tell me what and confirm.")
        reply("\n".join(lines))

    # ---- worktree -------------------------------------------------------------------------------

    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(root), *arguments], text=True, capture_output=True, timeout=10, check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )

    def worktree(args: str, user: str, reply: Reply) -> None:
        words = args.strip().split()
        action = words[0].lower() if words else "list"
        flags = [w.lower() for w in words[1:]]
        try:
            if action in ("list", "ls") and not flags:
                result = git("worktree", "list")
                if result.returncode:
                    reply("This folder is not a git repository, or git failed.")
                else:
                    reply("*Git worktrees*\n```" + result.stdout.strip() + "```")
            elif action == "prune" and flags in (["--dry-run"], ["-n"], ["dry-run"]):
                result = git("worktree", "prune", "--dry-run", "-v")
                if result.returncode:
                    reply("git could not check worktrees.")
                else:
                    reply("*Dry run:*\n```" + result.stdout.strip() + result.stderr.strip() + "```" if (result.stdout + result.stderr).strip()
                          else "Nothing to prune: no stale worktree records.")
            elif action == "prune" and not flags:
                router.forward_command("worktree", "prune")
            elif action == "new" and len(words) <= 2 and (len(words) == 1 or NAME.fullmatch(words[1])):
                router.forward_command("worktree", " ".join(words))
            else:
                reply("Use /worktree list, /worktree new [name], /worktree prune --dry-run or /worktree prune.")
        except (OSError, subprocess.SubprocessError):
            reply("git is not available or timed out.")

    # ---- kanban ---------------------------------------------------------------------------------

    def kanban(args: str, user: str, reply: Reply) -> None:
        action = args.strip().lower()
        if action not in ("", "show", "board", "list"):
            router.forward_command("kanban", args.strip())
            return
        if not db_path.is_file():
            reply("No backlog yet: the memory database does not exist.")
            return
        try:
            with closing(read_only(db_path)) as conn:
                inbox = conn.execute("SELECT * FROM signals WHERE status='open' ORDER BY id").fetchall()
                proposed = conn.execute("SELECT * FROM proposals WHERE status='proposed' ORDER BY id").fetchall()
                approved = conn.execute("SELECT * FROM proposals WHERE status='approved' ORDER BY id").fetchall()
                running = conn.execute("SELECT * FROM experiments WHERE status='open' ORDER BY id").fetchall()
                done = conn.execute(
                    "SELECT * FROM proposals WHERE status IN ('done','rejected') ORDER BY decided DESC, id DESC LIMIT 5"
                ).fetchall()
        except sqlite3.Error:
            reply("I could not read the backlog.")
            return

        def column(title: str, rows: list[sqlite3.Row], line: Callable[[sqlite3.Row], str]) -> list[str]:
            out = [f"*{title}* ({len(rows)})"]
            out += [f"• {line(row)}" for row in rows[:8]] or ["• (empty)"]
            if len(rows) > 8:
                out.append(f"• …and {len(rows) - 8} more")
            return out

        lines = ["*Friday backlog* _(no separate task board exists; this is signals → proposals → experiments)_"]
        lines += column("Inbox · open signals", inbox, lambda r: f"S#{r['id']} [{r['area']}/{r['severity']}] {clip(r['note'], 90)}")
        lines += column("Proposed · waiting for your decision", proposed, lambda r: f"P#{r['id']} {clip(r['title'], 90)}")
        lines += column("Approved · in progress", approved, lambda r: f"P#{r['id']} {clip(r['title'], 90)}")
        lines += column("Experiments · open", running, lambda r: f"E#{r['id']} {clip(r['title'], 90)}")
        lines += column("Done / rejected · latest", done, lambda r: f"P#{r['id']} [{r['status']}] {clip(r['title'], 80)}")
        lines.append("Change it: `/kanban add <idea>`, `/kanban approve P3`, `/kanban reject P3`. I confirm before anything moves.")
        reply(router.redact("\n".join(lines)))

    return {
        "ops_snapshot": snapshot,
        "ops_export": export,
        "ops_journey": journey,
        "ops_autoprune": autoprune,
        "ops_worktree": worktree,
        "ops_kanban": kanban,
    }
