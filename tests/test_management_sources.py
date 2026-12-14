from __future__ import annotations

import asyncio
import json
import sys
import time

import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from webcodex.config import Client, ManagementSource, ServerConfig
from webcodex.management import Management, execution_freshness
from webcodex.management_sources import Sources, priority
from webcodex.server import create_app
from webcodex.store import INTERNAL_OBSERVATION_PREFIXES

pytest_plugins = ["test_harness", "test_task_liveness"]


def scoped_request(source="local", query="", owner="owner", task_id=None):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/manage/sources/" + source,
            "query_string": query.encode(),
            "state": {"owner": owner},
            "path_params": {"source_id": source, **({"task_id": task_id} if task_id else {})},
        }
    )


def portal_config(path, sources):
    return ServerConfig(
        state_dir=path,
        admin_token="admin" * 8,
        runners={},
        clients={
            "owner": Client(
                token="portal" * 8, projects=[], permissions={"read"}, management_sources=sources
            ),
            "other": Client(token="other" * 8, projects=[], permissions={"read"}),
        },
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://internal.example",
        "https://user:secret@example.com",
        "https://example.com/path",
        "https://example.com?token=secret",
        "https://example.com#fragment",
        "http://127.0.0.1:0",
        "https://example.com:65536",
    ],
)
def test_management_source_configuration_rejects_unsafe_origins(url):
    with pytest.raises(ValidationError):
        ManagementSource(url=url, token="secret" * 8)


def test_management_sources_are_explicit_per_client_and_hide_tokens_in_repr(tmp_path):
    source = ManagementSource(url="https://example.com/", token="secret" * 8, label=" Windows ")
    assert source.url == "https://example.com" and source.label == "Windows"
    assert source.token not in repr(source)
    config = portal_config(tmp_path, {"windows": source})
    assert not config.clients["other"].management_sources
    for name in ("local", "../remote", "https://example.com"):
        with pytest.raises(ValidationError):
            Client(token="c" * 40, projects=[], management_sources={name: source})
    with pytest.raises(ValidationError):
        ManagementSource(url="https://example.com", token="x" * 40 + "\n")


async def test_portal_archives_at_the_source_and_preserves_existing_process(harness, tmp_path):
    source = ManagementSource(url=harness.url, token="c" * 40, label="Windows")
    config = portal_config(tmp_path / "portal", {"windows": source})
    config.clients["owner"].permissions.add("write")
    app = create_app(config)
    remote = harness.app.state.service
    async with harness.http() as client:
        created = await client.post(
            "/api/call",
            json={
                "name": "task_create",
                "arguments": {"project": "local/project", "title": "Windows 長工作"},
            },
        )
        task_id = created.json()["id"]
        response = await client.post(
            "/api/call",
            json={
                "name": "exec_command",
                "arguments": {
                    "task_id": task_id,
                    "argv": [
                        sys.executable,
                        "-c",
                        "import time; print('started',flush=True); time.sleep(.5); print('finished')",
                    ],
                    "yield_time_ms": 0,
                },
            },
        )
        execution = response.json()
        deadline = time.monotonic() + 5
        while execution.get("status") in {"queued", "running"} and time.monotonic() < deadline:
            execution = (
                await client.post(
                    "/api/call",
                    json={
                        "name": "job_get",
                        "arguments": {"job_id": execution["job_id"], "wait_seconds": 1},
                    },
                )
            ).json()
        assert execution["result"]["status"] == "running"

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as portal:
            listed = (await portal.get("/api/manage/sources")).json()
            assert listed == {
                "preference_scope": "owner",
                "sources": [
                    {
                        "id": "windows",
                        "label": "Windows",
                        "runner_labels": {},
                        "can_update_tasks": True,
                    }
                ],
            }
            assert source.token not in json.dumps(listed)
            state = (await portal.get("/api/manage/sources/windows/state")).json()
            assert state["tasks"][0]["id"] == task_id
            assert state["tasks"][0]["source_id"] == "windows"
            assert state["runners"][0]["source_label"] == "Windows"

            base = "/api/manage/sources/windows/tasks/" + task_id
            detail = (await portal.get(base)).json()
            observed = detail["processes"][0]["observed_at"]
            assert (
                observed
                == remote.store.task_activity(remote.store.task(task_id, "owner"))[
                    "process_observations"
                ][0]["observed_at"]
            )
            jobs_before = remote.store.one("SELECT count(*) AS n FROM jobs")["n"]
            controller_before = remote.store.rows("SELECT * FROM task_controllers")
            handoff = (await portal.get(base + "/handoff")).json()
            assert handoff["handoff"]["goal"] == "Windows 長工作"
            assert handoff["continuation_prompt"].index("task_get") < handoff[
                "continuation_prompt"
            ].index("task_takeover")
            assert (
                task_id in handoff["continuation_prompt"]
                and "task_takeover" in handoff["continuation_prompt"]
                and "task_get" in handoff["continuation_prompt"]
                and "只有使用者明確要求轉移控制權時" in handoff["continuation_prompt"]
                and "work_on_project" not in handoff["continuation_prompt"]
            )
            assert remote.store.one("SELECT count(*) AS n FROM jobs")["n"] == jobs_before
            assert remote.store.rows("SELECT * FROM task_controllers") == controller_before

            task_before = remote.store.task(task_id, "owner")
            archived = await portal.post(base + "/archive", json={"archived": True})
            assert archived.status_code == 200 and archived.json()["archived"] is True
            assert (await portal.get("/api/manage/sources/windows/state")).json()["tasks"] == []
            archived_view = (
                await portal.get("/api/manage/sources/windows/state?archived=archived")
            ).json()
            assert [row["id"] for row in archived_view["tasks"]] == [task_id]
            detail = (await portal.get(base)).json()
            assert detail["archived"] is True and detail["state"] == "archived"
            assert (await portal.get(base + "/handoff")).json()["continuation_prompt"] is None
            assert (
                await portal.post("/api/manage/sources/windows/refresh", json={"task_id": task_id})
            ).json()["updates"] == []
            assert (
                await portal.post(base + "/status", json={"status": "completed"})
            ).status_code == 409
            saved = remote.store.task(task_id, "owner")
            assert saved.pop("archived_at") is not None
            task_before.pop("archived_at")
            assert saved == task_before
            async with harness.mcp() as mcp:
                default = await mcp.call_tool("task_list", {})
                assert default.structuredContent["tasks"] == []
                history = await mcp.call_tool("task_list", {"include_archived": True})
                assert [row["id"] for row in history.structuredContent["tasks"]] == [task_id]
                retained = await mcp.call_tool("task_get", {"task_id": task_id})
                assert retained.structuredContent["progress"]["state"] == "archived"
                assert retained.structuredContent["progress"]["next_actions"] == []
                for tool, arguments in (
                    ("work_on_project", {}),
                    ("task_takeover", {}),
                    ("workspace_info", {}),
                    ("task_wait", {"job_ids": [execution["job_id"]], "request_id": "archive"}),
                ):
                    blocked = await mcp.call_tool(tool, {"task_id": task_id, **arguments})
                    assert blocked.isError and "Task is archived" in str(blocked.content)
                card = await mcp.call_tool(
                    "task_app", {"task_id": task_id, "action": "bind", "view_id": "1" * 32}
                )
                assert card.structuredContent["control"] == {"bound": False, "reason": "archived"}
            assert remote.store.one("SELECT count(*) AS n FROM jobs")["n"] == jobs_before
            assert remote.store.rows("SELECT * FROM task_controllers") == controller_before
            restored = await portal.post(base + "/archive", json={"archived": False})
            assert restored.status_code == 200 and restored.json()["archived"] is False
            assert task_id in (await portal.get(base + "/handoff")).json()["continuation_prompt"]
            assert (await portal.get("/api/manage/sources/windows/state")).json()[
                "total_count"
            ] == 1

            await asyncio.sleep(0.6)
            refreshed = await portal.post(
                "/api/manage/sources/windows/refresh", json={"task_ids": ["expired-link", task_id]}
            )
            assert refreshed.status_code == 200 and refreshed.json()["updates"]
            detail = (await portal.get(base)).json()
            assert detail["processes"][0]["status"] == "completed"
            assert "finished" in detail["outputs"][0]["output"]
            assert (
                remote.store.one("SELECT count(*) AS n FROM jobs WHERE tool='exec_command'")["n"]
                == 1
            )

            assert (
                await portal.get(
                    "/api/manage/sources/windows/state",
                    headers={"Authorization": "Bearer " + "other" * 8},
                )
            ).status_code == 400
            assert (
                await portal.get("/api/manage/sources", headers={"Authorization": ""})
            ).status_code == 401
            assert (
                await portal.get("/api/manage/sources/windows/state?url=https://other.invalid")
            ).status_code == 400
            assert (
                await portal.post(
                    "/api/manage/sources/windows/refresh", json={"tool": "exec_command"}
                )
            ).status_code == 400
    finally:
        await app.state.management_sources.close()
        app.state.service.store.close()
        app.state.service.diagnostics.close()


