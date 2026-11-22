import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import slack_app  # noqa: E402

MANIFEST = {"display_information": {"name": "Friday"}, "oauth_config": {"scopes": {"bot": ["chat:write"]}}}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    backup = tmp_path / "archive/slack-app"
    backup.mkdir(parents=True)
    env = tmp_path / "config/slack.env"
    env.parent.mkdir()
    env.write_text("SLACK_BOT_TOKEN=xoxb-old\nSLACK_APP_TOKEN=xapp-old\nSLACK_ALLOWED_USERS=U0OWNER001\n"
                   "SLACK_HOME_CHANNEL=D0OLDHOME1\nSLACK_OWNER_DM=D0OLDHOME1\n# keep me\n")
    env.chmod(0o600)
    (backup / "manifest.latest.json").write_text(json.dumps(MANIFEST))
    (backup / "slack-app-meta.json").write_text(json.dumps({"app_id": "A0OLD"}))
    monkeypatch.setattr(slack_app, "BACKUP", backup)
    monkeypatch.setattr(slack_app, "ENV_PATH", env)
    monkeypatch.delenv("SLACK_CONFIG_TOKEN", raising=False)
    return tmp_path


def fake_api(calls, responses):
    def call(method, *, token, config=False, **params):
        calls.append((method, config, params))
        return responses[method]
    return call


def test_update_env_keeps_other_lines_and_mode(sandbox):
    path = sandbox / "config/slack.env"
    slack_app.update_env(path, {"SLACK_BOT_TOKEN": "xoxb-new", "SLACK_OWNER_DM": "D0NEWDM001", "EXTRA": "1"})
    text = path.read_text()
    assert "SLACK_BOT_TOKEN=xoxb-new\n" in text and "SLACK_APP_TOKEN=xapp-old\n" in text
    assert "# keep me\n" in text and text.endswith("EXTRA=1\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_create_validates_then_creates_and_saves_credentials_privately(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "apps.manifest.validate": {"ok": True},
        "apps.manifest.create": {"ok": True, "app_id": "A0NEW", "oauth_authorize_url": "https://slack.com/oauth/x",
                                 "credentials": {"client_secret": "shh"}},
    }))
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    assert slack_app.main(["create"]) == 0
    assert [c[0] for c in calls] == ["apps.manifest.validate", "apps.manifest.create"]
    assert all(c[1] for c in calls)  # config token goes in the form body
    saved = sandbox / "archive/slack-app/credentials-A0NEW.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600 and json.loads(saved.read_text())["client_secret"] == "shh"
    out = capsys.readouterr().out
    assert "A0NEW" in out and "https://slack.com/oauth/x" in out and "shh" not in out


def test_create_refuses_a_rejected_manifest_and_a_missing_token(sandbox, monkeypatch, capsys):
    assert slack_app.main(["create"]) == 1 and "configuration token" in capsys.readouterr().err
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "apps.manifest.validate": {"ok": False, "errors": [{"message": "bad scope"}]}}))
    assert slack_app.main(["create"]) == 1 and "bad scope" in capsys.readouterr().err
    assert [c[0] for c in calls] == ["apps.manifest.validate"]  # never reaches create


def test_set_tokens_verifies_then_rewrites_env_without_printing_secrets(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "auth.test": {"ok": True, "team": "Example Workspace", "user_id": "U0BOT00001"},
        "apps.connections.open": {"ok": True},
        "conversations.open": {"ok": True, "channel": {"id": "D0NEWDM001"}},
    }))
    monkeypatch.setenv("NEW_SLACK_BOT_TOKEN", "xoxb-brandnew")
    monkeypatch.setenv("NEW_SLACK_APP_TOKEN", "xapp-brandnew")
    assert slack_app.main(["set-tokens"]) == 0
    values = slack_app.read_env(sandbox / "config/slack.env")
    assert values["SLACK_BOT_TOKEN"] == "xoxb-brandnew" and values["SLACK_APP_TOKEN"] == "xapp-brandnew"
    assert values["SLACK_ALLOWED_USERS"] == "U0OWNER001"  # owner kept
    assert values["SLACK_OWNER_DM"] == values["SLACK_HOME_CHANNEL"] == "D0NEWDM001"
    out = capsys.readouterr().out
    assert "brandnew" not in out and "D0NEWDM001" in out


def test_set_tokens_changes_nothing_when_a_token_is_rejected(sandbox, monkeypatch, capsys):
    before = (sandbox / "config/slack.env").read_text()
    monkeypatch.setattr(slack_app, "api", fake_api([], {
        "auth.test": {"ok": True, "team": "Z", "user_id": "U0BOT00001"},
        "apps.connections.open": {"ok": False, "error": "missing_scope"}}))
    monkeypatch.setenv("NEW_SLACK_BOT_TOKEN", "xoxb-brandnew")
    monkeypatch.setenv("NEW_SLACK_APP_TOKEN", "xapp-brandnew")
    assert slack_app.main(["set-tokens"]) == 1
    assert (sandbox / "config/slack.env").read_text() == before
    assert "missing_scope" in capsys.readouterr().err


def test_set_tokens_requires_token_shapes(sandbox, monkeypatch, capsys):
    monkeypatch.setenv("NEW_SLACK_BOT_TOKEN", "nope")
    monkeypatch.setenv("NEW_SLACK_APP_TOKEN", "xapp-x")
    assert slack_app.main(["set-tokens"]) == 1 and "NEW_SLACK_BOT_TOKEN" in capsys.readouterr().err


