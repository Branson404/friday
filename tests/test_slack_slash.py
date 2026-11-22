"""Native slash-command transport: ack, reply path, unescaping, dedupe, owner-only, message forms."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from channels.slack.events import ACCEPTED_SUBTYPES, SlackEvents, command_form, unescape
from channels.slack.permissions import PermissionRelay
from channels.slack.server import OWNER_DM, socket_listener
from channels.slack.transport import MAX_CHARS, Redactor, SlackTools

ROOT = Path(__file__).resolve().parents[1]
OWNER, STRANGER = "UOWNER", "USTRANGER"
CHANNEL = "CWORK"
URL = "https://hooks.slack.com/commands/T1/2/abc"


class FakeSlack:
    def __init__(self) -> None:
        self.calls = []
        self.fail_posts = False

    def record(self, method, params):
        self.calls.append((method, params))
        return {"ok": True, "ts": f"10.{len(self.calls):06d}"}

    def chat_postMessage(self, **kwargs):
        if self.fail_posts:
            raise RuntimeError("not_in_channel")
        return self.record("post", kwargs)

    def chat_update(self, **kwargs):
        return self.record("update", kwargs)

    def reactions_add(self, **kwargs):
        return self.record("reaction", kwargs)

    def assistant_threads_setSuggestedPrompts(self, **kwargs):
        return self.record("prompts", kwargs)


@pytest.fixture
def svc():
    with tempfile.TemporaryDirectory(prefix=".test-slash-", dir=ROOT / "channels/slack") as directory:
        root = Path(directory)
        (root / "config").mkdir()
        shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
        (root / "channels/slack").mkdir(parents=True)
        for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
            shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
        client, notices, hooks = FakeSlack(), [], []
        redact = Redactor(("mock-credential",))
        tools = SlackTools(client, root, OWNER_DM, redact, webhook=lambda url, **kw: hooks.append((url, kw)))
        permissions = PermissionRelay(
            client, OWNER, OWNER_DM, lambda m, p: notices.append((m, p)), redact,
            now=lambda: datetime(2026, 1, 1, 14, 3),
        )
        events = SlackEvents(root, OWNER, "test", tools, permissions, lambda m, p: notices.append((m, p)))
        yield SimpleNamespace(client=client, notices=notices, hooks=hooks, tools=tools,
                              permissions=permissions, events=events)


def slash(command="/plan", text="", channel=CHANNEL, **fields):
    return {"command": command, "text": text, "channel_id": channel, "user_id": OWNER,
            "response_url": URL, "trigger_id": "T.1", **fields}


def forwarded(svc):
    return [json.loads(p["content"]) for m, p in svc.notices if m == "notifications/claude/channel"]


def posts(svc):
    return [p for m, p in svc.client.calls if m == "post"]


def msg(text, **fields):
    return {"type": "message", "channel": OWNER_DM, "user": OWNER, "text": text, "ts": "5.000001", **fields}


# ---- unescaping -----------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("a &amp; b &lt;c&gt;", "a & b <c>"),
    ("&amp;lt;", "&lt;"),
    ("see <http://x.com/a?b=1&amp;c=2|the link>", "see http://x.com/a?b=1&c=2"),
    ("<https://x.com>", "https://x.com"),
    ("<mailto:a@b.co|a@b.co>", "a@b.co"),
    ("ping <@U123> and <@U123|sam>", "ping <@U123> and <@U123|sam>"),
    ("in <#C123|ops> or <#C999>", "in <#C123|ops> or <#C999>"),
    ("<!here> <!channel> <!subteam^S1|@team>", "@here @channel @team"),
    ("<!date^1700000000^{date}|Nov 14>", "Nov 14"),
    ("plain text", "plain text"),
    ("a<b and c>d", "a<b and c>d"),
])
def test_unescape(raw, expected):
    assert unescape(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("*!status*", "!status"), ("`/status`", "/status"), ("```/status```", "/status"),
    ("<@UBOT> !status", "!status"), ("<@UBOT> <@UBOT2>, /status", "/status"),
    ("_*!status x*_", "!status x"), ("  !status ", "!status"), ("​!status", "!status"),
])
def test_command_form(raw, expected):
    assert command_form(raw) == expected


def test_slash_free_text_is_unescaped_before_routing(svc):
    svc.events.envelope("slash_commands", "e1", slash("/plan", "fix &lt;a&gt; &amp; <#C1|ops> <http://x.io|x>"))
    assert forwarded(svc)[0]["args"] == "fix <a> & <#C1|ops> http://x.io"
    svc.events.envelope("slash_commands", "e2", slash("/goal", "ship &amp; test", trigger_id="T.2"))
    assert forwarded(svc)[1]["text"].endswith("/goal ship & test")


# ---- normal-message forms -------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "!plan the &amp; thing", "/friday plan the &amp; thing", "/plan the &amp; thing", "*!plan the &amp; thing*",
    "`/plan the &amp; thing`", "<@UBOT> !plan the &amp; thing", "<@UBOT> /friday plan the &amp; thing",
    "!friday plan the &amp; thing",
])
@pytest.mark.parametrize("thread", [None, "4.000000"])
def test_message_command_forms_route_in_every_surface(svc, text, thread):
    fields = {"thread_ts": thread} if thread else {}
    assert svc.events.event(msg(text, **fields))
    (event,) = forwarded(svc)
    assert (event["type"], event["name"], event["args"]) == ("command", "plan", "the & thing")


def test_message_forms_reply_in_the_same_thread(svc):
    assert svc.events.event(msg("<@UBOT> *!whoami*", thread_ts="4.000000"))
    (post,) = posts(svc)
    assert post["channel"] == OWNER_DM and post["thread_ts"] == "4.000000"


def test_non_commands_are_forwarded_untouched(svc):
    for number, text in enumerate(["hello &amp; <http://x.io|x> *bold*", "/etc/passwd is odd", "<@UBOT> hello"]):
        assert svc.events.event(msg(text, ts=f"6.00000{number}"))
    assert [event["text"] for event in forwarded(svc)] == [
        "hello &amp; <http://x.io|x> *bold*", "/etc/passwd is odd", "<@UBOT> hello",
    ]


def test_owner_file_share_message_is_accepted_but_edits_are_not(svc):
    assert "file_share" in ACCEPTED_SUBTYPES
    assert svc.events.event(msg("here", subtype="file_share", files=[{"id": "F1", "name": "a.txt"}]))
    assert not svc.events.event(msg("edit", ts="5.000002", subtype="message_changed"))
    assert forwarded(svc)[0]["files"] == [{"id": "F1", "name": "a.txt"}]


# ---- reply path -----------------------------------------------------------------------------

def test_slash_in_owner_dm_posts_to_dm_and_does_not_react(svc):
    svc.events.envelope("slash_commands", "e1", slash("/whoami", "", channel=OWNER_DM))
    assert [p["channel"] for p in posts(svc)] == [OWNER_DM] and not svc.hooks
    svc.events.envelope("slash_commands", "e2", slash("/plan", "x", channel=OWNER_DM, trigger_id="T.2"))
    assert not [m for m, _ in svc.client.calls if m == "reaction"]
    (event,) = forwarded(svc)
    assert event["via"] == "slash" and "thread_ts" not in event
    # receipt is confirmed privately because Claude's answer comes later
    assert svc.hooks == [(URL, {"text": "Got it, working on it.", "response_type": "ephemeral"})]


def test_slash_in_a_channel_is_answered_ephemerally_never_in_the_channel(svc):
    svc.events.envelope("slash_commands", "e1", slash("/whoami"))
    assert not posts(svc)
    assert svc.hooks == [(URL, {"text": f"Friday owner ({OWNER}).", "response_type": "ephemeral"})]


def test_slash_reply_falls_back_to_response_url_when_the_post_is_refused(svc):
    svc.client.fail_posts = True
    svc.events.envelope("slash_commands", "e1", slash("/whoami", channel=OWNER_DM))
    assert [kw["response_type"] for _, kw in svc.hooks] == ["ephemeral"]


def test_response_url_failure_falls_back_to_owner_dm_not_channel(svc):
    def broken(url, **kw):
        raise RuntimeError("expired")
    svc.tools.webhook = broken
    svc.events.envelope("slash_commands", "e1", slash("/whoami"))
    assert [p["channel"] for p in posts(svc)] == [OWNER_DM]


def test_foreign_response_url_is_never_used(svc):
    svc.events.envelope("slash_commands", "e1", slash("/whoami", response_url="https://evil.example/x"))
    assert not svc.hooks and [p["channel"] for p in posts(svc)] == [CHANNEL]


def test_delivery_failure_with_no_fallback_does_not_escape(svc):
    svc.client.fail_posts = True
    svc.events.envelope("slash_commands", "e1", slash("/whoami", response_url=""))  # nothing to fall back on
    assert not svc.hooks


def test_long_slash_reply_is_chunked_within_five_response_uses(svc):
    svc.tools.reply(text="x" * (MAX_CHARS * 7), channel=CHANNEL, response_url=URL, private=True)
    assert len(svc.hooks) == 5 and svc.hooks[-1][1]["text"].endswith("…(truncated)")
    svc.hooks.clear()
    svc.tools.reply(text="y" * (MAX_CHARS * 2 + 1), channel=OWNER_DM)
    assert len(posts(svc)) == 3 and all(len(p["text"]) <= MAX_CHARS for p in posts(svc))


def test_response_url_text_is_redacted(svc):
    svc.tools.reply(text="token mock-credential", channel=CHANNEL, response_url=URL, private=True)
    assert "mock-credential" not in svc.hooks[0][1]["text"]


def test_slash_thread_ts_if_slack_ever_sends_one_is_honoured(svc):
    svc.events.envelope("slash_commands", "e1", slash("/whoami", channel=OWNER_DM, thread_ts="3.000000"))
    assert posts(svc)[0]["thread_ts"] == "3.000000"


# ---- ack, dedupe, owner-only ----------------------------------------------------------------

def test_ack_is_sent_before_any_work_and_not_ready_slash_gets_a_note(svc, monkeypatch):
    acks, worked = [], []

    def work(kind, identifier, payload):
        worked.append((identifier, len(acks)))

    monkeypatch.setattr(svc.events, "envelope", work)
    client = SimpleNamespace(send_socket_mode_response=acks.append)
    ready = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as workers:
        callback = socket_listener(svc.events, workers, ready)
        callback(client, SimpleNamespace(type="slash_commands", envelope_id="early", payload=slash()))
        ready.set()
        callback(client, SimpleNamespace(type="slash_commands", envelope_id="late", payload=slash()))
    assert acks[0]["envelope_id"] == "early" and acks[0]["payload"]["response_type"] == "ephemeral"
    assert acks[1] == {"envelope_id": "late"}
    assert worked == [("late", 2)]  # acked first; the not-ready envelope was answered, not silently dropped


def test_redelivered_envelope_and_repeated_trigger_run_once(svc):
    svc.events.envelope("slash_commands", "same", slash("/plan", "a"))
    svc.events.envelope("slash_commands", "same", slash("/plan", "a"))
    svc.events.envelope("slash_commands", "other-envelope", slash("/plan", "a"))  # same trigger_id
    assert len(forwarded(svc)) == 1
    svc.events.envelope("slash_commands", "new", slash("/plan", "a", trigger_id="T.9"))
    assert len(forwarded(svc)) == 2


def test_non_owner_slash_is_dropped_silently(svc):
    svc.events.envelope("slash_commands", "e1", slash("/whoami", user_id=STRANGER))
    svc.events.envelope("slash_commands", "e2", slash("/plan", "x", user_id=None, trigger_id="T.2"))
    assert not svc.client.calls and not svc.hooks and not svc.notices and svc.events.dropped == 2


def test_non_command_and_bad_slash_payloads_are_ignored(svc):
    svc.events.envelope("slash_commands", "e1", {"user_id": OWNER, "channel_id": CHANNEL})
    svc.events.envelope("slash_commands", "e2", slash("whoami"))
    svc.events.envelope("slash_commands", "e3", slash("/whoami", channel="bad channel!"))
    assert not svc.client.calls and not svc.hooks


def test_buttons_from_non_owner_cannot_decide_a_permission(svc):
    svc.permissions.request({"request_id": "abcde", "tool_name": "Bash"})
    action = {"type": "block_actions", "actions": [{"action_id": "friday_permission_allow_abcde"}]}
    svc.events.envelope("interactive", "b1", {**action, "user": {"id": STRANGER}})
    svc.events.envelope("interactive", "b2", {**action, "user": "not-a-dict"})
    assert not [m for m, _ in svc.notices if m.endswith("/permission")]
    svc.events.envelope("interactive", "b3", {**action, "user": {"id": OWNER}})
    svc.events.envelope("interactive", "b3", {**action, "user": {"id": OWNER}})  # redelivery
    assert [p["behavior"] for m, p in svc.notices if m.endswith("/permission")] == ["allow"]
