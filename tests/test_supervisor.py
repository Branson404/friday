from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from friday_config import (  # noqa: E402
    CHANNELS, CLAUDE_KEYS, SLACK_KEYS, ConfigError, build_env, guard_enabled, permission_flags,
    load_runtime, newest_transcript, read_credentials,
)
from friday_terminal import startup_dialog  # noqa: E402
from fridayd import Backoff, QUICK_EXIT  # noqa: E402


def eventually(probe: Callable[[], Any], timeout: float = 4) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = probe()
            if result:
                return result
        except (FileNotFoundError, ConnectionRefusedError, json.JSONDecodeError):
            pass
        time.sleep(0.025)
    pytest.fail("condition did not become true before timeout")


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.run = root / "runtime"
        self.config = root / "config"
        self.run.mkdir()
        self.config.mkdir()
        shutil.copyfile(ROOT / "config/mcp.json", self.config / "mcp.json")
        stub = root / "fake_claude.py"
        source = Path(__file__).with_name("test_supervisor_fake_claude.py").read_text(encoding="utf-8")
        stub.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        stub.chmod(0o700)
        self.env = {**os.environ, "FRIDAY_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.command = [
            sys.executable, str(ROOT / "bin/fridayd.py"), "--root", str(root),
            "--claude-bin", str(stub),
        ]

    def request(self, cmd: str, **fields: Any) -> dict[str, Any]:
        return self.raw(json.dumps({"cmd": cmd, **fields}).encode() + b"\n")

    def raw(self, request: bytes) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(str(self.run / "ctl.sock"))
            client.sendall(request)
            with client.makefile("rb") as stream:
                return json.loads(stream.readline())

    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "bin/fridayctl"), "--root", str(self.root), *args],
            env=self.env, capture_output=True, text=True, timeout=7,
        )

    def events(self, kind: str) -> list[dict[str, Any]]:
        try:
            lines = (self.run / "fake-events.jsonl").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [event for line in lines if (event := json.loads(line))["kind"] == kind]

    def transcript(self, name: str = "conversation") -> Path:
        key = re.sub(r"[^a-zA-Z0-9]", "-", str(self.root))
        project = self.run / "claude/projects" / key
        project.mkdir(parents=True, exist_ok=True)
        path = project / f"{name}.jsonl"
        path.write_text('{"type":"user"}\n', encoding="utf-8")
        return path

    def ready(self) -> bool:
        return "fake Claude ready" in self.request("screen")["screen"]

    def start(self) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self.command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def credentials(self, file: str, assignments: dict[str, str]) -> Path:
        path = self.config / file
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            for key, value in assignments.items():
                handle.write(f"{key}={value}\n")
        return path


@pytest.fixture
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Workspace:
    # Keep the control socket path within the Unix socket address limit.
    return Workspace(tmp_path_factory.mktemp("wp"))


@pytest.fixture
def launch(workspace: Workspace) -> Iterator[Callable[[], subprocess.Popen[str]]]:
    processes: list[subprocess.Popen[str]] = []

    def start() -> subprocess.Popen[str]:
        process = workspace.start()
        processes.append(process)
        return process

    yield start
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


