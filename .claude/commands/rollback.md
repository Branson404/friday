---
description: Plan a scoped restore
---

Plan how to undo a change; do not undo it yet. Find the checkpoint: a `<file>.bak-YYYYMMDD` backup next to the file, a git commit (`git log`, `git diff`), a saved cookie (`python3 scripts/cookie.py list`), or the change log (`python3 scripts/memory.py log list 30`). If the arguments name a file or change, use that; otherwise list the recent candidates and ask which.
Show exactly which files would change, what is lost, and any edits made since the checkpoint, and keep unrelated edits. Restoring is a named change at best and high-impact if it touches system config, data or databases: wait for their explicit yes naming the action, back up the current state first, then record it with `memory.py log`. Never delete data or backups.

Request arguments

$ARGUMENTS
