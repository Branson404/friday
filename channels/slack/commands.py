"""Route registered Slack commands and call Friday's local control interfaces."""

from __future__ import annotations

import difflib
import fcntl
import html
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BIN = str(Path(__file__).resolve().parents[2] / "bin")
if BIN not in sys.path:
    sys.path.insert(0, BIN)

from friday_providers import PROVIDERS, CodexSettings, ConfigError, codex_models, validate_codex

# Short summaries (used by /commands and docs). The full instruction Claude receives is in FORWARD_INSTRUCTIONS.
FORWARDED = {
    "queue": "Hold this request and do it after the current task.",
    "steer": "Apply this guidance to the current task.",
    "bg": "Run this as a background subagent and report when done.",
    "btw": "Answer this side question without changing the current task.",
    "goal": "Set, show or clear the goal for this session.",
    "loop": "Draft a recurring job in config/schedule.yaml (owner approves first).",
    "heartbeat": "Draft a periodic check-in job in config/schedule.yaml (owner approves first).",
}
# Friday forwards these as ordinary Slack messages (not typed into the terminal) so the answer comes back in Slack.
FORWARD_INSTRUCTIONS = {
    "queue": (
        "The owner queued this request. Friday has no separate queue: finish the current task first, then do it. "
        "Acknowledge in one line that it is queued."
    ),
    "steer": (
        "The owner is steering the current task. Apply this guidance to the work in progress now; if you are idle, "
        "keep it in mind for the next steps and say so in one line."
    ),
    "bg": (
        "Run this as a background subagent so the conversation stays free. Say it has started in one line, then report "
        "once when it finishes or fails. Normal approval rules apply."
    ),
    "btw": (
        "Side question. Answer it briefly in one reply, then carry on with the current task. "
        "Do not change the task or its state."
    ),
    "goal": (
        "Goal for this session. With text: say the goal back in one line and keep working until it is met; Friday has no "
        "standing-goal store, so ask whether to save it to memory (memory.py remember decision). With no text or `show`/`status`: "
        "report the current goal and progress. With `clear`: drop it and confirm. Other sub-commands "
        "(gate, wait, draft) do not exist here: say so."
    ),
    "loop": (
        "Recurring-task request. Friday repeats work through config/schedule.yaml and the scheduler tools "
        "(list_schedules, reload_schedules, set_job_enabled). For a new loop, draft the job (cron or interval, prompt, run type, "
        "deliver target), show the YAML and the next run, and wait for the owner's yes before writing it. For status, pause, "
        "resume or stop, use list_schedules and set_job_enabled on the named job after confirming which one."
    ),
    "heartbeat": (
        "Periodic check-in request. Friday does this through config/schedule.yaml and the scheduler tools "
        "(list_schedules, reload_schedules, set_job_enabled). For a new check-in, draft the job (interval, prompt, deliver target), "
        "show the YAML and next run, and wait for the owner's yes before writing it. For status, pause, resume or clear, "
        "use list_schedules and set_job_enabled on the named job after confirming which one."
    ),
}
# Handlers that cannot do anything without arguments: answer with usage instead of waking Claude.
REQUIRES_ARGS = {"queue", "steer", "bg", "btw", "moa", "learn"}
DEFAULTS = {
    "model": "claude-sonnet-5-5",
    "effort": "high",
}
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultracode")
# `claude --model` takes these aliases or a full claude-* ID. Anything else would be saved, restart Claude, and
# leave it unable to answer. (bin/friday_config.py also rejects brackets, so `sonnet[1m]` is not accepted here.)
MODEL_ALIASES = ("sonnet", "opus", "haiku", "fable", "best", "opusplan")
MODEL_ID = re.compile(r"claude-[a-z0-9][a-z0-9.\-]{0,100}")
LOCAL_HINTS = {
    "new": "",
    "history": "[1–100 | show <id> | search <query>]",
    "save": "<json|md|html> <history-id>",
    "title": "<title>",
    "resume": "<Claude Code session ID or title>",
    "approve": "(latest request) or !approve <request-id>",
    "deny": "[reason]",
    "compress": "[focus instructions]",
    "pause": "[off | status]",
    "help": "[filter]",
    "model": "[name|default]",
    "reasoning": "[level|default]",
    "approvals": "[on|off|status]",
    "autoapprove": "[on|off|status]",
    "queue": "<prompt>",
    "steer": "<guidance>",
    "bg": "<prompt>",
    "btw": "<question>",
    "goal": "[<goal> | show | clear]",
    "loop": "<interval and prompt> | status | pause | resume | stop",
    "heartbeat": "<interval and prompt> | status | pause | resume | clear",
    "sessions": "",
    "status": "",
    "restart": "",
    "stop": "",
}
# One-line descriptions for /commands and /help. Plug-in commands carry their own `behavior` text in the registry.
LOCAL_SUMMARIES = {
    "help": "Show how to use commands, or filter them by name.",
    "commands": "List every command, one page at a time.",
    "status": "Show the running provider, its settings, and whether Friday is paused.",
    "whoami": "Show the user ID Friday recognises as the owner.",
    "version": "Show the current channel server version.",
    "approve": "Approve the latest pending permission request.",
    "deny": "Deny the latest pending permission request, with an optional reason.",
    "pause": "Make Friday read-only until you run /pause off.",
    "stop": "Press Escape in Claude Code to interrupt the current turn.",
    "new": "Restart Claude Code with a fresh conversation.",
    "restart": "Restart Claude Code and continue the latest conversation.",
    "compress": "Run /compact in Claude Code, optionally with focus instructions.",
    "model": "Show or change the active provider’s model.",
    "reasoning": "Show or change the active provider’s effort level.",
    "approvals": "Turn the guard on or off (restarts Claude Code). Off is the default.",
    "autoapprove": "Same as /approvals.",
    "sessions": "List archived conversations and recent Claude Code sessions.",
    "history": "Show recent chat messages, open an archived session, or search the archive.",
    "save": "Send an archived conversation to your DM as a json, md or html file.",
    "title": "Rename the current Claude Code session.",
    "resume": "Resume a Claude Code session by ID or title.",
    "queue": FORWARDED["queue"],
    "steer": FORWARDED["steer"],
    "bg": FORWARDED["bg"],
    "btw": FORWARDED["btw"],
    "goal": FORWARDED["goal"],
    "loop": FORWARDED["loop"],
    "heartbeat": FORWARDED["heartbeat"],
}
COMMAND_LINE = re.compile(r"[!/](?P<name>[a-z][a-z0-9_-]*)(?:\s+(?P<args>.*))?\Z", re.I | re.S)
WRAPPERS = {"friday"}
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
MAX_TYPED_BYTES = 4000
LINE_CHARS = 400  # per line of /history output
OUTPUT_CHARS = 3200  # per /history, /sessions or /help reply: one Slack message
PAGE_CHARS = 3200  # per /commands page: stays inside one Slack message (transport.MAX_CHARS is 3500)
HELP_MATCHES = 12