async def test_mark_complete_and_reopen_updates_source_and_preserves_notes(harness, tmp_path):
    source = ManagementSource(url=harness.url, token="c" * 40, label="Windows")
    config = portal_config(tmp_path / "status-portal", {"windows": source})
    app = create_app(config)
    store = harness.app.state.service.store
    task = store.create_task("owner", "local/project", "狀態操作")
    plan = [{"step": "保留原步驟", "status": "in_progress"}]
    store.update_task(task["id"], "owner", "waiting", "保留原摘要", plan)
    # A status annotation does not cancel an already queued or running command.
    job = store.enqueue(task, "exec_command", {}, "status-test", 100)
    base = "/api/manage/sources/windows/tasks/" + task["id"]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as portal:
            assert (
                await portal.post(base + "/status", json={"status": "completed"})
            ).status_code == 403
            config.clients["owner"].permissions.add("write")
            assert (await portal.get("/api/manage/sources")).json()["sources"][0][
                "can_update_tasks"
            ]
            assert (
                await portal.post(base + "/status", json={"status": "deleted"})
            ).status_code == 400
            assert (
                await portal.post(
                    base + "/status", json={"status": "completed", "summary": "overwrite"}
                )
            ).status_code == 400
            await portal.get("/api/manage/sources/windows/state")
            for status in ("completed", "active"):
                response = await portal.post(base + "/status", json={"status": status})
                assert response.status_code == 200 and response.json()["status"] == status
                actual = store.task(task["id"], "owner")
                assert actual["status"] == status
                assert actual["summary"] == "保留原摘要" and actual["plan"] == plan
                archived = (
                    await portal.get("/api/manage/sources/windows/state?archived=all")
                ).json()
                assert archived["tasks"][0]["status"] == status
                assert archived["tasks"][0]["archived"] is False
                assert store.job(job["job_id"], "owner")["status"] != "cancelled"
            other = store.create_task("reviewer", "local/project", "其他帳號")
            denied = await portal.post(
                "/api/manage/sources/windows/tasks/" + other["id"] + "/status",
                json={"status": "completed"},
            )
            assert denied.status_code == 404
            assert store.task(other["id"], "reviewer")["status"] == "active"
            harness.config.clients["owner"].permissions.discard("write")
            assert (
                await portal.post(base + "/status", json={"status": "completed"})
            ).status_code == 403
    finally:
        await app.state.management_sources.close()
        app.state.service.store.close()
        app.state.service.diagnostics.close()

    # Local sources use the same write permission and original task_update behavior.
    harness.config.clients["owner"].permissions.add("write")
    async with harness.http() as client:
        assert (
            await client.post(
                "/api/manage/sources/local/tasks/missing/status",
                json={"status": "completed"},
            )
        ).status_code == 404
        response = await client.post(
            "/api/manage/sources/local/tasks/" + task["id"] + "/status",
            json={"status": "completed"},
        )
        assert response.status_code == 200
        assert store.task(task["id"], "owner")["summary"] == "保留原摘要"


async def test_observation_does_not_block_cached_catalog_or_invalidate_without_updates(
    activity_service, monkeypatch
):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    catalog = {"tasks": [], "runners": [], "observed_at": time.time()}
    manager.catalogs[("owner", "windows")] = (time.monotonic(), catalog)
    entered, release = asyncio.Event(), asyncio.Event()
    updates = []
    calls = []

    async def upstream(request):
        calls.append(request.url.path)
        assert request.url.path == "/api/manage/refresh"
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"updates": updates, "observed_at": time.time()})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda *_: original_client(
            base_url="https://windows.example", transport=httpx.MockTransport(upstream)
        ),
    )

    def request(body):
        req = scoped_request("windows")
        req._json = body
        return req

    assert json.loads((await manager.refresh(request({"task_ids": []}))).body)["updates"] == []
    assert not calls
    refresh = asyncio.create_task(manager.refresh(request({"task_id": "idle"})))
    await entered.wait()
    try:
        assert await asyncio.wait_for(manager.remote_catalog("owner", "windows"), 0.5) is catalog
    finally:
        release.set()
        await refresh
    assert ("owner", "windows") in manager.catalogs
    updates.append({"process_id": "p", "status": "succeeded"})
    await manager.refresh(request({"task_id": "active"}))
    assert ("owner", "windows") not in manager.catalogs


async def test_local_catalog_prioritizes_old_work_searches_before_paging_and_keeps_handoff(
    activity_service,
):
    service, live = activity_service
    store = service.store
    for index in range(65):
        task = store.create_task("owner", "local/project", f"Completed {index}")
        store.update_task(task["id"], "owner", "completed", "", [])
    waiting = store.create_task("owner", "local/project", "Ready without execution")
    old = store.enqueue(live, "exec_command", {}, "old", 100)
    store.claim("local", "instance", 1)
    store.complete(
        "local",
        old["job_id"],
        "instance",
        "succeeded",
        {"process_id": old["job_id"], "status": "running"},
    )
    manager = Sources(Management(service))
    state = json.loads((await manager.state(scoped_request(query="limit=1"))).body)
    assert [task["id"] for task in state["tasks"]] == [live["id"]]
    assert state["next_offset"] == 1 and state["total_count"] == 67
    active = json.loads((await manager.state(scoped_request(query="state=active"))).body)
    assert [task["id"] for task in active["tasks"]] == [live["id"]]
    window = json.loads((await manager.state(scoped_request(query="window=120"))).body)
    assert len(window["tasks"]) == window["total_count"] == 67
    assert window["tasks"][0]["id"] == live["id"] and window["next_offset"] is None
    searched = json.loads(
        (await manager.state(scoped_request(query="q=Completed%2064&limit=1"))).body
    )
    assert [task["title"] for task in searched["tasks"]] == ["Completed 64"]
    assert searched["next_offset"] is None
    assert (
        json.loads((await manager.state(scoped_request(query="runner=missing"))).body)["tasks"]
        == []
    )
    before = store.one("SELECT count(*) AS n FROM jobs")["n"]
    handoff = json.loads((await manager.handoff(scoped_request(task_id=waiting["id"]))).body)
    assert handoff["handoff"]["goal"] == "Ready without execution"
    assert store.one("SELECT count(*) AS n FROM jobs")["n"] == before


@pytest.mark.parametrize("source", ["local", "windows"])
async def test_source_pages_follow_displayed_external_activity(
    activity_service, monkeypatch, source
):
    service, old = activity_service
    store = service.store
    tracked = store.create_task("owner", "local/project", "Recent tracked operation")
    external = store.create_task("owner", "local/project", "Recent external job")
    untouched = store.create_task("owner", "local/project", "No tool activity")
    now = time.time()

    def finished_job(task, request_id, age):
        job = store.enqueue(task, "read_file", {}, request_id, 100)
        with store.db:
            store.db.execute(
                "UPDATE jobs SET status='succeeded',created=?,updated=? WHERE id=?",
                (now - age - 1, now - age, job["job_id"]),
            )

    finished_job(old, "old-external", 60)
    for prefix in INTERNAL_OBSERVATION_PREFIXES:
        finished_job(old, prefix + "new-observation", 0)
    finished_job(tracked, "earlier-job", 50)
    finished_job(external, "recent-job", 5)
    for task, started, window in (
        (old, now - 90, "old-chat"),
        (tracked, now - 80, "finished-chat"),
        (tracked, now - 20, "running-chat"),
        (external, now - 70, "external-chat"),
    ):
        store.start_tool_activity(task["id"], window, "read_file", started, window=window)
    with store.db:
        store.db.execute(
            "UPDATE task_tool_activity SET finished_at=?,outcome='returned' "
            "WHERE task_id=? AND window_hash='finished-chat'",
            (now - 10, tracked["id"]),
        )
        store.db.executemany(
            "UPDATE tasks SET updated=? WHERE id=?",
            (
                (now - age, task["id"])
                for task, age in ((old, 1), (tracked, 200), (external, 300), (untouched, 30))
            ),
        )
    management = Management(service)
    manager = Sources(management)
    if source == "windows":
        service.config.clients["owner"].management_sources = {
            source: ManagementSource(url="https://windows.example", token="w" * 40)
        }
        legacy_order = [
            management.describe(store.task(task["id"], "owner"))
            for task in (old, untouched, tracked, external)
        ]

        async def upstream(request):
            offset = int(request.url.params["offset"])
            return httpx.Response(
                200,
                json={
                    "tasks": legacy_order[offset : offset + 2],
                    "runners": management.runners("owner"),
                    "next_offset": offset + 2 if offset == 0 else None,
                    "observed_at": now,
                },
            )

        monkeypatch.setattr(
            manager,
            "remote_client",
            lambda owner, source_id: httpx.AsyncClient(
                base_url="https://windows.example", transport=httpx.MockTransport(upstream)
            ),
        )
    described = []
    original_describe = management.describe

    def describe(task):
        described.append(task["id"])
        return original_describe(task)

    monkeypatch.setattr(management, "describe", describe)
    pages = [
        json.loads((await manager.state(scoped_request(source, f"limit=1&offset={offset}"))).body)
        for offset in range(4)
    ]
    expected = [external["id"], tracked["id"], untouched["id"], old["id"]]
    assert [page["tasks"][0]["id"] for page in pages] == expected
    assert [page["next_offset"] for page in pages] == [1, 2, 3, None]
    assert all(page["total_count"] == 4 for page in pages)
    assert described == (expected if source == "local" else [])
    assert [
        (page["tasks"][0]["liveness"]["conversation"] or {}).get("finished_at") for page in pages
    ] == [now - 5, now - 10, None, now - 60]


