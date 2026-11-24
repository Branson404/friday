#!/usr/bin/env python3
"""Friday's owner-only Telegram MCP channel."""

from __future__ import annotations

import os
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from channels.slack.commands import CommandRouter
from channels.slack.offline import injection_server
from channels.slack.permissions import SharedVerdicts
from channels.slack.server import MCPServer, VERSION
from channels.telegram.api import OfflineTelegram, TelegramAPI, TelegramTools, owner_id, redactor
from channels.telegram.events import LOGGER, TelegramEvents
from channels.telegram.permissions import TelegramPermissionRelay

NAME = "send_telegram_message"
SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "minLength": 1},
        "reply_to": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
    },
    "required": ["text"],
    "additionalProperties": False,
}


class TelegramMCPServer(MCPServer):
    name = "friday-telegram"
    platform = "Telegram"
    instructions = "Telegram messages from the owner arrive as JSON. Reply with send_telegram_message and follow CLAUDE.md."
    tool_entries = {NAME: {"name": NAME, "description": "Send plain text to the owner's Telegram chat.", "inputSchema": SCHEMA}}
    logger = LOGGER


def main(root: Path = ROOT) -> int:
    os.umask(0o077)
    env = os.environ
    offline = env.get("FRIDAY_OFFLINE") == "1"
    owner = owner_id(env.get("TELEGRAM_ALLOWED_USERS", "") or ("1" if offline else ""))
    redact = redactor(env)
    if offline:
        api = outbox = OfflineTelegram(root / "runtime/telegram_outbox.jsonl", redact)
    else:
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required.")
        api = TelegramAPI(token)
        api.call("getMe")

    mcp = TelegramMCPServer(sys.stdout)
    tools = TelegramTools(api, owner, redact)
    session = env.get("FRIDAY_PERMISSION_SESSION")
    permissions = TelegramPermissionRelay(tools, mcp.notify, shared=SharedVerdicts(root, session) if session else None)
    router = CommandRouter(
        root, version=VERSION, platform="Telegram", redact=redact.text,
        verdict=permissions.command,
        export=lambda path, _title: tools.send_telegram_message(path.read_text(encoding="utf-8")),
    )
    events = TelegramEvents(root / "runtime/telegram.offset", tools, mcp.notify, router, permissions)
    stopped = threading.Event()

    def sweep() -> None:
        while not stopped.wait(1):
            try:
                permissions.expire()
            except BrokenPipeError:
                return
            except Exception:
                LOGGER.warning("Telegram permission expiry check failed")

    def start() -> None:
        threading.Thread(target=sweep, daemon=True).start()
        if not offline:
            threading.Thread(target=events.poll, args=(stopped,), daemon=True).start()
        if env.get("FRIDAY_NOTIFY_ON_START") == "1":
            try:
                tools.send_telegram_message("Friday is online.")
            except Exception:
                pass

    with ExitStack() as cleanup:
        cleanup.callback(stopped.set)
        if offline:
            port = int(env.get("FRIDAY_TELEGRAM_INJECT_PORT") or "8812")
            http = injection_server(port, lambda body: mcp.started.is_set() and events.inject(body), outbox.snapshot)
            threading.Thread(target=http.serve_forever, daemon=True).start()
            cleanup.callback(http.server_close)
            cleanup.callback(http.shutdown)
        try:
            mcp.serve(sys.stdin, tools, permissions, start)
        except BrokenPipeError:
            return 0
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        sys.stderr.write("Friday Telegram startup failed. Check the Telegram channel configuration.\n")
        raise SystemExit(1) from None
