---
description: Inspect or update Friday's memory
---

Use `python3 scripts/memory.py` (run it with no arguments for usage). With no arguments, run `recall` and summarize the active memories by kind with their IDs. `search <text>` or plain words: `recall --q "<text>"`. Also available for reading: `signal list`, `proposal list`, `experiment list`, `log list`.
For `remember <text>`, pick the right kind (rule, delegation, preference, fact, lesson, or the mind kinds mission, constraint, owner-profile, understanding, hypothesis, decision), store the owner's wording as they said it, and confirm in one line. `update <id>` and `forget <id>` change existing records: show the record and the proposed edit first, and never rewrite their own `mission` words. Never store secrets, tokens or passwords.

Request arguments

$ARGUMENTS
