"""Regression tests for API-mode credential env resolution.

Incident shape: the container's env_file supplies only ``COGNEE_API_TOKEN``,
entrypoint.sh forwards ``--api-token`` only when ``API_TOKEN`` is exported
(which this deployment deliberately does not do), and ``main()`` used to read
only ``COGNEE_API_KEY`` as the argparse default. The resolved token was then
``None``, ``CogneeClient._get_headers`` sent no auth header at all, and every
recall against the backend failed with 401 — while the very same token value
returned HTTP 200 when exercised directly against /datasets.

These tests pin the precedence contract:
    explicit --api-token CLI value > COGNEE_API_KEY > COGNEE_API_TOKEN > None
"""

import asyncio
import importlib
import sys
from pathlib import Path

import pytest

MCP_ROOT = Path(__file__).resolve().parents[1]  # cognee-mcp/
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

server = importlib.import_module("src.server")
cognee_client_mod = importlib.import_module("src.cognee_client")
resolve_api_token = server.resolve_api_token
CogneeClient = cognee_client_mod.CogneeClient

ENV_VARS = ("COGNEE_API_KEY", "COGNEE_API_TOKEN", "COGNEE_API_AUTH_SCHEME")


@pytest.fixture(autouse=True)
def isolated_credential_env(monkeypatch):
    """Keep the host/CI environment from leaking credentials into these tests."""
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_cli_token_wins_over_both_env_vars(monkeypatch):
    monkeypatch.setenv("COGNEE_API_KEY", "key-env")
    monkeypatch.setenv("COGNEE_API_TOKEN", "token-env")

    assert resolve_api_token("cli-token") == "cli-token"


def test_cognee_api_key_is_canonical_over_legacy_token(monkeypatch):
    monkeypatch.setenv("COGNEE_API_KEY", "key-env")
    monkeypatch.setenv("COGNEE_API_TOKEN", "token-env")

    assert resolve_api_token(None) == "key-env"


def test_legacy_token_used_when_api_key_absent(monkeypatch):
    # The exact incident configuration: only COGNEE_API_TOKEN in the env.
    monkeypatch.setenv("COGNEE_API_TOKEN", "token-env")

    assert resolve_api_token(None) == "token-env"


def test_no_credentials_resolves_to_none():
    assert resolve_api_token(None) is None
    assert resolve_api_token("") is None


def test_startup_path_authenticates_client_with_legacy_env_only(monkeypatch):
    """Client-side half of the startup path: the token main() would resolve is
    carried by the client and sent as X-Api-Key (dotless keys) — not silently
    dropped. (The main()-level wiring itself is pinned by the *_at_wiring
    tests below, which run main() for real.)
    """
    monkeypatch.setenv("COGNEE_API_TOKEN", "regression-legacy-token")

    args_api_token = None  # what argparse yields when the flag is not passed
    client = CogneeClient(
        api_url="http://cognee:8000",
        api_token=resolve_api_token(args_api_token),
    )

    assert client.api_token == "regression-legacy-token"
    headers = client._get_headers()
    assert headers.get("X-Api-Key") == "regression-legacy-token"
    assert "Authorization" not in headers


def test_startup_path_without_credentials_sends_no_auth_header(monkeypatch):
    """The pre-fix 401 shape: no env credentials means no auth header at all."""
    client = CogneeClient(api_url="http://cognee:8000", api_token=resolve_api_token(None))

    assert client.api_token is None
    headers = client._get_headers()
    assert "X-Api-Key" not in headers
    assert "Authorization" not in headers


class _StopMain(Exception):
    """Sentinel raised from the patched stdio runner so main() stops post-wiring."""


def _run_main_capture_client(monkeypatch, argv):
    """Run server.main() until it would start serving; return CogneeClient's kwargs.

    The stdio entrypoint is patched to raise immediately after client
    construction, so the test drives the real argparse -> resolve_api_token ->
    CogneeClient call site inside main() without binding a port or speaking
    stdio. ``--api-url`` keeps the run in API mode, so no migration or cognee
    setup ever runs.
    """
    captured = {}

    class _StubClient:
        def __init__(self, api_url=None, api_token=None, api_auth_scheme=None):
            captured.update(
                api_url=api_url,
                api_token=api_token,
                api_auth_scheme=api_auth_scheme,
            )

        async def close(self):
            pass

    async def _stop_instead_of_serving(**_kwargs):
        raise _StopMain

    # Determinism: these feed argparse defaults / cloud-serve branching in
    # main(); credential vars are scrubbed by the autouse fixture and set
    # per-test.
    for var in (
        "COGNEE_BASE_URL",
        "COGNEE_SERVICE_URL",
        "COGNEE_MCP_TOOL_MODE",
        "COGNEE_API_AUTH_SCHEME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "argv", ["server.py", *argv])
    monkeypatch.setattr(server, "CogneeClient", _StubClient)
    # main() rebinds both globals; monkeypatch restores the originals at teardown.
    monkeypatch.setattr(server, "cognee_client", None)
    monkeypatch.setattr(server.mcp, "_transforms", list(server.mcp._transforms))
    monkeypatch.setattr(server.mcp, "run_stdio_async", _stop_instead_of_serving)

    with pytest.raises(_StopMain):
        asyncio.run(server.main())
    return captured


def test_main_wiring_resolves_legacy_env_token(monkeypatch):
    """The incident shape at the real call site: entrypoint passes no
    --api-token, env_file supplies only COGNEE_API_TOKEN, and main() must
    still hand the resolved token to CogneeClient. Reverting main() to pass
    ``args.api_token`` directly fails here even though every helper-level
    test above still passes.
    """
    monkeypatch.setenv("COGNEE_API_TOKEN", "wired-from-env")

    captured = _run_main_capture_client(monkeypatch, ["--api-url", "http://cognee:8000"])

    assert captured["api_token"] == "wired-from-env"


def test_main_wiring_cli_token_beats_env(monkeypatch):
    """An explicit --api-token wins over both env vars inside main() itself."""
    monkeypatch.setenv("COGNEE_API_KEY", "key-env")
    monkeypatch.setenv("COGNEE_API_TOKEN", "token-env")

    captured = _run_main_capture_client(
        monkeypatch, ["--api-url", "http://cognee:8000", "--api-token", "cli-token"]
    )

    assert captured["api_token"] == "cli-token"


def test_jwt_shaped_token_sends_bearer_header(monkeypatch):
    """Dot-containing (JWT-shaped) tokens ride Authorization: Bearer, not X-Api-Key.

    Pins the header dispatch a COGNEE_API_TOKEN-supplied JWT depends on; the
    dotless X-Api-Key path is covered by the startup tests above.
    """
    monkeypatch.setenv("COGNEE_API_TOKEN", "header.payload.signature")

    client = CogneeClient(api_url="http://cognee:8000", api_token=resolve_api_token(None))

    headers = client._get_headers()
    assert headers["Authorization"] == "Bearer header.payload.signature"
    assert "X-Api-Key" not in headers
