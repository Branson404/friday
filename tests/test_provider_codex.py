from __future__ import annotations

import json
import shutil
import socket
import stat
import sys
from http.client import HTTPConnection
from pathlib import Path

import pytest

from channels.scheduler.runner import JobRunner, Outcome
from channels.scheduler.schedule import parse_schedule
from channels.slack.commands import CommandRouter
from test_supervisor import ROOT, Workspace, eventually

from friday_config import ConfigError, find_codex, load_runtime
from friday_providers import CodexSettings, codex_models


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps({"models": [
        {"slug": slug, "display_name": slug.title(), "visibility": visibility, "priority": priority,
         "supported_reasoning_levels": [{"effort": effort} for effort in levels]}
        for slug, visibility, priority, levels in (
            ("slow-model", "list", 20, ("medium", "high")),
            ("hidden-model", "hide", 0, ("high",)),
            ("fast-model", "list", 10, ("low", "medium")),
        )
    ]}), encoding="utf-8")
    monkeypatch.setenv("FRIDAY_CODEX_MODELS_CACHE", str(path))
    return path


@pytest.fixture
def fake_codex(tmp_path):
    source = Path(__file__).with_name("test_supervisor_fake_codex.py").read_text(encoding="utf-8")
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    executable.chmod(0o700)
    return executable


def test_runtime_defaults_and_codex_validation(tmp_path, cache):
    runtime = tmp_path / "runtime.json"
    assert load_runtime(runtime).provider == "claude"
    assert load_runtime(runtime).codex == CodexSettings()

    def write(provider, model, effort):
        runtime.write_text(json.dumps({
            "provider": provider, "model": "opus", "effort": "high",
            "codex": {"model": model, "effort": effort},
        }), encoding="utf-8")
        return load_runtime(runtime)

    assert [(model.slug, model.efforts) for model in codex_models()] == [
        ("fast-model", ("low", "medium")), ("slow-model", ("medium", "high")),
    ]
    settings = write("codex", "slow-model", "high")
    assert (settings.provider, settings.model, settings.effort) == ("codex", "opus", "high")
    assert settings.codex == CodexSettings("slow-model", "high")
    for model, effort in (("default", "default"), ("fast-model", "default"), ("default", "medium")):
        assert write("codex", model, effort).codex == CodexSettings(model, effort)
    with pytest.raises(ConfigError, match="claude, codex"):
        write("other", "default", "default")
    with pytest.raises(ConfigError, match="default, fast-model, slow-model"):
        write("codex", "hidden-model", "default")
    with pytest.raises(ConfigError, match="default, low, medium"):
        write("codex", "fast-model", "high")

    cache.write_text("unreadable JSON", encoding="utf-8")
    assert codex_models() is None
    cache.unlink()
    assert write("codex", "custom-model", "custom-effort").codex == CodexSettings("custom-model", "custom-effort")
    with pytest.raises(ConfigError, match="safe model slug"):
        write("codex", "--model", "default")
    with pytest.raises(ConfigError, match="safe effort name"):
        write("codex", "default", "x=y")


def copy_commands(root):
    shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
    plugins = root / "channels/slack"
    plugins.mkdir(parents=True)
    for source in (ROOT / "channels/slack").glob("cmds_*.py"):
        shutil.copyfile(source, plugins / source.name)


