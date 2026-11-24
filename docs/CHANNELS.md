# Messaging channels

Friday starts the scheduler and the messaging channels configured for the workspace. Slack and Telegram can run individually or together. A live launch requires at least one. Keep credential files owned by the service user with mode `600`. The supervisor filters `config/mcp.json` into `runtime/mcp.generated.json` with mode `600` and passes it to Claude Code with `--strict-mcp-config`.

| Channel | Credential file | Settings |
| --- | --- | --- |
| Slack | `config/slack.env` | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, and `SLACK_ALLOWED_USERS` with one Slack user ID. `SLACK_HOME_CHANNEL` sets the destination for `deliver: home`. `SLACK_OWNER_DM` can supply the owner DM ID. |
| Telegram | `config/telegram.env` | `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USERS` with one positive numeric Telegram user ID. |

## MCP contract

Each messaging channel uses newline-delimited JSON-RPC over stdio and advertises `claude/channel` and `claude/channel/permission`. After initialization, it sends `notifications/claude/channel` with `params.content` containing a JSON-encoded message and `params.meta` containing string routing fields. For example, Telegram sends the following parameters.

```json
{
  "content": "{\"type\":\"message\",\"chat_id\":12345,\"user\":12345,\"message_id\":52,\"text\":\"Show my schedule\"}",
  "meta": {"source": "telegram", "chat_id": "12345", "message_id": "52"}
}
```

Slack uses `meta.source = "slack"`, `channel`, and `ts`. Its message content can also include `thread_ts` and file metadata. Registered prompt commands can forward content with `type: "command"`, `name`, `args`, and `file`.

Both channels authenticate the sender against the configured owner before routing messages, commands, or approval decisions. Telegram accepts owner text and approval callbacks only from the owner's private chat. It polls the Bot API over HTTPS, persists the next update ID in `runtime/telegram.offset`, and tries to react to owner messages with 👀. It uses the shared command router for `!command` messages.

| Channel | Tools |
| --- | --- |
| Slack | `send_slack_message`, `read_slack_thread`, `add_reaction`, `upload_file`, `edit_slack_message`. Sends default to the owner DM and can specify a Slack channel and thread. |
| Telegram | `send_telegram_message` takes `text` and an optional integer `reply_to` message ID. It always sends plain text to the owner chat in chunks of up to 4096 characters. |

When Claude sends `notifications/claude/channel/permission_request`, the relay posts the request with Approve and Deny buttons. Telegram also accepts `/approve` and `/deny` for the latest pending request. With both channels enabled, the first decision wins across both. Pending approvals expire after ten minutes. The relay sends `notifications/claude/channel/permission` with `request_id` and `behavior` set to `allow` or `deny`.

Both channels use the same redactor on forwarded content, outbound text, and permission previews. It masks configured token values and recognizes common credential formats, including Telegram bot tokens.

In `config/schedule.yaml`, `deliver: telegram` sends results to the Telegram owner and `deliver: dm` uses Slack when enabled or Telegram otherwise. The same routing applies to `failure_deliver`. `deliver: home` and explicit Slack channel IDs require Slack.

## Set up Telegram

1. In Telegram, open the official `@BotFather` account and send `/newbot`. Follow the prompts to choose a name and username. Save the token in a private place.
2. Open your new bot's private chat, tap **Start**, and send `friday setup`. Before starting Friday, run the snippet below from the project directory. It prompts for the bot token without echoing it and prints the numeric sender ID from your setup message.

   ```bash
   python - <<'PY'
   from getpass import getpass
   from channels.telegram.api import TelegramAPI, TelegramError

   try:
       api = TelegramAPI(getpass("Bot token: ").strip())
       for update in api.call("getUpdates", timeout=0, allowed_updates=["message"]):
           message = update.get("message", {})
           if message.get("chat", {}).get("type") == "private" and message.get("text") == "friday setup":
               print(message["from"]["id"])
   except (TelegramError, ValueError):
       raise SystemExit("Could not read updates. Check the bot token and send the setup message again.") from None
   PY
   ```

3. Use `docs/env-examples/telegram.env.example` as a template for `config/telegram.env`. Set `TELEGRAM_BOT_TOKEN` to your bot token and `TELEGRAM_ALLOWED_USERS` to your numeric ID. Set mode `600`, restart Friday, and send a test message in the bot's private chat.

## Offline testing

With `FRIDAY_OFFLINE=1`, messaging channels use loopback test endpoints and local outboxes instead of their live services. If neither credential file is configured, the launcher enables both offline adapters. Wait for the MCP `notifications/initialized` handshake before sending test input.

| Channel | Port setting | Offline owner default | Outbox |
| --- | --- | --- | --- |
| Slack | `FRIDAY_INJECT_PORT` (8811) | `owner` | `runtime/outbox.jsonl` |
| Telegram | `FRIDAY_TELEGRAM_INJECT_PORT` (8812) | `1` | `runtime/telegram_outbox.jsonl` |

Use `POST /inject` with a JSON object such as `{"user": 1, "text": "hello"}` for Telegram or `{"user": "owner", "text": "hello"}` for Slack. Telegram also accepts a Bot API update object containing `message` or `callback_query`. Use `GET /outbox` to inspect recorded sends. Both endpoints bind to `127.0.0.1` in offline mode.

## Add another channel

- Choose a transport for Discord, Matrix, or email and authenticate the configured owner before accepting input.
- Add a stdio MCP server with the notification contract, a reply tool, and the shared redactor. Connect approval prompts to the shared verdict relay if the channel supports approvals.
- Register the server in `config/mcp.json` and its optional credentials in the launcher. Add scheduler routing if the channel should receive job output.
- Add an offline adapter and tests for owner filtering, redaction, delivery, and approval handling.
