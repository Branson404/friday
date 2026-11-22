from pathlib import Path

import pytest

from channels.scheduler.schedule import parse_schedule

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_schedule_has_two_disabled_session_jobs():
    document, jobs = parse_schedule((ROOT / "config/schedule.yaml").read_text(encoding="utf-8"))
    assert document["timezone"] == "UTC"
    assert {job_id: job.cron for job_id, job in jobs.items()} == {
        "daily-brief": "0 8 * * *",
        "weekly-review": "0 18 * * 5",
    }
    for job_id, job in jobs.items():
        assert job.timezone.key == "UTC"
        assert job.enabled is False
        assert job.run == "session"
        assert job.deliver == "dm"
        assert job.prompt == f"Run the {job_id} routine from the mission-loop skill."


def test_schedule_rejects_bypass_permissions():
    with pytest.raises(ValueError, match="permission_mode"):
        parse_schedule("""
jobs:
  - id: dangerous
    run: claude
    cron: '* * * * *'
    prompt: status
    permission_mode: bypassPermissions
""")
