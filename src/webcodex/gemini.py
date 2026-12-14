"""OAuth-protected Gemini MCP gateway for WebCodex instances on SSH forwards."""

from __future__ import annotations

import argparse
import base64
import json
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import uvicorn
from httpx_sse import EventSource
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, BaseModel, SecretStr, ValidationError, model_validator
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import identifier

ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 24 * 3600
CALLBACK_HOSTS = {
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
}


class Target(BaseModel):
    port: int
    upstream_token: SecretStr
    client_id: str
    client_secret: SecretStr


class GatewayConfig(BaseModel):
    origin: AnyHttpUrl
    approval_password: SecretStr
    state_dir: Path
    targets: dict[str, Target]

    @model_validator(mode="after")
    def validate_endpoints(self):
        origin = self.origin
        if (
            origin.path != "/"
            or origin.query
            or origin.fragment
            or origin.username
            or origin.password
            or (origin.scheme != "https" and origin.host != "127.0.0.1")
        ):
            raise ValueError("Expected an HTTPS origin")
        if len(self.approval_password.get_secret_value()) < 32:
            raise ValueError("Expected a random approval password of at least 32 characters")
        if len({target.client_id for target in self.targets.values()}) != len(self.targets):
            raise ValueError("Each target requires a distinct OAuth client ID")
        for name, target in self.targets.items():
            identifier(name)
            if not 1 <= target.port <= 65535 or len(target.client_secret.get_secret_value()) < 32:
                raise ValueError("Expected a loopback port and a random OAuth client secret")
        return self


class GeminiClient(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri):
        # Google assigns a callback path per app. The auth code is bound to the exact callback.
        if (
            redirect_uri is None
            or redirect_uri.scheme != "https"
            or redirect_uri.host not in CALLBACK_HOSTS
            or redirect_uri.port != 443
            or redirect_uri.username
            or redirect_uri.password
            or redirect_uri.query
            or redirect_uri.fragment
            or not re.fullmatch(r"/[ra]/[A-Za-z0-9._~-]+", redirect_uri.path or "")
        ):
            raise InvalidRedirectUriError("Expected a Gemini OAuth callback")
        return redirect_uri


