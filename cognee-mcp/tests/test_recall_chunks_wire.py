"""Exercise registered recall over real Streamable HTTP, without any sockets."""

import json
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from src import server
from src.server_utils import RecallState
from starlette.testclient import TestClient

DATASET = "33333333-3333-3333-3333-333333333333"
DATA = "11111111-1111-1111-1111-111111111111"
SCHEMA = "cognee.recall.chunks.v1"
LEAF = "  First paragraph.\r\n\r\n[graph] Literal café.\r\n"
DISPLAY = "1 memory found (1 from synthetic)\n[graph] " + LEAF
REFS = f"\n  refs: data_id={DATA}, dataset_id={DATASET}"


@pytest.fixture
def mcp_request(monkeypatch):
    # Run normal registration and the production ASGI app. TestClient only
    # substitutes the HTTP transport; MCP itself serializes the JSON-RPC/SSE.
    monkeypatch.setattr(server.mcp, "_transforms", list(server.mcp._transforms))
    server.apply_tool_mode("default")
    app = server._build_http_app("http", "127.0.0.1")
    headers = {"Accept": "application/json, text/event-stream"}
    ids = count(1)
    with TestClient(app, base_url="http://127.0.0.1:8003") as client:

        def request(method, params=None, *, notification=False):
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = params
            if not notification:
                message["id"] = next(ids)
            response = client.post("/mcp", json=message, headers=headers)
            if notification:
                assert response.status_code == 202
                return None
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            result = next(
                json.loads(line[5:])
                for line in response.text.split("\n")
                if line.startswith("data:")
            )
            assert result["id"] == message["id"]
            if method == "initialize":
                headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
            return result["result"]

        result = request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "hermetic-test", "version": "1"},
            },
        )
        assert result is not None and result["protocolVersion"] == "2025-06-18"
        headers["MCP-Protocol-Version"] = result["protocolVersion"]
        request("notifications/initialized", notification=True)
        yield request


@pytest.fixture
def recall_backend(monkeypatch):
    row = {
        "source": "graph",
        "kind": "chunk",
        "text": LEAF,
        "dataset_name": "synthetic",
        "dataset_id": DATASET,
        "metadata": {"data_id": DATA},
    }
    backend = SimpleNamespace(
        recall=AsyncMock(return_value=[row]),
        get_recall_state=AsyncMock(return_value=RecallState("none")),
    )
    monkeypatch.setattr(server, "cognee_client", backend)
    return backend


def _call_recall(request, **arguments):
    return request("tools/call", {"name": "recall", "arguments": {"query": "fixture", **arguments}})


def _text_block(text, count, state):
    return [
        {"type": "text", "text": text, "_meta": {"cognee/memory": {"count": count, "state": state}}}
    ]


def test_registered_chunks_wire_preserves_display_and_null(mcp_request, recall_backend):
    recall = next(t for t in mcp_request("tools/list")["tools"] if t["name"] == "recall")
    assert recall["inputSchema"]["properties"]["include_references"]["default"] is False
    assert "outputSchema" not in recall

    result = _call_recall(mcp_request, search_type="CHUNKS", include_references=True)
    assert result == {
        "isError": False,
        "content": _text_block(DISPLAY + REFS, 1, "found"),
        "structuredContent": {
            "schema": SCHEMA,
            "hits": [
                {"text": LEAF, "ref": {"data_id": DATA, "dataset_id": DATASET}},
            ],
        },
    }

    row = recall_backend.recall.return_value[0]
    recall_backend.recall.return_value = [
        {**row, "text": "orphan" + REFS, "metadata": {}},
        row,
        {"source": "session", "answer": "cached"},
    ]
    result = _call_recall(mcp_request, search_type="chunks", include_references=True)
    assert result["structuredContent"] == {
        "schema": SCHEMA,
        "hits": [
            {"text": "orphan" + REFS, "ref": None},
            {"text": LEAF, "ref": {"data_id": DATA, "dataset_id": DATASET}},
        ],
    }
    assert result["content"][0]["_meta"] == {"cognee/memory": {"count": 3, "state": "found"}}
    recall_backend.get_recall_state.assert_not_awaited()


@pytest.mark.parametrize(
    "search_type,refs",
    [
        ("CHUNKS", False),
        (None, True),
        ("GRAPH_COMPLETION", True),
        ("CHUNKS_LEXICAL", True),
        ("SUMMARIES", True),
    ],
)
def test_other_modes_keep_display_without_the_chunks_payload(
    mcp_request, recall_backend, search_type, refs
):
    result = _call_recall(mcp_request, search_type=search_type, include_references=refs)
    assert result == {
        "isError": False,
        "content": _text_block(DISPLAY + (REFS if refs else ""), 1, "found"),
    }


def test_empty_and_error_stay_distinct(mcp_request, recall_backend):
    recall_backend.recall.return_value = []
    args = {"search_type": "CHUNKS", "include_references": True}
    assert _call_recall(mcp_request, **args) == {
        "isError": False,
        "content": _text_block("no matching memories", 0, "none"),
        "structuredContent": {"schema": SCHEMA, "hits": []},
    }

    request = httpx.Request("POST", "https://backend.invalid/api/v1/recall")
    recall_backend.recall.side_effect = httpx.HTTPStatusError(
        "Forbidden", request=request, response=httpx.Response(403, request=request)
    )
    result = _call_recall(mcp_request, **args)
    assert result["isError"] is True
    assert "HTTP 403" in result["content"][0]["text"]
    assert "structuredContent" not in result
