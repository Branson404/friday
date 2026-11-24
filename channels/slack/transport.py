"""Slack Web API operations and their offline equivalents."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Protocol

LOGGER = logging.getLogger("friday.slack")
MAX_CHARS = 3500
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
RESPONSE_URL = re.compile(r"https://(?:[a-z0-9-]+\.)*slack\.com/[\w/.-]+")
RESPONSE_USES = 5  # Slack accepts at most five posts to one response_url (valid for 30 minutes)
CREDENTIALS = re.compile(
    r"(?i)\b(?:xox[baprs]-[\w-]+|xapp-[\w-]+|sk-ant-[\w-]+|gh[pousr]_[a-z0-9_]+|"
    r"github_pat_[a-z0-9_]+|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"bearer\s+[\w.+/=-]+)\b|[0-9]{6,}:[A-Za-z0-9_-]{30,}"
)
SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)(\b[\w.-]*(?:token|password|passwd|secret|api[_-]?key|credential)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,}\]]+)"""
)


class Redactor:
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self.secrets = tuple(sorted(filter(None, secrets), key=len, reverse=True))

    def text(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        text = CREDENTIALS.sub("[redacted]", text)
        return SECRET_ASSIGNMENT.sub(r"\1[redacted]", text)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.value(item) for item in value]
        return value


