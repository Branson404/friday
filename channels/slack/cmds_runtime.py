"""Runtime, settings and tooling commands for Slack.

yolo, busy, config, codex-runtime, tools, toolsets, plugins, reload, reload-mcp, reload-skills, bundles,
platforms, platform and update. Everything here is read-only except yolo (the same switch as /approvals) and
the three reload commands (a session restart, the same as /restart). Nothing reads credentials: the MCP
config is read for server names only and the .env files are never opened.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from channels.slack.commands import provider_settings

Reply = Callable[[str], None]

MAX_SKILLS = 30


def clip(text: object, width: int = 140) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def supervisor_status(router: Any) -> dict[str, Any] | None:
    """The live supervisor status, or None when it is not reachable."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(router.socket_path))
            client.sendall(b'{"cmd": "status"}\n')
            with client.makefile("rb") as stream:
                raw = stream.readline(65537)
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("ok") is not False else None


def saved_runtime(router: Any) -> dict[str, Any]:
    try:
        return router.runtime_config()
    except (OSError, ValueError):
        return {}


def guard_info(router: Any) -> dict[str, Any]:
    """State and counts of the `guard` section in .claude/settings.json, plus enabled plugins (no secrets)."""
    settings = read_json(router.root / ".claude/settings.json")
    settings = settings if isinstance(settings, dict) else {}
    guard = settings.get("guard") if isinstance(settings.get("guard"), dict) else {}
    permissions = guard.get("permissions") if isinstance(guard.get("permissions"), dict) else {}
    rules = {key: [r for r in permissions.get(key, []) if isinstance(r, str)] if isinstance(permissions.get(key), list) else []
             for key in ("allow", "ask", "deny")}
    asked: list[str] = []
    for rule in rules["ask"]:
        if rule.startswith("Bash("):
            word = rule.removeprefix("Bash(").removesuffix(")").split(" ")[0].rstrip("*")
            if word and word not in asked:
                asked.append(word)
    plugins = settings.get("enabledPlugins")
    return {"enabled": guard.get("enabled") is True, "allow": rules["allow"], "counts": {k: len(v) for k, v in rules.items()},
            "ask_commands": asked, "plugins": sorted(plugins) if isinstance(plugins, dict) else []}


def mcp_servers(root: Path) -> list[str]:
    generated = root / "runtime/mcp.generated.json"
    data = read_json(generated if generated.is_file() else root / "config/mcp.json")
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return sorted(servers) if isinstance(servers, dict) else []  # names only; the env block holds tokens


def front_matter(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[:40]
    except (OSError, UnicodeError):
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    key = ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"([A-Za-z_-]+):\s*(.*)", line)
        if match and not line.startswith(" "):
            key, value = match[1], match[2].strip()
            fields[key] = "" if value in (">", "|", ">-", "|-") else value.strip("\"'")
        elif key and line.startswith(" "):
            fields[key] = f"{fields[key]} {line.strip()}".strip()
    return fields


