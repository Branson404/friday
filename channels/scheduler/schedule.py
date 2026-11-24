"""Schedule configuration and clock-driven dispatch."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter

DEFAULT_TIMEZONE = "Asia/Kolkata"
MINUTE = timedelta(minutes=1)
LOG = logging.getLogger(__name__)
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
SLACK_CHANNEL = re.compile(r"[CGD][A-Z0-9]+")
PERMISSION_MODES = {"dontAsk", "default", "plan", "acceptEdits"}


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    run: str
    timezone: ZoneInfo
    enabled: bool
    deliver: str
    failure_deliver: str
    cron: str | None = None
    interval_minutes: int | None = None
    script: str | None = None
    workdir: str | None = None
    prompt: str | None = None
    text: str | None = None
    timeout: float = 3600
    permission_mode: str = "dontAsk"
    allowed_tools: tuple[str, ...] = ()
    model: str | None = None
    effort: str | None = None

    def summary(self) -> dict[str, Any]:
        summary = {
            "id": self.id,
            "name": self.name,
            "run": self.run,
            "timezone": self.timezone.key,
            "enabled": self.enabled,
            "deliver": self.deliver,
            "failure_deliver": self.failure_deliver,
        }
        if self.cron is not None:
            summary["cron"] = self.cron
        else:
            summary["interval_minutes"] = self.interval_minutes
        return summary


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _timezone(value: Any) -> ZoneInfo:
    if not _nonempty(value):
        raise ValueError("Expected a timezone name")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Unknown schedule timezone") from None


def _target(value: Any) -> str:
    if isinstance(value, str) and (
        value in {"dm", "home", "local", "telegram"} or SLACK_CHANNEL.fullmatch(value)
    ):
        return value
    raise ValueError("Invalid delivery target")


def _parse_job(entry: Any, default_tz: ZoneInfo) -> Job:
    if not isinstance(entry, dict):
        raise ValueError("Each job must be a mapping")
    job_id = entry.get("id")
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid job ID")

    run = entry.get("run")
    field = {"script": "script", "claude": "prompt", "session": "prompt", "tui": "text"}
    if not isinstance(run, str) or run not in field or not _nonempty(entry.get(field[run])):
        raise ValueError(f"{job_id}: expected a run type and its action")

    cron = entry.get("cron")
    interval = entry.get("interval_minutes")
    if (cron is None) == (interval is None):
        raise ValueError(f"{job_id}: specify either cron or interval_minutes")
    if cron is not None and (
        not isinstance(cron, str) or len(cron.split()) != 5 or not croniter.is_valid(cron)
    ):
        raise ValueError(f"{job_id}: invalid five-field cron expression")
    if interval is not None and (type(interval) is not int or not 0 < interval <= 525_600_000):
        raise ValueError(f"{job_id}: invalid interval_minutes")

    enabled = entry.get("enabled", True)
    name = entry.get("name", job_id)
    if type(enabled) is not bool or not _nonempty(name):
        raise ValueError(f"{job_id}: expected a name and boolean enabled flag")
    timezone = _timezone(entry["timezone"]) if "timezone" in entry else default_tz
    deliver = _target(entry.get("deliver", "dm"))
    failure_deliver = _target(entry.get("failure_deliver", "dm" if deliver == "local" else deliver))

    timeout = entry.get("timeout", 3600)
    if type(timeout) not in (int, float) or not 0 < timeout < float("inf"):
        raise ValueError(f"{job_id}: timeout must be positive and finite")
    workdir = entry.get("workdir")
    if workdir is not None and not _nonempty(workdir):
        raise ValueError(f"{job_id}: expected a workdir path")
    mode = entry.get("permission_mode", "dontAsk")
    tools = entry.get("allowed_tools", [])
    if not isinstance(mode, str) or mode not in PERMISSION_MODES:
        raise ValueError(f"{job_id}: unsupported permission_mode")
    if not isinstance(tools, list) or any(
        not _nonempty(tool) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:\([^\n\r]+\))?", tool)
        for tool in tools
    ):
        raise ValueError(f"{job_id}: invalid allowed_tools rule")
    for field in ("model", "effort"):
        if field in entry and not _nonempty(entry[field]):
            raise ValueError(f"{job_id}: expected a nonempty {field}")
    return Job(
        id=job_id,
        name=name,
        run=run,
        timezone=timezone,
        enabled=enabled,
        deliver=deliver,
        failure_deliver=failure_deliver,
        cron=cron,
        interval_minutes=interval,
        script=entry.get("script"),
        workdir=workdir,
        prompt=entry.get("prompt"),
        text=entry.get("text"),
        timeout=3600 if run == "script" else timeout,
        permission_mode=mode,
        allowed_tools=tuple(tools),
        model=entry.get("model"),
        effort=entry.get("effort"),
    )


def parse_schedule(source: str) -> tuple[dict[str, Any], dict[str, Job]]:
    document = yaml.safe_load(source)
    if document is None:
        document = {}
    if not isinstance(document, dict) or not isinstance(document.get("jobs", []), list):
        raise ValueError("Schedule must contain a jobs list")
    timezone = _timezone(document.get("timezone", DEFAULT_TIMEZONE))
    jobs: dict[str, Job] = {}
    for entry in document.get("jobs", []):
        job = _parse_job(entry, timezone)
        if job.id in jobs:
            raise ValueError(f"Duplicate job ID: {job.id}")
        jobs[job.id] = job
    return document, jobs


def atomic_write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _set_enabled(source: str, document: dict[str, Any], job_id: str, enabled: bool) -> str:
    """Update the job's YAML scalar without discarding neighboring comments."""
    root = yaml.compose(source, Loader=yaml.SafeLoader)
    if isinstance(root, yaml.MappingNode):
        for key, entries in root.value:
            if key.value != "jobs" or not isinstance(entries, yaml.SequenceNode):
                continue
            for job, node in zip(document["jobs"], entries.value, strict=True):
                if job["id"] != job_id:
                    continue
                for field, value in node.value:
                    if field.value == "enabled" and value.tag == "tag:yaml.org,2002:bool":
                        return (
                            source[:value.start_mark.index]
                            + ("true" if enabled else "false")
                            + source[value.end_mark.index:]
                        )
    # A flag can also be implicit or inherited via a YAML merge.
    header = ""
    for line in source.splitlines(keepends=True):
        if line.strip() and not line.startswith("#"):
            break
        header += line
    for job in document["jobs"]:
        if job["id"] == job_id:
            job["enabled"] = enabled
            break
    return header + yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=100)