@pytest.mark.parametrize("platform", ["Slack", "Telegram"])
def test_provider_commands_round_trip(tmp_path, cache, monkeypatch, platform):
    config = tmp_path / "config"
    config.mkdir()
    copy_commands(tmp_path)
    path = config / "runtime.json"
    original = {"model": "opus", "effort": "high", "tz": "UTC", "extra": True,
                "codex": {"extra": "kept"}}
    path.write_text(json.dumps(original), encoding="utf-8")
    path.chmod(0o644)
    live = {"provider": "claude", "model": "opus", "effort": "high"}
    requests = []

    def supervisor(socket_path, **fields):
        requests.append(fields)
        if fields["cmd"] == "restart":
            runtime = load_runtime(path)
            selected = runtime.codex if runtime.provider == "codex" else runtime
            live.update(provider=runtime.provider, model=selected.model, effort=selected.effort)
        return live.copy()

    monkeypatch.setattr("channels.slack.commands.supervisor_request", supervisor)
    router = CommandRouter(tmp_path, version="test", verdict=lambda *_: "", export=lambda *_: None,
                           redact=str, platform=platform)

    def run(command):
        replies, forwards = [], []
        text = command if platform == "Telegram" else "/friday " + command.lstrip("/")
        router.route({"text": text, "user": "owner"}, None, replies.append, forwards.append)
        assert len(replies) == 1 and not forwards
        return replies[0]

    assert "`claude`" in run("/provider status")
    assert "sonnet, opus, haiku" in run("/models") and "ultracode" in run("/models")
    assert "Saved provider `codex`" in run("/provider codex")
    catalog = run("/models")
    assert catalog.index("`fast-model`") < catalog.index("`slow-model`")
    assert "`fast-model` — low, medium" in catalog and "hidden-model" not in catalog
    assert "valid choices" in run("/model hidden-model")
    assert "Saved model `fast-model`" in run("/model fast-model")
    assert "default, low, medium" in run("/reasoning high")
    assert "Saved effort `medium`" in run("/reasoning medium")
    assert "`fast-model`" in run("/model") and "`medium`" in run("/reasoning")
    assert "already `medium`" in run("/reasoning medium")
    assert "Saved effort `default`" in run("/reasoning default")
    assert "Saved model `default`" in run("/model default")
    assert "Saved provider `claude`" in run("/provider claude")
    assert "`opus`" in run("/model") and "`high`" in run("/reasoning")
    assert [item for item in requests if item["cmd"] == "restart"] == [{"cmd": "restart", "fresh": False}] * 6
    assert json.loads(path.read_text(encoding="utf-8")) == {
        **original, "provider": "claude", "codex": {"extra": "kept", "model": "default", "effort": "default"},
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def reserve_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def channel_http(port, path, body=None):
    client = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body))
        response = client.getresponse()
        assert response.status == 200
        return json.loads(response.read())
    finally:
        client.close()


def codex_calls(root):
    path = root / "runtime/fake-codex.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_bridge_via_supervisor(tmp_path_factory, fake_codex, cache):
    ws = Workspace(tmp_path_factory.mktemp("codex"))
    ws.command[-2:] = ["--codex-bin", str(fake_codex)]
    slack, telegram = reserve_port(), reserve_port()
    while telegram == slack:
        telegram = reserve_port()
    ws.env.update(FRIDAY_INJECT_PORT=str(slack), FRIDAY_TELEGRAM_INJECT_PORT=str(telegram), FRIDAY_NOTIFY_ON_START="0")
    copy_commands(ws.root)
    (ws.config / "runtime.json").write_text(json.dumps({
        "provider": "codex", "codex": {"model": "fast-model", "effort": "medium"},
    }), encoding="utf-8")
    schedule = ws.config / "schedule.yaml"
    schedule.write_text("jobs: []\n", encoding="utf-8")
    manual = "Offline operating manual."
    (ws.root / "CLAUDE.md").write_text(manual, encoding="utf-8")
    mcp = json.loads((ws.config / "mcp.json").read_text(encoding="utf-8"))
    clock_code = (
        "from datetime import UTC, datetime, timedelta\n"
        "from itertools import chain, repeat\n"
        "from channels.scheduler.server import Server\n"
        "now = datetime(2026, 1, 1, tzinfo=UTC)\n"
        "clock = chain([now], repeat(now + timedelta(minutes=1)))\n"
        "Server(Path.cwd(), True, sys.stdout, now=lambda: next(clock)).serve(sys.stdin)\n"
    )
    for platform in ("slack", "telegram", "scheduler"):
        entry = mcp["mcpServers"][f"friday-{platform}"]
        source = f"import sys\nfrom pathlib import Path\nsys.path.insert(0, {str(ROOT)!r})\n"
        source += clock_code if platform == "scheduler" else (
            f"from channels.{platform}.server import main\nraise SystemExit(main(Path.cwd()))\n"
        )
        entry.update(command=sys.executable, args=["-B", "-c", source])
    (ws.config / "mcp.json").write_text(json.dumps(mcp), encoding="utf-8")

    def inject(port, **body):
        return channel_http(port, "/inject", body)["accepted"]

    def slack_posts():
        return [message for message in channel_http(slack, "/outbox") if message["method"] == "chat.postMessage"]

    def posts_after_jobs():
        posts = slack_posts()
        return posts if posts and posts[-1]["text"] == "reply after scheduled turns" else []

    process = ws.start()
    try:
        eventually(lambda: inject(slack, user="owner", channel="CTEST", thread_ts="100.200", text="first"))
        first = eventually(slack_posts)[0]
        assert (first["channel"], first["thread_ts"], first["text"]) == ("CTEST", "100.200", "reply first")
        status = json.loads(ws.cli("status").stdout)
        assert (status["provider"], status["model"], status["effort"]) == ("codex", "fast-model", "medium")
        assert (ws.run / "codex-session").read_text(encoding="utf-8") == "fake-session-42\n"
        assert inject(telegram, user=1, message_id=55, text="second")
        reply = eventually(lambda: [msg for msg in channel_http(telegram, "/outbox") if msg["method"] == "sendMessage"])[0]
        assert (reply["chat_id"], reply["reply_parameters"], reply["text"]) == (1, {"message_id": 55}, "reply second")
        first_args, second_args = codex_calls(ws.root)
        assert first_args[:2] == ["exec", "--json"] and first_args[-1].startswith(manual)
        assert second_args[:3] == ["exec", "resume", "fake-session-42"] and manual not in second_args[-1]
        for args in (first_args, second_args):
            assert "--dangerously-bypass-approvals-and-sandbox" in args and "--sandbox" not in args
            assert args[args.index("-m") + 1] == "fast-model"
            assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'

        (ws.root / ".claude").mkdir()
        (ws.root / ".claude/settings.json").write_text('{"guard":{"enabled":true}}', encoding="utf-8")
        schedule.write_text(json.dumps({"jobs": [
            {"id": name, "run": "session", "interval_minutes": 1, "prompt": f"{name} job"}
            for name in ("quiet", "near-silent", "normal")
        ]}), encoding="utf-8")
        assert ws.request("restart")["ok"]
        eventually(lambda: ws.request("status")["restarts"] == 1)
        eventually(lambda: len(codex_calls(ws.root)) == 5)
        eventually(lambda: inject(slack, user="owner", text="after scheduled turns"))
        posts = eventually(posts_after_jobs)
        assert all(message["channel"] == "D0OWNERDM" for message in posts[1:-1])
        assert sorted(message["text"] for message in posts[1:-1]) == [" [SILENT]", "reply normal job"]
        for args in codex_calls(ws.root)[2:]:
            assert args[:3] == ["exec", "resume", "fake-session-42"] and manual not in args[-1]
            assert args[args.index("--sandbox") + 1] == "workspace-write"
            assert "--dangerously-bypass-approvals-and-sandbox" not in args
        assert ws.request("esc") == {"ok": False, "error": "Codex has no live interrupt"}
    finally:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


