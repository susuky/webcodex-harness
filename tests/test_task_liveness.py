import asyncio
import json
import sqlite3
import time

import pytest

from webcodex.config import Client, ServerConfig
from webcodex.continuation import fingerprint
from webcodex.management import Management
from webcodex.server import Service
from webcodex.store import Store, new_id

pytest_plugins = ["test_harness"]


@pytest.fixture
def activity_service(tmp_path):
    service = Service(
        ServerConfig(
            state_dir=tmp_path / "state",
            admin_token="a" * 40,
            clients={
                owner: Client(token=token * 40, projects=["local/project"], approval_required=set())
                for owner, token in [("owner", "c"), ("other", "d")]
            },
            runners={"local": "r" * 40},
        )
    )
    service.store.register("local", "instance", {"project": "b" * 64})
    task = service.store.create_task("owner", "local/project", "Activity")
    try:
        yield service, task
    finally:
        service.store.close()
        service.diagnostics.close()


async def test_mcp_and_http_activity_exclude_card_polling_and_payloads(harness):
    service = harness.app.state.service
    secret = "private-prompt-consume_token-and-request-payload"
    async with harness.mcp() as client:
        created = await client.call_tool(
            "task_create",
            {"project": "local/project", "title": secret},
            meta={"openai/session": "chat"},
        )
        assert not created.isError
        task_id = created.structuredContent["id"]
        window = fingerprint("window\0chat")
        previous = service.store.tool_activity(task_id, window)
        assert previous["tool"] == "task_create" and previous["outcome"] == "returned"
        assert previous["finished_at"] >= previous["started_at"]
        task = service.store.task(task_id, "owner")
        assert service.task_presentation(task, window)["progress"]["last_job_update"] is None
        running = service.store.enqueue(task, "exec_command", {}, "observed-process", 100)
        instance = service.store.one("SELECT instance FROM runners WHERE id='local'")["instance"]
        service.store.claim("local", instance, 1)
        service.store.complete(
            "local",
            running["job_id"],
            instance,
            "succeeded",
            {"process_id": "observed-process", "status": "running"},
        )
        observed_at = time.time()
        with service.store.db:
            service.store.db.execute(
                "UPDATE jobs SET updated=? WHERE id=?", (observed_at, running["job_id"])
            )
            service.store.db.execute(
                "UPDATE process_states SET observed_at=? WHERE job_id=?",
                (observed_at, running["job_id"]),
            )
        view = {"task_id": task_id, "view_id": "1" * 32}
        bound = await client.call_tool(
            "task_app", {**view, "action": "bind"}, meta={"openai/session": "chat"}
        )
        view["generation"] = bound.structuredContent["control"]["generation"]
        assert bound.structuredContent["progress"]["last_job_update"] == observed_at
        assert bound.structuredContent["progress"]["liveness"]["conversation"] == previous
        assert bound.structuredContent["progress"]["liveness"]["work"] == {
            "running_count": 1,
            "pending_count": 0,
            "observed_at": observed_at,
        }
        review = await client.call_tool("task_review", {"task_id": task_id})
        assert not review.isError
        state = await client.call_tool(
            "task_app", {**view, "action": "state"}, meta={"openai/session": "chat"}
        )
        assert (
            state.structuredContent["progress"]["last_job_update"]
            == service.store.task_activity(task)["last_job_update"]
        )
        liveness = state.structuredContent["progress"]["liveness"]
        assert liveness["conversation"] == previous
        assert liveness["operation"] == "建立任務"
        assert (
            liveness["observed_at"]
            >= bound.structuredContent["progress"]["liveness"]["observed_at"]
        )
        assert liveness["runner_last_seen"] > 0
        assert secret not in json.dumps(liveness) and "trace_id" not in json.dumps(liveness)
    async with harness.http() as client:
        response = await client.post(
            "/api/call", json={"name": "task_get", "arguments": {"task_id": task_id}}
        )
        assert response.status_code == 200
        assert "liveness" in response.json()["progress"]
    assert service.store.tool_activity(task_id, window) == previous
    async with harness.mcp() as client:
        other = await client.call_tool(
            "task_get", {"task_id": task_id}, meta={"openai/session": "other-chat"}
        )
        assert not other.isError
        state = await client.call_tool(
            "task_app", {**view, "action": "state"}, meta={"openai/session": "chat"}
        )
        assert state.structuredContent["progress"]["liveness"]["conversation"] == previous
        assert (
            service.store.tool_activity(task_id, fingerprint("window\0other-chat"))["tool"]
            == "task_get"
        )
        assert service.store.tool_activity(task_id, fingerprint("window\0unseen-chat")) is None
    assert service.store.one("SELECT count(*) AS count FROM task_tool_activity")["count"] == 2


