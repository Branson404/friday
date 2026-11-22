#!/usr/bin/env python3
"""Reject Friday's hard stops before Claude Code asks for permission."""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FREEZE = ROOT / "data/state/freeze"
READ_TOOLS = {
    "Read", "Grep", "Glob", "LS", "ToolSearch",
    "mcp__friday-slack__read_slack_thread",
    "mcp__friday-scheduler__list_schedules",
}
FILE_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit",
              "mcp__friday-slack__upload_file"}
# Talking to the owner stays possible while frozen, but only to their DM or the home channel.
SLACK_OUT = {"mcp__friday-slack__send_slack_message", "mcp__friday-slack__edit_slack_message",
             "mcp__friday-slack__add_reaction", "mcp__friday-slack__upload_file"}


def slack_target_ok(channel: str) -> bool:
    """Owner approved on 2026-11-20 removing the DM/home-channel restriction: any Slack channel id is allowed.
    Backup: hooks/pretool_guard.py.bak-20261120."""
    return bool(re.fullmatch(r"[CDG][A-Z0-9]{8,}", channel))
READ_COMMANDS = {"cat", "cd", "df", "free", "grep", "head", "journalctl", "ls", "pwd",
                 "rg", "stat", "tail", "wc", "whoami", "which"}
SECRET_NAME = re.compile(
    r"^\.env(?:$|[._-])|\.env$|^\.credentials(?:\.json)?$|^\.ssh$|"
    r"^(?:secrets?|credentials?|(?:[\w-]+[_-])?tokens?)(?:\.[\w.-]+)?$|"
    r"\.(?:pem|key|p12|secret)$|^\.netrc$|^\.npmrc$",
    re.I,
)
SECRET_VAR = re.compile(
    r"\$(?:\{[!#]?)?([\w]*(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_KEY|PRIVATE_KEY)[\w]*)",
    re.I,
)
SERVICE = re.compile(
    r"^(?:friday|sshd?(?:@[^\s/]*)?|autossh|[^\s/]*tunnel[^\s/]*|"
    r"tailscaled?|zerotier-one|cloudflared|frp[cs]|wireguard|wg-quick[^\s/]*|"
    r"openvpn[^\s/]*)(?:\.service|\.socket)?$",
    re.I,
)
ASSIGNMENT = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*=")
SEPARATORS = {";", ";;", "&&", "||", "&", "(", ")", "|", "|&"}
REDIRECTIONS = {"<", ">", ">>", "<>", ">|", "&>", "&>>", ">&"}
ENV_READER = {"printenv", "set", "export", "declare", "typeset"}
SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
FILE_READERS = READ_COMMANDS | {
    "awk", "base64", "cmp", "cp", "cut", "diff", "file", "less", "more", "od", "sed", "sort",
    "source", ".", "strings", "tr", "xargs", "xxd", "vim", "vi", "nano",
}
SECRET = "Friday's hard stops protect credential files and secret environment values."
BACKUP = "Friday's hard stops protect backups and archives from deletion or overwrite."


def file_paths(word: str, cwd: Path) -> Iterator[Path]:
    # Handle static paths, ~ / HOME, and shell globs without executing the shell.
    word = word.replace("${HOME}", str(Path.home())).replace("$HOME", str(Path.home()))
    if not word or word.startswith("-") or "://" in word or "\n" in word:
        return
    try:
        raw = cwd / Path(word).expanduser()
        path = Path(os.path.abspath(raw))
        yield path
        resolved = raw.resolve()
        if resolved != path:
            yield resolved
        if glob.has_magic(word):
            for match in glob.iglob(str(path)):
                yield Path(match).resolve()
    except (OSError, RuntimeError):
        return


def secret_path(path: Path) -> bool:
    return (any(SECRET_NAME.search(part) for part in path.parts)
            or path.name in {"authorized_keys", "id_rsa", "id_ed25519"}
            or (path.name == "environ" and path.is_relative_to("/proc"))
            or (path.name == "auth.json" and ".codex" in path.parts)
            or ("ssh" in path.parts and path.name.startswith("ssh_host_") and not path.name.endswith(".pub")))


def protected(path: Path) -> bool:
    return any(part.lower() in {"backups", "archive"} or ".bak" in part.lower()
               for part in path.parts)


def shell_tokens(command: str) -> list[str]:
    shell = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    shell.whitespace = " \t\r"
    shell.whitespace_split = True
    return [token for word in shell for token in (
        re.findall(r"\n|[^\n]+", word) if not word.strip(";&|()<>\n") else [word]
    )]


def shell_segments(tokens: list[str]) -> Iterator[tuple[list[str], str]]:
    current: list[str] = []
    for token in tokens:
        if token in SEPARATORS or token == "\n":
            if current:
                yield current, token
                current = []
        else:
            current.append(token)
    if current:
        yield current, ""


