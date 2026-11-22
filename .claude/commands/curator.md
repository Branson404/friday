---
description: Review project skills for maintenance
---

Review `.claude/skills/*/SKILL.md` (advise, cookies, mission-loop) and the commands in `.claude/commands/`. If the arguments name a skill, review only that one. Look for stale paths or scripts that no longer exist, duplicated guidance, retired references, missing verification steps, and overlap with CLAUDE.md.
Report findings by skill with the exact file and line. Propose each change as a pending item (`python3 scripts/memory.py proposal add ...`) only if the owner asks you to record it. Never edit, move or archive a skill until the owner approves that specific change.

Request arguments

$ARGUMENTS
