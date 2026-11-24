#!/usr/bin/env python3
"""Bridge Friday's MCP channels to a single Codex conversation."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import os
import re
import shutil
import signal
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

from friday_config import CHANNELS, MESSAGING_CHANNELS, ROOT, guard_enabled, load_runtime
from friday_providers import CodexSettings, ConfigError, codex_agent_message, codex_exec_command

LOG = logging.getLogger("friday-codex")
CHANNEL_METHOD = "notifications/claude/channel"
PROTOCOL_VERSION = "2025-06-18"
REQUEST_TIMEOUT = 20
LINE_LIMIT = 8 * 1024 * 1024
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
BASE_ENV = ("HOME", "PATH", "LANG", "TERM", "TMPDIR")
FIRST_PROMPT = (
    "Friday is running under Codex. Follow the operating manual above. The bridge delivers your "
    "final answer to the originating channel. Write the reply as your final answer. "
    "For a scheduled task with nothing to deliver, return exactly [SILENT]."
)


@dataclass(frozen=True)
class Notification:
    source: str
    content: str
    meta: dict


def object_from_json(data: str | bytes) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.communicate(), timeout=2)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()


class Channel:
    def __init__(
        self, name: str, process: asyncio.subprocess.Process, queue: asyncio.Queue[Notification],
    ) -> None:
        self.name = name
        self.process = process
        self.queue = queue
        self.ids = itertools.count(1)
        self.pending: dict[int, asyncio.Future[dict]] = {}

    async def read(self) -> None:
        async for line in self.process.stdout:
            message = object_from_json(line)
            request_id = message.get("id")
            if type(request_id) is int and (future := self.pending.get(request_id)) and not future.done():
                future.set_result(message)
            elif message.get("method") == CHANNEL_METHOD and "id" not in message:
                params = message.get("params")
                if isinstance(params, dict) and isinstance(params.get("content"), str):
                    meta = params.get("meta")
                    self.queue.put_nowait(Notification(
                        self.name, params["content"], meta if isinstance(meta, dict) else {},
                    ))
        raise ConfigError(f"{self.name} MCP connection closed")

    async def write(self, message: dict) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict) -> dict:
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await self.write({"id": request_id, "method": method, "params": params})
                message = await future
        finally:
            self.pending.pop(request_id, None)
        result = message.get("result")
        if not isinstance(result, dict) or "error" in message or result.get("isError"):
            raise ConfigError(f"{self.name} MCP {method} failed")
        return result

    async def initialize(self) -> None:
        await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "friday-codex", "version": "1.0.0"},
        })
        await self.write({"method": "notifications/initialized"})
        await self.request("tools/list", {})

    async def reply(self, notification: Notification, text: str) -> None:
        args = {"text": text}
        if self.name == notification.source:
            content = object_from_json(notification.content)
            if self.name == "friday-slack":
                for key in ("channel", "thread_ts"):
                    value = notification.meta.get(key, content.get(key))
                    if isinstance(value, str) and value:
                        args[key] = value
            else:
                message_id = notification.meta.get("message_id", content.get("message_id"))
                if isinstance(message_id, str) and re.fullmatch(r"[0-9]{1,19}", message_id):
                    message_id = int(message_id)
                if type(message_id) is int and 0 < message_id < 2**63:
                    args["reply_to"] = message_id
        platform = self.name.removeprefix("friday-")
        await self.request("tools/call", {"name": f"send_{platform}_message", "arguments": args})


class Conversation:
    def __init__(self, root: Path, executable: str, settings: CodexSettings) -> None:
        self.root = root
        self.executable = executable
        self.settings = settings
        self.sandbox = "workspace-write" if guard_enabled(root) else None
        self.path = root / "runtime/codex-session"
        try:
            saved = self.path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            saved = ""
        self.session = saved if SESSION_ID.fullmatch(saved) else None

    def save_session(self, session: str) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(session + "\n")
                handle.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
        self.session = session

    async def turn(self, prompt: str) -> str:
        if self.session is None:
            manual = (self.root / "CLAUDE.md").read_text(encoding="utf-8")
            prompt = f"{manual}\n\n{FIRST_PROMPT}\n\n{prompt}"
        command = codex_exec_command(
            self.executable, self.root, self.settings, prompt, sandbox=self.sandbox, session=self.session,
        )
        process = await asyncio.create_subprocess_exec(
            *command, cwd=self.root, env=base_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=LINE_LIMIT,
        )
        answer = ""
        try:
            async for line in process.stdout:
                event = object_from_json(line)
                if event.get("type") == "thread.started":
                    session = event.get("thread_id")
                    if isinstance(session, str) and SESSION_ID.fullmatch(session) and session != self.session:
                        self.save_session(session)
                elif (message := codex_agent_message(event)) is not None:
                    answer = message
            if await process.wait():
                raise ConfigError("Codex turn failed")
        finally:
            await stop_process(process)
        return answer


def base_env() -> dict[str, str]:
    return {key: os.environ[key] for key in BASE_ENV if key in os.environ}


async def open_channel(
    root: Path, name: str, entry: dict, queue: asyncio.Queue[Notification],
) -> Channel:
    def expand(value: str) -> str:
        return VARIABLE.sub(lambda match: os.environ.get(match[1], ""), value)

    try:
        command = [expand(entry["command"]), *(expand(arg) for arg in entry.get("args", []))]
        env = base_env() | {key: expand(value) for key, value in entry.get("env", {}).items()}
        if cache := os.environ.get("FRIDAY_CODEX_MODELS_CACHE"):
            env["FRIDAY_CODEX_MODELS_CACHE"] = cache
        process = await asyncio.create_subprocess_exec(
            *command, cwd=root, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=LINE_LIMIT,
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise ConfigError(f"could not start {name} MCP server") from None
    return Channel(name, process, queue)


async def bridge(root: Path, executable: str) -> None:
    config = object_from_json((root / "runtime/mcp.generated.json").read_bytes())
    entries = config.get("mcpServers")
    if not isinstance(entries, dict):
        raise ConfigError("runtime/mcp.generated.json must define the Friday MCP servers")
    queue: asyncio.Queue[Notification] = asyncio.Queue()
    channels: dict[str, Channel] = {}
    conversation = Conversation(root, executable, load_runtime(root / "config/runtime.json").codex)
    async with AsyncExitStack() as stack, asyncio.TaskGroup() as tasks:
        for name, entry in entries.items():
            if name not in CHANNELS:
                continue
            if not isinstance(entry, dict) or entry.get("type", "stdio") != "stdio":
                raise ConfigError(f"{name} must use MCP stdio")
            channel = await open_channel(root, name, entry, queue)
            stack.push_async_callback(stop_process, channel.process)
            tasks.create_task(channel.read())
            channels[name] = channel
        default = next((channel for name, channel in channels.items() if name in MESSAGING_CHANNELS), None)
        if default is None:
            raise ConfigError("the Codex bridge requires a messaging channel")
        for channel in channels.values():
            await channel.initialize()
        while True:
            notification = await queue.get()
            scheduled = notification.source == "friday-scheduler"
            target = default if scheduled else channels[notification.source]
            try:
                answer = await conversation.turn(notification.content)
                if answer.strip() and not (scheduled and answer == "[SILENT]"):
                    await target.reply(notification, answer)
            except (ConfigError, OSError, ValueError, TimeoutError):
                LOG.error("Could not complete the turn or deliver its reply via %s", target.name)


async def run(root: Path, executable: str) -> None:
    task = asyncio.create_task(bridge(root, executable))
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--codex-bin", type=Path, help="fake executable for FRIDAY_OFFLINE=1")
    args = parser.parse_args()
    offline = os.environ.get("FRIDAY_OFFLINE") == "1"
    if offline != (args.codex_bin is not None):
        parser.error("offline mode requires --codex-bin, which is reserved for offline tests")
    executable = shutil.which(str(args.codex_bin.resolve()) if offline else "codex")
    if executable is None:
        parser.error("Codex executable is missing or cannot be executed")
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(run(args.root.resolve(), executable))
    except (ExceptionGroup, ConfigError, OSError, ValueError):
        LOG.error("Codex bridge stopped because its configuration or an MCP connection failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