async def test_task_center_window_retries_and_only_reads_matching_work(harness, tmp_path):
    store = harness.app.state.service.store
    harness.config.clients["owner"].projects.extend(["course-hub/project", "wsl/project"])
    for runner in ("course-hub", "wsl"):
        store.register(runner, "test-instance", {"project": "b" * 64})
    native = store.create_task("owner", "local/project", "Native")
    course = store.create_task("owner", "course-hub/project", "Course")
    wsl = store.create_task("owner", "wsl/project", "Linux")
    archived = store.create_task("owner", "local/project", "Archived")
    harness.app.state.service.set_task_archive("owner", archived["id"], time.time())

    source = ManagementSource(
        url=harness.url, token="c" * 40, label="Windows", runner_labels={"wsl": "Windows · WSL"}
    )
    portal = create_app(portal_config(tmp_path / "portal", {"windows": source}))
    manager = portal.state.management_sources
    requests = []

    async def track(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.RemoteProtocolError("peer closed the response", request=request)

    manager.clients[("owner", "windows", source.url, source.token)] = httpx.AsyncClient(
        base_url=source.url,
        headers={"Authorization": "Bearer " + source.token},
        event_hooks={"request": [track]},
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=portal),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as client:
            path = "/api/manage/sources/windows/state"
            first = (await client.get(path, params={"window": 1, "state": "unfinished"})).json()
            assert first["total_count"] == 3 and first["next_offset"] == 1
            assert len(first["tasks"]) == 1 and first["tasks"][0]["source_id"] == "windows"
            assert requests[0].url == requests[1].url
            assert requests[1].headers["connection"] == "close"
            assert first["projects"] == [
                {"runner": "course-hub", "project": "project", "environment_label": "Windows"},
                {"runner": "local", "project": "project", "environment_label": "Windows"},
                {"runner": "wsl", "project": "project", "environment_label": "Windows · WSL"},
            ]

            windows = (
                await client.get(path, params={"window": 60, "environment": "Windows"})
            ).json()
            assert windows["total_count"] == 2 and windows["next_offset"] is None
            assert {row["id"] for row in windows["tasks"]} == {native["id"], course["id"]}
            linux = (
                await client.get(path, params={"window": 1, "environment": "Windows · WSL"})
            ).json()
            assert [row["id"] for row in linux["tasks"]] == [wsl["id"]]
            assert requests[-1].url.params["runner"] == "wsl"
            history = (await client.get(path, params={"window": 1, "archived": "archived"})).json()
            assert [row["id"] for row in history["tasks"]] == [archived["id"]]
            assert history["tasks"][0]["archived"] is True
            assert [request.url.path for request in requests] == [
                "/api/manage/sources/local/state"
            ] * 5
    finally:
        await manager.close()
        portal.state.service.store.close()
        portal.state.service.diagnostics.close()


async def test_task_center_filters_multi_runner_environments_before_window(harness, tmp_path):
    service = harness.app.state.service
    store = service.store
    for runner in ("course-hub", "wsl-a", "wsl-b"):
        harness.config.clients["owner"].projects.append(f"{runner}/project")
        store.register(runner, "test-instance", {"project": "b" * 64})
    for index in range(60):
        store.create_task("owner", "local/project", f"Release {index}")
    course = store.create_task("owner", "course-hub/project", "Release course")
    for runner in ("wsl-a", "wsl-b"):
        store.create_task("owner", f"{runner}/project", f"Release {runner}")
    archived = store.create_task("owner", "wsl-a/project", "Release archived")
    service.set_task_archive("owner", archived["id"], time.time())

    source = ManagementSource(
        url=harness.url,
        token="c" * 40,
        label="Windows",
        runner_labels={"wsl-a": "WSL", "wsl-b": "WSL"},
    )
    portal = create_app(portal_config(tmp_path / "portal", {"windows": source}))
    manager = portal.state.management_sources
    requests = []

    async def track(request):
        requests.append(request)

    manager.clients[("owner", "windows", source.url, source.token)] = httpx.AsyncClient(
        base_url=source.url,
        headers={"Authorization": "Bearer " + source.token},
        event_hooks={"request": [track]},
    )
    async with (
        portal.router.lifespan_context(portal),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=portal),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as client,
    ):
        path = "/api/manage/sources/windows/state"
        native = (await client.get(path, params={"window": 60, "environment": "Windows"})).json()
        assert native["total_count"] == 61 and native["next_offset"] == 60
        assert len(native["tasks"]) == 60
        assert {task["environment_label"] for task in native["tasks"]} == {"Windows"}
        assert requests[-1].url.params["runner_not_in"] == "wsl-a,wsl-b"

        wsl = (await client.get(path, params={"window": 1, "environment": "WSL"})).json()
        assert wsl["total_count"] == 2 and wsl["next_offset"] == 1
        assert [task["environment_label"] for task in wsl["tasks"]] == ["WSL"]
        assert requests[-1].url.params["runner_in"] == "wsl-a,wsl-b"

        filtered = (
            await client.get(
                path,
                params={
                    "window": 60,
                    "environment": "Windows",
                    "q": "course",
                    "project": "project",
                },
            )
        ).json()
        assert [task["id"] for task in filtered["tasks"]] == [course["id"]]
        history = (
            await client.get(
                path, params={"window": 1, "environment": "WSL", "archived": "archived"}
            )
        ).json()
        assert [task["id"] for task in history["tasks"]] == [archived["id"]]
        mismatch = (
            await client.get(
                path, params={"window": 1, "environment": "Windows", "runner": "wsl-a"}
            )
        ).json()
        assert mismatch["total_count"] == 0 and mismatch["tasks"] == []
        assert [request.url.path for request in requests] == ["/api/manage/sources/local/state"] * 5


async def test_task_center_window_falls_back_for_older_source(activity_service, monkeypatch):
    service, task = activity_service
    source = ManagementSource(
        url="https://windows.example", token="s" * 40, label="Windows", runner_labels={"wsl": "WSL"}
    )
    service.config.clients["owner"].management_sources = {"windows": source}
    manager = Sources(Management(service))
    requests = []

    async def legacy_source(request):
        requests.append(request.url.path)
        if request.url.path == "/api/manage/sources/local/state":
            assert request.url.params["runner_not_in"] == "wsl"
            return httpx.Response(400, json={"error": "Unknown management query parameter"})
        return httpx.Response(
            200,
            json={
                "tasks": [manager.management.describe(task)],
                "runners": manager.management.runners("owner"),
                "observed_at": time.time(),
            },
        )

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda *_: httpx.AsyncClient(
            base_url=source.url, transport=httpx.MockTransport(legacy_source)
        ),
    )
    data = json.loads(
        (await manager.state(scoped_request("windows", "window=60&environment=Windows"))).body
    )
    assert [row["id"] for row in data["tasks"]] == [task["id"]]
    assert requests == ["/api/manage/sources/local/state", "/api/manage/state"]


async def test_remote_catalog_legacy_paging_source_collisions_and_failures(
    activity_service, monkeypatch
):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        name: ManagementSource(url="https://" + name + ".example", token=name * 40, label=name)
        for name in ("windows", "ubuntu", "offline", "redirect", "malformed", "revoked")
    }
    manager = Sources(Management(service))
    seen = []
    now = time.time()

    def task(title, index=0, running=False):
        return {
            "id": "same-id" if running else f"task-{index}",
            "title": title,
            "runner": "local",
            "project": "project",
            "status": "active" if running else "completed",
            "state": "observing" if running else "completed",
            "updated": now - index,
            "processes": [{"status": "running", "process_id": "process", "observed_at": now - 3600}]
            if running
            else [],
            "jobs": [],
            "liveness": {"work": {"running_count": int(running)}},
        }

    async def upstream(request):
        seen.append(
            (
                request.url.host,
                request.url.path,
                dict(request.url.params),
                request.headers["authorization"],
            )
        )
        host = request.url.host.split(".", 1)[0]
        if host == "offline":
            raise httpx.ConnectError("private connection details", request=request)
        if host == "redirect":
            return httpx.Response(
                302, headers={"location": "https://unconfigured.example/api/call"}
            )
        if host == "malformed":
            return httpx.Response(200, json={"tasks": []})
        if host == "revoked":
            return httpx.Response(401, json={"error": "secret upstream response"})
        assert request.url.path == "/api/manage/state"
        if request.url.params.get("offset", "0") == "0":
            tasks, next_offset = (
                [task(host + " done " + str(index), index) for index in range(60)],
                60,
            )
        else:
            tasks, next_offset = [task(host + " old running", 100, True)], None
        return httpx.Response(
            200,
            json={
                "tasks": tasks,
                "runners": [{"id": "local", "online": True, "last_seen": now}],
                "next_offset": next_offset,
                "observed_at": now,
            },
        )

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda owner, source_id: original_client(
            base_url=manager.source(owner, source_id).url,
            headers={"Authorization": "Bearer " + manager.source(owner, source_id).token},
            transport=httpx.MockTransport(upstream),
            follow_redirects=False,
        ),
    )
    windows = json.loads((await manager.state(scoped_request("windows", "limit=1"))).body)
    ubuntu = json.loads((await manager.state(scoped_request("ubuntu", "limit=1"))).body)
    assert windows["tasks"][0]["id"] == ubuntu["tasks"][0]["id"] == "same-id"
    assert (
        windows["tasks"][0]["source_id"] == "windows"
        and ubuntu["tasks"][0]["source_id"] == "ubuntu"
    )
    assert windows["tasks"][0]["processes"][0]["observed_at"] == now - 3600
    assert windows["tasks"][0]["processes"][0]["display_status"] == "unconfirmed"
    search = json.loads((await manager.state(scoped_request("windows", "q=old%20running"))).body)
    assert search["total_count"] == 1 and search["next_offset"] is None
    assert (
        len(seen) == 4
    )  # The complete catalogs serve subsequent filters during the short cache window.
    active = json.loads((await manager.state(scoped_request("windows", "state=active"))).body)
    unconfirmed = json.loads(
        (await manager.state(scoped_request("windows", "state=unconfirmed"))).body
    )
    assert active["total_count"] == 0 and unconfirmed["total_count"] == 1
    for name in ("offline", "redirect", "malformed", "revoked"):
        response = await manager.state(scoped_request(name))
        error = json.loads(response.body)
        assert response.status_code == 502 and error["source_id"] == name
        assert "private" not in error["error"] and "secret" not in error["error"]
    assert json.loads((await manager.state(scoped_request("windows"))).body)["total_count"] == 61
    assert all(path == "/api/manage/state" for _, path, _, _ in seen)
    assert all(host.split(".", 1)[0] * 40 in authorization for host, _, _, authorization in seen)
    with pytest.raises(ValueError, match="not available"):
        await manager.state(scoped_request("windows", owner="other"))


