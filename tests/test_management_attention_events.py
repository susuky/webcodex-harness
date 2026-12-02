from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy

from webcodex.config import ManagementSource
from webcodex.management import Management
from webcodex.management_sources import Sources

pytest_plugins = ["test_task_liveness"]


def add_question(store, task, question_id, *, created=10.0, answer=None):
    with store.db:
        store.db.execute(
            "INSERT INTO questions(id,task_id,question,answer,created) VALUES (?,?,?,?,?)",
            (question_id, task["id"], "Which project should be used?", answer, created),
        )


def test_empty_pending_questions_are_explicit_in_detail_and_listing(activity_service):
    service, task = activity_service
    management = Management(service)
    for view in (
        management.detail_data("owner", task["id"]),
        management.listing("owner")["tasks"][0],
    ):
        assert view["pending_questions"] == []
        assert view["unanswered_operator_questions"] == 0
        assert view["state"] == "ready"


def test_pending_question_identity_order_and_owner_scope(activity_service):
    service, task = activity_service
    store = service.store
    other_task = store.create_task("owner", "local/project", "Other task")
    other_owner = store.create_task("other", "local/project", "Other owner")
    add_question(store, task, "later-question", created=20.5)
    add_question(store, task, "first-question", created=10.25)
    add_question(store, task, "answered-question", created=15.0, answer="Already answered")
    add_question(store, other_task, "different-task")
    add_question(store, other_owner, "different-owner")
    statements = []
    store.db.set_trace_callback(statements.append)
    try:
        view = Management(service).describe(task)
    finally:
        store.db.set_trace_callback(None)
    assert view["pending_questions"] == [
        {
            "id": "first-question",
            "question": "Which project should be used?",
            "created": 10.25,
        },
        {
            "id": "later-question",
            "question": "Which project should be used?",
            "created": 20.5,
        },
    ]
    assert view["unanswered_operator_questions"] == 2
    assert view["state"] == "waiting_operator"
    assert (
        len([sql for sql in statements if sql.startswith("SELECT") and "FROM questions" in sql])
        == 1
    )


def test_replacement_question_with_same_text_and_count_has_a_new_identity(activity_service):
    service, task = activity_service
    store = service.store
    management = Management(service)
    add_question(store, task, "old-question", created=11.0)
    before = management.describe(task)
    with store.db:
        store.db.execute(
            "UPDATE questions SET answer=? WHERE id=?", ("Use project A", "old-question")
        )
    add_question(store, task, "new-question", created=12.0)
    after = management.describe(task)
    assert before["unanswered_operator_questions"] == after["unanswered_operator_questions"] == 1
    assert before["pending_questions"][0]["id"] == "old-question"
    assert after["pending_questions"] == [
        {"id": "new-question", "question": "Which project should be used?", "created": 12.0}
    ]
    with store.db:
        store.db.execute(
            "UPDATE questions SET answer=? WHERE id=?", ("Use project B", "new-question")
        )
    resolved = management.describe(task)
    assert resolved["pending_questions"] == []
    assert resolved["unanswered_operator_questions"] == 0
    assert resolved["state"] == "ready"


def test_pending_question_count_is_not_limited_by_job_page_size(activity_service):
    service, task = activity_service
    for index in range(101):
        add_question(service.store, task, f"question-{index:03}", created=100.0 + index)
    view = Management(service).describe(task)
    assert view["unanswered_operator_questions"] == 101
    assert len(view["pending_questions"]) == 101
    assert view["pending_questions"][0]["id"] == "question-000"
    assert view["pending_questions"][-1]["id"] == "question-100"


async def test_pending_question_identity_survives_remote_list_and_detail(
    activity_service, monkeypatch
):
    service, task = activity_service
    add_question(service.store, task, "remote-question", created=123.25)
    management = Management(service)
    remote_task = management.detail_data("owner", task["id"])
    service.config.clients["owner"].management_sources["windows"] = ManagementSource(
        url="https://windows.example",
        token="test-source-token-" * 3,
        label="Windows",
    )
    sources = Sources(management)
    calls = []

    @asynccontextmanager
    async def remote_client(owner, source_id):
        assert (owner, source_id) == ("owner", "windows")
        yield None

    async def remote_request(client, method, path, **kwargs):
        calls.append(path)
        assert method == "GET"
        if path == "sources/local/state":
            return {
                "tasks": [deepcopy(remote_task)],
                "total_count": 1,
                "next_offset": None,
                "runners": [],
                "projects": [{"runner": "local", "project": "project"}],
                "observed_at": 124.0,
            }
        assert path == "tasks/" + task["id"]
        return deepcopy(remote_task)

    monkeypatch.setattr(sources, "remote_client", remote_client)
    monkeypatch.setattr(sources, "remote_request", remote_request)
    listed = await sources.remote_window("owner", "windows", {}, 60)
    detailed = await sources.detail_data("owner", "windows", task["id"])
    for view in (listed["tasks"][0], detailed):
        assert view["pending_questions"] == remote_task["pending_questions"]
        assert view["unanswered_operator_questions"] == 1
    assert listed["tasks"][0]["source_id"] == "windows"
    assert calls == ["sources/local/state", "tasks/" + task["id"]]
