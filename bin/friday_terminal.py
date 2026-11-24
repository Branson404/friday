"""Claude's controlling PTY and the startup dialogs Friday can answer."""

from __future__ import annotations

import errno
import os
import pty
import re
import signal
import termios
import time
from pathlib import Path

from friday_config import CHANNELS

STARTUP_WINDOW = 20.0
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][ -~]")
SCREEN_CLEAR = re.compile(rb"\x1b\[(?:2J|3J|H\x1b\[J)")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
TOKEN = re.compile(r"(?:xox[baprs]-|xapp-|sk-ant-)[A-Za-z0-9_-]+|[0-9]{6,}:[A-Za-z0-9_-]{30,}")
SELECTION = re.compile(r"^[ \t]*[❯>][ \t]*([0-9]+)[ \t]*\.[ \t]*(.*)$", re.MULTILINE)
NEXT_OPTION = re.compile(r"^[ \t]*2[ \t]*\.", re.MULTILINE)
COMPOSER = re.compile(r"^[ \t]*❯[ \t]*(.*)$", re.MULTILINE)
PERMISSION = re.compile(
    r"Do you want to (?:proceed|allow|run|make (?:this|these)|(?:create|edit|overwrite))"
    r"|(?:tool|bash) permission(?: request)?|Allow (?:this tool|once)|Esc to cancel · Tab to amend",
    re.IGNORECASE,
)
# Footers of Claude Code's navigation menus (compared without spaces): list pages and detail pages.
MENU_HINTS = ("tonavigate", "esctoclose", "esctogoback", "esctoexit", "esctodismiss")
BUSY = re.compile(r"esc to interrupt", re.IGNORECASE)
MCP_HEADING = re.compile(r"New\s+MCP\s+servers?\s+found\s+in\s+this\s+project\s*:", re.IGNORECASE)
SECURITY_HEADING = re.compile(r"^[ \t]*Security\s+notes\s*:", re.IGNORECASE | re.MULTILINE)


def compact(text: str) -> str:
    return "".join(text.split()).casefold()


def clean_output(raw: bytes) -> str:
    return CONTROL.sub("", ANSI.sub("", raw.decode("utf-8", "replace")).replace("\r\n", "\n").replace("\r", "\n"))


def startup_dialog(
    frame: str, workspace: str, channels: tuple[str, ...] = CHANNELS,
) -> tuple[tuple[str, ...], bytes] | None:
    """Return the recognized dialog names and the keystrokes that accept them."""
    squeezed = compact(frame)
    if (
        "bypasspermissionsmode" in squeezed and "no,exit" in squeezed and "yes,iaccept" in squeezed
        and not PERMISSION.search(frame)
    ):
        # One-time consent for --dangerously-skip-permissions. The owner chose that
        # launch; Claude remembers the answer, so this appears only on a fresh profile. "No, exit" is preselected.
        return ("bypass permissions warning",), b"\x1b[B\r"
    selected = list(SELECTION.finditer(frame))
    if not selected:
        if (
            SECURITY_HEADING.search(frame)
            and compact(frame).endswith("pressentertocontinue")
            and not PERMISSION.search(frame)
        ):
            return ("security notes",), b"\r"
        return None
    choice = selected[-1]
    if choice[1] != "1":
        return None
    heading = frame[max(0, choice.start() - 3000):choice.start()]
    remaining = frame[choice.start(2):]
    next_option = NEXT_OPTION.search(remaining)
    if not next_option or PERMISSION.search(heading) or PERMISSION.search(remaining):
        return None
    label = compact(remaining[:next_option.start()])
    footer = compact(remaining[next_option.start():])
    prefix = compact(heading)
    if "choosethetextstylethatlooksbestwithyourterminal" in prefix:
        if label == "auto" or (label.startswith("auto(") and label.endswith(")")):
            return ("theme picker",), b"\r"
    if label == "iamusingthisforlocaldevelopment" and "2.exit" in footer:
        if "loadingdevelopmentchannels" in prefix:
            return ("development channels",), b"1\r"
    if label == "no,exit" and footer.startswith("2.yes,itrustthisfolder"):
        if "quicksafetycheck:isthisaprojectyoucreatedoroneyoutrust?" in prefix:
            return ("workspace trust",), b"\x1b[B\r"
    if label == "yes,itrustthisfolder" and "2.no,exit" in footer:
        if "quicksafetycheck:" in prefix and compact(workspace) in prefix:
            return ("workspace trust",), b"\r"
    mcp_heading = MCP_HEADING.search(heading)
    if mcp_heading and label in {"usethismcpserver", "usethesemcpservers"}:
        names = tuple(re.findall(r"[\w.-]+", heading[mcp_heading.end():]))
        if names and set(names).issubset(channels) and "continuewithout" in footer:
            return names, b"\r"
    return None


