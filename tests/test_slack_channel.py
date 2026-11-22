from __future__ import annotations

import io
import json
import os
import selectors
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from channels.slack import server as slack_server
from channels.slack.commands import SupervisorOffline, supervisor_request
from channels.slack.events import CHANNEL_METHOD, SlackEvents
from channels.slack.permissions import TTL, VERDICT_METHOD, PermissionRelay
from channels.slack.server import OWNER_DM, PERMISSION_REQUEST, MCPServer, socket_listener
from channels.slack.transport import MAX_CHARS, Redactor, SlackTools

ROOT = Path(__file__).resolve().parents[1]
OWNER = "UOWNER"
STRANGER = "USTRANGER"
CHANNEL = "CWORK"


class FakeSlack:
    def __init__(self) -> None:
        self.calls = []
        self.pages = []

    def record(self, method, params):
        self.calls.append((method, params))
        return {"ok": True, "ts": f"10.{len(self.calls):06d}"}

    def chat_postMessage(self, **kwargs):
        return self.record("post", kwargs)

    def chat_update(self, **kwargs):
        return self.record("update", kwargs)

    def reactions_add(self, **kwargs):
        return self.record("reaction", kwargs)

    def conversations_replies(self, **kwargs):
        self.record("read", kwargs)
        return self.pages.pop(0)

    def conversations_open(self, **kwargs):
        self.record("open", kwargs)
        return {"ok": True, "channel": {"id": OWNER_DM}}

    def files_upload_v2(self, **kwargs):
        self.record("upload", kwargs)
        return {"files": [{"id": "F123"}]}

    def assistant_threads_setSuggestedPrompts(self, **kwargs):
        return self.record("prompts", kwargs)


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory(prefix=".test-slack-", dir=ROOT / "channels/slack") as directory:
        root = Path(directory)
        (root / "config").mkdir()
        shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
        for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
            (root / "channels/slack").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
        yield root


@pytest.fixture
def service(root):
    client = FakeSlack()
    token = "mock-configured-credential"
    redact = Redactor((token,))
    notices = []
    clock = [0.0]

    def notify(method, params):
        notices.append((method, params))

    tools = SlackTools(client, root, OWNER_DM, redact)
    permissions = PermissionRelay(
        client, OWNER, OWNER_DM, notify, redact,
        clock=lambda: clock[0],
        now=lambda: datetime(2026, 1, 1, 14, 3),
    )
    events = SlackEvents(root, OWNER, "test", tools, permissions, notify)
    return SimpleNamespace(
        client=client, token=token, notices=notices, clock=clock,
        tools=tools, permissions=permissions, events=events,
    )


def message(text="hello", **fields):
    return {"type": "message", "channel": CHANNEL, "ts": "1.000001", "user": OWNER, "text": text, **fields}


def button(user, action):
    return {"type": "block_actions", "user": {"id": user}, "actions": [{"action_id": action}]}


def rpc(method, params=None, request_id=None):
    request = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        request["id"] = request_id
    return json.dumps(request)


def test_mcp_handshake_and_tool_validation(service):
    output = io.StringIO()
    initialized = []
    server = MCPServer(output)
    server.serve(
        [
            rpc("initialize", {"protocolVersion": "2026-01-01"}, 1),
            rpc("notifications/initialized"),
            rpc("tools/list", request_id=2),
            rpc("tools/call", {"name": "send_slack_message", "arguments": {"text": "test"}}, 3),
            rpc("tools/call", {"name": "upload_file", "arguments": {"path": True}}, 4),
            rpc("tools/call", {"name": "send_slack_message", "arguments": {"text": "hi", "bad": "x"}}, 5),
            rpc("ping", request_id=6),
            rpc("unknown", request_id=7),
        ],
        service.tools, service.permissions, lambda: initialized.append(True),
    )
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert initialized == [True]
    initial, listed, sent, invalid, extra, ping, unknown = responses
    assert initial["result"]["protocolVersion"] == "2025-06-18"
    assert initial["result"]["capabilities"]["experimental"] == {
        "claude/channel": {}, "claude/channel/permission": {},
    }
    assert {tool["name"] for tool in listed["result"]["tools"]} == {
        "send_slack_message", "read_slack_thread", "add_reaction", "upload_file", "edit_slack_message",
    }
    assert json.loads(sent["result"]["content"][0]["text"])["ts"] == "10.000001"
    assert service.client.calls[0][1]["channel"] == OWNER_DM
    assert invalid["result"]["isError"] and extra["result"]["isError"]
    assert ping["result"] == {}
    assert unknown["error"]["code"] == -32601


