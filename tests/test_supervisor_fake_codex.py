"""Executable fixture for testing the Codex CLI JSON stream offline."""

import json
import os
import sys
from pathlib import Path


def main():
    args = sys.argv[1:]
    assert args[0] == "exec" and "--json" in args and args[-2] == "--"
    assert Path(args[args.index("-C") + 1]) == Path.cwd()
    assert "--skip-git-repo-check" in args
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ and "SLACK_BOT_TOKEN" not in os.environ
    with Path("runtime/fake-codex.jsonl").open("a", encoding="utf-8") as record:
        record.write(json.dumps(args) + "\n")

    prompt = args[-1].rsplit("\n\n", 1)[-1]
    if prompt.startswith("{"):
        prompt = json.loads(prompt)["text"]
    answer = {"quiet job": "[SILENT]", "near-silent job": " [SILENT]"}.get(prompt, f"reply {prompt}")
    for event in (
        {"type": "thread.started", "thread_id": "fake-session-42"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "intermediate"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
        {"type": "turn.completed"},
    ):
        print(json.dumps(event), flush=True)


if __name__ == "__main__":
    main()
