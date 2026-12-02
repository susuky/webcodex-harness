from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from webcodex.config import Client, ManagementLogin, ManagementSource, ServerConfig
from webcodex.management_auth import COOKIE, hash_password
from webcodex.server import create_app

ORIGIN = "https://management.test"
REMOTE = "https://question-source.test"


def application(path, *, origin=ORIGIN, owner="owner", token="c" * 40):
    config = ServerConfig(
        state_dir=path,
        public_url=origin,
        allowed_hosts=[httpx.URL(origin).host],
        admin_token="a" * 40,
        runners={"local": "r" * 40},
        clients={
            owner: Client(token=token, projects=["local/project"], permissions={"read", "write"}),
            "other": Client(
                token="d" * 40, projects=["local/project"], permissions={"read", "write"}
            ),
        },
    )
    app = create_app(config)
    service = app.state.service
    service.store.register("local", "instance", {"project": "b" * 64})
    task = service.store.create_task(owner, "local/project", "Answer an existing question")
    return SimpleNamespace(
        app=app,
        config=config,
        service=service,
        sources=app.state.management_sources,
        owner=owner,
        token=token,
        task=task,
    )


async def close(application):
    await application.sources.close()
    application.service.store.close()
    application.service.diagnostics.close()


@pytest.fixture
async def portal(tmp_path):
    app = application(tmp_path / "portal")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.app),
            base_url=ORIGIN,
            headers={"Authorization": "Bearer " + app.token},
        ) as client:
            app.client = client
            yield app
    finally:
        await close(app)


@pytest.fixture
async def remote(portal, tmp_path):
    app = application(tmp_path / "source", origin=REMOTE, owner="source-owner", token="s" * 40)
    source = ManagementSource(url=REMOTE, token=app.token)
    portal.config.clients[portal.owner].management_sources["remote"] = source
    app.calls = []
    transport = httpx.ASGITransport(app=app.app)

    async def upstream(request):
        app.calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "authorization": request.headers.get("Authorization"),
                "body": json.loads(request.content) if request.content else None,
            }
        )
        if request.method == "POST" and hasattr(app, "answer_response"):
            status, body = app.answer_response
            return httpx.Response(status, json=body)
        response = await transport.handle_async_request(request)
        if request.method == "GET" and hasattr(app, "capability_override"):
            await response.aread()
            body = response.json()
            if app.capability_override is None:
                body.pop("can_answer_questions", None)
            else:
                body["can_answer_questions"] = app.capability_override
            return httpx.Response(response.status_code, json=body)
        return response

    portal.sources.clients[(portal.owner, "remote", source.url, source.token)] = httpx.AsyncClient(
        base_url=REMOTE,
        headers={"Authorization": "Bearer " + source.token},
        transport=httpx.MockTransport(upstream),
    )
    try:
        yield app
    finally:
        await close(app)


def add_question(app, question_id="question-one", *, task=None, answer=None):
    with app.service.store.db:
        app.service.store.db.execute(
            "INSERT INTO questions(id,task_id,question,answer,created) VALUES (?,?,?,?,?)",
            (
                question_id,
                (task or app.task)["id"],
                "Which version should be used?",
                answer,
                time.time(),
            ),
        )


def add_answered_question(
    app,
    question_id,
    *,
    task=None,
    question="Which version should be used?",
    answer="Use v2",
    created=10.0,
    answered_at=20.0,
):
    task_id = (task or app.task)["id"]
    with app.service.store.db:
        app.service.store.db.execute(
            "INSERT INTO questions(id,task_id,question,answer,created) VALUES (?,?,?,?,?)",
            (question_id, task_id, question, answer, created),
        )
        app.service.store.db.execute(
            "INSERT INTO events(task_id,kind,data,created) VALUES (?,?,?,?)",
            (task_id, "question.answered", json.dumps({"question_id": question_id}), answered_at),
        )
    return {
        "id": question_id,
        "question": question,
        "answer": answer,
        "created": created,
        "answered_at": answered_at,
    }


