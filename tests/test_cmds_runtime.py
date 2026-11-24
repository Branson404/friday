from __future__ import annotations

import json
import os
import shutil
import socketserver
import stat
import threading
from pathlib import Path

import pytest

from channels.slack.commands import CommandRouter
from channels.slack.transport import Redactor

ROOT = Path(__file__).resolve().parents[1]
OWNER = "UOWNER"
SECRET = "xoxb-123456789-abcdefghij"
LOCAL = ["yolo", "busy", "config", "codex-runtime", "tools", "toolsets", "plugins", "reload", "reload-mcp",
         "reload-skills", "bundles", "platforms", "platform", "update"]
NA = ["fast", "quit"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "friday"
    for sub in ("config", "channels/slack", "bin", ".claude/skills/alpha", ".claude/skills/beta",
                ".claude/commands", "runtime", "data/state"):
        (root / sub).mkdir(parents=True)
    shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
    for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
        shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
    (root / ".claude/settings.json").write_text(json.dumps({
        "guard": {"enabled": False, "permissions": {
            "allow": ["Bash", "Edit"], "ask": ["Bash(sudo *)", "Bash(rm *)", "Bash(systemctl restart *)"], "deny": ["d", "e", "f"]}},
        "enabledPlugins": {"demo@market": True},
    }))
    (root / "config/mcp.json").write_text(json.dumps({"mcpServers": {
        "friday-slack": {"command": "x", "env": {"SLACK_BOT_TOKEN": SECRET}},
        "friday-scheduler": {"command": "y"},
    }}))
    (root / ".claude/skills/alpha/SKILL.md").write_text("---\nname: alpha\ndescription: Does alpha things.\n---\nbody")
    (root / ".claude/skills/beta/SKILL.md").write_text("---\nname: beta\ndescription: >\n  Folded beta\n  description.\n---\n")
    (root / ".claude/commands/one.md").write_text("---\ndescription: x\n---\n$ARGUMENTS")
    fake = tmp_path / "bin"
    fake.mkdir()
    claude = fake / "claude"
    claude.write_text("#!/bin/sh\necho '9.9.9 (Claude Code)'\n")
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")

    received, replies, forwards = [], [], []
    status = {"ok": True, "pid": 321, "uptime": 7300, "restarts": 2, "model": "m-run", "effort": "low",
              "guard": "off"}
    sock = root / "runtime/ctl.sock"

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            received.append(request)
            self.wfile.write(json.dumps(status if request["cmd"] == "status" else {"ok": True}).encode() + b"\n")

    holder = {}

    def start():
        server = holder["server"] = socketserver.UnixStreamServer(str(sock), Handler)
        holder["thread"] = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        holder["thread"].start()
    router = CommandRouter(root, version="test", verdict=lambda *a: "", export=lambda *a: None, redact=Redactor().text)

    def run(text, slash=None):
        replies.clear(), forwards.clear()
        event = {"type": "message", "channel": "C", "ts": "1.1", "user": OWNER, "text": text}
        router.route(event, slash, replies.append, forwards.append)
        return "\n".join(replies)

    class Env:
        pass

    e = Env()
    e.root, e.router, e.run, e.received, e.forwards, e.start = root, router, run, received, forwards, start
    yield e
    if holder:
        holder["server"].shutdown()
        holder["thread"].join(timeout=2)
        holder["server"].server_close()


def test_registry_tiers(env):
    by_name = {entry["name"]: entry for entry in env.router.commands}
    for name in LOCAL:
        assert by_name[name]["tier"] == "local" and by_name[name]["handler"] in env.router.local
    for name in NA:
        assert by_name[name]["tier"] == "na" and "legacy" not in by_name[name]["reason"].lower()
    assert by_name["quit"]["aliases"] == ["exit"] and by_name["platforms"]["aliases"] == ["gateway"]
    assert by_name["reload-mcp"]["aliases"] == ["reload_mcp"] and by_name["codex-runtime"]["aliases"] == ["codex_runtime"]
    assert "/fast" in env.run("/fast") or "n/a" in env.run("!fast")


def test_yolo_is_approvals(env):
    env.start()
    settings = env.root / ".claude/settings.json"
    guard_on = lambda: json.loads(settings.read_text())["guard"]["enabled"]
    assert "guard is OFF" in env.run("/yolo status")  # the default: no prompts, no hook
    assert "guard is now on" in env.run("/yolo off") and guard_on() is True  # yolo off = guard back on
    assert "guard is now off" in env.run("!yolo") and guard_on() is False  # toggles
    assert json.loads(settings.read_text())["enabledPlugins"] == {"demo@market": True}  # the rest of the file is untouched
    assert "Use /yolo on" in env.run("/yolo bogus")
    assert [r for r in env.received if r["cmd"] == "restart"] == [{"cmd": "restart", "fresh": False}] * 2


def test_busy_and_codex(env):
    assert "/steer" in env.run("/busy") and "/stop" in env.run("/busy status")
    assert "no global queue mode" in env.run("/busy queue")
    assert "Use /busy" in env.run("/busy nonsense")
    out = env.run("/codex_runtime codex_app_server")
    assert "Claude Code" in out and "claude-sonnet-5-5" in out


def test_config_never_shows_secrets_and_counts(env):
    (env.root / "config/runtime.json").write_text(json.dumps({"model": "saved-m", "compact_at": ["13:30"], "tz": "UTC"}))
    env.start()
    out = env.run("/config")
    assert SECRET not in out and "SLACK_BOT_TOKEN" not in out
    assert "saved-m" in out and "m-run" in out and "13:30" in out and "UTC" in out
    assert "apply on the next restart" in out
    assert "2 allow · 3 ask · 3 deny" in out and "Guard OFF" in out
    assert "friday-slack" in out and "friday-scheduler" in out


def test_config_without_supervisor_or_runtime_file(env):
    out = env.run("/config")
    assert "not reachable" in out and "defaults, nothing saved yet" in out and "claude-sonnet-5-5" in out


def test_tools_toolsets_plugins(env):
    out = env.run("/tools")
    assert "guard OFF" in out and "Everything runs without asking" in out and "friday-slack" in out and SECRET not in out
    assert "cannot enable or disable" in env.run("/tools disable Bash")
    settings = json.loads((env.root / ".claude/settings.json").read_text())
    settings["guard"]["enabled"] = True
    (env.root / ".claude/settings.json").write_text(json.dumps(settings))
    on = env.run("/tools list")
    assert "guard ON" in on and "Run without asking: Bash, Edit" in on and "3 rules" in on
    sets = env.run("/toolsets")
    assert "sudo" in sets and "systemctl" in sets and "now ON" in sets and "3 secret-file reads" in sets
    out = env.run("/plugins")
    assert "demo@market" in out and "Installed for this session: none" in out
    (env.root / "runtime/claude/plugins").mkdir(parents=True)
    (env.root / "runtime/claude/plugins/installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {"x@y": []}}))
    assert "x@y" in env.run("/plugins list")
    assert "does not install or update" in env.run("/plugins update")


def test_reload_commands_restart(env):
    env.start()
    for text, word in (("/reload", "MCP servers"), ("/reload-mcp", "MCP servers"), ("!reload_skills", "skills"),
                       ("/friday reload-mcp", "MCP servers")):
        out = env.run(text)
        assert "Restarting Claude Code" in out and word in out
    assert [r for r in env.received if r["cmd"] == "restart"] == [{"cmd": "restart", "fresh": False}] * 4
    assert not env.forwards


def test_reload_offline_reports(env):
    assert env.run("/reload") == "supervisor offline"


def test_bundles(env):
    out = env.run("/bundles")
    assert "`alpha` — Does alpha things." in out and "`beta` — Folded beta description." in out
    assert "1 prompt commands" in out
    shutil.rmtree(env.root / ".claude/skills")
    assert "No project skills" in env.run("/bundles")


def test_platforms(env, monkeypatch):
    monkeypatch.setenv("FRIDAY_OFFLINE", "0")
    env.start()
    out = env.run("/gateway")
    assert "`slack` — connected" in out and "pid 321" in out and "2h 1m" in out and "Freeze (/pause) — off" in out
    (env.root / "data/state/freeze").touch()
    assert "Freeze (/pause) — on" in env.run("/platform list")
    assert "cannot pause individual messaging channels" in env.run("/platform pause slack")
    assert "Use /platform list" in env.run("/platform foo")
    assert not (env.root / "data/state/freeze").read_text()  # nothing was written by the command


def test_platforms_offline(env):
    assert "not reachable" in env.run("/platforms")


def test_update_is_read_only(env):
    out = env.run("/update")
    assert "9.9.9 (Claude Code)" in out and "claude update" in out and "/restart" in out
    assert env.received == [] and not env.forwards


def test_na_replies(env):
    assert env.run("/fast").startswith("n/a on Slack/Claude Code:") and "/reasoning" in env.run("!fast")
    assert "Friday runs all the time" in env.run("/exit --delete")
