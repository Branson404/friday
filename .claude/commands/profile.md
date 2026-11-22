---
description: Describe the active Friday profile
---

Summarize the running setup. Model, effort and the guard (on or off) come from `bin/fridayctl status` or the `/status` output, plus `config/runtime.json` and the `guard.enabled` flag in `.claude/settings.json` (when `runtime.json` is absent the defaults in `bin/friday_config.py` apply: `claude-sonnet-5-5`, `high`; the guard is off unless the flag says otherwise). Add the working directory, the MCP servers named in `config/mcp.json` (names only), the schedule count from `list_schedules`, the number of active memories, and whether `data/state/freeze` exists.
Cite where each value comes from. Never open `config/*.env` or print any token, environment value or credential.

Request arguments

$ARGUMENTS
