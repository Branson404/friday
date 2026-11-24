"""The original local and prompt commands, driven through the real CommandRouter in all three input forms.

Everything runs against a throw-away root with a fake supervisor socket; the live service, runtime/, data/ and
config/runtime.json are never touched.
"""

from __future__ import annotations

import json
import re
import shutil
import socketserver
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest
from conftest import HISTORY_SCHEMA

from channels.slack.commands import (
    FORWARDED, REQUIRES_ARGS, CommandRouter, SupervisorError, clip_lines,
)
from channels.slack.events import SlackEvents
from channels.slack.permissions import PermissionRelay
from channels.slack.transport import MAX_CHARS, Redactor, SlackTools

ROOT = Path(__file__).resolve().parents[1]
OWNER = "UOWNER"
LOCAL = {
    "help", "commands", "status", "whoami", "version", "approve", "deny", "pause", "stop", "compress", "new",
    "restart", "provider", "models", "model", "reasoning", "approvals", "autoapprove", "sessions", "history", "save", "title", "resume",
    "queue", "steer", "bg", "btw", "goal", "loop", "heartbeat",
}
PROMPT = (
    "rollback agents refine review plan moa context profile personality diff footer skills memory learn init "
    "cron suggestions blueprint curator usage insights debug"
).split()


class Env:
    def __init__(self, root: Path):
        self.root = root
        self.received: list[dict] = []
        self.errors: dict[str, str] = {}
        self.status = {"pid": 123, "uptime": 3700, "restarts": 2}
        self.replies: list[str] = []
        self.forwards: list[dict] = []
        self.exports: list[tuple[str, str]] = []
        self.verdicts: list[tuple] = []
        self.router = CommandRouter(
            root,
            version="test",
            verdict=lambda *a: (self.verdicts.append(a), f"verdict {a}")[1],
            export=lambda path, title: self.exports.append((title, Path(path).read_text())),
            redact=lambda text: text.replace("SECRET", "[redacted]"),
        )

    def run(self, text: str, slash: str | None = None, **event) -> list[str]:
        self.replies, self.forwards = [], []
        self.router.route(
            {"channel": "C1", "user": OWNER, "ts": "1.000001", "text": text, **event},
            slash, self.replies.append, self.forwards.append,
        )
        return self.replies

    def forms(self, name: str, args: str = "") -> list[tuple[str, list[str], list[dict]]]:
        """Run `/name args` (native slash), `!name args` and `/friday name args`; return each form's replies."""
        results = []
        for text, slash in ((args, f"/{name}"), (f"!{name} {args}".strip(), None), (f"{name} {args}".strip(), "/friday")):
            results.append((text, list(self.run(text, slash)), list(self.forwards)))
        return results

    @property
    def typed(self) -> list[str]:
        return [item["text"] for item in self.received if item["cmd"] == "type"]

    @property
    def runtime(self) -> dict:
        path = self.root / "config/runtime.json"
        return json.loads(path.read_text()) if path.exists() else {}