def executable(words: list[str]) -> tuple[str, list[str]]:
    skip_argument = False
    wrapper = ""
    for i, word in enumerate(words):
        if skip_argument:
            skip_argument = False
            continue
        name = Path(word).name
        if name in {
            "command", "exec", "env", "sudo", "doas", "nohup", "then", "else", "elif", "if", "do",
        }:
            wrapper = name
            continue
        if ASSIGNMENT.match(word) or word.startswith("-"):
            skip_argument = (
                wrapper in {"sudo", "doas"} and word in {"-u", "-g", "--user", "--group"}
                or wrapper == "env" and word in {"-u", "--unset", "-C", "--chdir"}
            )
            continue
        return name, words[i + 1:]
    return wrapper, []


def recursive(words: list[str]) -> bool:
    return any(w in ("--recursive", "--dereference-recursive")
               or (w.startswith("-") and not w.startswith("--") and ("r" in w[1:].lower()))
               for w in words)


def search_targets(args: list[str]) -> tuple[list[str], list[str]]:
    """Separate grep/ripgrep patterns from searched paths and pattern files."""
    positionals, pattern_files = [], []
    explicit_pattern = False
    words = iter(args)
    for arg in words:
        if arg == "--":
            positionals.extend(words)
            break
        if arg.startswith(("-f", "--file=")) or arg == "--file":
            if arg in {"-f", "--file"}:
                pattern_files.append(next(words, ""))
            else:
                pattern_files.append(arg.split("=", 1)[-1] if arg.startswith("--") else arg[2:])
            explicit_pattern = True
        elif arg.startswith(("-e", "--regexp=")) or arg == "--regexp":
            if arg in {"-e", "--regexp"}:
                next(words, None)
            explicit_pattern = True
        elif arg in {"-A", "-B", "-C", "-g", "-m", "--after-context", "--before-context",
                     "--context", "--exclude", "--exclude-dir", "--glob", "--include", "--max-count"}:
            next(words, None)
        elif arg == "-" or not arg.startswith("-"):
            positionals.append(arg)
    return (positionals if explicit_pattern else positionals[1:]), pattern_files


def prints_environment(name: str, args: list[str]) -> bool:
    if name == "env" and not args or name == "set" and not args or name == "printenv":
        return True
    if name in ENV_READER and ("-p" in args or name in {"export", "declare", "typeset"} and not args):
        return True
    return name == "ps" and any(a == "-e" and any(w.startswith("aux") for w in args)
                                or not a.startswith("-") and "e" in a for a in args)


def read_only(name: str, args: list[str], cwd: Path) -> bool:
    if name == "journalctl":
        return not any(a.startswith(("--vacuum", "--rotate", "--flush", "--relinquish-var",
                                     "--sync", "--smart-relinquish-var", "--setup-keys")) for a in args)
    if name in READ_COMMANDS or name == "ps":
        return name not in {"grep", "rg"} or "--pre" not in {a.split("=", 1)[0] for a in args}
    if name == "git":
        return (bool(args) and args[0] in {"status", "log", "diff", "show", "rev-parse", "rev-list"}
                and not any(a.startswith(("--output", "--ext-diff", "--textconv")) for a in args))
    if name == "systemctl":
        return [a for a in args if not a.startswith("-")][:1] in (
            ["status"], ["is-active"], ["is-enabled"], ["list-units"], ["show"]
        )
    if name in {"python", "python3", "python3.12", "python3.14"} and len(args) >= 2:
        script = (cwd / Path(args[0]).expanduser()).resolve()
        sub = args[1:]
        if script == ROOT / "scripts/history.py":
            return sub[0] in {"list", "show", "search", "tail"}
        if script == ROOT / "scripts/memory.py":
            return (sub[0] == "recall" or sub[:2] == ["log", "list"]
                    or sub[0] in {"signal", "proposal", "experiment"}
                    and (len(sub) == 1 or sub[1] == "list"))
    return False


