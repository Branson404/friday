import io
import json
import os
import queue
import socket
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from channels.scheduler import runner
from channels.scheduler.runner import OWNER_DM, JobRunner, agent_is_silent, script_is_silent
from channels.scheduler.schedule import Scheduler, parse_schedule
from channels.scheduler.server import Server

NOW = datetime(2026, 11, 20, 14, 40, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def schedule_jobs(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Scheduler test\n" + yaml.safe_dump({"jobs": list(entries)}), encoding="utf-8")


def entry(job_id, run="session", **fields):
    action = {
        "session": {"prompt": "Review operations."},
        "script": {"script": "watch.py"},
        "claude": {"prompt": "Report status."},
        "tui": {"text": "/compact"},
    }[run]
    return {"id": job_id, "run": run, "cron": "* * * * *", **action, **fields}


def job(job_id, run="session", **fields):
    return parse_schedule(yaml.safe_dump({"jobs": [entry(job_id, run, **fields)]}))[1][job_id]


def wait_for_workers(runner):
    with runner.worker_lock:
        workers = list(runner.workers)
    for worker in workers:
        worker.join(timeout=3)
        assert not worker.is_alive()


@pytest.mark.parametrize(
    ("output", "silent"),
    [
        ("", True), ("  \n\t", True),
        ('first\n {"wakeAgent": false} \n\t\n', True),
        ('{"wakeAgent": false}\nworking', False),
        ('{"wakeAgent": 0}', False), ('{"wakeAgent": "false"}', False),
        ('{"wakeAgent": true}', False), ('{"wakeAgent": false', False),
        ("[SILENT]", False),
    ],
)
def test_script_wake_gate(output, silent):
    assert script_is_silent(output) is silent


@pytest.mark.parametrize(
    ("output", "silent"),
    [
        (" \n", True), ("[silent]", True), ("Silent\nA line", True),
        ("A line\nno_RePlY\n  ", True), ("\n  NO REPLY\nA line", True),
        ("An example: [SILENT]", False), ("A\nSILENT\nB", False),
        ("[NO_REPLY]", False),
    ],
)
def test_agent_silence_markers(output, silent):
    assert agent_is_silent(output) is silent


def test_cron_matches_job_timezone_and_skips_missed_runs(tmp_path):
    path = tmp_path / "schedule.yaml"
    schedule_jobs(
        path, entry("ny", cron="40 9 * * 1-5", timezone="America/New_York"),
        entry("ist", cron="10 20 * * 1-5"), entry("never-catch", cron="38 14 * * *", timezone="UTC"),
        entry("disabled", enabled=False),
    )
    fired = []
    scheduler = Scheduler(path, lambda job: fired.append(job.id))
    scheduler.tick(NOW.replace(minute=37))
    scheduler.tick(NOW)
    scheduler.tick(NOW.replace(second=50))
    assert fired == ["ny", "ist"]
    assert scheduler.list_jobs()[1]["timezone"] == "Asia/Kolkata"


def test_cron_matches_daylight_saving_offset(tmp_path):
    path = tmp_path / "schedule.yaml"
    schedule_jobs(path, entry("ny", cron="40 9 * * 1-5", timezone="America/New_York"))
    fired = []
    scheduler = Scheduler(path, lambda job: fired.append(job.id))
    summer = datetime(2026, 7, 10, 13, 40, tzinfo=UTC)
    scheduler.tick(summer.replace(minute=39))
    scheduler.tick(summer)
    scheduler.tick(summer.replace(hour=14))
    assert fired == ["ny"]


def test_reload_enable_preserves_interval_and_rejects_invalid_yaml(tmp_path):
    path = tmp_path / "schedule.yaml"
    periodic = entry("interval", cron=None, interval_minutes=10)
    manual = entry("manual", enabled=False)
    schedule_jobs(path, periodic, manual)
    fired = []
    scheduler = Scheduler(path, lambda job: fired.append(job.id) or "started")
    scheduler.tick(NOW)
    now = NOW.replace(minute=45)
    with pytest.raises(ValueError, match="disabled"):
        scheduler.run_now("manual", now)
    assert scheduler.set_enabled("manual", True, now)["enabled"]
    assert path.read_text(encoding="utf-8").startswith("# Scheduler test\n")
    assert scheduler.run_now("manual", now) == "started"
    path.write_text("jobs: [malformed", encoding="utf-8")
    scheduler.tick(NOW.replace(minute=50))
    assert fired == ["manual", "interval", "manual"]
    with pytest.raises(ValueError, match="kept previous schedule"):
        scheduler.reload(now)
    schedule_jobs(path, entry("replacement"))
    scheduler.tick(NOW.replace(minute=51))
    assert scheduler.list_jobs()[0]["id"] == "replacement"
    scheduler.tick(NOW.replace(minute=52))
    assert fired[-1] == "replacement"


def test_interval_fires_on_cadence_without_replaying_missed_intervals(tmp_path):
    path = tmp_path / "schedule.yaml"
    schedule_jobs(path, entry("interval", cron=None, interval_minutes=10))
    fired = []
    scheduler = Scheduler(path, lambda job: fired.append(job.id))
    scheduler.tick(NOW.replace(minute=0, second=30))
    scheduler.tick(NOW.replace(minute=10, second=29))
    assert fired == []
    scheduler.tick(NOW.replace(minute=10, second=31))
    scheduler.tick(NOW.replace(minute=34, second=0))
    assert fired == ["interval"]
    scheduler.tick(NOW.replace(second=31))
    assert fired == ["interval", "interval"]


def test_script_output_is_verbatim_and_workdir_is_used(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    workdir = tmp_path / "work"
    workdir.mkdir()
    source = scripts / "watch.py"
    source.write_text(
        "from pathlib import Path\nimport sys\n"
        "sys.stdout.buffer.write(b'  ' + Path.cwd().name.encode() + b'\\r\\nbody\\n\\n')\n",
        encoding="utf-8",
    )
    posted = []
    engine = JobRunner(tmp_path, False, lambda *_: None, lambda *args: posted.append(args))
    assert engine.start(job("watch", "script")) == "started"
    wait_for_workers(engine)
    assert engine.start(job("watch", "script", workdir="work")) == "started"
    wait_for_workers(engine)
    assert posted == [(OWNER_DM, "  scripts\r\nbody\n\n"), (OWNER_DM, "  work\r\nbody\n\n")]


def test_watchdog_failure_uses_failure_target_and_ignores_silence(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "watch.py").write_text(
        'import sys\nprint(\'{"wakeAgent": false}\')\nprint("simulated fault", file=sys.stderr)\n'
        "sys.exit(7)\n", encoding="utf-8",
    )
    monkeypatch.setenv("SLACK_HOME_CHANNEL", "CFAKE")
    posted = []
    engine = JobRunner(tmp_path, False, lambda *_: None, lambda *args: posted.append(args), lambda: NOW)
    watch = job("watch", "script", name="Market watch", deliver="local", failure_deliver="home")
    assert watch.timeout == 3600
    assert engine.start(watch) == "started"
    wait_for_workers(engine)
    expected = (
        "⚠ Cron watchdog 'Market watch' script failed\n\n"
        'Script exited with code 7\nstderr:\nsimulated fault\nstdout:\n{"wakeAgent": false}'
        "\n\nTime: 2026-11-20 20:10:00"
    )
    assert posted == [("CFAKE", expected)]


def test_script_timeout_alert_and_path_traversal(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "watch.py").write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    posted = []
    engine = JobRunner(tmp_path, False, lambda *_: None, lambda *args: posted.append(args), lambda: NOW)
    watch = job("watch", "script")
    assert engine.start(replace(watch, timeout=0.2)) == "started"
    wait_for_workers(engine)
    assert "Script timed out after 0.2s" in posted[0][1]
    assert engine.start(replace(watch, script="../not-a-job.py")) == "started"
    wait_for_workers(engine)
    assert "Could not start script (ValueError)" in posted[1][1]


@pytest.mark.parametrize("existing_profile", [False, True])
def test_claude_one_shot_flags_silence_and_archive(tmp_path, monkeypatch, existing_profile):
    config_dir = tmp_path / "runtime" / ("test-claude" if existing_profile else "scheduler-claude")
    profile = config_dir / ".claude.json"
    existing = {
        "theme": "dark",
        "projects": {
            str(tmp_path): {"hasTrustDialogAccepted": False, "allowedTools": ["Read"]},
            "/other/project": {"hasTrustDialogAccepted": False},
        },
    }
    expected = {"hasCompletedOnboarding": True, "projects": {str(tmp_path): {"hasTrustDialogAccepted": True}}}
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    if existing_profile:
        config_dir.mkdir(parents=True)
        profile.write_text(json.dumps(existing), encoding="utf-8")
        profile.chmod(0o644)
        expected = existing | {"hasCompletedOnboarding": True}
        expected["projects"][str(tmp_path)]["hasTrustDialogAccepted"] = True
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    fake_claude = tmp_path / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "from pathlib import Path\n"
        "Path('argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        "profile = Path(os.environ['CLAUDE_CONFIG_DIR']) / '.claude.json'\n"
        "settings = json.loads(profile.read_text(encoding='utf-8'))\n"
        "assert settings['hasCompletedOnboarding'] is True\n"
        "assert settings['projects'][str(Path.cwd())]['hasTrustDialogAccepted'] is True\n"
        "assert profile.stat().st_mode & 0o777 == 0o600\n"
        "assert 'SLACK_BOT_TOKEN' not in os.environ\n"
        "assert 'CLAUDECODE' not in os.environ\n"
        "print('local report' if sys.argv[2] == 'local' else 'report\\n[SILENT]')\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "mock-slack-credential")
    monkeypatch.setenv("CLAUDECODE", "1")
    posted = []
    engine = JobRunner(tmp_path, False, lambda *_: None, lambda *args: posted.append(args), lambda: NOW)
    rules = ["Bash(ps -ef)", "Read(config/schedule.yaml)"]
    assert engine.start(job("local-report", "claude", prompt="local", deliver="local", allowed_tools=rules)) == "started"
    wait_for_workers(engine)
    args = json.loads((tmp_path / "argv.json").read_text(encoding="utf-8"))
    assert args[:2] == ["-p", "local"]
    assert args[args.index("--model") + 1] == "claude-sonnet-5-5"
    assert args[args.index("--effort") + 1] == "high"
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    assert args[args.index("--setting-sources") + 1] == "project,local"
    assert args[args.index("--allowedTools") + 1:] == rules
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
    assert json.loads(profile.read_text(encoding="utf-8")) == expected
    info = profile.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    path, = (tmp_path / "data/state/job_runs/local-report").glob("*.json")
    assert json.loads(path.read_text(encoding="utf-8"))["output"] == "local report\n"
    assert engine.start(job("silent-report", "claude")) == "started"
    wait_for_workers(engine)
    assert posted == []
    assert (profile.stat().st_ino, profile.stat().st_mtime_ns) == (info.st_ino, info.st_mtime_ns)

    changed = expected | {"hasCompletedOnboarding": False, "theme": "light"}
    profile.write_text(json.dumps(changed), encoding="utf-8")
    assert engine.start(job("silent-report", "claude")) == "started"
    wait_for_workers(engine)
    assert posted == []
    assert json.loads(profile.read_text(encoding="utf-8")) == expected | {"theme": "light"}


@pytest.mark.parametrize(("original", "error"), [
    ("broken JSON", ValueError),
    ("[]", ValueError),
    ('{"projects": []}', ValueError),
    ('{"projects": {}}', OSError),
])
def test_claude_profile_failure_preserves_existing_file(tmp_path, monkeypatch, original, error):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    profile = tmp_path / "runtime/scheduler-claude/.claude.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(original, encoding="utf-8")

    def blocked_launch(*args, **kwargs):
        pytest.fail("Claude must not launch if profile preparation fails")

    def failed_replace(source, target):
        assert target == profile
        assert source.parent == profile.parent
        assert source.stat().st_mode & 0o777 == 0o600
        assert profile.read_text(encoding="utf-8") == original
        raise OSError("simulated rename failure")

    monkeypatch.setattr(runner.subprocess, "Popen", blocked_launch)
    monkeypatch.setattr(runner.os, "replace", failed_replace)
    engine = JobRunner(tmp_path, False, lambda *_: None)
    with pytest.raises(error):
        engine._run_process(job("report", "claude"))
    assert profile.read_text(encoding="utf-8") == original
    assert not list(profile.parent.glob(".claude-profile-*"))


def test_overlap_lock_shared_by_runner_instances(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    first = JobRunner(tmp_path, False, lambda *_: None)
    second = JobRunner(tmp_path, True, lambda *_: None)

    def wait_for_release(_):
        started.set()
        release.wait(timeout=3)

    monkeypatch.setattr(first, "_execute", wait_for_release)
    watch = job("watch", "script")
    try:
        assert first.start(watch) == "started"
        assert started.wait(timeout=2)
        assert second.start(watch) == "already_running"
        assert second.start(job("other", "script")) == "started"
    finally:
        release.set()
        wait_for_workers(first)
    assert second.start(watch) == "started"
    wait_for_workers(second)


def test_supervisor_control_socket_and_slack_chunking(tmp_path, monkeypatch):
    socket_path = tmp_path / "ctl.sock"
    sent = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        # A relative socket path works even when pytest's tmp_path exceeds sockaddr_un.
        previous = Path.cwd()
        os.chdir(tmp_path)
        try:
            server.bind("ctl.sock")
            server.listen()

            def listen():
                with server.accept()[0] as client, client.makefile("rb") as stream:
                    sent.append(json.loads(stream.readline()))
                    client.sendall(b'{"ok":true}\n')

            thread = threading.Thread(target=listen, daemon=True)
            thread.start()
            runner.type_in_tui(Path(socket_path.name), "/compact")
            thread.join(timeout=2)
        finally:
            os.chdir(previous)
    assert sent == [{"cmd": "type", "text": "/compact"}]

    def fake_slack(request, *, timeout):
        sent.append(json.loads(request.data))
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setenv("SLACK_BOT_TOKEN", "mock-slack-credential")
    monkeypatch.setattr(runner, "urlopen", fake_slack)
    body = "  " + "a" * 3500 + "\n"
    runner.post_to_slack("CFAKE", body)
    assert [len(item["text"]) for item in sent[1:]] == [3500, 3]
    assert "".join(item["text"] for item in sent[1:]) == body


def test_mcp_stdio_tools_and_offline_outbox(tmp_path):
    sources = ["scheduler/server.py", "scheduler/schedule.py", "scheduler/runner.py",
               "telegram/api.py", "slack/transport.py"]
    for name in sources:
        path = tmp_path / "channels" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / "channels" / name).read_bytes())
    (tmp_path / "bin").mkdir()
    for name in ("friday_config.py", "friday_providers.py"):
        (tmp_path / "bin" / name).write_bytes((ROOT / "bin" / name).read_bytes())
    pkg = tmp_path / "channels/scheduler"
    path = tmp_path / "config/schedule.yaml"
    schedule_jobs(
        path, entry("mission"), entry("monitor", "claude"),
        entry("watch", "script"), entry("compact", "tui", enabled=False),
    )
    env = {**os.environ, "FRIDAY_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PATH": ""}
    with subprocess.Popen(
        [sys.executable, str(pkg / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, encoding="utf-8", env=env, cwd=tmp_path,
    ) as process:
        messages = queue.Queue()

        def read_stdout():
            for line in process.stdout:
                messages.put(line)

        threading.Thread(target=read_stdout, daemon=True).start()

        def request(request_id, method, params=None):
            message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def read():
            return json.loads(messages.get(timeout=3))

        def response(request_id):
            while (message := read()).get("id") != request_id:
                notifications.append(message)
            return message["result"]

        def call(request_id, name, arguments=None):
            request(request_id, "tools/call", {"name": name, "arguments": arguments or {}})
            result = response(request_id)
            assert not result["isError"], result
            return json.loads(result["content"][0]["text"])

        notifications = []
        try:
            request(1, "initialize", {"protocolVersion": "2026-02-01"})
            result = response(1)
            assert result["protocolVersion"] == "2025-06-18"
            assert result["capabilities"]["experimental"] == {"claude/channel": {}}
            request(None, "notifications/initialized")
            request(2, "tools/list")
            assert {tool["name"] for tool in response(2)["tools"]} == {
                "list_schedules", "reload_schedules", "run_job_now", "set_job_enabled",
            }
            assert len(call(3, "list_schedules")["jobs"]) == 4
            assert call(4, "set_job_enabled", {"id": "compact", "enabled": True})["enabled"]
            assert call(5, "reload_schedules")["jobs"][-1]["enabled"]
            for request_id, job_id in enumerate(("mission", "monitor", "watch", "compact"), 6):
                assert call(request_id, "run_job_now", {"id": job_id})["status"] == "started"
            if not notifications:
                notifications.append(read())
            assert notifications == [{
                "jsonrpc": "2.0", "method": "notifications/claude/channel",
                "params": {"content": "Review operations.", "meta": {"source": "scheduler", "job_id": "mission"}},
            }]
            outbox = tmp_path / "runtime/sched_outbox.jsonl"
            # The tool reports a queued run. Wait for the local recorder to finish.
            retry = threading.Event()
            records = []
            for _ in range(200):
                if outbox.exists():
                    records = outbox.read_text(encoding="utf-8").splitlines()
                if len(records) == 4 and all(record.endswith("}") for record in records):
                    break
                retry.wait(0.01)
            assert {json.loads(record)["action"] for record in records} == {
                "claude", "script", "session", "tui",
            }
            assert not (tmp_path / "data/state/job_runs").exists()
        finally:
            process.stdin.close()
            process.wait(timeout=3)
        assert process.returncode == 0


def test_offline_never_invokes_job_process_or_tui(tmp_path, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("side effect in offline mode")

    engine = JobRunner(tmp_path, True, lambda *_: None, unexpected)
    monkeypatch.setattr(runner, "type_in_tui", unexpected)
    monkeypatch.setattr(engine, "_run_process", unexpected)
    for run in ("script", "claude", "tui"):
        assert engine.start(job(run, run)) == "started"
    wait_for_workers(engine)
    records = (tmp_path / "runtime/sched_outbox.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(records) == 3


def test_mcp_validates_inputs(tmp_path):
    path = tmp_path / "config/schedule.yaml"
    schedule_jobs(path, entry("mission"))
    output = io.StringIO()
    server = Server(tmp_path, True, output, lambda: NOW)
    try:
        server.handle({"jsonrpc": "2.0", "method": "initialize", "id": 1})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        server.handle({
            "jsonrpc": "2.0", "method": "tools/call", "id": 2,
            "params": {"name": "set_job_enabled", "arguments": {"id": "mission", "enabled": "false"}},
        })
        result = json.loads(output.getvalue().splitlines()[-1])
        assert result["result"]["isError"]
        assert server.scheduler.list_jobs()[0]["enabled"]
    finally:
        server.close()