def build_history(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(HISTORY_SCHEMA)
    conn.execute("INSERT INTO sessions VALUES ('s1','slack',NULL,'First chat',1000.0,2000.0,'m',2)")
    conn.execute("INSERT INTO sessions VALUES ('s2','cron',NULL,NULL,3000.0,4000.0,'m',1)")
    rows = [
        (1, "s1", "user", "check the ai-agent budget please", None, 1001.0),
        (2, "s1", "assistant", "done " + "x" * 5000, None, 1002.0),
        (3, "s2", "user", "hello world", None, 3001.0),
    ]
    for row in rows:
        conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)", row)
        conn.execute("INSERT INTO messages_fts(rowid, content) VALUES (?, ?)", (row[0], row[3]))
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path):
    history_path = tmp_path / "history.db"
    build_history(history_path)
    with tempfile.TemporaryDirectory(prefix="hm") as directory:
        root = Path(directory)
        (root / "config").mkdir()
        (root / "runtime").mkdir()
        (root / "data").mkdir()
        (root / "scripts").mkdir()
        (root / "channels/slack").mkdir(parents=True)
        shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
        for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
            (root / "channels/slack").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
        shutil.copytree(ROOT / ".claude/commands", root / ".claude/commands")
        shutil.copyfile(ROOT / "scripts/history.py", root / "scripts/history.py")
        shutil.copyfile(history_path, root / "data/history.db")
        holder = Env(root)

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                holder.received.append(request)
                error = holder.errors.get(request["cmd"])
                reply = {"ok": False, "error": error} if error else {
                    "ok": True,
                    **({**holder.status, **{k: v for k, v in holder.runtime_view().items()}} if request["cmd"] == "status" else {}),
                }
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        holder.runtime_view = lambda: {}
        with socketserver.UnixStreamServer(str(root / "runtime/ctl.sock"), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield holder
            finally:
                server.shutdown()
                thread.join(timeout=2)


def assert_clean(replies: list[str]) -> None:
    assert replies and all(reply.strip() for reply in replies)
    joined = "\n".join(replies)
    for bad in ("internal error", "local command failed", "Traceback", "Unknown command"):
        assert bad not in joined, joined


# ---------------------------------------------------------------------------------------------- registry


def test_registry_counts_and_handlers(env):
    entries = env.router.commands
    local = {e["name"] for e in entries if e["tier"] == "local" and not e["handler"].startswith(("session_", "ops_", "runtime_"))}
    prompt = {e["name"] for e in entries if e["tier"] == "prompt"}
    assert local == LOCAL
    assert prompt == set(PROMPT)
    for entry in entries:
        if entry["tier"] == "local":
            assert entry["handler"] in env.router.local or entry["handler"] in FORWARDED
    assert REQUIRES_ARGS <= LOCAL | set(PROMPT)


def test_hints_do_not_advertise_retired_features(env):
    for entry in env.router.commands:
        if entry["tier"] in ("local", "prompt") and not entry["handler"].startswith(("session_", "ops_")):
            hint = entry["args_hint"].lower()
            assert not any(word in hint for word in ("nous", "--provider", "--global", "gate add", "slot="))


# ---------------------------------------------------------------------------------- every local command


@pytest.mark.parametrize("name,args", [
    ("help", ""), ("help", "model"), ("commands", ""), ("commands", "2"), ("status", ""), ("whoami", ""),
    ("version", ""), ("v", ""), ("approve", ""), ("deny", "not now"), ("pause", "status"), ("stop", ""),
    ("compress", ""), ("compact", "keep the schedule work"), ("new", ""), ("reset", ""), ("restart", ""),
    ("model", ""), ("reasoning", ""), ("approvals", ""), ("autoapprove", "status"), ("sessions", ""),
    ("history", ""), ("history", "5"), ("history", "show s1"), ("history", "search hello"),
    ("title", "Weekly review"), ("resume", "weekly"),
])
def test_local_command_works_in_all_three_forms(env, name, args):
    for text, replies, forwards in env.forms(name, args):
        assert_clean(replies)
        assert not forwards, (name, text)


def test_whoami_and_version_text(env):
    assert env.run("!whoami") == [f"Friday owner ({OWNER})."]
    assert env.run("!v") == ["Friday Slack channel test."]


def test_approve_deny_pass_through_with_distinct_forms(env):
    env.run("/approve")
    env.run("!approve abcde")
    env.run("/deny too risky")
    assert env.verdicts == [("allow", "", False), ("allow", "abcde", True), ("deny", "too risky", False)]


@pytest.mark.parametrize("name,alias", [
    ("new", "reset"), ("compress", "compact"), ("loop", "proactive"), ("heartbeat", "hb"), ("queue", "q"),
    ("steer", "s"), ("context", "ctx"), ("agents", "tasks"), ("version", "v"), ("blueprint", "bp"),
    ("suggestions", "suggest"),
])
def test_aliases_resolve_to_same_entry(env, name, alias):
    assert env.router.by_name[alias] is env.router.by_name[name]


# ---------------------------------------------------------------------- what is typed into Claude Code


def test_typed_text_is_real_claude_code_commands(env):
    env.run("/compress")
    env.run("/title New name")
    env.run("/resume 0f3a")
    env.run("!compact keep the decisions")
    assert env.typed == ["/compact", "/rename New name", "/resume 0f3a", "/compact keep the decisions"]
    # Claude Code 2.1.329 ships /compact [instructions], /rename [name] and /resume [id or search term].
    assert all(re.fullmatch(r"/(compact|rename|resume)( .+)?", text) for text in env.typed)


def test_typed_text_rejects_bad_input(env):
    assert env.run("/title") == ["Provide a session title."]
    assert env.run("/resume") == ["Provide a Claude Code session ID or title."]
    assert env.run("/title one\ntwo") == ["Use a single line of text."]
    assert env.run("/compress a\x1bb") == ["Use a single line of text."]
    assert "too long" in env.run("/title " + "x" * 4001)[0]
    assert env.typed == []


def test_supervisor_refusal_reason_reaches_slack(env):
    env.errors["type"] = "Claude input is busy"
    assert env.run("/title Hello") == ["Claude Code could not take that: Claude input is busy."]
    env.errors["esc"] = "x" * 200  # too long to relay
    assert env.run("/stop") == ["Supervisor command failed."]
    assert str(SupervisorError()) == ""


def test_supervisor_offline_message(env):
    (env.root / "runtime/ctl.sock").unlink()
    assert env.run("/stop") == ["supervisor offline"]
    assert env.run("/status") == ["supervisor offline"]


# ------------------------------------------------------------------------------------ status & settings


def test_status_is_readable_and_flags_pending_settings(env):
    env.runtime_view = lambda: {"model": "claude-sonnet-5-5", "effort": "high", "guard": "off"}
    (env.root / "config/runtime.json").write_text(json.dumps({"effort": "low"}))
    text = env.run("/status")[0]
    assert "Claude Code is running (pid 123, up 1h 1m, 2 restarts)." in text
    assert "Friday is active." in text
    assert "Saved effort differ from the running session" in text
    assert '"pid": 123' in text and '"paused": false' in text
    env.run("/pause")
    assert "PAUSED" in env.run("!status")[0]


def test_model_validation_and_change(env):
    assert "claude-sonnet-5-5" in env.run("/model")[0]
    for bad in ("gpt-4", "sonnet 4", "claude sonnet", "claude-", "--provider x", "sonnet[1m]", "`rm`"):
        reply = env.run(f"/model {bad}")[0]
        assert "not a Claude model" in reply or "is not" in reply, bad
    assert env.runtime == {}
    assert env.received == []  # nothing restarted
    for good in ("opus", "Sonnet", "claude-opus-4-1", "claude-haiku-4-5-20251001", "fable"):
        env.received.clear()
        assert "Saved model" in env.run(f"!model {good}")[0]
        assert env.runtime["model"] == good.lower()
        assert {"cmd": "restart", "fresh": False} in env.received
    assert "Saved model `claude-sonnet-5-5`" in env.run("/model reset")[0]


def test_reasoning_values_match_claude_effort_choices(env):
    for level in ("low", "medium", "high", "xhigh", "max", "ultracode"):
        env.run(f"/reasoning {level.upper()}" if level == "xhigh" else f"/reasoning {level}")
        assert env.runtime["effort"] == level
    assert env.run("/reasoning turbo") == ["Use /reasoning <low|medium|high|xhigh|max|ultracode|default>."]
    assert env.run("/reasoning --global high")[0].startswith("Use /reasoning")
    assert "effort is `ultracode`" in env.run("/reasoning")[0]


def test_unchanged_setting_does_not_restart(env):
    env.run("/reasoning medium")
    env.received.clear()
    reply = env.run("/reasoning medium")[0]
    assert "already `medium`" in reply
    assert env.received == [{"cmd": "status"}] or env.received == []
    assert not [item for item in env.received if item["cmd"] == "restart"]
    reply = env.run("/approvals off")[0]  # the guard is off by default
    assert "already off" in reply
    assert not [item for item in env.received if item["cmd"] == "restart"]


def test_setting_differs_from_running_session_still_restarts(env):
    env.runtime_view = lambda: {"effort": "low"}
    (env.root / "config/runtime.json").write_text(json.dumps({"effort": "medium"}))
    assert "Saved effort `medium`" in env.run("/reasoning medium")[0]
    assert {"cmd": "restart", "fresh": False} in env.received


def test_setting_saved_when_supervisor_offline(env):
    (env.root / "runtime/ctl.sock").unlink()
    reply = env.run("/model opus")[0]
    assert "supervisor is offline" in reply and env.runtime["model"] == "opus"


def test_approvals_forms_and_case(env):
    settings = env.root / ".claude/settings.json"
    guard_on = lambda: json.loads(settings.read_text())["guard"]["enabled"]
    assert "guard is OFF" in env.run("/approvals")[0]  # no settings file yet: off
    assert "guard is now on" in env.run("/approvals ON")[0] and guard_on() is True
    assert "guard is ON" in env.run("/approvals Status")[0]
    assert "guard is now off" in env.run("!autoapprove off")[0] and guard_on() is False
    assert env.run("/approvals maybe")[0].startswith("Use /approvals on")
    assert env.runtime == {}  # the switch lives in .claude/settings.json and never touches config/runtime.json


def test_new_and_restart(env):
    assert "fresh" in env.run("/new")[0].lower()
    assert "conversation continues" in env.run("/restart")[0]
    assert [item for item in env.received if item["cmd"] == "restart"] == [
        {"cmd": "restart", "fresh": True}, {"cmd": "restart", "fresh": False},
    ]


def test_pause_forms(env):
    freeze = env.root / "data/state/freeze"
    assert "paused" in env.run("/pause")[0] and freeze.exists()
    assert "already paused" in env.run("/pause because testing")[0]
    assert "PAUSED" in env.run("/pause status")[0] and freeze.exists()
    assert env.run("/pause off now")[0] == "Friday resumed." and not freeze.exists()
    assert env.run("!pause OFF")[0] == "Friday was not paused."
    assert env.run("/pause resume")[0] == "Friday was not paused."
    assert env.run("/pause status")[0] == "Friday is not paused."
    assert not freeze.exists()


# ------------------------------------------------------------------------- history, sessions, save


def test_history_tail_is_trimmed_to_one_message(env):
    reply = env.run("/history")[0]
    assert len(reply) <= MAX_CHARS
    assert "done " in reply and reply.count("x" * 400) == 0
    assert "…" in reply
    assert len(env.run("/history 2")[0]) <= MAX_CHARS


def test_history_show_unknown_and_known(env):
    assert env.run("/history show nope") == ["No such session."]
    reply = env.run("/history show s1")[0]
    assert reply.startswith("First chat [slack]") and len(reply) <= MAX_CHARS
    assert env.run("/history show") == ["Use /history [1–100], /history show <id> or /history search <query>."]
    assert env.run("/history 0")[0].startswith("Use /history")
    assert env.run("/history 101")[0].startswith("Use /history")
    assert env.run("/history search --limit 5")[0].startswith("Use /history")
    assert env.run("/history show -x")[0].startswith("Use /history")


def test_history_search_handles_hyphens_and_bad_syntax(env):
    assert "ai-agent" in env.run("/history search ai-agent")[0]
    assert "[hello] world" in env.run("/history search hello")[0]
    assert env.run("/history search zzzznothing") == ["No history found."]
    assert env.run('/history search "unbalanced') != []
    assert env.run('/history search "unbalanced')[0] in ("No history found.", "Search failed. Try simpler words.") or "unbalanced" in env.replies[0]


def test_sessions_lists_archive_and_claude_code_sessions(env):
    text = env.run("/sessions")[0]
    assert "s1  slack" in text and "Claude Code sessions" not in text
    key = re.sub(r"[^a-zA-Z0-9]", "-", str(env.root))
    project = env.root / "runtime/claude/projects" / key
    project.mkdir(parents=True)
    (project / "abc-123.jsonl").write_text("{}\n")
    (project / "empty.jsonl").write_text("")
    text = env.run("/sessions")[0]
    assert "Claude Code sessions" in text and "abc-123" in text and "empty" not in text


def test_save_exports_redacted_and_validates(env):
    assert env.run("/save json s2") == ["Exported history to the owner DM."]
    title, content = env.exports[-1]
    assert title == "history-s2.json" and json.loads(content)["id"] == "s2"
    assert env.run("/save HTML s2") == ["Exported history to the owner DM."]
    assert env.exports[-1][0] == "history-s2.html" and "<pre>" in env.exports[-1][1]
    assert env.run("/save md s1") == ["Exported history to the owner DM."]
    assert "x" * 5000 in env.exports[-1][1]  # the full text, not the trimmed chat view
    assert env.run("/save md missing") == ["No such session."]
    for bad in ("", "pdf s1", "md", "md ../etc/passwd", "md a b"):
        assert env.run(f"/save {bad}")[0].startswith("Use /save"), bad


def test_history_script_missing(env):
    (env.root / "scripts/history.py").unlink()
    assert env.run("/sessions") == ["History integration unavailable."]
    assert env.run("/history search x") == ["History integration unavailable."]


def test_clip_lines_keeps_requested_end():
    lines = "\n".join(f"line {number} " + "y" * 300 for number in range(40))
    tail = clip_lines(lines, keep="end", more="See more.")
    head = clip_lines(lines, keep="start", more="See more.")
    assert len(tail) <= 3400 and len(head) <= 3400
    assert tail.startswith("… ") and "line 39" in tail and "line 0 " not in tail
    assert head.endswith("See more.") and "line 0 " in head and "line 39" not in head
    assert clip_lines("a\nb") == "a\nb"


# ------------------------------------------------------------------------------------ forwarded locals


@pytest.mark.parametrize("name,handler,args", [
    ("queue", "queue", "run the backup check"), ("q", "queue", "later"), ("steer", "steer", "be briefer"),
    ("s", "steer", "x"), ("bg", "bg", "audit disk usage"), ("btw", "btw", "what port is this?"),
    ("goal", "goal", "ship the docs"), ("goal", "goal", ""), ("loop", "loop", "30m check disk"),
    ("proactive", "loop", "status"), ("heartbeat", "heartbeat", "every 1h look at disk"), ("hb", "heartbeat", ""),
])
def test_forwarded_commands_become_one_message_to_claude(env, name, handler, args):
    for text, replies, forwards in env.forms(name, args):
        assert replies == [] and len(forwards) == 1, (name, text)
        sent = forwards[0]
        assert sent["type"] == "message" and sent["channel"] == "C1"
        assert sent["text"].endswith(f"\n\n/{handler} {args}".rstrip())
        assert sent["text"].startswith(re.split(r"\n\n/", sent["text"])[0])
        lowered = sent["text"].lower()
        assert "~/.friday" not in lowered


def test_forward_instructions_are_safe_and_concrete():
    from channels.slack.commands import FORWARD_INSTRUCTIONS
    assert set(FORWARD_INSTRUCTIONS) == set(FORWARDED)
    for handler in ("loop", "heartbeat"):
        text = FORWARD_INSTRUCTIONS[handler]
        assert "config/schedule.yaml" in text and "wait for the owner's yes" in text
    assert "background subagent" in FORWARD_INSTRUCTIONS["bg"]


@pytest.mark.parametrize("name", ["queue", "steer", "bg", "btw", "moa", "learn"])
def test_commands_that_need_arguments_answer_with_usage(env, name):
    for text, replies, forwards in env.forms(name):
        assert not forwards and len(replies) == 1 and replies[0].startswith(f"Use `/{name} "), (name, text, replies)


def test_thread_is_preserved_on_forwarded_events(env):
    env.run("!steer be brief", thread_ts="9.000001")
    assert env.forwards[0]["thread_ts"] == "9.000001"
    env.run("!plan x", thread_ts="9.000002")
    assert env.forwards[0]["thread_ts"] == "9.000002"


# --------------------------------------------------------------------------------------- prompt commands


@pytest.mark.parametrize("name", PROMPT)
def test_prompt_commands_forward_the_prompt_file(env, name):
    for text, replies, forwards in env.forms(name, "some  focus <b>"):
        if name in REQUIRES_ARGS:
            continue
        assert replies == [] and len(forwards) == 1
        sent = forwards[0]
        assert (sent["type"], sent["name"]) == ("command", name)
        assert sent["args"] == "some  focus <b>"
        assert sent["file"] == f".claude/commands/{name}.md" and (ROOT / sent["file"]).is_file()


def test_prompt_with_empty_arguments(env):
    env.run("!review")
    assert env.forwards[0]["args"] == "" and env.forwards[0]["name"] == "review"
    env.run("/ctx")
    assert env.forwards[0]["name"] == "context"
    env.run("!tasks")
    assert env.forwards[0]["name"] == "agents"


def test_plugin_forward_command_carries_the_prompt_file(env):
    env.router._ctx.event = {"channel": "C1", "user": OWNER, "ts": "1.1", "text": "x"}
    env.router._ctx.forward = env.forwards.append
    env.router.forward_command("memory", "recall x")
    assert env.forwards[0]["file"] == ".claude/commands/memory.md" and env.forwards[0]["args"] == "recall x"


FORBIDDEN = re.compile(r"~/\.friday|\bnous\b|gateway", re.I)
PATHS = re.compile(r"`((?:scripts|bin|config|\.claude|channels|docs)/[A-Za-z0-9_./-]+?)`")


@pytest.mark.parametrize("name", PROMPT)
def test_prompt_files_are_valid_for_friday(name):
    text = (ROOT / ".claude/commands" / f"{name}.md").read_text()
    front = re.match(r"---\ndescription: (.+)\n---\n", text)
    assert front and len(front[1]) > 10
    assert text.count("$ARGUMENTS") == 1 and text.rstrip().endswith("$ARGUMENTS")
    if name != "curator":  # curator names the retired things it must look for
        assert not FORBIDDEN.search(text), FORBIDDEN.search(text)
    for path in PATHS.findall(text):
        if any(mark in path for mark in ("YYYYMMDD", "<", "*", "runtime.json")):
            continue
        assert (ROOT / path.rstrip("/")).exists(), f"{name}.md names missing path {path}"
    for script in re.findall(r"(?<![/\w])scripts/(\w+\.py)", text):
        assert (ROOT / "scripts" / script).is_file()
    for word in re.findall(r"memory\.py (\w+)", text):
        assert word in {"recall", "remember", "update", "forget", "signal", "proposal", "experiment", "log"}, word
    assert "config/*.env" not in text or "never" in text.lower()


def test_prompt_files_respect_hard_stops():
    for name in ("debug", "profile"):
        text = (ROOT / ".claude/commands" / f"{name}.md").read_text()
        assert "config/*.env" in text and "never" in text.lower()
    for name in ("cron", "blueprint", "init", "learn", "rollback", "skills"):
        assert re.search(r"approv|yes|confirm", (ROOT / ".claude/commands" / f"{name}.md").read_text(), re.I), name
    assert "preference" in (ROOT / ".claude/commands/footer.md").read_text()
    assert "CLAUDE.md" in (ROOT / ".claude/commands/personality.md").read_text()


# ------------------------------------------------------------------------------ routing and escaping


def test_unknown_commands_and_plain_text(env):
    assert env.run("!pla")[0].startswith("Unknown command.") and "`/plan`" in env.replies[0]
    assert env.run("/friday nonsensecmd")[0].startswith("Unknown command.")
    assert env.run("/friday") [0].startswith("Use /friday") and not env.forwards
    assert env.run("/friday /help model")[0].startswith("`/model")
    assert env.run("/friday ???")[0] == "Use /friday help to see available commands."
    assert env.run("just chatting") == [] and env.forwards[0]["text"] == "just chatting"
    assert env.run("/usr/bin/env python") == [] and env.forwards
    assert env.run("/tmp-looking-thing") == [] and env.forwards[0]["text"] == "/tmp-looking-thing"


def test_router_passes_arguments_through_unchanged(env):
    # Slack escaping is undone once, in events.py; the router must not decode a second time.
    env.run("!title Q&amp;A")
    assert env.typed == ["/rename Q&amp;A"]



def test_command_text_edge_cases(env):
    assert_clean(env.run("!HELP"))
    assert_clean(env.run("  !whoami  "))
    assert_clean(env.run("!help\nmodel"))
    assert "model" in env.run("!help\nmodel")[0]
    env.run("!goal line one\nline two")
    assert env.forwards[0]["text"].endswith("/goal line one\nline two")


# ---------------------------------------------------------------------------------- help and /commands


def test_help_filters_and_caps(env):
    exact = env.run("/help model")
    assert len(exact) == 1 and exact[0].count("\n") == 0 and exact[0].startswith("`/model ")
    assert "Show or change the configured provider's model" in exact[0]
    assert "(/reset)" in env.run("/help new")[0]
    assert env.run("/help zzzz") == ["No matching commands. Use /commands for the full list."]
    broad = env.run("/help e")[0]
    assert broad.count("\n") <= 12 and "more matches" in broad and len(broad) <= MAX_CHARS
    assert "/hb" in env.run("/help heartbeat")[0]
    assert "/compact" in env.run("/help compact")[0]


def test_commands_pages_cover_everything_and_fit_one_message(env):
    router = env.router
    pages = router.command_pages()
    assert sum(len(page) for page in pages) == len(router.commands)
    for number in range(1, len(pages) + 1):
        reply = env.run(f"/commands {number}")[0]
        assert len(reply) < MAX_CHARS and f"page {number}/{len(pages)}" in reply
    assert env.run(f"/commands {len(pages) + 1}") == [f"Use /commands <page> (1–{len(pages)})."]
    for bad in ("0", "abc", "-1", "1 2", "100"):
        assert env.run(f"/commands {bad}")[0].startswith("Use /commands")
    assert "page 1/" in env.run("!commands")[0]


def test_commands_describe_each_command(env):
    text = "\n".join(line for page in env.router.command_pages() for line in page)
    assert "· local" not in text and "· prompt" not in text
    assert "Draft an implementation plan" in text  # prompt description from the .md front matter
    assert "Make Friday read-only" in text


def test_commands_list_reflects_plugin_overrides_in_real_registry():
    """With the real plug-ins and registry loaded, paging and /help still work (read-only calls)."""
    with tempfile.TemporaryDirectory(prefix="hm") as directory:
        root = Path(directory)
        (root / "config").mkdir()
        shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
        shutil.copytree(ROOT / ".claude/commands", root / ".claude/commands")
        (root / "channels/slack").mkdir(parents=True)
        for path in (ROOT / "channels/slack").glob("cmds_*.py"):
            shutil.copyfile(path, root / "channels/slack" / path.name)
        router = CommandRouter(root, version="t", verdict=lambda *a: "", export=lambda *a: None, redact=lambda t: t)
        replies: list[str] = []
        forwards: list[dict] = []
        pages = router.command_pages()
        for number in range(1, len(pages) + 1):
            replies.clear()
            router.route({"channel": "C1", "user": OWNER, "ts": "1.1", "text": f"!commands {number}"}, None, replies.append, forwards.append)
            assert len(replies[0]) < MAX_CHARS, number
        names = {entry["name"] for entry in router.commands}
        assert len(names) == len(router.commands) >= 106
        replies.clear()
        override = next(e for e in router.commands if e["tier"] == "local" and e["handler"].startswith(("session_", "ops_")))
        router.route({"channel": "C1", "user": OWNER, "ts": "1.2", "text": f"!help {override['name']}"}, None, replies.append, forwards.append)
        assert override["name"] in replies[0] and "· local" not in replies[0]
        for entry in router.commands:  # every alias resolves, none shadows another command
            for alias in entry["aliases"]:
                assert router.by_name[alias] is entry


# ---------------------------------------------------------------------- end to end through SlackEvents


class FakeClient:
    def __init__(self):
        self.posts: list[dict] = []

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"10.{len(self.posts):06d}"}

    def reactions_add(self, **kwargs):
        return {"ok": True}


def test_end_to_end_reply_stays_in_thread_and_chunks(env):
    client = FakeClient()
    redact = Redactor(("tok",))
    tools = SlackTools(client, env.root, "DOWNER", redact)
    permissions = PermissionRelay(client, OWNER, "DOWNER", lambda *a: None, redact)
    events = SlackEvents(env.root, OWNER, "t", tools, permissions, lambda *a: None)
    assert events.event({"type": "message", "channel": "C1", "ts": "5.000001", "thread_ts": "5.000000",
                         "user": OWNER, "text": "!history 100"})
    assert events.event({"type": "message", "channel": "C1", "ts": "5.000002", "user": OWNER, "text": "/friday whoami"})
    assert client.posts[0]["thread_ts"] == "5.000000"
    assert all(len(post["text"]) <= MAX_CHARS for post in client.posts)
    assert len([post for post in client.posts if post.get("thread_ts") == "5.000000"]) == 1  # one message, not a flood
    assert client.posts[-1]["text"] == f"Friday owner ({OWNER})."
