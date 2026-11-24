# Security policy

## Supported versions

Only the `main` branch is supported. Friday is alpha software.

## Reporting a vulnerability

Please report vulnerabilities privately with a GitHub private security advisory on this repository
("Security" tab, "Report a vulnerability"). Do not open a public issue for a security problem and do
not post tokens or logs that contain them. You can expect an acknowledgement, and a fix or a clear
answer on scope, as soon as the maintainers can manage.

## Scope notes

- By default Friday starts Claude Code with `--dangerously-skip-permissions`. That is documented
  behaviour, not a vulnerability. The optional guard (`guard` in `.claude/settings.json`) is not a
  sandbox. Run Friday on a dedicated machine or Linux user.
- With Codex, the Claude `PreToolUse` guard hook and Friday approval buttons do not apply. Codex
  sandbox flags provide the only enforcement for tool permissions. With the guard on, interactive
  turns use `--sandbox workspace-write`. With the guard off, they bypass the sandbox and approvals.
  Scheduled `run: claude` jobs under Codex use `read-only` or `workspace-write`.
- Credentials live in `config/slack.env` and `config/claude.env`. Use regular files with mode `0600`,
  owned by the service user, and keep them out of version control. If a token leaks, rotate it first, then report.
- Reports about the Slack bridge accepting a sender other than `SLACK_ALLOWED_USERS`, secret
  redaction gaps, or a guard hook bypass are in scope.
