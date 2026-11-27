import asyncio
import json

import pytest

from cognee.modules.improve.config import ImproveConfig
from cognee.modules.improve.inputs import ImproveRunInputs
from cognee.modules.migration import export as export_module
from cognee.modules.migration.export import ExportFacts, _stream_graph_to_cogx, _write_cogx


class Graph:
    def __init__(self, batches, error=None):
        self.batches = batches
        self.error = error
        self.calls = 0

    async def stream_graph_data(self):
        self.calls += 1
        for batch in self.batches:
            yield batch
        if self.error:
            raise self.error


def records(path):
    return {
        f.name: [json.loads(line) for line in f.read_text().splitlines()]
        for f in path.glob("*.jsonl")
    }


@pytest.mark.asyncio
async def test_split_topology_matches_complete_export_and_roundtrip(tmp_path):
    from cognee.modules.migration.cogx import read_archive
    from cognee.modules.migration.loader import translate_records

    nodes = [
        ("c1", {"type": "DocumentChunk", "text": "one"}),
        ("c2", {"type": "DocumentChunk", "text": "two"}),
        ("a", {"type": "Entity", "name": "Alice"}),
        ("b", {"type": "Entity", "name": "Bob"}),
    ]
    edges = [
        ("c1", "a", "contains", {}),
        ("c1", "b", "contains", {}),
        ("c1", "a", "contains", {}),
        ("c2", "a", "contains", {}),
        ("a", "b", "knows", {}),
        ("a", "b", "contradicts", {}),
    ]
    from cognee.modules.migration.cogx import (
        COGXConfidence,
        COGXEntity,
        COGXEvidence,
        omp_header_of,
    )

    nodes[2][1]["omp_header"] = json.dumps(
        omp_header_of(
            COGXEntity(
                external_id="a",
                name="Alice",
                evidence=[COGXEvidence(role="stated", ref="explicit")],
                confidence=COGXConfidence(outcome="confirmed", verified_by="human"),
            )
        )
    )
    ids = {
        name: f"{i:08d}-0000-4000-8000-000000000000"
        for i, name in enumerate(("c1", "c2", "a", "b"), 1)
    }
    nodes = [(ids[node_id], props) for node_id, props in nodes]
    edges = [(ids[src], ids[dst], relation, props) for src, dst, relation, props in edges]
    expected = tmp_path / "expected"
    _write_cogx(nodes, edges, expected, "test", ExportFacts(edge_support={}, actors={}))
    graph = Graph(
        [
            (nodes[:2], []),
            (nodes[2:], []),
            ([], edges[:3]),
            ([], edges[3:]),
            ([], [("a", "a", "SELF", {})]),
        ]
    )
    actual = tmp_path / "actual"
    assert await _stream_graph_to_cogx(graph, actual, "test", None, None) == (4, 6)
    assert graph.calls == 1
    assert records(actual) == records(expected)
    assert list(read_archive(actual))
    assert translate_records(read_archive(actual), mode="restore")


@pytest.mark.asyncio
async def test_overflow_and_cancel_leave_destination_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(export_module, "_COGX_MAX_TOPOLOGY", 1)
    destination = tmp_path / "out"
    destination.mkdir()
    (destination / "sentinel").write_text("old")
    nodes = [("c", {"type": "DocumentChunk", "text": "x"}), ("a", {"type": "Entity", "name": "a"})]
    edges = [("c", "a", "contains", {}), ("c", "a", "contains", {})]
    with pytest.raises(ValueError, match="degree"):
        await _stream_graph_to_cogx(Graph([(nodes, edges)]), destination, "test", None, None)
    assert (destination / "sentinel").read_text() == "old"
    with pytest.raises(asyncio.CancelledError):
        await _stream_graph_to_cogx(
            Graph([(nodes, [])], asyncio.CancelledError()), destination, "test", None, None
        )
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out"]
    assert (destination / "sentinel").read_text() == "old"


def test_conflict_review_defaults_true_and_allows_env_opt_out(monkeypatch):
    monkeypatch.delenv("IMPROVE_REVIEW_CONFLICTS", raising=False)
    assert ImproveConfig(_env_file=None).review_conflicts is True
    assert ImproveRunInputs.__dataclass_fields__["review_conflicts"].default is True
    monkeypatch.setenv("IMPROVE_REVIEW_CONFLICTS", "false")
    assert ImproveConfig(_env_file=None).review_conflicts is False
