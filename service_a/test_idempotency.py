import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

from main import JOBS, consume_event


def test_duplicate_job_completed_does_not_change_state():
    JOBS.clear()
    JOBS["job-1"] = {"status": "ACCEPTED", "result": None, "title": "test"}

    event = {"id": "job-1", "result": "done", "completedAt": "2026-01-01T00:00:00"}

    consume_event(event)
    first = dict(JOBS["job-1"])

    consume_event(event)
    second = dict(JOBS["job-1"])

    assert first == second
    assert second["status"] == "DONE"