def test_dialogs_and_control_socket(workspace: Workspace, launch: Callable[[], subprocess.Popen[str]]) -> None:
    (workspace.run / "repeat-dialog").touch()
    (workspace.run / "mcp-consent").touch()
    workspace.env["IS_DEMO"] = "1"
    process = launch()
    eventually(workspace.ready)
    socket_path = workspace.run / "ctl.sock"
    assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((workspace.run / "screen.txt").stat().st_mode) == 0o600
    assert [(event["dialog"], event["keys"]) for event in workspace.events("startup_answer")] == [
        ("theme", "0d"), ("security", "0d"), ("trust", "1b5b420d"), ("development", "310d"),
    ]
    assert [(event["dialog"], event["answered"]) for event in workspace.events("repeated_answer")] == [
        ("theme", False), ("security", False), ("trust", False), ("development", False),
    ]
    assert [event["key"] for event in workspace.events("mcp_answer")] == ["0d", "0d", "0d"]
    spawn = workspace.events("spawn")[0]
    assert spawn["terminal"] == [50, 200]
    assert (spawn["offline"], spawn["protocol"]) == ("1", "legacy")
    assert spawn["demo_mode"] is False
    assert spawn["config_dir"] == str(workspace.run / "claude")
    assert spawn["disable_autoupdater"] == "1"
    assert spawn["args"] == [
        "--model", "claude-sonnet-5-5", "--effort", "high",
        "--setting-sources", "project,local", "--strict-mcp-config",
        "--mcp-config", str(workspace.run / "mcp.generated.json"),
        "--dangerously-skip-permissions",  # guard off (the default) launches without permission checks
        "--dangerously-load-development-channels",
        "server:friday-slack", "server:friday-telegram", "server:friday-scheduler",
    ]
    status = workspace.request("status")
    assert status["pid"] > 0 and status["uptime"] > 0
    assert (status["model"], status["effort"], status["guard"]) == ("claude-sonnet-5-5", "high", "off")
    assert status["restarts"] == 0
    assert status["channels"] == ["friday-slack", "friday-telegram", "friday-scheduler"]
    assert workspace.raw(b"not-json\n")["ok"] is False
    assert workspace.request("restart", fresh=1)["ok"] is False
    assert workspace.request("type", text="line\nwith Enter")["ok"] is False
    assert workspace.request("type", text="danger\x1b")["ok"] is False
    literal = "Escape 'quoted' $dollars 🚀"
    before_type = time.monotonic()
    assert workspace.cli("type", literal).returncode == 0
    assert time.monotonic() - before_type >= 0.4
    typed = eventually(lambda: workspace.events("input"))[0]
    assert typed["text"] == literal
    assert workspace.events("clear") == [{"kind": "clear"}]
    assert workspace.request("esc") == {"ok": True}
    eventually(lambda: workspace.events("escape"))
    assert workspace.cli("screen").returncode == 0
    assert "started Claude Code" in workspace.cli("logs").stdout
    assert workspace.cli("stop", "--daemon").returncode == 0
    assert process.wait(timeout=6) == 0
    assert not socket_path.exists()
    assert workspace.cli("status").stderr.strip() == "fridayctl: supervisor offline"


def test_restart_resume_fresh_and_runtime_reload(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]],
) -> None:
    launch()
    eventually(workspace.ready)
    before = workspace.request("status")
    workspace.transcript()
    (workspace.config / "runtime.json").write_text('{"model":"claude-opus-4-8","effort":"medium"}', encoding="utf-8")
    (workspace.root / ".claude").mkdir()
    (workspace.root / ".claude/settings.json").write_text(json.dumps({"guard": {
        "enabled": True, "permissions": {"allow": ["Bash"], "ask": ["Bash(rm *)"], "deny": []},
        "hook": {"command": "true"},
    }}), encoding="utf-8")
    assert workspace.request("restart")["ok"]
    eventually(lambda: len(workspace.events("spawn")) == 2 and workspace.ready())
    status = workspace.request("status")
    assert (status["model"], status["effort"], status["guard"]) == ("claude-opus-4-8", "medium", "on")
    assert status["pid"] != before["pid"] and status["restarts"] == 1
    resumed = workspace.events("spawn")[1]["args"]
    assert "--continue" in resumed
    assert resumed[resumed.index("--permission-mode") + 1] == "default"  # guard on: Claude's default mode + the guard section
    assert json.loads(resumed[resumed.index("--settings") + 1])["permissions"]["ask"] == ["Bash(rm *)"]
    assert "--dangerously-skip-permissions" not in resumed
    assert workspace.cli("restart", "--fresh").returncode == 0
    eventually(lambda: len(workspace.events("spawn")) == 3 and workspace.ready())
    assert "--continue" not in workspace.events("spawn")[2]["args"]
    assert workspace.request("status")["restarts"] == 2


@pytest.mark.parametrize("reason", ["reject-continue", "reject-continue-quietly"])
def test_failed_continue_falls_back_after_backoff(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]], reason: str,
) -> None:
    workspace.transcript()
    (workspace.run / reason).touch()
    launch()
    deferred = eventually(lambda: (status := workspace.request("status"))["retry_in"] > 0 and status)
    assert 0 < deferred["retry_in"] <= 5
    assert deferred["pid"] is None and len(workspace.events("spawn")) == 1
    assert "--continue" in workspace.events("spawn")[0]["args"]
    eventually(workspace.ready, timeout=7)
    assert "--continue" not in workspace.events("spawn")[1]["args"]
    assert "continuation failed" in workspace.cli("logs").stdout


