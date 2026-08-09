import importlib
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from cognee.context_global_variables import DatabaseContextManager


@pytest.mark.asyncio
async def test_context_exit_evicts_graph_engine_without_forcing_proxy_close(monkeypatch):
    """A context exit must not close a leased graph proxy still used elsewhere."""

    graph_cfg = {
        "graph_database_provider": "ladybug",
        "graph_file_path": "/tmp/test.lbug",
        "graph_database_subprocess_enabled": True,
    }

    graph_engine_cache = Mock()
    graph_engine_cache.is_cached.return_value = True
    graph_engine_cache.evict.return_value = True

    import cognee.context_global_variables as context_module

    graph_engine_module = importlib.import_module(
        "cognee.infrastructure.databases.graph.get_graph_engine"
    )
    import cognee.infrastructure.databases.dataset_queue as dataset_queue_module

    monkeypatch.setattr(context_module, "backend_access_control_enabled", lambda: True)
    monkeypatch.setattr(context_module, "get_graph_context_config", lambda: graph_cfg)
    monkeypatch.setattr(
        context_module,
        "get_vectordb_context_config",
        lambda: {"vector_db_subprocess_enabled": False},
    )
    monkeypatch.setattr(graph_engine_module, "graph_engine_cache", graph_engine_cache)

    queue = Mock()
    queue.release_slot_for = AsyncMock()
    monkeypatch.setattr(dataset_queue_module, "dataset_queue", lambda: queue)

    dataset_id = uuid4()
    manager = DatabaseContextManager(dataset_id, uuid4())

    await manager.__aexit__(None, None, None)

    graph_engine_cache.is_cached.assert_called_once_with(**graph_cfg)
    graph_engine_cache.evict.assert_called_once_with(**graph_cfg)
    queue.release_slot_for.assert_awaited_once_with(dataset_id)


@pytest.mark.asyncio
async def test_context_exit_evicts_vector_engine_without_forcing_proxy_close(monkeypatch):
    """Vector subprocess entries follow the same leased-cache safety rule."""

    vector_cfg = {
        "vector_db_provider": "lancedb",
        "vector_db_url": "",
        "vector_db_subprocess_enabled": True,
    }

    vector_engine_cache = Mock()
    vector_engine_cache.is_cached.return_value = True
    vector_engine_cache.evict.return_value = True

    import cognee.context_global_variables as context_module

    vector_engine_module = importlib.import_module(
        "cognee.infrastructure.databases.vector.create_vector_engine"
    )
    import cognee.infrastructure.databases.dataset_queue as dataset_queue_module

    monkeypatch.setattr(context_module, "backend_access_control_enabled", lambda: True)
    monkeypatch.setattr(
        context_module,
        "get_graph_context_config",
        lambda: {"graph_database_subprocess_enabled": False},
    )
    monkeypatch.setattr(context_module, "get_vectordb_context_config", lambda: vector_cfg)
    monkeypatch.setattr(vector_engine_module, "vector_engine_cache", vector_engine_cache)

    queue = Mock()
    queue.release_slot_for = AsyncMock()
    monkeypatch.setattr(dataset_queue_module, "dataset_queue", lambda: queue)

    dataset_id = uuid4()
    manager = DatabaseContextManager(dataset_id, uuid4())

    await manager.__aexit__(None, None, None)

    vector_engine_cache.is_cached.assert_called_once_with(**vector_cfg)
    vector_engine_cache.evict.assert_called_once_with(**vector_cfg)
    queue.release_slot_for.assert_awaited_once_with(dataset_id)
