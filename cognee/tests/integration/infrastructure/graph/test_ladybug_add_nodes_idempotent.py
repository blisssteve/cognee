from __future__ import annotations

from uuid import uuid4

import pytest

from cognee.infrastructure.engine import DataPoint
from cognee.infrastructure.databases.provenance import make_source_ref_key

try:
    from cognee.infrastructure.databases.graph.ladybug.adapter import LadybugAdapter

    HAS_LADYBUG = True
except ModuleNotFoundError:
    HAS_LADYBUG = False

pytestmark = pytest.mark.asyncio


class _TestEntity(DataPoint):
    name: str
    description: str = ""
    metadata: dict = {"index_fields": ["name"], "identity_fields": ["name"]}


async def test_add_nodes_is_idempotent_for_existing_deterministic_node(tmp_path):
    if not HAS_LADYBUG:
        pytest.skip("ladybug not installed")

    graph = LadybugAdapter(str(tmp_path / "graph_db"))
    try:
        first = _TestEntity(name="Shared deterministic node", description="first")
        second = _TestEntity(name="Shared deterministic node", description="second")
        assert first.id == second.id

        await graph.add_nodes([first])
        await graph.add_nodes([second])

        rows = await graph.query(
            "MATCH (n:Node) WHERE n.id = $id RETURN count(n), n.name, n.properties",
            {"id": str(first.id)},
        )
        assert rows[0][0] == 1
        assert rows[0][1] == "Shared deterministic node"
        assert '"description": "second"' in rows[0][2]
    finally:
        await graph.close()


async def test_add_nodes_deduplicates_repeated_ids_within_one_batch(tmp_path):
    if not HAS_LADYBUG:
        pytest.skip("ladybug not installed")

    graph = LadybugAdapter(str(tmp_path / "graph_db"))
    try:
        first = _TestEntity(name="Batch duplicate", description="first")
        second = _TestEntity(name="Batch duplicate", description="second")
        other = _TestEntity(name="Other", description="other")
        assert first.id == second.id

        await graph.add_nodes([first, second, other])

        rows = await graph.query("MATCH (n:Node) RETURN count(n)")
        assert rows[0][0] == 2
        duplicate_rows = await graph.query(
            "MATCH (n:Node) WHERE n.id = $id RETURN n.properties",
            {"id": str(first.id)},
        )
        assert '"description": "second"' in duplicate_rows[0][0]
    finally:
        await graph.close()


async def test_add_nodes_preserves_provenance_when_updating_existing_node(tmp_path):
    if not HAS_LADYBUG:
        pytest.skip("ladybug not installed")

    graph = LadybugAdapter(str(tmp_path / "graph_db"))
    try:
        dataset_id = uuid4()
        first_data_id = uuid4()
        second_data_id = uuid4()
        first_key = make_source_ref_key(dataset_id, first_data_id)
        second_key = make_source_ref_key(dataset_id, second_data_id)
        node = _TestEntity(name="Provenance replay", description="first")

        await graph.add_nodes([node], source_ref_key=first_key, pipeline_run_id=str(uuid4()))
        await graph.add_nodes(
            [_TestEntity(name="Provenance replay", description="second")],
            source_ref_key=second_key,
            pipeline_run_id=str(uuid4()),
        )

        snap = await graph.get_node_delete_data([str(node.id)])
        assert snap[str(node.id)].source_ref_keys == [first_key, second_key]
        assert snap[str(node.id)].source_dataset_ids == [str(dataset_id)]
    finally:
        await graph.close()
