"""Slack tools validate targets and allow owner replies while frozen."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pretool_guard", ROOT / "hooks/pretool_guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

SEND = "mcp__friday-slack__send_slack_message"


def check(tool: str, args: dict, freeze: Path) -> str | None:
    return guard.denial({"tool_name": tool, "tool_input": args, "cwd": str(ROOT)}, freeze=freeze)


@pytest.mark.parametrize("args", [{"text": "hi"}, {"text": "hi", "channel": "D0OWNERDM"},
                                  {"text": "hi", "channel": "C0EXAMPLE1"},
                                  {"text": "hi", "channel": "C0PUBLIC01"}, {"text": "hi", "channel": "G0PRIVATE1"}])
def test_well_formed_channel_ids_are_allowed(args, tmp_path):
    assert check(SEND, args, tmp_path / "no-freeze") is None


@pytest.mark.parametrize("channel", ["#general", "general", "C0X", "C0PUBLIC01; rm -rf", "U0EXAMPLE1", "<#C0PUBLIC01>"])
def test_malformed_or_non_channel_targets_are_denied(channel, tmp_path):
    assert check(SEND, {"text": "hi", "channel": channel}, tmp_path / "no-freeze")


def test_other_slack_tools_validate_the_target_too(tmp_path):
    for tool in ("mcp__friday-slack__edit_slack_message", "mcp__friday-slack__add_reaction"):
        assert check(tool, {"channel": "#general"}, tmp_path / "no-freeze")
        assert check(tool, {"channel": "C0PUBLIC01"}, tmp_path / "no-freeze") is None


def test_replying_to_the_owner_works_while_frozen(tmp_path):
    freeze = tmp_path / "freeze"
    freeze.write_text("")
    assert check(SEND, {"text": "frozen, read-only"}, freeze) is None
    assert check("Bash", {"command": "touch /tmp/x"}, freeze)
