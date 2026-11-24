#!/usr/bin/env python3
"""Supervise the single interactive Friday session and its local control socket."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from friday_config import (
    ROOT, ConfigError, Runtime, Transcript, active_channels, build_command, build_env, find_claude,
    find_codex, generate_mcp_config, guard_enabled, load_runtime, newest_transcript,
)
from friday_terminal import Terminal

MIN_BACKOFF = 5.0
MAX_BACKOFF = 300.0
QUICK_EXIT = 20.0
TYPE_DELAY = 0.4
POLL_INTERVAL = 0.1
STALE_MENU_SECONDS = 60.0  # a menu with nothing to decide, left open this long, is closed with Escape
MAX_REQUEST = 16_384
NO_CONVERSATION = re.compile(r"no\s+conversation\s+found", re.IGNORECASE)
LOG = logging.getLogger("fridayd")


class Backoff:
    def __init__(self) -> None:
        self.delay = MIN_BACKOFF

    def after_exit(self, age: float) -> float:
        if age >= QUICK_EXIT:
            self.delay = MIN_BACKOFF
            return self.delay
        delay = self.delay
        self.delay = min(MAX_BACKOFF, delay * 2)
        return delay


class BridgeProcess:
    def __init__(self, command: list[str], root: Path, env: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            command, cwd=root, env=env, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        )
        self.pid = self.process.pid
        self.started = time.monotonic()

    def poll(self) -> int | None:
        return self.process.poll()

    def signal_group(self, signum: int) -> None:
        try:
            os.killpg(self.pid, signum)
        except ProcessLookupError:
            pass


class Supervisor:
    def __init__(self, root: Path, offline: bool, stub: Path | None, codex_stub: Path | None = None) -> None:
        self.root = root
        self.run_dir = root / "runtime"
        self.offline = offline
        self.stub = stub
        self.codex_stub = codex_stub
        self.runtime = Runtime()
        self.guard_on = False
        self.channels: tuple[str, ...] = ()
        self.terminal: Terminal | None = None
        self.bridge: BridgeProcess | None = None
        self.resume_from: Transcript | None = None
        self.skip_transcript: Transcript | None = None
        self.restarts = 0
        self.started = False
        self.backoff = Backoff()
        self.retry_at = 0.0
        self.restart: bool | None = None
        self.pending_fresh = False
        self.stopping = False
        self.screen = ""
        self.typing = False
        self.escapes = 0
        self.menu_since: float | None = None
        self.compacted_day = None
        self.compacted_times: set[str] = set()

    def spawn(self, *, fresh: bool = False) -> None:
        runtime = load_runtime(self.root / "config/runtime.json")
        env = build_env(self.root, offline=self.offline, provider=runtime.provider)
        channels = active_channels(env)
        resume = None
        if runtime.provider == "codex":
            executable = find_codex(env, self.codex_stub, offline=self.offline)
        else:
            if self.offline and self.stub is None:
                raise ConfigError("offline mode with provider claude requires --claude-bin")
            executable = find_claude(env, self.stub)
            state_dir = Path(env["CLAUDE_CONFIG_DIR"])
            state_dir.mkdir(mode=0o700, exist_ok=True)
            transcript = newest_transcript(self.root, state_dir)
            if fresh and transcript:
                self.skip_transcript = transcript
            resume = transcript if transcript != self.skip_transcript else None
        Path(env["TMPDIR"]).mkdir(mode=0o700, exist_ok=True)
        generate_mcp_config(self.root, channels)
        command = build_command(
            executable, self.root, runtime, resume=resume is not None, channels=channels, offline=self.offline,
        )
        if runtime.provider == "codex":
            if fresh:
                (self.run_dir / "codex-session").unlink(missing_ok=True)
            self.bridge = process = BridgeProcess(command, self.root, env)
        else:
            self.terminal = process = Terminal(command, self.root, env, channels=channels)
        self.channels = channels
        self.runtime = runtime
        self.guard_on = guard_enabled(self.root)  # decided at launch; changing it needs a restart
        self.resume_from = resume
        self.restarts += int(self.started)
        self.started = True
        self.save_screen("")
        LOG.info("started %s pid=%d", "Codex" if runtime.provider == "codex" else "Claude Code", process.pid)

    def save_screen(self, screen: str) -> None:
        target = self.run_dir / "screen.txt"
        if self.screen == screen and target.exists():
            return
        pending = self.run_dir / ".screen.tmp"
        fd = os.open(pending, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(screen)
        pending.replace(target)
        self.screen = screen

    async def retire(self) -> int | None:
        process = self.terminal or self.bridge
        self.terminal = self.bridge = None
        if process is None:
            return None
        try:
            process.signal_group(signal.SIGTERM)
            deadline = time.monotonic() + 4.0
            while process.poll() is None and time.monotonic() < deadline:
                await asyncio.sleep(POLL_INTERVAL)
            process.signal_group(signal.SIGKILL)
            while (code := process.poll()) is None:
                await asyncio.sleep(POLL_INTERVAL)
            return code
        finally:
            if isinstance(process, Terminal):
                process.close()

    def defer(self, age: float) -> None:
        delay = self.backoff.after_exit(age)
        self.retry_at = time.monotonic() + delay
        LOG.info("next provider spawn in %.0f s", delay)

    def try_spawn(self) -> None:
        try:
            self.spawn(fresh=self.pending_fresh)
            self.pending_fresh = False
        except ConfigError as error:
            LOG.error("%s", error)
            self.defer(0)
        except OSError as error:
            LOG.error("could not spawn provider (errno %s)", error.errno)
            self.defer(0)

    async def tick(self) -> None:
        now = time.monotonic()
        if self.restart is not None:
            self.pending_fresh = self.pending_fresh or self.restart
            self.restart = None
            await self.retire()
            if not self.stopping and self.restart is None:
                self.try_spawn()
            return
        terminal = self.terminal
        process = terminal or self.bridge
        if process is None:
            if now >= self.retry_at:
                self.try_spawn()
            return
        if terminal is not None:
            terminal.read_output()
        code = process.poll()
        if code is not None or (terminal is not None and terminal.eof):
            if terminal is not None:
                terminal.read_output()
                self.save_screen(terminal.screen())
            age = now - process.started
            code = await self.retire()
            LOG.info("%s exited (status %s, uptime %.1f s)", self.runtime.provider, code, age)
            if self.resume_from and age < QUICK_EXIT and (
                code not in (0, None) or NO_CONVERSATION.search(self.screen)
            ):
                self.pending_fresh = True
                LOG.info("continuation failed, retrying with a fresh session")
            self.defer(age)
            return
        if terminal is None:
            return
        self.save_screen(terminal.screen())
        for dialog in terminal.answer_startup(now):
            LOG.info("accepted startup dialog: %s", dialog)
        self.release_stale_menu(now, terminal)
        self.maybe_compact(datetime.now(self.runtime.tz), terminal)

    def release_stale_menu(self, now: float, terminal: Terminal) -> None:
        """Channel messages queue behind a full-screen menu such as /mcp; close one that nobody is using."""
        if self.typing or not terminal.menu_without_decision():
            self.menu_since = None
            return
        if self.menu_since is None:
            self.menu_since = now
        elif now - self.menu_since >= STALE_MENU_SECONDS and terminal.write(b"\x1b"):
            LOG.info("closed a menu that hid the input for %.0f s", now - self.menu_since)
            self.menu_since = None

    def maybe_compact(self, now: datetime, terminal: Terminal) -> None:
        if not self.runtime.compact_at:
            return
        if self.compacted_day != now.date():
            self.compacted_day = now.date()
            self.compacted_times.clear()
        minute = now.strftime("%H:%M")
        if (
            minute in self.runtime.compact_at and minute not in self.compacted_times
            and not self.typing and terminal.input_state() == "idle"
        ):
            self.compacted_times.add(minute)
            asyncio.create_task(self.compact())

    async def compact(self) -> None:
        response = await self.type_text(b"/compact", idle_only=True)
        if response.get("ok"):
            LOG.info("submitted scheduled /compact")

    async def type_text(self, text: bytes, *, idle_only: bool = False) -> dict[str, Any]:
        if self.runtime.provider == "codex":
            return {"ok": False, "error": "Codex accepts prompts from messaging channels"}
        terminal = self.terminal
        if terminal is None:
            return {"ok": False, "error": "Claude is not running"}
        if self.typing or self.restart is not None or self.stopping:
            return {"ok": False, "error": "Claude input is busy"}
        terminal.read_output()
        state = terminal.input_state()
        if state == "blocked" or (idle_only and state != "idle"):
            return {"ok": False, "error": "Claude input is unavailable"}
        self.typing = True
        escapes = self.escapes
        try:
            if terminal.write(b"\x15") and terminal.write(text):
                await asyncio.sleep(TYPE_DELAY)
                if (
                    self.terminal is terminal and self.escapes == escapes
                    and not self.stopping and self.restart is None
                ):
                    terminal.read_output()
                    state = terminal.input_state()
                    if state != "blocked" and not (idle_only and state == "busy") and terminal.write(b"\r"):
                        return {"ok": True}
            return {"ok": False, "error": "Claude input was interrupted"}
        finally:
            self.typing = False

    def status(self) -> dict[str, Any]:
        process = self.terminal or self.bridge
        settings = self.runtime.codex if self.runtime.provider == "codex" else self.runtime
        return {
            "ok": True,
            "pid": process.pid if process else None,
            "uptime": round(time.monotonic() - process.started, 3) if process else 0,
            "restarts": self.restarts,
            "provider": self.runtime.provider,
            "model": settings.model,
            "effort": settings.effort,
            "guard": "on" if self.guard_on else "off",
            "channels": list(self.channels) if process else [],
            "retry_in": round(max(0.0, self.retry_at - time.monotonic()), 3) if not process else 0,
        }

    async def control(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"ok": False, "error": "expected a JSON object"}
        command = request.get("cmd")
        if command == "status":
            return self.status()
        if command == "screen":
            return {"ok": True, "screen": self.screen}
        if command == "stop":
            self.stopping = True
            return {"ok": True}
        if command == "restart":
            fresh = request.get("fresh", False)
            if not isinstance(fresh, bool):
                return {"ok": False, "error": "fresh must be a boolean"}
            if self.stopping:
                return {"ok": False, "error": "supervisor is stopping"}
            self.restart = bool(self.restart or fresh)
            return {"ok": True}
        if command == "esc":
            if self.runtime.provider == "codex":
                return {"ok": False, "error": "Codex has no live interrupt"}
            self.escapes += 1
            if self.terminal and self.terminal.write(b"\x1b"):
                return {"ok": True}
            return {"ok": False, "error": "Claude input is unavailable"}
        if command == "type":
            text = request.get("text")
            if isinstance(text, str) and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", text):
                encoded = text.encode("utf-8")
                if 0 < len(encoded) <= 4000:
                    return await self.type_text(encoded)
            return {"ok": False, "error": "text must be one nonempty line of at most 4000 UTF-8 bytes"}
        return {"ok": False, "error": "unknown command"}

    async def client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=3)
                request = json.loads(line) if line.endswith(b"\n") else None
                response = await self.control(request)
            except (ValueError, RecursionError, TimeoutError):
                response = {"ok": False, "error": "invalid newline-delimited JSON request"}
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()

    async def serve(self) -> None:
        path = self.run_dir / "ctl.sock"
        try:
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ConfigError("runtime/ctl.sock exists and is not a socket")
            path.unlink()
        except FileNotFoundError:
            pass
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, setattr, self, "stopping", True)
        server = await asyncio.start_unix_server(self.client, path=path, limit=MAX_REQUEST)
        try:
            path.chmod(0o600)
            async with server:
                self.spawn()
                while not self.stopping:
                    await self.tick()
                    await asyncio.sleep(POLL_INTERVAL)
        finally:
            await self.retire()
            path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Friday workspace directory")
    parser.add_argument("--claude-bin", type=Path, help="fake executable for FRIDAY_OFFLINE=1")
    parser.add_argument("--codex-bin", type=Path, help="fake executable for FRIDAY_OFFLINE=1")
    args = parser.parse_args()
    offline = os.environ.get("FRIDAY_OFFLINE") == "1"
    if offline and args.claude_bin is None and args.codex_bin is None:
        parser.error("offline mode requires --claude-bin or --codex-bin")
    if not offline and (args.claude_bin is not None or args.codex_bin is not None):
        parser.error("--claude-bin and --codex-bin are reserved for offline tests")
    root = args.root.resolve()
    os.umask(0o077)
    handler = None
    try:
        run_dir = root / "runtime"
        run_dir.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(run_dir / "fridayd.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ConfigError("fridayd is already running") from None
            logs = root / "logs"
            logs.mkdir(mode=0o700, exist_ok=True)
            handler = RotatingFileHandler(logs / "fridayd.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            LOG.addHandler(handler)
            LOG.setLevel(logging.INFO)
            asyncio.run(Supervisor(root, offline, args.claude_bin, args.codex_bin).serve())
    except (ConfigError, OSError) as error:
        message = str(error) if isinstance(error, ConfigError) else f"system error (errno {error.errno})"
        if handler:
            LOG.error("%s", message)
        print(f"fridayd: {message}", file=sys.stderr)
        return 1
    finally:
        if handler:
            LOG.removeHandler(handler)
            handler.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