@pytest.mark.parametrize("window", [None, "1" * 64])
def test_legacy_activity_migration_preserves_each_conversation(activity_service, window):
    service, task = activity_service
    store = service.store
    trace = new_id()
    with store.db:
        store.db.execute("DROP TABLE task_tool_activity")
        store.db.execute(
            "CREATE TABLE task_tool_activity (task_id TEXT PRIMARY KEY REFERENCES tasks(id),"
            "trace_id TEXT NOT NULL,tool TEXT NOT NULL,started_at REAL NOT NULL,"
            "finished_at REAL,outcome TEXT NOT NULL,window_hash TEXT)"
        )
        store.db.execute(
            "INSERT INTO task_tool_activity VALUES (?,?,?,1,2,'returned',?)",
            (task["id"], trace, "read_file", window),
        )
    previous = {"tool": "read_file", "started_at": 1.0, "finished_at": 2.0, "outcome": "returned"}
    directory = service.config.state_dir
    migrated = Store(directory)
    try:
        assert migrated.tool_activity(task["id"], window) == previous
        other_window = "2" * 64
        migrated.start_tool_activity(task["id"], new_id(), "task_get", 3, window=other_window)
        assert migrated.tool_activity(task["id"], window) == previous
        assert migrated.tool_activity(task["id"], other_window)["outcome"] == "running"
    finally:
        migrated.close()
    restored = Store(directory)
    try:
        assert restored.tool_activity(task["id"], window) == previous
        assert restored.tool_activity(task["id"], other_window)["tool"] == "task_get"
        assert restored.one("SELECT count(*) AS count FROM task_tool_activity")["count"] == 2
    finally:
        restored.close()


async def test_mcp_request_is_visible_while_running_then_finishes(harness, monkeypatch):
    service = harness.app.state.service
    task = service.store.create_task("owner", "local/project", "Running")
    window = fingerprint("window\0chat")
    original = service.call
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(owner, name, arguments, *, window=None):
        if name == "task_get":
            entered.set()
            await release.wait()
        return await original(owner, name, arguments, window=window)

    monkeypatch.setattr(service, "call", blocked)
    async with harness.mcp() as client:
        request = asyncio.create_task(
            client.call_tool("task_get", {"task_id": task["id"]}, meta={"openai/session": "chat"})
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            running = service.task_presentation(task, window)["progress"]["liveness"][
                "conversation"
            ]
            assert running["tool"] == "task_get" and running["outcome"] == "running"
            assert running["finished_at"] is None
            release.set()
            assert not (await request).isError
            finished = service.task_presentation(task, window)["progress"]["liveness"][
                "conversation"
            ]
            assert finished["outcome"] == "returned"
            assert finished["started_at"] == running["started_at"]
            assert finished["finished_at"] >= running["started_at"]
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["returned", "error", "cancelled"])
async def test_request_outcomes_remain_observable(activity_service, monkeypatch, outcome):
    service, task = activity_service
    window = fingerprint("window\0chat")

    async def complete(owner, name, arguments, *, window=None):
        if outcome == "error":
            raise ValueError("private payload")
        if outcome == "cancelled":
            raise asyncio.CancelledError("private payload")
        return {"status": "succeeded"}

    monkeypatch.setattr(service, "call", complete)
    request = service.traced_call(
        "owner", "task_get", {"task_id": task["id"]}, window=window, track_activity=True
    )
    if outcome == "error":
        with pytest.raises(ValueError, match="private payload"):
            await request
    elif outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await request
    else:
        await request
    observed = service.task_presentation(task, window)["progress"]["liveness"]["conversation"]
    assert observed["outcome"] == outcome and observed["finished_at"] >= observed["started_at"]
    assert set(observed) == {"tool", "started_at", "finished_at", "outcome"}
    assert "private payload" not in json.dumps(observed)