def register(router: Any) -> dict[str, Callable[[str, str, Reply], None]]:
    root: Path = router.root

    # yolo ------------------------------------------------------------------------------------------
    def yolo(args: str, user: str, reply: Reply) -> None:
        word = args.strip().lower()
        if word in ("", "toggle"):
            word = "on" if guard_info(router)["enabled"] else "off"
        if word not in ("on", "off", "status", "show"):
            reply("Use /yolo on (guard off: no prompts, no hook), /yolo off (guard on) "
                  "or /yolo status. It is the same switch as /approvals.")
            return
        router.guard({"on": "off", "off": "on"}.get(word, "status"), user, reply)

    # busy ------------------------------------------------------------------------------------------
    def busy(args: str, user: str, reply: Reply) -> None:
        mode = args.strip().lower()
        if mode in ("queue", "steer", "interrupt"):
            lead = {
                "queue": "There is no global queue mode to switch. To hold something for the next turn, send `/queue <prompt>`.",
                "steer": "There is no global steer mode to switch. To redirect the current task, send `/steer <prompt>`.",
                "interrupt": "There is no global interrupt mode to switch. To stop the current task, send `/stop`.",
            }[mode]
        elif mode in ("", "status", "show"):
            lead = "Messages you send while Claude is working are not dropped: Claude Code keeps them and reads them as soon as it reaches a stopping point."
        else:
            reply("Use /busy or /busy status. For one message: /queue <prompt>, /steer <prompt> or /stop.")
            return
        reply(f"{lead}\n"
              "• `/steer <prompt>` redirects the task in progress\n"
              "• `/queue <prompt>` holds a request for the next turn\n"
              "• `/stop` sends Escape to interrupt right now\n"
              "How a message is treated is chosen per message; there is no setting to change it.")

    # config / tools / toolsets / codex-runtime -------------------------------------------------------
    def config(args: str, user: str, reply: Reply) -> None:
        saved = saved_runtime(router)
        live = supervisor_status(router)
        provider, settings = provider_settings(saved)
        model, effort = settings["model"], settings["effort"]
        info = guard_info(router)
        guard = "on" if info["enabled"] else "off"
        lines = ["*Friday runtime*"]
        if live is None:
            lines.append("• The supervisor is not reachable")
        else:
            active = live.get("provider", "claude")
            lines.append(f"• Running `{active}` with `{live.get('model')}` / `{live.get('effort')}`, guard {live.get('guard')}, pid {live.get('pid')}, restarts {live.get('restarts')}")
            if (active, live.get("model"), live.get("effort"), live.get("guard")) != (provider, model, effort, guard):
                lines.append("• Saved settings differ from the running ones; they apply on the next restart (/restart)")
        file_note = "saved" if router.runtime_path.is_file() else "defaults, nothing saved yet"
        lines.append(f"• Provider `{provider}` · model `{model}` · effort `{effort}` ({file_note})")
        if provider == "codex":
            sandbox = "workspace-write" if info["enabled"] else "sandbox bypassed"
            lines.append(f"• Guard {guard.upper()} ({sandbox})")
        else:
            lines.append(f"• Guard {guard.upper()}" + ("" if info["enabled"] else " (no hook, no approval prompts)")
                         + f" · rules in .claude/settings.json: {info['counts']['allow']} allow · {info['counts']['ask']} ask · {info['counts']['deny']} deny")
        times = saved.get("compact_at") or []
        lines.append(f"• Scheduled /compact: {', '.join(times) if times else 'none'} · timezone `{saved.get('tz', 'Asia/Kolkata')}`")
        lines.append(f"• Paused (freeze file): {'yes' if router.freeze_path.exists() else 'no'}")
        servers = mcp_servers(root)
        lines.append(f"• MCP servers: {', '.join(f'`{name}`' for name in servers) or 'none found'}")
        lines.append("Change settings with /provider, /model, /reasoning, and /approvals.")
        reply("\n".join(lines))

    def tools(args: str, user: str, reply: Reply) -> None:
        word = args.strip().lower()
        if word not in ("", "list", "show", "status"):
            reply("Friday cannot enable or disable tools from Slack. Use /tools to see how they are handled, "
                  "/approvals to turn the guard on or off.")
            return
        info = guard_info(router)
        lines = [f"*Tools* (guard {'ON' if info['enabled'] else 'OFF'})"]
        if info["enabled"]:
            lines.append(f"• Run without asking: {', '.join(info['allow'])}")
            lines.append(f"• Still ask: {info['counts']['ask']} rules (see /toolsets) · {info['counts']['deny']} secret-file denies")
        else:
            lines.append("• Everything runs without asking: Claude Code is launched with --dangerously-skip-permissions.")
        servers = mcp_servers(root)
        lines.append(f"• MCP: {', '.join(f'`{name}`' for name in servers) or 'none found'}")
        lines.append("Claude Code also ships its own built-in tools (files, shell, web, agents).")
        reply("\n".join(lines))

    def toolsets(args: str, user: str, reply: Reply) -> None:
        info = guard_info(router)
        if not info["ask_commands"]:
            reply("No guard rules are readable in .claude/settings.json. /tools shows how tools are handled.")
            return
        reply("\n".join([
            f"*Tool sets* (the guard section of .claude/settings.json; used only while the guard is on, now {'ON' if info['enabled'] else 'OFF'})",
            f"• Run without asking: {', '.join(info['allow'])}",
            f"• Still ask: {info['counts']['ask']} rules, for `{'`, `'.join(info['ask_commands'][:60])}`",
            f"• Blocked: {info['counts']['deny']} secret-file reads",
            "Turn the guard on or off with /approvals on|off.",
        ]))

    def codex(args: str, user: str, reply: Reply) -> None:
        router.provider("status", user, reply)

    # plugins ---------------------------------------------------------------------------------------
    def plugins(args: str, user: str, reply: Reply) -> None:
        word = args.strip().lower()
        if word and word not in ("list", "show", "status"):
            reply("Friday does not install or update plugins from Slack, because installs are high impact. "
                  "To change them, run `claude plugin` on the server, or ask me in chat and I will propose the exact step.")
            return
        info = guard_info(router)
        installed: list[str] = []
        data = read_json(root / "runtime/claude/plugins/installed_plugins.json")
        if isinstance(data, dict):
            found = data.get("plugins", data)
            installed = sorted(found) if isinstance(found, dict) else []
        enabled = info["plugins"]
        lines = ["*Plugins*",
                 f"• Enabled in project settings: {', '.join(f'`{n}`' for n in enabled) or 'none'}",
                 f"• Installed for this session: {', '.join(f'`{n}`' for n in installed) or 'none'}",
                 "Built-in Claude Code extras are not listed. Skills are separate: see /bundles."]
        reply("\n".join(lines))

    # reload ----------------------------------------------------------------------------------------
    def reloader(what: str) -> Callable[[str, str, Reply], None]:
        def run(args: str, user: str, reply: Reply) -> None:
            router.restart(
                reply,
                confirmation=f"Restarting Claude Code to reload {what}. The conversation continues; "
                             "anything Claude is doing right now is interrupted.",
            )
        return run

    # bundles ---------------------------------------------------------------------------------------
    def bundles(args: str, user: str, reply: Reply) -> None:
        directory = root / ".claude/skills"
        entries = []
        for skill in sorted(directory.glob("*/SKILL.md")) if directory.is_dir() else []:
            meta = front_matter(skill)
            entries.append(f"• `{meta.get('name') or skill.parent.name}` — {clip(meta.get('description', 'no description'))}")
        commands = len(list((root / ".claude/commands").glob("*.md"))) if (root / ".claude/commands").is_dir() else 0
        if not entries:
            reply(f"No project skills found in `.claude/skills`. {commands} prompt commands in `.claude/commands`.")
            return
        extra = f"\n…and {len(entries) - MAX_SKILLS} more" if len(entries) > MAX_SKILLS else ""
        reply(f"*Project skills ({len(entries)})*\n" + "\n".join(entries[:MAX_SKILLS]) + extra
              + f"\n{commands} prompt commands in `.claude/commands`. Ask `/skills <topic>` to inspect one; /reload-skills restarts to pick up edits.")

    # platforms -------------------------------------------------------------------------------------
    def platforms(args: str, user: str, reply: Reply) -> None:
        live = supervisor_status(router)
        offline = os.environ.get("FRIDAY_OFFLINE") == "1"
        lines = ["*Platforms*"]
        current = router.platform.lower()
        channels = (live or {}).get("channels", [f"friday-{current}"])
        for name in ("slack", "telegram"):
            if f"friday-{name}" in channels:
                status = "connected" if name == current else "enabled"
                mode = "offline test harness" if offline else {"slack": "Socket Mode", "telegram": "long polling"}[name]
                lines.append(f"• `{name}` — {status} ({mode})")
        if live is None:
            lines.append("• Claude Code session — not reachable right now")
        else:
            lines.append(f"• Claude Code session — running, pid {live.get('pid')}, up {duration(float(live.get('uptime') or 0))}, restarts {live.get('restarts')}")
        lines.append(f"• Freeze (/pause) — {'on' if router.freeze_path.exists() else 'off'}")
        reply("\n".join(lines))

    def platform(args: str, user: str, reply: Reply) -> None:
        action = args.strip().lower().split(" ")[0]
        if action in ("", "list", "status"):
            platforms(args, user, reply)
        elif action in ("pause", "resume"):
            reply("Friday cannot pause individual messaging channels from chat. "
                  "/pause freezes what Friday may do (read-only) while it keeps answering here. Use /pause off to resume.")
        else:
            reply("Use /platform list to see the enabled messaging channels.")

    # update ----------------------------------------------------------------------------------------
    def update(args: str, user: str, reply: Reply) -> None:
        executable = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        version = "unknown"
        try:
            done = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=5, check=False)
            if done.returncode == 0 and done.stdout.strip():
                version = clip(done.stdout.strip(), 80)
        except (OSError, subprocess.SubprocessError):
            pass
        reply(f"Installed Claude Code: `{version}`. I do not update it from Slack: an update swaps the program under the "
              "running session, and automatic updates are switched off for Friday on purpose.\n"
              "To update by hand: stop work you care about, run `claude update` in a terminal on the server, then send /restart here "
              "so the new version starts. Or ask me in chat and I will propose the steps first.")

    return {
        "runtime_yolo": yolo, "runtime_busy": busy, "runtime_config": config, "runtime_tools": tools,
        "runtime_toolsets": toolsets, "runtime_codex": codex, "runtime_plugins": plugins,
        "runtime_reload": reloader("config/runtime.json, the command table, MCP servers and skills"),
        "runtime_reload_mcp": reloader("the MCP servers and their config"),
        "runtime_reload_skills": reloader("skills and slash commands"),
        "runtime_bundles": bundles, "runtime_platforms": platforms, "runtime_platform": platform,
        "runtime_update": update,
    }