def test_export_saves_private_backup_artifacts(sandbox, monkeypatch):
    calls = []
    manifest = {**MANIFEST, "features": {"agent_view": {}}}
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "apps.manifest.export": {"ok": True, "manifest": manifest},
        "apps.manifest.validate": {"ok": True},
        "auth.test": {"ok": True, "user_id": "U0BOT00001"},
        "users.info": {"ok": True, "user": {}},
    }))
    assert slack_app.main(["export"]) == 0
    backup = sandbox / "archive/slack-app"
    assert json.loads((backup / "manifest.latest.json").read_text()) == manifest
    export, = backup.glob("manifest-*.json")
    assert json.loads(export.read_text()) == manifest
    for item in backup.iterdir():
        assert stat.S_IMODE(item.stat().st_mode) & 0o077 == 0, item.name
    meta = json.loads((backup / "slack-app-meta.json").read_text())
    assert "xox" not in json.dumps(meta) and "xapp" not in json.dumps(meta)


@pytest.mark.parametrize("command", ["create", "update"])
@pytest.mark.parametrize("has_backup", [False, True])
def test_manifest_default_prefers_backup_then_example(sandbox, monkeypatch, command, has_backup):
    archived = sandbox / "archive/slack-app/manifest.latest.json"
    if not has_backup:
        archived.unlink()
    example = ROOT / "docs/slack-app-manifest.example.json"
    expected = json.loads((archived if has_backup else example).read_text(encoding="utf-8"))
    calls = []
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "apps.manifest.validate": {"ok": True},
        "apps.manifest.create": {"ok": True, "app_id": "A0NEW"},
    }))
    args = [command, "--dry-run"] if command == "update" else [command]
    assert slack_app.main(args) == 0
    assert calls[0][0] == "apps.manifest.validate"
    assert json.loads(calls[0][2]["manifest"]) == expected


class FakeDownload:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def file_info(size=120, url="https://files.slack.com/files-pri/T-F/snippet.txt"):
    return {"ok": True, "file": {"size": size, "url_private_download": url}}


def test_fetch_token_saves_a_private_file_and_never_prints_the_token(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(slack_app, "api", fake_api([], {"files.info": file_info()}))
    monkeypatch.setattr(slack_app.urllib.request, "urlopen", lambda request, timeout=30: FakeDownload(b"xoxe.xoxp-1-secret\n"))
    out = sandbox / "private/cfg.txt"
    assert slack_app.main(["fetch-token", "--file-id", "F0SNIPPET1", "--out", str(out)]) == 0
    assert out.read_text() == "xoxe.xoxp-1-secret\n" and stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    assert "secret" not in capsys.readouterr().out


@pytest.mark.parametrize("info, body, fragment", [
    (file_info(size=9999), b"xoxe.x", "too large"),
    (file_info(url="https://evil.example/f"), b"xoxe.x", "downloadable URL"),
    (file_info(), b"just some text", "configuration token"),
    (file_info(), b"xoxe.has space inside", "configuration token"),
    ({"ok": False, "error": "file_not_found"}, b"", "file_not_found"),
])
def test_fetch_token_refuses_anything_that_is_not_a_small_config_token(sandbox, monkeypatch, capsys, info, body, fragment):
    monkeypatch.setattr(slack_app, "api", fake_api([], {"files.info": info}))
    monkeypatch.setattr(slack_app.urllib.request, "urlopen", lambda request, timeout=30: FakeDownload(body))
    out = sandbox / "private/cfg.txt"
    assert slack_app.main(["fetch-token", "--file-id", "F0SNIPPET1", "--out", str(out)]) == 1
    assert fragment in capsys.readouterr().err and not out.exists()


def test_update_dry_run_validates_but_applies_nothing(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {"apps.manifest.validate": {"ok": True}}))
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    manifest = sandbox / "archive/slack-app/manifest.latest.json"
    assert slack_app.main(["update", "--manifest", str(manifest), "--dry-run"]) == 0
    assert [c[0] for c in calls] == ["apps.manifest.validate"] and "Dry run" in capsys.readouterr().out


def test_update_applies_to_the_saved_app_and_can_delete_the_token_file(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {
        "apps.manifest.validate": {"ok": True},
        "apps.manifest.update": {"ok": True, "permissions_updated": True}}))
    token_file = sandbox / "cfg.txt"
    token_file.write_text("xoxe.xoxp-test\n")
    manifest = sandbox / "archive/slack-app/manifest.latest.json"
    assert slack_app.main(["update", "--manifest", str(manifest), "--token-file", str(token_file), "--delete-token-file"]) == 0
    assert [c[0] for c in calls] == ["apps.manifest.validate", "apps.manifest.update"]
    assert all(c[2]["app_id"] == "A0OLD" for c in calls)  # app id comes from slack-app-meta.json
    out = capsys.readouterr().out
    assert "re-approve" in out and "Deleted the token file" in out and not token_file.exists()


def test_update_refuses_a_rejected_manifest_without_applying(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(slack_app, "api", fake_api(calls, {"apps.manifest.validate": {"ok": False, "errors": [{"message": "bad event"}]}}))
    monkeypatch.setenv("SLACK_CONFIG_TOKEN", "xoxe.xoxp-test")
    assert slack_app.main(["update", "--manifest", str(sandbox / "archive/slack-app/manifest.latest.json")]) == 1
    assert "bad event" in capsys.readouterr().err and [c[0] for c in calls] == ["apps.manifest.validate"]