def path(task_id, question_id="question-one", *, source=None):
    prefix = "/api/manage/" + (f"sources/{source}/" if source else "")
    return f"{prefix}tasks/{task_id}/questions/{question_id}/answer"


def execution_state(app):
    return {
        table: app.service.store.rows("SELECT * FROM " + table)
        for table in ("tasks", "jobs", "process_states", "task_controllers")
    }


@pytest.mark.parametrize("source", [None, "local"])
async def test_answer_changes_only_the_selected_question(portal, source):
    store = portal.service.store
    add_question(portal)
    add_question(portal, "question-two")
    other = store.create_task(portal.owner, "local/project", "Other task")
    add_question(portal, "other-question", task=other)
    portal.task = store.update_task(
        portal.task["id"],
        portal.owner,
        "waiting",
        "Waiting for a version",
        [{"step": "Use the selected version", "status": "pending"}],
    )
    job = store.enqueue(portal.task, "exec_command", {}, "existing-work", 100)
    store.claim("local", "instance", 1)
    store.complete(
        "local",
        job["job_id"],
        "instance",
        "succeeded",
        {"process_id": job["job_id"], "status": "running"},
    )
    before = execution_state(portal)
    started = time.time()
    response = await portal.client.post(
        path(portal.task["id"], source=source), json={"answer": "Use v2"}
    )
    assert response.status_code == 200
    result = response.json()
    assert result["task_id"] == portal.task["id"]
    assert result["question_id"] == "question-one"
    assert result["answered"] is True
    assert result["remaining_questions"] == 1
    assert started <= result["answered_at"] <= time.time()
    assert "updated" not in result
    if source:
        assert result["source_id"] == source
    assert execution_state(portal) == before
    assert store.one("SELECT answer FROM questions WHERE id='question-one'")["answer"] == "Use v2"
    assert store.one("SELECT answer FROM questions WHERE id='question-two'")["answer"] is None
    assert store.one("SELECT answer FROM questions WHERE id='other-question'")["answer"] is None
    detail = (await portal.client.get("/api/manage/tasks/" + portal.task["id"])).json()
    assert [q["id"] for q in detail["pending_questions"]] == ["question-two"]
    assert detail["unanswered_operator_questions"] == 1
    question = store.one("SELECT id,question,answer,created FROM questions WHERE id='question-one'")
    answer_event = store.one(
        "SELECT created FROM events WHERE task_id=? AND kind='question.answered'",
        (portal.task["id"],),
    )
    assert detail["answered_questions"] == [{**question, "answered_at": answer_event["created"]}]
    again = await portal.client.post(
        path(portal.task["id"], source=source), json={"answer": "Replace"}
    )
    assert again.status_code == 409
    assert store.one("SELECT answer FROM questions WHERE id='question-one'")["answer"] == "Use v2"
    events = store.rows("SELECT data FROM events WHERE kind='question.answered'")
    assert [json.loads(row["data"]) for row in events] == [{"question_id": "question-one"}]


async def test_remaining_question_count_is_not_limited_to_a_page(portal):
    with portal.service.store.db:
        portal.service.store.db.executemany(
            "INSERT INTO questions(id,task_id,question,created) VALUES (?,?,?,?)",
            [(f"question-{index}", portal.task["id"], "Version?", 1.0) for index in range(102)],
        )
    response = await portal.client.post(
        path(portal.task["id"], "question-101"), json={"answer": "v2"}
    )
    assert response.status_code == 200
    assert response.json()["remaining_questions"] == 101


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        {"answer": None},
        {"answer": 1},
        {"answer": ""},
        {"answer": " \n\t "},
        {"answer": "x" * 16001},
        {"answer": "v2", "task_id": "another-task"},
    ],
    ids=["missing", "array", "null", "number", "empty", "whitespace", "long", "extra-field"],
)
async def test_invalid_answers_leave_the_question_unanswered(portal, body):
    add_question(portal)
    response = await portal.client.post(path(portal.task["id"]), json=body)
    assert response.status_code == 400
    assert portal.service.store.one("SELECT answer FROM questions")["answer"] is None
    assert portal.service.store.rows("SELECT id FROM events WHERE kind='question.answered'") == []