@pytest.mark.parametrize(("options", "sandbox", "model", "effort"), [
    ({"allowed_tools": ["Read", "Bash"]}, "read-only", "fast-model", "medium"),
    ({"allowed_tools": ["Edit(config/*)"], "model": "slow-model", "effort": "high"},
     "workspace-write", "slow-model", "high"),
    ({"allowed_tools": ["Write"], "model": "default", "effort": "default"}, "workspace-write", None, None),
])
def test_scheduled_codex_flags_and_output(tmp_path, fake_codex, cache, monkeypatch, options, sandbox, model, effort):
    monkeypatch.setenv("PATH", str(fake_codex.parent))
    (tmp_path / "config").mkdir()
    (tmp_path / "runtime").mkdir()
    (tmp_path / "config/runtime.json").write_text(json.dumps({
        "provider": "codex", "codex": {"model": "fast-model", "effort": "medium"},
    }), encoding="utf-8")
    _, jobs = parse_schedule(json.dumps({"jobs": [{
        "id": "status", "run": "claude", "prompt": "report", "interval_minutes": 1, **options,
    }]}))
    runner = JobRunner(tmp_path, False, lambda *_: pytest.fail("Unexpected bridge notification"))
    assert runner._run_process(jobs["status"]) == Outcome(True, "reply report")
    args, = codex_calls(tmp_path)
    assert args[:2] == ["exec", "--json"] and args[args.index("--sandbox") + 1] == sandbox
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert (args[args.index("-m") + 1] if "-m" in args else None) == model
    assert (args[args.index("-c") + 1] if "-c" in args else None) == (
        f'model_reasoning_effort="{effort}"' if effort else None
    )


def test_codex_preflight_errors(tmp_path, fake_codex):
    home = tmp_path / "home"
    env = {"PATH": str(home), "HOME": str(home)}
    with pytest.raises(ConfigError, match="Codex executable is missing"):
        find_codex(env, None, offline=False)
    env["PATH"] = str(fake_codex.parent)
    with pytest.raises(ConfigError, match="Codex login is missing; run codex login"):
        find_codex(env, None, offline=False)
    with pytest.raises(ConfigError, match="offline mode.*--codex-bin"):
        find_codex(env, None, offline=True)
    assert find_codex(env, fake_codex, offline=True) == str(fake_codex)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/auth.json").touch(mode=0)
    assert find_codex(env, None, offline=False) == str(fake_codex)