def test_filter_dedupe_and_files(service, caplog):
    event = message(
        "check this", thread_ts="1.000000",
        files=[{"id": "F1", "name": "report.txt", "unknown": service.token}],
    )
    events = service.events
    with caplog.at_level("INFO", logger="friday.slack"):
        events.envelope("events_api", "evt", {"event": {**event, "user": STRANGER, "text": "private"}})
    assert events.dropped == 1
    assert "count=1" in caplog.text
    assert STRANGER not in caplog.text and "private" not in caplog.text
    assert not service.notices and not service.client.calls

    events.envelope("events_api", "evt", {"event": event})
    events.envelope("events_api", "retry", {"event": {**event, "type": "app_mention"}})
    events.envelope("events_api", "evt", {"event": {**event, "ts": "1.000002"}})
    assert not events.event(message(bot_id="B1"))
    assert not events.event(message(subtype="message_changed"))
    assert not events.event(message("bot", bot_profile={"id": "B1"}))

    assert len(service.notices) == 1
    method, params = service.notices[0]
    assert method == CHANNEL_METHOD
    assert params["meta"] == {"source": "slack", "channel": CHANNEL, "ts": event["ts"]}
    assert json.loads(params["content"]) == {**event, "files": [{"id": "F1", "name": "report.txt"}]}
    assert service.client.calls == [
        ("reaction", {"channel": CHANNEL, "timestamp": event["ts"], "name": "eyes"}),
    ]


def test_app_mention_and_reaction_failure(service, monkeypatch):
    def unavailable(**params):
        raise OSError("fake Slack error")

    monkeypatch.setattr(service.client, "reactions_add", unavailable)
    assert service.events.event(message("<@UBOT> hello", type="app_mention"))
    payload = json.loads(service.notices[0][1]["content"])
    assert payload["type"] == "app_mention"
    assert payload["text"] == "<@UBOT> hello"


def test_command_routing_every_tier(service):
    events = service.events
    assert events.event(message("!whoami", ts="2.000001", thread_ts="2.000000"))
    assert events.event(message("/friday plan investigate the queue", ts="2.000002"))
    assert events.event(message("!skin blue", ts="2.000003"))
    assert events.event(message("!hb status", ts="2.000004"))
    assert events.event(message("/some-system-path", ts="2.000005"))
    assert events.event(message("!missing", ts="2.000006"))

    posts = [call for method, call in service.client.calls if method == "post"]
    assert posts[0]["text"] == f"Friday owner ({OWNER})."
    assert posts[0]["thread_ts"] == "2.000000"
    assert posts[1]["text"].startswith("n/a on Slack/Claude Code: ")
    assert posts[2]["text"].startswith("Unknown command.")
    forwarded = [json.loads(params["content"]) for _, params in service.notices]
    assert (forwarded[0]["type"], forwarded[0]["name"], forwarded[0]["args"]) == (
        "command", "plan", "investigate the queue",
    )
    assert forwarded[1]["type"] == "message"
    assert forwarded[1]["text"].endswith("\n\n/heartbeat status")
    assert forwarded[2]["text"] == "/some-system-path"


def test_socket_ack_precedes_work_and_repeated_commands_dedupe(service, monkeypatch):
    acks = []
    original = service.events.envelope

    def envelope(kind, identifier, payload):
        assert {"envelope_id": identifier} in acks
        original(kind, identifier, payload)

    monkeypatch.setattr(service.events, "envelope", envelope)
    client = SimpleNamespace(send_socket_mode_response=acks.append)
    ready = threading.Event()
    ready.set()
    with ThreadPoolExecutor(max_workers=1) as workers:
        callback = socket_listener(service.events, workers, ready)
        payload = {"command": "/friday", "text": "help", "channel_id": CHANNEL, "user_id": OWNER}
        callback(client, SimpleNamespace(type="slash_commands", envelope_id="one", payload=payload))
        callback(client, SimpleNamespace(type="slash_commands", envelope_id="one", payload=payload))
        callback(client, SimpleNamespace(
            type="slash_commands", envelope_id="two", payload={**payload, "user_id": STRANGER},
        ))
    assert acks == [{"envelope_id": "one"}, {"envelope_id": "one"}, {"envelope_id": "two"}]
    assert len(service.client.calls) == 1
    assert service.client.calls[0][1]["text"].startswith("Use /friday")
    assert not service.notices


