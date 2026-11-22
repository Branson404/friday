"""Authenticate, deduplicate and route Slack envelopes and offline injections."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .commands import COMMAND_LINE, WRAPPERS, CommandRouter
from .permissions import PermissionRelay
from .transport import LOGGER, RESPONSE_URL, RESPONSE_USES, SlackTools

CHANNEL_METHOD = "notifications/claude/channel"
INBOUND_TYPES = {"message", "app_mention"}
CHANNEL_ID = re.compile(r"[A-Z0-9]{2,32}")
TIMESTAMP = re.compile(r"\d+\.\d+")
FILE_FIELDS = {"id", "name", "title", "mimetype", "filetype", "size", "permalink"}
# Owner messages that carry files or are broadcast from a thread arrive with these subtypes.
ACCEPTED_SUBTYPES = {"file_share", "thread_broadcast"}
LEADING_MENTIONS = re.compile(r"(?:<@[UW][A-Z0-9]+(?:\|[^<>]*)?>[\s,:;\u200b\xa0]*)+")
ANGLE = re.compile(r"<([^<>]*)>")
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
INVISIBLE = "\u200b\u200c\u200d\ufeff\xa0"
WRAPPING = "*_~`"


def unescape(text: str) -> str:
    """Turn Slack-escaped message text back into what the owner typed.

    Slack wraps links and mentions (`<http://x|label>`, `<#C1|name>`, `<@U1>`, `<!here>`) and escapes
    `&`, `<` and `>` as entities, in messages always and in slash commands when escaping is enabled.
    Links and `<!here>` become plain text; user and channel mentions stay as `<@U1>` / `<#C1|name>` so a
    handler can still read the ID.
    """
    def angle(match: re.Match[str]) -> str:
        body = match.group(1)
        target, _, label = body.partition("|")
        if target[:1] in ("@", "#"):
            return match.group(0)  # keep user and channel mentions: handlers need the ID (`/sethome <#C1|ops>`)
        if target.startswith("!"):
            special = target[1:]
            if label:
                return label
            return "@" + special if special in {"here", "channel", "everyone"} else match.group(0)
        if SCHEME.match(target):
            return target.removeprefix("mailto:") if target.startswith("mailto:") else target
        return match.group(0)  # a literal "<...>" typed by the owner

    text = ANGLE.sub(angle, text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def command_form(text: str) -> str:
    """The owner's text without leading mentions or whole-message formatting (`*!status*`, `` `/status` ``)."""
    text = text.strip(INVISIBLE + " \t\r\n")
    text = LEADING_MENTIONS.sub("", text, count=1).strip(INVISIBLE + " \t\r\n")
    while len(text) > 2 and text[0] == text[-1] and text[0] in WRAPPING:
        text = text[1:-1].strip(INVISIBLE + " \t\r\n")
    return text


