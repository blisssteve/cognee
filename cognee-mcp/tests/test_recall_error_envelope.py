"""Recall error signaling and leak containment through the real FastMCP envelope.

Regression: a backend 401 used to come back as a *successful* MCP result
(isError false) whose text merely said "Error: ...", and a later fix
re-introduced leaks by interpolating str(e)/repr(e) into the client message
and the persistent log. These tests drive the actual FastMCP client/server
round trip (in-memory transport — no network, no production DB) and pin:

- backend exceptions raise ToolError, so the envelope carries isError=true
  (401, 403, 500, 503, ConnectError, ReadTimeout, backend ValueError with a
  DSN, JSONDecodeError with a key, unexpected RuntimeError)
- the client message is a static category plus the bare HTTP status integer:
  never the reason phrase (attacker-controlled upstream text), never the
  host, never credentials riding the URL, never the response body
- the server-side log line carries the exception class and status integer
  only — synthetic canaries must not reach the client text, the log record,
  or captured stderr
- our own argument validation (validate_top_k) still surfaces its
  caller-owned message, runs before the backend, and never touches the log
- ToolError is raised `from None`: no chained cause a future handler could
  render
- successful recalls — including empty result sets — stay isError=false

Isolation: the module logger is replaced with an in-memory recorder and the
backend client is stubbed, so these tests write nothing to ~/.cognee/logs
and touch no credentials. (Importing src.server itself creates a log file as
a pre-existing import side effect shared by every test module — see
conftest.py.)
"""

import json
import sys
from pathlib import Path

import httpx
import pytest

MCP_ROOT = Path(__file__).resolve().parents[1]  # cognee-mcp/
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from fastmcp import Client
from fastmcp.exceptions import ToolError as ServerToolError

# Synthetic canaries ONLY — no real credential ever appears in this file.
API_KEY_CANARY = "sk-CANARY-KEY-0123456789abcdef"
URL_PASSWORD_CANARY = "PW-CANARY-9b1c"
DSN_CANARY = "postgresql://svc:S3CR3T-CANARY@db-canary.internal:5432/prod"
REASON_CANARY = "CANARY-REASON-7f3a"
HOST_CANARY = "cognee-canary.internal"

ALL_CANARIES = (
    API_KEY_CANARY,
    URL_PASSWORD_CANARY,
    DSN_CANARY,
    REASON_CANARY,
    HOST_CANARY,
    "db-canary.internal",
)


def _import_server():
    from src import server

    return server


class _LogRecorder:
    """In-memory stand-in for the module logger.

    Keeps log output out of the persistent ~/.cognee/logs sink and lets the
    tests assert exactly what was (not) interpolated into the record.
    """

    def __init__(self):
        self.records: list[tuple[str, tuple]] = []

    def error(self, msg, *args, **kwargs):
        self.records.append((str(msg), args))

    def warning(self, msg, *args, **kwargs):
        self.records.append((str(msg), args))

    def info(self, msg, *args, **kwargs):
        self.records.append((str(msg), args))

    def debug(self, msg, *args, **kwargs):
        self.records.append((str(msg), args))

    def rendered(self) -> list[str]:
        return [msg % args if args else msg for msg, args in self.records]


@pytest.fixture
def log_recorder(monkeypatch):
    server = _import_server()
    recorder = _LogRecorder()
    monkeypatch.setattr(server, "logger", recorder)
    return recorder


def _make_status_error(status_code: int) -> httpx.HTTPStatusError:
    """An HTTPStatusError where every channel would leak if echoed verbatim.

    str() of this exception embeds the full request URL; the URL carries a
    userinfo password *and* a query-param token (the two places real
    credentials ride); the response body echoes the token; the reason phrase
    is attacker-controlled upstream text.
    """
    url = (
        f"https://svc:{URL_PASSWORD_CANARY}@{HOST_CANARY}/api/v1/recall?api_token={API_KEY_CANARY}"
    )
    request = httpx.Request("POST", url)
    response = httpx.Response(
        status_code,
        text=f'{{"detail": "Invalid credentials: {API_KEY_CANARY}"}}',
        request=request,
        # httpx keeps the reason phrase in extensions (bytes).
        extensions={"reason_phrase": REASON_CANARY.encode("ascii")},
    )
    return httpx.HTTPStatusError(
        f"Client error '{status_code} {REASON_CANARY}' for url '{url}'",
        request=request,
        response=response,
    )


