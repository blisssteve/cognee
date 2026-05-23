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

    create_graph_engine = Mock()
    evict_graph_engine = Mock(return_value=True)
    is_graph_engine_cached = Mock(return_value=True)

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
    monkeypatch.setattr(graph_engine_module, "create_graph_engine", create_graph_engine)
    monkeypatch.setattr(graph_engine_module, "evict_graph_engine", evict_graph_engine)
    monkeypatch.setattr(graph_engine_module, "is_graph_engine_cached", is_graph_engine_cached)

    queue = Mock()
    queue.release_slot_for = AsyncMock()
    monkeypatch.setattr(dataset_queue_module, "dataset_queue", lambda: queue)

    dataset_id = uuid4()
    manager = DatabaseContextManager(dataset_id, uuid4())

    await manager.__aexit__(None, None, None)

    is_graph_engine_cached.assert_called_once_with(**graph_cfg)
    evict_graph_engine.assert_called_once_with(**graph_cfg)
    create_graph_engine.assert_not_called()
    queue.release_slot_for.assert_awaited_once_with(dataset_id)


@pytest.mark.asyncio
async def test_context_exit_evicts_vector_engine_without_forcing_proxy_close(monkeypatch):
    """Vector subprocess entries follow the same leased-cache safety rule."""

    vector_cfg = {
        "vector_db_provider": "lancedb",
        "vector_db_url": "",
        "vector_db_subprocess_enabled": True,
    }

    create_vector_engine = Mock()
    evict_vector_engine = Mock(return_value=True)
    is_vector_engine_cached = Mock(return_value=True)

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
    monkeypatch.setattr(vector_engine_module, "create_vector_engine", create_vector_engine)
    monkeypatch.setattr(vector_engine_module, "evict_vector_engine", evict_vector_engine)
    monkeypatch.setattr(vector_engine_module, "is_vector_engine_cached", is_vector_engine_cached)

    queue = Mock()
    queue.release_slot_for = AsyncMock()
    monkeypatch.setattr(dataset_queue_module, "dataset_queue", lambda: queue)

    dataset_id = uuid4()
    manager = DatabaseContextManager(dataset_id, uuid4())

    await manager.__aexit__(None, None, None)

    is_vector_engine_cached.assert_called_once_with(**vector_cfg)
    evict_vector_engine.assert_called_once_with(**vector_cfg)
    create_vector_engine.assert_not_called()
    queue.release_slot_for.assert_awaited_once_with(dataset_id)
