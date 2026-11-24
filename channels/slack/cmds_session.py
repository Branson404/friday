"""Session and conversation commands: /sethome, /clear, /retry, /subgoal, /branch.

Loaded by CommandRouter.load_plugins(); handler ids are prefixed ``session_``.
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
import threading
from pathlib import Path

HOME_KEY = "SLACK_HOME_CHANNEL"
CHANNEL_ID = re.compile(r"[CGD][A-Z0-9]{4,31}")
# Typed ids must look like real Slack ids (upper case, with a digit) so that a name like "general" is refused.
TYPED_ID = re.compile(r"[CGD](?=[A-Z0-9]*[0-9])[A-Z0-9]{8,31}")
SLACK_MENTION = re.compile(r"<#([A-Z0-9]+)(?:\|[^>]*)?>")
ASSIGNMENT = re.compile(r"\s*(?:export\s+)?" + HOME_KEY + r"\s*=")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
MAX_BRANCH_NAME = 80


def current_home(text: str) -> str:
    """The value the supervisor would load: the last SLACK_HOME_CHANNEL assignment, or ''."""
    value = ""
    for line in text.splitlines():
        key, separator, raw = line.strip().removeprefix("export ").partition("=")
        if separator and key.strip() == HOME_KEY:
            try:
                parts = shlex.split(raw, comments=True)
            except ValueError:
                continue
            value = parts[0] if len(parts) == 1 else ""
    return value


def with_home(text: str, channel: str) -> str:
    """Return text with every SLACK_HOME_CHANNEL assignment set to channel; other lines are untouched."""
    lines, found = [], False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = ASSIGNMENT.match(body)
        if match:
            found = True
            line = body[: match.end()] + channel + line[len(body):]
        lines.append(line)
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{HOME_KEY}={channel}\n")
    return "".join(lines)


def write_atomic(path: Path, content: str, mode: int) -> None:
    """Replace path with content via a same-directory temp file, keeping the permission bits."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".slack-env-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def parse_channel(args: str) -> str | None:
    """Accept C0123ABC, <#C0123ABC|name>; return None for anything else."""
    candidate = args.strip()
    mention = SLACK_MENTION.fullmatch(candidate)
    if mention:
        candidate = mention[1]
    return candidate if TYPED_ID.fullmatch(candidate) else None


def describe(channel: str, here: str) -> str:
    if channel.startswith("D"):
        return f"a direct message (`{channel}`)" + (" (this conversation)" if channel == here else "")
    return f"`{channel}`" + (" (this channel)" if channel == here else "")


def register(router):
    env_path = router.root / "config/slack.env"
    lock = threading.Lock()

    def sethome(args: str, user: str, reply) -> None:
        if router.platform != "Slack":
            reply("Use /sethome in Slack to manage the Slack home channel.")
            return
        here = router.current_event().get("channel", "")
        arg = args.strip()
        try:
            real = Path(os.path.realpath(env_path))
            text = real.read_bytes().decode("utf-8")
        except (OSError, UnicodeError):
            reply("I can't read the Slack settings file, so the home channel is unchanged.")
            return
        current = current_home(text)
        if arg.lower() in ("status", "show"):
            if current:
                reply(
                    f"Home channel: {describe(current, here)}. Scheduled posts and anything I post outside "
                    "your DM go there. Use /sethome in another channel (or /sethome <channel-id>) to change it."
                )
            else:
                reply("No home channel is set. Run /sethome in the channel you want, or /sethome <channel-id>.")
            return
        target = parse_channel(arg) if arg else here
        if not target or not CHANNEL_ID.fullmatch(target):
            reply(
                "Use /sethome in the channel you want, /sethome <channel-id> (for example C0123ABCDEF), "
                "or /sethome status. Channel names are not accepted; copy the ID from the channel details."
            )
            return
        if target == current:
            reply(f"The home channel is already {describe(target, here)}. Nothing changed.")
            return
        try:
            with lock:
                real = Path(os.path.realpath(env_path))
                text = real.read_bytes().decode("utf-8")
                mode = real.stat().st_mode & 0o777
                write_atomic(real, with_home(text, target), mode)
        except (OSError, UnicodeError):
            reply("I couldn't write the Slack settings file, so the home channel is unchanged.")
            return
        note = (
            "DMs with me always work." if target.startswith("D")
            else "I can only post there if the bot is a member: if it isn't, run `/invite @Friday` in that channel."
        )
        try:
            router.restart(
                reply,
                confirmation=(
                    f"Home channel set to {describe(target, here)}. {note} "
                    "Restarting Friday to apply it; the conversation continues."
                ),
            )
        except Exception:  # noqa: BLE001 - the setting is saved; only applying it failed
            reply("The home channel is saved, but I couldn't reach the supervisor to apply it. Run /restart to finish.")

    def clear(args: str, user: str, reply) -> None:
        router.restart(
            reply, fresh=True,
            confirmation="Clearing the context: starting a fresh session. The old one stays available through /resume.",
        )

    def retry(args: str, user: str, reply) -> None:
        notes = f"\n\nMy notes for this attempt: {args}" if args else ""
        router.forward_text(
            "Retry my previous request in this thread: run it again from scratch and fix whatever went wrong "
            "or fell short last time. Do not repeat steps that already succeeded and cannot be repeated safely; "
            f"if the request is unclear, ask me.{notes}"
        )
        reply("Retrying your previous request.")

    def subgoal(args: str, user: str, reply) -> None:
        router.forward_text(
            "Manage the sub-goals of the standing goal in this session: extra success criteria that must be "
            "met before the goal counts as done. Add the given text, remove a numbered one, clear them all, "
            f"or list them when no argument is given.\n\n/subgoal {args}".rstrip()
        )

    def branch(args: str, user: str, reply) -> None:
        name = re.sub(r"^--here\b\s*", "", args.strip())
        if CONTROL.search(name) or len(name) > MAX_BRANCH_NAME:
            reply(f"Use /branch [name] with a single-line name of at most {MAX_BRANCH_NAME} characters.")
            return
        router.control(
            reply, "type",
            "Asked Claude Code to branch this conversation and continue in the new branch. "
            "The original stays available through /resume.",
            text=f"/branch {name}".rstrip(),
        )

    return {
        "session_sethome": sethome,
        "session_clear": clear,
        "session_retry": retry,
        "session_subgoal": subgoal,
        "session_branch": branch,
    }
