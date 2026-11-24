# Friday commands

Generated from `config/commands.json` by `tools/gen_command_table.py`.
Slash registrations reflect the saved Slack app manifest.
Type `!name` as a Slack message or use a listed `/name` slash command.
Use `/friday name` to run a command through the registered Friday wrapper.
Append arguments after the command name. Aliases work with `!` and any registered wrapper.

Local commands use Friday's router. Rows marked **Forwarded to Claude** pass guidance to
the session. Prompt commands use the corresponding files in `.claude/commands/`.
Unavailable commands return their listed reason.

## Local (`local`)

| Command | Aliases | Arguments | Slack input | Behavior |
| --- | --- | --- | --- | --- |
| `approvals` | — | `[on\|off\|status]` | `/approvals`, `!approvals` | Turn the guard on or off: `off` (default: no hook, no prompts), `on` (hook plus approval prompts for high-impact commands), or show it. Restarts Claude to apply. |
| `approve` | — | `(latest request) or !approve <request-id>` | `/approve`, `!approve` | Approve the latest pending request. Use `!approve <request-id>` for a specific request. |
| `autoapprove` | — | `[on\|off\|status]` | `!autoapprove` | Same as `/approvals`: `on`, `off` or `status`. |
| `autoprune` | — | `[status\|<days>]` | `!autoprune` | Dry-run report of old job results, scratch files, Claude session logs and service logs. Never deletes anything. |
| `bg` | — | `<prompt>` | `/bg`, `!bg` | Forwarded to Claude. Run this as a background subagent and report when done. |
| `branch` | `fork` | `[name]` | `/branch`, `!branch` | Submit `/branch [name]` in the Claude Code terminal: the conversation is branched and continues in the new branch; the original stays available through `/resume`. |
| `btw` | — | `<question>` | `/btw`, `!btw` | Forwarded to Claude. Answer this side question without changing the current task. |
| `bundles` | — | — | `/bundles`, `!bundles` | List the project skills in `.claude/skills` with their descriptions, and count the prompt commands. |
| `busy` | — | `[status]` | `/busy`, `!busy` | Explain what happens to messages sent while Claude is working and point to `/steer`, `/queue` and `/stop`. There is no global mode to change. |
| `clear` | — | — | `!clear` | Same as `/new`: restart Claude Code with a fresh, empty conversation. The old one stays available through `/resume`. |
| `codex-runtime` | `codex_runtime` | — | `/codex-runtime`, `!codex-runtime` | Show Friday's provider, model and effort. Use `/provider` to switch providers. |
| `commands` | — | `[page]` | `/commands`, `!commands` | List commands in pages of 20. |
| `compress` | `compact` | `[focus instructions]` | `/compress`, `!compress` | Submit `/compact` in the Claude Code terminal. |
| `config` | — | — | `/config`, `!config` | Show saved and running provider, model, effort, guard state, compaction times, pause state and MCP server names. |
| `deny` | — | `[reason]` | `/deny`, `!deny` | Deny the latest pending request and optionally include a reason. |
| `export` | — | `memory` | `!export` | `/export memory` sends a redacted JSON copy of memory, signals, proposals, experiments and the change log to your DM. |
| `goal` | — | `[<goal> \| show \| clear]` | `/goal`, `!goal` | Forwarded to Claude. Set, show or clear the goal for this session. |
| `heartbeat` | `hb` | `<interval and prompt> \| status \| pause \| resume \| clear` | `!heartbeat` | Forwarded to Claude. Draft a periodic check-in job in config/schedule.yaml (owner approves first). |
| `help` | — | `[name filter]` | `/help`, `!help` | Show command syntax or filter by command name or alias. |
| `history` | — | `[1–100 \| show <id> \| search <query>]` | `/history`, `!history` | Show the latest 25 chat messages by default, open a session, or search the archive. |
| `journey` | `learning`, `memory-graph` | `[list\|edit <id>\|delete <id>]` | `!journey` | Summarise what Friday has learned: memory counts by kind, the latest memories, open items and recent changes. `edit` and `delete` ask Claude, which confirms with you first. |
| `kanban` | — | `[show\|add <idea>\|approve P<n>\|reject P<n>]` | `/kanban`, `!kanban` | Show Friday's backlog as a board: open signals, proposals, experiments and recently decided items. Any other subcommand goes to Claude, which confirms before moving anything. |
| `loop` | `proactive` | `<interval and prompt> \| status \| pause \| resume \| stop` | `/loop`, `!loop` | Forwarded to Claude. Draft a recurring job in config/schedule.yaml (owner approves first). |
| `model` | — | `[name\|default]` | `/model`, `!model` | Show or change the configured provider's model. Use `default` to reset it. A change restarts the session. |
| `models` | — | — | `!models` | List models and their supported efforts for the configured provider. |
| `new` | `reset` | — | `/new`, `!new` | Restart Claude Code with a fresh conversation. |
| `pause` | — | `[off]` | `/pause`, `!pause` | Create the freeze file. Use `!pause off` to remove it. |
| `platform` | — | `[list]` | `!platform` | `list` is the same as `/platforms`. `pause` and `resume` explain how to use `/pause` for all channels. |
| `platforms` | `gateway` | — | `!platforms` | Show enabled messaging channels, the Claude Code session (running, pid, uptime) and whether Friday is paused. |
| `plugins` | — | `[list]` | `!plugins` | Read-only list of plugins enabled in project settings or installed for the session. Installing or updating plugins is not done from Slack. |
| `provider` | — | `[claude\|codex\|status]` | `!provider` | Show the configured provider or switch to Claude Code or Codex. A change restarts the session. |
| `queue` | `q` | `<prompt>` | `/queue`, `!queue` | Forwarded to Claude. Hold this request and do it after the current task. |
| `reasoning` | — | `[level\|default]` | `/reasoning`, `!reasoning` | Show or change the configured provider's effort. Use `default` to reset it. A change restarts the session. |
| `reload` | — | — | `!reload` | Restart Claude Code (conversation continues) so saved runtime settings, the command table, MCP servers and skills reload. Same effect as `/restart`. |
| `reload-mcp` | `reload_mcp` | — | `/reload-mcp`, `!reload-mcp` | Restart Claude Code (conversation continues) so the enabled MCP servers reload. Same effect as `/restart`. |
| `reload-skills` | `reload_skills` | — | `!reload-skills` | Restart Claude Code (conversation continues) so edited skills and slash commands are picked up. Same effect as `/restart`. |
| `restart` | — | — | `/restart`, `!restart` | Restart Claude Code and continue the latest conversation when available. |
| `resume` | — | `<Claude Code session ID or title>` | `/resume`, `!resume` | Submit `/resume` in the Claude Code terminal. |
| `retry` | — | `[notes]` | `/retry`, `!retry` | Ask Claude to run your previous request in this thread again from scratch, optionally with extra notes. |
| `save` | — | `<json\|md\|html> <history-id>` | `/save`, `!save` | Export an archived conversation to the owner's DM. |
| `sessions` | — | — | `/sessions`, `!sessions` | List sessions in the migrated history archive. |
| `sethome` | `set-home` | `[status \| <channel-id>]` | `/sethome`, `!sethome` | Save the channel it is run in (or the given channel ID) as the home channel in `config/slack.env`, then restart Friday to apply it. `status` shows the current home channel. The bot must be a member of that channel to post there. |
| `snapshot` | `snap` | `[list\|create [full]\|restore <id\|latest>\|prune]` | `!snapshot` | List, create or stage snapshots of the memory database, config (no secrets), cookies and job state under `archive/snapshots/`. `restore` only stages for inspection; applying needs your confirmation. `prune` is a dry run. |
| `status` | — | — | `!status` | Show supervisor status and whether Friday is paused. |
| `steer` | `s` | `<guidance>` | `/steer`, `!steer` | Forwarded to Claude. Apply this guidance to the current task. |
| `stop` | — | — | `/stop`, `!stop` | Send Escape to the running Claude Code session. |
| `subgoal` | — | `[text \| remove N \| clear]` | `/subgoal`, `!subgoal` | Ask Claude to add, remove, clear or list sub-goals (extra success criteria) of the standing `/goal`. |
| `title` | — | `<title>` | `/title`, `!title` | Submit `/rename` in the Claude Code terminal. |
| `tools` | — | `[list]` | `!tools` | Read-only list of which tools run without asking, which ask, the permission rule counts and the MCP servers. Enabling or disabling tools is not done from Slack. |
| `toolsets` | — | — | `!toolsets` | Read-only grouping of the guard's rules by what happens when Claude uses a tool (runs without asking, asks first, blocked). Applies only while the guard is on. |
| `update` | — | — | `!update` | Show the installed Claude Code version and how to update it by hand. Never updates anything. |
| `version` | `v` | — | `!version` | Show the Slack channel server version. |
| `whoami` | — | — | `!whoami` | Show the authenticated Slack owner ID. |
| `worktree` | — | `[list\|new [name]\|prune [--dry-run]]` | `!worktree` | `list` and `prune --dry-run` run read-only git commands here; `new` and a real `prune` go to Claude, which creates or cleans worktrees only after confirming. |
| `yolo` | — | `[on\|off\|status]` | `/yolo`, `!yolo` | Same switch as `/approvals`, reversed: `/yolo on` turns the guard off (no prompts, no hook), `/yolo off` turns it on; with no argument it flips it. Restarts Claude to apply. |