class SlackEvents:
    def __init__(
        self,
        root: Path,
        owner: str,
        version: str,
        tools: SlackTools,
        permissions: PermissionRelay,
        notify: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self.owner = owner
        self.tools = tools
        self.permissions = permissions
        self.notify = notify
        self.router = CommandRouter(
            root,
            version=version,
            verdict=permissions.command,
            export=lambda path, title: tools.upload_file(str(path), title=title),
            redact=tools.redact.text,
        )
        self.lock = threading.Lock()
        self.seen: OrderedDict[tuple[str, ...], None] = OrderedDict()
        self.dropped = 0

    def is_owner(self, user: Any) -> bool:
        if user == self.owner:
            return True
        with self.lock:
            self.dropped += 1
            LOGGER.info("Dropped non-owner Slack inputs (count=%d)", self.dropped)
        return False

    def duplicate(self, *keys: tuple[str, ...]) -> bool:
        with self.lock:
            duplicate = any(key in self.seen for key in keys)
            for key in keys:
                self.seen[key] = None
                self.seen.move_to_end(key)
            while len(self.seen) > 4096:
                self.seen.popitem(last=False)
            return duplicate

    def envelope(self, kind: str, envelope_id: str, payload: dict[str, Any]) -> None:
        key = ("envelope", envelope_id)
        if kind == "events_api":
            event = payload.get("event")
            if isinstance(event, dict) and event.get("type") == "assistant_thread_started":
                self.assistant_started(event)
            elif isinstance(event, dict):
                self.event(event, envelope=key)
        elif kind == "slash_commands":
            command = payload.get("command")
            if not isinstance(command, str) or not command.startswith("/"):
                return
            trigger = payload.get("trigger_id")
            response_url = payload.get("response_url")
            self.event(
                {
                    "type": "message",
                    "user": payload.get("user_id"),
                    "text": payload.get("text", ""),
                    "channel": payload.get("channel_id"),
                    "thread_ts": payload.get("thread_ts"),  # Slack does not send one; kept in case it does
                    "ts": self.synthetic_ts(),
                },
                command=command,
                envelope=key,
                also=(("trigger", trigger),) if isinstance(trigger, str) and trigger else (),
                response_url=response_url if isinstance(response_url, str) else None,
            )
        elif kind == "interactive" and payload.get("type") == "block_actions":
            user = payload.get("user")
            if self.is_owner(user.get("id") if isinstance(user, dict) else None) and not self.duplicate(key):
                self.permissions.button(payload)

    def assistant_started(self, event: dict[str, Any]) -> None:
        """The owner opened the agent panel: offer starter prompts (best effort)."""
        thread = event.get("assistant_thread")
        if not isinstance(thread, dict) or not self.is_owner(thread.get("user_id")):
            return
        channel, thread_ts = thread.get("channel_id"), thread.get("thread_ts")
        if not (isinstance(channel, str) and CHANNEL_ID.fullmatch(channel)):
            return
        if not (isinstance(thread_ts, str) and TIMESTAMP.fullmatch(thread_ts)):
            return
        LOGGER.info("Agent panel opened")
        try:
            self.tools.suggest_prompts(channel, thread_ts)
        except Exception:
            LOGGER.warning("Could not set suggested prompts")

    def inject(self, body: dict[str, Any]) -> bool:
        command = body.get("command")
        if command is not None:
            if not isinstance(command, str) or not command.strip():
                return False
            command = "/" + command.strip().lstrip("/!")
        return self.event(
            {
                "type": "message",
                "user": body.get("user"),
                "text": body.get("text", ""),
                "channel": body.get("channel", self.tools.dm_channel),
                "thread_ts": body.get("thread_ts"),
                "ts": self.synthetic_ts(),
            },
            command=command,
            response_url=body.get("response_url") if isinstance(body.get("response_url"), str) else None,
        )

    @staticmethod
    def synthetic_ts() -> str:
        seconds, nanos = divmod(time.time_ns(), 10**9)
        return f"{seconds}.{nanos:09d}"

    def event(
        self,
        event: dict[str, Any],
        *,
        command: str | None = None,
        envelope: tuple[str, ...] | None = None,
        also: tuple[tuple[str, ...], ...] = (),
        response_url: str | None = None,
    ) -> bool:
        kind = event.get("type")
        if not isinstance(kind, str) or kind not in INBOUND_TYPES:
            return False
        if event.get("bot_id") or event.get("bot_profile"):
            return False
        if event.get("subtype") and event.get("subtype") not in ACCEPTED_SUBTYPES:
            return False
        if not self.is_owner(event.get("user")):
            return False
        channel, ts = event.get("channel"), event.get("ts")
        if not isinstance(channel, str) or not CHANNEL_ID.fullmatch(channel):
            return False
        if not isinstance(ts, str) or not TIMESTAMP.fullmatch(ts):
            return False
        text = event.get("text", "")
        if not isinstance(text, str):
            return False
        thread_ts = event.get("thread_ts")
        if thread_ts is not None and (not isinstance(thread_ts, str) or not TIMESTAMP.fullmatch(thread_ts)):
            return False
        key = ("message", channel, ts)
        keys = (key,) if envelope is None else (key, envelope, *also)
        if self.duplicate(*keys):
            return False
        if command is not None:
            text = unescape(text)  # slash text is the arguments only
        else:
            candidate = command_form(text)
            parsed = COMMAND_LINE.fullmatch(candidate)
            if parsed is not None and (
                candidate[0] == "!" or parsed["name"].lower() in self.router.by_name or parsed["name"].lower() in WRAPPERS
            ):
                text = unescape(candidate)
        content = {"type": kind, "channel": channel, "user": self.owner, "text": text, "ts": ts}
        if thread_ts:
            content["thread_ts"] = thread_ts
        if command is not None:
            content["via"] = "slash"  # ts is synthetic: do not react to it or use it as a thread anchor
        files = event.get("files")
        if isinstance(files, list):
            safe_files = [
                {key: file[key] for key in sorted(FILE_FIELDS & file.keys())}
                for file in files
                if isinstance(file, dict)
            ]
            if safe_files:
                content["files"] = safe_files

        usable_url = response_url if response_url and RESPONSE_URL.fullmatch(response_url) else None
        budget = [RESPONSE_USES]
        # A slash command typed outside the owner DM is answered ephemerally: replies must not land in a
        # channel other people can read, and the bot may not be a member of it.
        private = usable_url is not None and channel != self.tools.dm_channel

        def reply(message: str) -> None:
            try:
                self.tools.reply(
                    text=message, channel=channel, thread_ts=thread_ts,
                    response_url=usable_url, budget=budget, private=private,
                )
            except Exception:
                LOGGER.warning("Command reply could not be delivered")

        def forward(payload: dict[str, Any]) -> None:
            if command is None:
                try:
                    self.tools.add_reaction(channel, ts, "eyes")
                except Exception:
                    pass
            elif usable_url is not None and budget[0] > 0:
                try:  # a slash command shows nothing until Claude answers, so confirm receipt privately
                    self.tools.respond(usable_url, "Got it, working on it.", budget)
                except Exception:
                    pass
            self.notify(
                CHANNEL_METHOD,
                {
                    "content": json.dumps(
                        self.tools.redact.value(payload), ensure_ascii=True, separators=(",", ":")
                    ),
                    "meta": {"source": "slack", "channel": channel, "ts": ts},
                },
            )

        self.router.route(content, command, reply, forward)
        return True