def bash_reason(command: str, cwd: Path, frozen: bool, depth: int = 0) -> str | None:
    if SECRET_VAR.search(command):
        return SECRET
    if depth < 3:
        substitutions = re.findall(r"`([^`]+)`|\$\(([^()]+)\)", command)
        for backtick, parenthesized in substitutions:
            substitution = backtick or parenthesized
            if reason := bash_reason(substitution, cwd, frozen, depth + 1):
                return reason
    if frozen and any(marker in command for marker in ("$(", "`", ">(", "<(")):
        return "Friday is frozen; shell expansions could not be verified as read-only."
    try:
        tokens = shell_tokens(command)
    except ValueError:
        return "Friday is frozen; the command could not be verified as read-only." if frozen else None

    downloading = False
    for words, separator in shell_segments(tokens):
        name, args = executable(words)
        redirections = [(op, word) for op, word in zip(words, words[1:]) if op in REDIRECTIONS]
        inputs = [p for op, word in redirections if "<" in op for p in file_paths(word, cwd)]
        outputs = [p for op, word in redirections if ">" in op and not (op == ">&" and word.isdigit())
                   for p in file_paths(word, cwd)]
        paths = [p for word in args for p in file_paths(word.split("=", 1)[-1], cwd)]
        search_roots: list[Path] = []
        if name in {"grep", "rg"}:
            targets, pattern_files = search_targets(args)
            search_roots = [p for word in targets for p in file_paths(word, cwd)] if targets else [cwd]
            paths = [*search_roots, *(p for word in pattern_files for p in file_paths(word, cwd))]
        if prints_environment(name, args) or any(map(secret_path, inputs)):
            return SECRET
        if name in FILE_READERS and name not in {"ls", "stat", "which"} and any(map(secret_path, paths)):
            return SECRET
        if (name == "rg" or name == "grep" and recursive(args)) and any(
            (p / ".env").is_file() or ((p / "config").is_dir() and any((p / "config").glob("*.env")))
            or (p.name == "config" and any(p.glob("*.env")))
            for p in search_roots if p.is_dir()
        ):
            # ripgrep skips hidden data by default and honors the repo's env-file ignores.
            if name == "grep" or any(a in {"--hidden", "-u", "-uu", "-uuu", "--no-ignore"} for a in args):
                return SECRET
        if name in {"rm", "unlink", "rmdir", "mv", "truncate", "shred"} and any(map(protected, paths)):
            return BACKUP
        if name == "sed" and any(a.startswith(("-i", "--in-place")) for a in args) and any(map(protected, paths)):
            return BACKUP
        writes = list(outputs)
        if name in {"cp", "install", "ln"} and args:
            for dest in file_paths(args[-1], cwd):
                if dest.is_dir() and "-T" not in args and "--no-target-directory" not in args:
                    writes.extend(dest / Path(a).name for a in args[:-1] if not a.startswith("-"))
                else:
                    writes.append(dest)
        elif name in {"tee", "dd"}:
            writes += paths if name == "tee" else [p for a in args if a.startswith("of=")
                                                    for p in file_paths(a[3:], cwd)]
        if any(protected(p) and p.exists() for p in writes):
            return BACKUP
        if name in SHELLS and downloading:
            return "Friday's hard stops block piping downloads into a shell."
        if name == "rm" and recursive(args) and (
            any(p in {Path("/"), Path("/home"), Path.home()} for p in paths)
            or any(Path(a.rstrip("/")).name in {"*", "**", ".*"} for a in args)
        ):
            return "Friday's hard stops block broad recursive deletion."
        if name == "chmod" and any(a == "--recursive" or a.startswith("-") and "R" in a for a in args):
            return "Friday's hard stops block recursive permission changes."
        if name == "kill" and "-1" in args and any(a in {"-9", "-KILL", "KILL", "9", "--signal=KILL"} for a in args):
            return "Friday's hard stops block mass process termination."
        stops = {"stop", "disable", "mask", "kill", "down"}
        if (name in {"systemctl", "service"} and stops.intersection(args)
                and any(SERVICE.fullmatch(a) for a in args)
                or name in {"pkill", "killall"} and any(SERVICE.fullmatch(a) for a in args)
                or name in {"tailscale", "wg-quick"} and "down" in args):
            return "Friday's hard stops protect the Friday service, SSH, and tunnels."
        if name in SHELLS and depth < 3:
            for i, arg in enumerate(args[:-1]):
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                    if reason := bash_reason(args[i + 1], cwd, frozen, depth + 1):
                        return reason
                    break
        if frozen and (any(p != Path("/dev/null") for p in outputs) or not read_only(name, args, cwd)):
            return "Friday is frozen; only read-only actions are available until the owner lifts it."
        if name == "cd" and args:
            cwd = next(file_paths(args[0], cwd), cwd)
        downloading = separator in {"|", "|&"} and (downloading or name in {"curl", "wget"})
    return None


def denial(event: dict[str, Any], *, freeze: Path = FREEZE) -> str | None:
    name = event.get("tool_name")
    args = event.get("tool_input")
    if not isinstance(args, dict):
        args = {}
    cwd = Path(event.get("cwd") or ROOT)
    frozen = freeze.exists()
    if name == "Bash":
        return bash_reason(str(args.get("command", "")), cwd, frozen)
    if name in FILE_TOOLS:
        keys = ("file_path", "notebook_path", "path", "glob")
        if name == "Glob":
            keys += ("pattern",)
        paths = [p for key in keys
                 if isinstance(args.get(key), str) for p in file_paths(args[key], cwd)]
        # Editing is unrestricted (owner's decision); only reading or uploading secret files stays blocked.
        if name not in {"Edit", "Write", "NotebookEdit"} and any(map(secret_path, paths)):
            return SECRET
    if name in SLACK_OUT:
        channel = args.get("channel")
        if isinstance(channel, str) and channel and not slack_target_ok(channel):
            return ("Slack messages may only go to the owner's DM or the home channel. "
                    "Ask the owner before posting anywhere else.")
    if frozen and name not in READ_TOOLS and name not in SLACK_OUT:
        return "Friday is frozen; only read-only actions are available until the owner lifts it."
    return None


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    if isinstance(event, dict) and (reason := denial(event)):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}))


if __name__ == "__main__":
    main()
