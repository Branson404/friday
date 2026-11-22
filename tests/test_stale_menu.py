"""A full-screen menu (e.g. /mcp) hides the composer and queues Slack messages: the supervisor closes it, never a decision."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from friday_terminal import Terminal  # noqa: E402
from fridayd import STALE_MENU_SECONDS, Supervisor  # noqa: E402

COMPOSER = "────\n❯ \n────\n  ? for shortcuts\n"
MCP_MENU = "MCP servers\n3 servers\n❯✔easel1 tool\n ✔friday-slack5 tools\n↑/↓ to navigate · Enter to view · Esc to close\n"
MCP_MENU_SQUEEZED = "MCP servers\n❯✔easel1 tool\nLearn more: https://code.claude.com/docs/en/mcp\n↑/↓tonavigate·Entertoview·Esctoclose\n"
SERVER_DETAIL = "Auth: ✔ authenticated\nURL: http://127.0.0.1:46031\n❯View tools\nReconnct\nDisableinthisproject\n  Back\nselect· Esc to go back\n"
PERMISSIONS_MENU = "Permissions\n❯ Add new rule…\n ↑ to navigate · ←/→ to switch · / to search · Esc to close\n"
NUMBERED_CHOICE = "Do you want to use the cloudflare server?\n❯ 1. Yes\n  2. No\n"
PERMISSION_PROMPT = "Bash command\n  rm -r build\nDo you want to proceed?\n  Esc to cancel · Tab to amend\n"


def terminal(frame: str, startup: bool = False) -> Terminal:
    instance = object.__new__(Terminal)
    instance.frame = frame.encode()
    instance.startup = startup
    return instance


@pytest.mark.parametrize("frame, expected", [
    (MCP_MENU, True),
    (MCP_MENU_SQUEEZED, True),
    (PERMISSIONS_MENU, True),
    (SERVER_DETAIL, True),  # detail page opened from the /mcp list: footer says "Esc to go back"
    ("", False),
    ("Some earlier output only\n", False),
    (COMPOSER, False),
    (COMPOSER + "esc to interrupt", False),
    (NUMBERED_CHOICE, False),
    (PERMISSION_PROMPT, False),
    (MCP_MENU + "\n" + COMPOSER, False),  # the menu was closed and the composer redrawn after it
])
def test_only_a_menu_with_nothing_to_decide_counts(frame, expected):
    assert terminal(frame).menu_without_decision() is expected


def test_startup_never_counts():
    assert terminal(MCP_MENU, startup=True).menu_without_decision() is False


class FakeTerminal:
    def __init__(self):
        self.menu = True
        self.writes = []

    def menu_without_decision(self):
        return self.menu

    def write(self, data):
        self.writes.append(data)
        return True


def watchdog():
    return SimpleNamespace(typing=False, menu_since=None)


def tick(state, now, term):
    Supervisor.release_stale_menu(state, now, term)


def test_menu_is_closed_once_after_the_threshold():
    state, term = watchdog(), FakeTerminal()
    tick(state, 100.0, term)
    tick(state, 100.0 + STALE_MENU_SECONDS - 1, term)
    assert term.writes == []
    tick(state, 100.0 + STALE_MENU_SECONDS + 1, term)
    assert term.writes == [b"\x1b"]
    tick(state, 100.0 + STALE_MENU_SECONDS + 2, term)  # timer restarts: no second Escape straight away
    assert term.writes == [b"\x1b"]


def test_menu_that_goes_away_or_a_typing_turn_resets_the_timer():
    state, term = watchdog(), FakeTerminal()
    tick(state, 0.0, term)
    term.menu = False
    tick(state, 30.0, term)
    assert state.menu_since is None
    term.menu = True
    tick(state, 40.0, term)
    tick(state, 40.0 + STALE_MENU_SECONDS - 1, term)
    assert term.writes == []
    state.typing = True
    tick(state, 40.0 + STALE_MENU_SECONDS + 5, term)
    assert term.writes == [] and state.menu_since is None
