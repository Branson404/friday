---
description: Diagnose a Friday issue locally
---

Diagnose the symptom in the arguments with the smallest safe read-only check. Start with `bin/fridayctl status`, `bin/fridayctl logs -n 50` (supervisor log `logs/fridayd.log`), `logs/slack.log`, `bin/fridayctl screen` (the terminal snapshot) and `systemctl --user status friday.service`. For schedules, add `list_schedules` and `data/state/job_runs/`. Check whether `data/state/freeze` exists (Friday is paused and read-only).
Report the evidence, the likely cause, and a proposed fix with its rollback. Do not restart Friday, change config or run the fix without the owner's yes; warn before any restart. Keep everything local: never upload logs or diagnostics anywhere, and never print tokens or the contents of `config/*.env`.

Request arguments

$ARGUMENTS