def test_registry_complete_and_matching_prompts(service):
    registry = service.events.router.commands
    assert len(registry) == len({entry["name"] for entry in registry}) == 106
    assert sum(1 + len(entry["aliases"]) for entry in registry) == len(service.events.router.by_name)
    for entry in registry:
        assert {"name", "aliases", "args_hint", "tier"} <= entry.keys()
        if entry["tier"] == "prompt":
            prompt = ROOT / ".claude/commands" / f"{entry['handler']}.md"
            assert "$ARGUMENTS" in prompt.read_text()
        elif entry["tier"] == "na":
            assert entry["reason"]
        else:
            assert entry["tier"] == "local" and entry["handler"]


def test_chunking_and_thread_read(service, monkeypatch):
    text = "x" * (MAX_CHARS - 1) + "\n" + "🙂" * MAX_CHARS + "end"
    result = service.tools.send_slack_message(text, thread_ts="1.000100")
    posts = [params for _, params in service.client.calls]
    assert all(len(post["text"]) <= MAX_CHARS for post in posts)
    assert "".join(post["text"] for post in posts) == text
    assert all(post["channel"] == OWNER_DM and post["thread_ts"] == "1.000100" for post in posts)
    assert result["ts"] == result["timestamps"][0] and len(result["timestamps"]) == 3

    service.client.pages = [
        {"messages": [{"ts": "1.0", "text": "parent"}], "response_metadata": {"next_cursor": "next"}},
        {"messages": [{"ts": "1.1", "text": "reply", "thread_ts": "1.0"}]},
    ]
    read = service.tools.read_slack_thread(CHANNEL, "p1784259026272199", limit=2)
    assert [message["text"] for message in read["messages"]] == ["parent", "reply"]
    assert service.client.calls[-1][1]["cursor"] == "next"
    assert service.client.calls[-1][1]["ts"] == "1784259026.272199"

    original = service.client.chat_postMessage
    issued = []

    def fail_second(**params):
        if issued:
            raise OSError("fake failure")
        issued.append(params)
        return original(**params)

    monkeypatch.setattr(service.client, "chat_postMessage", fail_second)
    partial = service.tools.send_slack_message(text)
    assert partial["error"] and len(partial["timestamps"]) == 1


def test_upload_within_root_and_edit(service, root):
    upload = root / "report.txt"
    upload.write_bytes(b"report")
    safe_link = root / "alias.txt"
    safe_link.symlink_to(upload)
    outside = root / "outside.txt"
    outside.symlink_to(ROOT / "README.md")
    private = root / "config/slack.env"
    private.write_text("mock configuration")
    for path in ("outside.txt", "config/slack.env", ".", "../server.py"):
        with pytest.raises(ValueError, match="workspace file"):
            service.tools.upload_file(path)
    assert not service.client.calls
    assert service.tools.upload_file("alias.txt", title="Report") == {"files": [{"id": "F123"}]}
    assert service.client.calls[-1] == (
        "upload", {"file": b"report", "filename": "report.txt", "channel": OWNER_DM, "title": "Report"},
    )
    assert service.tools.edit_slack_message(CHANNEL, "1.123", "updated") == {
        "channel": CHANNEL, "ts": "1.123",
    }
    assert service.client.calls[-1] == ("update", {"channel": CHANNEL, "ts": "1.123", "text": "updated"})


