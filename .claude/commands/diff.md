---
description: Summarize project changes
---

Use read-only git in the current project (`~/friday` unless the arguments name another path). Default is unstaged plus staged changes: `git status --short` then `git diff`. `staged` means `git diff --cached`; `all` includes untracked files; `--stat` gives only the summary; any other words are paths. If the project is not a git repository, say so and compare against the `.bak-*` backup next to the file instead.
Explain what changed in behaviour, not line by line, with file references, and flag anything risky (permissions, secrets, deletions). Never commit, stash, reset or push from this command.

Request arguments

$ARGUMENTS