@pytest.mark.parametrize("online", [True, False])
async def test_remote_pages_share_latest_runner_connection_without_refreshing_work(
    activity_service, monkeypatch, online
):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="s" * 40)
    }
    manager = Sources(Management(service))
    now = time.time()
    seen = []
    task = {
        "id": "first-page-task",
        "title": "Original work",
        "runner": "local",
        "project": "project",
        "status": "active",
        "state": "observing" if not online else "waiting_runner",
        "runner_online": not online,
        "updated": now - 60,
        "processes": [
            {"status": "running", "process_id": "old-process", "observed_at": now - 3600}
        ],
        "jobs": [{"job_id": "queued-job", "tool": "read_file", "status": "queued"}],
        "liveness": {"observed_at": now - 5, "work": {"running_count": 1, "pending_count": 1}},
    }

    async def upstream(request):
        offset = request.url.params["offset"]
        seen.append(offset)
        return httpx.Response(
            200,
            json={
                "tasks": [task]
                if offset == "0"
                else [{**task, "id": "other-runner", "runner": "course-hub"}],
                "runners": [
                    {
                        "id": "local",
                        "online": not online if offset == "0" else online,
                        "last_seen": now,
                    },
                    {"id": "course-hub", "online": not online, "last_seen": now - 30},
                ],
                "next_offset": 1 if offset == "0" else None,
                "observed_at": now - 5 if offset == "0" else now,
            },
        )

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda *_: original_client(
            base_url="https://windows.example", transport=httpx.MockTransport(upstream)
        ),
    )
    state = json.loads((await manager.state(scoped_request("windows"))).body)
    rows = {row["id"]: row for row in state["tasks"]}
    first = rows["first-page-task"]
    assert seen == ["0", "1"]
    assert first["runner_online"] is state["runners"][0]["online"] is online
    assert first["state"] == ("observing" if online else "waiting_runner")
    assert first["liveness"]["runner_last_seen"] == now
    assert first["liveness"]["runner_observed_at"] == now
    assert first["liveness"]["observed_at"] == now - 5
    assert first["processes"][0]["observed_at"] == now - 3600
    assert first["processes"][0]["display_status"] == "unconfirmed"
    assert first["liveness"]["work"]["unconfirmed_count"] == 1
    assert rows["other-runner"]["runner_online"] is not online
    assert rows["other-runner"]["state"] == ("waiting_runner" if online else "observing")
    assert task["runner_online"] is not online


async def test_source_cache_keeps_two_client_grants_separate(activity_service, monkeypatch):
    service, _ = activity_service
    for owner in ("owner", "other"):
        service.config.clients[owner].management_sources = {
            "windows": ManagementSource(url="https://same.example", token=owner * 40)
        }
    manager = Sources(Management(service))
    seen = []

    async def upstream(request):
        token = request.headers["authorization"]
        seen.append(token)
        title = "Owner task" if token == "Bearer " + "owner" * 40 else "Other task"
        return httpx.Response(
            200,
            json={
                "tasks": [
                    {
                        "id": "same-id",
                        "title": title,
                        "runner": "local",
                        "project": "project",
                        "status": "completed",
                        "updated": 1,
                    }
                ],
                "runners": [],
                "next_offset": None,
                "observed_at": 1,
            },
        )

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda owner, source_id: httpx.AsyncClient(
            base_url="https://same.example",
            transport=httpx.MockTransport(upstream),
            headers={"Authorization": "Bearer " + manager.source(owner, source_id).token},
        ),
    )
    first, other, repeated = await asyncio.gather(
        *(
            manager.state(scoped_request("windows", owner=owner))
            for owner in ("owner", "other", "owner")
        )
    )
    assert json.loads(first.body)["tasks"][0]["title"] == "Owner task"
    assert json.loads(other.body)["tasks"][0]["title"] == "Other task"
    assert json.loads(repeated.body)["tasks"][0]["title"] == "Owner task"
    assert len(seen) == 2


@pytest.mark.parametrize("missing_status", [400, 404, 401, 403])
async def test_missing_remote_task_does_not_hide_other_tasks(
    activity_service, monkeypatch, missing_status
):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    task = {
        "id": "available",
        "title": "Available task",
        "runner": "local",
        "project": "project",
        "status": "active",
        "updated": 1,
        "created_at": 1,
    }

    async def upstream(request):
        if request.url.path == "/api/manage/state":
            return httpx.Response(
                200, json={"tasks": [task], "runners": [], "next_offset": None, "observed_at": 1}
            )
        if request.url.path == "/api/manage/tasks/missing":
            return httpx.Response(missing_status, json={"error": "Task not found"})
        assert request.url.path == "/api/manage/tasks/available"
        return httpx.Response(200, json=task)

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda owner, source_id: httpx.AsyncClient(
            base_url="https://windows.example",
            transport=httpx.MockTransport(upstream),
        ),
    )
    assert (await manager.state(scoped_request("windows"))).status_code == 200
    expected = 404 if missing_status in {400, 404} else 502
    missing = await manager.detail(scoped_request("windows", task_id="missing"))
    assert missing.status_code == expected
    if expected == 404:
        assert json.loads(missing.body)["error"] == "任務不存在或無權存取"
    assert (
        await manager.handoff(scoped_request("windows", task_id="missing"))
    ).status_code == expected
    assert (await manager.state(scoped_request("windows"))).status_code == 200
    available = await manager.detail(scoped_request("windows", task_id="available"))
    assert available.status_code == 200 and json.loads(available.body)["id"] == "available"


async def test_missing_or_revoked_local_task_returns_not_found(activity_service):
    service, task = activity_service
    manager = Sources(Management(service))
    assert (await manager.detail(scoped_request(task_id="missing"))).status_code == 404
    assert (await manager.handoff(scoped_request(task_id="missing"))).status_code == 404
    service.config.clients["owner"].projects = []
    assert (await manager.detail(scoped_request(task_id=task["id"]))).status_code == 404
    assert (await manager.handoff(scoped_request(task_id=task["id"]))).status_code == 404
    assert (await manager.state(scoped_request())).status_code == 200


async def test_local_catalog_reads_projection_with_large_history(activity_service):
    service, task = activity_service
    store = service.store
    with store.db:
        store.db.executemany(
            "INSERT INTO jobs(id,task_id,owner,runner,project,binding,tool,arguments,status,request_id,created,updated,process_id,process_status) "
            "VALUES (?,?,?,?,?,?,'read_process','{}','succeeded',NULL,?,?,?,'completed')",
            (
                (
                    f"history-{index:06}",
                    task["id"],
                    "owner",
                    "local",
                    "project",
                    task["binding"],
                    index,
                    index,
                    "finished-command",
                )
                for index in range(106000)
            ),
        )
    queued = store.enqueue(task, "read_file", {}, "pending", 100)
    queries = []
    store.db.set_trace_callback(queries.append)
    try:
        catalog = Sources(Management(service)).local_catalog("owner")
    finally:
        store.db.set_trace_callback(None)
    assert (
        catalog[0]["_priority"] == 0 and store.job(queued["job_id"], "owner")["status"] == "queued"
    )
    assert not any("result" in query.casefold() for query in queries)
    activity_query = next(query for query in queries if " AS _activity FROM tasks" in query)
    store.db.set_progress_handler(lambda: 1, 5000)
    try:
        activity = store.db.execute(activity_query).fetchone()["_activity"]
    finally:
        store.db.set_progress_handler(None, 0)
    assert activity == store.job(queued["job_id"], "owner")["updated"]


def test_stale_running_is_unconfirmed_without_rewriting_saved_status():
    task = {
        "created_at": 100,
        "state": "observing",
        "runner_online": True,
        "processes": [
            {"process_id": "old", "status": "running", "observed_at": 200},
            {"process_id": "new", "status": "running", "observed_at": 990},
            {"process_id": "done", "status": "completed", "observed_at": 300},
        ],
        "liveness": {"work": {"running_count": 2, "pending_count": 0}},
    }
    fresh = execution_freshness(task, now=1000)
    assert [p["display_status"] for p in fresh["processes"]] == [
        "unconfirmed",
        "running",
        "completed",
    ]
    assert fresh["liveness"]["work"]["confirmed_running_count"] == 1
    assert fresh["liveness"]["work"]["unconfirmed_count"] == 1
    assert fresh["state"] == "observing"
    later = execution_freshness(task, now=1200)
    assert later["state"] == "needs_confirmation"
    assert later["liveness"]["work"]["confirmed_running_count"] == 0
    assert later["liveness"]["work"]["unconfirmed_count"] == 2
    assert "display_status" not in task["processes"][0]
    assert task["processes"][0]["status"] == "running"
    offline = execution_freshness({**task, "runner_online": False}, now=1000)
    assert offline["state"] == "needs_confirmation"


def test_task_times_keep_creation_separate_from_first_real_work(activity_service):
    service, task = activity_service
    store = service.store
    manager = Management(service)
    empty = manager.describe(task)
    assert empty["created_at"] == task["created"] and empty["started_at"] is None
    internal = store.enqueue(task, "read_process", {}, "manage-observe:only", 100)
    assert manager.describe(task)["started_at"] is None
    real = store.enqueue(task, "workspace_info", {}, "first-real-work", 100)
    statements = []
    store.db.set_trace_callback(statements.append)
    try:
        view = manager.describe(task)
    finally:
        store.db.set_trace_callback(None)
    assert view["started_at"] == store.job(real["job_id"], "owner")["created"]
    assert view["started_at"] >= store.job(internal["job_id"], "owner")["created"]
    query = next(sql for sql in statements if "SELECT created AS started_at" in sql)
    assert any(
        "task_job_history" in row[3] for row in store.db.execute("EXPLAIN QUERY PLAN " + query)
    )