def test_permission_round_trip_buttons_text_and_expiry(service):
    relay, events = service.permissions, service.events
    relay.request({
        "request_id": "abcde", "tool_name": "Bash", "description": "read status",
        "input_preview": service.token + "z" * 1000,
    })
    relay.request({"request_id": "abcde"})
    assert len(service.client.calls) == 1
    _, post = service.client.calls[0]
    assert post["channel"] == OWNER_DM
    detail, actions = post["blocks"]
    preview = detail["text"]["text"]
    assert "[redacted]" in preview and service.token not in preview and preview.endswith("…")
    approve, deny = [item["action_id"] for item in actions["elements"]]

    events.envelope("interactive", "click", button(STRANGER, approve))
    assert not service.notices
    events.envelope("interactive", "click", button(OWNER, approve))
    events.envelope("interactive", "another", button(OWNER, deny))
    assert service.notices == [(VERDICT_METHOD, {"request_id": "abcde", "behavior": "allow"})]
    assert "approved by owner at 14:03" in service.client.calls[-1][1]["text"]
    assert service.client.calls[-1][1]["blocks"] == []

    for request_id in ("fghij", "mnopq", "rstuv", "vwxyz"):
        relay.request({"request_id": request_id, "tool_name": "Write"})
    assert events.event(message("!approve mnopq", ts="3.000001"))
    assert events.event(message("/deny reason stays in memory", ts="3.000002"))
    assert events.event(message("/approve", ts="3.000003"))
    service.clock[0] = TTL
    relay.expire()
    assert service.notices[1:] == [
        (VERDICT_METHOD, {"request_id": "mnopq", "behavior": "allow"}),
        (VERDICT_METHOD, {"request_id": "vwxyz", "behavior": "deny"}),
        (VERDICT_METHOD, {"request_id": "rstuv", "behavior": "allow"}),
        (VERDICT_METHOD, {"request_id": "fghij", "behavior": "deny"}),
    ]
    assert any(
        "Reason: reason stays in memory" in params["text"]
        for method, params in service.client.calls if method == "update"
    )
    assert "expired" in service.client.calls[-1][1]["text"]
    assert not relay.pending


def test_expired_button_cannot_approve_before_sweep(service):
    service.permissions.request({"request_id": "abcde"})
    service.clock[0] = TTL
    service.events.envelope("interactive", "late", button(OWNER, "friday_permission_allow_abcde"))
    assert service.notices == [(VERDICT_METHOD, {"request_id": "abcde", "behavior": "deny"})]


