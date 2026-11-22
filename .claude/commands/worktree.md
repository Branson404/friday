---
description: Create or clean up Git worktrees for the Friday repo
---

Arguments are `new [name]` or `prune`. Work in the Friday repo (the current directory) and keep the live checkout untouched.

- `new [name]`: run `git worktree list` first, then create a sibling worktree with `git worktree add ../friday-worktrees/<name> -b wt/<name>` from the current HEAD. Use `wt-YYYYMMDD-HHMM` as the name when none is given. Refuse a name that already exists. Reply with the path and branch, and how to remove it later.
- `prune`: run `git worktree prune --dry-run -v` and show the result. Run the real `git worktree prune` only after the owner confirms in this chat, and never use `git worktree remove --force`, `rm`, or delete a worktree directory yourself.

Do not commit, push, or modify files inside the live checkout. Record any worktree you create in the change log.

Request arguments

$ARGUMENTS