def test_finished_legacy_agent_is_not_resurrected_as_an_unconfirmed_process(activity_service):
    service, task = activity_service
    store = service.store

    def complete(tool, result):
        job = store.enqueue(task, tool, {}, None, 100)
        store.claim("local", "instance", 100)
        store.complete("local", job["job_id"], "instance", "succeeded", result)

    complete("subagent_spawn", {"agent_id": "old-agent", "status": "running"})
    complete("read_process", {"process_id": "old-agent", "status": "running"})
    complete("subagent_get", {"agent_id": "old-agent", "status": "completed", "exit_code": 0})
    catalog = Sources(Management(service)).local_catalog("owner")
    assert catalog[0]["_priority"] != 0 and not catalog[0]["_unconfirmed"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"processes": [{"status": "running", "observed_at": "yesterday"}]},
        {"liveness": {"work": {"running_count": None}}},
        {"liveness": {"conversation": []}},
        {"liveness": {"conversation": {"finished_at": "yesterday"}}},
        {"liveness": {"conversation": {"started_at": True}}},
        {"created_at": "2026/11/5"},
    ],
)
async def test_invalid_freshness_data_is_a_source_error(activity_service, monkeypatch, invalid):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    task = {
        "id": "task",
        "title": "Task",
        "runner": "local",
        "project": "project",
        "status": "active",
        "updated": 1,
        **invalid,
    }

    async def upstream(request):
        payload = (
            {"tasks": [task], "runners": [], "next_offset": None, "observed_at": 1}
            if request.url.path.endswith("/state")
            else task
        )
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda owner, source_id: httpx.AsyncClient(
            base_url="https://windows.example",
            transport=httpx.MockTransport(upstream),
        ),
    )
    state = await manager.state(scoped_request("windows"))
    detail = await manager.detail(scoped_request("windows", task_id="task"))
    assert state.status_code == detail.status_code == 502
    assert json.loads(state.body)["source_id"] == "windows"


async def test_legacy_creation_event_is_cached_without_changing_task_activity(harness, monkeypatch):
    service = harness.app.state.service
    task = service.store.create_task("owner", "local/project", "Legacy creation date")
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url=harness.url, token="c" * 40)
    }
    legacy = next(
        route.endpoint.__self__ for route in harness.app.routes if route.path == "/api/manage/state"
    )
    original_describe = legacy.describe

    def old_describe(task):
        result = original_describe(task)
        result.pop("created_at", None)
        result.pop("started_at", None)
        return result

    monkeypatch.setattr(legacy, "describe", old_describe)
    service.store.start_tool_activity(
        task["id"], "model-trace", "read_file", time.time(), window="model-chat"
    )
    service.store.finish_tool_activity(
        task["id"],
        "model-trace",
        service.store.tool_activity(task["id"], "model-chat")["started_at"],
        "returned",
    )
    tables = (
        "tasks",
        "jobs",
        "events",
        "task_tool_activity",
        "task_controllers",
        "task_waits",
        "task_deliveries",
    )
    before = {name: service.store.rows("SELECT * FROM " + name) for name in tables}
    traced = service.traced_call
    calls = []

    async def observe(owner, name, arguments, **kwargs):
        assert name != "task_get"
        calls.append((name, arguments, kwargs.get("track_activity", False)))
        return await traced(owner, name, arguments, **kwargs)

    monkeypatch.setattr(service, "traced_call", observe)
    manager = Sources(Management(service))
    state = json.loads((await manager.state(scoped_request("windows"))).body)
    assert state["tasks"][0]["created_at"] is None
    assert calls == []
    first = json.loads((await manager.detail(scoped_request("windows", task_id=task["id"]))).body)
    event_time = service.store.one(
        "SELECT created FROM events WHERE task_id=? AND kind='task.created'", (task["id"],)
    )["created"]
    assert first["created_at"] == event_time and first["started_at"] is None
    await manager.detail(scoped_request("windows", task_id=task["id"]))
    await manager.handoff(scoped_request("windows", task_id=task["id"]))
    cached_list = json.loads((await manager.state(scoped_request("windows"))).body)
    assert cached_list["tasks"][0]["created_at"] == event_time
    assert calls == [("task_events", {"task_id": task["id"], "after": 0, "limit": 1}, False)]
    assert {name: service.store.rows("SELECT * FROM " + name) for name in tables} == before


async def test_missing_creation_event_stays_unknown_without_expensive_fallback(
    activity_service, monkeypatch
):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    task = {
        "id": "task",
        "title": "Legacy",
        "runner": "local",
        "project": "project",
        "status": "active",
        "updated": 1,
    }
    calls = []

    async def upstream(request):
        if request.method == "POST":
            body = json.loads(request.content)
            calls.append(body)
            assert request.url.path == "/api/call" and body == {
                "name": "task_events",
                "arguments": {"task_id": "task", "after": 0, "limit": 1},
            }
            return httpx.Response(200, json={"events": [], "next_cursor": 0})
        return httpx.Response(200, json=task)

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda owner, source_id: httpx.AsyncClient(
            base_url="https://windows.example",
            transport=httpx.MockTransport(upstream),
        ),
    )
    for _ in range(2):
        response = await manager.detail(scoped_request("windows", task_id="task"))
        data = json.loads(response.body)
        assert (
            response.status_code == 200
            and data["created_at"] is None
            and data["started_at"] is None
        )
    assert len(calls) == 1


def test_catalog_does_not_count_internal_observation_jobs_as_active(activity_service):
    service, task = activity_service
    for prefix in INTERNAL_OBSERVATION_PREFIXES:
        service.store.enqueue(task, "read_process", {}, prefix + "queued", 100)
    manager = Sources(Management(service))
    assert manager.local_catalog("owner")[0]["_priority"] != 0
    service.store.enqueue(task, "read_process", {}, "user-requested-read", 100)
    assert manager.local_catalog("owner")[0]["_priority"] == 0


async def test_archive_requires_write_and_source_confirmation(tmp_path, monkeypatch):
    source = ManagementSource(url="https://windows.example", token="s" * 40)
    config = portal_config(tmp_path / "portal", {"windows": source})
    app = create_app(config)
    manager = app.state.management_sources
    failure = None

    async def upstream(request):
        assert request.method == "POST" and request.url.path == "/api/manage/tasks/same-id/archive"
        if failure is None:
            raise httpx.ConnectError("Offline")
        return httpx.Response(failure)

    monkeypatch.setattr(
        manager,
        "remote_client",
        lambda *_: httpx.AsyncClient(base_url=source.url, transport=httpx.MockTransport(upstream)),
    )
    base = "/api/manage/sources/windows/tasks/same-id/archive"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as client:
            response = await client.post(base, json={"archived": True})
            assert response.status_code == 403
            config.clients["owner"].permissions.add("write")
            assert (await client.post(base, json={"archived": True})).status_code == 502
            failure = 404
            assert (await client.post(base, json={"archived": True})).status_code == 404
            assert manager.archived_ids("owner", "windows") == set()
            for body in ({"archived": "yes"}, {"archived": True, "status": "completed"}, {}):
                assert (await client.post(base, json=body)).status_code == 400
            assert (
                await client.post(base, json={"archived": False}, headers={"Authorization": ""})
            ).status_code == 401
            assert (
                await client.post(base.replace("windows", "missing"), json={"archived": True})
            ).status_code == 400
    finally:
        await app.state.management_sources.close()
        app.state.service.store.close()
        app.state.service.diagnostics.close()


async def test_legacy_archive_migrates_to_remote_task_and_restore_stays_restored(
    harness, tmp_path, monkeypatch
):
    source = ManagementSource(url=harness.url, token="c" * 40, label="Windows")
    config = portal_config(tmp_path / "portal", {"windows": source})
    config.clients["owner"].permissions.add("write")
    app = create_app(config)
    manager = app.state.management_sources
    remote = harness.app.state.service.store
    task_id = remote.create_task("owner", "local/project", "Previously archived")["id"]
    database = app.state.service.store.db
    with database:
        database.execute(
            "INSERT INTO management_archives VALUES ('owner','windows',?,?)",
            (task_id, time.time() - 60),
        )
    legacy_task = harness.app.state.management_sources.management.describe(
        remote.task(task_id, "owner")
    )
    legacy_task.pop("archived")

    async def legacy_source(request):
        assert request.method == "GET" and request.url.path == "/api/manage/state"
        return httpx.Response(
            200,
            json={"tasks": [legacy_task], "runners": [], "observed_at": time.time()},
        )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "portal" * 8},
        ) as portal:
            base = "/api/manage/sources/windows"
            with monkeypatch.context() as legacy:
                legacy.setattr(
                    manager,
                    "remote_client",
                    lambda *_: httpx.AsyncClient(
                        base_url=source.url, transport=httpx.MockTransport(legacy_source)
                    ),
                )
                pending = (await portal.get(base + "/state?archived=archived")).json()
                assert pending["tasks"][0]["archive_pending"] is True
                assert (await portal.post(base + "/refresh", json={"task_id": task_id})).json()[
                    "updates"
                ] == []
                assert remote.task(task_id, "owner")["archived_at"] is None
            manager.catalogs.clear()
            tasks = (await portal.get(base + "/state?archived=archived")).json()["tasks"]
            assert [row["id"] for row in tasks] == [task_id]
            assert tasks[0]["archived"] and not tasks[0]["archive_pending"]
            assert remote.task(task_id, "owner")["archived_at"] is not None
            assert manager.archived_ids("owner", "windows") == set()
            restored = await portal.post(
                base + f"/tasks/{task_id}/archive", json={"archived": False}
            )
            assert restored.status_code == 200
            tasks = (await portal.get(base + "/state")).json()["tasks"]
            assert [row["id"] for row in tasks] == [task_id]
            assert remote.task(task_id, "owner")["archived_at"] is None
    finally:
        await manager.close()
        app.state.service.store.close()
        app.state.service.diagnostics.close()


