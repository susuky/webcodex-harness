from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from webcodex.config import Client, ManagementLogin, ServerConfig
from webcodex.management_auth import COOKIE, hash_password
from webcodex.server import create_app

pytest_plugins = ["test_harness"]


def enable(harness):
    harness.config.management_login = ManagementLogin(
        client_id="owner",
        username="ping",
        password_hash=hash_password("test-password"),
        origins=[harness.url, "http://ll1:8790"],
    )


async def test_password_session_reads_only_management_and_logout_revokes(harness):
    enable(harness)
    async with httpx.AsyncClient(base_url=harness.url) as browser:
        assert (await browser.get("/api/manage/session")).json() == {
            "authenticated": False,
            "password_enabled": True,
            "token_login_enabled": False,
        }
        assert (await browser.get("/api/manage/state")).status_code == 401
        assert (
            await browser.post(
                "/api/manage/login",
                json={"password": "test-password"},
                headers={"Origin": harness.url},
            )
        ).status_code == 400
        assert (
            await browser.post(
                "/api/manage/login",
                json={"username": "wrong", "password": "test-password"},
                headers={"Origin": harness.url},
            )
        ).status_code == 401
        response = await browser.post(
            "/api/manage/login",
            json={"username": "ping", "password": "test-password"},
            headers={"Origin": harness.url},
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie
        assert "Path=/api/manage" in cookie
        assert "test-password" not in response.text
        assert (await browser.get("/api/manage/session")).json()["authenticated"]
        assert (await browser.get("/api/manage/state")).status_code == 200
        # A forged Cookie header outside the browser's cookie path still grants no tool access.
        secret = browser.cookies.get(COOKIE)
        for path in ("/api/call", "/api/runner/poll", "/api/admin/questions", "/mcp"):
            assert (
                await browser.post(path, headers={"Cookie": f"{COOKIE}={secret}"}, json={})
            ).status_code == 401
        assert (await browser.post("/api/manage/refresh", json={"task_ids": []})).status_code == 403
        assert (
            await browser.post(
                "/api/manage/refresh", json={"task_ids": []}, headers={"Origin": "http://ll1:8790"}
            )
        ).status_code == 200
        task = harness.app.state.service.store.create_task("owner", "local/project", "Saved task")
        archive = "/api/manage/sources/local/tasks/" + task["id"] + "/archive"
        assert (await browser.post(archive, json={"archived": True})).status_code == 403
        assert (
            await browser.post(archive, json={"archived": True}, headers={"Origin": harness.url})
        ).status_code == 200
        assert (
            await browser.post("/api/manage/logout", headers={"Origin": harness.url})
        ).status_code == 200
        assert not (await browser.get("/api/manage/session")).json()["authenticated"]
        assert (
            await browser.get("/api/manage/state", headers={"Cookie": f"{COOKIE}={secret}"})
        ).status_code == 401


async def test_password_origin_failures_rate_limit_and_expiry(harness):
    enable(harness)
    async with httpx.AsyncClient(base_url=harness.url) as browser:
        for origin in (None, "http://evil.example", "null"):
            headers = {"Origin": origin} if origin else {}
            assert (
                await browser.post(
                    "/api/manage/login",
                    json={"username": "ping", "password": "test-password"},
                    headers=headers,
                )
            ).status_code == 403
        headers = {"Origin": harness.url}
        for _ in range(5):
            response = await browser.post(
                "/api/manage/login", json={"username": "ping", "password": "wrong"}, headers=headers
            )
            assert response.status_code == 401 and response.json()["error"] == "帳號或密碼不正確"
        response = await browser.post(
            "/api/manage/login",
            json={"username": "ping", "password": "test-password"},
            headers=headers,
        )
        assert response.status_code == 429 and response.headers["retry-after"] == "60"
        auth = harness.app.state.management_auth
        auth.attempts = {"127.0.0.1": [time.time() - 61]}
        assert (
            await browser.post(
                "/api/manage/login",
                json={"username": "ping", "password": "test-password"},
                headers=headers,
            )
        ).status_code == 200
        secret = browser.cookies.get(COOKIE)
        auth.sessions[secret] = ("owner", time.time() - 1)
        assert (await browser.get("/api/manage/state")).status_code == 401


async def test_token_mode_and_management_origin_do_not_expand_tool_origins(harness):
    async with harness.http() as client:
        assert (await client.get("/api/manage/session")).json() == {
            "authenticated": False,
            "password_enabled": False,
            "token_login_enabled": True,
        }
        assert (await client.get("/api/manage/state")).status_code == 200
        enable(harness)
        assert (
            await client.get("/api/manage/state", headers={"Origin": "http://ll1:8790"})
        ).status_code == 200
        assert (
            await client.post(
                "/api/call", json={"name": "projects_list"}, headers={"Origin": "http://ll1:8790"}
            )
        ).status_code == 403


def test_password_settings_require_hash_owner_and_exact_origins(tmp_path):
    password_hash = hash_password("test-password")
    for origin in ("http://ll1:8790/manage", "http://user:pass@ll1", "*", "http://ll1:0"):
        with pytest.raises(ValidationError):
            ManagementLogin(client_id="owner", password_hash=password_hash, origins=[origin])
    with pytest.raises(ValidationError):
        ManagementLogin(client_id="owner", password_hash="plaintext-password")
    with pytest.raises(ValidationError, match="existing client"):
        ServerConfig(
            state_dir=tmp_path,
            admin_token="a" * 40,
            clients={},
            runners={},
            management_login=ManagementLogin(client_id="missing", password_hash=password_hash),
        )


TOKEN_ORIGIN = "https://management.test"


@pytest.fixture
async def token_portal(tmp_path):
    config = ServerConfig(
        state_dir=tmp_path / "token-session",
        public_url=TOKEN_ORIGIN,
        allowed_hosts=["management.test"],
        admin_token="a" * 40,
        runners={"local": "r" * 40},
        clients={
            "owner": Client(
                token="c" * 40, projects=["local/project"], permissions={"read", "write"}
            ),
            "other": Client(
                token="d" * 40, projects=["local/project"], permissions={"read", "write"}
            ),
            "reader": Client(token="e" * 40, projects=["local/project"], permissions={"read"}),
            "writer": Client(token="w" * 40, projects=["local/project"], permissions={"write"}),
        },
    )
    app = create_app(config)
    service = app.state.service
    service.store.register("local", "instance", {"project": "b" * 64, "private": "b" * 64})
    tasks = {
        owner: service.store.create_task(owner, "local/project", owner + " task")
        for owner in ("owner", "other", "reader")
    }
    tasks["private"] = service.store.create_task("owner", "local/private", "Private project task")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=TOKEN_ORIGIN,
        ) as browser:
            yield SimpleNamespace(
                app=app, config=config, browser=browser, tasks=tasks, url=TOKEN_ORIGIN
            )
    finally:
        await app.state.management_sources.close()
        service.store.close()
        service.diagnostics.close()


