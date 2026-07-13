from types import SimpleNamespace
from uuid import uuid4

import pytest

from cognee.infrastructure.databases.provenance import (
    EdgeIdentity,
    GRAPH_DELETE_MODE_GRAPH_PROVENANCE,
    GRAPH_DELETE_MODE_KEY,
    GRAPH_PROVENANCE_VERSION,
    GRAPH_PROVENANCE_VERSION_KEY,
    make_source_ref_key,
    make_source_run_ref,
)
from cognee.modules.migrations.versions.namespace_entity_type_node_ids import _migrate_graph


class _Graph:
    def __init__(self, node_snapshot, edge_snapshot):
        self.node_snapshot = node_snapshot
        self.edge_snapshot = edge_snapshot
        self.edge_snapshots: dict[EdgeIdentity, SimpleNamespace] | None = None
        self.node_attaches = []
        self.edge_attaches = []
        self.added_nodes = []
        self.added_edges = []
        self.deleted_nodes = []

    async def get_graph_metadata(self):
        # Marked graph-provenance, so the migration snapshots/preserves provenance.
        return {
            GRAPH_DELETE_MODE_KEY: GRAPH_DELETE_MODE_GRAPH_PROVENANCE,
            GRAPH_PROVENANCE_VERSION_KEY: GRAPH_PROVENANCE_VERSION,
        }

    async def get_node_delete_data(self, node_ids):
        return {node_id: self.node_snapshot for node_id in node_ids}

    async def get_edge_delete_data(self, edges):
        if self.edge_snapshots is not None:
            return {edge: self.edge_snapshots[edge] for edge in edges}
        return {edge: self.edge_snapshot for edge in edges}

    async def add_nodes(self, nodes):
        self.added_nodes.extend(nodes)

    async def add_edges(self, edges):
        self.added_edges.extend(edges)

    async def delete_nodes(self, node_ids):
        self.deleted_nodes.extend(node_ids)

    async def attach_node_source_refs(self, node_ids, refs, pipeline_run_id=None):
        self.node_attaches.append((node_ids, refs, pipeline_run_id))

    async def attach_edge_source_refs(self, edges, refs, pipeline_run_id=None):
        self.edge_attaches.append((edges, refs, pipeline_run_id))


@pytest.mark.asyncio
async def test_migrate_graph_preserves_existing_graph_provenance():
    dataset_id = uuid4()
    data_id = uuid4()
    run_id = uuid4()
    source_ref = make_source_ref_key(dataset_id, data_id)
    source_run_ref = make_source_run_ref(run_id, source_ref)
    node_snapshot = SimpleNamespace(source_ref_keys=[source_ref], source_run_refs=[source_run_ref])
    edge_snapshot = SimpleNamespace(source_ref_keys=[source_ref], source_run_refs=[source_run_ref])
    graph = _Graph(node_snapshot, edge_snapshot)

    remapped = await _migrate_graph(
        graph,
        {"old-node": "new-node"},
        {"old-node": {"id": "old-node", "name": "Alice", "type": "Entity"}},
        [("old-node", "chunk", "contains", {"source_node_id": "old-node"})],
    )

    assert remapped == 1
    assert graph.node_attaches == [(["new-node"], [source_ref], str(run_id))]
    assert graph.edge_attaches == [
        ([EdgeIdentity("new-node", "chunk", "contains")], [source_ref], str(run_id))
    ]


@pytest.mark.asyncio
async def test_migrate_graph_unions_provenance_when_old_edges_collapse():
    dataset_id = uuid4()
    first_data_id = uuid4()
    second_data_id = uuid4()
    first_run_id = uuid4()
    second_run_id = uuid4()
    first_ref = make_source_ref_key(dataset_id, first_data_id)
    second_ref = make_source_ref_key(dataset_id, second_data_id)
    first_run_ref = make_source_run_ref(first_run_id, first_ref)
    second_run_ref = make_source_run_ref(second_run_id, second_ref)

    first_old_edge = EdgeIdentity("old-a", "chunk", "contains")
    second_old_edge = EdgeIdentity("old-b", "chunk", "contains")
    graph = _Graph(
        node_snapshot=SimpleNamespace(source_ref_keys=[], source_run_refs=[]), edge_snapshot=None
    )
    graph.edge_snapshots = {
        first_old_edge: SimpleNamespace(
            source_ref_keys=[first_ref], source_run_refs=[first_run_ref]
        ),
        second_old_edge: SimpleNamespace(
            source_ref_keys=[second_ref], source_run_refs=[second_run_ref]
        ),
    }

    remapped = await _migrate_graph(
        graph,
        {"old-a": "new-node", "old-b": "new-node"},
        {
            "old-a": {"id": "old-a", "name": "Alice", "type": "Entity"},
            "old-b": {"id": "old-b", "name": "Alice", "type": "EntityType"},
        },
        [
            ("old-a", "chunk", "contains", {"sequence": "first"}),
            ("old-b", "chunk", "contains", {"sequence": "last"}),
        ],
    )

    assert remapped == 1
    assert graph.added_edges == [("new-node", "chunk", "contains", {"sequence": "last"})]
    assert graph.edge_attaches == [
        ([EdgeIdentity("new-node", "chunk", "contains")], [first_ref], str(first_run_id)),
        ([EdgeIdentity("new-node", "chunk", "contains")], [second_ref], str(second_run_id)),
    ]


class _LedgerGraph(_Graph):
    """A pre-provenance (ledger) graph: not marked, and its Node/EDGE tables have
    no provenance columns, so reading them raises (as Kuzu does)."""

    async def get_graph_metadata(self):
        return {}

    async def get_node_delete_data(self, node_ids):
        raise RuntimeError("Binder exception: Cannot find property source_ref_keys for n.")

    async def get_edge_delete_data(self, edges):
        raise RuntimeError("Binder exception: Cannot find property source_ref_keys for r.")


@pytest.mark.asyncio
async def test_migrate_graph_skips_provenance_on_ledger_graph():
    """On an old/ledger graph the migration must NOT read provenance columns
    (they don't exist) nor attempt to restore — it just re-keys."""
    graph = _LedgerGraph(node_snapshot=None, edge_snapshot=None)

    remapped = await _migrate_graph(
        graph,
        {"old-node": "new-node"},
        {"old-node": {"id": "old-node", "name": "Alice", "type": "Entity"}},
        [("old-node", "chunk", "contains", {"source_node_id": "old-node"})],
    )

    assert remapped == 1
    assert graph.node_attaches == []
    assert graph.edge_attaches == []