async def test_legacy_local_archive_pauses_queue_and_cancels_continuation(tmp_path):
    config = ServerConfig(
        state_dir=tmp_path / "source",
        admin_token="a" * 40,
        runners={"local": "r" * 40},
        clients={"owner": Client(token="c" * 40, projects=["local/project"])},
    )
    app = create_app(config)
    service = app.state.service
    store = service.store
    store.register("local", "instance", {"project": "b" * 64})
    task = store.create_task("owner", "local/project", "Previously archived")
    running = store.enqueue(task, "list_files", {}, "in-flight", 100)
    assert [row["id"] for row in store.claim("local", "instance", 1)] == [running["job_id"]]
    queued = store.enqueue(task, "list_files", {}, "queued", 100)
    service.continuations.arm(task["id"], [queued["job_id"]], "old-watch")
    archived_at = time.time() - 60
    with store.db:
        store.db.execute(
            "INSERT INTO management_archives VALUES ('owner','local',?,?)",
            (task["id"], archived_at),
        )
    await app.state.management_sources.close()
    store.close()
    service.diagnostics.close()
    reopened = create_app(config)
    service = reopened.state.service
    store = service.store
    try:
        assert store.task(task["id"], "owner")["archived_at"] == archived_at
        assert service.continuations.current(task["id"])["state"] == "cancelled"
        assert store.claim("local", "instance", 1) == []
        assert store.job(queued["job_id"], "owner")["status"] == "queued"
        store.complete("local", running["job_id"], "instance", "succeeded", {"files": ["done"]})
        assert store.job(running["job_id"], "owner")["result"]["files"] == ["done"]
        with pytest.raises(ValueError, match="Task is archived"):
            store.enqueue(task, "list_files", {}, None, 100)
        other = store.create_task("owner", "local/project", "New work")
        other_job = store.enqueue(other, "list_files", {}, None, 1)
        assert [row["id"] for row in store.claim("local", "instance", 1)] == [other_job["job_id"]]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + "c" * 40},
        ) as client:
            restored = await client.post(
                f"/api/manage/tasks/{task['id']}/archive", json={"archived": False}
            )
            assert restored.status_code == 200
        assert [row["id"] for row in store.claim("local", "instance", 1)] == [queued["job_id"]]
        assert service.continuations.current(task["id"])["state"] == "cancelled"
    finally:
        await reopened.state.management_sources.close()
        store.close()
        service.diagnostics.close()


async def test_complete_project_options_and_environment_filters(activity_service, monkeypatch):
    service, _ = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(
            url="https://windows.example",
            token="s" * 40,
            label="Windows",
            runner_labels={"wsl": "Windows · WSL"},
        )
    }
    manager = Sources(Management(service))
    catalog = [
        {
            "id": str(i),
            "title": str(i),
            "runner": "local",
            "project": "native",
            "status": "active",
            "state": "needs_attention",
            "updated": i,
        }
        for i in range(65)
    ] + [
        {
            "id": "older",
            "title": "old",
            "runner": "wsl",
            "project": "linux",
            "status": "active",
            "state": "needs_attention",
            "updated": 0,
        }
    ]

    async def remote_catalog(owner, source_id):
        return {"tasks": catalog, "runners": [], "observed_at": time.time()}

    monkeypatch.setattr(manager, "remote_catalog", remote_catalog)
    first = json.loads((await manager.state(scoped_request("windows", "limit=1"))).body)
    assert len(first["tasks"]) == 1 and first["total_count"] == 66
    assert first["projects"] == [
        {"runner": "wsl", "project": "linux", "environment_label": "Windows · WSL"},
        {"runner": "local", "project": "native", "environment_label": "Windows"},
    ]
    filtered = json.loads(
        (await manager.state(scoped_request("windows", "project=linux&runner=wsl"))).body
    )
    assert [task["id"] for task in filtered["tasks"]] == ["older"]
    assert filtered["tasks"][0]["state"] == "ready"
    assert filtered["projects"] == first["projects"]
    native = json.loads(
        (await manager.state(scoped_request("windows", "environment=Windows"))).body
    )
    assert native["total_count"] == 65
    assert all(task["environment_label"] == "Windows" for task in native["tasks"])
    attention = json.loads((await manager.state(scoped_request("windows", "state=attention"))).body)
    assert attention["tasks"] == []


async def test_local_and_remote_priorities_agree_on_changed_project_and_old_approval(
    activity_service,
):
    service, task = activity_service
    store = service.store
    manager = Sources(Management(service))
    store.register("local", "instance", {"project": "new-binding"})
    changed = manager.management.describe(task)
    assert changed["state"] == "project_changed"
    assert priority(manager.local_catalog("owner")[0]) == priority(changed) == 1
    assert (
        json.loads((await manager.state(scoped_request(query="state=attention"))).body)[
            "total_count"
        ]
        == 1
    )

    store.register("local", "instance", {"project": task["binding"]})
    job = store.enqueue(task, "exec_command", {}, "legacy-approval", 100)
    with store.db:
        store.db.execute("UPDATE jobs SET status='pending_approval' WHERE id=?", (job["job_id"],))
    store.update_task(task["id"], "owner", "completed", "finished", [])
    completed = manager.management.describe(store.task(task["id"], "owner"))
    assert (
        completed["state"] == "completed" and completed["jobs"][0]["status"] == "pending_approval"
    )
    assert priority(manager.local_catalog("owner")[0]) == priority(completed) == 3
    assert (
        json.loads((await manager.state(scoped_request(query="state=active"))).body)["tasks"] == []
    )


async def test_attention_includes_offline_tasks_with_unanswered_questions(
    activity_service, monkeypatch
):
    service, task = activity_service
    store = service.store
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    store.enqueue(task, "read_file", {}, "pending-offline", 100)
    with store.db:
        store.db.execute("UPDATE runners SET seen=?", (time.time() - 30,))
        store.db.execute(
            "INSERT INTO questions(id,task_id,question,created) VALUES (?,?,?,?)",
            ("offline-question", task["id"], "Which file?", time.time()),
        )

    async def remote_catalog(owner, source_id):
        return {
            "tasks": [manager.management.describe(task)],
            "runners": manager.management.runners(owner),
            "observed_at": time.time(),
        }

    monkeypatch.setattr(manager, "remote_catalog", remote_catalog)
    for source in ("local", "windows"):
        data = json.loads((await manager.state(scoped_request(source, "state=attention"))).body)
        assert data["total_count"] == 1
        assert data["tasks"][0]["unanswered_operator_questions"] == 1


@pytest.mark.parametrize("source_id", ["local", "windows"])
async def test_unfinished_and_completed_filters_intersect_archive_without_resurrecting_work(
    activity_service, monkeypatch, source_id
):
    service, live = activity_service
    store = service.store
    tasks = {"live": live}
    for name in (
        "idle",
        "attention",
        "stale",
        "done_live",
        "done_stale",
        "done_attention",
        "archived_unfinished",
        "archived_completed",
    ):
        tasks[name] = store.create_task("owner", "local/project", name)
    for name in ("live", "stale", "done_live", "done_stale"):
        job = store.enqueue(tasks[name], "exec_command", {}, name, 100)
        store.claim("local", "instance", 1)
        store.complete(
            "local",
            job["job_id"],
            "instance",
            "succeeded",
            {"process_id": job["job_id"], "status": "running"},
        )
        if name in {"stale", "done_stale"}:
            with store.db:
                store.db.execute(
                    "UPDATE jobs SET updated=? WHERE id=?", (time.time() - 3600, job["job_id"])
                )
                store.db.execute(
                    "UPDATE process_states SET observed_at=? WHERE job_id=?",
                    (time.time() - 3600, job["job_id"]),
                )
    residual = store.enqueue(tasks["done_live"], "exec_command", {}, "still-delivering", 100)
    store.claim("local", "instance", 1)
    for name in ("attention", "done_attention", "live"):
        job = store.enqueue(tasks[name], "write_file", {}, "approval-" + name, 100)
        with store.db:
            store.db.execute(
                "UPDATE jobs SET status='pending_approval' WHERE id=?", (job["job_id"],)
            )
    store.update_task(tasks["idle"]["id"], "owner", "waiting", "waiting without tools", [])
    for name in ("done_live", "done_stale", "done_attention", "archived_completed"):
        store.update_task(tasks[name]["id"], "owner", "completed", "finished", [])

    if source_id == "windows":
        service.config.clients["owner"].management_sources = {
            "windows": ManagementSource(url="https://windows.example", token="w" * 40)
        }
    manager = Sources(Management(service))
    if source_id == "windows":
        # Exercise the legacy source HTTP catalog with real stored process/job projections.
        async def upstream(request):
            assert request.method == "GET" and request.url.path == "/api/manage/state"
            return httpx.Response(
                200,
                json={
                    "tasks": [
                        manager.management.describe(store.task(task["id"], "owner"))
                        for task in tasks.values()
                    ],
                    "runners": manager.management.runners("owner"),
                    "next_offset": None,
                    "observed_at": time.time(),
                },
            )

        monkeypatch.setattr(
            manager,
            "remote_client",
            lambda *_: httpx.AsyncClient(
                base_url="https://windows.example", transport=httpx.MockTransport(upstream)
            ),
        )
    for name in ("archived_unfinished", "archived_completed"):
        service.set_task_archive("owner", tasks[name]["id"], time.time())

    unfinished = {"live", "idle", "attention", "stale"}
    completed = {"done_live", "done_stale", "done_attention"}
    for state, archived, expected in (
        ("unfinished", "active", unfinished),
        ("unfinished", "archived", {"archived_unfinished"}),
        ("unfinished", "all", unfinished | {"archived_unfinished"}),
        ("completed", "active", completed),
        ("completed", "archived", {"archived_completed"}),
        ("completed", "all", completed | {"archived_completed"}),
        ("active", "active", {"live"}),
        ("attention", "active", {"attention", "live"}),
        ("unconfirmed", "active", {"stale"}),
        ("all", "active", unfinished | completed),
        ("all", "all", set(tasks)),
    ):
        response = await manager.state(
            scoped_request(source_id, query=f"state={state}&archived={archived}")
        )
        assert response.status_code == 200
        data = json.loads(response.body)
        assert {task["id"] for task in data["tasks"]} == {tasks[name]["id"] for name in expected}, (
            state,
            archived,
        )
        assert data["total_count"] == len(expected) and data["next_offset"] is None
        assert data["scope_counts"] == {
            "unfinished": 4,
            "active": 1,
            "attention": 2,
            "unconfirmed": 1,
        }

    # Completion changes the task list classification, not the saved work observations.
    all_tasks = data["tasks"]
    assert [task["state"] for task in all_tasks[-2:]] == ["archived", "archived"]
    by_id = {task["id"]: task for task in all_tasks}
    assert priority(by_id[live["id"]]) == 0
    assert any(job["status"] == "pending_approval" for job in by_id[live["id"]]["jobs"])
    assert by_id[tasks["done_live"]["id"]]["processes"][0]["status"] == "running"
    assert by_id[tasks["done_stale"]["id"]]["liveness"]["work"]["unconfirmed_count"] == 1
    assert store.job(residual["job_id"], "owner")["status"] == "running"
    for name in completed:
        assert priority(by_id[tasks[name]["id"]]) == 3
    assert all(
        task["_priority"] == 3
        for task in manager.local_catalog("owner")
        if task["status"] == "completed"
    )