@pytest.fixture
def control(root):
    received = []
    path = root / "runtime" / "ctl.sock"
    path.parent.mkdir()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            received.append(request)
            status = {"pid": 123, "uptime": 10, "restarts": 0} if request["cmd"] == "status" else {}
            self.wfile.write(json.dumps({"ok": True, **status}).encode() + b"\n")

    with socketserver.UnixStreamServer(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield path, received
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_supervisor_client(control, root):
    path, received = control
    assert supervisor_request(path, cmd="status")["pid"] == 123
    assert supervisor_request(path, cmd="screen") == {"ok": True}
    assert received == [{"cmd": "status"}, {"cmd": "screen"}]
    with pytest.raises(SupervisorOffline):
        supervisor_request(root / "runtime" / "missing.sock", cmd="status")


def test_local_commands_runtime_freeze_and_history(control, root, service):
    _, received = control
    runtime = root / "config/runtime.json"
    runtime.write_text('{"compact_at": ["13:30"], "tz": "UTC"}')
    freeze = root / "data/state/freeze"
    router = service.events
    history = root / "scripts/history.py"
    history.parent.mkdir()
    history.write_text("import sys\nprint(' '.join(sys.argv[1:]))\n")
    inputs = (
        "/status", "/stop", "/compact", "/reset", "/restart", "/model sonnet",
        "/reasoning medium", "/approvals on", "/sessions", "/history search queue",
        "/save json old-id", "/title New title", "/resume existing-id", "/pause",
    )
    for index, text in enumerate(inputs):
        assert router.event(message(text, ts=f"5.{index:06d}"))
    assert freeze.exists()
    assert router.event(message("/pause off", ts="6.000001"))
    assert not freeze.exists()
    assert not service.notices
    assert json.loads(runtime.read_text()) == {
        "compact_at": ["13:30"], "tz": "UTC", "model": "sonnet",
        "effort": "medium",
    }
    assert [item for item in received if item["cmd"] != "status"] == [
        {"cmd": "esc"}, {"cmd": "type", "text": "/compact"},
        {"cmd": "restart", "fresh": True}, {"cmd": "restart", "fresh": False},
        {"cmd": "restart", "fresh": False}, {"cmd": "restart", "fresh": False},
        {"cmd": "restart", "fresh": False},  # /approvals applies by restarting
        {"cmd": "type", "text": "/rename New title"}, {"cmd": "type", "text": "/resume existing-id"},
    ]
    posts = [params["text"] for method, params in service.client.calls if method == "post"]
    assert '"pid": 123' in posts[0]
    assert "list" in posts and "search queue" in posts
    uploads = [params for method, params in service.client.calls if method == "upload"]
    assert json.loads(uploads[0]["file"]) == {"id": "old-id", "transcript": "show old-id\n"}
    assert uploads[0]["channel"] == OWNER_DM


def test_guard_toggle(control, root, service):
    _, received = control
    settings = root / ".claude/settings.json"
    guard_on = lambda: json.loads(settings.read_text())["guard"]["enabled"]
    router = service.events
    texts = lambda: [params["text"] for method, params in service.client.calls if method == "post"]

    assert router.event(message("/approvals", ts="7.000001"))
    assert "guard is OFF" in texts()[-1]  # the default: no settings file, no guard
    assert router.event(message("/approvals on", ts="7.000002"))
    assert guard_on() is True and "guard is now on" in texts()[-1]
    assert router.event(message("/approvals", ts="7.000003"))
    assert "guard is ON" in texts()[-1]
    assert router.event(message("!autoapprove off", ts="7.000004"))
    assert guard_on() is False and "guard is now off" in texts()[-1]
    assert router.event(message("/approvals bogus", ts="7.000005"))
    assert "Use /approvals on" in texts()[-1] and guard_on() is False
    assert [item for item in received if item["cmd"] == "restart"] == [{"cmd": "restart", "fresh": False}] * 2


def test_missing_supervisor_reply(service):
    assert service.events.event(message("/status"))
    assert service.client.calls[-1][1]["text"] == "supervisor offline"


def test_mcp_permission_request_dispatch(service):
    output = io.StringIO()
    server = MCPServer(output)
    server.serve(
        [
            rpc("initialize", {"protocolVersion": "2025-06-18"}, 1),
            rpc("notifications/initialized"),
            rpc(PERMISSION_REQUEST, {"request_id": "abcde", "tool_name": "Read"}),
        ],
        service.tools, service.permissions, lambda: None,
    )
    assert "abcde" in service.permissions.pending
    assert service.client.calls[0][0] == "post"
    assert len(output.getvalue().splitlines()) == 1


def test_live_transport_wiring_with_sdk_stubs(root, monkeypatch):
    from slack_sdk import socket_mode, web

    calls = []
    client = FakeSlack()

    class SocketStub:
        def __init__(self, **options):
            assert options["web_client"] is client
            self.socket_mode_request_listeners = []

        def connect(self):
            calls.append("connect")
            listener, = self.socket_mode_request_listeners
            listener(self, SimpleNamespace(
                envelope_id="app-mention", type="events_api",
                payload={"event": message("inspect", type="app_mention")},
            ))

        def send_socket_mode_response(self, response):
            calls.append(response)

        def close(self):
            calls.append("close")

    monkeypatch.setattr(web, "WebClient", lambda **options: client)
    monkeypatch.setattr(socket_mode, "SocketModeClient", SocketStub)
    monkeypatch.setattr(slack_server, "configure_logging", lambda path: None)
    monkeypatch.setattr(os, "umask", lambda mode: None)
    monkeypatch.setenv("FRIDAY_OFFLINE", "0")
    monkeypatch.setenv("FRIDAY_NOTIFY_ON_START", "0")
    monkeypatch.setenv("SLACK_ALLOWED_USERS", OWNER)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "mock-bot-credential")
    monkeypatch.setenv("SLACK_APP_TOKEN", "mock-app-credential")
    stdin = io.StringIO(
        "\n".join([rpc("initialize", request_id=1), rpc("notifications/initialized")]) + "\n"
    )
    stdout = io.StringIO()
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", stdin)
        streams.setattr(sys, "stdout", stdout)
        assert slack_server.main(root) == 0

    assert calls == ["connect", {"envelope_id": "app-mention"}, "close"]
    handshake, event = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert handshake["id"] == 1
    assert event["method"] == CHANNEL_METHOD
    assert json.loads(event["params"]["content"])["type"] == "app_mention"
    assert [method for method, _ in client.calls] == ["open", "reaction"]  # owner DM resolved at startup