class Authorization:
    def __init__(self, config: GatewayConfig):
        self.targets = {
            target.client_id: f"{str(config.origin).rstrip('/')}/mcp/{name}"
            for name, target in config.targets.items()
        }
        self.clients = {
            target.client_id: GeminiClient(
                client_id=target.client_id,
                client_secret=target.client_secret.get_secret_value(),
                token_endpoint_auth_method="client_secret_post",
                redirect_uris=None,
                scope="mcp",
            )
            for target in config.targets.values()
        }
        self.db = sqlite3.connect(config.state_dir / "oauth.sqlite3")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS credentials ("
                "value TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL, "
                "expires REAL NOT NULL, record TEXT NOT NULL)"
            )

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def authorize(self, client, params):
        resource = self.targets[client.client_id]
        if params.resource not in {None, resource}:
            raise AuthorizeError("invalid_request", "This client is registered for another MCP URL")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "Expected a PKCE S256 challenge")
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            expires_at=time.time() + 300,
            client_id=client.client_id,
            scopes=params.scopes or ["mcp"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=True,
            resource=resource,
        )
        with self.db:
            self.db.execute("DELETE FROM credentials WHERE expires <= ?", (time.time(),))
            self.save("code", code.code, code.code, code)
        return construct_redirect_uri(str(code.redirect_uri), code=code.code, state=params.state)

    def save(self, kind, value, grant, record):
        self.db.execute(
            "INSERT INTO credentials VALUES (?, ?, ?, ?, ?)",
            (value, kind, grant, record.expires_at, record.model_dump_json()),
        )

    def load(self, kind, value, model):
        row = self.db.execute(
            "SELECT record FROM credentials WHERE value=? AND kind=? AND expires>?",
            (value, kind, time.time()),
        ).fetchone()
        return model.model_validate_json(row[0]) if row else None

    async def load_authorization_code(self, client, authorization_code):
        return self.load("code", authorization_code, AuthorizationCode)

    async def load_refresh_token(self, client, refresh_token):
        return self.load("refresh", refresh_token, RefreshToken)

    async def load_access_token(self, token):
        return self.load("access", token, AccessToken)

    def exchange(self, kind, value, scopes, client_id, resource):
        now = int(time.time())
        access = AccessToken(
            token=secrets.token_urlsafe(32),
            client_id=client_id,
            resource=resource,
            expires_at=now + ACCESS_SECONDS,
            scopes=scopes,
        )
        refresh = RefreshToken(
            token=secrets.token_urlsafe(32),
            client_id=client_id,
            resource=resource,
            expires_at=now + REFRESH_SECONDS,
            scopes=scopes,
        )
        with self.db:
            self.db.execute("DELETE FROM credentials WHERE expires <= ?", (now,))
            row = self.db.execute(
                "DELETE FROM credentials WHERE value=? AND kind=? AND expires>? RETURNING grant_id",
                (value, kind, now),
            ).fetchone()
            if not row:
                raise TokenError("invalid_grant", "Credential expired or already used")
            self.save("access", access.token, row[0], access)
            self.save("refresh", refresh.token, row[0], refresh)
        return OAuthToken(
            access_token=access.token,
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh.token,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(self, client, authorization_code):
        code = authorization_code
        return self.exchange("code", code.code, code.scopes, code.client_id, code.resource)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        token = refresh_token
        return self.exchange("refresh", token.token, scopes, token.client_id, token.resource)

    async def revoke_token(self, token):
        with self.db:
            self.db.execute(
                "DELETE FROM credentials WHERE grant_id = "
                "(SELECT grant_id FROM credentials WHERE value = ?)",
                (token.token,),
            )


def adapt_result(payload):
    result = payload.get("result", {})
    if "structuredContent" in result:
        result.setdefault("content", []).append(
            {"type": "text", "text": json.dumps(result["structuredContent"], ensure_ascii=False)}
        )
    for tool in result.get("tools", []):
        if "_meta" in tool:
            tool["_meta"] = {
                key: value for key, value in tool["_meta"].items() if not key.startswith("openai/")
            }
    if "serverInfo" in result:
        result["instructions"] = (
            "Use projects_list to select the project and work_on_project to start work. "
            "Use task_get to resume a known task_id. "
            "Use task_takeover only when the user explicitly requests transferring task control "
            "to this conversation. Read project instructions before editing. "
            "For active work, poll the same job_id or process_id with job_get or read_process. "
            "Use task_update(user_instruction=...) for explicit new directions from the user. "
            "On instruction_pending or instruction_required, read task_get, follow the new "
            "instructions, and supply its instruction_id in the next work or progress call. "
            "Check command exit codes before saving progress with task_update. "
            "Do not start Codex or Work workers through WebCodex."
        )
    return payload


def create_app(config: GatewayConfig):
    origin = str(config.origin).rstrip("/")
    approval = base64.b64encode(f"webcodex:{config.approval_password.get_secret_value()}".encode())
    auth_options = ClientRegistrationOptions(valid_scopes=["mcp"])
    revocation_options = RevocationOptions(enabled=True)

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=5), trust_env=False) as http:
            with closing(authorization.db):
                app.state.http = http
                yield

    authorization = Authorization(config)
    auth_routes = create_auth_routes(
        authorization,
        config.origin,
        client_registration_options=auth_options,
        revocation_options=revocation_options,
    )
    metadata = build_metadata(config.origin, None, auth_options, revocation_options)
    metadata.token_endpoint_auth_methods_supported = ["client_secret_post"]
    metadata.revocation_endpoint_auth_methods_supported = ["client_secret_post"]

    async def auth_metadata(request):
        return JSONResponse(metadata.model_dump(mode="json", exclude_none=True))

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def mcp(request):
        name = request.path_params["target"]
        target = config.targets.get(name)
        if target is None:
            return Response(status_code=404)
        resource = authorization.targets[target.client_id]
        scheme, _, submitted = request.headers.get("Authorization", "").partition(" ")
        token = (
            await authorization.load_access_token(submitted) if scheme.lower() == "bearer" else None
        )
        if token is None or token.resource != resource or token.client_id != target.client_id:
            metadata_url = build_resource_metadata_url(AnyHttpUrl(resource))
            return Response(
                status_code=401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}", scope="mcp"'
                },
            )
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        if request.headers.get("Origin") not in {None, origin, "https://gemini.google.com"}:
            return Response(status_code=403)
        if request.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/json":
            return Response(status_code=415)
        headers = {
            "Authorization": "Bearer " + target.upstream_token.get_secret_value(),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": request.headers.get("MCP-Protocol-Version", "2025-11-25"),
        }
        try:
            async with request.app.state.http.stream(
                "POST",
                f"http://127.0.0.1:{target.port}/mcp",
                content=await request.body(),
                headers=headers,
            ) as response:
                if response.status_code == 202:
                    return Response(status_code=202)
                if response.status_code == 200:
                    if response.headers.get("Content-Type", "").startswith("text/event-stream"):
                        async for event in EventSource(response).aiter_sse():
                            payload = event.json()
                            if "id" in payload:
                                return JSONResponse(adapt_result(payload))
                    else:
                        await response.aread()
                        return JSONResponse(adapt_result(response.json()))
                if response.status_code in {400, 413, 415}:
                    return Response(status_code=response.status_code)
        except (httpx.HTTPError, ValueError):
            pass
        return JSONResponse({"error": "WebCodex 上游暫時無法回應"}, status_code=502)

    authorize = next(route for route in auth_routes if route.path == "/authorize")
    authorize_app = authorize.app

    async def owner_authorize(scope, receive, send):
        headers = dict(scope["headers"])
        scheme, _, presented = headers.get(b"authorization", b"").partition(b" ")
        if scheme.lower() == b"basic" and secrets.compare_digest(presented, approval):
            return await authorize_app(scope, receive, send)
        return await Response(
            status_code=401,
            headers={
                "WWW-Authenticate": 'Basic realm="WebCodex Gemini"',
                "Cache-Control": "no-store",
            },
        )(scope, receive, send)

    authorize.app = owner_authorize
    routes = [
        Route("/healthz", health),
        Route(
            "/.well-known/oauth-authorization-server",
            cors_middleware(auth_metadata, ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        ),
        *(
            route
            for route in auth_routes
            if route.path != "/.well-known/oauth-authorization-server"
        ),
        Route("/mcp/{target}", mcp, methods=["POST", "GET", "DELETE"]),
    ]
    for name in config.targets:
        routes.extend(
            create_protected_resource_routes(
                AnyHttpUrl(f"{origin}/mcp/{name}"), [config.origin], ["mcp"], f"WebCodex {name}"
            )
        )
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(RequestBodyLimitMiddleware, max_body_size=4 * 1024 * 1024)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", config.origin.host]
    )
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18890)
    args = parser.parse_args()
    try:
        config = GatewayConfig.model_validate_json(args.config.read_bytes())
    except ValidationError:
        parser.exit(2, "Invalid Gemini gateway configuration\n")
    config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    uvicorn.run(
        create_app(config), host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False
    )


if __name__ == "__main__":
    main()