class _RaisingClient:
    """Stub cognee_client that raises a fixed exception — no network, no DB."""

    def __init__(self, exception_factory):
        self._factory = exception_factory
        self.calls = 0

    async def recall(self, **kwargs):
        self.calls += 1
        raise self._factory()


async def _call_recall(monkeypatch, server, client):
    monkeypatch.setattr(server, "cognee_client", client)
    async with Client(server.mcp) as mcp_client:
        return await mcp_client.call_tool("recall", {"query": "hello"}, raise_on_error=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 500, 503])
async def test_recall_http_status_error_envelope(monkeypatch, log_recorder, status_code):
    """401/403/500/503 (custom attacker reason phrase): isError=true, status
    integer on the wire, no reason/host/credential/body leakage anywhere."""
    server = _import_server()
    result = await _call_recall(
        monkeypatch, server, _RaisingClient(lambda: _make_status_error(status_code))
    )

    assert result.is_error is True
    text = result.content[0].text
    assert f"HTTP {status_code}" in text

    for canary in ALL_CANARIES:
        assert canary not in text, f"client text leaked {canary!r}"
    assert "Invalid credentials" not in text  # upstream body never echoed

    assert len(log_recorder.records) == 1
    logged = log_recorder.rendered()[0]
    assert f"status={status_code}" in logged
    for canary in ALL_CANARIES:
        assert canary not in logged, f"log record leaked {canary!r}"


