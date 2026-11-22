---
description: Run one routine from the Friday mission loop
argument-hint: daily-brief|weekly-review|evening-reflection|deliberate
---

Load the mission-loop skill from `.claude/skills/mission-loop/SKILL.md`.
Use the first word of `$ARGUMENTS` to select the routine and the remaining words as context.

- `daily-brief` runs Daily brief.
- `weekly-review` runs Weekly review.
- `evening-reflection` runs Evening reflection.
- `deliberate` runs Deliberate on the decision in the remaining arguments.

Ask for a valid routine if the argument is missing or invalid. Follow CLAUDE.md and the skill's approval rules. When a scheduled routine has nothing to send, return `[SILENT]`.