class SlackClient(Protocol):
    def chat_postMessage(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def chat_update(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def conversations_replies(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def reactions_add(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def files_upload_v2(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def assistant_threads_setSuggestedPrompts(self, **kwargs: Any) -> Mapping[str, Any]: ...


SUGGESTED_PROMPTS = (
    {"title": "Server health", "message": "How is the server doing? Check disk, memory and services."},
    {"title": "Today's schedule", "message": "What is scheduled for today?"},
    {"title": "What needs my decision?", "message": "List the open signals and proposals waiting for my decision."},
    {"title": "Today's brief", "message": "Give me today's brief."},
)


class SlackOperationError(Exception):
    """A Slack operation failed."""


def chunks(text: str) -> Iterator[str]:
    while len(text) > MAX_CHARS:
        boundary = text.rfind("\n", MAX_CHARS // 2, MAX_CHARS)
        end = boundary + 1 if boundary >= 0 else MAX_CHARS
        yield text[:end]
        text = text[end:]
    if text:
        yield text


def normalize_ts(ts: str) -> str:
    permalink = re.fullmatch(r"p(\d{10})(\d{6})", ts.strip())
    if permalink:
        return ".".join(permalink.groups())
    if not re.fullmatch(r"\d+\.\d+", ts.strip()):
        raise ValueError("Expected a Slack message timestamp.")
    return ts.strip()


def is_private_path(path: Path) -> bool:
    return any(
        part.startswith(".env")
        or part.endswith((".env", ".secret", ".pem", ".key"))
        or part in {".git", ".ssh", "cookies", "credentials", ".credentials.json"}
        for part in (component.lower() for component in path.parts)
    )


@contextmanager
def open_upload(root: Path, path: str) -> Iterator[tuple[Path, BinaryIO]]:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        if is_private_path(candidate.relative_to(root)):
            raise ValueError
        relative = candidate.resolve(strict=True).relative_to(root)
        if not relative.parts or is_private_path(relative):
            raise ValueError
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for component in relative.parts[:-1]:
                directory = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                stack.callback(os.close, directory)
            fd = os.open(
                relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            stream = stack.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_UPLOAD_BYTES:
                raise ValueError
            yield relative, stream
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Upload requires an accessible workspace file up to 50 MiB.") from exc


class SlackTools:
    def __init__(
        self,
        client: SlackClient,
        root: Path,
        dm_channel: str,
        redact: Redactor,
        webhook: Callable[..., Any] | None = None,
    ) -> None:
        self.client = client
        self.webhook = webhook or post_response_url
        self.root = root.resolve()
        self.dm_channel = dm_channel
        self.redact = redact

    def send_slack_message(self, text: str, channel: str | None = None, thread_ts: str | None = None) -> dict:
        if not text.strip():
            raise ValueError("Message text is required.")
        target = channel or self.dm_channel
        thread = {"thread_ts": normalize_ts(thread_ts)} if thread_ts else {}
        timestamps = []
        for part in chunks(self.redact.text(text)):
            try:
                message = self.client.chat_postMessage(
                    channel=target, text=part, unfurl_links=False, unfurl_media=False, **thread
                )
                timestamps.append(message["ts"])
            except Exception:
                if not timestamps:
                    raise
                return {
                    "channel": target,
                    "ts": timestamps[0],
                    "timestamps": timestamps,
                    "error": "Slack delivery stopped after a partial send.",
                }
        return {"channel": target, "ts": timestamps[0], "timestamps": timestamps}

    def read_slack_thread(self, channel: str, ts: str, limit: int = 50) -> dict:
        ts = normalize_ts(ts)
        messages = []
        cursor = ""
        while len(messages) < limit:
            params = {"cursor": cursor} if cursor else {}
            result = self.client.conversations_replies(
                channel=channel, ts=ts, limit=min(limit - len(messages), 100), **params
            )
            for message in result.get("messages", ()):
                messages.append({key: message[key] for key in ("user", "text", "ts", "thread_ts") if key in message})
            next_cursor = (result.get("response_metadata") or {}).get("next_cursor", "")
            if not next_cursor or next_cursor == cursor or not result.get("messages"):
                break
            cursor = next_cursor
        return {"messages": self.redact.value(messages[:limit])}

    def add_reaction(self, channel: str, ts: str, name: str) -> dict:
        name = name.strip(":")
        if not re.fullmatch(r"[a-z0-9_+\-]+", name):
            raise ValueError("Expected a Slack emoji name.")
        try:
            self.client.reactions_add(channel=channel, timestamp=normalize_ts(ts), name=name)
        except Exception as exc:
            # The channel already adds 👀 on receipt; a repeat is not a failure.
            response = getattr(exc, "response", None)
            error = response.get("error") if hasattr(response, "get") else None
            if error != "already_reacted":
                raise
        return {"ok": True}

    def suggest_prompts(self, channel: str, thread_ts: str) -> None:
        """Offer starter prompts when the owner opens the agent panel."""
        self.client.assistant_threads_setSuggestedPrompts(
            channel_id=channel, thread_ts=normalize_ts(thread_ts), title="What can Friday do?",
            prompts=[dict(prompt) for prompt in SUGGESTED_PROMPTS],
        )

    def upload_file(self, path: str, channel: str | None = None, title: str | None = None) -> dict:
        with open_upload(self.root, path) as (relative, stream):
            data = stream.read(MAX_UPLOAD_BYTES + 1)
            filename = self.redact.text(relative.name)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("Upload requires an accessible workspace file up to 50 MiB.")
        result = self.client.files_upload_v2(
            channel=channel or self.dm_channel,
            file=data,
            filename=filename,
            title=self.redact.text(title) if title else filename,
        )
        return {"files": [{"id": file["id"]} for file in result.get("files", ())]}

    def edit_slack_message(self, channel: str, ts: str, text: str) -> dict:
        text = self.redact.text(text)
        if not text.strip() or len(text) > MAX_CHARS:
            raise ValueError(f"Edited text must have 1–{MAX_CHARS} characters.")
        ts = normalize_ts(ts)
        self.client.chat_update(channel=channel, ts=ts, text=text)
        return {"channel": channel, "ts": ts}

    def reply(
        self,
        *,
        text: str,
        channel: str,
        thread_ts: str | None = None,
        response_url: str | None = None,
        budget: list[int] | None = None,
        private: bool = False,
    ) -> None:
        """Deliver a command reply.

        A slash command carries a ``response_url`` (``budget`` counts its remaining uses). ``private`` replies
        (a slash command typed outside the owner DM) go back ephemerally, and to the owner DM if that fails,
        so a status or history is never posted into a shared channel. Other replies are posted to the
        channel, with an ephemeral response as the fallback when Slack refuses the post (the bot is not in
        a private channel or group DM).
        """
        budget = budget if budget is not None else [RESPONSE_USES]
        usable = bool(response_url) and RESPONSE_URL.fullmatch(response_url or "") is not None
        if private and usable:
            try:
                self.respond(response_url, text, budget)
                return
            except Exception:
                LOGGER.warning("Slash response_url reply failed; using the owner DM")
                self.send_slack_message(text=text, channel=self.dm_channel)
                return
        try:
            result = self.send_slack_message(text=text, channel=channel, thread_ts=thread_ts)
        except Exception:
            if not usable:
                raise
            LOGGER.info("Channel post refused; replying through the slash response_url")
            self.respond(response_url, text, budget)
            return
        if result.get("error"):
            raise SlackOperationError

    def respond(self, response_url: str, text: str, budget: list[int]) -> None:
        """Ephemeral reply through a slash command's response_url, within its five-use limit."""
        if RESPONSE_URL.fullmatch(response_url) is None:
            raise ValueError("Expected a Slack response URL.")
        parts = list(chunks(self.redact.text(text)))
        if not parts:
            raise ValueError("Message text is required.")
        if len(parts) > budget[0]:
            parts = parts[: max(budget[0], 0)]
            if parts:
                parts[-1] += "\n…(truncated)"
        if not parts:
            raise SlackOperationError
        for part in parts:
            budget[0] -= 1
            self.webhook(response_url, text=part, response_type="ephemeral")


def post_response_url(url: str, **kwargs: Any) -> None:
    from slack_sdk.webhook import WebhookClient

    response = WebhookClient(url, timeout=10).send(unfurl_links=False, unfurl_media=False, **kwargs)
    if response.status_code != 200:
        raise SlackOperationError


class OfflineSlack:
    """Record outbound actions as JSONL without retaining upload data or permission previews."""

    def __init__(self, path: Path, redact: Redactor) -> None:
        self.path = path
        self.redact = redact
        self.lock = threading.Lock()
        self.last_timestamp = 0
        path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, method: str, **params: Any) -> dict:
        with self.lock:
            self.last_timestamp = max(time.time_ns(), self.last_timestamp + 1)
            seconds, nanos = divmod(self.last_timestamp, 10**9)
            ts = params.get("ts") or f"{seconds}.{nanos:09d}"
            entry = self.redact.value({"method": method, **params, "ts": ts})
            fd = os.open(
                self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n")
            return {"ok": True, "ts": ts}

    def snapshot(self) -> list[dict]:
        with self.lock:
            try:
                with self.path.open(encoding="utf-8") as stream:
                    return [json.loads(line) for line in stream]
            except FileNotFoundError:
                return []

    def chat_postMessage(self, **kwargs: Any) -> dict:
        if kwargs.get("blocks"):
            # Approval messages are the only Block Kit posts in this channel.
            kwargs["blocks"] = [
                block for block in kwargs["blocks"] if block.get("type") == "actions"
            ]
        return self.record("chat.postMessage", **kwargs)

    def chat_update(self, **kwargs: Any) -> dict:
        if kwargs.get("blocks") == []:
            kwargs["text"] = kwargs["text"].partition("\nReason: ")[0]
        return self.record("chat.update", **kwargs)

    def conversations_replies(self, **kwargs: Any) -> dict:
        return self.record("conversations.replies", **kwargs)

    def reactions_add(self, **kwargs: Any) -> dict:
        return self.record("reactions.add", **kwargs)

    def assistant_threads_setSuggestedPrompts(self, **kwargs: Any) -> dict:
        return self.record("assistant.threads.setSuggestedPrompts", **kwargs)

    def webhook(self, url: str, **kwargs: Any) -> dict:
        """Stand-in for a slash command's response_url; the capability URL itself is never recorded."""
        return self.record("response_url.post", **kwargs)

    def files_upload_v2(self, **kwargs: Any) -> dict:
        kwargs.pop("file", None)
        result = self.record("files.upload_v2", **kwargs)
        return {**result, "files": [{"id": f"offline-{result['ts']}"}]}