async def test_returned_tool_error_is_distinct_from_a_failed_process(activity_service, monkeypatch):
    service, task = activity_service

    async def complete(owner, name, arguments, *, window=None):
        return {"status": "succeeded", "result": {"status": "failed", "exit_code": 1}}

    monkeypatch.setattr(service, "call", complete)
    await service.traced_call("owner", "task_get", {"task_id": task["id"]}, track_activity=True)
    assert service.store.tool_activity(task["id"])["outcome"] == "returned"

    async def rejected(owner, name, arguments, *, window=None):
        return {"status": "failed", "result": {"error": "private error"}}

    monkeypatch.setattr(service, "call", rejected)
    await service.traced_call("owner", "task_get", {"task_id": task["id"]}, track_activity=True)
    assert service.store.tool_activity(task["id"])["outcome"] == "error"


@pytest.mark.parametrize("tool", ["task_get", "job_get", "job_cancel"])
async def test_foreign_owner_and_revoked_project_cannot_change_activity(activity_service, tool):
    service, task = activity_service
    job = service.store.enqueue(task, "workspace_info", {}, "pending", 100)
    await service.traced_call("owner", "task_events", {"task_id": task["id"]}, track_activity=True)
    previous = service.store.tool_activity(task["id"])
    arguments = {"task_id": task["id"]} if tool == "task_get" else {"job_id": job["job_id"]}
    with pytest.raises(ValueError, match="not found"):
        await service.traced_call("other", tool, arguments, track_activity=True)
    assert service.store.tool_activity(task["id"]) == previous
    service.config.clients["owner"].projects = []
    with pytest.raises(ValueError, match="not authorized"):
        await service.traced_call("owner", tool, arguments, track_activity=True)
    assert service.store.tool_activity(task["id"]) == previous


@pytest.mark.parametrize("tool", ["job_get", "job_cancel"])
async def test_job_only_requests_are_associated_with_the_owned_task(activity_service, tool):
    service, task = activity_service
    job = service.store.enqueue(task, "workspace_info", {}, "pending", 100)
    await service.traced_call("owner", tool, {"job_id": job["job_id"]}, track_activity=True)
    observed = service.store.tool_activity(task["id"])
    assert observed["tool"] == tool and observed["finished_at"] is not None
    assert service.store.one("SELECT count(*) AS count FROM task_tool_activity")["count"] == 1


@pytest.mark.parametrize("older_first", [False, True])
async def test_older_parallel_completion_cannot_replace_newer_activity(
    activity_service, monkeypatch, older_first
):
    service, task = activity_service
    original = service.call
    entered = {tool: asyncio.Event() for tool in ["task_get", "task_events"]}
    release = {tool: asyncio.Event() for tool in entered}
    monkeypatch.setattr(time, "time", lambda: 1700000000.0)

    async def blocked(owner, name, arguments, *, window=None):
        entered[name].set()
        await release[name].wait()
        return await original(owner, name, arguments, window=window)

    monkeypatch.setattr(service, "call", blocked)
    context = {"trace_id": "1" * 32}
    older = asyncio.create_task(
        service.traced_call(
            "owner",
            "task_get",
            {"task_id": task["id"]},
            diagnostic_context=context,
            track_activity=True,
        )
    )
    newer = None
    try:
        await asyncio.wait_for(entered["task_get"].wait(), 5)
        newer = asyncio.create_task(
            service.traced_call(
                "owner",
                "task_events",
                {"task_id": task["id"]},
                diagnostic_context=context,
                track_activity=True,
            )
        )
        await asyncio.wait_for(entered["task_events"].wait(), 5)
        latest = service.store.tool_activity(task["id"])
        assert latest["tool"] == "task_events" and latest["started_at"] == 1700000000.0
        if older_first:
            release["task_get"].set()
            await older
            assert service.store.tool_activity(task["id"]) == latest
        release["task_events"].set()
        await newer
        finished = service.store.tool_activity(task["id"])
        release["task_get"].set()
        await older
        assert service.store.tool_activity(task["id"]) == finished
        assert finished["tool"] == "task_events" and finished["outcome"] == "returned"
    finally:
        for event in release.values():
            event.set()
        await asyncio.gather(older, return_exceptions=True)
        if newer:
            await asyncio.gather(newer, return_exceptions=True)


