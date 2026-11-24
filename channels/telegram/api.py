"""Telegram Bot API transport, shared by the channel and scheduler."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol
from urllib.request import Request, urlopen

from channels.slack.transport import Redactor

MAX_CHARS = 4096


class TelegramError(Exception):
    """A Bot API operation failed."""


class BotAPI(Protocol):
    def call(self, method: str, **params: Any) -> Any: ...


class TelegramAPI:
    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, **params: Any) -> Any:
        request = Request(
            f"{self.base_url}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=60 if method == "getUpdates" else 10) as response:
                body = json.load(response)
        except (OSError, ValueError):
            raise TelegramError(f"Telegram {method} request failed.") from None
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            raise TelegramError(f"Telegram {method} request failed.")
        return body["result"]


class OfflineTelegram:
    def __init__(self, path: Path, redact: Redactor) -> None:
        self.path = path
        self.redact = redact
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def call(self, method: str, **params: Any) -> Any:
        if method != "sendMessage":
            return True
        message_id = time.time_ns()
        entry = self.redact.value({"method": method, "message_id": message_id, **params})
        with self.lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(entry) + "\n")
        return {"message_id": message_id}

    def snapshot(self) -> list[dict]:
        with self.lock:
            try:
                with self.path.open(encoding="utf-8") as stream:
                    return [json.loads(line) for line in stream]
            except FileNotFoundError:
                return []


def owner_id(value: str) -> int:
    value = value.strip()
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ValueError("TELEGRAM_ALLOWED_USERS must contain one positive numeric Telegram user ID.")
    return int(value)


def redactor(env: Mapping[str, str]) -> Redactor:
    return Redactor(tuple(env.get(key, "") for key in (
        "TELEGRAM_BOT_TOKEN", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    )))


class TelegramTools:
    def __init__(self, api: BotAPI, owner: int, redact: Redactor) -> None:
        self.api = api
        self.owner = owner
        self.redact = redact

    def send_telegram_message(self, text: str, reply_to: int | None = None) -> dict[str, list[int]]:
        if not text.strip():
            raise ValueError("Message text is required.")
        if reply_to is not None and (type(reply_to) is not int or reply_to <= 0):
            raise ValueError("reply_to must be a positive Telegram message ID.")
        text = self.redact.text(text)
        reply = {"reply_parameters": {"message_id": reply_to}} if reply_to is not None else {}
        message_ids = []
        for start in range(0, len(text), MAX_CHARS):
            posted = self.api.call("sendMessage", chat_id=self.owner, text=text[start:start + MAX_CHARS], **reply)
            message_ids.append(posted["message_id"])
        return {"message_ids": message_ids}