async def token_login(portal, token="c" * 40):
    return await portal.browser.post(
        "/api/manage/login",
        headers={"Authorization": "Bearer " + token, "Origin": TOKEN_ORIGIN},
    )


async def test_token_session_survives_new_browser_and_stays_management_only(token_portal):
    portal = token_portal
    assert (await portal.browser.get("/api/manage/session")).json() == {
        "authenticated": False,
        "password_enabled": False,
        "token_login_enabled": True,
    }
    response = await token_login(portal)
    assert response.status_code == 200 and response.json() == {"authenticated": True}
    cookie = response.headers["set-cookie"]
    for flag in ("HttpOnly", "SameSite=strict", "Secure", "Path=/api/manage", "Max-Age=604800"):
        assert flag in cookie
    secret = portal.browser.cookies.get(COOKIE)
    assert "c" * 40 not in response.text + cookie
    assert "c" * 40 not in repr(portal.app.state.management_auth.sessions)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=portal.app),
        base_url=TOKEN_ORIGIN,
        cookies={COOKIE: secret},
    ) as browser:
        assert (await browser.get("/api/manage/session")).json() == {
            "authenticated": True,
            "password_enabled": False,
            "token_login_enabled": True,
        }
        state = await browser.get("/api/manage/state")
        assert state.status_code == 200
        assert [task["id"] for task in state.json()["tasks"]] == [portal.tasks["owner"]["id"]]
        for path in ("/api/call", "/api/runner/poll", "/api/admin/questions", "/mcp"):
            assert (
                await browser.post(path, headers={"Cookie": f"{COOKIE}={secret}"}, json={})
            ).status_code == 401
        assert (await browser.post("/api/manage/refresh", json={"task_ids": []})).status_code == 403
        assert (
            await browser.post(
                "/api/manage/refresh",
                json={"task_ids": []},
                headers={"Origin": TOKEN_ORIGIN},
            )
        ).status_code == 200
        assert (
            await browser.post("/api/manage/logout", headers={"Origin": TOKEN_ORIGIN})
        ).status_code == 200
        assert not (await browser.get("/api/manage/session")).json()["authenticated"]
        assert (
            await browser.get("/api/manage/state", headers={"Cookie": f"{COOKIE}={secret}"})
        ).status_code == 401