@pytest.mark.parametrize("interleaved", [False, True])
@pytest.mark.parametrize("frozen", [False, True])
async def test_new_workspace_result_is_linked_without_overwriting_a_newer_request(
    activity_service, monkeypatch, interleaved, frozen
):
    service, _ = activity_service
    original = service.call
    entered, release = asyncio.Event(), asyncio.Event()
    if frozen:
        monkeypatch.setattr(time, "time", lambda: 1700000000.0)

    async def workspace(owner, name, arguments, *, window=None):
        if name == "workspace_info":
            entered.set()
            await release.wait()
            return {"task_id": arguments["task_id"], "status": "succeeded", "result": {}}
        return await original(owner, name, arguments, window=window)

    monkeypatch.setattr(service, "call", workspace)
    request = asyncio.create_task(
        service.traced_call(
            "owner",
            "work_on_project",
            {"project": "local/project", "title": "Workspace", "request_id": "workspace"},
            track_activity=True,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task = service.store.one("SELECT * FROM tasks WHERE request_id='workspace'")
        if interleaved:
            await service.traced_call(
                "owner", "task_events", {"task_id": task["id"]}, track_activity=True
            )
        release.set()
        assert (await request)["task"]["id"] == task["id"]
        observed = service.store.tool_activity(task["id"])
        assert observed["tool"] == ("task_events" if interleaved else "work_on_project")
        assert observed["outcome"] == "returned"
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)


async def test_server_reconstruction_marks_only_running_requests_interrupted(activity_service):
    service, task = activity_service
    await service.traced_call("owner", "task_events", {"task_id": task["id"]}, track_activity=True)
    finished = service.store.tool_activity(task["id"])
    unfinished = service.store.create_task("owner", "local/project", "Unfinished")
    window = fingerprint("window\0chat")
    service.store.start_tool_activity(
        unfinished["id"], new_id(), "read_process", time.time(), window=window
    )
    config = service.config
    service.store.close()
    service.diagnostics.close()
    restored = Service(config)
    try:
        assert restored.store.tool_activity(task["id"]) == finished
        interrupted = restored.task_presentation(unfinished, window)["progress"]["liveness"][
            "conversation"
        ]
        assert interrupted["outcome"] == "interrupted"
        assert interrupted["finished_at"] >= interrupted["started_at"]
        assert restored.store.one("SELECT count(*) AS count FROM task_tool_activity")["count"] == 2
    finally:
        restored.store.close()
        restored.diagnostics.close()


def test_liveness_exposes_runner_observation_without_a_conversation(activity_service):
    service, task = activity_service
    first = service.task_presentation(task)["progress"]["liveness"]
    assert first["conversation"] is None and first["runner_last_seen"] > 0
    assert first["operation"] is None
    assert first["work"] == {"running_count": 0, "pending_count": 0, "observed_at": None}
    service.store.enqueue(task, "workspace_info", {}, "pending", 100)
    assert service.task_presentation(task)["progress"]["liveness"]["work"]["pending_count"] == 1
    with service.store.db:
        service.store.db.execute("DELETE FROM runners")
    latest = service.task_presentation(task)["progress"]["liveness"]
    assert latest["conversation"] is None and latest["runner_last_seen"] is None
    assert latest["observed_at"] >= first["observed_at"]


async def test_card_progress_omits_execution_payloads_but_model_retains_them(
    activity_service, monkeypatch
):
    service, task = activity_service
    store = service.store
    job = store.enqueue(task, "exec_command", {}, "large-output", 100)
    store.claim("local", "instance", 1)
    result = {
        "process_id": job["job_id"],
        "status": "running",
        "output": "x" * 65536,
        "has_more": True,
        "next_cursor": 65536,
    }
    store.complete("local", job["job_id"], "instance", "succeeded", result)

    def unexpected_job(*args):
        raise AssertionError("Card progress must not load complete execution results")

    with monkeypatch.context() as patch:
        patch.setattr(store, "job", unexpected_job)
        card = service.task_presentation(task)["progress"]
    assert card["state"] == "observing" and card["runner_online"]
    assert card["liveness"]["work"]["running_count"] == 1
    model = await service.call("owner", "task_get", {"task_id": task["id"]})
    assert model["progress"]["latest_execution"]["result"] == result
    assert model["progress"]["output_actions"][0]["arguments"]["cursor"] == 65536


async def test_task_get_recent_jobs_reads_only_the_ordered_covering_index(activity_service):
    service, task = activity_service
    store = service.store
    jobs = []
    for index in range(40):
        job = store.enqueue(task, "read_file", {}, None, 100)
        store.claim("local", "instance", 1)
        store.complete("local", job["job_id"], "instance", "succeeded", {"content": "x" * 65536})
        with store.db:
            store.db.execute(
                "UPDATE jobs SET created=?,updated=? WHERE id=?",
                (index, 100 - index, job["job_id"]),
            )
        jobs.append(job["job_id"])
    statements = []
    store.db.set_trace_callback(statements.append)
    try:
        result = await service.call("owner", "task_get", {"task_id": task["id"]})
    finally:
        store.db.set_trace_callback(None)
    assert [job["job_id"] for job in result["jobs"]] == jobs[-30:][::-1]
    query = next(
        sql
        for sql in statements
        if sql.startswith("SELECT id AS job_id,tool,status,created,updated")
    )
    plan = store.db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert any("USING COVERING INDEX task_job_history" in row[3] for row in plan)
    assert not any("TEMP B-TREE" in row[3] for row in plan)


@pytest.mark.parametrize("running", [False, True])
async def test_card_monitoring_reads_json_only_for_selected_running_processes(
    activity_service, monkeypatch, running
):
    service, task = activity_service
    store = service.store
    now = time.time()
    monkeypatch.setattr("webcodex.server.time.time", lambda: now)

    def observe(process_id, status, cursor, age):
        job = store.enqueue(task, "read_process", {}, None, 100)
        store.claim("local", "instance", 1)
        store.complete(
            "local",
            job["job_id"],
            "instance",
            "succeeded",
            {
                "process_id": process_id,
                "status": status,
                "next_cursor": cursor,
                "output": "x" * 16384,
            },
        )
        with store.db:
            store.db.execute("UPDATE jobs SET updated=? WHERE id=?", (now - age, job["job_id"]))
            store.db.execute(
                "UPDATE process_states SET observed_at=? WHERE job_id=?", (now - age, job["job_id"])
            )
        return job["job_id"]

    historical = observe("finished", "completed", 0, 1000)
    with store.db:
        store.db.executemany(
            "INSERT INTO jobs(id,task_id,owner,runner,project,binding,tool,arguments,status,"
            "instance,result,created,updated,process_id,process_status) "
            "SELECT ?,task_id,owner,runner,project,binding,tool,arguments,status,instance,"
            "result,created,updated,process_id,process_status FROM jobs WHERE id=?",
            [(new_id(), historical) for _ in range(500)],
        )
    observe("superseded", "running", 100, 100)
    observe("superseded", "completed", 200, 90)
    observe("fresh", "running", 300, 5)
    expected = []
    if running:
        for process_id, cursor, age in [("first", 41, 40), ("second", 42, 30), ("third", 43, 20)]:
            job_id = observe(process_id, "running", cursor, age)
            if len(expected) < 2:
                expected.append((process_id, cursor, "card-observe:" + job_id))

    calls, reads = [], []

    async def call(owner, name, arguments):
        assert owner == "owner" and name == "read_process"
        calls.append((arguments["process_id"], arguments["cursor"], arguments["request_id"]))

    monkeypatch.setattr(service, "call", call)
    original_json = sqlite3.connect(":memory:")

    def counted(name, *args):
        reads.append(name)
        return original_json.execute(
            f"SELECT {name}({','.join('?' for _ in args)})", args
        ).fetchone()[0]

    try:
        store.db.create_function("json_valid", 1, lambda value: counted("json_valid", value))
        store.db.create_function(
            "json_extract", 2, lambda value, path: counted("json_extract", value, path)
        )
        await service.observe_card_processes(task)
    finally:
        original_json.close()
    assert calls == expected
    assert reads.count("json_valid") == reads.count("json_extract") == len(expected)


@pytest.mark.parametrize("observer", ["management", "card", "wait"])
async def test_process_observers_retry_lost_read_claim(activity_service, observer):
    service, task = activity_service
    store = service.store
    task_id = task["id"]
    original = store.enqueue(task, "exec_command", {}, None, 100)
    store.claim("local", "instance", 1)
    process_id = original["job_id"]
    store.complete(
        "local",
        process_id,
        "instance",
        "succeeded",
        {"process_id": process_id, "status": "running"},
    )
    with store.db:
        store.db.execute("UPDATE jobs SET updated=updated-11 WHERE id=?", (process_id,))
    management = Management(service)
    if observer == "wait":
        service.continuations.arm(task_id, [process_id], "original-watch")

    async def refresh():
        if observer == "management":
            await management.refresh_data("owner", {"task_id": task_id})
        elif observer == "card":
            await service.observe_card_processes(task)
        else:
            await service.refresh_task_wait(task)

    await refresh()
    [lost] = store.claim("local", "instance", 1)
    assert lost["tool"] == "read_process"
    # The Server committed the claim, but the Runner never saw the reply.
    store.register("local", "instance", {"project": task["binding"]})
    assert store.job(lost["id"], "owner")["status"] == "unknown"
    management.observed.clear()
    with store.db:
        store.db.execute("UPDATE jobs SET updated=updated-11 WHERE id=?", (lost["id"],))

    await asyncio.gather(refresh(), refresh())
    [retry] = store.claim("local", "instance", 2)
    assert retry["tool"] == "read_process" and retry["id"] != lost["id"]
    assert retry["arguments"] == lost["arguments"]
    if observer == "wait":
        assert service.continuations.current(task_id)["state"] == "watching"
    store.complete(
        "local",
        retry["id"],
        "instance",
        "succeeded",
        {"process_id": process_id, "status": "completed", "exit_code": 0},
    )
    await refresh()
    assert not store.running_processes(task_id)
    if observer == "wait":
        assert service.continuations.current(task_id)["state"] == "ready"


def test_work_counts_include_observations_outside_the_bounded_detail_lists(
    activity_service, monkeypatch
):
    service, task = activity_service
    store = service.store
    # Cover creation-time ties on clocks with coarse resolution.
    monkeypatch.setattr("webcodex.store.time.time", lambda: 1000.0)
    for tool in ["exec_command", "subagent_spawn"]:
        job = store.enqueue(task, tool, {}, tool, 200)
        store.claim("local", "instance", 1)
        result = {"process_id": job["job_id"], "status": "running"}
        if tool == "subagent_spawn":
            result["agent_id"] = job["job_id"]
        store.complete("local", job["job_id"], "instance", "succeeded", result)
        with store.db:
            store.db.execute("UPDATE jobs SET created=10,updated=10 WHERE id=?", (job["job_id"],))
            store.db.execute(
                "UPDATE process_states SET started_at=10,observed_at=? WHERE job_id=?",
                (20 if tool == "subagent_spawn" else 10, job["job_id"]),
            )
    for index in range(100):
        job = store.enqueue(task, "exec_command", {}, str(index), 200)
        store.claim("local", "instance", 1)
        store.complete(
            "local",
            job["job_id"],
            "instance",
            "succeeded",
            {
                "process_id": f"completed-{index}",
                "status": "completed",
                "exit_code": 0,
            },
        )
    for index in range(101):
        store.enqueue(task, "workspace_info", {}, f"pending-{index}", 200)
    progress = service.task_progress(task)
    assert len(progress["pending_jobs"]) == len(progress["process_observations"]) == 100
    assert all(process["status"] == "completed" for process in progress["process_observations"])
    assert service.task_presentation(task)["progress"]["liveness"]["work"] == {
        "running_count": 2,
        "pending_count": 101,
        "observed_at": 10.0,
    }


@pytest.mark.parametrize("phase", ["start", "finish"])
@pytest.mark.parametrize("failure", [None, ValueError, sqlite3.OperationalError])
async def test_activity_write_failure_preserves_the_original_tool_result_or_exception(
    activity_service, monkeypatch, phase, failure
):
    service, task = activity_service
    events = []
    monkeypatch.setattr(
        service.diagnostics, "record", lambda event, **fields: events.append((event, fields))
    )
    original_error = failure("original private error") if failure else None
    original_result = {"status": "succeeded", "result": {"value": "original result"}}

    async def original(owner, name, arguments, *, window=None):
        if original_error:
            raise original_error
        return original_result

    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("private telemetry error")

    monkeypatch.setattr(service, "call", original)
    monkeypatch.setattr(service.store, phase + "_tool_activity", broken)
    request = service.traced_call("owner", "task_get", {"task_id": task["id"]}, track_activity=True)
    if original_error:
        with pytest.raises(failure) as caught:
            await request
        assert caught.value is original_error
    else:
        assert await request is original_result
    activity_errors = [fields for event, fields in events if event == "activity.error"]
    assert activity_errors == [{"exception_type": "DatabaseError"}]
    assert "private telemetry error" not in json.dumps(events)


def test_activity_read_failure_returns_unknown_without_losing_task_progress(
    activity_service, monkeypatch
):
    service, task = activity_service
    original = service.store.one

    def read(sql, params=()):
        if "FROM task_tool_activity" in sql:
            raise sqlite3.OperationalError("private activity read error")
        return original(sql, params)

    monkeypatch.setattr(service.store, "one", read)
    progress = service.task_presentation(task, fingerprint("window\0chat"))["progress"]
    assert progress["liveness"]["conversation"] is None
    assert progress["runner_online"]


async def test_non_mcp_traced_calls_do_not_create_conversation_activity(activity_service):
    service, task = activity_service
    await service.traced_call("owner", "task_get", {"task_id": task["id"]})
    assert service.store.tool_activity(task["id"]) is None


async def test_missing_conversation_identity_never_exposes_shared_tool_activity(harness):
    service = harness.app.state.service
    task = service.store.create_task("owner", "local/project", "Unidentified chats")
    async with harness.mcp() as first:
        result = await first.call_tool("task_get", {"task_id": task["id"]})
        assert not result.isError
        assert result.structuredContent["progress"]["liveness"]["conversation"] is None
    async with harness.mcp() as second:
        result = await second.call_tool("task_events", {"task_id": task["id"]})
        assert not result.isError
        assert service.store.tool_activity(task["id"])["tool"] == "task_events"
    async with harness.mcp() as first:
        card = await first.call_tool(
            "task_app", {"task_id": task["id"], "view_id": "1" * 32, "action": "bind"}
        )
        assert not card.isError
        assert card.structuredContent["control"]["reason"] == "missing_window"
        liveness = card.structuredContent["progress"]["liveness"]
        assert liveness["conversation"] is None and liveness["operation"] is None
        assert card.structuredContent["progress"]["runner_online"]


@pytest.mark.parametrize("later_worker_observation", [False, True])
async def test_card_keeps_observing_legacy_process_logs(
    activity_service, monkeypatch, later_worker_observation
):
    service, task = activity_service
    store = service.store
    now = time.time()

    def complete(tool, result, age):
        with monkeypatch.context() as patch:
            patch.setattr("webcodex.store.time.time", lambda: now - age)
            job = store.enqueue(task, tool, {}, None, 100)
            store.claim("local", "instance", 1)
            store.complete("local", job["job_id"], "instance", "succeeded", result)
        return job["job_id"]

    complete(
        "subagent_spawn",
        {"agent_id": "legacy", "process_id": "legacy", "status": "running"},
        40,
    )
    raw_job = complete(
        "read_process",
        {"process_id": "legacy", "status": "running", "next_cursor": 1234},
        30,
    )
    if later_worker_observation:
        complete("subagent_get", {"agent_id": "legacy", "status": "running"}, 20)
    calls = []

    async def call(owner, name, arguments):
        calls.append((owner, name, arguments))

    monkeypatch.setattr(service, "call", call)
    await service.observe_card_processes(task)
    assert len(calls) == 1
    owner, name, arguments = calls[0]
    assert (owner, name, arguments["process_id"]) == ("owner", "read_process", "legacy")
    assert arguments["cursor"] == 1234
    assert arguments["request_id"] == "card-observe:" + raw_job


async def test_card_management_and_wait_share_one_observation(activity_service):
    service, task = activity_service
    store = service.store
    task_id = task["id"]
    first = store.enqueue(task, "exec_command", {}, None, 10)["job_id"]
    store.claim("local", "instance", 1)
    store.complete(
        "local",
        first,
        "instance",
        "succeeded",
        {"process_id": first, "status": "running", "output": "start", "next_cursor": 5},
    )
    with store.db:
        store.db.execute("UPDATE jobs SET updated=updated-11 WHERE id=?", (first,))
    service.continuations.arm(task_id, [first], "monitor")
    await service.observe_card_processes(task)
    [read] = store.claim("local", "instance", 2)
    assert read["arguments"]["cursor"] == 5
    changes = store.db.total_changes
    other = await Management(service).refresh_data("owner", {"task_id": task_id})
    assert other["updates"][0]["job_id"] == read["id"]
    await service.refresh_task_wait(task)
    assert store.db.total_changes == changes
    assert service.continuations.current(task_id)["state"] == "watching"
    store.complete(
        "local",
        read["id"],
        "instance",
        "succeeded",
        {
            "process_id": first,
            "status": "completed",
            "exit_code": 0,
            "cursor": 5,
            "output": "stop",
            "next_cursor": 9,
        },
    )
    await service.refresh_task_wait(task)
    wait = service.continuations.current(task_id)
    assert wait["state"] == "ready"
    assert json.loads(wait["jobs"]) == [read["id"]]
    assert store.claim("local", "instance", 2) == []
    assert store.job(read["id"], "owner")["output_cursor"] == 5


async def test_wait_empty_page_is_reused_until_runner_reports_exit(activity_service):
    service, task = activity_service
    store = service.store
    task_id = task["id"]
    job = store.enqueue(
        task, "read_process", {"process_id": "work", "cursor": 10}, "card-observe:old", 10
    )
    [read] = store.claim("local", "instance", 1)
    store.complete(
        "local",
        read["id"],
        "instance",
        "succeeded",
        {"process_id": "work", "status": "running", "output": "", "cursor": 10, "next_cursor": 10},
    )
    service.continuations.arm(task_id, [job["job_id"]], "monitor")
    before = store.db.total_changes
    for _ in range(3):
        await service.refresh_task_wait(task)
    assert store.db.total_changes == before
    with store.db:
        store.db.execute(
            "UPDATE process_states SET status='completed',exit_code=0 WHERE task_id=?",
            (task_id,),
        )
    await service.refresh_task_wait(task)
    [last] = store.claim("local", "instance", 1)
    assert last["tool"] == "read_process"
    assert last["arguments"]["cursor"] == 10
