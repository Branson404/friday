#!/usr/bin/env python3
"""Friday's owner-only Slack MCP channel. Launch with the project Python."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from channels.slack.events import SlackEvents
from channels.slack.offline import injection_server
from channels.slack.permissions import PermissionRelay, PermissionState, SharedVerdicts
from channels.slack.transport import LOGGER, OfflineSlack, Redactor, SlackTools

VERSION = "1.0.0"
OWNER_DM = "D0OWNERDM"  # offline/test placeholder; live runs use SLACK_OWNER_DM or conversations.open
INSTRUCTIONS = "Slack events from the owner arrive as JSON; reply with send_slack_message; follow CLAUDE.md"
LEGACY_VERSION = "2025-06-18"
PROTOCOL_VERSIONS = {LEGACY_VERSION, "2025-11-25", "2025-03-26", "2024-11-05"}
PERMISSION_REQUEST = "notifications/claude/channel/permission_request"


def tool(
    name: str, description: str, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict:
    properties = {field: {"type": "string", "minLength": 1} for field in (*required, *optional)}
    if "limit" in properties:
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = {
    entry["name"]: entry
    for entry in (
        tool("send_slack_message", "Send Slack mrkdwn. Defaults to the owner DM.", ("text",), ("channel", "thread_ts")),
        tool("read_slack_thread", "Read messages in a Slack thread.", ("channel", "ts"), ("limit",)),
        tool("add_reaction", "Add a named emoji reaction to a Slack message.", ("channel", "ts", "name")),
        tool("upload_file", "Upload a workspace file. Defaults to the owner DM.", ("path",), ("channel", "title")),
        tool("edit_slack_message", "Edit a message Friday posted.", ("channel", "ts", "text")),
    )
}


class MCPServer:
    name = "friday-slack"
    platform = "Slack"
    instructions = INSTRUCTIONS
    tool_entries = TOOLS
    logger = LOGGER

    def __init__(self, output: TextIO) -> None:
        self.output = output
        self.lock = threading.Lock()
        self.started = threading.Event()

    def send(self, body: dict) -> None:
        with self.lock:
            self.output.write(json.dumps({"jsonrpc": "2.0", **body}, ensure_ascii=True) + "\n")
            self.output.flush()

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.send({"method": method, "params": params})

    def error(self, request_id: Any, code: int, message: str) -> None:
        self.send({"id": request_id, "error": {"code": code, "message": message}})

    def serve(
        self,
        lines: Iterable[str],
        tools: Any,
        permissions: PermissionState,
        start: Callable[[], None],
    ) -> None:
        initialized = False
        for line in lines:
            try:
                message = json.loads(line)
            except ValueError:
                self.error(None, -32700, "Parse error")
                continue
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                self.error(None, -32600, "Invalid request")
                continue
            method = message.get("method")
            params = message.get("params", {})
            if "id" not in message:
                if method == "notifications/initialized" and initialized and not self.started.is_set():
                    self.started.set()
                    start()
                elif method == PERMISSION_REQUEST and self.started.is_set() and isinstance(params, dict):
                    permissions.request(params)
                continue

            request_id = message["id"]
            if not isinstance(params, dict):
                self.error(request_id, -32602, "Invalid params")
                continue
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if isinstance(requested, str) and requested in PROTOCOL_VERSIONS else LEGACY_VERSION
                result = {
                    "protocolVersion": version,
                    "serverInfo": {"name": self.name, "version": VERSION},
                    "capabilities": {
                        "tools": {},
                        "experimental": {"claude/channel": {}, "claude/channel/permission": {}},
                    },
                    "instructions": self.instructions,
                }
                initialized = True
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(self.tool_entries.values())}
            elif method == "tools/call":
                result = self.call_tool(tools, params)
            else:
                self.error(request_id, -32601, "Method not found")
                continue
            self.send({"id": request_id, "result": result})

    @classmethod
    def call_tool(cls, tools: Any, params: dict[str, Any]) -> dict:
        name = params.get("name")
        arguments = params.get("arguments", {})
        entry = cls.tool_entries.get(name) if isinstance(name, str) else None
        if entry is None:
            return tool_error(f"Unknown {cls.platform} tool.")
        schema = entry["inputSchema"]
        if not isinstance(arguments, dict) or not valid_arguments(schema, arguments):
            return tool_error(f"Invalid {cls.platform} tool arguments.")
        try:
            result = getattr(tools, name)(**arguments)
        except ValueError as exc:
            return tool_error(tools.redact.text(str(exc)))
        except Exception:
            cls.logger.warning("%s tool failed (%s)", cls.platform, name)
            return tool_error(f"{cls.platform} operation failed.")
        response = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=True)}]}
        if "error" in result:
            response["isError"] = True
        return response


def valid_arguments(schema: dict, arguments: dict) -> bool:
    properties = schema["properties"]
    if not set(schema["required"]) <= arguments.keys() <= properties.keys():
        return False
    for field, value in arguments.items():
        rule = properties[field]
        if rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                return False
        elif not isinstance(value, str) or not value.strip():
            return False
    return True


def tool_error(message: str) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def configure_logging(root: Path) -> None:
    directory = root / "logs"
    directory.mkdir(exist_ok=True)
    handler = RotatingFileHandler(directory / "slack.log", maxBytes=1_000_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def main(root: Path = ROOT) -> int:
    os.umask(0o077)
    configure_logging(root)
    offline = os.environ.get("FRIDAY_OFFLINE") == "1"
    owner = os.environ.get("SLACK_ALLOWED_USERS", "").strip() or ("owner" if offline else "")
    if not owner or not owner.isascii() or not owner.isalnum():
        LOGGER.error("SLACK_ALLOWED_USERS must contain a single owner ID")
        return 1
    notification = os.environ.get("FRIDAY_NOTIFY_ON_START") == "1"
    bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
    app_token = os.environ.get("SLACK_APP_TOKEN", "")
    redact = Redactor((bot_token, app_token, os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")))
    mcp = MCPServer(sys.stdout)

    with ExitStack() as cleanup:
        start_socket: Callable[[], None] | None = None
        if offline:
            outbox = OfflineSlack(root / "runtime/outbox.jsonl", redact)
            client = outbox
        else:
            if not bot_token or not app_token:
                LOGGER.error("Slack bot and app tokens must be set")
                return 1
            from slack_sdk.socket_mode import SocketModeClient
            from slack_sdk.web import WebClient

            sdk_logger = logging.getLogger("friday.slack.sdk")
            sdk_logger.disabled = True
            client = WebClient(token=bot_token, logger=sdk_logger, timeout=10)
            socket_client = SocketModeClient(
                app_token=app_token, web_client=client, logger=sdk_logger, concurrency=1
            )
            workers = cleanup.enter_context(ThreadPoolExecutor(max_workers=4))
            cleanup.callback(socket_client.close)
            start_socket = socket_client.connect

        dm_channel = OWNER_DM
        if not offline:
            dm_channel = os.environ.get("SLACK_OWNER_DM", "").strip() or client.conversations_open(users=owner)["channel"]["id"]
        tools = SlackTools(client, root, dm_channel, redact, webhook=outbox.webhook if offline else None)
        session = os.environ.get("FRIDAY_PERMISSION_SESSION")
        shared = SharedVerdicts(root, session) if session else None
        permissions = PermissionRelay(client, owner, dm_channel, mcp.notify, redact, shared=shared)
        events = SlackEvents(root, owner, VERSION, tools, permissions, mcp.notify)

        if offline:
            port = int(os.environ.get("FRIDAY_INJECT_PORT") or "8811")
            http = injection_server(port, lambda body: mcp.started.is_set() and events.inject(body), outbox.snapshot)
            http_thread = threading.Thread(target=http.serve_forever, daemon=True)
            http_thread.start()
            cleanup.callback(http.server_close)
            cleanup.callback(http.shutdown)
        else:
            socket_client.socket_mode_request_listeners.append(
                socket_listener(events, workers, mcp.started)
            )

        stopped = threading.Event()

        def sweep() -> None:
            while not stopped.wait(1):
                try:
                    permissions.expire()
                except BrokenPipeError:
                    return
                except Exception:
                    LOGGER.warning("Slack permission expiry check failed")

        expiry_thread = threading.Thread(target=sweep, name="slack-permission-expiry", daemon=True)
        expiry_thread.start()
        cleanup.callback(stopped.set)

        def start() -> None:
            if start_socket is not None:
                start_socket()
            LOGGER.info("Slack channel ready (%s)", "offline" if offline else "Socket Mode")
            if notification:
                try:
                    tools.send_slack_message("Friday is online.")
                except Exception:
                    LOGGER.warning("Startup DM failed")

        try:
            mcp.serve(sys.stdin, tools, permissions, start)
        except BrokenPipeError:
            return 0
        except Exception:
            LOGGER.error("Slack MCP server stopped after an error")
            return 1
    return 0


def socket_listener(
    events: SlackEvents, workers: ThreadPoolExecutor, ready: threading.Event
) -> Callable[[Any, Any], None]:
    def dispatch(request: Any) -> None:
        try:
            events.envelope(request.type, request.envelope_id, request.payload)
        except Exception:
            LOGGER.warning("Slack envelope handling failed")

    def receive(socket_client: Any, request: Any) -> None:
        # Acknowledge first: Slack redelivers an unacknowledged envelope and shows a slash command an
        # operation_timeout error after 3 s. A slash command that arrives before the channel is ready
        # gets an ephemeral note in its acknowledgement instead of silence.
        response: dict[str, Any] = {"envelope_id": request.envelope_id}
        if request.type == "slash_commands" and not ready.is_set():
            response["payload"] = {"response_type": "ephemeral", "text": "Friday is starting. Try again in a moment."}
        try:
            socket_client.send_socket_mode_response(response)
        except Exception:
            LOGGER.warning("Slack envelope ACK failed")
        if ready.is_set():
            workers.submit(dispatch, request)

    return receive


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError):
        sys.stderr.write("Friday Slack startup failed. Check the Slack channel configuration.\n")
        raise SystemExit(1) from None
