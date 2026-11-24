"""Telegram presentation for Friday's shared permission relay."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from channels.slack.permissions import ACTION, PermissionState, SharedVerdicts
from channels.telegram.api import TelegramTools

LOGGER = logging.getLogger("friday.telegram")


class TelegramPermissionRelay(PermissionState):
    platform = "Telegram"

    def __init__(
        self, tools: TelegramTools, notify: Callable[[str, dict[str, Any]], None], *,
        shared: SharedVerdicts | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(notify, tools.redact, shared=shared, clock=clock)
        self.tools = tools

    def post(self, request_id: str, lines: list[str]) -> str:
        buttons = [
            {"text": label, "callback_data": f"friday_permission_{behavior}_{request_id}"}
            for behavior, label in (("allow", "Approve"), ("deny", "Deny"))
        ]
        text = "\n".join([f"Permission request {request_id}", *lines])
        posted = self.tools.api.call(
            "sendMessage", chat_id=self.tools.owner, text=text, reply_markup={"inline_keyboard": [buttons]},
        )
        return str(posted["message_id"])

    def button(self, callback: dict[str, Any]) -> bool:
        data = callback.get("data")
        callback_id = callback.get("id")
        match = ACTION.fullmatch(data) if isinstance(data, str) else None
        if not isinstance(callback_id, str) or match is None:
            return False
        behavior, request_id = match.groups()
        resolved = self.resolve(request_id, behavior, "owner")
        try:
            self.tools.api.call(
                "answerCallbackQuery", callback_query_id=callback_id,
                text=("Approved." if behavior == "allow" else "Denied.") if resolved else "Request is no longer pending.",
            )
        except Exception:
            LOGGER.warning("Telegram callback acknowledgement failed")
        return True

    def edit(self, ts: str, status: str) -> None:
        try:
            self.tools.api.call("editMessageReplyMarkup", chat_id=self.tools.owner,
                                message_id=int(ts), reply_markup={"inline_keyboard": []})
        except Exception:
            LOGGER.warning("Telegram permission keyboard removal failed")