def test_task_creation_order_survives_a_shared_clock_tick(activity_service, monkeypatch):
    service, first = activity_service
    monkeypatch.setattr("webcodex.store.time.time", lambda: first["created"])
    second = service.store.create_task("owner", "local/project", "Second")
    third = service.store.create_task("owner", "local/project", "Third")
    assert first["created"] < second["created"] < third["created"]


@pytest.mark.parametrize("source", ["local", "windows"])
async def test_navigation_terms_and_stable_order_before_pagination(activity_service, source):
    service, original = activity_service
    store = service.store
    store.register("local", "instance", {"project": "b" * 64, "kaggle": "b" * 64})
    service.config.clients["owner"].projects.append("local/kaggle")
    target = store.create_task("owner", "local/kaggle", "Santa 2026 independent CUDA search")
    decoy = store.create_task("owner", "local/kaggle", "Santa CPU search")
    store.update_task(target["id"], "owner", "active", "HDD experiments", [])
    extra = store.create_task("owner", "local/project", "A separate task")
    for i in range(65):
        store.create_task("owner", "local/project", f"Z task {i:02}")
    manager = Sources(Management(service))
    if source == "windows":
        service.config.clients["owner"].management_sources = {
            source: ManagementSource(url="https://windows.example", token="w" * 40)
        }
        calls = []
        catalog = [
            manager.management.describe(store.task(task["id"], "owner"))
            for task in store.rows("SELECT id FROM tasks WHERE owner=?", ("owner",))
        ]

        async def upstream(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/sources/local/state"):
                return httpx.Response(400, json={"error": "Unknown management query parameter"})
            offset = int(request.url.params["offset"])
            return httpx.Response(
                200,
                json={
                    "tasks": catalog[offset : offset + 60],
                    "runners": manager.management.runners("owner"),
                    "next_offset": offset + 60 if offset + 60 < len(catalog) else None,
                    "observed_at": time.time(),
                },
            )

        manager.remote_client = lambda *_: httpx.AsyncClient(
            base_url="https://windows.example", transport=httpx.MockTransport(upstream)
        )

    async def query(value):
        result = await manager.state(scoped_request(source, value))
        assert result.status_code == 200
        return json.loads(result.body)

    separated = await query("q=CUDA%20Santa%20HDD&match=terms&window=1")
    assert [t["id"] for t in separated["tasks"]] == [target["id"]]
    assert separated["total_count"] == 1 and separated["next_offset"] is None
    across = await query("q=kaggle%20CUDA&match=terms&window=1")
    assert [t["id"] for t in across["tasks"]] == [target["id"]]
    wrong = await query("q=Santa%20CUDA&match=terms&project=project&window=60")
    assert wrong["total_count"] == 0
    first = await query("order=project&window=1")
    assert first["total_count"] == 69 and first["next_offset"] == 1
    assert first["tasks"][0]["id"] == target["id"]  # alphabetic project, then task title
    by_title = await query("order=title&window=1")
    assert by_title["tasks"][0]["id"] == extra["id"]
    by_created = await query("order=created&window=1")
    assert by_created["tasks"][0]["title"] == "Z task 64"
    store.update_task(decoy["id"], "owner", "active", "updated", [])
    if source == "local":
        assert (await query("order=project&window=1"))["tasks"][0]["id"] == target["id"]
    else:
        assert "/api/manage/state" in calls
    await manager.close()


async def test_invalid_navigation_parameters_are_rejected(activity_service):
    service, _ = activity_service
    manager = Sources(Management(service))
    with pytest.raises(ValueError, match="Invalid task order"):
        await manager.state(scoped_request(query="order=bogus"))
    with pytest.raises(ValueError, match="Invalid task search mode"):
        await manager.state(scoped_request(query="match=bogus"))
    await manager.close()


async def test_navigation_legacy_window_limits_reads_to_matching_scope(activity_service):
    service, _ = activity_service
    store = service.store
    manager = Sources(Management(service))
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    target = store.create_task("owner", "local/project", "Santa 2026 CUDA")
    for index in range(65):
        store.create_task("owner", "local/project", f"Santa CPU {index:02}")
    for index in range(100):
        old = store.create_task("owner", "local/project", f"Unrelated history {index}")
        store.update_task(old["id"], "owner", "completed", "", [])
    calls = []

    async def upstream(request):
        assert request.url.path == "/api/manage/sources/local/state"
        params = request.url.params
        calls.append(dict(params))
        if "order" in params or "match" in params:
            return httpx.Response(400, json={"error": "Unknown management query parameter"})
        result = await manager.state(scoped_request(query=request.url.query.decode()))
        return httpx.Response(result.status_code, json=json.loads(result.body))

    manager.remote_client = lambda *_: httpx.AsyncClient(
        base_url="https://windows.example", transport=httpx.MockTransport(upstream)
    )
    result = json.loads(
        (
            await manager.state(
                scoped_request(
                    "windows", "q=Santa%20CUDA&match=terms&order=title&state=unfinished&window=2"
                )
            )
        ).body
    )
    assert result["total_count"] == 1
    assert [task["id"] for task in result["tasks"]] == [target["id"]]
    assert len(calls) == 3
    assert calls[1]["q"] == calls[2]["q"] == "santa"
    assert calls[1]["state"] == calls[2]["state"] == "unfinished"
    assert calls[2]["window"] == "66"
    await manager.close()


@pytest.mark.parametrize("count", [0, 1, 10, 11, 50, 51, 100, 101])
async def test_navigation_scope_counts_ignore_search_history_and_saved_ids(
    activity_service, monkeypatch, count
):
    service, original = activity_service
    store = service.store
    tasks = [original]
    if count == 0:
        service.set_task_archive("owner", original["id"], time.time())
        tasks = []
    for index in range(max(0, count - 1)):
        tasks.append(store.create_task("owner", "local/project", f"Scale {index:03}"))
    completed = store.create_task("owner", "local/project", "Completed")
    store.update_task(completed["id"], "owner", "completed", "", [])
    archived = store.create_task("owner", "local/project", "Archived")
    service.set_task_archive("owner", archived["id"], time.time())
    foreign = store.create_task("other", "local/project", "Other owner")
    store.register("local", "instance", {"project": "b" * 64, "kaggle": "b" * 64})
    service.config.clients["owner"].projects.append("local/kaggle")
    store.create_task("owner", "local/kaggle", "Other project")
    manager = Sources(Management(service))
    catalog_calls, described = [], []
    original_catalog, original_describe = manager.local_catalog, manager.management.describe

    def catalog(owner):
        catalog_calls.append(owner)
        return original_catalog(owner)

    def describe(task):
        described.append(task["id"])
        return original_describe(task)

    monkeypatch.setattr(manager, "local_catalog", catalog)
    monkeypatch.setattr(manager.management, "describe", describe)
    counts = {"unfinished": count, "active": 0, "attention": 0, "unconfirmed": 0}
    for params in (
        {"q": "no such title", "state": "completed", "archived": "all"},
        {"ids": "[]", "state": "unfinished"},
        {"ids": json.dumps([foreign["id"]]), "state": "all"},
        {"archived": "archived", "state": "all"},
    ):
        query = str(httpx.QueryParams({"project": "project", "window": "1", **params}))
        data = json.loads((await manager.state(scoped_request(query=query))).body)
        assert data["scope_counts"] == counts
    assert len(catalog_calls) == 4
    assert set(described) <= {archived["id"], original["id"] if count == 0 else archived["id"]}
    if count:
        # This task is beyond the default 60-row page at 83/101 tasks.
        target = tasks[-1]
        query = str(
            httpx.QueryParams(
                {
                    "ids": json.dumps([target["id"]]),
                    "order": "title",
                    "window": 1,
                    "project": "project",
                }
            )
        )
        data = json.loads((await manager.state(scoped_request(query=query))).body)
        assert [task["id"] for task in data["tasks"]] == [target["id"]]
        assert data["total_count"] == 1 and data["next_offset"] is None
        assert data["scope_counts"] == counts
        assert described[-1] == target["id"]
    await manager.close()


@pytest.mark.parametrize(
    "value", ["null", "{}", '"task"', "[null]", '["../task"]', json.dumps(["task"] * 201)]
)
async def test_navigation_saved_ids_reject_invalid_inputs(activity_service, value):
    service, _ = activity_service
    manager = Sources(Management(service))
    with pytest.raises(ValueError, match="Task IDs must be an array"):
        await manager.state(scoped_request(query=str(httpx.QueryParams({"ids": value}))))
    await manager.close()


async def test_navigation_old_window_seeks_saved_ids_without_reading_history(activity_service):
    service, original = activity_service
    manager = Sources(Management(service))
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    tasks = [original]
    for index in range(100):
        tasks.append(service.store.create_task("owner", "local/project", f"Task {index:03}"))
    targets = [tasks[82], tasks[100]]
    calls = []

    async def upstream(request):
        assert request.url.path == "/api/manage/sources/local/state"
        params = request.url.params
        calls.append(dict(params))
        if set(params).intersection({"ids", "order", "match"}):
            return httpx.Response(400, json={"error": "Unknown management query parameter"})
        result = await manager.state(scoped_request(query=request.url.query.decode()))
        data = json.loads(result.body)
        data.pop("scope_counts")  # An old source's partial window has no scope counts.
        return httpx.Response(result.status_code, json=data)

    manager.remote_client = lambda *_: httpx.AsyncClient(
        base_url="https://windows.example", transport=httpx.MockTransport(upstream)
    )
    params = {
        "ids": json.dumps([task["id"] for task in targets]),
        "state": "unfinished",
        "order": "title",
        "window": 1,
    }
    data = json.loads(
        (await manager.state(scoped_request("windows", str(httpx.QueryParams(params))))).body
    )
    assert data["total_count"] == 2 and data["next_offset"] == 1
    assert data["tasks"][0]["id"] == targets[0]["id"]
    assert data["tasks"][0]["source_id"] == "windows"
    assert "scope_counts" not in data
    assert len(calls) == 3
    assert {call["q"] for call in calls[1:]} == {task["id"] for task in targets}
    assert all(call["window"] == "1" and call["state"] == "unfinished" for call in calls[1:])
    empty = json.loads((await manager.state(scoped_request("windows", "ids=[]&window=60"))).body)
    assert empty["tasks"] == [] and empty["total_count"] == 0 and empty["next_offset"] is None
    assert len(calls) == 5 and calls[-1]["window"] == "1"
    await manager.close()


async def test_navigation_remote_counts_preserved_with_environment_scope(activity_service):
    service, original = activity_service
    store = service.store
    store.register("wsl", "instance", {"project": "b" * 64})
    service.config.clients["owner"].projects.append("wsl/project")
    remote_task = store.create_task("owner", "wsl/project", "WSL task")
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(
            url="https://windows.example",
            token="w" * 40,
            label="Windows",
            runner_labels={"wsl": "WSL"},
        )
    }
    manager = Sources(Management(service))
    calls = []

    async def upstream(request):
        assert request.url.path == "/api/manage/sources/local/state"
        calls.append(dict(request.url.params))
        result = await manager.state(scoped_request(query=request.url.query.decode()))
        return httpx.Response(result.status_code, json=json.loads(result.body))

    manager.remote_client = lambda *_: httpx.AsyncClient(
        base_url="https://windows.example", transport=httpx.MockTransport(upstream)
    )
    for environment, task_id in [("Windows", original["id"]), ("WSL", remote_task["id"])]:
        params = {"window": 1, "environment": environment, "q": "no such task"}
        result = json.loads(
            (await manager.state(scoped_request("windows", str(httpx.QueryParams(params))))).body
        )
        assert result["tasks"] == []
        assert result["scope_counts"] == {
            "unfinished": 1,
            "active": 0,
            "attention": 0,
            "unconfirmed": 0,
        }
        params.pop("q")
        params["ids"] = json.dumps([task_id])
        result = json.loads(
            (await manager.state(scoped_request("windows", str(httpx.QueryParams(params))))).body
        )
        assert [task["id"] for task in result["tasks"]] == [task_id]
    assert len(calls) == 4
    await manager.close()