@pytest.mark.parametrize("notify", [False, True])
def test_offline_stdio_and_http(root, notify):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = {
        **os.environ,
        "FRIDAY_OFFLINE": "1",
        "FRIDAY_INJECT_PORT": str(port),
        "FRIDAY_NOTIFY_ON_START": "1" if notify else "0",
        "SLACK_ALLOWED_USERS": OWNER,
        "SLACK_BOT_TOKEN": "",
        "SLACK_APP_TOKEN": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
    }
    wrapper = (
        "import runpy, sys; from pathlib import Path; "
        "sys.exit(runpy.run_path(sys.argv[1])['main'](Path(sys.argv[2])))"
    )

    def http(method, path, body=None):
        connection = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            payload = json.dumps(body).encode() if body is not None else None
            connection.request(method, path, body=payload)
            response = connection.getresponse()
            assert response.status == 200
            return json.loads(response.read())
        finally:
            connection.close()

    argv = [sys.executable, "-B", "-c", wrapper, str(ROOT / "channels/slack/server.py"), str(root)]
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=root, bufsize=0,
    ) as process, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)

        def send(*lines):
            process.stdin.write(("\n".join(lines) + "\n").encode())

        def receive():
            assert selector.select(timeout=3), "MCP response timed out"
            return json.loads(process.stdout.readline())

        try:
            send(
                rpc("initialize", {"protocolVersion": "2025-06-18"}, 1),
                rpc("notifications/initialized"),
                rpc("ping", request_id=2),
            )
            assert receive()["id"] == 1
            assert receive()["id"] == 2
            initial = http("GET", "/outbox")
            assert len(initial) == int(notify)
            if notify:
                assert initial[0]["channel"] == OWNER_DM and "online" in initial[0]["text"]

            assert http("POST", "/inject", {"user": STRANGER, "text": "ignored"}) == {"accepted": False}
            assert http("POST", "/inject", {
                "user": OWNER, "channel": CHANNEL, "text": "inspect", "thread_ts": "20.000001",
            }) == {"accepted": True}
            event = receive()
            assert event["method"] == CHANNEL_METHOD
            assert json.loads(event["params"]["content"])["thread_ts"] == "20.000001"

            assert http("POST", "/inject", {"user": OWNER, "command": "/help"}) == {"accepted": True}
            send(
                rpc(PERMISSION_REQUEST, {"request_id": "abcde", "input_preview": "private preview"}),
                rpc("ping", request_id=3),
            )
            assert receive()["id"] == 3
            assert http("POST", "/inject", {"user": OWNER, "text": "!approve abcde"}) == {"accepted": True}
            assert receive()["params"] == {"request_id": "abcde", "behavior": "allow"}

            rows = http("GET", "/outbox")[len(initial) :]
            assert [row["method"] for row in rows] == [
                "reactions.add", "chat.postMessage", "chat.postMessage", "chat.update", "chat.postMessage",
            ]
            outbox = root / "runtime/outbox.jsonl"
            assert [json.loads(line) for line in outbox.read_text().splitlines()] == [*initial, *rows]
            assert "private preview" not in outbox.read_text()
            assert outbox.stat().st_mode & 0o777 == 0o600
            log = (root / "logs/slack.log").read_text()
            assert "count=1" in log and STRANGER not in log and "ignored" not in log
        finally:
            process.stdin.close()
            process.wait(timeout=5)
        assert process.returncode == 0


def test_agent_panel_opened_suggests_prompts_for_owner_only(service):
    def started(user):
        return {"event": {"type": "assistant_thread_started", "assistant_thread": {
            "user_id": user, "channel_id": CHANNEL, "thread_ts": "9.000000"}}}

    service.events.envelope("events_api", "a1", started(STRANGER))
    assert not service.client.calls
    service.events.envelope("events_api", "a2", started(OWNER))
    (method, params), = service.client.calls
    assert method == "prompts" and params["channel_id"] == CHANNEL and params["thread_ts"] == "9.000000"
    assert params["prompts"][0]["title"] == "Server health"
    assert params["prompts"][1] == {
        "title": "Today's schedule",
        "message": "What is scheduled for today?",
    }
    assert not service.notices  # panel opening is not forwarded to Claude
