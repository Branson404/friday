# Friday

An always-on Claude Code session you talk to in Slack.

## What it is

Friday keeps one interactive Claude Code session running on a Linux host. DM it from Slack to check on work, continue a conversation, or ask it to use the tools on that host. The supervisor keeps the session available between messages, and the scheduler can run recurring work while you are away.

## Features

- Slack DMs, mentions, thread replies, and commands over Socket Mode.
- A PTY supervisor and a local control CLI for checking, interrupting, and restarting the session.
- Scheduled scripts, isolated Claude runs, and prompts to the live session, with configurable Slack delivery.
- SQLite memory for decisions and preferences, cookies for task checkpoints, and a read-only conversation archive.
- An optional permission guard with approval requests delivered to the owner in Slack.
- A [command reference](docs/COMMANDS.md) covering 75 local and prompt commands. Use `!help` to find a command or `!name` in threads where Slack slash commands are unavailable.

## How it works

```text
Slack <--> Slack MCP bridge <--> Claude Code <--> PTY supervisor
                                     ^
                                     |
                                Scheduler MCP
```

The [systemd user unit](systemd/friday.service) runs [the supervisor](bin/fridayd.py), which starts Claude Code with the Slack bridge and scheduler as MCP servers. The bridge verifies the sender against the configured owner ID, handles local commands, and forwards other requests to Claude. Claude sends replies through the Slack MCP server. The scheduler runs jobs and routes their output according to the schedule.

## Quickstart

### Prerequisites

- A Linux host with systemd user services and Python 3.12 or newer.
- Claude Code installed as `claude` on the service user's path, plus a Claude Code OAuth token for the service.
- A Slack workspace where you can create and install apps.

### Clone and install

The supplied service unit expects the checkout at `~/friday`.

```bash
git clone https://github.com/branson404/friday.git "$HOME/friday"
cd "$HOME/friday"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Create the Slack app

In Slack's app management UI, create an app **From a manifest** and paste the [example manifest](docs/slack-app-manifest.example.json). To create it from the terminal, get a Slack app configuration token for your workspace and enter it at the hidden prompt.

```bash
read -rs SLACK_CONFIG_TOKEN
export SLACK_CONFIG_TOKEN
python tools/slack_app.py create --manifest docs/slack-app-manifest.example.json
unset SLACK_CONFIG_TOKEN
```

Install the app and copy its **Bot User OAuth Token** (`xoxb-…`). In **Basic Information → App-Level Tokens**, generate an app-level token (`xapp-…`) with `connections:write` for Socket Mode. See the [Slack app guide](docs/SLACK-APP.md) for installation and maintenance details.

### Set credentials

Copy the [Slack example](docs/env-examples/slack.env.example) and [Claude example](docs/env-examples/claude.env.example), then set the file permissions before filling them in.

```bash
cp docs/env-examples/slack.env.example config/slack.env
cp docs/env-examples/claude.env.example config/claude.env
chmod 600 config/slack.env config/claude.env
```

In `config/slack.env`, set `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, and `SLACK_ALLOWED_USERS` (your Slack member ID). Set `SLACK_OWNER_DM` to the ID of the bot's direct conversation with you and `SLACK_HOME_CHANNEL` to your preferred delivery channel ID. Both can use the DM ID. The `set-tokens` procedure in the Slack app guide can resolve the DM and populate these settings.

In `config/claude.env`, set `CLAUDE_CODE_OAUTH_TOKEN`. Use the same Linux user to own both files and run the service.

### Start Friday

From the checkout, install and start the user service.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/friday.service ~/.config/systemd/user/friday.service
systemctl --user enable --now friday.service
```

Open the Friday app in Slack and send a DM from the configured owner account. Try asking for a short reply. For a connection check, send `!status`.

## Safety model

- **Guard off by default.** Friday launches Claude Code with `--dangerously-skip-permissions`. In this mode the session has no approval prompts or guard hook. The model is expected to follow the hard stops and authority rules in the [operating manual](CLAUDE.md).
- **Guard on.** Use `/approvals on` to enable the `guard` section of `.claude/settings.json` and restart the Claude session. Its permission rules send approval requests to the owner, and [the guard hook](hooks/pretool_guard.py) blocks selected actions. Use `/approvals status` to check or `/approvals off` to restore the default mode.
- **Freeze.** `/pause` creates `data/state/freeze` and `/pause off` clears it. With the guard enabled, the hook enforces read-only behavior for covered tools while allowing Slack replies to approved destinations. With the guard off, the freeze relies on the session following its instructions.
- **Redaction.** The Slack bridge and scheduler redact recognized credentials from message text and job output. Treat redaction as best effort and keep secrets out of prompts and files Friday can access.

The guard is not a sandbox. It cannot constrain every action available to the service account, secure a compromised owner account, or guarantee that a model follows instructions. Run Friday on a dedicated machine or under a dedicated Linux user with access limited to the work you want Friday to handle.

## Configuration

- **Runtime.** Create `config/runtime.json` to override the launcher defaults of `claude-sonnet-5-5` and `high` with the `model` and `effort` keys. Restart the session with `bin/fridayctl restart`, or set them from Slack using `/model` and `/reasoning`.
- **Schedules.** The scheduler reads `config/schedule.yaml`. Review each job's action, timing, and delivery target before enabling it. The [runbook](docs/RUNBOOK.md#schedules) describes supported job types and settings.
- **Memory.** [`scripts/memory.py`](scripts/memory.py) manages `data/friday.db`. Use `scripts/memory.py recall` to inspect active memory. [`scripts/cookie.py`](scripts/cookie.py) saves task checkpoints, and [`scripts/history.py`](scripts/history.py) reads `data/history.db` when an archive is present.

## Extending

Add prompt commands in [`.claude/commands/`](.claude/commands/) and register them in [`config/commands.json`](config/commands.json). Add reusable procedures in [`.claude/skills/`](.claude/skills/). Restart the Claude session with `bin/fridayctl restart` to pick up changes.

Regenerate the [command reference](docs/COMMANDS.md) from the registry when commands change.

```bash
python tools/gen_command_table.py --write
```

## Operations

Use `systemctl --user status friday.service` for the service or `bin/fridayctl status` for the Claude session. The [operator runbook](docs/RUNBOOK.md) covers logs, restarts, token rotation, and troubleshooting.

## Development

In the project virtual environment, install the development dependencies and run the offline tests.

```bash
pip install -r requirements-dev.txt
python -m pytest -q -p no:cacheprovider tests
```

The test configuration defaults `FRIDAY_OFFLINE` to `1`.

## Limitations

Friday is alpha and is designed for one owner, identified by `SLACK_ALLOWED_USERS`. It depends on a working Claude Code CLI and Slack app. Users are responsible for following Anthropic's and Slack's terms. Friday has no affiliation with Anthropic or Slack.

## Contributing

See the [contributing guide](CONTRIBUTING.md) for development setup and pull request expectations.

## Security

See the [security policy](SECURITY.md) to report a vulnerability privately.

## License

Friday is available under the [MIT License](LICENSE).