async def test_answer_accepts_the_existing_sixteen_thousand_character_limit(portal):
    add_question(portal)
    response = await portal.client.post(path(portal.task["id"]), json={"answer": "字" * 16000})
    assert response.status_code == 200
    assert len(portal.service.store.one("SELECT answer FROM questions")["answer"]) == 16000


@pytest.mark.parametrize(
    "case", ["other-task", "other-owner", "removed-project", "missing-question"]
)
async def test_answer_checks_task_owner_project_and_question_binding(portal, case):
    add_question(portal)
    task_id, question_id = portal.task["id"], "question-one"
    if case == "other-task":
        other = portal.service.store.create_task(portal.owner, "local/project", "Another task")
        add_question(portal, "other-question", task=other)
        question_id = "other-question"
    elif case == "other-owner":
        task_id = portal.service.store.create_task("other", "local/project", "Another owner")["id"]
    elif case == "removed-project":
        portal.config.clients[portal.owner].projects.clear()
    else:
        question_id = "missing-question"
    response = await portal.client.post(
        path(task_id, question_id, source="local"), json={"answer": "v2"}
    )
    assert response.status_code == 404
    assert all(
        row["answer"] is None for row in portal.service.store.rows("SELECT answer FROM questions")
    )


@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("state", ["active", "completed", "archived"])
async def test_detail_capability_matches_current_permissions_and_task_state(
    portal, writable, state
):
    add_question(portal)
    answered = add_answered_question(portal, "completed-question")
    if not writable:
        portal.config.clients[portal.owner].permissions.remove("write")
    with portal.service.store.db:
        if state == "completed":
            portal.service.store.db.execute("UPDATE tasks SET status='completed'")
        elif state == "archived":
            portal.service.store.db.execute("UPDATE tasks SET archived_at=?", (time.time(),))
    for prefix in ("/api/manage/tasks/", "/api/manage/sources/local/tasks/"):
        detail = (await portal.client.get(prefix + portal.task["id"])).json()
        assert detail["can_answer_questions"] is (writable and state == "active")
        assert detail["answered_questions"] == [answered]
    if writable and state == "active":
        portal.config.clients[portal.owner].permissions.remove("write")
    response = await portal.client.post(path(portal.task["id"]), json={"answer": "v2"})
    assert response.status_code == (409 if writable and state != "active" else 403)
    assert portal.service.store.one("SELECT answer FROM questions")["answer"] is None


async def test_answer_still_requires_read_permission(portal):
    add_question(portal)
    portal.config.clients[portal.owner].permissions.remove("read")
    response = await portal.client.post(path(portal.task["id"]), json={"answer": "v2"})
    assert response.status_code == 400
    assert "Read permission" in response.json()["error"]
    assert portal.service.store.one("SELECT answer FROM questions")["answer"] is None


