---
name: cookies
description: "Use when a cookie is mentioned. Saves and resumes tasks."
---

# Cookies

CLAUDE.md defines what a cookie is and the six operations (save, list, show details, state, resume, delete). This skill is the procedure. Tool: `python3 ~/friday/scripts/cookie.py` (`list`, `show`, `state`, `save`, `resume`, `mark`, `delete`). Store: `~/friday/data/cookies/<slug>/` with `cookie.json` (truth), `cookie.md` (readable view) and artifacts (backups, tarballs). `<ref>` is a list number, id, name or a unique part of the name.

## Save it as a cookie
1. Find the target: the current work, or the task the user replied to or pointed at. Several candidates, or none: ask which.
2. If it is running, pause it gracefully at a safe point; never kill mid-write and never discard unfinished edits. Recipes:
   - Codex or Claude Code run in a Claude Code background Bash task: let the current step finish (watch for a new commit and no running test, build or migration processes for about 30 s), then send SIGINT, wait about 25 s, SIGTERM only if still alive. Record the session id (Codex prints `session id:` in its log; Claude Code transcripts live under `~/.claude/projects/`).
   - Claude Code background task: check the Bash output file and the live process, then use `TaskStop` only after a safe point; keep the log path.
   - Cron job: `cronjob_manage pause` (never delete); record the job id.
   - Long script or build: wait for completion or its own checkpoint; record the command and pid.
   - For live services that need to keep running, save a checkpoint and say that the service is still running.
3. Capture facts from live state, never from memory: git branch, HEAD, `git status --short` counts, running processes, last test results, logs, ids. Back up uncommitted work as a tarball into the cookie folder (`git ls-files -m -o --exclude-standard -z | tar --null -czf ... -T -`) without touching the tree.
4. Write a JSON payload and run `cookie.py save --json FILE` (upsert by name). Fields: `name, description, kind (session|task|pending|other), status (saved|paused|active|pending|resumed|done), objective, progress, completed[], pending[], context{cwd,branch,commit,...}, process{pid,command,state}, session_ref{type,id,resume_cmd}, pause{method,graceful,notes}, restore_fidelity (exact|checkpoint), links[], checkpoint (markdown)`. Pending tasks that never started: `kind pending`, `status pending`, no process or session.
5. Reply short: name, status, what was paused or captured, how it resumes, and the fidelity (exact session resume vs checkpoint).

## Other operations
- List: a bare "cookies?" (or similar) means list. Run `cookie.py list` right away; the Friday scripts need no roster or identity lookup, and the project-context files of other bots (e.g. `bot/identity.json`) do not apply in a Friday DM. It prints `N. name [status] (kind): description`; show it as `[No.]. [Cookie name]` plus description and status.
- Show details or state: `cookie.py show <ref>` and `cookie.py state <ref>`; verify against live state when asked for the current status and report both.
- Resume: `cookie.py resume <ref>` prints the plan. Then check live state first (branch, tree, other agents editing, usage limit time), restore context, continue from the last checkpoint without repeating completed work, run `cookie.py mark <ref> resumed "note"`, and mark `done` when finished. Do not auto-resume after a quota reset on your own; resume only when the user says so.
- Delete: `cookie.py delete <ref>` removes the reference and metadata, keeps artifacts unless `--purge-artifacts` is given, and never touches the underlying work.

## Principles
- A cookie is a pointer plus a checkpoint, not the work itself.
- State honestly what could be restored: the original session (`codex exec resume <id>`, `claude --resume <id>`) or only a checkpoint. Never claim an exact restore that is not supported.
- Read the live list for current cookie statuses.
