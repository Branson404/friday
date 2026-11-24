#!/usr/bin/env python3
"""Friday's scheduler channel over newline-delimited JSON-RPC on stdio."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import yaml

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from channels.scheduler.runner import JobRunner
from channels.scheduler.schedule import Scheduler

LEGACY_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", LEGACY_PROTOCOL, "2025-11-25"}
INSTRUCTIONS = (
    "Scheduler channel events contain a job prompt. Follow CLAUDE.md and only deliver a "
    "non-silent result. Use list_schedules to check the job's delivery target. "
    "For deliver: telegram, use the send_telegram_message tool. "
    "Manage jobs in config/schedule.yaml."
)
TOOL_ARGUMENTS = {
    "list_schedules": ("List loaded jobs and delivery settings.", {}),
    "reload_schedules": ("Reload config/schedule.yaml immediately.", {}),
    "run_job_now": ("Start an enabled job without waiting for its schedule.", {"id": "string"}),
    "set_job_enabled": ("Persist an enabled flag in config/schedule.yaml.", {
        "id": "string", "enabled": "boolean",
    }),
}
TOOLS = [
    {
        "name": name, "description": description,
        "inputSchema": {
            "type": "object", "properties": {key: {"type": kind} for key, kind in args.items()},
            "required": list(args), "additionalProperties": False,
        },
    }
    for name, (description, args) in TOOL_ARGUMENTS.items()
]
LOG = logging.getLogger(__name__)


class Server:
    def __init__(
        self, root: Path, offline: bool, stdout: TextIO,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.stdout = stdout
        self.now = now
        self.write_lock = threading.Lock()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.runner = JobRunner(root, offline, self.notify, now=now)
        self.scheduler = Scheduler(root / "config/schedule.yaml", self.runner.start)
        self.clock: threading.Thread | None = None
        self.initializing = False

    def send(self, message: dict[str, Any]) -> None:
        with self.write_lock:
            if not self.closed.is_set():
                self.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                self.stdout.flush()

    def notify(self, content: str, meta: dict[str, str]) -> None:
        if self.ready.is_set():
            self.send({
                "method": "notifications/claude/channel",
                "params": {"content": content, "meta": meta},
            })

    def _tick(self) -> None:
        try:
            self.scheduler.tick(self.now())
        except OSError as exc:
            LOG.error("Scheduler dispatch failed (%s)", type(exc).__name__)

    def _watch(self) -> None:
        while not self.closed.wait(1):
            self._tick()

    def close(self) -> None:
        self.closed.set()
        if self.clock is not None:
            self.clock.join()
        self.runner.close()

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        args = params.get("arguments", {})
        is_error = False
        try:
            if not isinstance(name, str) or name not in TOOL_ARGUMENTS:
                raise ValueError("Unknown scheduler tool")
            _, types = TOOL_ARGUMENTS[name]
            if not isinstance(args, dict) or args.keys() != types.keys() or any(
                type(args[key]) is not {"string": str, "boolean": bool}[kind]
                for key, kind in types.items()
            ):
                raise ValueError("Invalid tool arguments")
            if name == "list_schedules":
                result = {"jobs": self.scheduler.list_jobs()}
            elif name == "reload_schedules":
                result = {"jobs": self.scheduler.reload(self.now())}
            elif name == "run_job_now":
                result = {"id": args["id"], "status": self.scheduler.run_now(args["id"], self.now())}
            else:
                result = self.scheduler.set_enabled(args["id"], args["enabled"], self.now())
            text = json.dumps(result, ensure_ascii=False)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            is_error = True
            text = str(exc) if type(exc) is ValueError else "Could not read or update the schedule"
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    def handle(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self.send({"id": None, "error": {"code": -32600, "message": "Invalid request"}})
            return
        method = message.get("method")
        if "id" not in message:
            if method == "notifications/initialized" and self.initializing and not self.ready.is_set():
                self.ready.set()
                self._tick()
                self.clock = threading.Thread(target=self._watch, name="schedule-clock", daemon=True)
                self.clock.start()
            return

        request_id, params = message["id"], message.get("params", {})
        if not isinstance(params, dict):
            self.send({"id": request_id, "error": {"code": -32602, "message": "Invalid params"}})
            return
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str) or version not in SUPPORTED_PROTOCOLS:
                version = LEGACY_PROTOCOL
            self.initializing = True
            result = {
                "protocolVersion": version,
                "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
                "serverInfo": {"name": "friday-scheduler", "version": "1.0.0"},
                "instructions": f"{INSTRUCTIONS} For deliver: dm, use " + (
                    "send_slack_message." if self.runner.slack_enabled else "send_telegram_message."
                ),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call" and self.ready.is_set():
            result = self._call_tool(params)
        else:
            self.send({"id": request_id, "error": {"code": -32601, "message": "Method not found"}})
            return
        self.send({"id": request_id, "result": result})

    def serve(self, stdin: TextIO) -> None:
        try:
            for line in stdin:
                try:
                    message = json.loads(line)
                except ValueError:
                    self.send({"id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                self.handle(message)
        finally:
            self.close()


def _terminate(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="scheduler %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _terminate)
    server = Server(ROOT, os.environ.get("FRIDAY_OFFLINE") == "1", sys.stdout)
    try:
        server.serve(sys.stdin)
    except BrokenPipeError:
        # The supervisor closed the channel during shutdown.
        pass


if __name__ == "__main__":
    main()
