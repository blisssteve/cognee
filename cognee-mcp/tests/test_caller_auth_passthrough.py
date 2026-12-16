"""Offline unit tests for opt-in per-caller inbound auth and key passthrough.

Covers ``MCP_REQUIRE_CALLER_AUTH=true`` end-to-end across ``caller_auth``,
``CogneeClient``, ``CallerAuthMiddleware``, ``_build_http_app``, and ``main()``,
as well as backward compatibility when disabled (the default).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

MCP_ROOT = Path(__file__).resolve().parents[1]  # cognee-mcp/
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

caller_auth = importlib.import_module("src.caller_auth")
cognee_client_mod = importlib.import_module("src.cognee_client")
server = importlib.import_module("src.server")
CogneeClient = cognee_client_mod.CogneeClient

AUTH_ENV_VARS = (
    "MCP_REQUIRE_CALLER_AUTH",
    "COGNEE_API_KEY",
    "COGNEE_API_TOKEN",
    "COGNEE_API_AUTH_SCHEME",
    "COGNEE_BASE_URL",
    "COGNEE_SERVICE_URL",
    "COGNEE_DATASET_ID",
    "MCP_CORS_ALLOW_ORIGINS",
    "MCP_DISABLE_DNS_REBINDING_PROTECTION",
    "MCP_ALLOWED_HOSTS",
)


@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    """Isolate auth/CORS/API env vars so host state never leaks into tests."""
    for var in AUTH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _make_mock_client(
    handler,
    *,
    api_url: str = "http://cognee.local",
    api_token: str | None = None,
    api_auth_scheme: str | None = None,
    require_caller_auth: bool = True,
) -> CogneeClient:
    client = CogneeClient(
        api_url=api_url,
        api_token=api_token,
        api_auth_scheme=api_auth_scheme,
        require_caller_auth=require_caller_auth,
    )
    # Replace the live httpx transport with an offline MockTransport.
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def _mcp_init_payload(req_id: int = 1) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0.0"},
        },
    }


def _mcp_tool_call_payload(name: str, arguments: dict, req_id: int = 2) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _mcp_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def _parse_mcp_response(response: httpx.Response) -> dict:
    """Parse either plain JSON or Streamable HTTP SSE data payload."""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    return json.loads(payload)
        raise AssertionError(f"No SSE data line in response: {response.text!r}")
    return response.json()


# ---------------------------------------------------------------------------
# caller_auth helper unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, False),
        ("", False),
        ("false", False),
        ("0", False),
        ("no", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (" yes ", True),
    ],
)
def test_is_caller_auth_required_parsing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MCP_REQUIRE_CALLER_AUTH", raising=False)
    else:
        monkeypatch.setenv("MCP_REQUIRE_CALLER_AUTH", raw)
    assert caller_auth.is_caller_auth_required() is expected


def test_extract_caller_credential_precedence_and_formats():
    # X-Api-Key wins over Authorization: Bearer (mapping & ASGI bytes).
    assert caller_auth.extract_caller_credential(
        {"X-API-KEY": "  k1  ", "Authorization": "Bearer b1"}
    ) == ("k1", "x-api-key")
    assert caller_auth.extract_caller_credential(
        [(b"authorization", b"Bearer b1"), (b"x-api-key", b" k2 ")]
    ) == ("k2", "x-api-key")

    # Blank X-Api-Key falls back to Bearer.
    assert caller_auth.extract_caller_credential(
        {"x-api-key": "   ", "Authorization": "bEaReR   tok-123  "}
    ) == ("tok-123", "bearer")

    # Missing, empty, or non-Bearer schemes return None.
    assert caller_auth.extract_caller_credential({}) is None
    assert caller_auth.extract_caller_credential({"Authorization": "Bearer   "}) is None
    assert caller_auth.extract_caller_credential({"Authorization": "Basic dXNlcjpwYXNz"}) is None
    assert caller_auth.extract_caller_credential([]) is None


def test_caller_auth_cache_uses_hashes_only_and_evicts_expired_and_oldest():
    now = [100.0]
    cache = caller_auth.CallerAuthCache(ttl_seconds=60.0, maxsize=2, clock=lambda: now[0])

    secret_a = "super-secret-token-a"
    secret_b = "super-secret-token-b"
    secret_c = "super-secret-token-c"

    assert cache.is_valid(secret_a, "x-api-key") is False
    cache.mark_valid(secret_a, "x-api-key")
    assert cache.is_valid(secret_a, "x-api-key") is True
    # Scheme is part of the key.
    assert cache.is_valid(secret_a, "bearer") is False

    # Raw token must NEVER appear anywhere in cache internals.
    assert all(secret_a not in k for k in cache._entries)
    assert secret_a not in repr(cache._entries)

    # Maxsize eviction drops oldest entry.
    cache.mark_valid(secret_b, "x-api-key")
    cache.mark_valid(secret_c, "x-api-key")
    assert len(cache) == 2
    assert cache.is_valid(secret_a, "x-api-key") is False
    assert cache.is_valid(secret_b, "x-api-key") is True
    assert cache.is_valid(secret_c, "x-api-key") is True

    # TTL expiration after 60s.
    now[0] += 60.1
    assert cache.is_valid(secret_b, "x-api-key") is False
    assert cache.is_valid(secret_c, "x-api-key") is False


# ---------------------------------------------------------------------------
# Middleware & HTTP endpoint gating
# ---------------------------------------------------------------------------


def test_missing_auth_returns_401_on_mcp_while_health_and_options_pass(monkeypatch):
    monkeypatch.setenv("MCP_CORS_ALLOW_ORIGINS", "http://localhost:3000")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Upstream must not be called when auth header is missing")

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)

    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)
    # Middleware order: RemoteCallerMiddleware outermost, CORSMiddleware outside CallerAuthMiddleware.
    mw_classes = [m.cls for m in app.user_middleware]
    assert mw_classes.index(server.RemoteCallerMiddleware) < mw_classes.index(server.CORSMiddleware)
    assert mw_classes.index(server.CORSMiddleware) < mw_classes.index(server.CallerAuthMiddleware)

    with TestClient(app, base_url="http://127.0.0.1:8000") as tc:
        # GET /health and HEAD /health pass without auth.
        assert tc.get("/health").status_code == 200
        assert tc.head("/health").status_code == 200

        # OPTIONS preflight passes CORS without auth.
        opt = tc.options(
            "/mcp",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "x-api-key, content-type",
            },
        )
        assert opt.status_code == 200
        assert opt.headers.get("access-control-allow-origin") == "http://localhost:3000"

        # POST, GET, DELETE /mcp without auth all return 401 with WWW-Authenticate and CORS headers.
        for method in ("POST", "GET", "DELETE"):
            resp = tc.request(
                method,
                "/mcp",
                headers={"Origin": "http://localhost:3000", "Accept": "application/json"},
                json=_mcp_init_payload() if method == "POST" else None,
            )
            assert resp.status_code == 401, f"{method} /mcp returned {resp.status_code}"
            assert resp.json() == {"error": "Authentication required"}
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


@pytest.mark.parametrize(
    ("header_name", "header_value", "upstream_status"),
    [
        ("X-Api-Key", "bad-api-key", 401),
        ("Authorization", "Bearer bad-bearer-token", 401),
        ("Authorization", "Bearer forbidden-token", 403),
    ],
)
def test_invalid_credentials_return_401_and_are_never_cached(
    monkeypatch, header_name, header_value, upstream_status
):
    auth_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_calls
        assert request.url.path == "/api/v1/auth/me"
        auth_calls += 1
        return httpx.Response(upstream_status, json={"detail": "unauthorized"})

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)
    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)

    with TestClient(app, base_url="http://127.0.0.1:8000") as tc:
        for expected_calls in (1, 2):
            resp = tc.post(
                "/mcp",
                headers=_mcp_headers({header_name: header_value}),
                json=_mcp_init_payload(),
            )
            assert resp.status_code == 401
            assert resp.json() == {"error": "Invalid credentials"}
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert auth_calls == expected_calls


@pytest.mark.parametrize("failure_mode", ["http_500", "connect_error"])
def test_upstream_auth_errors_fail_closed_with_503_and_no_token_leak(
    monkeypatch, caplog, failure_mode
):
    secret_token = "tok-never-log-me-987654"

    def handler(request: httpx.Request) -> httpx.Response:
        if failure_mode == "http_500":
            return httpx.Response(500, text=f"internal error echoing {secret_token}")
        raise httpx.ConnectError(f"failed connecting with {secret_token}")

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)
    monkeypatch.setenv("MCP_CORS_ALLOW_ORIGINS", "http://localhost:3000")
    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)

    with (
        caplog.at_level(logging.WARNING),
        TestClient(app, base_url="http://127.0.0.1:8000") as tc,
    ):
        resp = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": secret_token, "Origin": "http://localhost:3000"}),
            json=_mcp_init_payload(),
        )

    assert resp.status_code == 503
    assert resp.json() == {"error": "Authentication backend unavailable"}
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert secret_token not in resp.text
    assert secret_token not in caplog.text


# ---------------------------------------------------------------------------
# Valid passthrough, caching, scheme translation, and static-key isolation
# ---------------------------------------------------------------------------


def test_valid_x_api_key_cached_and_forwarded_on_recall_and_remember_without_static_fallback(
    monkeypatch,
):
    # Static key present in env AND passed to CogneeClient must be ignored/cleared.
    monkeypatch.setenv("COGNEE_API_KEY", "static-env-key-must-never-be-sent")
    monkeypatch.setenv("COGNEE_API_TOKEN", "static-legacy-token-must-never-be-sent")

    seen_requests: list[httpx.Request] = []
    auth_me_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_me_calls
        seen_requests.append(request)
        if request.url.path == "/api/v1/auth/me":
            auth_me_calls += 1
            if request.headers.get("x-api-key") == "caller-key-1":
                return httpx.Response(200, json={"email": "caller1@example.com"})
            return httpx.Response(401)
        if request.url.path == "/api/v1/recall":
            return httpx.Response(200, json={"results": [{"text": "recalled fact"}]})
        if request.url.path == "/api/v1/remember":
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(200, json=[])

    client = _make_mock_client(
        handler,
        api_token="static-arg-key-must-never-be-sent",
        require_caller_auth=True,
    )
    assert client.api_token is None
    with pytest.raises(PermissionError, match="Caller authentication required"):
        client._get_headers()

    monkeypatch.setattr(server, "cognee_client", client)
    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)

    with TestClient(app, base_url="http://127.0.0.1:8000") as tc:
        # 1. Initialize MCP session with caller-key-1 -> validates via /api/v1/auth/me once.
        init_resp = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "caller-key-1"}),
            json=_mcp_init_payload(1),
        )
        assert init_resp.status_code == 200
        session_id = init_resp.headers.get("mcp-session-id")
        assert session_id
        assert auth_me_calls == 1

        # 2. Send initialized notification + recall tool call -> cached auth (no extra /auth/me).
        notif_resp = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "caller-key-1", "mcp-session-id": session_id}),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif_resp.status_code in (200, 202)
        assert auth_me_calls == 1

        recall_resp = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "caller-key-1", "mcp-session-id": session_id}),
            json=_mcp_tool_call_payload(
                "recall", {"query": "hello", "datasets": "main_dataset"}, req_id=2
            ),
        )
        assert recall_resp.status_code == 200
        recall_payload = _parse_mcp_response(recall_resp)
        assert "recalled fact" in json.dumps(recall_payload)
        assert auth_me_calls == 1

        # 3. Call remember tool -> still uses cached auth and forwards caller-key-1.
        remember_resp = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "caller-key-1", "mcp-session-id": session_id}),
            json=_mcp_tool_call_payload(
                "remember", {"data": "remember this", "dataset_name": "ds1"}, req_id=3
            ),
        )
        assert remember_resp.status_code == 200
        remember_payload = _parse_mcp_response(remember_resp)
        assert "Stored permanently" in json.dumps(remember_payload)
        assert auth_me_calls == 1

    # Verify every upstream request carried caller-key-1 via X-Api-Key and NEVER any static key.
    recall_reqs = [r for r in seen_requests if r.url.path == "/api/v1/recall"]
    remember_reqs = [r for r in seen_requests if r.url.path == "/api/v1/remember"]
    assert len(recall_reqs) == 1
    assert len(remember_reqs) == 1
    for req in seen_requests:
        assert req.headers.get("x-api-key") == "caller-key-1"
        assert "authorization" not in req.headers
        assert "static-" not in str(req.headers)


@pytest.mark.asyncio
async def test_bearer_scheme_forwarding_api_key_vs_jwt(monkeypatch):
    monkeypatch.setenv("COGNEE_API_AUTH_SCHEME", "x-api-key")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"results": []})

    client = _make_mock_client(handler, require_caller_auth=True)
    try:
        # 1. Non-JWT Bearer token with COGNEE_API_AUTH_SCHEME=x-api-key -> forwarded as X-Api-Key.
        assert await client.validate_caller_credential("dotless-api-key", "bearer") is True
        with caller_auth.caller_credential_scope(("dotless-api-key", "bearer")):
            await client.recall("q1", datasets=["ds"])

        # 2. JWT Bearer token (contains dots) with COGNEE_API_AUTH_SCHEME=x-api-key -> Bearer.
        jwt_token = "eyJhbGci.eyJzdWIiOiIxIn0.signature"
        assert await client.validate_caller_credential(jwt_token, "bearer") is True
        with caller_auth.caller_credential_scope((jwt_token, "bearer")):
            await client.recall("q2", datasets=["ds"])
    finally:
        await client.close()

    assert len(seen) == 4
    # Requests 0 (/auth/me) & 1 (/recall) for dotless-api-key:
    for req in seen[:2]:
        assert req.headers.get("x-api-key") == "dotless-api-key"
        assert "authorization" not in req.headers
    # Requests 2 (/auth/me) & 3 (/recall) for JWT:
    for req in seen[2:]:
        assert req.headers.get("authorization") == f"Bearer {jwt_token}"
        assert "x-api-key" not in req.headers


# ---------------------------------------------------------------------------
# Concurrent multi-principal isolation (no cross-caller leakage)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_principals_do_not_leak_credentials(monkeypatch):
    observed: dict[str, list[str | None]] = {"alpha": [], "beta": []}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/me":
            key = request.headers.get("x-api-key")
            return httpx.Response(200 if key in ("key-alpha", "key-beta") else 401)
        if request.url.path == "/api/v1/recall":
            # Introduce async yield so tasks genuinely interleave.
            body = json.loads(request.content.decode())
            query = body["query"]
            if query == "alpha":
                await asyncio.sleep(0.02)
            else:
                await asyncio.sleep(0.005)
            observed[query].append(request.headers.get("x-api-key"))
            return httpx.Response(200, json={"results": [{"text": f"for-{query}"}]})
        return httpx.Response(200, json={"status": "completed"})

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)
    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)

    async def run_principal_over_http(
        http_client: httpx.AsyncClient, name: str, api_key: str
    ) -> str:
        init = await http_client.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": api_key}),
            json=_mcp_init_payload(1),
        )
        assert init.status_code == 200
        sid = init.headers["mcp-session-id"]
        await http_client.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": api_key, "mcp-session-id": sid}),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        call = await http_client.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": api_key, "mcp-session-id": sid}),
            json=_mcp_tool_call_payload("recall", {"query": name, "datasets": "ds"}, req_id=2),
        )
        assert call.status_code == 200
        return json.dumps(_parse_mcp_response(call))

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8000"
            ) as http_client:
                res_a, res_b = await asyncio.gather(
                    run_principal_over_http(http_client, "alpha", "key-alpha"),
                    run_principal_over_http(http_client, "beta", "key-beta"),
                )
        assert "for-alpha" in res_a
        assert "for-beta" in res_b
        assert observed["alpha"] == ["key-alpha"]
        assert observed["beta"] == ["key-beta"]
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Session-to-principal binding
# ---------------------------------------------------------------------------


def test_cross_principal_mcp_session_id_reuse_returns_403_and_delete_unbinds(monkeypatch):
    monkeypatch.setenv("MCP_CORS_ALLOW_ORIGINS", "http://localhost:3000")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/me":
            key = request.headers.get("x-api-key")
            return httpx.Response(200 if key in ("key-a", "key-b") else 401)
        return httpx.Response(200, json={"results": []})

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)
    app = server._build_http_app("http", "127.0.0.1", require_caller_auth=True)

    with TestClient(app, base_url="http://127.0.0.1:8000") as tc:
        # Principal A creates session.
        init_a = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "key-a"}),
            json=_mcp_init_payload(1),
        )
        assert init_a.status_code == 200
        session_id = init_a.headers["mcp-session-id"]

        # Principal B attempts to reuse Principal A's session -> 403 + CORS header.
        hijack = tc.post(
            "/mcp",
            headers=_mcp_headers(
                {
                    "X-Api-Key": "key-b",
                    "mcp-session-id": session_id,
                    "Origin": "http://localhost:3000",
                }
            ),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert hijack.status_code == 403
        assert hijack.json() == {"error": "Session belongs to a different principal"}
        assert hijack.headers.get("access-control-allow-origin") == "http://localhost:3000"

        # Principal B cannot DELETE Principal A's session either -> 403.
        hijack_del = tc.delete(
            "/mcp",
            headers={"X-Api-Key": "key-b", "mcp-session-id": session_id},
        )
        assert hijack_del.status_code == 403

        # Principal A can legitimately use and DELETE its own session.
        ok_a = tc.post(
            "/mcp",
            headers=_mcp_headers({"X-Api-Key": "key-a", "mcp-session-id": session_id}),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert ok_a.status_code in (200, 202)

        del_a = tc.delete(
            "/mcp",
            headers={"X-Api-Key": "key-a", "mcp-session-id": session_id},
        )
        assert 200 <= del_a.status_code < 300


@pytest.mark.asyncio
async def test_session_binding_map_is_bounded_and_cleans_up_on_delete(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = _make_mock_client(handler, require_caller_auth=True)
    monkeypatch.setattr(server, "cognee_client", client)

    async def inner_app(scope, receive, send):
        method = scope["method"]
        sid = caller_auth.extract_header_value(scope.get("headers"), "x-emit-sid")
        headers = {"mcp-session-id": sid} if sid else {}
        resp = JSONResponse({"method": method}, status_code=200, headers=headers)
        await resp(scope, receive, send)

    mw = server.CallerAuthMiddleware(inner_app, max_sessions=2)
    transport = httpx.ASGITransport(app=mw)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r1 = await ac.post("/mcp", headers={"X-Api-Key": "k1", "X-Emit-Sid": "s1"})
            assert r1.status_code == 200
            r2 = await ac.post("/mcp", headers={"X-Api-Key": "k1", "X-Emit-Sid": "s2"})
            assert r2.status_code == 200
            r3 = await ac.post("/mcp", headers={"X-Api-Key": "k1", "X-Emit-Sid": "s3"})
            assert r3.status_code == 200
            # Bounded to max_sessions=2: s1 was evicted, s2 and s3 remain.
            assert list(mw._session_principals.keys()) == ["s2", "s3"]

            # Cross-principal on s2 -> 403.
            r_deny = await ac.post("/mcp", headers={"X-Api-Key": "k2", "mcp-session-id": "s2"})
            assert r_deny.status_code == 403

            # Owner DELETE removes s2 from bindings.
            r_del = await ac.delete("/mcp", headers={"X-Api-Key": "k1", "mcp-session-id": "s2"})
            assert r_del.status_code == 200
            assert "s2" not in mw._session_principals
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Default backward-compatible mode & startup guards
# ---------------------------------------------------------------------------


def test_default_mode_disables_caller_auth_and_keeps_static_api_key(monkeypatch):
    monkeypatch.delenv("MCP_REQUIRE_CALLER_AUTH", raising=False)
    monkeypatch.setenv("COGNEE_API_KEY", "static-legacy-key")
    monkeypatch.setenv("COGNEE_API_AUTH_SCHEME", "x-api-key")

    app = server._build_http_app("http", "127.0.0.1")
    mw_classes = [m.cls for m in app.user_middleware]
    assert server.CallerAuthMiddleware not in mw_classes

    client = CogneeClient(
        api_url="http://cognee:8000",
        api_token=server.resolve_api_token(None),
    )
    assert client.require_caller_auth is False
    assert client.api_token == "static-legacy-key"
    assert client._get_headers()["X-Api-Key"] == "static-legacy-key"


def test_main_startup_guard_requires_api_url_when_caller_auth_enabled(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CALLER_AUTH", "true")
    monkeypatch.setattr(sys, "argv", ["server.py", "--transport", "http"])
    monkeypatch.setattr(server, "cognee_client", None)
    monkeypatch.setattr(server.mcp, "_transforms", list(server.mcp._transforms))

    with pytest.raises(ValueError, match="MCP_REQUIRE_CALLER_AUTH=true requires --api-url"):
        asyncio.run(server.main())


def test_main_wires_require_caller_auth_without_static_token(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CALLER_AUTH", "true")
    monkeypatch.setenv("COGNEE_API_KEY", "static-env-secret")
    monkeypatch.setenv("COGNEE_API_TOKEN", "legacy-env-secret")

    captured: dict = {}

    class _CaptureClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def close(self):
            pass

    class _Stop(Exception):
        pass

    async def _stop_serve(*_args, **_kwargs):
        captured["serve_kwargs"] = _kwargs
        raise _Stop

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "server.py",
            "--transport",
            "http",
            "--api-url",
            "http://cognee:8000",
            "--api-token",
            "cli-secret",
        ],
    )
    monkeypatch.setattr(server, "CogneeClient", _CaptureClient)
    monkeypatch.setattr(server, "cognee_client", None)
    monkeypatch.setattr(server, "_serve_with_cors", _stop_serve)
    monkeypatch.setattr(server.mcp, "_transforms", list(server.mcp._transforms))

    with pytest.raises(_Stop):
        asyncio.run(server.main())

    assert captured["api_url"] == "http://cognee:8000"
    assert captured["api_token"] is None
    assert captured["require_caller_auth"] is True
    assert captured["serve_kwargs"]["require_caller_auth"] is True


# ---------------------------------------------------------------------------
# Per-caller identity isolation & canonical dataset UUID forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_caller_user_id_does_not_leak_across_callers_when_require_caller_auth_enabled():
    seen_auth: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-api-key")
        seen_auth.append((request.method, request.url.path, key))
        if request.url.path == "/api/v1/users/me":
            if key == "key-alpha":
                return httpx.Response(200, json={"id": "user-alpha"})
            if key == "key-beta":
                return httpx.Response(200, json={"id": "user-beta"})
            return httpx.Response(401, json={"detail": "unauthorized"})
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "sessions": [{"session_id": "s1", "user_id": "user-alpha"}],
                    "total": 1,
                    "limit": 20,
                    "offset": 0,
                    "has_more": False,
                },
            )
        if request.url.path == "/api/v1/sessions/s1":
            if request.method == "GET":
                return httpx.Response(200, json={"session_id": "s1", "user_id": "user-alpha"})
            if request.method == "DELETE":
                return httpx.Response(200, json={"deleted": True})
        if request.url.path == "/api/v1/remember/entry":
            return httpx.Response(200, json={"status": "session_stored"})
        return httpx.Response(404, json={"detail": "Not Found"})

    client = _make_mock_client(handler, require_caller_auth=True)
    try:
        with caller_auth.caller_credential_scope(("key-alpha", "x-api-key")):
            assert await client.caller_user_id() == "user-alpha"
            assert "_caller_user_id" not in client.__dict__
            page_alpha = await client.list_sessions()
            assert page_alpha["sessions"][0]["owned_by_caller"] is True
            detail_alpha = await client.get_session("s1")
            assert detail_alpha is not None and detail_alpha["owned_by_caller"] is True

        with caller_auth.caller_credential_scope(("key-beta", "x-api-key")):
            assert await client.caller_user_id() == "user-beta"
            assert "_caller_user_id" not in client.__dict__
            page_beta = await client.list_sessions()
            assert page_beta["sessions"][0]["owned_by_caller"] is False
            detail_beta = await client.get_session("s1")
            assert detail_beta is not None and detail_beta["owned_by_caller"] is False
            fb = await client.add_feedback(session_id="s1", qa_id="qa-1", score=5)
            assert fb == {"updated": True, "error": None}
            assert await client.delete_session("s1") is True
    finally:
        await client.close()

    assert ("POST", "/api/v1/remember/entry", "key-beta") in seen_auth
    assert ("DELETE", "/api/v1/sessions/s1", "key-beta") in seen_auth


@pytest.mark.asyncio
async def test_session_entry_and_remember_turn_forward_default_dataset_id(monkeypatch):
    canonical_id = "00000000-0000-0000-0000-0000000000d1"
    explicit_id = "00000000-0000-0000-0000-0000000000d2"
    monkeypatch.setenv("COGNEE_DATASET_ID", canonical_id)

    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/remember/entry"
        payloads.append(json.loads(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "status": "session_stored",
                "entry_id": "qa-1",
                "dataset_id": payloads[-1].get("dataset_id"),
            },
        )

    client = _make_mock_client(handler, require_caller_auth=False, api_token="tok")
    try:
        await client.remember("hello", session_id="sess-1")
        await client.remember("hello", dataset_name="other_ds", session_id="sess-2")
        await client.remember_turn(session_id="sess-3", question="q", answer="a")
        await client.remember_turn(
            session_id="sess-4", question="q", answer="a", dataset_id=explicit_id
        )
        await client.remember_turn(
            session_id="sess-5", question="q", answer="a", dataset_name="other_ds"
        )
    finally:
        await client.close()

    assert len(payloads) == 5
    # remember() with default dataset forwards COGNEE_DATASET_ID
    assert payloads[0]["dataset_id"] == canonical_id
    assert payloads[0]["session_id"] == "sess-1"
    # remember() with explicit non-default dataset does not inject COGNEE_DATASET_ID
    assert "dataset_id" not in payloads[1]
    assert payloads[1]["dataset_name"] == "other_ds"
    # remember_turn() with default dataset and no dataset_id forwards COGNEE_DATASET_ID
    assert payloads[2]["dataset_id"] == canonical_id
    assert payloads[2]["session_id"] == "sess-3"
    # remember_turn() with explicit dataset_id preserves caller's dataset_id
    assert payloads[3]["dataset_id"] == explicit_id
    # remember_turn() with explicit non-default dataset does not inject COGNEE_DATASET_ID
    assert "dataset_id" not in payloads[4]
    assert payloads[4]["dataset_name"] == "other_ds"
