#!/usr/bin/env python3
"""Generate the Slack command reference from Friday's command registry."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from channels.slack.commands import FORWARDED, LOCAL_HINTS

# Snapshot of Slack app registrations from the cutover manifest.
REGISTERED = frozenset("""
/friday /new /save /retry /title /branch /compress /rollback /stop /approve /deny /bg
/btw /agents /queue /steer /goal /loop /plan /subgoal /context /profile /sethome /resume
/sessions /model /codex-runtime /personality /footer /yolo /approvals /reasoning /busy
/memory /bundles /learn /suggestions /blueprint /curator /kanban /reload-mcp /reload-
skills /commands /help /restart /usage /pause /history /config /skills
""".split())

TIERS = {"local": "Local", "prompt": "Prompt", "na": "Unavailable"}
LOCAL_BEHAVIOR = {
    "help": "Show command syntax or filter by command name or alias.",
    "commands": "List commands in pages of 20.",
    "status": "Show supervisor status and whether Friday is paused.",
    "whoami": "Show the authenticated Slack owner ID.",
    "version": "Show the Slack channel server version.",
    "approve": "Approve the latest pending request. Use `!approve <request-id>` for a specific request.",
    "deny": "Deny the latest pending request and optionally include a reason.",
    "pause": "Create the freeze file. Use `!pause off` to remove it.",
    "stop": "Send Escape to the running Claude Code session.",
    "new": "Restart Claude Code with a fresh conversation.",
    "restart": "Restart Claude Code and continue the latest conversation when available.",
    "compress": "Submit `/compact` in the Claude Code terminal.",
    "model": "Show or change the interactive model. A change restarts the session.",
    "reasoning": "Show or change interactive effort. A change restarts the session.",
    "approvals": "Turn the guard on or off: `off` (default: no hook, no prompts), `on` (hook plus approval prompts for high-impact commands), or show it. Restarts Claude to apply.",
    "autoapprove": "Same as `/approvals`: `on`, `off` or `status`.",
    "sessions": "List sessions in the migrated history archive.",
    "history": "Show the latest 25 chat messages by default, open a session, or search the archive.",
    "save": "Export an archived conversation to the owner's DM.",
    "title": "Submit `/rename` in the Claude Code terminal.",
    "resume": "Submit `/resume` in the Claude Code terminal.",
}


def behavior(root: Path, entry: dict[str, Any]) -> str:
    if entry["tier"] == "na":
        return entry["reason"]
    handler = entry["handler"]
    if entry["tier"] == "local" and entry.get("behavior"):
        return entry["behavior"]
    if entry["tier"] == "prompt":
        command = (root / ".claude/commands" / f"{handler}.md").read_text(encoding="utf-8")
        return next(
            line.removeprefix("description: ")
            for line in command.splitlines() if line.startswith("description: ")
        )
    if handler in FORWARDED:
        return "Forwarded to Claude. " + FORWARDED[handler]
    return LOCAL_BEHAVIOR[handler]


def render(root: Path, registered: frozenset[str] = REGISTERED) -> str:
    entries = json.loads((root / "config/commands.json").read_text(encoding="utf-8"))
    wrapper = (
        "Use `/friday name` to run a command through the registered Friday wrapper."
        if "/friday" in registered
        else "The `/friday name` wrapper works once the workspace owner registers `/friday`."
    )
    lines = [
        "# Friday commands",
        "",
        "Generated from `config/commands.json` by `tools/gen_command_table.py`.",
        "Slash registrations reflect the saved Slack app manifest.",
        "Type `!name` as a Slack message or use a listed `/name` slash command.",
        wrapper,
    ]
    lines.extend([
        "Append arguments after the command name. Aliases work with `!` and any registered wrapper.",
        "",
        "Local commands use Friday's router. Rows marked **Forwarded to Claude** pass guidance to",
        "the session. Prompt commands use the corresponding files in `.claude/commands/`.",
        "Unavailable commands return their listed reason.",
    ])
    for tier, title in TIERS.items():
        lines.extend([
            "", f"## {title} (`{tier}`)", "",
            "| Command | Aliases | Arguments | Slack input | Behavior |",
            "| --- | --- | --- | --- | --- |",
        ])
        for entry in sorted((item for item in entries if item["tier"] == tier), key=lambda item: item["name"]):
            name = entry["name"]
            aliases = entry["aliases"]
            hint = entry["args_hint"]
            if tier == "local":
                hint = {"help": "[name filter]", "pause": "[off]"}.get(name, LOCAL_HINTS.get(name, hint))
            slash = [f"`/{word}`" for word in (name, *aliases) if f"/{word}" in registered]
            fields = [
                f"`{name}`",
                ", ".join(f"`{alias}`" for alias in aliases) or "—",
                f"`{hint}`" if hint else "—",
                ", ".join([*slash, f"`!{name}`"]),
                behavior(root, entry),
            ]
            lines.append("| " + " | ".join(field.replace("|", r"\|") for field in fields) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="write docs/COMMANDS.md instead of stdout")
    parser.add_argument("--manifest", type=Path, help="use a Slack manifest export for registration status")
    args = parser.parse_args(argv)
    registered = REGISTERED
    if args.manifest:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        registered = frozenset(item["command"] for item in manifest["features"].get("slash_commands", []))
    output = render(ROOT, registered)
    if args.write:
        (ROOT / "docs/COMMANDS.md").write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)


if __name__ == "__main__":
    main()
