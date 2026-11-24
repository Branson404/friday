"""Relay Claude Code permission requests to the owner for a single verdict."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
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


class SharedVerdicts:
    """Serialize verdicts across two MCP processes in the same Claude session."""

    def __init__(self, root: Path, session: str) -> None:
        self.path = root / "runtime/permission-verdicts.sqlite3"
        self.session = session
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS verdicts (
                session TEXT, request_id TEXT, behavior TEXT, source TEXT, expires_at REAL,
                PRIMARY KEY (session, request_id)
            )""")

    def get(self, request_id: str) -> tuple[str, str] | None:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT behavior, source FROM verdicts WHERE session = ? AND request_id = ? AND expires_at > ?",
                (self.session, request_id, time.time()),
            ).fetchone()

    def claim(self, request_id: str, behavior: str, source: str) -> tuple[bool, str, str]:
        with closing(sqlite3.connect(self.path)) as db, db:
            now = time.time()
            db.execute("DELETE FROM verdicts WHERE expires_at <= ?", (now,))
            inserted = db.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?, ?, ?)",
                (self.session, request_id, behavior, source, now + TTL),
            ).rowcount
            if inserted:
                return True, behavior, source
            behavior, source = db.execute(
                "SELECT behavior, source FROM verdicts WHERE session = ? AND request_id = ?",
                (self.session, request_id),
            ).fetchone()
            return False, behavior, source


class PermissionState:
    platform = "Slack"

    def __init__(
        self,
        notify: Callable[[str, dict[str, Any]], None],
        redact: Redactor,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = datetime.now,
        shared: SharedVerdicts | None = None,
    ) -> None:
        self.notify = notify
        self.redact = redact
        self.clock = clock
        self.now = now
        self.shared = shared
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
            if self.shared is not None and self.shared.get(request_id) is not None:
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
        try:
            ts = self.post(request_id, lines)
        except Exception:
            LOGGER.warning("%s permission prompt post failed", self.platform)
            if self.shared is None:
                self.resolve(request_id, "deny", "delivery")
            return

        with self.lock:
            permission.message_ts = ts
            status = permission.message_status
        if status is not None:
            self.edit(ts, status)

    def post(self, request_id: str, lines: list[str]) -> str:
        raise NotImplementedError

    def edit(self, ts: str, status: str) -> None:
        raise NotImplementedError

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
        reason = args if behavior == "deny" and not require_id else ""
        if request_id is None or not self.resolve(request_id, behavior, "owner", reason=reason):
            return "No matching pending permission request."
        action = "Approved" if behavior == "allow" else "Denied"
        return f"{action} permission request {request_id}."

    def expire(self) -> None:
        now = self.clock()
        with self.lock:
            pending = list(self.pending.items())
            self.completed = {key: deadline for key, deadline in self.completed.items() if deadline > now}
        for request_id, item in pending:
            if item.expires_at <= now:
                self.resolve(request_id, "deny", "expired")
            elif self.shared is not None and (verdict := self.shared.get(request_id)) is not None:
                self.resolve(request_id, *verdict)

    def resolve(self, request_id: str, behavior: str, source: str, *, reason: str = "") -> bool:
        with self.lock:
            permission = self.pending.get(request_id)
            if permission is None:
                return False
            now = self.clock()
            if permission.expires_at <= now:
                behavior, source = "deny", "expired"
            won = True
            if self.shared is not None:
                won, behavior, source = self.shared.claim(request_id, behavior, source)
            del self.pending[request_id]
            self.completed[request_id] = now + TTL
            action = "approved" if behavior == "allow" else "denied"
            details = {
                "owner": f"{action} by owner",
                "expired": "denied automatically (expired)",
                "delivery": f"denied automatically ({self.platform} delivery failed)",
            }[source]
            status = f"Permission request {request_id} {details} at {self.now():%H:%M}."
            if source == "owner" and behavior == "deny" and reason:
                cleaned = self.redact.text(reason)[:500]
                cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                status += f"\nReason: {cleaned}"
            permission.message_status = status
            ts = permission.message_ts
        if won:
            self.notify(VERDICT_METHOD, {"request_id": request_id, "behavior": behavior})
        if ts is not None:
            self.edit(ts, status)
        return won and source == "owner"


class PermissionRelay(PermissionState):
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
        shared: SharedVerdicts | None = None,
    ) -> None:
        super().__init__(notify, redact, clock=clock, now=now, shared=shared)
        self.client = client
        self.owner = owner
        self.dm_channel = dm_channel

    def post(self, request_id: str, lines: list[str]) -> str:
        blocks = [
            {"type": "section", "text": {"type": "plain_text", "text": "\n".join(lines)}},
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
        return self.client.chat_postMessage(
            channel=self.dm_channel, text=f"Permission request {request_id}", blocks=blocks
        )["ts"]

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

    def edit(self, ts: str, status: str) -> None:
        try:
            self.client.chat_update(channel=self.dm_channel, ts=ts, text=status, blocks=[])
        except Exception:
            LOGGER.warning("Permission status edit failed")
