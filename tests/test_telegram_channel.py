from __future__ import annotations

import io
import json
import shutil
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from channels.scheduler import runner
from channels.scheduler.schedule import parse_schedule
from channels.slack.commands import CommandRouter
from channels.slack.permissions import TTL, VERDICT_METHOD, PermissionRelay, SharedVerdicts
from channels.slack.transport import OfflineSlack, Redactor
from channels.telegram.api import OfflineTelegram, TelegramTools, redactor
from channels.telegram.events import CHANNEL_METHOD, TelegramEvents
from channels.telegram.permissions import TelegramPermissionRelay
from channels.telegram.server import TelegramMCPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from friday_config import ConfigError, Runtime, active_channels, build_command, build_env, generate_mcp_config

OWNER = 432100789


class FakeBot:
    def __init__(self):
        self.calls = []
        self.updates = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getUpdates":
            return self.updates
        if method == "sendMessage":
            return {"message_id": len(self.calls)}
        return True


def message(text="hello", *, user=OWNER, chat=OWNER, kind="private", update_id=7):
    return {"update_id": update_id, "message": {
        "from": {"id": user}, "chat": {"id": chat, "type": kind}, "message_id": 13, "text": text,
    }}


def callback(data, *, user=OWNER, kind="private"):
    return {"callback_query": {
        "id": "button-query", "data": data, "from": {"id": user},
        "message": {"chat": {"id": OWNER, "type": kind}},
    }}


def test_owner_message_notifies_and_identifies_reply_target(tmp_path):
    bot, output = FakeBot(), io.StringIO()
    mcp = TelegramMCPServer(output)
    events = TelegramEvents(tmp_path / "telegram.offset", TelegramTools(bot, OWNER, Redactor()), mcp.notify)
    assert events.update(message())
    notification = json.loads(output.getvalue())
    assert notification["method"] == CHANNEL_METHOD
    assert notification["params"]["meta"] == {"source": "telegram", "chat_id": str(OWNER), "message_id": "13"}
    assert json.loads(notification["params"]["content"]) == {
        "type": "message", "chat_id": OWNER, "user": OWNER, "message_id": 13, "text": "hello",
    }
    assert bot.calls == [("setMessageReaction", {
        "chat_id": OWNER, "message_id": 13, "reaction": [{"type": "emoji", "emoji": "👀"}],
    })]


def test_other_users_and_group_messages_are_ignored(tmp_path):
    bot, received = FakeBot(), []
    events = TelegramEvents(tmp_path / "telegram.offset", TelegramTools(bot, OWNER, Redactor()),
                            lambda *args: received.append(args))
    assert not events.update(message(user=OWNER + 1))
    assert not events.update(message(chat=-42, kind="group"))
    assert not events.update(message(chat=OWNER + 1))
    assert bot.calls == received == []


def test_plain_text_send_is_chunked_and_cannot_change_chat():
    bot = FakeBot()
    tools = TelegramTools(bot, OWNER, Redactor())
    text = "<b>" + "é" * 8189 + "!"
    result = TelegramMCPServer.call_tool(tools, {
        "name": "send_telegram_message", "arguments": {"text": text, "reply_to": 13},
    })
    assert json.loads(result["content"][0]["text"]) == {"message_ids": [1, 2, 3]}
    assert [len(params["text"]) for _, params in bot.calls] == [4096, 4096, 1]
    assert "".join(params["text"] for _, params in bot.calls) == text
    for method, params in bot.calls:
        assert method == "sendMessage"
        assert params.keys() == {"chat_id", "text", "reply_parameters"}
        assert params["chat_id"] == OWNER and params["reply_parameters"] == {"message_id": 13}
    invalid = TelegramMCPServer.call_tool(tools, {
        "name": "send_telegram_message", "arguments": {"text": "hello", "chat_id": OWNER + 1},
    })
    assert invalid["isError"] and len(bot.calls) == 3


def test_next_offset_is_persisted_even_for_filtered_updates(tmp_path):
    bot, notifications = FakeBot(), []
    tools = TelegramTools(bot, OWNER, Redactor())
    path = tmp_path / "runtime/telegram.offset"
    bot.updates = [message(update_id=7), message(update_id=9, user=OWNER + 1)]
    events = TelegramEvents(path, tools, lambda *args: notifications.append(args))
    events.poll_once()
    assert bot.calls[0] == ("getUpdates", {"offset": 0, "timeout": 50, "allowed_updates": ["message", "callback_query"]})
    assert path.read_text() == "10\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    restarted = TelegramEvents(path, tools, lambda *args: notifications.append(args))
    restarted.poll_once()
    assert bot.calls[-1][1]["offset"] == 10
    assert len(notifications) == 1


