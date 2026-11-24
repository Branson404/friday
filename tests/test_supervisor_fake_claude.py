"""Executable fixture copied as fake_claude.py for offline PTY tests."""

from __future__ import annotations

import json
import os
import select
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any


def event(kind: str, **fields: Any) -> None:
    with Path("runtime/fake-events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": kind, **fields}) + "\n")


def output(text: str) -> None:
    os.write(1, text.encode())


def theme_dialog() -> None:
    output("\x1b[2JChoose the text style that looks best\n  with your terminal\n")
    output("❯ 1. Auto (match terminal)\n  2. Dark mode\n  3. Light mode\n")


def security_dialog() -> None:
    output("\x1b[2JSecurity notes:\n  Claude can make mistakes.\n  Press Enter to continue\n")


def trust_dialog() -> None:
    output(f"\x1b[2JAccessing workspace: {Path.cwd()}\n")
    output("Quick safety check: Is this a project you created\n  or one you trust?\n")
    output("❯ 1. No, exit\n  2. Yes, I trust this folder\n")


def dev_dialog() -> None:
    output("\x1b[2J\x1b[33mWARNING: Loading  development channels\x1b[0m\n")
    output("❯ 1. I am using this for\n   local   development\n  2. Exit\nEnter to confirm\n")


def permission_dialog() -> None:
    output("\x1b[2JTool permission request\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n")


def ready() -> None:
    output("\x1b[2Jfake Claude ready\n❯ \n")


def main() -> int:
    with open("/dev/tty", "rb") as terminal:
        rows, columns = termios.tcgetwinsize(terminal.fileno())
    tty.setraw(0)
    event(
        "spawn", args=sys.argv[1:], terminal=[rows, columns],
        offline=os.environ.get("FRIDAY_OFFLINE"),
        protocol=os.environ.get("MCP_PROTOCOL_NEGOTIATION"),
        demo_mode="IS_DEMO" in os.environ,
        config_dir=os.environ.get("CLAUDE_CONFIG_DIR"),
        disable_autoupdater=os.environ.get("DISABLE_AUTOUPDATER"),
    )
    if Path("runtime/reject-continue").exists() and "--continue" in sys.argv:
        output("No conversation found\n")
        return 0
    if Path("runtime/reject-continue-quietly").exists() and "--continue" in sys.argv:
        return 2
    dialogs = (
        ("theme", theme_dialog, b"\r"),
        ("security", security_dialog, b"\r"),
        ("trust", trust_dialog, b"\x1b[B\r"),
        ("development", dev_dialog, b"1\r"),
    )
    for name, show, expected in dialogs:
        show()
        reply = bytearray()
        while key := os.read(0, 1):
            reply.extend(key)
            if key == b"\r":
                break
        event("startup_answer", dialog=name, keys=reply.hex())
        if reply != expected:
            return 1
        if Path("runtime/repeat-dialog").exists():
            show()
            readable, _, _ = select.select([0], [], [], 0.3)
            event("repeated_answer", dialog=name, answered=bool(readable))
            if readable:
                return 1
    if Path("runtime/mcp-consent").exists():
        for name in (arg.removeprefix("server:") for arg in sys.argv if arg.startswith("server:")):
            output(f"\x1b[2JNew MCP server found in this project: {name}\n")
            output("❯ 1. Use this MCP server\n  2. Use this and all future MCP servers\n  3. Continue without this MCP server\n")
            event("mcp_answer", name=name, key=os.read(0, 1).hex())
    if secret := os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        output("synthetic credential: " + secret[:12])
        time.sleep(0.15)
        output(secret[12:] + "\n")
    ready()
    line = b""
    while byte := os.read(0, 1):
        if byte == b"\x1b":
            event("escape")
            line = b""
            ready()
        elif byte == b"\x15":
            event("clear")
            line = b""
        elif byte == b"\r":
            event("input", text=line.decode())
            if line == b"exit":
                return 0
            ready()
            line = b""
        else:
            line += byte
            if line == b"modal-race":
                permission_dialog()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