@pytest.mark.asyncio
async def test_recall_backend_valueerror_with_dsn_is_sanitized(monkeypatch, log_recorder, capsys):
    """The confirmed blocker: a backend ValueError embedding a DSN (Neptune
    URL parsing, litellm key paths) must never reach wire or log verbatim."""
    server = _import_server()
    result = await _call_recall(
        monkeypatch,
        server,
        _RaisingClient(
            lambda: ValueError(f"Failed to parse connection URL '{DSN_CANARY}': bad scheme")
        ),
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "ValueError" in text  # classified, not echoed
    for canary in ALL_CANARIES:
        assert canary not in text, f"client text leaked {canary!r}"

    assert len(log_recorder.records) == 1
    logged = log_recorder.rendered()[0]
    assert "ValueError" in logged
    for canary in ALL_CANARIES:
        assert canary not in logged, f"log record leaked {canary!r}"

    # Nothing on the process streams either (includes any stray traceback).
    captured = capsys.readouterr()
    for canary in ALL_CANARIES:
        assert canary not in captured.out
        assert canary not in captured.err


@pytest.mark.asyncio
async def test_recall_json_decode_error_is_sanitized(monkeypatch, log_recorder):
    """JSONDecodeError is a ValueError subclass raised by response.json() in
    API mode — it must take the classified path, not the (removed)
    ValueError passthrough."""
    server = _import_server()
    result = await _call_recall(
        monkeypatch,
        server,
        _RaisingClient(
            lambda: json.JSONDecodeError(
                f"truncated upstream body {API_KEY_CANARY}",
                f'{{"api_key": "{API_KEY_CANARY}"',
                0,
            )
        ),
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "JSONDecodeError" in text
    for canary in ALL_CANARIES:
        assert canary not in text, f"client text leaked {canary!r}"

    logged = log_recorder.rendered()[0]
    for canary in ALL_CANARIES:
        assert canary not in logged, f"log record leaked {canary!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_class", [httpx.ConnectError, httpx.ReadTimeout], ids=["connect_error", "read_timeout"]
)
async def test_recall_transport_error_envelope(monkeypatch, log_recorder, exc_class):
    """httpx transport failures (the HTTPError branch): classified by class
    name, message never interpolated."""
    server = _import_server()
    result = await _call_recall(
        monkeypatch,
        server,
        _RaisingClient(lambda: exc_class(f"transport failure for {DSN_CANARY} ({API_KEY_CANARY})")),
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "could not reach the cognee API" in text
    assert exc_class.__name__ in text
    for canary in ALL_CANARIES:
        assert canary not in text, f"client text leaked {canary!r}"

    logged = log_recorder.rendered()[0]
    for canary in ALL_CANARIES:
        assert canary not in logged, f"log record leaked {canary!r}"


@pytest.mark.asyncio
async def test_recall_unexpected_exception_is_sanitized(monkeypatch, log_recorder):
    """Non-HTTP backend failures classify without echoing their message."""
    server = _import_server()
    result = await _call_recall(
        monkeypatch,
        server,
        _RaisingClient(lambda: RuntimeError(f"connection dsn {DSN_CANARY}")),
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "RuntimeError" in text
    for canary in ALL_CANARIES:
        assert canary not in text, f"client text leaked {canary!r}"

    logged = log_recorder.rendered()[0]
    for canary in ALL_CANARIES:
        assert canary not in logged, f"log record leaked {canary!r}"


@pytest.mark.asyncio
async def test_recall_validation_error_surfaces_message(monkeypatch, log_recorder):
    """Our own argument errors keep their actionable text, skip the backend,
    and never touch the error log."""
    server = _import_server()
    unused = _RaisingClient(AssertionError)  # .recall would raise AssertionError
    monkeypatch.setattr(server, "cognee_client", unused)

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "recall", {"query": "hello", "top_k": 10_000_000}, raise_on_error=False
        )

    assert result.is_error is True
    assert "top_k" in result.content[0].text
    assert unused.calls == 0  # rejected before any backend contact
    assert log_recorder.records == []  # validation is not an error-log event


@pytest.mark.asyncio
async def test_recall_toolerror_raised_from_none(monkeypatch, log_recorder):
    """Both ToolError raise sites use `from None`: no chained __cause__ a
    future fastmcp/mcp version or middleware could render into a traceback."""
    server = _import_server()
    monkeypatch.setattr(
        server,
        "cognee_client",
        _RaisingClient(lambda: ValueError(DSN_CANARY)),
    )

    with pytest.raises(ServerToolError) as exc_info:
        await server.recall(query="hello")

    err = exc_info.value
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert DSN_CANARY not in str(err)


@pytest.mark.asyncio
async def test_recall_success_envelope(monkeypatch, log_recorder):
    """Successful recalls round trip as isError=false with formatted text."""
    server = _import_server()

    class OkClient:
        async def recall(self, **kwargs):
            return [{"text": "recall-ok-payload"}]

    monkeypatch.setattr(server, "cognee_client", OkClient())

    async with Client(server.mcp) as client:
        result = await client.call_tool("recall", {"query": "hello"}, raise_on_error=False)

    assert result.is_error is False
    assert "recall-ok-payload" in result.content[0].text
    assert log_recorder.records == []


@pytest.mark.asyncio
async def test_recall_empty_results_stay_successful(monkeypatch, log_recorder):
    """An empty result set is a successful empty recall, not an error."""
    server = _import_server()

    class EmptyClient:
        async def recall(self, **kwargs):
            return []

        async def get_recall_state(self, *args, **kwargs):
            return None

    monkeypatch.setattr(server, "cognee_client", EmptyClient())

    async with Client(server.mcp) as client:
        result = await client.call_tool("recall", {"query": "hello"}, raise_on_error=False)

    assert result.is_error is False
    assert log_recorder.records == []


@pytest.mark.asyncio
async def test_recall_error_raises_for_default_client_behavior(monkeypatch, log_recorder):
    """Default client settings raise ToolError, so callers cannot miss it."""
    server = _import_server()
    monkeypatch.setattr(server, "cognee_client", _RaisingClient(lambda: _make_status_error(401)))

    from fastmcp.exceptions import ToolError as ClientToolError

    async with Client(server.mcp) as client:
        with pytest.raises(ClientToolError) as exc_info:
            await client.call_tool("recall", {"query": "hello"})

    assert "401" in str(exc_info.value)
    for canary in ALL_CANARIES:
        assert canary not in str(exc_info.value)
