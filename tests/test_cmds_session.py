"""Session commands plug-in: /sethome, /clear, /retry, /subgoal, /branch and the unavailable ones."""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

import pytest
from test_slack_channel import ROOT, control, message, service  # noqa: F401

SECRETS = ("xoxb-test-bot-token", "xapp-test-app-token")
ENV = (
    "# Slack settings\n"
    "SLACK_BOT_TOKEN=xoxb-test-bot-token\n"
    "SLACK_APP_TOKEN='xapp-test-app-token'\n"
    "SLACK_ALLOWED_USERS=UOWNER\n"
    "SLACK_HOME_CHANNEL=C0OLDHOME1\n"
    "SLACK_OWNER_DM=D0OWNERDM1\n"
)
NEW = "C0NEWHOME12"


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory(prefix=".test-session-", dir=ROOT / "channels/slack") as directory:
        root = Path(directory)
        (root / "config").mkdir(parents=True)
        (root / "channels/slack").mkdir(parents=True)
        shutil.copyfile(ROOT / "config/commands.json", root / "config/commands.json")
        for plugin in (ROOT / "channels/slack").glob("cmds_*.py"):
            shutil.copyfile(plugin, root / "channels/slack" / plugin.name)
        env = root / "config/slack.env"
        env.write_text(ENV)
        env.chmod(0o600)
        yield root


def posts(service):
    return [params["text"] for method, params in service.client.calls if method == "post"]


def forwarded(service):
    return [json.loads(params["content"]) for _, params in service.notices]


def run(service, text, channel="CWORK", ts="9.000001"):
    assert service.events.event(message(text, channel=channel, ts=ts))


def env_lines(root):
    return (root / "config/slack.env").read_text().splitlines()


def test_sethome_saves_current_channel_and_restarts(control, root, service):
    _, received = control
    run(service, "/sethome", channel="CWORK")
    lines = env_lines(root)
    assert "SLACK_HOME_CHANNEL=CWORK" in lines
    assert [line for line in lines if "HOME" not in line] == [line for line in ENV.splitlines() if "HOME" not in line]
    assert len(lines) == len(ENV.splitlines())
    assert stat.S_IMODE((root / "config/slack.env").stat().st_mode) == 0o600
    assert sorted(path.name for path in (root / "config").iterdir()) == ["commands.json", "slack.env"]
    assert [item["cmd"] for item in received] == ["status", "restart"]
    assert received[-1] == {"cmd": "restart", "fresh": False}
    text = posts(service)[0]
    assert "CWORK" in text and "/invite" in text and "Restarting" in text
    assert not any(secret in text for secret in SECRETS)


def test_sethome_alias_dm_and_explicit_id(control, root, service):
    _, received = control
    run(service, "!set-home", channel="D0MYDM12345")
    assert "SLACK_HOME_CHANNEL=D0MYDM12345" in env_lines(root)
    assert "direct message" in posts(service)[0] and "/invite" not in posts(service)[0]
    run(service, f"/friday sethome {NEW}", channel="CELSEWHERE", ts="9.000002")
    assert "SLACK_HOME_CHANNEL=" + NEW in env_lines(root)
    run(service, "/sethome <#C0MENTION123|ops>", ts="9.000003")
    assert "SLACK_HOME_CHANNEL=C0MENTION123" in env_lines(root)
    assert [item["cmd"] for item in received].count("restart") == 3


def test_sethome_status_shows_only_the_channel_id(control, root, service):
    _, received = control
    run(service, "/sethome status", channel="C0OLDHOME1")
    run(service, "/sethome show", channel="CWORK", ts="9.000002")
    first, second = posts(service)
    assert "`C0OLDHOME1` (this channel)" in first
    assert "`C0OLDHOME1`" in second and "this channel" not in second
    assert not any(secret in text for text in (first, second) for secret in SECRETS)
    assert env_lines(root) == ENV.splitlines()
    assert received == []


@pytest.mark.parametrize("argument", ["general", "#general", "c0lowercase1", "C1", "X0NOTCHAN123", "C0ABC DEF123", "../etc"])
def test_sethome_rejects_bad_ids(control, root, service, argument):
    _, received = control
    run(service, f"/sethome {argument}")
    assert env_lines(root) == ENV.splitlines()
    assert received == []
    assert "channel-id" in posts(service)[0]


def test_sethome_unchanged_does_not_restart(control, root, service):
    _, received = control
    run(service, "/sethome", channel="C0OLDHOME1")
    assert "already" in posts(service)[0]
    assert env_lines(root) == ENV.splitlines()
    assert received == []