def test_lock_keeps_existing_daemon_in_control(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]],
) -> None:
    launch()
    eventually(workspace.ready)
    status = workspace.request("status")
    duplicate = subprocess.run(workspace.command, env=workspace.env, capture_output=True, text=True, timeout=5)
    assert duplicate.returncode == 1
    assert "already running" in duplicate.stderr
    assert workspace.request("status")["pid"] == status["pid"]
    assert len(workspace.events("spawn")) == 1


def test_permission_modal_prevents_enter_on_pending_input(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]],
) -> None:
    launch()
    eventually(workspace.ready)
    assert workspace.request("type", text="modal-race")["ok"] is False
    assert workspace.request("type", text="/compact")["ok"] is False
    assert workspace.events("input") == []
    assert workspace.request("esc")["ok"]
    eventually(lambda: workspace.events("escape"))
    assert workspace.request("type", text="exit")["ok"]
    eventually(lambda: workspace.request("status")["retry_in"] > 0)


def test_scheduled_compaction_runs_once_in_local_minute(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]],
) -> None:
    # 02:30 UTC is 08:00 in India. A fixed clock avoids a real minute boundary.
    frozen_clock = f"""
import sys
from datetime import datetime, UTC
sys.path.insert(0, {str(ROOT / "bin")!r})
import fridayd
class FrozenTime:
    @staticmethod
    def now(tz):
        return datetime(2026, 11, 20, 2, 30, tzinfo=UTC).astimezone(tz)
fridayd.datetime = FrozenTime
sys.exit(fridayd.main())
"""
    workspace.command[1:2] = ["-c", frozen_clock]
    (workspace.config / "runtime.json").write_text(
        json.dumps({"compact_at": ["08:00"], "tz": "Asia/Kolkata"}), encoding="utf-8",
    )
    launch()
    assert eventually(lambda: workspace.events("input"))[0]["text"] == "/compact"
    assert workspace.request("type", text="after compact")["ok"]
    eventually(lambda: len(workspace.events("input")) >= 2)
    assert [event["text"] for event in workspace.events("input")] == ["/compact", "after compact"]


def test_credentials_are_private_and_redacted(
    workspace: Workspace, launch: Callable[[], subprocess.Popen[str]],
) -> None:
    token = "stub-value-only-1234567"
    path = workspace.credentials("claude.env", {CLAUDE_KEYS[0]: token})
    workspace.credentials("slack.env", {name: "stub" for name in SLACK_KEYS})
    assert build_env(workspace.root, offline=False)[CLAUDE_KEYS[0]] == token
    path.chmod(0o644)
    rejected = launch()
    assert rejected.wait(timeout=5) == 1
    _, stderr = rejected.communicate()
    assert "mode-600" in stderr and token not in stderr
    path.chmod(0o600)
    launch()
    eventually(workspace.ready)
    screen = workspace.request("screen")["screen"]
    assert "synthetic credential: [REDACTED]" in screen
    assert token not in screen
    assert token not in (workspace.run / "screen.txt").read_text(encoding="utf-8")
    assert token not in workspace.cli("logs").stdout
    link = workspace.config / "linked.env"
    link.symlink_to(path)
    with pytest.raises(ConfigError, match="cannot read"):
        read_credentials(link, CLAUDE_KEYS, optional=True)


def test_offline_requires_explicit_stub(workspace: Workspace) -> None:
    attempt = subprocess.run(workspace.command[:-2], env=workspace.env, capture_output=True, timeout=5)
    assert attempt.returncode == 2
    assert b"offline mode requires --claude-bin" in attempt.stderr


def test_backoff_caps_and_resets_after_stable_run() -> None:
    backoff = Backoff()
    assert [backoff.after_exit(0) for _ in range(9)] == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert backoff.after_exit(QUICK_EXIT) == 5
    assert backoff.after_exit(0) == 5


