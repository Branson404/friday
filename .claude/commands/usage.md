---
description: Report available usage
---

Friday cannot see Claude subscription limits or billing from here, so say that first. Read per-session cost and model totals from the `cost-state` lines of `runtime/claude/projects/*/*.jsonl` (read only lines whose `type` is `cost-state`, never message content), `data/advise/advise.log` for `advise` calls, and `data/state/job_runs/` for scheduled jobs.
Report the figures with their time window and label them as estimates. List the metrics that are unavailable. Changing a plan, billing or any account setting is outside this command.

Request arguments

$ARGUMENTS
