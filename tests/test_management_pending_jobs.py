from __future__ import annotations

import json
import time
from collections import Counter
from copy import deepcopy

import pytest
from starlette.requests import Request

from webcodex.config import ManagementSource
from webcodex.management import Management, execution_freshness
from webcodex.management_sources import Sources, SourceUnavailable, priority
from webcodex.store import INTERNAL_OBSERVATION_PREFIXES

pytest_plugins = ["test_task_liveness"]


def add_pending_jobs(store, task, statuses, *, group="synthetic", request_prefix="synthetic:"):
    with store.db:
        store.db.executemany(
            "INSERT INTO jobs(id,task_id,owner,runner,project,binding,tool,arguments,status,"
            "request_id,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    f"{group}-{index}",
                    task["id"],
                    task["owner"],
                    task["runner"],
                    task["project"],
                    task["binding"],
                    "read_file",
                    "{}",
                    status,
                    f"{request_prefix}{group}-{index}",
                    100.0 + index,
                    100.0 + index,
                )
                for index, status in enumerate(statuses)
            ],
        )


def state_request(source, state):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/manage/sources/" + source,
            "query_string": ("state=" + state).encode(),
            "state": {"owner": "owner"},
            "path_params": {"source_id": source},
        }
    )


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("queued", "pending_approval"),
        ("running", "pending_approval"),
        ("pending_approval", "queued"),
        ("pending_approval", "running"),
    ],
)
async def test_complete_pending_job_counts_survive_the_detail_limit(
    activity_service, monkeypatch, first, last
):
    service, task = activity_service
    statuses = [first] * 100 + [last]
    add_pending_jobs(service.store, task, statuses)
    add_pending_jobs(
        service.store,
        task,
        ["queued", "running", "pending_approval"],
        group="observation",
        request_prefix=INTERNAL_OBSERVATION_PREFIXES[0],
    )
    management = Management(service)
    view = management.describe(task)
    expected = dict.fromkeys(("queued", "running", "pending_approval"), 0)
    expected.update(Counter(statuses))
    assert len(view["jobs"]) == 100
    assert {job["status"] for job in view["jobs"]} == {first}
    assert view["liveness"]["work"]["job_counts"] == expected
    assert view["liveness"]["work"]["pending_count"] == 101
    assert view["liveness"]["work"]["running_count"] == 0
    assert view["state"] == "observing"
    assert priority(view) == 0

    manager = Sources(management)
    service.config.clients["owner"].management_sources["remote"] = ManagementSource(
        url="https://remote.example", token="synthetic-source-token-" * 3
    )

    async def remote_catalog(owner, source_id):
        assert (owner, source_id) == ("owner", "remote")
        return {
            "tasks": [deepcopy(view)],
            "runners": [{"id": "local", "online": True, "last_seen": time.time()}],
            "observed_at": time.time(),
        }

    monkeypatch.setattr(manager, "remote_catalog", remote_catalog)
    try:
        for source in ("local", "remote"):
            for state in ("active", "attention"):
                response = await manager.state(state_request(source, state))
                assert response.status_code == 200
                data = json.loads(response.body)
                assert [row["id"] for row in data["tasks"]] == [task["id"]]
                assert data["tasks"][0]["liveness"]["work"]["job_counts"] == expected
                assert data["scope_counts"] == {
                    "unfinished": 1,
                    "attention": 1,
                    "active": 1,
                    "unconfirmed": 0,
                }
    finally:
        await manager.close()


def test_no_pending_jobs_have_explicit_zero_counts(activity_service):
    service, task = activity_service
    work = Management(service).describe(task)["liveness"]["work"]
    assert work["job_counts"] == {"queued": 0, "running": 0, "pending_approval": 0}
    assert work["pending_count"] == 0


@pytest.mark.parametrize(
    ("jobs", "state", "expected_state", "expected_priority"),
    [
        ([{"status": "queued"}], "ready", "observing", 0),
        ([{"status": "running"}], "ready", "observing", 0),
        ([{"status": "pending_approval"}], "ready", "pending_approval", 1),
        ([], "pending_approval", "pending_approval", 1),
    ],
)
def test_legacy_sources_keep_pending_classification(jobs, state, expected_state, expected_priority):
    task = {
        "status": "active",
        "state": state,
        "runner_online": True,
        "jobs": jobs,
        "processes": [],
        "liveness": {"work": {"pending_count": len(jobs)}},
    }
    view = execution_freshness(task, now=1000)
    assert view["state"] == expected_state
    assert priority(view) == expected_priority
    assert "job_counts" not in view["liveness"]["work"]


@pytest.mark.parametrize(
    "counts",
    [
        [],
        {"queued": 1, "running": 0},
        {"queued": -1, "running": 0, "pending_approval": 0},
        {"queued": 1.5, "running": 0, "pending_approval": 0},
    ],
)
def test_remote_job_counts_reject_invalid_current_counts(counts):
    task = {
        "id": "synthetic",
        "title": "Pending jobs",
        "runner": "local",
        "project": "project",
        "status": "active",
        "updated": 1,
        "liveness": {"work": {"job_counts": counts}},
    }
    with pytest.raises(SourceUnavailable, match="工作狀態"):
        Sources.validate_remote_task(task)


@pytest.mark.parametrize(
    ("exit_code", "display_status"),
    [(0, "completed"), (1, "failed"), (-9, "failed"), (None, "completed")],
)
def test_nonzero_completed_process_is_failed_without_changing_task_state(exit_code, display_status):
    process = {
        "process_id": "synthetic-process",
        "status": "completed",
        "exit_code": exit_code,
        "observed_at": 999,
    }
    original = {
        "status": "active",
        "state": "ready",
        "runner_online": True,
        "processes": [dict(process)],
        "outputs": [{**process, "output": "synthetic output"}],
        "jobs": [],
        "liveness": {"work": {"running_count": 0, "pending_count": 0}},
    }
    view = execution_freshness(original, now=1000)
    for field in ("processes", "outputs"):
        assert view[field][0]["status"] == "completed"
        assert view[field][0]["exit_code"] == exit_code
        assert view[field][0]["display_status"] == display_status
        assert "display_status" not in original[field][0]
    assert view["state"] == "ready"
    assert priority(view) == 2