Reply = Callable[[str], None]


class SupervisorOffline(Exception):
    """The supervisor's local socket is unavailable."""


class SupervisorError(Exception):
    """The supervisor did not accept the command; str(error) is its own short reason, when it gave one."""


def supervisor_request(path: Path, **payload: Any) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        try:
            client.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise SupervisorOffline from exc
        try:
            client.sendall((json.dumps(payload) + "\n").encode())
            with client.makefile("rb") as stream:
                raw = stream.readline(65537)
            response = json.loads(raw) if 0 < len(raw) <= 65536 and raw.endswith(b"\n") else None
        except (OSError, ValueError) as exc:
            raise SupervisorError from exc
    if not isinstance(response, dict) or response.get("ok") is False or response.get("error"):
        reason = response.get("error") if isinstance(response, dict) else None
        raise SupervisorError(reason if isinstance(reason, str) and len(reason) <= 120 else "")
    return response


def clip_lines(text: str, *, keep: str = "start", more: str = "") -> str:
    """Trim long lines and cap the total so one reply is one Slack message; keep the first or the last lines."""
    lines = [line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1] + "…" for line in text.splitlines()]
    ordered = lines if keep == "start" else lines[::-1]
    kept, used = [], 0
    for line in ordered:
        used += len(line) + 1
        if used > OUTPUT_CHARS and kept:
            break
        kept.append(line)
    if len(kept) == len(lines):
        return "\n".join(lines)
    kept = kept if keep == "start" else kept[::-1]
    notice = f"… {len(lines) - len(kept)} more lines not shown. {more}".strip()
    return "\n".join([*kept, notice] if keep == "start" else [notice, *kept])


