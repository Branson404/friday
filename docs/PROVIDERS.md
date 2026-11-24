# Friday providers

Friday starts with Claude Code by default. To use Codex, install the Codex CLI on the Friday service user’s `PATH` and run `codex login` as that user with an OpenAI account that has ChatGPT access to Codex. Friday checks that the CLI is executable and that `~/.codex/auth.json` exists for the service user.

## Switch providers

Send `/provider codex` in the owner chat. Send `/provider claude` to switch back, or `/provider status` to see the saved selection. In Slack, use `/friday provider codex` or `!provider codex` if a dedicated `/provider` slash command has not been registered. Telegram accepts `/provider codex` and `!provider codex`.

Friday saves changes and restarts the session. To switch from the server, edit `config/runtime.json` and run `bin/fridayctl restart`. Check the running provider, model, and effort with `bin/fridayctl status`. If the provider fails to start, `bin/fridayctl logs` shows the preflight error.

## Choose a model and effort

Use `/models` for the configured provider’s choices, `/model <name>` to choose a model, and `/reasoning <level>` to choose an effort. With no arguments, `/model` and `/reasoning` show the saved values. If Codex rejects a new model because of the saved effort, send `/reasoning default` before changing models.

```json
{
  "provider": "codex",
  "model": "claude-sonnet-5-5",
  "effort": "high",
  "codex": {
    "model": "default",
    "effort": "default"
  }
}
```

The top-level `model` and `effort` apply to Claude Code. `/model default` and `/reasoning default` restore Friday’s Claude defaults when Claude is selected. Under `codex`, the value `default` omits the corresponding CLI option, so Codex chooses the model or effort.

Friday reads the local `~/.codex/models_cache.json` to list visible Codex models and check which efforts they support. When the cache is unavailable, you can still enter a model slug and effort manually. A scheduled job with `run: claude` uses the selected provider. With Codex, its optional `model` and `effort` keys override the saved Codex settings, and `default` has the same meaning.

## Codex bridge and limits

Codex has no push-message channel. Friday’s bridge starts the configured Slack, Telegram, and scheduler MCP servers, queues their notifications in arrival order, and runs one Codex turn at a time. The first turn includes `CLAUDE.md`. The bridge saves the session ID in `runtime/codex-session` and resumes that one persistent conversation across turns and ordinary restarts. `bin/fridayctl restart --fresh` starts a new conversation.

The bridge sends the final answer to the originating Slack channel or thread or to the owner’s Telegram chat. Prompts from the scheduler’s `run: session` jobs send replies to the owner chat of the first configured messaging channel. For those jobs, an answer of exactly `[SILENT]` suppresses the reply.

With the guard on, interactive Codex turns use the `workspace-write` sandbox. With the guard off, they bypass the sandbox and approvals. Codex has no Friday approval buttons, Claude `PreToolUse` guard hook, or live interrupt. The Hard stops in `CLAUDE.md` are instructions only. Scheduled `run: claude` jobs under Codex use `read-only`, or `workspace-write` when `allowed_tools` includes `Edit` or `Write`. Scheduled jobs always use a sandbox.