async def test_navigation_preferences_are_scoped_to_authenticated_client(activity_service):
    service, _ = activity_service
    manager = Sources(Management(service))
    for owner in ("owner", "other"):
        data = json.loads((await manager.listing(scoped_request(owner=owner))).body)
        assert data["preference_scope"] == owner
        assert service.config.clients[owner].token not in json.dumps(data)
    await manager.close()


async def test_task_center_compact_plan_progress_uses_only_selected_records(
    activity_service, monkeypatch
):
    service, original = activity_service
    store = service.store
    plans = [
        [
            {
                "step": f"Step {i + 1}",
                "status": "completed" if i < done else "in_progress" if i == done else "pending",
            }
            for i in range(8)
        ]
        for done in (1, 7, 8)
    ]
    tasks = [original] + [
        store.create_task("owner", "local/project", f"Progress {i}") for i in range(3)
    ]
    for task, plan in zip(tasks, plans, strict=False):
        store.update_task(task["id"], "owner", "active", "Latest task report", plan)
    for i in range(100):
        store.create_task("owner", "local/project", f"Unrelated {i}")
    manager = Sources(Management(service))
    read_ids = []
    original_task = manager.management.task

    def read_task(owner, task_id):
        read_ids.append(task_id)
        return original_task(owner, task_id)

    monkeypatch.setattr(manager.management, "task", read_task)
    for index, task in enumerate(tasks):
        query = str(httpx.QueryParams({"ids": json.dumps([task["id"]]), "window": 1}))
        data = json.loads((await manager.state(scoped_request(query=query))).body)
        row = data["tasks"][0]
        assert "plan" not in row
        assert data["total_count"] == 1
        if index < len(plans):
            expected = (1, 7, 8)[index]
            assert row["plan_progress"] == {
                "completed": expected,
                "total": 8,
                "current_step": f"Step {expected + 1}" if expected < 8 else None,
                "reported_at": store.task(task["id"], "owner")["updated"],
            }
        else:
            assert row["plan_progress"] is None
    assert read_ids == [task["id"] for task in tasks]
    # A plan-only update must reach the next list response without a detail request.
    store.update_task(original["id"], "owner", "active", "New report", plans[1])
    query = str(httpx.QueryParams({"ids": json.dumps([original["id"]]), "window": 1}))
    refreshed = json.loads((await manager.state(scoped_request(query=query))).body)
    assert refreshed["tasks"][0]["plan_progress"]["completed"] == 7
    assert read_ids[-1] == original["id"]
    await manager.close()


async def test_task_center_remote_progress_passthrough_and_legacy_missing(activity_service):
    service, original = activity_service
    service.config.clients["owner"].management_sources = {
        "windows": ManagementSource(url="https://windows.example", token="w" * 40)
    }
    manager = Sources(Management(service))
    progress = {"completed": 7, "total": 8, "current_step": "Review", "reported_at": time.time()}
    row = manager.management.describe(service.store.task(original["id"], "owner"))
    payload = {
        "tasks": [{**row, "plan_progress": progress}],
        "total_count": 1,
        "next_offset": None,
        "runners": [],
        "projects": [],
        "observed_at": time.time(),
    }
    paths = []

    def upstream(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=payload)

    source = service.config.clients["owner"].management_sources["windows"]
    manager.clients[("owner", "windows", source.url, source.token)] = httpx.AsyncClient(
        base_url=source.url, transport=httpx.MockTransport(upstream)
    )
    data = json.loads((await manager.state(scoped_request("windows", "window=1"))).body)
    assert data["tasks"][0]["plan_progress"] == progress
    del payload["tasks"][0]["plan_progress"]
    legacy = json.loads((await manager.state(scoped_request("windows", "window=1"))).body)
    assert "plan_progress" not in legacy["tasks"][0]
    assert paths == ["/api/manage/sources/local/state"] * 2
    await manager.close()


@pytest.mark.parametrize("source_id", ["local", "windows"])
async def test_task_center_progress_detail_updates_and_clears(activity_service, source_id):
    service, task = activity_service
    manager = Sources(Management(service))
    if source_id == "windows":
        source = ManagementSource(url="https://windows.example", token="w" * 40)
        service.config.clients["owner"].management_sources = {"windows": source}

        def upstream(request):
            assert request.url.path == "/api/manage/tasks/" + task["id"]
            record = service.store.task(task["id"], "owner")
            return httpx.Response(
                200, json={**manager.management.describe(record), "plan": record["plan"]}
            )

        manager.clients[("owner", "windows", source.url, source.token)] = httpx.AsyncClient(
            base_url=source.url, transport=httpx.MockTransport(upstream)
        )
    for completed in (1, 7, None):
        plan = (
            [
                {
                    "step": f"Step {i + 1}",
                    "status": "completed"
                    if i < completed
                    else "in_progress"
                    if i == completed
                    else "pending",
                }
                for i in range(8)
            ]
            if completed is not None
            else []
        )
        service.store.update_task(task["id"], "owner", "active", "Progress update", plan)
        detail = await manager.detail_data("owner", source_id, task["id"])
        assert detail["plan"] == plan
        if completed is None:
            assert detail["plan_progress"] is None
        else:
            assert detail["plan_progress"]["completed"] == completed
            assert detail["plan_progress"]["total"] == 8
            assert detail["plan_progress"]["current_step"] == f"Step {completed + 1}"
            assert detail["plan_progress"]["reported_at"] == detail["updated"]
    await manager.close()
