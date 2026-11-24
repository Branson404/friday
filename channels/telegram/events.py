"""Owner-only Telegram messages and durable long-poll progress."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from channels.slack.commands import CommandRouter
from channels.slack.events import CHANNEL_METHOD
from channels.slack.permissions import REQUEST_ID
from channels.telegram.api import TelegramTools
from channels.telegram.permissions import TelegramPermissionRelay

LOGGER = logging.getLogger("friday.telegram")


class TelegramEvents:
    def __init__(
        self, offset_path: Path, tools: TelegramTools, notify: Callable[[str, dict[str, Any]], None],
        router: CommandRouter | None = None,
        permissions: TelegramPermissionRelay | None = None,
    ) -> None:
        self.offset_path = offset_path
        self.tools = tools
        self.notify = notify
        self.router = router
        self.permissions = permissions
        try:
            self.offset = max(0, int(offset_path.read_text(encoding="ascii")))
        except FileNotFoundError:
            self.offset = 0

    def private_owner_chat(self, chat: Any) -> bool:
        return self.from_owner(chat) and chat.get("type") == "private"

    def from_owner(self, sender: Any) -> bool:
        return isinstance(sender, dict) and type(sender.get("id")) is int and sender["id"] == self.tools.owner

    def inject(self, body: dict[str, Any]) -> bool:
        if "message" in body or "callback_query" in body:
            return self.update(body)
        user = body.get("user")
        if isinstance(user, str) and user == str(self.tools.owner):
            user = self.tools.owner
        text = body.get("text", "")
        command = body.get("command")
        if isinstance(command, str) and command.strip() and isinstance(text, str):
            text = f"/{command.strip().lstrip('/!')} {text}".rstrip()
        return self.update({"message": {
            "from": {"id": user},
            "chat": {"id": body.get("channel", self.tools.owner), "type": body.get("chat_type", "private")},
            "message_id": body.get("message_id", time.time_ns()),
            "text": text,
        }})

    def update(self, update: dict[str, Any]) -> bool:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            message = callback.get("message")
            if (self.permissions is not None and self.from_owner(callback.get("from"))
                    and isinstance(message, dict) and self.private_owner_chat(message.get("chat"))):
                return self.permissions.button(callback)
            return False
        message = update.get("message")
        if not isinstance(message, dict) or not self.from_owner(message.get("from")):
            return False
        if not self.private_owner_chat(message.get("chat")):
            return False
        message_id, text = message.get("message_id"), message.get("text")
        if type(message_id) is not int or not isinstance(text, str) or not text.strip():
            return False
        content = {
            "type": "message", "chat_id": self.tools.owner, "user": self.tools.owner,
            "message_id": message_id, "text": text,
        }

        def forward(payload: dict[str, Any]) -> None:
            self.notify(CHANNEL_METHOD, {
                "content": json.dumps(self.tools.redact.value(payload), ensure_ascii=True, separators=(",", ":")),
                "meta": {"source": "telegram", "chat_id": str(self.tools.owner), "message_id": str(message_id)},
            })

        def reply(message: str) -> None:
            try:
                self.tools.send_telegram_message(message, reply_to=message_id)
            except Exception:
                LOGGER.warning("Telegram command reply failed")

        try:
            self.tools.api.call("setMessageReaction", chat_id=self.tools.owner, message_id=message_id,
                                reaction=[{"type": "emoji", "emoji": "👀"}])
        except Exception:
            LOGGER.debug("Telegram reaction failed")
        command, *arguments = text.split(maxsplit=1)
        if self.permissions is not None and command in {"/approve", "/deny"}:
            args = arguments[0].strip() if arguments else ""
            reply(self.permissions.command(
                "allow" if command == "/approve" else "deny", args, REQUEST_ID.fullmatch(args) is not None,
            ))
        elif self.router is not None and text.lstrip().startswith("!"):
            self.router.route(content, None, reply, forward)
        else:
            forward(content)
        return True

    def save_offset(self, offset: int) -> None:
        self.offset_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=self.offset_path.parent, prefix=".telegram-offset-")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(f"{offset}\n")
            os.replace(temp, self.offset_path)
        finally:
            Path(temp).unlink(missing_ok=True)
        self.offset = offset

    def poll_once(self) -> None:
        updates = self.tools.api.call(
            "getUpdates", offset=self.offset, timeout=50, allowed_updates=["message", "callback_query"],
        )
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if type(update_id) is int and update_id >= self.offset:
                self.update(update)
                self.save_offset(update_id + 1)

    def poll(self, stopped: threading.Event) -> None:
        while not stopped.is_set():
            try:
                self.poll_once()
            except BrokenPipeError:
                return
            except Exception:
                LOGGER.warning("Telegram long poll failed")
                stopped.wait(5)
