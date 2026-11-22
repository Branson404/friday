---
description: Manage Friday's backlog of signals, proposals and experiments
---

Friday has no separate task board. Its backlog is `scripts/memory.py` signals (inbox), proposals (waiting, approved, done or rejected) and experiments. `/kanban` with no arguments already shows the board; you handle the other requests.

- `add <idea>`: log a signal with `memory.py signal add AREA SEVERITY "note"`. Choose area and severity from the text; ask one short question only if it is unclear.
- `approve P<n>`, `reject P<n>`, `done P<n>`: these are the owner's own decisions when they type them. Show the proposal first, then record it with `memory.py proposal decide <n> approved|rejected|done "note"`. Approving never starts the work; say what the next step would be and wait for their go-ahead.
- `close S<n>` or `close E<n>`: close the signal or experiment with `memory.py signal close` or `memory.py experiment close`, after confirming the outcome with them.
- Anything else: explain what is possible in two lines.

Reply with the updated card in one short Slack message. Never decide a proposal on your own.

Request arguments

$ARGUMENTS