## Prompt (`prompt`)

| Command | Aliases | Arguments | Slack input | Behavior |
| --- | --- | --- | --- | --- |
| `agents` | `tasks` | — | `/agents`, `!agents` | Inspect active agent work |
| `blueprint` | `bp` | `[template] [key=value ...]` | `/blueprint`, `!blueprint` | Draft an automation from a template |
| `context` | `ctx` | — | `/context`, `!context` | Summarize session context |
| `cron` | — | `[list \| <change>]` | `!cron` | Inspect or manage Friday schedules |
| `curator` | — | `[skill name]` | `/curator`, `!curator` | Review project skills for maintenance |
| `debug` | — | `[symptom]` | `!debug` | Diagnose a Friday issue locally |
| `diff` | — | `[staged\|all] [--stat] [path...]` | `!diff` | Summarize project changes |
| `footer` | — | `[show \| <change>]` | `/footer`, `!footer` | Review reply footer preferences |
| `init` | — | `[notes]` | `!init` | Draft project instructions |
| `insights` | — | `[days]` | `!insights` | Summarize recent activity |
| `learn` | — | `<source to learn from>` | `/learn`, `!learn` | Turn a source into a reusable skill |
| `memory` | — | `[search text \| remember <text> \| forget <id>]` | `/memory`, `!memory` | Inspect or update Friday's memory |
| `moa` | — | `<question>` | `!moa` | Compare independent approaches to a question |
| `personality` | — | `[style change]` | `/personality`, `!personality` | Review Friday's response style |
| `plan` | — | `[task]` | `/plan`, `!plan` | Draft an implementation plan |
| `profile` | — | — | `/profile`, `!profile` | Describe the active Friday profile |
| `refine` | — | `[focus]` | `!refine` | Extract lessons from this conversation |
| `review` | — | `[what to review]` | `!review` | Review recent or specified work |
| `rollback` | — | `[file or change to undo]` | `/rollback`, `!rollback` | Plan a scoped restore |
| `skills` | — | `[name]` | `/skills`, `!skills` | Find and inspect project skills |
| `suggestions` | `suggest` | `[accept N \| dismiss N]` | `/suggestions`, `!suggestions` | Review automation suggestions |
| `usage` | — | — | `/usage`, `!usage` | Report available usage |