def test_discovery_only_considers_nonempty_transcripts_in_current_workspace(workspace: Workspace) -> None:
    transcript = workspace.transcript()
    transcript.with_name("empty.jsonl").touch()
    transcript.with_name("linked.jsonl").symlink_to(transcript)
    state = workspace.run / "claude"
    assert newest_transcript(workspace.root, state).path == transcript
    assert newest_transcript(workspace.root / "other-directory", state) is None


@pytest.mark.parametrize("data", [
    "[]", '{"model":"--dangerously-skip-permissions"}', '{"effort":[]}',
    '{"compact_at":["25:00"]}', '{"tz":"No/Such_Zone"}',
])
def test_rejects_invalid_runtime(workspace: Workspace, data: str) -> None:
    path = workspace.config / "runtime.json"
    path.write_text(data, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_runtime(path)


BYPASS_WARNING = (
    "WARNING: Claude Code running in Bypass Permissions mode\n"
    "In Bypass Permissions mode, Claude Code will not ask for your approval before running potentially dangerous commands.\n"
    "By proceeding, you accept all responsibility for actions taken while running in Bypass Permissions mode.\n"
    "https://code.claude.com/docs/en/security\n❯ No, exit\n  Yes, I accept\nEnter to confirm · Esc to cancel\n"
)


def test_bypass_permissions_consent_is_accepted_with_down_then_enter() -> None:
    assert startup_dialog(BYPASS_WARNING, str(ROOT)) == (("bypass permissions warning",), b"\x1b[B\r")
    squeezed = "WARNING:ClaudeCoderunninginBypassPermissionsmode\n❯No,exit\nYes,Iaccept\nEntertoconfirm·Esctocancel\n"
    assert startup_dialog(squeezed, str(ROOT)) == (("bypass permissions warning",), b"\x1b[B\r")  # as the TUI really renders it
    # A tool permission prompt that merely mentions bypass mode is never answered for the owner.
    assert startup_dialog(BYPASS_WARNING + "Do you want to proceed?\nEsc to cancel · Tab to amend\n", str(ROOT)) is None
    assert startup_dialog("Bypass Permissions mode is on. ❯ Yes\n", str(ROOT)) is None


def test_bypass_consent_is_answered_although_its_selected_line_looks_like_a_composer() -> None:
    """The real failure: "❯ No, exit" reads as a composer ("draft"), which used to end the startup phase unanswered."""
    from friday_terminal import Terminal

    read_end, write_end = os.pipe()
    try:
        terminal = object.__new__(Terminal)
        terminal.startup, terminal.started, terminal.eof = True, 100.0, False
        terminal.fd, terminal.workspace, terminal.answered = write_end, str(ROOT), set()
        terminal.channels = CHANNELS
        terminal.frame = "WARNING:ClaudeCoderunninginBypassPermissionsmode\n❯No,exit\nYes,Iaccept\nEntertoconfirm·Esctocancel\n".encode()
        assert terminal.input_state() != "blocked"  # the trap: it does not look blocked
        assert terminal.answer_startup(101.0) == ("bypass permissions warning",)
        assert os.read(read_end, 16) == b"\x1b[B\r"
        assert terminal.answer_startup(102.0) == ()  # answered once per spawn
    finally:
        os.close(read_end)
        os.close(write_end)


def test_startup_matcher_does_not_accept_generic_or_unknown_dialogs() -> None:
    assert startup_dialog("Press Enter to continue", str(ROOT)) is None
    assert startup_dialog("Security notes:\nPress Enter to accept", str(ROOT)) is None
    assert startup_dialog(
        "Choose the text style that looks best with your terminal\n❯ 1. Dark mode\n2. Auto\n",
        str(ROOT),
    ) is None
    assert startup_dialog(
        "Security notes:\nTool permission request\nPress Enter to continue\n", str(ROOT),
    ) is None
    assert startup_dialog(
        "New MCP servers found in this project: friday-slack, untrusted\n"
        "❯ 1. Use these MCP servers\n2. Use all future servers\n"
        "3. Continue without these MCP servers\n", str(ROOT),
    ) is None
    assert startup_dialog(
        "WARNING: Loading development channels\n❯ 1. I am using this for local development\n2. Exit\n"
        "Tool permission request\nDo you want to proceed?\n❯ 1. Yes\n2. No\n", str(ROOT),
    ) is None
    assert startup_dialog(
        f"{ROOT}\nQuick safety check: Is this a project you created?\n"
        "❯ 1. Yes, I trust this folder\n2. No, exit\n", str(ROOT),
    ) == (("workspace trust",), b"\r")


def test_mcp_and_service_integration_contract() -> None:
    all_servers = json.loads((ROOT / "config/mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    # Remote MCP servers the owner approved: HTTPS only, authenticated by OAuth in Claude Code, never by keys in this file.
    remote = {name: server for name, server in all_servers.items() if server.get("type") == "http"}
    assert set(remote) <= {"cloudflare"}
    for name, server in remote.items():
        assert server["url"].startswith("https://") and set(server) == {"type", "url"}, name
    servers = {name: server for name, server in all_servers.items() if name not in remote}
    assert set(servers) == {"friday-slack", "friday-telegram", "friday-scheduler"}
    for name, server in servers.items():
        assert server["command"] == "${FRIDAY_ROOT}/.venv/bin/python"
        assert server["args"] == [f"${{FRIDAY_ROOT}}/channels/{name.removeprefix('friday-')}/server.py"]
        for key, value in server["env"].items():
            if key.endswith("_TOKEN"):
                assert value == "${" + key + "}"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in servers["friday-slack"]["env"]
    unit = (ROOT / "systemd/friday.service").read_text(encoding="utf-8")
    assert "ExecStart=%h/friday/.venv/bin/python %h/friday/bin/fridayd.py" in unit
    assert "Restart=always" in unit and "KillMode=control-group" in unit


def test_guard_off_launches_without_permissions_and_on_loads_the_settings_section(tmp_path):
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude/settings.json"
    assert permission_flags(tmp_path) == ["--dangerously-skip-permissions"] and not guard_enabled(tmp_path)  # no file at all
    guard = {"enabled": False, "permissions": {"allow": ["Bash"], "ask": ["Bash(rm *)"], "deny": ["Read(**/*.env)"]},
             "hook": {"command": "true", "timeout": 10}}
    settings.write_text(json.dumps({"model": "x", "guard": guard}))
    assert permission_flags(tmp_path) == ["--dangerously-skip-permissions"]  # off: nothing from the section is loaded
    for truthy in ("true", 1, "yes"):  # only a real boolean true turns the guard on
        settings.write_text(json.dumps({"guard": {**guard, "enabled": truthy}}))
        assert permission_flags(tmp_path) == ["--dangerously-skip-permissions"]
    settings.write_text(json.dumps({"guard": {**guard, "enabled": True}}))
    flags = permission_flags(tmp_path)
    assert guard_enabled(tmp_path) and flags[:3] == ["--permission-mode", "default", "--settings"]
    assert json.loads(flags[3]) == {"permissions": guard["permissions"], "hooks": {
        "PreToolUse": [{"hooks": [{"type": "command", "command": "true", "timeout": 10}]}]}}  # Claude's hook shape, built here
    settings.write_text("{not json")
    assert permission_flags(tmp_path) == ["--dangerously-skip-permissions"]  # unreadable settings never block startup


def test_the_repos_guard_section_is_complete_and_off_by_default():
    settings = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8"))
    guard = settings["guard"]
    assert guard["enabled"] is False  # off until the owner turns it on with /approvals on
    assert {"Bash", "Edit", "Write"} <= set(guard["permissions"]["allow"])
    assert {"Bash(sudo *)", "Bash(rm *)", "Bash(systemctl restart *)", "Bash(git push *)"} <= set(guard["permissions"]["ask"])
    assert "Bash(systemctl status *)" not in guard["permissions"]["ask"]  # read-only status stays unprompted
    assert guard["permissions"]["deny"] and "pretool_guard.py" in guard["hook"]["command"]
    assert "permissions" not in settings and set(settings["hooks"]) == {"SessionStart"}  # nothing native: the section is inert when off
    # Claude refuses the WHOLE settings file if PreToolUse is declared anywhere but the top-level "hooks":
    # the hook therefore stays a plain command inside the guard section (found with a real `claude -p` run).
    assert "PreToolUse" not in json.dumps({**settings, "hooks": {}})
