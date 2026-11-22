---
description: Draft an automation from a template
---

Friday templates are the job types in `docs/RUNBOOK.md` (Schedules): `script`, `claude`, `session` and `tui`, plus the jobs already in `config/schedule.yaml`, which you can use as examples. With no arguments, list the types with one line each and name two or three existing jobs worth copying. Otherwise take the first word as the template and any `key=value` words as inputs. Resolve what is missing (id, cron or interval, timezone, prompt or script, deliver target, allowed tools) by asking at most two short questions.
Draft the job as YAML with its next run time and the exact check that proves it works. Do not edit `config/schedule.yaml` or call `reload_schedules` until the owner approves this specific draft. Keep any one-shot `claude` job's allowed tools as narrow as possible and mention what it costs to run.

Request arguments

$ARGUMENTS