async def test_answer_uses_management_cookie_and_origin_without_admin_access(portal):
    add_question(portal)
    add_question(portal, "question-two")
    portal.config.management_login = ManagementLogin(
        client_id=portal.owner, username="operator", password_hash=hash_password("test-password")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=portal.app), base_url=ORIGIN
    ) as browser:
        endpoint = path(portal.task["id"], source="local")
        assert (await browser.post(endpoint, json={"answer": "v2"})).status_code == 401
        login = await browser.post(
            "/api/manage/login",
            json={"username": "operator", "password": "test-password"},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        for origin in (None, "https://unrelated.test"):
            headers = {"Origin": origin} if origin else {}
            assert (
                await browser.post(endpoint, json={"answer": "v2"}, headers=headers)
            ).status_code == 403
        assert (
            portal.service.store.one("SELECT answer FROM questions WHERE id='question-one'")[
                "answer"
            ]
            is None
        )
        assert (
            await browser.post(endpoint, json={"answer": "v2"}, headers={"Origin": ORIGIN})
        ).status_code == 200
        secret = browser.cookies.get(COOKIE)
        for forbidden in ("/api/admin/questions/question-two", "/api/call", "/mcp"):
            response = await browser.post(
                forbidden, json={"answer": "v2"}, headers={"Cookie": f"{COOKIE}={secret}"}
            )
            assert response.status_code == 401
        portal.app.state.management_auth.sessions[secret] = (portal.owner, time.time() - 1)
        expired = await browser.post(
            path(portal.task["id"], "question-two"),
            json={"answer": "v2"},
            headers={"Origin": ORIGIN},
        )
        assert expired.status_code == 401


async def test_remote_answer_uses_the_fixed_route_and_source_client(portal, remote):
    add_question(remote)
    add_question(remote, "question-two")
    detail_path = "/api/manage/sources/remote/tasks/" + remote.task["id"]
    detail = (await portal.client.get(detail_path)).json()
    assert detail["can_answer_questions"] is True
    remote.task = remote.service.store.update_task(
        remote.task["id"],
        remote.owner,
        "waiting",
        "Waiting for a version",
        [{"step": "Use the selected version", "status": "pending"}],
    )
    before = execution_state(remote)
    key = (portal.owner, "remote")
    portal.sources.catalogs[key] = (time.monotonic(), {"tasks": []})
    response = await portal.client.post(
        path(remote.task["id"], source="remote"), json={"answer": "Use v2"}
    )
    assert response.status_code == 200
    assert response.json()["source_id"] == "remote"
    assert response.json()["remaining_questions"] == 1
    assert execution_state(remote) == before
    assert key not in portal.sources.catalogs
    assert remote.calls == [
        {
            "method": "GET",
            "path": "/api/manage/tasks/" + remote.task["id"],
            "authorization": "Bearer " + remote.token,
            "body": None,
        },
        {
            "method": "POST",
            "path": path(remote.task["id"]),
            "authorization": "Bearer " + remote.token,
            "body": {"answer": "Use v2"},
        },
    ]
    answered_detail = (await portal.client.get(detail_path)).json()
    question = remote.service.store.one(
        "SELECT id,question,answer,created FROM questions WHERE id='question-one'"
    )
    answer_event = remote.service.store.one(
        "SELECT created FROM events WHERE task_id=? AND kind='question.answered'",
        (remote.task["id"],),
    )
    assert answered_detail["answered_questions"] == [
        {**question, "answered_at": answer_event["created"]}
    ]
    assert [item["id"] for item in answered_detail["pending_questions"]] == ["question-two"]


@pytest.mark.parametrize("capability", [None, False, "true", 1])
async def test_legacy_or_non_boolean_remote_capability_stays_disabled(portal, remote, capability):
    remote.capability_override = capability
    response = await portal.client.get("/api/manage/sources/remote/tasks/" + remote.task["id"])
    assert response.status_code == 200
    assert response.json()["can_answer_questions"] is False


@pytest.mark.parametrize("scope", ["portal-readonly", "source-readonly", "legacy-archive"])
async def test_remote_capability_and_answer_respect_both_permission_scopes(portal, remote, scope):
    add_question(remote)
    if scope == "portal-readonly":
        portal.config.clients[portal.owner].permissions.remove("write")
    elif scope == "source-readonly":
        remote.config.clients[remote.owner].permissions.remove("write")
    else:
        with portal.service.store.db:
            portal.service.store.db.execute(
                "INSERT INTO management_archives VALUES (?,?,?,?)",
                (portal.owner, "remote", remote.task["id"], time.time()),
            )
    detail = (
        await portal.client.get("/api/manage/sources/remote/tasks/" + remote.task["id"])
    ).json()
    assert detail["can_answer_questions"] is False
    remote.calls.clear()
    response = await portal.client.post(
        path(remote.task["id"], source="remote"), json={"answer": "v2"}
    )
    assert response.status_code == (409 if scope == "legacy-archive" else 403)
    assert len(remote.calls) == (1 if scope == "source-readonly" else 0)
    assert remote.service.store.one("SELECT answer FROM questions")["answer"] is None


@pytest.mark.parametrize("status", [401, 403, 404, 409, 502])
async def test_remote_answer_preserves_permission_conflict_and_support_failures(
    portal, remote, status
):
    add_question(remote)
    remote.answer_response = (status, {"error": "Synthetic source result"})
    response = await portal.client.post(
        path(remote.task["id"], source="remote"), json={"answer": "v2"}
    )
    assert response.status_code == (403 if status == 401 else status)
    assert len(remote.calls) == 1
    assert remote.calls[0]["path"] == path(remote.task["id"])
    assert remote.service.store.one("SELECT answer FROM questions")["answer"] is None


async def test_remote_answer_requires_confirmation_for_the_same_question(portal, remote):
    remote.answer_response = (
        200,
        {
            "task_id": remote.task["id"],
            "question_id": "another-question",
            "answered": True,
            "remaining_questions": 0,
            "answered_at": time.time(),
        },
    )
    response = await portal.client.post(
        path(remote.task["id"], source="remote"), json={"answer": "v2"}
    )
    assert response.status_code == 502


async def test_empty_answered_questions_are_explicit_in_detail_only(portal):
    for prefix in ("/api/manage/tasks/", "/api/manage/sources/local/tasks/"):
        response = await portal.client.get(prefix + portal.task["id"])
        assert response.status_code == 200
        assert response.json()["answered_questions"] == []
    for endpoint in (
        "/api/manage/state?catalog=1",
        "/api/manage/sources/local/state?state=all&window=60",
    ):
        response = await portal.client.get(endpoint)
        assert response.status_code == 200
        assert "answered_questions" not in response.json()["tasks"][0]


async def test_answered_questions_show_the_latest_thirty_without_removing_saved_answers(portal):
    expected = [
        add_answered_question(
            portal,
            f"decision-{index:02}",
            question=f"Which version for step {index}?",
            answer=f"Use v{index}\n保留原始結果",
            created=1000.0 + index,
            answered_at=2000.0 + index,
        )
        for index in range(35)
    ]
    add_question(portal, "pending-decision")
    store = portal.service.store
    other_task = store.create_task(portal.owner, "local/project", "Another task")
    other_owner = store.create_task("other", "local/project", "Another owner")
    add_answered_question(portal, "other-task-answer", task=other_task, answered_at=3000.0)
    add_answered_question(portal, "other-owner-answer", task=other_owner, answered_at=4000.0)
    for prefix in ("/api/manage/tasks/", "/api/manage/sources/local/tasks/"):
        response = await portal.client.get(prefix + portal.task["id"])
        assert response.status_code == 200
        detail = response.json()
        assert detail["answered_questions"] == list(reversed(expected))[:30]
        assert [item["id"] for item in detail["pending_questions"]] == ["pending-decision"]
    assert (
        store.one(
            "SELECT count(*) AS count FROM questions WHERE task_id=? AND answer IS NOT NULL",
            (portal.task["id"],),
        )["count"]
        == 35
    )
    assert (
        store.one("SELECT answer FROM questions WHERE id='decision-00'")["answer"]
        == expected[0]["answer"]
    )
    for endpoint in (
        "/api/manage/state?catalog=1",
        "/api/manage/sources/local/state?state=all&window=60",
    ):
        data = (await portal.client.get(endpoint)).json()
        assert all("answered_questions" not in task for task in data["tasks"])


@pytest.mark.parametrize(
    ("denied_scope", "expected_status"),
    [("other-owner", 404), ("removed-project", 404), ("removed-read", 400)],
)
async def test_answered_questions_use_the_task_read_scope(portal, denied_scope, expected_status):
    task = portal.task
    if denied_scope == "other-owner":
        task = portal.service.store.create_task("other", "local/project", "Private decision")
    add_answered_question(portal, "private-decision", task=task, answer="Private selected version")
    if denied_scope == "removed-project":
        portal.config.clients[portal.owner].projects.clear()
    elif denied_scope == "removed-read":
        portal.config.clients[portal.owner].permissions.remove("read")
    response = await portal.client.get("/api/manage/sources/local/tasks/" + task["id"])
    assert response.status_code == expected_status
    assert "Private selected version" not in response.text
    assert "answered_questions" not in response.json()