def test_offline_injection_and_sends_redact_tokens(tmp_path):
    configured = "configured-secret-value"
    token_format = "123456" + ":" + "z" * 34
    redact = redactor({"TELEGRAM_BOT_TOKEN": configured})
    path = tmp_path / "runtime/telegram_outbox.jsonl"
    bot, notifications = OfflineTelegram(path, redact), []
    tools = TelegramTools(bot, OWNER, redact)
    events = TelegramEvents(tmp_path / "runtime/telegram.offset", tools, lambda *args: notifications.append(args))
    text = f"Configured {configured} and generic URL /bot{token_format}/getMe"
    assert events.inject({"user": OWNER, "text": text})
    assert not events.inject({"user": OWNER + 1, "text": text})
    tools.send_telegram_message(text)
    entry, = bot.snapshot()
    expected = "Configured [redacted] and generic URL /bot[redacted]/getMe"
    assert entry["text"] == json.loads(notifications[0][1]["content"])["text"] == expected
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_bang_commands_reuse_command_router(tmp_path):
    bot, received = FakeBot(), []
    tools = TelegramTools(bot, OWNER, Redactor())
    command_router = CommandRouter(ROOT, version="test", platform="Telegram", verdict=lambda *_: "",
                                   export=lambda *_: None, redact=tools.redact.text)
    events = TelegramEvents(tmp_path / "telegram.offset", tools, lambda *args: received.append(args), command_router)
    assert events.update(message("!version"))
    assert received == []
    assert bot.calls[-1][1]["text"] == "Friday Telegram channel test."


def test_inline_approval_and_text_fallback(tmp_path):
    bot, notified = FakeBot(), []
    tools = TelegramTools(bot, OWNER, Redactor(("private-secret",)))
    notify = lambda *args: notified.append(args)
    permissions = TelegramPermissionRelay(tools, notify)
    events = TelegramEvents(tmp_path / "telegram.offset", tools, notify, permissions=permissions)
    permissions.request({"request_id": "abcde", "tool_name": "Bash", "input_preview": "private-secret"})
    method, prompt = bot.calls[0]
    assert method == "sendMessage" and prompt["chat_id"] == OWNER
    assert "private-secret" not in prompt["text"] and "[redacted]" in prompt["text"]
    approve, deny = prompt["reply_markup"]["inline_keyboard"][0]
    assert [approve["text"], deny["text"]] == ["Approve", "Deny"]
    assert not events.update(callback(approve["callback_data"], user=OWNER + 1))
    assert not events.update(callback(approve["callback_data"], kind="group"))
    assert events.update(callback(approve["callback_data"]))
    assert events.update(callback(deny["callback_data"]))
    assert notified == [(VERDICT_METHOD, {"request_id": "abcde", "behavior": "allow"})]
    assert ("editMessageReplyMarkup", {"chat_id": OWNER, "message_id": 1,
                                       "reply_markup": {"inline_keyboard": []}}) in bot.calls
    assert bot.calls[-1][0] == "answerCallbackQuery" and "no longer pending" in bot.calls[-1][1]["text"]
    permissions.request({"request_id": "abcdf"})
    assert events.update(message("/deny"))
    assert notified[-1] == (VERDICT_METHOD, {"request_id": "abcdf", "behavior": "deny"})


def test_expired_approval_is_denied(tmp_path):
    clock, notified = [0], []
    tools = TelegramTools(FakeBot(), OWNER, Redactor())
    permissions = TelegramPermissionRelay(tools, lambda *args: notified.append(args), clock=lambda: clock[0])
    permissions.request({"request_id": "abcde"})
    clock[0] = TTL
    assert not permissions.resolve("abcde", "allow", "owner")
    assert notified == [(VERDICT_METHOD, {"request_id": "abcde", "behavior": "deny"})]