async def test_token_session_preserves_owner_project_and_write_permissions(token_portal):
    portal = token_portal
    assert (await token_login(portal)).status_code == 200
    for task in (portal.tasks["other"], portal.tasks["private"]):
        assert (await portal.browser.get("/api/manage/tasks/" + task["id"])).status_code == 400
    assert (await token_login(portal, "e" * 40)).status_code == 200
    task_id = portal.tasks["reader"]["id"]
    detail = await portal.browser.get("/api/manage/tasks/" + task_id)
    assert detail.status_code == 200
    assert detail.json()["can_answer_questions"] is False
    assert (
        await portal.browser.post(
            f"/api/manage/tasks/{task_id}/questions/existing-question/answer",
            json={"answer": "Keep the current version"},
            headers={"Origin": TOKEN_ORIGIN},
        )
    ).status_code == 403


async def test_token_login_switches_client_and_revokes_previous_cookie(token_portal):
    portal = token_portal
    assert (await token_login(portal)).status_code == 200
    old_cookie = portal.browser.cookies.get(COOKIE)
    assert (await token_login(portal, "d" * 40)).status_code == 200
    new_cookie = portal.browser.cookies.get(COOKIE)
    assert new_cookie != old_cookie
    state = (await portal.browser.get("/api/manage/state")).json()
    assert [task["id"] for task in state["tasks"]] == [portal.tasks["other"]["id"]]
    assert (
        await portal.browser.get("/api/manage/state", headers={"Cookie": f"{COOKIE}={old_cookie}"})
    ).status_code == 401
    assert portal.app.state.management_auth.sessions[new_cookie][0] == "other"


@pytest.mark.parametrize(
    "authorization",
    [None, "Basic " + "c" * 40, "Bearer invalid", "Bearer " + "a" * 40, "Bearer " + "r" * 40],
)
async def test_token_login_requires_a_client_bearer_token(token_portal, authorization):
    headers = {"Origin": TOKEN_ORIGIN}
    if authorization is not None:
        headers["Authorization"] = authorization
    response = await token_portal.browser.post("/api/manage/login", json={}, headers=headers)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert token_portal.app.state.management_auth.sessions == {}


@pytest.mark.parametrize("origin", [None, "https://unrelated.test", "null"])
async def test_token_login_requires_allowed_origin(token_portal, origin):
    headers = {"Authorization": "Bearer " + "c" * 40}
    if origin is not None:
        headers["Origin"] = origin
    response = await token_portal.browser.post("/api/manage/login", headers=headers)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


async def test_token_login_requires_read_permission(token_portal):
    response = await token_login(token_portal, "w" * 40)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


async def test_token_login_does_not_reuse_a_cookie_without_a_bearer_token(token_portal):
    portal = token_portal
    assert (await token_login(portal)).status_code == 200
    response = await portal.browser.post("/api/manage/login", headers={"Origin": TOKEN_ORIGIN})
    assert response.status_code == 401 and "set-cookie" not in response.headers


async def test_token_login_rate_limit_and_session_expiry(token_portal):
    portal = token_portal
    for _ in range(5):
        assert (await token_login(portal, "invalid")).status_code == 401
    response = await token_login(portal)
    assert response.status_code == 429 and response.headers["retry-after"] == "60"
    auth = portal.app.state.management_auth
    auth.attempts = {"127.0.0.1": [time.time() - 61]}
    assert (await token_login(portal)).status_code == 200
    secret = portal.browser.cookies.get(COOKIE)
    auth.sessions[secret] = ("owner", time.time() - 1)
    assert not (await portal.browser.get("/api/manage/session")).json()["authenticated"]
    assert (await portal.browser.get("/api/manage/state")).status_code == 401


@pytest.mark.parametrize("change", ["removed_client", "removed_read"])
async def test_token_sessions_recheck_current_client_permissions(token_portal, change):
    portal = token_portal
    assert (await token_login(portal)).status_code == 200
    if change == "removed_client":
        del portal.config.clients["owner"]
    else:
        portal.config.clients["owner"].permissions.remove("read")
    assert not (await portal.browser.get("/api/manage/session")).json()["authenticated"]
    assert (await portal.browser.get("/api/manage/state")).status_code == 401


async def test_configured_password_login_still_requires_password_with_a_valid_token(token_portal):
    portal = token_portal
    enable(portal)
    assert (await portal.browser.get("/api/manage/session")).json() == {
        "authenticated": False,
        "password_enabled": True,
        "token_login_enabled": False,
    }
    headers = {"Authorization": "Bearer " + "d" * 40, "Origin": TOKEN_ORIGIN}
    assert (
        await portal.browser.post("/api/manage/login", json={}, headers=headers)
    ).status_code == 400
    response = await portal.browser.post(
        "/api/manage/login",
        json={"username": "ping", "password": "wrong"},
        headers=headers,
    )
    assert response.status_code == 401 and "set-cookie" not in response.headers
    response = await portal.browser.post(
        "/api/manage/login",
        json={"username": "ping", "password": "test-password"},
        headers=headers,
    )
    assert response.status_code == 200
    state = (await portal.browser.get("/api/manage/state")).json()
    assert [task["id"] for task in state["tasks"]] == [portal.tasks["owner"]["id"]]
