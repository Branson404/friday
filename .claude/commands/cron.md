---
description: Inspect or manage Friday schedules
---

Friday schedules live in `config/schedule.yaml` and are served by the scheduler tools `list_schedules`, `reload_schedules`, `run_job_now` and `set_job_enabled`. With no arguments or `list`, call `list_schedules` and show each job's id, name, cron or interval, timezone, run type, enabled flag and deliver target, with the next run where known.
For a change, show the proposed YAML diff and the next run first. Once the owner approves it: copy the file to `config/schedule.yaml.bak-YYYYMMDD`, make exactly that edit, call `reload_schedules`, and confirm the scheduler now lists the change. Pausing or resuming one named job with `set_job_enabled` is a named change. `run_job_now` runs real work, so only on an explicit request. Deleting a job needs confirmation naming it.

Request arguments

$ARGUMENTS
