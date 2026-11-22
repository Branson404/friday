---
description: Review reply footer preferences
---

Friday has no automatic reply footer. Check `python3 scripts/memory.py recall --q footer` for a saved preference and show it, or say none is set. With no arguments, just report that.
If the arguments describe a footer or sign-off the owner wants, draft the exact Slack mrkdwn line (short, no tables) and what it would apply to. Save it only after the owner confirms, with `python3 scripts/memory.py remember preference "..." --key reply-footer` (use `update` if one exists). Preferences belong in memory, never in CLAUDE.md.

Request arguments

$ARGUMENTS
