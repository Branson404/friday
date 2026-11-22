"""Relay Claude Code permission requests to the owner for a single verdict."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .transport import LOGGER, Redactor, SlackClient

TTL = 10 * 60
REQUEST_ID = re.compile(r"[a-km-z]{5}")
ACTION = re.compile(r"friday_permission_(allow|deny)_([a-km-z]{5})")
VERDICT_METHOD = "notifications/claude/channel/permission"


@dataclass
class Pending:
    expires_at: float
    message_ts: str | None = None
    message_status: str | None = None


class PermissionRelay:
    def __init__(
        self,
        client: SlackClient,
        owner: str,
        dm_channel: str,
        notify: Callable[[str, dict[str, Any]], None],
        redact: Redactor,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.client = client
        self.owner = owner
        self.dm_channel = dm_channel
        self.notify = notify
        self.redact = redact
        self.clock = clock
        self.now = now
        self.lock = threading.Lock()
        self.pending: dict[str, Pending] = {}
        self.completed: dict[str, float] = {}

    def request(self, params: dict[str, Any]) -> None:
        request_id = params.get("request_id")
        if not isinstance(request_id, str) or REQUEST_ID.fullmatch(request_id) is None:
            return
        with self.lock:
            if request_id in self.pending or request_id in self.completed:
                return
            permission = Pending(self.clock() + TTL)
            self.pending[request_id] = permission

        details = [
            ("Tool", params.get("tool_name") or "Unknown tool", 160),
            ("Description", params.get("description"), 650),
            ("Input preview", params.get("input_preview"), 800),
        ]
        lines = []
        for label, value, limit in details:
            if value is None:
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True)
            text = self.redact.text(text)
            lines.append(f"{label}: {text[:limit]}{'…' if len(text) > limit else ''}")
        blocks = [
            {
                "type": "section",
                "text": {"type": "plain_text", "text": "\n".join(lines)},
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": label},
                        "style": style,
                        "action_id": f"friday_permission_{behavior}_{request_id}",
                        "value": request_id,
                    }
                    for behavior, label, style in (
                        ("allow", "Approve", "primary"), ("deny", "Deny", "danger")
                    )
                ],
            },
        ]
        try:
            posted = self.client.chat_postMessage(
                channel=self.dm_channel, text=f"Permission request {request_id}", blocks=blocks
            )
            ts = posted["ts"]
        except Exception:
            LOGGER.warning("Permission prompt post failed")
            self.resolve(request_id, "deny", "delivery")
            return

        with self.lock:
            permission.message_ts = ts
            status = permission.message_status
        if status is not None:
            self.edit(ts, status)

    def button(self, payload: dict[str, Any]) -> None:
        user = payload.get("user")
        if not isinstance(user, dict) or user.get("id") != self.owner:
            return
        if payload.get("type") != "block_actions":
            return
        actions = payload.get("actions")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            return
        action_id = actions[0].get("action_id")
        match = ACTION.fullmatch(action_id) if isinstance(action_id, str) else None
        if match is not None:
            behavior, request_id = match.groups()
            self.resolve(request_id, behavior, "owner")

    def command(self, behavior: str, args: str, require_id: bool) -> str:
        if require_id and REQUEST_ID.fullmatch(args) is None:
            return "Use !approve <request-id>."
        if behavior == "allow" and not require_id and args:
            return "Use /approve for the latest request or !approve <request-id>."
        self.expire()
        if require_id:
            request_id = args
        else:
            with self.lock:
                request_id = next(reversed(self.pending), None)
        reason = args if behavior == "deny" else ""
        if request_id is None or not self.resolve(request_id, behavior, "owner", reason=reason):
            return "No matching pending permission request."
        action = "Approved" if behavior == "allow" else "Denied"
        return f"{action} permission request {request_id}."

    def expire(self) -> None:
        now = self.clock()
        with self.lock:
            expired = [request_id for request_id, item in self.pending.items() if item.expires_at <= now]
            self.completed = {key: deadline for key, deadline in self.completed.items() if deadline > now}
        for request_id in expired:
            self.resolve(request_id, "deny", "expired")

    def resolve(self, request_id: str, behavior: str, source: str, *, reason: str = "") -> bool:
        with self.lock:
            permission = self.pending.pop(request_id, None)
            if permission is None:
                return False
            now = self.clock()
            if permission.expires_at <= now:
                behavior, source = "deny", "expired"
            self.completed[request_id] = now + TTL
            action = "approved" if behavior == "allow" else "denied"
            details = {
                "owner": f"{action} by owner",
                "expired": "denied automatically (expired)",
                "delivery": "denied automatically (Slack delivery failed)",
            }[source]
            status = f"Permission request {request_id} {details} at {self.now():%H:%M}."
            if source == "owner" and behavior == "deny" and reason:
                cleaned = self.redact.text(reason)[:500]
                cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                status += f"\nReason: {cleaned}"
            permission.message_status = status
            ts = permission.message_ts
        self.notify(VERDICT_METHOD, {"request_id": request_id, "behavior": behavior})
        if ts is not None:
            self.edit(ts, status)
        return source == "owner"

    def edit(self, ts: str, status: str) -> None:
        try:
            self.client.chat_update(channel=self.dm_channel, ts=ts, text=status, blocks=[])
        except Exception:
            LOGGER.warning("Permission status edit failed")
