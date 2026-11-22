---
description: Compare independent approaches to a question
---

The arguments are the question; if empty, ask for it. Identify two or three genuinely different approaches or viewpoints that could change the decision. Reason through each independently (use separate subagents if the Agent tool is available and the question is worth it), and for a hard, risky or irreversible choice also get an outside view with the `advise` skill (`.claude/skills/advise/scripts/advise.py`, rate limit 12 per hour; pass no secrets).
Summarize where the views agree, where they differ, the trade-offs in money, hours and risk, and your recommendation. The owner decides; do nothing beyond analysis.

Request arguments

$ARGUMENTS
