# Friday operator runbook

Run terminal commands as the service user from the Friday checkout.

## Service and session

| Task | systemd user service | Friday CLI |
| --- | --- | --- |
| Start | `systemctl --user start friday.service` | `bin/fridayctl start` |
| Stop | `systemctl --user stop friday.service` | `bin/fridayctl stop` |
| Restart | `systemctl --user restart friday.service` | `bin/fridayctl restart` |
| Status | `systemctl --user status friday.service` | `bin/fridayctl status` |

`systemctl --user restart friday.service` restarts the whole service. `bin/fridayctl restart` restarts the interactive Claude session through the running supervisor. Both use `--continue` when the supervisor finds a recent conversation. Run `bin/fridayctl restart --fresh` or send `!new` in Slack to start a fresh conversation. `!stop` sends Escape to interrupt the session.

- `logs/fridayd.log` records supervisor starts, restarts, and startup dialogs. Read its tail with `bin/fridayctl logs -n 50`.
- `logs/slack.log` records Slack bridge startup and delivery errors.
- `journalctl --user -u friday.service -n 100` shows service diagnostics. `bin/fridayctl screen` requests the current terminal snapshot from the supervisor, which also saves it to `runtime/screen.txt`.
- `data/state/job_runs/<job-id>/` holds one-shot Claude results and locally archived script results.

### Uninstall

Run `./install.sh --uninstall` to stop and disable Friday, remove its systemd user unit, and reload the user service manager. The checkout, credentials, and data stay in place. Use `./install.sh --uninstall --dry-run` to preview the commands.

## Model and reasoning effort

Edit the `model` and `effort` keys in `config/runtime.json` and run `bin/fridayctl restart`. Defaults are `claude-sonnet-5-5` and `high`. In Slack, use `!model <Claude-model-id>` or `!reasoning <level>`. Both commands save changes and request a session restart when needed. Call them without arguments to show the setting, or with `reset` to restore its default. Scheduled one-shot jobs use `claude-sonnet-5-5` with `high` effort.

## Schedules

Add an entry under `jobs` in `config/schedule.yaml` with a unique `id`, either a five-field `cron` string or `interval_minutes`, and a `run` type with its action field.

| `run` | Action field |
| --- | --- |
| `script` | `script` relative to `scripts/` |
| `claude` | `prompt` for an isolated one-shot Claude run. Set the narrow `allowed_tools` the job needs. |
| `session` | `prompt` for the live Claude session |
| `tui` | `text` to type into the live terminal |

Set `enabled: false` to disable a job. Jobs inherit the file's `timezone`, set to `UTC` in the example. If omitted, the scheduler uses `Asia/Kolkata`. Set `timezone` on a job to override it. Set `deliver` to `dm`, `home`, a Slack channel ID, or `local`, and use `failure_deliver` to route runner alerts. For session jobs, Claude uses `list_schedules` to look up the delivery target and handles delivery. The scheduler hot-reloads valid edits and keeps the last valid schedule if an edit fails validation. Use `!cron` to ask Friday to list the loaded jobs or use the `reload_schedules` scheduler tool to apply edits immediately. Missed runs are skipped. Configure periodic session compaction with a `compact_at` list of `HH:MM` times and an IANA timezone in `tz` in `config/runtime.json`.

## Token rotation

1. For Slack, edit `config/slack.env` privately and replace the rotated `SLACK_BOT_TOKEN` or `SLACK_APP_TOKEN`. Keep `SLACK_ALLOWED_USERS` and `SLACK_HOME_CHANNEL` set.
2. For Telegram, get a replacement bot token from `@BotFather` and privately replace `TELEGRAM_BOT_TOKEN` in `config/telegram.env`. Keep `TELEGRAM_ALLOWED_USERS` set to the owner's numeric ID.
3. For Claude, replace `CLAUDE_CODE_OAUTH_TOKEN` in `config/claude.env`. The supervisor loads it for the live session. The scheduler also reads the file if its token environment variable is empty.
4. Keep credential files owned by the service user with mode `0600`. Restart with `systemctl --user restart friday.service`, then check service status and send `!status` in each configured channel. Keep token values out of chat, shell history, and logs.

## First-run dialogs and troubleshooting

The interactive profile lives under `runtime/claude/`. On startup the supervisor recognizes Claude's theme picker, security notes, workspace trust, development channel warning, and consent for the two configured MCP servers when shown. Tool permission dialogs wait for the owner. The one-shot scheduler profile under `runtime/scheduler-claude/` records onboarding and trust for this workspace before each Claude job so the project rules and hooks can load.

| Symptom | Checks |
| --- | --- |
| Claude reports that channels are unavailable | Use `bin/fridayctl screen` and `logs/fridayd.log` to check whether the interactive profile finished onboarding and the channel dialogs were accepted. |
| Slack gets no replies | Check `logs/slack.log` for connection or posting errors, and `bin/fridayctl status` for the session PID and restart status. Confirm the sender matches `SLACK_ALLOWED_USERS`. Try `!status` and inspect the owner DM for a pending approval. In a channel, confirm the app is a member. |
| A one-shot job says the workspace has not been trusted | Check the job archive and verify that `runtime/scheduler-claude/.claude.json` is valid JSON with onboarding complete and the workspace's trust flag set. An unreadable or invalid profile prevents the runner from starting the job. |

## Slack app administration

The example manifest registers `/friday` and includes the `reactions:write` scope for the 👀 acknowledgment on messages forwarded to Claude. Use the `!name` message form for any command. [Slack command reference](COMMANDS.md)

Regenerate the reference with `.venv/bin/python tools/gen_command_table.py --write`. To use a fresh JSON manifest export for registration status, pass `--manifest <path>`.

## The guard

The `guard` section of `.claude/settings.json` contains the `enabled` flag, permission rules (`allow`, `ask`, `deny`) and the hook configured for `PreToolUse`. The guard is **off by default**. Claude launches with `--dangerously-skip-permissions` and relies on the hard stops and authority rules in `CLAUDE.md`.

| Guard | Launch | Behaviour |
| --- | --- | --- |
| off (default) | `--dangerously-skip-permissions` | No approval prompts or guard hook. |
| on | `--permission-mode default` with a JSON `--settings` overlay | The `ask` rules prompt the owner in Slack. The hook blocks selected actions involving secrets, backup changes, and Slack destinations. It also enforces the `!pause` freeze for covered tools. |

Use `!approvals on` or `!approvals off` to change `guard.enabled` in `.claude/settings.json` and restart Claude. `!autoapprove` accepts the same arguments. `!yolo on` turns the guard off and `!yolo off` turns it on. You can also edit the flag by hand and run `!restart`. Use `!approvals status` to read the saved setting and `!status` to see the setting used by the running session.
