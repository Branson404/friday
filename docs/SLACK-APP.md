# Friday Slack app

Create a Slack app from the [example manifest](slack-app-manifest.example.json). For an existing app, you can also keep a private backup in `archive/slack-app/`.

| File | What it is |
| --- | --- |
| `manifest.latest.json` | The latest manifest exported from the installed app. |
| `manifest-<UTC stamp>.json` | The same export, timestamped (older ones are kept). |
| `slack-app-meta.json` | Non-secret identifiers: app id, workspace, bot user id, owner id, home channel, owner DM. No tokens. |
| `credentials-<app id>.json` | Written by `create`: the new app's client secret and signing secret. |

## Export an existing app

With `config/slack.env` in place, set `FRIDAY_SLACK_APP_ID` to the installed app's ID and use a configuration token for its workspace. The export stores the manifest and app identifiers locally.

```bash
read -rs SLACK_CONFIG_TOKEN && export SLACK_CONFIG_TOKEN
cd ~/friday && .venv/bin/python tools/slack_app.py export --app-id "$FRIDAY_SLACK_APP_ID"
```

## Create or recreate the app

1. With a workspace configuration token in `SLACK_CONFIG_TOKEN`, run `.venv/bin/python tools/slack_app.py create --manifest docs/slack-app-manifest.example.json` from `~/friday`. The tool validates the example manifest and prints the new app ID and install URL. You can also paste the example manifest into Slack's app creation UI.
2. Open the install URL and click **Allow**. Copy the **Bot User OAuth Token** (`xoxb-...`).
3. In api.slack.com/apps -> the new app -> **Basic Information** -> **App-Level Tokens** -> **Generate** with the scope `connections:write`. Copy the `xapp-...` token.
4. Put them into the tool through the environment (never on the command line) and apply:

```bash
read -rs NEW_SLACK_BOT_TOKEN && export NEW_SLACK_BOT_TOKEN
read -rs NEW_SLACK_APP_TOKEN && export NEW_SLACK_APP_TOKEN
.venv/bin/python tools/slack_app.py set-tokens          # verifies both with Slack, resolves the owner DM, rewrites config/slack.env
systemctl --user restart friday.service
.venv/bin/python tools/slack_app.py verify              # bot token, bot name, owner, DM, Socket Mode
```

For a first setup or a different owner ID, pass `--owner` with the owner's Slack member ID or set `NEW_SLACK_OWNER_ID`. Otherwise `set-tokens` uses `SLACK_ALLOWED_USERS` from `config/slack.env`. It sets the home channel to the owner DM unless you preserve an existing home channel with `--keep-home`. If `archive/slack-app/manifest.latest.json` exists, `verify` also checks the bot's granted scopes against that manifest.

## Change the live app's manifest

Set `FRIDAY_SLACK_APP_ID` to the app ID and `FRIDAY_SLACK_MANIFEST` to the path of the manifest you want to apply.

```bash
.venv/bin/python tools/slack_app.py update --app-id "$FRIDAY_SLACK_APP_ID" --manifest "$FRIDAY_SLACK_MANIFEST" --dry-run
.venv/bin/python tools/slack_app.py update --app-id "$FRIDAY_SLACK_APP_ID" --manifest "$FRIDAY_SLACK_MANIFEST"
```

`update` validates the manifest for the specified app and applies it unless you pass `--dry-run`. If Slack reports `permissions_updated=True`, the owner must re-approve (reinstall) in the workspace. You can run `export` afterwards to refresh a backup.

## Get a configuration token without pasting it in chat

Put the `xoxe...` token in a Slack snippet in the owner DM. Set `FRIDAY_SLACK_FILE_ID` to the snippet's file ID and use a fresh output path. Set `FRIDAY_SLACK_APP_ID` and `FRIDAY_SLACK_MANIFEST` as in the manifest update procedure above.

```bash
.venv/bin/python tools/slack_app.py fetch-token --file-id "$FRIDAY_SLACK_FILE_ID" --out runtime/tmp/cfg.txt
.venv/bin/python tools/slack_app.py update --app-id "$FRIDAY_SLACK_APP_ID" --manifest "$FRIDAY_SLACK_MANIFEST" --token-file runtime/tmp/cfg.txt --delete-token-file
```

`fetch-token` needs the bot's `files:read` scope. It checks that Slack reports a file size of at most 4096 bytes, that the download URL starts with `https://files.slack.com/`, and that the token starts with `xoxe` and contains no whitespace. It creates the file with mode `0600` and never prints the token. Delete the snippet in Slack afterwards.

## After reinstalling the app

Copy the **Bot User OAuth Token** from OAuth & Permissions. Run `set-tokens` with both tokens, then restart Friday and run `verify` as shown above. Generate a new app-level token if Slack rejects the existing one.

## Notes

Send `!name` or `/friday name` as a regular Slack message in a thread.
