"""Launcher configuration and Claude Code session discovery."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
MESSAGING_CHANNELS = ("friday-slack", "friday-telegram")
CHANNELS = (*MESSAGING_CHANNELS, "friday-scheduler")
CLAUDE_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN",)


def read_guard(root: Path) -> dict:
    """The `guard` section of .claude/settings.json: the enabled flag, the permission rules, the PreToolUse hook."""
    try:
        guard = json.loads((root / ".claude/settings.json").read_text(encoding="utf-8")).get("guard", {})
    except (OSError, ValueError, AttributeError):
        return {}
    return guard if isinstance(guard, dict) else {}


def guard_enabled(root: Path) -> bool:
    return read_guard(root).get("enabled") is True


def permission_flags(root: Path) -> list[str]:
    """Guard off (the default): launch with no permission system and no hook at all.

    Guard on: Claude's default permission mode, with the guard section's rules and hook passed as --settings.
    """
    guard = read_guard(root)
    if guard.get("enabled") is not True:
        return ["--dangerously-skip-permissions"]
    overlay: dict = {"permissions": guard.get("permissions", {})}
    if isinstance(guard.get("hook"), dict):
        # Claude refuses a settings file that declares PreToolUse outside its top-level "hooks", so the section
        # keeps the hook as a plain command and the real hook structure is built here, only when the guard is on.
        overlay["hooks"] = {"PreToolUse": [{"hooks": [{"type": "command", **guard["hook"]}]}]}
    return ["--permission-mode", "default", "--settings", json.dumps(overlay, separators=(",", ":"))]


SLACK_KEYS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS", "SLACK_HOME_CHANNEL", "SLACK_OWNER_DM")
TELEGRAM_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS")
EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultracode"}


class ConfigError(ValueError):
    """Configuration errors safe to show without exposing file contents."""


@dataclass(frozen=True)
class Runtime:
    model: str = "claude-sonnet-5-5"
    effort: str = "high"
    compact_at: frozenset[str] = frozenset()
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("Asia/Kolkata"))


def load_runtime(path: Path) -> Runtime:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Runtime()
    except (OSError, ValueError, RecursionError):
        raise ConfigError("cannot read config/runtime.json") from None
    if not isinstance(data, dict):
        raise ConfigError("config/runtime.json must contain a JSON object")
    default = Runtime()
    model = data.get("model", default.model)
    effort = data.get("effort", default.effort)
    times = data.get("compact_at", [])
    tz = data.get("tz", default.tz.key)
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@/+\-]*", model):
        raise ConfigError("invalid model in config/runtime.json")
    if not isinstance(effort, str) or effort not in EFFORTS:
        raise ConfigError("invalid effort in config/runtime.json")
    if not isinstance(times, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", item)
        for item in times
    ):
        raise ConfigError("compact_at must be a list of HH:MM times")
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise ConfigError("tz must be an IANA timezone name") from None
    return Runtime(model, effort, frozenset(times), zone)


def read_credentials(path: Path, keys: tuple[str, ...], *, optional: bool) -> dict[str, str]:
    values = dict.fromkeys(keys, "")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ConfigError(f"config/{path.name} must be a regular mode-600 file")
            if info.st_uid != os.getuid():
                raise ConfigError(f"config/{path.name} must be owned by the service user")
            for number, line in enumerate(handle, 1):
                key, separator, raw = line.strip().removeprefix("export ").partition("=")
                key = key.strip()
                if key not in values:
                    continue
                try:
                    parts = shlex.split(raw, comments=True)
                    if not separator or len(parts) > 1 or "\x00" in raw:
                        raise ValueError
                except ValueError:
                    raise ConfigError(f"invalid assignment in config/{path.name} line {number}") from None
                values[key] = parts[0] if parts else ""
    except FileNotFoundError:
        if optional:
            return values
        raise ConfigError(f"missing config/{path.name}") from None
    except (OSError, UnicodeError):
        raise ConfigError(f"cannot read config/{path.name}") from None
    if not optional:
        for key, value in values.items():
            if not value:
                raise ConfigError(f"missing {key} in config/{path.name}")
    return values


def build_env(root: Path, *, offline: bool) -> dict[str, str]:
    home = Path.home()
    paths = [part for part in os.environ.get("PATH", os.defpath).split(os.pathsep) if part.startswith("/")]
    config = root / "config"
    slack = read_credentials(config / "slack.env", SLACK_KEYS, optional=True)
    telegram = read_credentials(config / "telegram.env", TELEGRAM_KEYS, optional=True)
    slack_enabled = any(slack.values())
    telegram_enabled = any(telegram.values())
    if not slack_enabled and not telegram_enabled:
        if not offline:
            raise ConfigError("no messaging channel configured; set up config/slack.env or config/telegram.env")
        slack_enabled = telegram_enabled = True
    if not offline:
        for filename, values, required in (
            ("slack.env", slack, SLACK_KEYS[:3]), ("telegram.env", telegram, TELEGRAM_KEYS),
        ):
            if any(values.values()):
                for key in required:
                    if not values[key].strip():
                        raise ConfigError(f"missing {key} in config/{filename}")
    telegram_owner = telegram["TELEGRAM_ALLOWED_USERS"].strip()
    if telegram_owner and not re.fullmatch(r"[0-9]*[1-9][0-9]*", telegram_owner):
        raise ConfigError("TELEGRAM_ALLOWED_USERS must contain one positive numeric Telegram user ID")

    return {
        "HOME": str(home),
        "PATH": os.pathsep.join(dict.fromkeys([*paths, str(home / ".local/bin"), "/usr/local/bin", "/bin", "/usr/bin"])),
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "TERM": "xterm-256color",
        "TMPDIR": str(root / "runtime/tmp"),
        "CLAUDE_CONFIG_DIR": str(root / "runtime/claude"),
        "CLAUDE_CODE_MCP_ALLOWLIST_ENV": "1",
        "DISABLE_AUTOUPDATER": "1",
        # Load MCP tool schemas up front so replies are one direct call, not a ToolSearch detour.
        "ENABLE_TOOL_SEARCH": "false",
        "MCP_PROTOCOL_NEGOTIATION": "legacy",
        "FRIDAY_ROOT": str(root),
        "FRIDAY_OFFLINE": "1" if offline else "0",
        "FRIDAY_SLACK_ENABLED": "1" if slack_enabled else "0",
        "FRIDAY_TELEGRAM_ENABLED": "1" if telegram_enabled else "0",
        "FRIDAY_PERMISSION_SESSION": uuid.uuid4().hex if slack_enabled and telegram_enabled else "",
        "FRIDAY_INJECT_PORT": os.environ.get("FRIDAY_INJECT_PORT", "8811"),
        "FRIDAY_TELEGRAM_INJECT_PORT": os.environ.get("FRIDAY_TELEGRAM_INJECT_PORT", "8812"),
        "FRIDAY_NOTIFY_ON_START": os.environ.get("FRIDAY_NOTIFY_ON_START", "0"),
        **read_credentials(config / "claude.env", CLAUDE_KEYS, optional=offline),
        **slack,
        **telegram,
    }


def active_channels(env: dict[str, str]) -> tuple[str, ...]:
    return tuple(name for name in CHANNELS if name not in MESSAGING_CHANNELS or
                 env[f"FRIDAY_{name.removeprefix('friday-').upper()}_ENABLED"] == "1")


def generate_mcp_config(root: Path, channels: tuple[str, ...]) -> None:
    try:
        data = json.loads((root / "config/mcp.json").read_text(encoding="utf-8"))
        servers = data["mcpServers"]
        if not isinstance(servers, dict) or not set(channels) <= servers.keys():
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ConfigError("config/mcp.json must define the enabled Friday channels") from None
    data["mcpServers"] = {name: entry for name, entry in servers.items()
                          if name not in MESSAGING_CHANNELS or name in channels}
    target = root / "runtime/mcp.generated.json"
    target.parent.mkdir(mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".mcp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def find_claude(env: dict[str, str], stub: Path | None) -> str:
    executable = shutil.which(str(stub.resolve()) if stub is not None else "claude", path=env["PATH"])
    if executable is None:
        raise ConfigError("Claude executable is missing or cannot be executed")
    return executable


def build_command(
    executable: str, root: Path, runtime: Runtime, *, resume: bool, channels: tuple[str, ...],
) -> list[str]:
    command = [
        executable, "--model", runtime.model, "--effort", runtime.effort,
        "--setting-sources", "project,local", "--strict-mcp-config",
        "--mcp-config", str(root / "runtime/mcp.generated.json"),
        *permission_flags(root),
        "--dangerously-load-development-channels", *(f"server:{name}" for name in channels),
    ]
    if resume:
        command.append("--continue")
    return command


@dataclass(frozen=True)
class Transcript:
    path: Path
    modified_ns: int
    size: int


def newest_transcript(root: Path, config_dir: Path) -> Transcript | None:
    key = re.sub(r"[^a-zA-Z0-9]", "-", str(root))
    project = config_dir / "projects" / key
    candidates = []
    for path in project.glob("*.jsonl"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size:
            candidates.append(Transcript(path, info.st_mtime_ns, info.st_size))
    return max(candidates, key=lambda item: (item.modified_ns, item.path.name), default=None)