## Unavailable (`na`)

| Command | Aliases | Arguments | Slack input | Behavior |
| --- | --- | --- | --- | --- |
| `battery` | — | `[on\|off\|status]` | `!battery` | Friday has no terminal screen, so there is no battery indicator (it runs on a server). Use /status for service health, or ask me for a server health check. |
| `browser` | — | `[connect\|disconnect\|status]` | `!browser` | This command manages the legacy Friday browser connection. |
| `copy` | — | `[number]` | `!copy` | Friday has no terminal clipboard to copy to. Use Slack's copy action on a message, or /save <json\|md\|html> <history-id> to get a conversation as a file. |
| `discard` | — | — | `!discard` | Claude Code has no separate pending-message queue to discard. Use /stop to interrupt the current turn. |
| `egress` | — | `[status]` | `!egress` | Friday has no outbound proxy to inspect. What it may send out is controlled by its guard hook and Claude's Approve/Deny buttons. To audit open ports or outbound connections, just ask me in chat. |
| `fast` | — | — | `!fast` | Claude Code's fast mode is a per-session switch that can move Friday to a different, pricier model, and it resets whenever Friday restarts, so Friday does not drive it. Use /model to pick a model and /reasoning low for quicker replies. |
| `focus` | — | `[on\|off\|status]` | `!focus` | Friday has no terminal screen, so there is no focus mode. Use Slack's own notification and Do Not Disturb settings, or /pause to stop Friday from acting until you resume it. |
| `handoff` | — | `<platform>` | `!handoff` | Enabled messaging channels share the same Friday session. You can continue the conversation from any enabled channel. |
| `hatch` | `generate-pet` | `[description]` | `!hatch` | Friday has no terminal screen, so there are no on-screen pets to create. If you want an image, ask me in chat and say what you have in mind. |
| `image` | — | `<path>` | `!image` | Friday cannot attach an image by file path. Attach the image to your Slack message and say what you want done with it; Friday receives the file details Slack sends. |
| `import` | — | `<archive.tar.gz> [--name <name>]` | `!import` | Friday cannot import an archive from a Slack message, because restoring overwrites its memory and config. Use /snapshot restore <id> to stage a saved snapshot for inspection; applying it needs your explicit confirmation in chat. |
| `indicator` | — | `[ascii\|emoji\|kaomoji\|unicode]` | `!indicator` | Friday has no terminal screen, so there is no progress indicator style to choose. Use /status to see whether it is running. |
| `login` | — | — | `!login` | Friday runs on Claude Code, not a Nous account, so there is nothing to log in to from Slack. Claude's own sign-in is handled on the server. |
| `palette` | — | — | `!palette` | Friday has no terminal screen, so there is no command palette. Use /commands to browse every command and /help <name> to look one up. |
| `paste` | — | — | `!paste` | Friday has no terminal clipboard to paste from. Paste the text straight into your Slack message instead. |
| `pet` | — | `[toggle\|list\|scale <n>\|<slug>]` | `!pet` | Friday has no terminal screen, so there are no on-screen pets to show or resize. |
| `prompt` | `compose` | `[initial text]` | `!prompt` | Slack's own message box is the prompt composer. Type your message and send it. |
| `quit` | `exit` | — | `!quit` | Friday runs all the time and does not quit from Slack. Use /stop to interrupt the current task, /pause to freeze its actions, or /new for a fresh conversation. |
| `redraw` | — | — | `!redraw` | Friday has no terminal screen to redraw. If a Slack message looks stale, reload Slack; to see what Claude's terminal shows right now, ask me or run `bin/fridayctl screen` on the server. |
| `rewind` | — | `[N \| fork N]` | `!rewind` | Claude Code's /rewind opens an interactive picker in the terminal, which can't be driven from Slack. To reverse a change, ask me to revert it in plain words; /branch keeps a copy of the conversation, and /new starts clean. |
| `skin` | — | `[name]` | `!skin` | Friday has no terminal screen, so there are no skins or themes. Slack's own theme setting controls how it looks. |
| `start` | — | — | `!start` | Platform-managed start events need no command. |
| `statusbar` | `sb` | — | `!statusbar` | Friday has no terminal screen, so there is no status bar. Use /status for the live service state and /usage for usage. |
| `subscription` | `upgrade` | — | `!subscription` | Friday runs on Claude Code, not a Nous account, so there is no Nous subscription to manage. Friday never buys or changes a plan for you; Claude plans are managed in your Anthropic account. Use /usage to see usage. |
| `timestamps` | `ts` | `[on\|off\|status]` | `!timestamps` | Friday has no terminal screen, so there are no timestamps to toggle. Slack already shows a time on every message; hover over it for the date. |
| `topic` | — | `[off\|help\|session-id]` | `!topic` | Use Slack threads to keep conversations apart. |
| `topup` | — | — | `!topup` | Friday runs on Claude Code, not a Nous account, so there is no Nous balance to top up. Friday never spends money for you. Use /usage to see usage. |
| `undo` | — | `[N]` | `!undo` | Claude Code's /undo (also /rewind) opens an interactive picker in the terminal, which can't be driven from Slack. To reverse a change, ask me to revert it in plain words; use /new for a clean context. |
| `verbose` | — | — | `!verbose` | Friday has no terminal screen, so there is no verbose mode. Ask me to "show the commands you ran" for any task, or use /history to read past turns. |
| `voice` | — | `[on\|off\|tts\|status]` | `!voice` | Friday cannot listen or speak. In Slack it only reads and writes text, so there is no voice mode. Type your request instead. |
| `wake` | — | `[on\|off\|status]` | `!wake` | Friday cannot listen for a wake word. It has no microphone and only reacts to your Slack messages. To get its attention, message it or mention it. |
