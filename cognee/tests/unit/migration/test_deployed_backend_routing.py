"""Offline regression for the deployed graph-Falkor/vector-PGVector split.

No database connections are opened: the real engine factory selects a recording
PGVector constructor, while any graph-adapter use in a vector path fails.
"""
import importlib
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


@pytest.mark.asyncio
async def test_raw_vector_callers_route_to_pgvector_not_graph(monkeypatch):
    from cognee.context_global_variables import vector_db_config
    from cognee.infrastructure.databases.vector.pgvector import PGVectorAdapter as pg_module
    from cognee.modules.search.dataset_routing import index, route, store
    from cognee.modules.truth_subspace.centroids import upsert_centroids
    from cognee.modules.truth_subspace.models import TruthCentroidPayload
    from cognee.infrastructure.databases.vector import get_vector_engine_async

    factory = importlib.import_module("cognee.infrastructure.databases.vector.create_vector_engine")
    handles = importlib.import_module("cognee.infrastructure.databases.vector.get_vector_engine")
    config = {"vector_db_provider": "pgvector", "vector_db_url": "", "vector_db_name": "test", "vector_db_port": "5432", "vector_db_key": "", "vector_dataset_database_handler": "", "vector_db_username": "test", "vector_db_password": "test", "vector_db_host": "localhost", "vector_db_subprocess_enabled": False, "vector_db_schema": ""}
    class Recorder:
        def __init__(self, *args, **kwargs):
            self.upsert_raw_vectors = AsyncMock()
            async def retrieve(collection, ids, **kwargs):
                from types import SimpleNamespace
                if kwargs.get("include_vector"):
                    return [SimpleNamespace(id=ids[0], payload={"vector": [0.1, 0.2]})]
                return []
            self.retrieve = AsyncMock(side_effect=retrieve)
            self.score_by_ids = AsyncMock(return_value=[])
            self.has_collection = AsyncMock(return_value=True)
            from types import SimpleNamespace
            self.embedding_engine = SimpleNamespace(embed_text=AsyncMock(return_value=[[0.1, 0.2]]))
    pg = Recorder()
    monkeypatch.setattr(pg_module, "PGVectorAdapter", lambda *a, **kw: pg)
    monkeypatch.setattr(factory, "EmbeddingGateway", lambda _: object())
    monkeypatch.setattr(factory, "get_embedding_engine", lambda: object())
    monkeypatch.setattr(factory, "supported_databases", {"falkor": lambda **kw: pytest.fail("graph adapter used as vector engine")})
    # Exercise the real uncached factory without creating a connection or cache.
    create = factory._create_vector_engine.__wrapped__
    monkeypatch.setattr(handles, "create_vector_engine", lambda **kw: create(**kw))
    monkeypatch.setattr(store, "get_vectordb_config", lambda: type("Config", (), {"to_dict": lambda self: config})())
    monkeypatch.setattr(store, "ensure_default_store", AsyncMock())
    monkeypatch.setattr(route, "routing_width_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(index, "backend_access_control_enabled", lambda: True)
    dataset = uuid4()
    from cognee.tasks.memify.global_context_index.ids import create_root_summary_id
    row_id = create_root_summary_id(str(dataset))
    from cognee.tasks.summarization.models import GlobalContextSummary
    summary = GlobalContextSummary(id=row_id, text="hello", dataset_id=str(dataset), level=1, is_root=True)
    monkeypatch.setattr(index, "get_data_ids_by_dataset", AsyncMock(return_value={}))
    monkeypatch.setattr(route, "get_data_ids_by_dataset", AsyncMock(return_value={}))
    monkeypatch.setattr(index, "routing_width_matches", AsyncMock(return_value=True))
    token = vector_db_config.set(config)
    try:
        dataset_engine = await get_vector_engine_async()
        centroid = TruthCentroidPayload(dataset_id=str(dataset), slot=0, centroid=[1.0], count=1, truth_epoch=1, updated_at=1)
        await upsert_centroids(dataset_engine, [centroid])
        await index.sync_dataset_routes(str(dataset), [summary], dataset_engine)
        await route.route_datasets("question", [dataset], 1, 1.0, 0.0)
    finally:
        vector_db_config.reset(token)
    assert pg.upsert_raw_vectors.await_count >= 1
    assert any(call.kwargs.get("include_vector") is True for call in pg.retrieve.await_args_list)
    assert pg.score_by_ids.await_count == 1