class Terminal:
    def __init__(
        self, command: list[str], root: Path, env: dict[str, str], *, channels: tuple[str, ...] = CHANNELS,
    ) -> None:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.chdir(root)
                termios.tcsetwinsize(0, (50, 200))
                # asyncio installs signal wakeup handlers in the parent.
                signal.set_wakeup_fd(-1)
                for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGPIPE):
                    signal.signal(signum, signal.SIG_DFL)
                os.execve(command[0], command, env)
            except BaseException:
                os.write(2, b"Friday could not execute Claude Code.\n")
            finally:
                os._exit(127)
        os.set_blocking(self.fd, False)
        self.started = time.monotonic()
        self.exit_code: int | None = None
        self.raw = b""
        self.frame = b""
        self.eof = False
        self.startup = True
        self.answered: set[str] = set()
        self.workspace = str(root)
        self.channels = channels
        self.secrets = sorted(
            {value for key, value in env.items() if key.endswith("_TOKEN") and value},
            key=len,
            reverse=True,
        )

    def read_output(self) -> None:
        for _ in range(16):
            if self.eof:
                break
            try:
                chunk = os.read(self.fd, 16384)
            except BlockingIOError:
                break
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                self.eof = True
                break
            self.raw = (self.raw + chunk)[-64_000:]
            self.frame = SCREEN_CLEAR.split(self.frame + chunk)[-1][-16_000:]

    def poll(self) -> int | None:
        if self.exit_code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.exit_code = os.waitstatus_to_exitcode(status)
        return self.exit_code

    def screen(self) -> str:
        text = clean_output(self.raw)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
            # Keep a partially printed token out of snapshots taken mid-write.
            for length in range(min(len(secret) - 1, len(text)), 3, -1):
                if text.endswith(secret[:length]):
                    text = text[:-length] + "[REDACTED]"
                    break
        return TOKEN.sub("[REDACTED]", text)[-8_000:]

    def input_state(self) -> str:
        frame = clean_output(self.frame)
        composers = list(COMPOSER.finditer(frame))
        composer = composers[-1] if composers else None
        modals = list(SELECTION.finditer(frame))
        if composer and not SELECTION.fullmatch(composer[0]):
            if any(match.start() > composer.start() for match in modals) or PERMISSION.search(frame[composer.end():]):
                return "blocked"
            if BUSY.search(frame[composer.end():]):
                return "busy"
            draft = composer[1].strip()
            return "draft" if draft and not draft.startswith(('Try "', 'Try “')) else "idle"
        return "blocked"

    def menu_without_decision(self) -> bool:
        """True when a navigation menu (for example /mcp or /permissions) is on screen.

        Such a menu holds the keyboard, so channel messages queue behind it. Recognized by its footer ("to
        navigate", "Esc to close"). Permission prompts, numbered choices, a working turn and a normal composer
        never count, and neither does the startup window, which has its own dialog handling.
        """
        if self.startup:
            return False
        tail = clean_output(self.frame)[-800:]
        squeezed = compact(tail)  # the terminal often drops spaces, so compare without them
        if PERMISSION.search(tail) or "esctocancel·tabtoamend" in squeezed or SELECTION.search(tail):
            return False
        if BUSY.search(tail) or "esctointerrupt" in squeezed or "?forshortcuts" in squeezed:
            return False
        return any(hint in squeezed for hint in MENU_HINTS)

    def answer_startup(self, now: float) -> tuple[str, ...]:
        # A dialog's selected line (for example "❯ No, exit") looks like a composer line, so a recognized dialog
        # keeps the startup phase open even when the input state does not read as blocked.
        known_dialog = startup_dialog(clean_output(self.frame), self.workspace, self.channels) is not None
        if self.startup and (
            now - self.started >= STARTUP_WINDOW or (self.input_state() != "blocked" and not known_dialog)
        ):
            self.startup = False
        if not self.startup:
            return ()
        frame = clean_output(self.frame)
        reply = startup_dialog(frame, self.workspace, self.channels)
        if reply is None and self.workspace.startswith(str(Path.home()) + "/"):
            reply = startup_dialog(frame, "~" + self.workspace[len(str(Path.home())):], self.channels)
        if reply is None:
            return ()
        dialogs, keys = reply
        if self.answered.isdisjoint(dialogs) and self.write(keys):
            self.answered.update(dialogs)
            self.frame = b""
            return dialogs
        return ()

    def write(self, data: bytes) -> bool:
        if self.eof:
            return False
        try:
            return os.write(self.fd, data) == len(data)
        except OSError as error:
            if error.errno in {errno.EIO, errno.EAGAIN}:
                return False
            raise

    def signal_group(self, signum: int) -> None:
        try:
            os.killpg(self.pid, signum)
        except ProcessLookupError:
            # The parent can request a stop before forkpty sets up the group.
            if self.exit_code is None:
                try:
                    os.kill(self.pid, signum)
                except ProcessLookupError:
                    pass

    def close(self) -> None:
        os.close(self.fd)
