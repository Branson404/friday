# Friday

An always-on Claude Code or Codex session you talk to in Slack or Telegram.

> **Permission required.** The code is public to read, but using it requires the author's permission. See [License](#license).

## What it is

Friday keeps one interactive session running on a Linux host. DM it from Slack or Telegram to check on work, continue a conversation, or ask it to use the tools on that host. The supervisor keeps the session available between messages, and the scheduler can run recurring work while you are away.

## Features

- Guided setup for Claude Code or Codex, messaging channels, and the systemd user service.
- Slack DMs, mentions, thread replies, and commands over Socket Mode.
- Telegram private chats and commands through the Bot API.
- A local control CLI for checking and restarting either provider and interrupting Claude Code sessions.
- Scheduled scripts, isolated provider runs, and prompts to the live session, with configurable Slack and Telegram delivery.
- SQLite memory for decisions and preferences, cookies for task checkpoints, and a read-only conversation archive.
- An optional permission guard for Claude Code with approval requests delivered to the owner in Slack or Telegram.
- A [command reference](docs/COMMANDS.md) covering 75 local and prompt commands. Use `!help` to find a command or `!name` in threads where Slack slash commands are unavailable.

## How it works

```text
Slack or Telegram <--> Channel MCP servers <--> Claude Code or Codex
                                                        ^
                                                        |
                                                   Scheduler MCP
```

The systemd user unit runs the supervisor, which starts the selected provider with the configured channel and scheduler MCP servers. Each channel verifies the sender against the configured owner ID and handles local commands. Claude Code replies through the channel MCP server, while the Codex bridge delivers the final response from each turn. The scheduler runs jobs and routes their output according to the schedule. [User unit](systemd/friday.service) · [Supervisor](bin/fridayd.py)

## Quickstart

```bash
./install.sh
```

Run this from the cloned checkout on a Linux host with systemd user services and Python 3.12 or newer. Put the selected provider's CLI on the service user's `PATH`.

Choose Claude Code (the default) and generate an OAuth token with `claude setup-token`, or run `codex login` as the service user before choosing Codex. Use `--provider codex` to select it directly, or set `FRIDAY_INSTALL_PROVIDER=codex` for non-interactive installation. The installer sets up at least one messaging channel and starts the user service. Send the bot a DM and try `!status` when setup completes.

Use `./install.sh --channels slack,telegram` to set up both channels, `--dry-run` to preview the actions, or `-h` to list the environment variables for `--non-interactive` setup. Use `--reconfigure` to replace saved credentials. If Friday is already running, restart the service with `systemctl --user restart friday.service` after changing its configuration.

### Manual install

