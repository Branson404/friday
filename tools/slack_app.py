#!/usr/bin/env python3
"""Back up, recreate and re-wire the Friday Slack app.

Subcommands (no token is ever taken from argv or printed):
  export      Save the live manifest + non-secret identifiers to archive/slack-app/.
              Needs an app configuration token (api.slack.com/apps -> "Your App Configuration Tokens").
  create      Validate a manifest and create a NEW Slack app.
              Needs a configuration token. Prints the app id and the install URL.
  fetch-token Download a Slack snippet holding a configuration token (files:read via the bot's own
              credentials) into a private 0600 file. Never prints the content.
  update      Validate and apply a manifest to the EXISTING app (apps.manifest.update). Needs a
              configuration token. --dry-run only validates; --delete-token-file removes the token file after.
  set-tokens  After install: read NEW_SLACK_BOT_TOKEN and NEW_SLACK_APP_TOKEN from the environment,
              verify them with Slack, resolve the owner's DM, and rewrite config/slack.env atomically.
  verify      Check the tokens in config/slack.env against Slack (identity, scopes, Socket Mode, bot name).

The configuration token comes from the SLACK_CONFIG_TOKEN environment variable or --token-file PATH.
For create and update, --manifest defaults to archive/slack-app/manifest.latest.json when present
and docs/slack-app-manifest.example.json otherwise.
See docs/SLACK-APP.md for the full runbook.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / "archive/slack-app"
ENV_PATH = ROOT / "config/slack.env"
API = "https://slack.com/api/"
MANIFEST_HELP = (
    "manifest JSON (default: archive/slack-app/manifest.latest.json when present, "
    "otherwise docs/slack-app-manifest.example.json)"
)


class SlackError(Exception):
    pass


def api(method: str, *, token: str, config: bool = False, **params: Any) -> dict[str, Any]:
    """Call a Slack Web API method. Configuration tokens go in the form body, others in a bearer header."""
    form = {k: v for k, v in params.items() if v is not None}
    headers = {}
    if config:
        form["token"] = token
    else:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(API + method, data=urllib.parse.urlencode(form).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def config_token(token_file: str | None) -> str:
    if token_file:
        value = Path(token_file).read_text(encoding="utf-8").strip()
    else:
        value = os.environ.get("SLACK_CONFIG_TOKEN", "").strip()
    if not value.startswith("xoxe"):
        raise SlackError("Provide an app configuration token (xoxe...) via SLACK_CONFIG_TOKEN or --token-file.")
    return value


def read_env(path: Path | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (path or ENV_PATH).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.removeprefix("export ").strip()] = value.strip().strip("'\"")
    return values


def update_env(path: Path, updates: dict[str, str]) -> None:
    """Atomically set KEY=VALUE lines, keeping every other line and the file mode (0600 for a new file)."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o600
    pending = dict(updates)
    out = []
    for line in lines:
        match = re.match(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)=", line)
        if match and match.group(2) in pending:
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            out.append(f"{match.group(1)}{match.group(2)}={pending.pop(match.group(2))}{ending}")
        else:
            out.append(line)
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out.extend(f"{key}={value}\n" for key, value in pending.items())
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".slack-env-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.writelines(out)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_private_json(path: Path, content: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # O_CREAT does not tighten a file that already exists
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(content, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def cmd_export(args: argparse.Namespace) -> int:
    token = config_token(args.token_file)
    env = read_env()
    app_id = args.app_id or json.loads((BACKUP / "slack-app-meta.json").read_text())["app_id"]
    exported = api("apps.manifest.export", token=token, config=True, app_id=app_id)
    if not exported.get("ok"):
        raise SlackError(f"apps.manifest.export failed: {exported.get('error')}")
    manifest = exported["manifest"]
    validated = api("apps.manifest.validate", token=token, config=True, manifest=json.dumps(manifest))
    when = stamp()
    write_private_json(BACKUP / f"manifest-{when}.json", manifest)
    write_private_json(BACKUP / "manifest.latest.json", manifest)
    bot_token = env.get("SLACK_BOT_TOKEN", "")
    identity: dict[str, Any] = {}
    if bot_token:
        auth = api("auth.test", token=bot_token)
        if auth.get("ok"):
            user = api("users.info", token=bot_token, user=auth["user_id"]).get("user", {})
            identity = {"team_id": auth.get("team_id"), "team": auth.get("team"), "url": auth.get("url"),
                        "bot_user_id": auth.get("user_id"), "bot_id": auth.get("bot_id"),
                        "handle": user.get("name"), "real_name": user.get("real_name")}
    meta = {"saved_at": when, "app_id": app_id, "app_name": manifest["display_information"]["name"],
            "identity": identity, "owner_user_id": env.get("SLACK_ALLOWED_USERS"),
            "home_channel": env.get("SLACK_HOME_CHANNEL"), "owner_dm": env.get("SLACK_OWNER_DM"),
            "note": "No secrets here. Tokens live only in config/slack.env."}
    write_private_json(BACKUP / "slack-app-meta.json", meta)
    print(f"Saved manifest-{when}.json and manifest.latest.json in {BACKUP}")
    print(f"Creatable as a new app (validate without app_id): {validated.get('ok')}")
    return 0


def resolve_manifest(path: str | None) -> Path:
    if path is not None:
        return Path(path)
    archived = BACKUP / "manifest.latest.json"
    if archived.exists():
        return archived
    return ROOT / "docs/slack-app-manifest.example.json"


def cmd_create(args: argparse.Namespace) -> int:
    token = config_token(args.token_file)
    manifest_path = resolve_manifest(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validated = api("apps.manifest.validate", token=token, config=True, manifest=json.dumps(manifest))
    if not validated.get("ok"):
        raise SlackError("Manifest rejected: " + "; ".join(e.get("message", "?") for e in validated.get("errors", [])))
    created = api("apps.manifest.create", token=token, config=True, manifest=json.dumps(manifest))
    if not created.get("ok"):
        raise SlackError(f"apps.manifest.create failed: {created.get('error')}")
    app_id = created["app_id"]
    write_private_json(BACKUP / f"credentials-{app_id}.json", created.get("credentials", {}))
    print(f"Created app {app_id} from {manifest_path.name}")
    print(f"Install URL: {created.get('oauth_authorize_url')}")
    print("Next: click Allow; in api.slack.com/apps open the app -> Basic Information -> App-Level Tokens ->"
          " generate one with connections:write. Then run `tools/slack_app.py set-tokens` (docs/SLACK-APP.md).")
    print(f"App credentials (client secret etc.) saved privately to archive/slack-app/credentials-{app_id}.json")
    return 0


def cmd_fetch_token(args: argparse.Namespace) -> int:
    """Download a snippet holding an xoxe config token to a private file. The content is never printed."""
    bot_token = read_env().get("SLACK_BOT_TOKEN", "")
    info = api("files.info", token=bot_token, file=args.file_id)
    if not info.get("ok"):
        raise SlackError(f"files.info failed: {info.get('error')}")
    meta = info["file"]
    url = meta.get("url_private_download") or meta.get("url_private")
    if not url or not url.startswith("https://files.slack.com/"):
        raise SlackError("Slack gave no downloadable URL for that file.")
    if int(meta.get("size", 0)) > 4096:
        raise SlackError("File is too large to be a token snippet; refusing to download.")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bot_token}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        value = response.read().decode("utf-8", "replace").strip()
    if not value.startswith("xoxe") or any(c.isspace() for c in value):
        raise SlackError("The snippet does not look like an app configuration token (xoxe...); nothing saved.")
    out = Path(args.out)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(value + "\n")
    print(f"Saved a configuration token ({len(value)} chars, xoxe prefix ok) to {out} with mode 0600.")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    token = config_token(args.token_file)
    app_id = args.app_id or json.loads((BACKUP / "slack-app-meta.json").read_text())["app_id"]
    manifest = json.loads(resolve_manifest(args.manifest).read_text(encoding="utf-8"))
    validated = api("apps.manifest.validate", token=token, config=True, app_id=app_id, manifest=json.dumps(manifest))
    if not validated.get("ok"):
        problems = "; ".join(e.get("message", "?") for e in validated.get("errors", [])) or str(validated.get("error"))
        raise SlackError("Manifest rejected: " + problems)
    print(f"Manifest validates for app {app_id}.")
    if args.dry_run:
        print("Dry run: nothing applied.")
    else:
        updated = api("apps.manifest.update", token=token, config=True, app_id=app_id, manifest=json.dumps(manifest))
        if not updated.get("ok"):
            raise SlackError(f"apps.manifest.update failed: {updated.get('error')}")
        print(f"Updated app {app_id}. permissions_updated={updated.get('permissions_updated')}")
        if updated.get("permissions_updated"):
            print("Slack needs the owner to re-approve the app's permissions (reinstall prompt in the workspace).")
    if args.delete_token_file and args.token_file:
        Path(args.token_file).unlink(missing_ok=True)
        print("Deleted the token file.")
    return 0


def cmd_set_tokens(args: argparse.Namespace) -> int:
    bot_token = os.environ.get("NEW_SLACK_BOT_TOKEN", "").strip()
    app_token = os.environ.get("NEW_SLACK_APP_TOKEN", "").strip()
    owner = args.owner or os.environ.get("NEW_SLACK_OWNER_ID", "").strip() or (
        read_env().get("SLACK_ALLOWED_USERS", "") if ENV_PATH.exists() else "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise SlackError("Set NEW_SLACK_BOT_TOKEN (xoxb-...) and NEW_SLACK_APP_TOKEN (xapp-...) in the environment.")
    auth = api("auth.test", token=bot_token)
    if not auth.get("ok"):
        raise SlackError(f"Bot token rejected: {auth.get('error')}")
    socket = api("apps.connections.open", token=app_token)
    if not socket.get("ok"):
        raise SlackError(f"App-level token rejected (needs connections:write): {socket.get('error')}")
    if not re.fullmatch(r"U[A-Z0-9]{8,}", owner or ""):
        raise SlackError("Owner Slack user id missing: pass --owner U... or set NEW_SLACK_OWNER_ID.")
    opened = api("conversations.open", token=bot_token, users=owner)
    if not opened.get("ok"):
        raise SlackError(f"Could not open the owner DM: {opened.get('error')}")
    dm = opened["channel"]["id"]
    current = read_env() if ENV_PATH.exists() else {}
    home = current.get("SLACK_HOME_CHANNEL") if args.keep_home else dm
    update_env(ENV_PATH, {"SLACK_BOT_TOKEN": bot_token, "SLACK_APP_TOKEN": app_token, "SLACK_ALLOWED_USERS": owner,
                          "SLACK_HOME_CHANNEL": home or dm, "SLACK_OWNER_DM": dm})
    print(f"Updated config/slack.env for workspace {auth.get('team')} (bot user {auth.get('user_id')}, owner DM {dm}).")
    print("Now restart Friday: systemctl --user restart friday.service")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    env = read_env()
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("OK   " if good else "FAIL ") + text)

    bot_token, app_token = env.get("SLACK_BOT_TOKEN", ""), env.get("SLACK_APP_TOKEN", "")
    try:
        response = urllib.request.urlopen(urllib.request.Request(
            API + "auth.test", data=b"", headers={"Authorization": f"Bearer {bot_token}"}), timeout=20)
        auth = json.load(response)
        scopes = [s for s in (response.headers.get("x-oauth-scopes") or "").split(",") if s]
    except OSError as error:
        raise SlackError(f"Slack unreachable: {error}") from error
    line(bool(auth.get("ok")), f"bot token: {auth.get('team', '?')} / bot user {auth.get('user_id', '?')} ({auth.get('error', 'valid')})")
    if auth.get("ok"):
        manifest_path = BACKUP / "manifest.latest.json"
        if manifest_path.exists():
            wanted = set(json.loads(manifest_path.read_text())["oauth_config"]["scopes"]["bot"])
            missing = sorted(wanted - set(scopes))
            line(not missing, f"scopes: {len(scopes)} granted" + (f"; missing {missing[:6]}" if missing else ", all manifest scopes present"))
        user = api("users.info", token=bot_token, user=auth["user_id"]).get("user", {})
        line(bool(user), f"bot profile name: {user.get('real_name')!r} (handle @{user.get('name')})")
        owner = env.get("SLACK_ALLOWED_USERS", "")
        line(bool(api("users.info", token=bot_token, user=owner).get("ok")), "owner id exists in this workspace")
        dm = env.get("SLACK_OWNER_DM", "")
        info = api("conversations.info", token=bot_token, channel=dm)
        line(bool(info.get("ok")) and info.get("channel", {}).get("is_im", False), "owner DM channel is valid")
    socket = api("apps.connections.open", token=app_token)
    line(bool(socket.get("ok")), f"app-level token / Socket Mode ({socket.get('error', 'can open a connection')})")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "create"):
        p = sub.add_parser(name)
        p.add_argument("--token-file", help="file holding the app configuration token (default: $SLACK_CONFIG_TOKEN)")
        if name == "export":
            p.add_argument("--app-id")
        else:
            p.add_argument("--manifest", help=MANIFEST_HELP)
    p = sub.add_parser("fetch-token")
    p.add_argument("--file-id", required=True, help="Slack file id (F...) of the snippet holding the token")
    p.add_argument("--out", required=True, help="private file to save the token in (mode 0600)")
    p = sub.add_parser("update")
    p.add_argument("--manifest", help=MANIFEST_HELP)
    p.add_argument("--token-file", help="file holding the app configuration token (default: $SLACK_CONFIG_TOKEN)")
    p.add_argument("--app-id")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--delete-token-file", action="store_true")
    p = sub.add_parser("set-tokens")
    p.add_argument("--owner", help="owner's Slack user id (default: keep the current SLACK_ALLOWED_USERS)")
    p.add_argument("--keep-home", action="store_true", help="keep the current SLACK_HOME_CHANNEL instead of using the owner DM")
    sub.add_parser("verify")
    args = parser.parse_args(argv)
    handlers = {"export": cmd_export, "create": cmd_create, "fetch-token": cmd_fetch_token, "update": cmd_update, "set-tokens": cmd_set_tokens, "verify": cmd_verify}
    try:
        return handlers[args.command](args)
    except SlackError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
