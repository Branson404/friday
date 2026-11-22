---
name: advise
description: Use when a design, security or architecture decision is hard, risky or irreversible and a second opinion would help. Gets read-only advice from Claude Sonnet 5.5 (high effort).
---

# advise

Asks Claude Sonnet 5.5 (high effort) for a second opinion. Claude gets no tools and cannot see or change your files: it only reads what you pass it, and returns advice. You decide and you do the work.

```bash
python3 ~/friday/.claude/skills/advise/scripts/advise.py "Your question with the decision you must make and the options" [path/to/relevant/file ...]
echo "long question and context" | python3 ~/friday/.claude/skills/advise/scripts/advise.py -
```

## When to use
- A decision that is expensive to reverse: database schema and migrations for a new domain (networking, messaging), auth and permission boundaries, trust and moderation design, job-queue design, data retention and privacy.
- A security-sensitive change where you want a second pair of eyes before committing.
- You are stuck after two real attempts at the same problem.
- Before finishing a wave: ask for the top risks in the diff summary you give it.

## When NOT to use
- Routine code, UI components, copy, tests, formatting, and anything you can verify with the project's existing checks.

## How to ask well
State the goal, the options you considered, the relevant constraints, and the exact decision you need. Pass at most 2-3 small files (schema excerpt, the function in question). Never pass secrets, `.env` files or credentials. The script refuses credential-like paths and redacts key-like strings.

## After the answer
Weigh it, do not obey it blindly: verify claims against the code and tests. Record the question, the advice in one line, and your decision in `docs/superpowers/decisions/` or the progress file. If it prints `ADVICE UNAVAILABLE`, continue with your own judgement and note the open question.
