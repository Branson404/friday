---
description: Inspect active agent work
---

Report what is running or waiting in this Friday session: background subagents and tasks you started, plus coding-agent runs the owner asked for (check `ps -ef` for claude, codex or opencode processes and `python3 scripts/cookie.py list` for saved runs). For each give a name, status and any blocker. If the arguments name a task, inspect that one first.
This is read-only. Never kill, restart or resume an agent from this command: say what you would do and wait for the owner's explicit yes (CLAUDE.md, "Working with coding agents"). If nothing is running, say so in one line.

Request arguments

$ARGUMENTS