def test_first_verdict_wins_across_slack_and_telegram(tmp_path):
    notified, redact = [], Redactor()
    notify = lambda *args: notified.append(args)
    slack = PermissionRelay(OfflineSlack(tmp_path / "runtime/outbox.jsonl", redact), "owner", "DOWNER", notify,
                            redact, shared=SharedVerdicts(tmp_path, "one-session"))
    telegram = TelegramPermissionRelay(TelegramTools(FakeBot(), OWNER, redact), notify,
                                       shared=SharedVerdicts(tmp_path, "one-session"))
    for relay in (slack, telegram):
        relay.request({"request_id": "abcde"})
    with ThreadPoolExecutor() as pool:
        allowed = pool.submit(slack.resolve, "abcde", "allow", "owner")
        denied = pool.submit(telegram.resolve, "abcde", "deny", "owner")
    assert allowed.result() != denied.result()
    verdict = "allow" if allowed.result() else "deny"
    assert notified == [(VERDICT_METHOD, {"request_id": "abcde", "behavior": verdict})]
    assert not slack.pending and not telegram.pending


def write_env(path, **values):
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)


@pytest.mark.parametrize("slack,telegram", [(True, False), (False, True), (True, True), (False, False)])
def test_channel_selection_and_filtered_mcp_config(tmp_path, slack, telegram):
    config = tmp_path / "config"
    config.mkdir()
    template = config / "mcp.json"
    shutil.copyfile(ROOT / "config/mcp.json", template)
    write_env(config / "claude.env", CLAUDE_CODE_OAUTH_TOKEN="mock-oauth")
    if slack:
        write_env(config / "slack.env", SLACK_BOT_TOKEN="mock-slack", SLACK_APP_TOKEN="mock-app", SLACK_ALLOWED_USERS="UOWNER")
    if telegram:
        write_env(config / "telegram.env", TELEGRAM_BOT_TOKEN="mock-telegram", TELEGRAM_ALLOWED_USERS=OWNER)
    if not slack and not telegram:
        with pytest.raises(ConfigError, match="no messaging channel configured"):
            build_env(tmp_path, offline=False)
        assert set(active_channels(build_env(tmp_path, offline=True))) == {
            "friday-slack", "friday-telegram", "friday-scheduler",
        }
        return

    env = build_env(tmp_path, offline=False)
    assert bool(env["FRIDAY_PERMISSION_SESSION"]) == (slack and telegram)
    channels = active_channels(env)
    expected = {"friday-scheduler"}
    if slack:
        expected.add("friday-slack")
    if telegram:
        expected.add("friday-telegram")
    assert set(channels) == expected
    generate_mcp_config(tmp_path, channels)
    generated = tmp_path / "runtime/mcp.generated.json"
    assert stat.S_IMODE(generated.stat().st_mode) == 0o600
    raw = generated.read_text()
    assert "mock-" not in raw
    servers = json.loads(raw)["mcpServers"]
    assert set(servers) == expected | {"cloudflare"}
    args = build_command("claude", tmp_path, Runtime(), resume=False, channels=channels)
    assert "--strict-mcp-config" in args and args[args.index("--mcp-config") + 1] == str(generated)
    assert {arg.removeprefix("server:") for arg in args if arg.startswith("server:")} == expected


def test_scheduler_delivers_output_and_failures_to_telegram(tmp_path, monkeypatch):
    bot, slack = FakeBot(), []
    monkeypatch.setattr(runner, "TelegramAPI", lambda _token: bot)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "mock-telegram")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(OWNER))
    monkeypatch.setenv("FRIDAY_SLACK_ENABLED", "0")
    engine = runner.JobRunner(tmp_path, False, lambda *_: None, lambda *args: slack.append(args))
    _, jobs = parse_schedule("""
jobs:
  - id: report
    run: script
    script: report.py
    interval_minutes: 5
    deliver: telegram
    failure_deliver: dm
""")
    monkeypatch.setattr(engine, "_run_process", lambda _job: runner.Outcome(True, "a" * 4096 + "mock-telegram"))
    engine._execute(jobs["report"])
    assert [len(params["text"]) for _, params in bot.calls] == [4096, len("[REDACTED]")]
    monkeypatch.setattr(engine, "_run_process", lambda _job: runner.Outcome(False, "", "fault mock-telegram"))
    engine._execute(jobs["report"])
    assert "fault [REDACTED]" in bot.calls[-1][1]["text"]
    assert not slack and all(params["chat_id"] == OWNER for _, params in bot.calls)