def test_sethome_file_shapes(control, root, service):
    path = root / "config/slack.env"
    path.write_text("export SLACK_HOME_CHANNEL = 'C0QUOTED123'\r\nOTHER=1\r\n# SLACK_HOME_CHANNEL=Ccomment\nSLACK_HOME_CHANNEL=C0DUPLICATE1")
    run(service, "/sethome", channel="CWORK")
    assert path.read_bytes() == (
        b"export SLACK_HOME_CHANNEL =CWORK\r\nOTHER=1\r\n# SLACK_HOME_CHANNEL=Ccomment\nSLACK_HOME_CHANNEL=CWORK"
    )
    path.write_text("SLACK_BOT_TOKEN=x")  # no trailing newline, no home line
    run(service, "/sethome", channel="CWORK", ts="9.000002")
    assert path.read_text() == "SLACK_BOT_TOKEN=x\nSLACK_HOME_CHANNEL=CWORK\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_sethome_keeps_symlink_target_and_mode(control, root, service):
    target = root / "elsewhere.env"
    (root / "config/slack.env").rename(target)
    (root / "config/slack.env").symlink_to(target)
    run(service, "/sethome", channel="CWORK")
    assert (root / "config/slack.env").is_symlink()
    assert "SLACK_HOME_CHANNEL=CWORK" in target.read_text().splitlines()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_sethome_supervisor_offline_keeps_the_saved_value(root, service):
    run(service, "/sethome", channel="CWORK")  # no control socket in this test
    assert "SLACK_HOME_CHANNEL=CWORK" in env_lines(root)
    assert "saved" in posts(service)[0] and "/restart" in posts(service)[0]


def test_sethome_missing_file_is_reported_without_details(control, root, service):
    (root / "config/slack.env").unlink()
    run(service, "/sethome")
    assert "can't read" in posts(service)[0]
    assert not (root / "config/slack.env").exists()


def test_clear_restarts_fresh(control, root, service):
    _, received = control
    run(service, "/clear")
    assert received[-1] == {"cmd": "restart", "fresh": True}
    assert "fresh session" in posts(service)[0]


def test_retry_and_subgoal_forward_to_claude(root, service):
    run(service, "/retry", ts="9.000001")
    run(service, "/retry use the other file", ts="9.000002")
    run(service, "/subgoal add tests green", ts="9.000003")
    run(service, "!subgoal", ts="9.000004")
    retry, retry_notes, add, listing = forwarded(service)
    assert retry["type"] == "message" and "Retry my previous request" in retry["text"]
    assert "My notes" not in retry["text"] and "My notes for this attempt: use the other file" in retry_notes["text"]
    assert add["text"].endswith("/subgoal add tests green")
    assert listing["text"].endswith("/subgoal")
    assert add["channel"] == "CWORK" and add["ts"] == "9.000003"
    assert posts(service) == ["Retrying your previous request.", "Retrying your previous request."]


def test_branch_types_into_claude_code(control, root, service):
    _, received = control
    run(service, "/branch experiment one", ts="9.000001")
    run(service, "!fork", ts="9.000002")
    run(service, "/branch --here keep", ts="9.000003")
    run(service, "/branch " + "x" * 81, ts="9.000004")
    assert [item for item in received if item["cmd"] == "type"] == [
        {"cmd": "type", "text": "/branch experiment one"},
        {"cmd": "type", "text": "/branch"},
        {"cmd": "type", "text": "/branch keep"},
    ]
    assert "single-line" in posts(service)[-1]


def test_unavailable_commands_stay_honest(root, service):
    names = ("undo", "rewind", "handoff", "discard", "prompt", "compose", "topic")
    for index, name in enumerate(names):
        run(service, f"/{name}", ts=f"9.{index:06d}")
    for text in posts(service):
        assert text.startswith("n/a on Slack/Claude Code: ")
        assert "legacy" not in text.lower() and "Friday conversation timeline" not in text
    entries = {e["name"]: e for e in json.loads((ROOT / "config/commands.json").read_text())}
    assert all(entries[name]["tier"] == "na" for name in ("undo", "rewind", "handoff", "discard", "prompt", "topic"))
    assert os.path.exists(ROOT / "channels/slack/cmds_session.py")


def test_real_slack_env_is_never_touched(control, root, service):
    real = ROOT / "config/slack.env"

    def fingerprint():  # metadata only: the file's contents are never read
        if not real.exists():
            return None
        info = real.stat()
        return (info.st_ino, info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode))

    before = sorted(path.name for path in real.parent.iterdir())
    marker = fingerprint()
    for index, text in enumerate(("/sethome", f"/sethome {NEW}", "/sethome status", "/sethome general")):
        run(service, text, channel="CWORK", ts=f"9.{index:06d}")
    assert "SLACK_HOME_CHANNEL=" + NEW in env_lines(root)
    assert fingerprint() == marker
    assert sorted(path.name for path in real.parent.iterdir()) == before