def atomic_json(path: Path, content: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".runtime-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(content, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def provider_settings(config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    provider = config.get("provider", "claude")
    if provider not in PROVIDERS:
        raise ConfigError(f"Invalid provider. Use {' or '.join(PROVIDERS)}.")
    if provider == "claude":
        return provider, {key: config.get(key, value) for key, value in DEFAULTS.items()}
    codex = config.get("codex", {})
    if not isinstance(codex, dict):
        raise ConfigError("The codex setting in config/runtime.json must be an object.")
    defaults = CodexSettings()
    return provider, {"model": codex.get("model", defaults.model), "effort": codex.get("effort", defaults.effort)}


class CommandRouter:
    def __init__(
        self,
        root: Path,
        *,
        version: str,
        verdict: Callable[[str, str, bool], str],
        export: Callable[[Path, str], None],
        redact: Callable[[str], str],
        platform: str = "Slack",
    ) -> None:
        self.root = root
        self.version = version
        self.verdict = verdict
        self.export = export
        self.redact = redact
        self.platform = platform
        self.runtime_lock = threading.Lock()
        self.socket_path = root / "runtime/ctl.sock"
        self.runtime_path = root / "config/runtime.json"
        self.freeze_path = root / "data/state/freeze"
        self.history_path = root / "scripts/history.py"
        self.commands = json.loads((root / "config/commands.json").read_text(encoding="utf-8"))
        self._ctx = threading.local()
        self.by_name = {
            name: entry
            for entry in self.commands
            for name in (entry["name"], *entry["aliases"])
        }
        self.local = {
            "help": self.help,
            "commands": self.list_commands,
            "status": self.status,
            "whoami": lambda args, user, reply: reply(f"Friday owner ({user})."),
            "version": lambda args, user, reply: reply(f"Friday {self.platform} channel {self.version}."),
            "approve": lambda args, user, reply: reply(self.verdict("allow", args, False)),
            "deny": lambda args, user, reply: reply(self.verdict("deny", args, False)),
            "pause": self.pause,
            "stop": lambda args, user, reply: self.control(reply, "esc", "Sent Escape."),
            "compress": self.compact,
            "new": lambda args, user, reply: self.restart(reply, fresh=True),
            "restart": lambda args, user, reply: self.restart(reply),
            "provider": self.provider,
            "models": self.models,
            "model": lambda args, user, reply: self.setting("model", args, reply),
            "reasoning": lambda args, user, reply: self.setting("effort", args, reply),
            "approvals": self.guard,
            "autoapprove": self.guard,
            "sessions": self.sessions,
            "history": self.show_history,
            "save": self.save_history,
            "title": self.title,
            "resume": self.resume,
        }
        self.load_plugins()
        if any(
            entry["tier"] == "local" and entry["handler"] not in (self.local.keys() | FORWARDED.keys())
            for entry in self.commands
        ):
            raise ValueError("Local command has no handler")

    def load_plugins(self) -> None:
        """Merge handlers from channels/slack/cmds_*.py; each module defines register(router) -> {handler: fn}."""
        for path in sorted((self.root / "channels/slack").glob("cmds_*.py")):
            spec = importlib.util.spec_from_file_location(f"friday_{path.stem}", path)
            if spec is None or spec.loader is None:
                raise ValueError(f"Cannot load command module {path.name}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            handlers = module.register(self)
            clash = handlers.keys() & self.local.keys()
            if clash:
                raise ValueError(f"{path.name} redefines handlers: {sorted(clash)}")
            self.local.update(handlers)

    def current_event(self) -> dict[str, Any]:
        """For plug-in handlers: the Slack event being routed (keys: channel, user, ts, thread_ts?, text)."""
        return self._ctx.event

    def forward_text(self, text: str) -> None:
        """For plug-in handlers: send text to Claude as if the owner had typed it in the current thread."""
        event, forward = self._ctx.event, self._ctx.forward
        forward({**event, "type": "message", "text": text})

    def forward_command(self, name: str, args: str = "") -> None:
        """For plug-in handlers: run the prompt command .claude/commands/<name>.md with these arguments."""
        event, forward = self._ctx.event, self._ctx.forward
        forward(self.command_payload(event, name, args))

    @staticmethod
    def command_payload(event: dict[str, Any], name: str, args: str) -> dict[str, Any]:
        """What Claude receives for a prompt command: the prompt file to follow, with `args` as its $ARGUMENTS."""
        return {
            **event, "type": "command", "name": name, "args": args,
            "file": f".claude/commands/{name}.md",
            "note": "Read this file and follow it; the args field is its $ARGUMENTS.",
        }

    def route(
        self,
        event: dict[str, Any],
        slash: str | None,
        reply: Reply,
        forward: Callable[[dict[str, Any]], None],
    ) -> None:
        text = event["text"].strip()
        command = COMMAND_LINE.fullmatch(f"{slash} {text}" if slash else text)
        if command is None:
            forward(event)
            return

        name, args = command["name"].lower(), (command["args"] or "").strip()
        if name in WRAPPERS:
            if not args:
                self.help("", event["user"], reply)
                return
            wrapped = COMMAND_LINE.fullmatch("/" + args.lstrip("/!"))
            if wrapped is None:
                reply("Use /friday help to see available commands.")
                return
            name, args = wrapped["name"].lower(), (wrapped["args"] or "").strip()

        entry = self.by_name.get(name)
        if entry is None:
            if slash or text[:1] == "!" or command["name"].lower() in WRAPPERS:
                close = difflib.get_close_matches(name, list(self.by_name), n=3, cutoff=0.6)
                hint = f" Did you mean {' or '.join(f'`/{item}`' for item in close)}?" if close else ""
                reply(f"Unknown command.{hint} Use /commands for the full list.")
            else:
                forward(event)
            return

        self._ctx.event, self._ctx.forward = event, forward
        tier = entry["tier"]
        if tier == "na":
            reply(f"n/a on {self.platform}/Claude Code: {entry['reason']}")
            return
        handler = entry["handler"]
        if handler in REQUIRES_ARGS and not args:
            hint = LOCAL_HINTS.get(handler) or entry["args_hint"]
            reply(f"Use `/{entry['name']} {hint}`.")
            return
        if tier == "prompt":
            forward(self.command_payload(event, handler, args))
        elif handler in FORWARDED:
            forward({**event, "type": "message", "text": f"{FORWARD_INSTRUCTIONS[handler]}\n\n/{handler} {args}".rstrip()})
        elif handler == "approve" and text.startswith("!") and not slash:
            reply(self.verdict("allow", args, True))
        else:
            try:
                self.local[handler](args, event["user"], reply)
            except SupervisorOffline:
                reply("supervisor offline")
            except SupervisorError as error:
                reply(f"Claude Code could not take that: {error}." if str(error) else "Supervisor command failed.")
            except (OSError, ValueError, subprocess.SubprocessError):
                reply("The local command failed.")
            except Exception:  # noqa: BLE001 - a plug-in bug must not kill the Slack event thread
                reply("The command hit an internal error.")

    def help(self, args: str, user: str, reply: Reply) -> None:
        if args:
            needle = args.lower().lstrip("/!")
            entries = [
                entry for entry in self.commands
                if any(needle in name for name in (entry["name"], *entry["aliases"]))
            ]
            exact = [entry for entry in entries if needle in (entry["name"], *entry["aliases"])]
            entries = exact or entries
            lines = [self.command_line(entry) for entry in entries[:HELP_MATCHES]]
            if len(entries) > HELP_MATCHES:
                lines.append(f"… {len(entries) - HELP_MATCHES} more matches. Narrow the filter or use /commands.")
            reply("\n".join(lines) or "No matching commands. Use /commands for the full list.")
            return
        usage = "/friday <command> or !<command>" if self.platform == "Slack" else "!<command>"
        reply(
            f"Use {usage} in {self.platform}. "
            "Try /commands for the full list or /help <name> to look up one command.\n"
            "Most used: `/status`, `/new`, `/restart`, `/stop`, `/model`, `/approvals`, `/history`, `/plan`."
        )

    def describe(self, entry: dict[str, Any]) -> str:
        """One line saying what a command does: registry reason or behavior, else the prompt file or a built-in summary."""
        for key in ("reason", "behavior"):
            if entry.get(key):
                return str(entry[key])
        handler = entry.get("handler") or entry["name"]
        if entry["tier"] == "prompt":
            try:
                for line in (self.root / ".claude/commands" / f"{handler}.md").read_text(encoding="utf-8").splitlines():
                    if line.startswith("description:"):
                        return line.partition(":")[2].strip()
            except OSError:
                pass
        return LOCAL_SUMMARIES.get(handler, entry["tier"])

    def command_line(self, entry: dict[str, Any]) -> str:
        aliases = ", ".join(f"/{alias}" for alias in entry["aliases"])
        hint = LOCAL_HINTS.get(entry["name"], entry["args_hint"])
        line = f"`/{entry['name']}{' ' + hint if hint else ''}`"
        return f"{line}{' (' + aliases + ')' if aliases else ''} · {self.describe(entry)}"

    def command_pages(self) -> list[list[str]]:
        """Entries grouped in pages of up to 20 whose text stays under PAGE_CHARS (one Slack message each)."""
        pages: list[list[str]] = [[]]
        used = 0
        for entry in self.commands:
            line = self.command_line(entry)
            if pages[-1] and (len(pages[-1]) >= 20 or used + len(line) + 1 > PAGE_CHARS):
                pages.append([])
                used = 0
            pages[-1].append(line)
            used += len(line) + 1
        return pages

    def list_commands(self, args: str, user: str, reply: Reply) -> None:
        pages = self.command_pages()
        if args and (not re.fullmatch(r"[1-9][0-9]?", args) or int(args) > len(pages)):
            reply(f"Use /commands <page> (1–{len(pages)}).")
            return
        page = int(args or "1")
        reply(f"*Commands · page {page}/{len(pages)}* (next: /commands {page % len(pages) + 1})\n" + "\n".join(pages[page - 1]))

    def status(self, args: str, user: str, reply: Reply) -> None:
        result = supervisor_request(self.socket_path, cmd="status")
        status = result.get("result", result)
        status = status if isinstance(status, dict) else {}
        fields = ("pid", "uptime", "restarts", "provider", "model", "effort", "guard", "channels", "retry_in")
        values = {key: status[key] for key in fields if key in status}
        paused = self.freeze_path.exists()
        values["paused"] = paused
        label = "Codex" if status.get("provider") == "codex" else "Claude Code"
        if status.get("pid"):
            seconds = int(status.get("uptime") or 0)
            up = f"{seconds // 3600}h {seconds % 3600 // 60}m" if seconds >= 3600 else f"{seconds // 60}m {seconds % 60}s"
            summary = f"{label} is running (pid {status['pid']}, up {up}, {status.get('restarts', 0)} restarts)."
        else:
            summary = f"{label} is not running; the supervisor retries in {status.get('retry_in', '?')}s."
        notes = [summary, "Friday is PAUSED (read-only). Use /pause off." if paused else "Friday is active."]
        try:
            provider, settings = provider_settings(self.runtime_config())
            saved = {"provider": provider, **settings}
        except (OSError, ValueError):
            saved = {}
        drift = [key for key in ("provider", "model", "effort")
                 if key in status and key in saved and saved[key] != status[key]]
        if "guard" in status and status["guard"] != ("on" if self.guard_enabled() else "off"):
            drift.append("guard")
        if drift:
            notes.append(f"Saved {', '.join(drift)} differ from the running session. Use /restart to apply.")
        reply("\n".join(notes) + f"\n```{json.dumps(values, indent=2)}```")

    def control(self, reply: Reply, command: str, confirmation: str, **payload: Any) -> None:
        supervisor_request(self.socket_path, cmd=command, **payload)
        reply(confirmation)

    def restart(self, reply: Reply, *, fresh: bool = False, confirmation: str = "") -> None:
        # A restart can terminate this MCP server before the socket response arrives.
        message = confirmation or (
            "Starting a fresh Claude Code session. Give it a few seconds." if fresh
            else "Restarting Claude Code; the conversation continues. Give it a few seconds."
        )
        supervisor_request(self.socket_path, cmd="status")
        reply(message)
        supervisor_request(self.socket_path, cmd="restart", fresh=fresh)

    def pause(self, args: str, user: str, reply: Reply) -> None:
        word = args.split(None, 1)[0].lower() if args.strip() else ""
        if word in ("off", "resume"):
            was_paused = self.freeze_path.exists()
            self.freeze_path.unlink(missing_ok=True)
            reply("Friday resumed." if was_paused else "Friday was not paused.")
            return
        if word == "status":
            reply("Friday is PAUSED (read-only). Use /pause off." if self.freeze_path.exists() else "Friday is not paused.")
            return
        already = self.freeze_path.exists()
        self.freeze_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.freeze_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        reply(
            "Friday is already paused. Use /pause off to resume." if already else
            "Friday paused: read-only (no edits, installs or restarts) until you run /pause off. "
            f"{self.platform} replies and read-only checks still work."
        )

    @contextmanager
    def edit_runtime(self):
        # Slack and Telegram run in separate processes. Lock the directory so replacement of the JSON
        # file does not replace the lock or require a lock file alongside it.
        directory = os.open(self.runtime_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            yield self.runtime_config()
        finally:
            os.close(directory)

    def provider(self, args: str, user: str, reply: Reply) -> None:
        selected = args.strip().lower()
        if selected in ("", "status", "show"):
            provider, settings = provider_settings(self.runtime_config())
            label = " (Claude Code)" if provider == "claude" else ""
            status = f"Provider `{provider}`{label} · model `{settings['model']}` · effort `{settings['effort']}`."
            try:
                running = supervisor_request(self.socket_path, cmd="status").get("provider")
            except (SupervisorOffline, SupervisorError):
                running = None
            if running in PROVIDERS and running != provider:
                status += f" The running provider is `{running}`."
            reply(status)
            return
        if selected not in PROVIDERS:
            reply("Use /provider [claude|codex|status].")
            return
        try:
            with self.edit_runtime() as config:
                if selected == "codex":
                    _, settings = provider_settings({**config, "provider": selected})
                    validate_codex(settings["model"], settings["effort"])
                unchanged = config.get("provider", "claude") == selected
                if not unchanged:
                    config["provider"] = selected
                    atomic_json(self.runtime_path, config)
        except ConfigError as error:
            reply(str(error))
            return
        self.apply_runtime_setting("provider", selected, selected, unchanged, reply)

    def models(self, args: str, user: str, reply: Reply) -> None:
        if args:
            reply("Use /models to list models and efforts for the configured provider.")
            return
        provider, _ = provider_settings(self.runtime_config())
        if provider == "claude":
            reply(f"Claude accepts {', '.join(MODEL_ALIASES)}, full Claude model IDs, and `default`.\n"
                  f"Supported efforts are {', '.join(EFFORTS)}, and `default`.")
            return
        models = codex_models()
        if models is None:
            reply("The local Codex model cache is unavailable. Use `default` or enter a model slug and effort name manually.")
            return
        lines = ["Codex models and supported efforts", "• `default` uses Codex defaults. Effort `default` works with every model."]
        lines.extend(f"• `{model.slug}` — {', '.join(model.efforts) or 'default'}" for model in models)
        reply("\n".join(lines))

    def setting(self, key: str, args: str, reply: Reply) -> None:
        args = args.strip()
        lowered = args.lower()
        if lowered in ("", "status", "show"):
            provider, settings = provider_settings(self.runtime_config())
            command = "/model" if key == "model" else "/reasoning"
            reply(f"{key} is `{settings[key]}` for `{provider}`. Use /models for choices or {command} default to reset.")
            return
        try:
            with self.edit_runtime() as config:
                provider, settings = provider_settings(config)
                if provider == "codex":
                    value = "default" if lowered in ("default", "reset") else args
                    validate_codex(**{**settings, key: value})
                    target = config.setdefault("codex", {})
                else:
                    value = DEFAULTS[key] if lowered in ("default", "reset") else lowered
                    if key == "model" and value not in MODEL_ALIASES and not MODEL_ID.fullmatch(value):
                        raise ConfigError(f"`{args[:60]}` is not a Claude model. Use /models for choices or /model default.")
                    if key == "effort" and value not in EFFORTS:
                        raise ConfigError(f"Use /reasoning <{'|'.join(EFFORTS)}|default>.")
                    target = config
                unchanged = settings[key] == value
                if not unchanged:
                    target[key] = value
                    atomic_json(self.runtime_path, config)
        except ConfigError as error:
            reply(str(error))
            return
        self.apply_runtime_setting(key, value, provider, unchanged, reply)

    def apply_runtime_setting(self, key: str, value: str, provider: str, unchanged: bool, reply: Reply) -> None:
        if unchanged:
            try:
                running = supervisor_request(self.socket_path, cmd="status")
            except (SupervisorOffline, SupervisorError):
                running = {}
            if running.get(key) in (None, value) and running.get("provider", provider) == provider:
                reply(f"{key} is already `{value}`. Settings are unchanged.")
                return
        label = "Codex" if provider == "codex" else "Claude Code"
        try:
            self.restart(reply, confirmation=f"Saved {key} `{value}`. Restarting the session to apply {label} settings.")
        except SupervisorOffline:
            reply(f"Saved {key} `{value}`, but the supervisor is offline. It applies the next time Friday starts.")

    def guard_enabled(self) -> bool:
        try:
            guard = json.loads((self.root / ".claude/settings.json").read_text(encoding="utf-8")).get("guard", {})
            return guard.get("enabled") is True
        except (OSError, ValueError, AttributeError):
            return False

    def guard(self, args: str, user: str, reply: Reply) -> None:
        """Turn the guard (hook, permission rules, approval prompts) on or off in .claude/settings.json."""
        word = args.strip().lower()
        current = self.guard_enabled()
        if word in ("", "status", "show"):
            reply(f"The guard is {'ON: the hook blocks secrets and backups, and high-impact commands ask you to approve' if current else 'OFF: no hook, no approval prompts'}. "
                  "Use /approvals on or /approvals off.")
            return
        if word not in ("on", "off"):
            reply("Use /approvals on (guard: hook + approval prompts for high-impact commands) or /approvals off (no guard, no prompts).")
            return
        if (word == "on") != current:
            with self.runtime_lock:
                path = self.root / ".claude/settings.json"
                settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                settings.setdefault("guard", {})["enabled"] = word == "on"
                path.parent.mkdir(exist_ok=True)
                atomic_json(path, settings)
        else:
            try:
                running = supervisor_request(self.socket_path, cmd="status").get("guard")
            except (SupervisorOffline, SupervisorError):
                running = None
            if running in (None, word):  # nothing to apply: do not interrupt the live session
                reply(f"The guard is already {word}; nothing changed and Claude Code was not restarted.")
                return
        try:
            self.restart(reply, confirmation=f"The guard is now {word}. Restarting to apply; the conversation continues.")
        except SupervisorOffline:
            reply(f"The guard is now {word}, but the supervisor is offline. It applies the next time Claude Code starts.")

    def runtime_config(self) -> dict[str, Any]:
        try:
            config = json.loads(self.runtime_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(config, dict):
            raise ValueError("Runtime must be a JSON object")
        return config

    def history(self, arguments: tuple[str, ...], reply: Reply, *, keep: str = "start", more: str = "") -> None:
        output = self.history_output(arguments, reply)
        if output is not None:
            reply(clip_lines(output.strip(), keep=keep, more=more) if output.strip() else "No history found.")

    def run_history(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(self.history_path), *arguments],
            cwd=self.root,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=15,
            check=False,
        )

    def history_output(self, arguments: tuple[str, ...], reply: Reply) -> str | None:
        if not self.history_path.is_file():
            reply("History integration unavailable.")
            return None
        process = self.run_history(arguments)
        if process.returncode:
            reason = process.stderr.strip()
            safe = reason and "\n" not in reason and len(reason) <= 120 and "Traceback" not in reason
            reply(reason if safe else "History command failed.")
            return None
        return process.stdout

    def show_history(self, args: str, user: str, reply: Reply) -> None:
        action, _, value = args.partition(" ")
        if action == "search" and value.strip() and not value.lstrip().startswith("-"):
            self.search_history(value.strip(), reply)
        elif action == "show" and value.strip() and not value.lstrip().startswith("-"):
            self.history(("show", value.strip()), reply, more="Use /save md <id> to get the whole conversation.")
        elif action.isdecimal() and len(action) <= 3 and not value and 1 <= int(action) <= 100:
            self.history(("tail", action), reply, keep="end", more="Use /history show <id> or /save md <id> for more.")
        elif not args:
            self.history(("tail", "25"), reply, keep="end", more="Use /history show <id> or /save md <id> for more.")
        else:
            reply("Use /history [1–100], /history show <id> or /history search <query>.")

    def search_history(self, query: str, reply: Reply) -> None:
        if not self.history_path.is_file():
            reply("History integration unavailable.")
            return
        process = self.run_history(("search", query))
        if process.returncode:  # raw FTS5 syntax failed (for example `ai-agent`): search the words as plain phrases
            quoted = " ".join('"' + word.replace('"', '""') + '"' for word in query.split())
            process = self.run_history(("search", quoted))
        if process.returncode:
            reply("Search failed. Try simpler words.")
        else:
            reply(clip_lines(process.stdout.strip(), more="Narrow the search.") if process.stdout.strip() else "No history found.")

    def sessions(self, args: str, user: str, reply: Reply) -> None:
        output = self.history_output(("list",), reply)
        if output is None:
            return
        text = clip_lines(output.strip(), more="Use /history search <query> to find others.") if output.strip() else "No history found."
        recent = self.claude_sessions()
        if recent:
            text += "\n*Claude Code sessions* (newest first; resume with /resume <id>)\n" + "\n".join(recent)
        reply(text)

    def claude_sessions(self, limit: int = 5) -> list[str]:
        key = re.sub(r"[^a-zA-Z0-9]", "-", str(self.root))
        found = []
        for path in (self.root / "runtime/claude/projects" / key).glob("*.jsonl"):
            try:
                info = path.stat()
            except OSError:
                continue
            if info.st_size:
                found.append((info.st_mtime, path.stem, info.st_size))
        found.sort(reverse=True)
        return [
            f"{name}  {datetime.fromtimestamp(mtime, timezone.utc):%Y-%m-%d %H:%M} UTC  ({size // 1024} KB)"
            for mtime, name, size in found[:limit]
        ]

    def save_history(self, args: str, user: str, reply: Reply) -> None:
        fmt, _, session_id = args.partition(" ")
        fmt, session_id = fmt.lower(), session_id.strip()
        if fmt not in ("json", "md", "html") or not re.fullmatch(r"[\w][\w.-]{0,127}", session_id):
            reply("Use /save <json|md|html> <history-id>. Find ids with /sessions. The export goes to the owner DM.")
            return
        transcript = self.history_output(("show", session_id), reply)
        if transcript is None:
            return
        transcript = self.redact(transcript)
        if fmt == "json":
            transcript = json.dumps({"id": session_id, "transcript": transcript}, ensure_ascii=False)
        elif fmt == "html":
            transcript = f'<!doctype html><meta charset="utf-8"><pre>{html.escape(transcript)}</pre>'
        directory = self.root / "runtime"
        directory.mkdir(exist_ok=True)
        title = f"history-{session_id}.{fmt}"
        with tempfile.TemporaryDirectory(dir=directory, prefix="slack-export-") as temporary:
            path = Path(temporary) / title
            path.write_text(transcript, encoding="utf-8")
            self.export(path, title)
        reply("Exported history to the owner DM.")

    def title(self, args: str, user: str, reply: Reply) -> None:
        self.tui_history("/rename", args, reply)

    def resume(self, args: str, user: str, reply: Reply) -> None:
        self.tui_history("/resume", args, reply)

    def compact(self, args: str, user: str, reply: Reply) -> None:
        self.tui_history("/compact", args, reply)

    def tui_history(self, command: str, args: str, reply: Reply) -> None:
        if not args and command != "/compact":
            reply("Provide a session title." if command == "/rename" else "Provide a Claude Code session ID or title.")
            return
        if CONTROL_CHARS.search(args):
            reply("Use a single line of text.")
            return
        text = f"{command} {args}".rstrip()
        if len(text.encode("utf-8")) > MAX_TYPED_BYTES:
            reply("That is too long to type into Claude Code (about 4000 bytes at most).")
            return
        done = {
            "/compact": "Requested context compaction." + (" With your focus instructions." if args else ""),
        }.get(command, f"Sent {command} to Claude Code.")
        self.control(reply, "type", done, text=text)