class Scheduler:
    """Poll the current minute and retain interval phase across unrelated edits."""

    def __init__(self, path: Path, dispatch: Callable[[Job], str]) -> None:
        self.path = path
        self.dispatch = dispatch
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}
        self.source: str | None = None
        self.rejected_source: str | None = None
        self.last_minute: datetime | None = None
        self.active_from: dict[str, datetime] = {}
        self.next_interval: dict[str, datetime] = {}

    def _apply(self, source: str, jobs: dict[str, Job], now: datetime) -> None:
        minute = now.astimezone(UTC).replace(second=0, microsecond=0)
        active_from = {}
        next_interval = {}
        for job_id, job in jobs.items():
            prior = self.jobs.get(job_id)
            unchanged = prior is not None and (
                prior.cron, prior.interval_minutes, prior.timezone, prior.enabled
            ) == (job.cron, job.interval_minutes, job.timezone, job.enabled)
            active_from[job_id] = self.active_from[job_id] if unchanged else minute + MINUTE
            if job.interval_minutes is not None and job.enabled:
                next_interval[job_id] = (
                    self.next_interval[job_id] if unchanged
                    else now.astimezone(UTC) + timedelta(minutes=job.interval_minutes)
                )
        self.active_from, self.next_interval = active_from, next_interval
        self.source, self.jobs = source, jobs
        self.rejected_source = None

    def _refresh(self, now: datetime, *, force: bool = False) -> None:
        source = self.path.read_text(encoding="utf-8")
        if not force and source in (self.source, self.rejected_source):
            return
        try:
            _, jobs = parse_schedule(source)
        except (ValueError, yaml.YAMLError):
            self.rejected_source = source
            raise ValueError("Invalid schedule.yaml; kept previous schedule") from None
        self._apply(source, jobs, now)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.lock:
            return [job.summary() for job in self.jobs.values()]

    def reload(self, now: datetime) -> list[dict[str, Any]]:
        with self.lock:
            self._refresh(now, force=True)
            return [job.summary() for job in self.jobs.values()]

    def set_enabled(self, job_id: str, enabled: bool, now: datetime) -> dict[str, Any]:
        with self.lock:
            source = self.path.read_text(encoding="utf-8")
            document, jobs = parse_schedule(source)
            if job_id not in jobs:
                raise ValueError("Unknown job ID")
            if jobs[job_id].enabled != enabled:
                updated = _set_enabled(source, document, job_id, enabled)
                _, updated_jobs = parse_schedule(updated)
                if any(
                    job.enabled != (enabled if key == job_id else jobs[key].enabled)
                    for key, job in updated_jobs.items()
                ):
                    raise ValueError("YAML alias couples enabled flags; edit schedule.yaml directly")
                if self.path.read_text(encoding="utf-8") != source:
                    raise ValueError("Schedule changed during write; retry")
                atomic_write(self.path, updated)
                source, jobs = updated, updated_jobs
            self._apply(source, jobs, now)
            return jobs[job_id].summary()

    def run_now(self, job_id: str, now: datetime) -> str:
        with self.lock:
            self._refresh(now)
            job = self.jobs.get(job_id)
            if job is None:
                raise ValueError("Unknown job ID")
            if not job.enabled:
                raise ValueError("Job is disabled")
            return self.dispatch(job)

    def tick(self, now: datetime) -> None:
        with self.lock:
            try:
                self._refresh(now)
            except (OSError, ValueError):
                LOG.warning("Could not hot-reload schedule.yaml; kept previous schedule")
            now = now.astimezone(UTC)
            minute = now.replace(second=0, microsecond=0)
            if self.last_minute is None:
                self.last_minute = minute
            new_minute = minute > self.last_minute
            if new_minute:
                self.last_minute = minute
            for job in self.jobs.values():
                if not job.enabled:
                    continue
                if job.cron is not None:
                    if not new_minute or minute < self.active_from[job.id]:
                        continue
                    local = minute.astimezone(job.timezone).replace(tzinfo=None)
                    if not croniter.match(job.cron, local):
                        continue
                else:
                    due = self.next_interval[job.id]
                    if now < due:
                        continue
                    interval = timedelta(minutes=job.interval_minutes)
                    skipped, lateness = divmod(now - due, interval)
                    self.next_interval[job.id] = due + (skipped + 1) * interval
                    if lateness >= MINUTE:
                        continue
                self.dispatch(job)
