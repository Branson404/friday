---
description: Turn a source into a reusable skill
---

The arguments name something to learn from: a file, a past conversation (use `python3 scripts/history.py show <id>`), a URL or a procedure the owner describes. If they are empty, ask what to learn from.
Read the source, find the repeatable workflow, and draft a focused skill as `.claude/skills/<name>/SKILL.md` with front matter (`name`, `description` that says when to use it), prerequisites, steps and a verification step. Show the draft with its assumptions. Create the skill only after the owner approves; installing anything from outside this machine needs their explicit yes. Never include secrets or personal data in a skill.

Request arguments

$ARGUMENTS
