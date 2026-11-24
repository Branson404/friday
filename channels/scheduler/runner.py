"""Run scheduled actions and route their results."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.request import Request, urlopen

from channels.telegram.api import TelegramAPI, TelegramTools, owner_id, redactor

from .schedule import Job

BIN = str(Path(__file__).resolve().parents[2] / "bin")
if BIN not in sys.path:
    sys.path.insert(0, BIN)

from friday_config import load_runtime
from friday_providers import CodexSettings, codex_agent_message, codex_exec_command, validate_codex

LOG = logging.getLogger(__name__)
OWNER_DM = os.environ.get("SLACK_OWNER_DM", "").strip() or "D0OWNERDM"
SILENCE_MARKERS = {"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY"}
TOKEN_PATTERN = re.compile(r"\b(?:xox[baprs]-|xapp-|sk-ant-)[A-Za-z0-9_-]+|[0-9]{6,}:[A-Za-z0-9_-]{30,}")
SECRETS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def oauth_token(root: Path) -> str:
    """Claude token for `claude -p` jobs.

    Claude Code (CLAUDE_CODE_MCP_ALLOWLIST_ENV=1) hands this MCP server an empty token, so when the
    environment value is empty read it from config/claude.env, as the supervisor does. Only the
    `claude -p` child receives it; output is redacted by TOKEN_PATTERN.
    """
    value = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if value:
        return value
    try:
        path = root / "config" / "claude.env"
        if path.is_symlink() or not path.is_file():
            return ""
        for line in path.read_text(encoding="utf-8").splitlines():
            key, _, raw = line.strip().removeprefix("export ").partition("=")
            if key.strip() == "CLAUDE_CODE_OAUTH_TOKEN":
                parts = shlex.split(raw, comments=True)
                return parts[0] if len(parts) == 1 else ""
    except (OSError, ValueError):
        pass
    return ""


def script_is_silent(output: str) -> bool:
    lines = output.strip().splitlines()
    if not lines:
        return True
    try:
        gate = json.loads(lines[-1])
    except ValueError:
        return False
    return isinstance(gate, dict) and gate.get("wakeAgent") is False


def agent_is_silent(output: str) -> bool:
    lines = output.strip().splitlines()
    return not lines or any(line.strip().upper() in SILENCE_MARKERS for line in (lines[0], lines[-1]))


def watchdog_alert(name: str, output: str, time_stamp: str) -> str:
    return f"⚠ Cron watchdog '{name}' script failed\n\n{output}\n\nTime: {time_stamp}"


def claude_command(job: Job) -> list[str]:
    # --tools selects available tool families; --allowedTools preapproves specific calls.
    families = list(dict.fromkeys(rule.split("(", 1)[0] for rule in job.allowed_tools))
    if "Edit" in families and "Write" not in families:
        families.append("Write")
    command = [
        "claude", "-p", job.prompt,
        "--model", "claude-sonnet-5-5", "--effort", "high",
        "--setting-sources", "project,local", "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
        "--permission-mode", job.permission_mode, "--tools", ",".join(families),
    ]
    if job.allowed_tools:
        command.extend(["--allowedTools", *job.allowed_tools])
    return command


def scheduled_codex_command(root: Path, job: Job, defaults: CodexSettings) -> list[str]:
    settings = CodexSettings(job.model or defaults.model, job.effort or defaults.effort)
    validate_codex(settings.model, settings.effort)
    can_write = any(rule.split("(", 1)[0] in {"Edit", "Write"} for rule in job.allowed_tools)
    return codex_exec_command(
        "codex", root, settings, job.prompt, sandbox="workspace-write" if can_write else "read-only",
    )


def codex_final_message(stdout: str) -> str:
    answer = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (message := codex_agent_message(event)) is not None:
            answer = message
    return answer


def slack_request(method: str, body: dict[str, Any]) -> dict[str, Any]:
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise RuntimeError("SLACK_BOT_TOKEN is missing")
    request = Request(
        f"https://slack.com/api/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=10) as response:
        result = json.load(response)
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError(f"Slack rejected {method}")
    return result


def post_to_slack(channel: str, text: str) -> None:
    for offset in range(0, len(text), 3500):
        slack_request("chat.postMessage", {
            "channel": channel,
            "text": text[offset:offset + 3500],
            "unfurl_links": False,
            "unfurl_media": False,
        })


def post_to_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")
    owner = owner_id(os.environ.get("TELEGRAM_ALLOWED_USERS", ""))
    TelegramTools(TelegramAPI(token), owner, redactor(os.environ)).send_telegram_message(text)


def type_in_tui(path: Path, text: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(str(path))
        client.sendall((json.dumps({"cmd": "type", "text": text}) + "\n").encode("utf-8"))
        with client.makefile("rb") as reader:
            response = json.loads(reader.readline(65536))
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise RuntimeError("Supervisor rejected type command")


@dataclass(frozen=True)
class Outcome:
    ok: bool
    output: str
    error: str = ""


class JobRunner:
    def __init__(
        self,
        root: Path,
        offline: bool,
        notify: Callable[[str, dict[str, str]], None],
        post: Callable[[str, str], None] = post_to_slack,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.root = root.resolve()
        self.offline = offline
        self.notify = notify
        self.post = post
        self.now = now
        slack_enabled = os.environ.get("FRIDAY_SLACK_ENABLED")
        self.slack_enabled = slack_enabled == "1" if slack_enabled is not None else (
            bool(os.environ.get("SLACK_BOT_TOKEN")) or not os.environ.get("TELEGRAM_BOT_TOKEN")
        )
        self.stopping = threading.Event()
        self.worker_lock = threading.Lock()
        self.workers: set[threading.Thread] = set()

    @staticmethod
    def _redact(text: str) -> str:
        secrets = [os.environ.get(key) for key in SECRETS]
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        return TOKEN_PATTERN.sub("[REDACTED]", text)

    @staticmethod
    def _inside(base: Path, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(base):
            raise ValueError("Path escapes its workspace directory")
        return resolved

    def _workspace_path(self, path: str) -> Path:
        return self._inside(self.root, self.root / Path(path).expanduser())

    def _prepare_claude_profile(self) -> Path:
        directory = self._workspace_path(os.environ.get("CLAUDE_CONFIG_DIR") or "runtime/scheduler-claude")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / ".claude.json"
        # Lock a stable inode so concurrent jobs serialize the merge across replacements.
        lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._merge_claude_trust(path)
        finally:
            os.close(lock)
        return directory

    def _merge_claude_trust(self, path: Path) -> None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            profile, mode = {}, None
        else:
            with os.fdopen(fd, encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Claude profile must be a regular file")
                profile, mode = json.load(stream), stat.S_IMODE(info.st_mode)

        if not isinstance(profile, dict):
            raise ValueError("Claude profile must be a JSON object")
        projects = profile.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise ValueError("Claude profile projects must be an object")
        project = projects.setdefault(str(self.root), {})
        if not isinstance(project, dict):
            raise ValueError("Claude profile workspace entry must be an object")
        if (
            mode == 0o600
            and profile.get("hasCompletedOnboarding") is True
            and project.get("hasTrustDialogAccepted") is True
        ):
            return
        profile["hasCompletedOnboarding"] = True
        project["hasTrustDialogAccepted"] = True

        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".claude-profile-")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(profile, stream, indent=2)
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _deliver(self, target: str, output: str) -> None:
        if target == "local" or self.offline or self.stopping.is_set():
            return
        output = self._redact(output)
        if target == "telegram" or (target == "dm" and not self.slack_enabled):
            post_to_telegram(output)
            return
        channel = target
        if target == "dm":
            channel = os.environ.get("SLACK_OWNER_DM", "").strip()
            owner = os.environ.get("SLACK_ALLOWED_USERS", "").strip()
            if not channel:
                channel = slack_request("conversations.open", {"users": owner})["channel"]["id"] if owner else OWNER_DM
        elif target == "home":
            channel = os.environ.get("SLACK_HOME_CHANNEL")
        if not channel:
            raise RuntimeError("SLACK_HOME_CHANNEL is missing")
        self.post(channel, output)

    def _record(self, job: Job, **fields: Any) -> None:
        path = self._workspace_path("runtime/sched_outbox.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            key: self._redact(value) if isinstance(value, str) else value for key, value in fields.items()
        }
        record = {"action": job.run, "job_id": job.id, "deliver": job.deliver, **payload}
        with path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _archive(self, job: Job, outcome: Outcome) -> None:
        directory = self._workspace_path(f"data/state/job_runs/{job.id}")
        directory.mkdir(parents=True, exist_ok=True)
        stamp = self.now().astimezone(UTC)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False,
            prefix=f"{stamp:%Y%m%dT%H%M%S%fZ}-", suffix=".json",
        ) as handle:
            json.dump({
                "time": stamp.isoformat(), "ok": outcome.ok,
                "output": outcome.output, "error": outcome.error,
            }, handle, ensure_ascii=False)
            handle.write("\n")

    def start(self, job: Job) -> str:
        with self.worker_lock:
            if self.stopping.is_set():
                return "stopping"
            directory = self._workspace_path("runtime/sched_locks")
            directory.mkdir(parents=True, exist_ok=True)
            path = self._inside(directory, directory / f"{job.id}.lock")
            lease = path.open("ab")
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lease.close()
                return "already_running"
            except OSError:
                lease.close()
                raise
            thread = threading.Thread(
                target=self._run, args=(job, lease), name=f"schedule-{job.id}", daemon=True,
            )
            self.workers.add(thread)
            try:
                thread.start()
            except RuntimeError:
                self.workers.remove(thread)
                lease.close()
                raise
            return "started"

    def _run(self, job: Job, lease: BinaryIO) -> None:
        try:
            self._execute(job)
        except Exception as exc:
            # Child commands, prompts, API errors, and captured text can contain credentials.
            LOG.error("Scheduled job %s could not finish (%s)", job.id, type(exc).__name__)
        finally:
            lease.close()
            with self.worker_lock:
                self.workers.discard(threading.current_thread())

    def close(self) -> None:
        with self.worker_lock:
            self.stopping.set()
            threads = list(self.workers)
        for thread in threads:
            thread.join()

    def _execute(self, job: Job) -> None:
        if self.stopping.is_set():
            return
        if job.run == "session":
            meta = {"source": "scheduler", "job_id": job.id}
            if self.offline:
                self._record(job, content=job.prompt, meta=meta)
            self.notify(self._redact(job.prompt), meta)
            return
        if self.offline:
            field = {"script": "script", "claude": "prompt", "tui": "text"}[job.run]
            self._record(job, **{field: getattr(job, field)})
            return
        if job.run == "tui":
            try:
                type_in_tui(self._workspace_path("runtime/ctl.sock"), job.text)
            except (OSError, ValueError, RuntimeError):
                self._deliver(job.failure_deliver, f"⚠ Scheduled job '{job.name}' could not reach the TUI.")
            return

        try:
            outcome = self._run_process(job)
        except (OSError, ValueError) as exc:
            outcome = Outcome(False, "", f"Could not start {job.run} ({type(exc).__name__})")
        if self.stopping.is_set():
            return
        if job.run == "claude" or job.deliver == "local":
            try:
                self._archive(job, outcome)
            except (OSError, ValueError) as exc:
                LOG.error("Could not archive scheduled job %s (%s)", job.id, type(exc).__name__)
        if not outcome.ok:
            stamp = self.now().astimezone(job.timezone).strftime("%Y-%m-%d %H:%M:%S")
            if job.run == "script":
                alert = watchdog_alert(job.name, outcome.error, stamp)
            else:
                alert = f"⚠ Cron job '{job.name}' failed\n\n{outcome.error}\n\nTime: {stamp}"
            LOG.warning("Scheduled job %s failed", job.id)
            self._deliver(job.failure_deliver, alert)
        else:
            silent = script_is_silent if job.run == "script" else agent_is_silent
            if not silent(outcome.output):
                self._deliver(job.deliver, outcome.output)

    def _run_process(self, job: Job) -> Outcome:
        # The supervisor supplies the OAuth token. Channel credentials stay in the scheduler.
        keys = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ", "TMPDIR")
        use_codex = False
        label = job.run.capitalize()
        if job.run == "script":
            scripts = self._workspace_path("scripts")
            relative = Path(job.script)
            if relative.is_absolute():
                raise ValueError("Script path must be relative to scripts/")
            path = self._inside(scripts, scripts / relative)
            cwd = self._workspace_path(job.workdir) if job.workdir else path.parent
            if not cwd.is_dir():
                cwd = path.parent
            argv = [sys.executable, str(path)]
        else:
            runtime = load_runtime(self.root / "config/runtime.json")
            cwd = self.root
            use_codex = runtime.provider == "codex"
            if use_codex:
                argv = scheduled_codex_command(self.root, job, runtime.codex)
                label = "Codex"
            else:
                argv = claude_command(job)
                keys += ("CLAUDE_CODE_OAUTH_TOKEN", "MCP_PROTOCOL_NEGOTIATION")
        env = {key: os.environ[key] for key in keys if key in os.environ}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if job.run == "claude" and not use_codex:
            env["CLAUDE_CONFIG_DIR"] = str(self._prepare_claude_profile())
            token = oauth_token(self.root)
            if token:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        deadline = time.monotonic() + job.timeout
        with subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if use_codex else subprocess.PIPE, start_new_session=True,
        ) as process:
            while True:
                remaining = deadline - time.monotonic()
                if self.stopping.is_set() or remaining <= 0:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    # Avoid waiting on pipes inherited by a descendant in another session.
                    process.stdout.close()
                    if process.stderr is not None:
                        process.stderr.close()
                    return Outcome(False, "", f"{label} timed out after {job.timeout:g}s")
                try:
                    stdout, stderr = process.communicate(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        output = stdout.decode("utf-8", "replace")
        if use_codex:
            if process.returncode:
                return Outcome(False, "", f"Codex exited with code {process.returncode}")
            return Outcome(True, self._redact(codex_final_message(output)))
        output = self._redact(output)
        if process.returncode == 0:
            return Outcome(True, output)
        details = [f"{label} exited with code {process.returncode}"]
        err = self._redact(stderr.decode("utf-8", "replace")).strip()
        if err:
            details.append(f"stderr:\n{err}")
        if output.strip():
            details.append(f"stdout:\n{output.strip()}")
        return Outcome(False, output, "\n".join(details))
