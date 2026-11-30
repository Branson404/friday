# Contributing

Thanks for helping. Keep pull requests small and focused.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q -p no:cacheprovider tests
```

The test configuration defaults `FRIDAY_OFFLINE` to `1`. The suite must pass on a clean clone with no `config/*.env` and no `data/*.db`.

## Pull requests

- One change per pull request, with a test when you change behaviour.
- Match the style of the surrounding code. Do not reformat unrelated lines.
- Regenerate the command reference after changing `config/commands.json`:
  `python tools/gen_command_table.py --write`.
- Never commit secrets, tokens, Slack IDs, logs, databases or personal data. Use obvious
  placeholders in tests and docs.
- For anything security related, follow [SECURITY.md](SECURITY.md) instead of opening an issue.
- By contributing you agree to the contribution terms in [LICENSE](LICENSE).
