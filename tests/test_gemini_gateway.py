"""The public bridge must authorize a host before touching its WebCodex connection."""

from urllib.parse import parse_qs, urlsplit

import httpx

from webcodex.gemini import GatewayConfig, adapt_result, create_app


def test_gemini_initialize_preserves_explicit_task_control():
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": "2025-11-25",
            "serverInfo": {"name": "webcodex", "version": "0.1.0"},
            "instructions": "Use task_takeover when resuming a known task_id.",
        },
    }

    instructions = adapt_result(payload)["result"]["instructions"]

    assert "Use task_get to resume a known task_id." in instructions
    assert (
        "Use task_takeover only when the user explicitly requests transferring task control "
        "to this conversation."
    ) in instructions
    assert (
        "For active work, poll the same job_id or process_id with job_get or read_process."
    ) in instructions


async def test_gemini_oauth_scopes_each_host_and_translates_the_mcp_result(tmp_path):
    origin = "https://gateway.example"
    resource = f"{origin}/mcp/super4090"
    callback = "https://oauth-redirect.googleusercontent.com/r/test"
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    config = GatewayConfig.model_validate(
        {
            "origin": origin,
            "approval_password": "p" * 32,
            "state_dir": tmp_path,
            "targets": {
                "super4090": {
                    "port": 18769,
                    "upstream_token": "upstream-super4090",
                    "client_id": "gemini-super4090",
                    "client_secret": "x" * 32,
                },
                "pingnu": {
                    "port": 18770,
                    "upstream_token": "upstream-pingnu",
                    "client_id": "gemini-pingnu",
                    "client_secret": "y" * 32,
                },
            },
        }
    )
    app = create_app(config)
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=(
                'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":'
                '{"content":[],"structuredContent":{"projects":["local/project"]}}}\n\n'
            ),
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as webcodex,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as gemini,
    ):
        app.state.http = webcodex
        unauthenticated = await gemini.post("/mcp/super4090", json={})
        assert unauthenticated.status_code == 401
        metadata = await gemini.get("/.well-known/oauth-protected-resource/mcp/super4090")
        assert metadata.json()["resource"] == resource
        assert str(metadata.request.url) in unauthenticated.headers["WWW-Authenticate"]

        authorization = {
            "client_id": "gemini-super4090",
            "response_type": "code",
            "redirect_uri": callback,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource,
            "state": "gemini-state",
        }
        assert (await gemini.get("/authorize", params=authorization)).status_code == 401
        owner = ("webcodex", "p" * 32)
        rejected = await gemini.get(
            "/authorize", params={**authorization, "redirect_uri": origin}, auth=owner
        )
        assert rejected.status_code == 400
        permitted = await gemini.get("/authorize", params=authorization, auth=owner)
        assert permitted.status_code == 302
        redirect = parse_qs(urlsplit(permitted.headers["Location"]).query)
        assert redirect["state"] == ["gemini-state"]

        client_credentials = {"client_id": "gemini-super4090", "client_secret": "x" * 32}
        exchange = {
            **client_credentials,
            "grant_type": "authorization_code",
            "code": redirect["code"][0],
            "redirect_uri": callback,
            "code_verifier": verifier,
        }
        assert (
            await gemini.post("/token", data={**exchange, "code_verifier": "wrong"})
        ).status_code == 400
        tokens = await gemini.post("/token", data=exchange)
        assert tokens.status_code == 200
        assert (await gemini.post("/token", data=exchange)).status_code == 400

        headers = {"Authorization": "Bearer " + tokens.json()["access_token"]}
        assert (await gemini.post("/mcp/pingnu", json={}, headers=headers)).status_code == 401
        assert calls == []
        result = await gemini.post("/mcp/super4090", json={"id": 1}, headers=headers)
        assert result.json()["result"]["content"] == [
            {"type": "text", "text": '{"projects": ["local/project"]}'}
        ]
        assert len(calls) == 1
        assert calls[0].url.port == 18769
        assert calls[0].headers["Authorization"] == "Bearer upstream-super4090"

        refresh = {
            **client_credentials,
            "grant_type": "refresh_token",
            "refresh_token": tokens.json()["refresh_token"],
        }
        refreshed = await gemini.post("/token", data=refresh)
        assert refreshed.status_code == 200
        assert (await gemini.post("/token", data=refresh)).status_code == 400
        revoked = await gemini.post(
            "/revoke", data={**client_credentials, "token": refreshed.json()["refresh_token"]}
        )
        assert revoked.status_code == 200
        assert (await gemini.post("/mcp/super4090", json={}, headers=headers)).status_code == 401