The steps below set up Slack. For a Telegram-only install, skip the Slack app and credential steps, set the Claude credential, and configure Telegram before starting Friday. [Telegram setup](docs/CHANNELS.md#set-up-telegram)

#### Prerequisites

- A Linux host with systemd user services and Python 3.12 or newer.
- Claude Code installed as `claude` on the systemd user manager's `PATH`, plus a Claude Code OAuth token for the service.
- For Slack, a workspace where you can create and install apps.

#### Clone and install

The supplied service unit expects the checkout at `~/friday`.

```bash
git clone https://github.com/branson404/friday.git "$HOME/friday"
cd "$HOME/friday"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

#### Create the Slack app

In Slack's app management UI, create an app **From a manifest** and paste the [example manifest](docs/slack-app-manifest.example.json). To create it from the terminal, get a Slack app configuration token for your workspace and enter it at the hidden prompt.

```bash
read -rs SLACK_CONFIG_TOKEN
export SLACK_CONFIG_TOKEN
python tools/slack_app.py create --manifest docs/slack-app-manifest.example.json
unset SLACK_CONFIG_TOKEN
```

Install the app and copy its **Bot User OAuth Token** (`xoxb-…`). In **Basic Information → App-Level Tokens**, generate an app-level token (`xapp-…`) with `connections:write` for Socket Mode. See the [Slack app guide](docs/SLACK-APP.md) for installation and maintenance details.

#### Set credentials

Copy the [Slack example](docs/env-examples/slack.env.example) and [Claude example](docs/env-examples/claude.env.example), then set the file permissions before filling them in.

```bash
cp docs/env-examples/slack.env.example config/slack.env
cp docs/env-examples/claude.env.example config/claude.env
chmod 600 config/slack.env config/claude.env
```

In `config/slack.env`, set `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, and `SLACK_ALLOWED_USERS` (your Slack member ID). Set `SLACK_OWNER_DM` to the ID of the bot's direct conversation with you and `SLACK_HOME_CHANNEL` to your preferred delivery channel ID. Both can use the DM ID. The `set-tokens` procedure in the Slack app guide can resolve the DM and populate these settings.

In `config/claude.env`, set `CLAUDE_CODE_OAUTH_TOKEN`. Use the same Linux user to own both files and run the service.

#### Start Friday

From the checkout, install and start the user service.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/friday.service ~/.config/systemd/user/friday.service
systemctl --user daemon-reload
systemctl --user enable --now friday.service
```

Open the Friday app in Slack and send a DM from the configured owner account. Try asking for a short reply. For a connection check, send `!status`.

## Channels

Configure at least one channel. Both can run together.

- **Slack** uses a Slack app with Socket Mode. [Slack app setup](docs/SLACK-APP.md)
- **Telegram** uses a bot created through `@BotFather` and your numeric private chat ID. [Telegram setup and channel configuration](docs/CHANNELS.md)

## Providers

In the owner chat, use `/provider codex` or `/provider claude` to switch. `/models` lists the selected provider's choices, `/model <name>` selects a model, and `/reasoning <level>` sets the effort. These commands also accept `!` in place of `/` in Slack.

To configure the provider on the host, edit `config/runtime.json` and run `bin/fridayctl restart`.

```json
{
  "provider": "codex",
  "model": "claude-sonnet-5-5",
  "effort": "high",
  "codex": {"model": "default", "effort": "default"}
}
```

The top-level `model` and `effort` apply to Claude Code. The `codex` settings use `default` to defer to the Codex CLI. Codex processes turns one at a time and lacks Friday's approval buttons, Claude guard hook, and live interrupt. [Provider guide](docs/PROVIDERS.md)

## Safety model

- **Guard off by default.** Friday launches Claude Code with `--dangerously-skip-permissions`. In this mode the session has no approval prompts or guard hook. The model is expected to follow the hard stops and authority rules in the [operating manual](CLAUDE.md).
- **Guard on.** Use `/approvals on` to enable the `guard` section of `.claude/settings.json` and restart the Claude session. Its permission rules send approval requests to the owner, and [the guard hook](hooks/pretool_guard.py) blocks selected actions. Use `/approvals status` to check or `/approvals off` to restore the default mode.
- **Freeze.** `/pause` creates `data/state/freeze` and `/pause off` clears it. With the guard enabled, the hook enforces read-only behavior for covered tools while allowing Slack replies to approved destinations. With the guard off, the freeze relies on the session following its instructions.
- **Redaction.** The Slack bridge and scheduler redact recognized credentials from message text and job output. Treat redaction as best effort and keep secrets out of prompts and files Friday can access.

The guard is not a sandbox. It cannot constrain every action available to the service account, secure a compromised owner account, or guarantee that a model follows instructions. Run Friday on a dedicated machine or under a dedicated Linux user with access limited to the work you want Friday to handle.

## Configuration

- **Runtime.** Use `config/runtime.json` to configure the provider, model, and effort. [Provider settings](#providers)
- **Schedules.** The scheduler reads `config/schedule.yaml`. Review each job's action, timing, and delivery target before enabling it. The [runbook](docs/RUNBOOK.md#schedules) describes supported job types and settings.
- **Memory.** [`scripts/memory.py`](scripts/memory.py) manages `data/friday.db`. Use `scripts/memory.py recall` to inspect active memory. [`scripts/cookie.py`](scripts/cookie.py) saves task checkpoints, and [`scripts/history.py`](scripts/history.py) reads `data/history.db` when an archive is present.

## Extending

Add prompt commands in [`.claude/commands/`](.claude/commands/) and register them in [`config/commands.json`](config/commands.json). Add reusable procedures in [`.claude/skills/`](.claude/skills/). Restart the Claude session with `bin/fridayctl restart` to pick up changes.

Regenerate the [command reference](docs/COMMANDS.md) from the registry when commands change.

```bash
python tools/gen_command_table.py --write
```

## Operations

Use `systemctl --user status friday.service` for the service or `bin/fridayctl status` for the session. The operator runbook covers logs, restarts, token rotation, and troubleshooting. [Operator runbook](docs/RUNBOOK.md)

## Development

In the project virtual environment, install the development dependencies and run the offline tests.

```bash
pip install -r requirements-dev.txt
python -m pytest -q -p no:cacheprovider tests
```

The test configuration defaults `FRIDAY_OFFLINE` to `1`.

## Limitations

Friday is alpha and is designed for one owner per configured channel, identified by `SLACK_ALLOWED_USERS` or `TELEGRAM_ALLOWED_USERS`. It depends on a working CLI for the selected provider and at least one configured channel. Users are responsible for following the terms of their AI and messaging providers. Friday has no affiliation with Anthropic, OpenAI, Slack, or Telegram.

## Contributing

See the [contributing guide](CONTRIBUTING.md) for development setup and pull request expectations.

## Security

See the [security policy](SECURITY.md) to report a vulnerability privately.

## License

Friday is source-available, not open source. You may read the code, but using it requires the author's written permission. See [LICENSE](LICENSE) for the terms and how to ask.
