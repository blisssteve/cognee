"""Unit test for COGX export entrypoint routing under bounded stream adapter.

Ensures that export_dataset with format="cogx" uses stream_graph_data and never
calls get_graph_data. Built with single-module globals AST loader and import guard
to block live DB/Docker/env/network and unstubbed cognee imports.
"""

import ast
import asyncio
from dataclasses import dataclass
import importlib.util
import json
import logging
from pathlib import Path
import pickle
import shutil
import socket
import sqlite3
import sys
import tempfile
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4
import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
COGX_PATH = WORKTREE_ROOT / "cognee/modules/migration/cogx.py"
EXPORT_PATH = WORKTREE_ROOT / "cognee/modules/migration/export.py"


class DenyUnstubbedCogneeFinder:
    """MetaPathFinder that denies any unstubbed cognee imports."""
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "cognee" or fullname.startswith("cognee."):
            if fullname in sys.modules:
                return None
            raise ImportError(
                f"Import of unstubbed cognee module '{fullname}' is forbidden during offline tests"
            )
        return None


def _deny_network(*args, **kwargs):
    raise PermissionError("Network connections are denied during offline tests")


@pytest.fixture(autouse=True)
def offline_guard():
    """Install strict import blocker for unstubbed cognee and deny network calls."""
    saved_meta_path = list(sys.meta_path)
    saved_modules = dict(sys.modules)
    saved_socket_connect = socket.socket.connect
    saved_create_connection = getattr(socket, "create_connection", None)

    finder = DenyUnstubbedCogneeFinder()
    sys.meta_path.insert(0, finder)
    socket.socket.connect = _deny_network
    if saved_create_connection is not None:
        socket.create_connection = _deny_network

    try:
        yield
    finally:
        socket.socket.connect = saved_socket_connect
        if saved_create_connection is not None:
            socket.create_connection = saved_create_connection
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)
        sys.meta_path[:] = saved_meta_path

        # Restore sys.modules completely
        for k in list(sys.modules.keys()):
            if k not in saved_modules:
                sys.modules.pop(k, None)
        sys.modules.update(saved_modules)


def load_cogx_module():
    module_name = "isolated_cogx_entrypoint_test"
    if module_name in sys.modules:
        return sys.modules[module_name]

    spec = importlib.util.spec_from_file_location(module_name, COGX_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create spec for {COGX_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _stub_empty_package(name: str):
    mod = types.ModuleType(name)
    mod.__path__ = []
    mod.__file__ = f"<stub {name}>"
    sys.modules[name] = mod
    return mod


def _build_test_harness(cogx_mod):
    """Compile export.py in a registered module with a single module globals namespace.
    
    AST filters top-level nodes to exclude imports that would pull in live cognee/db/docker,
    and executes all selected nodes directly in module.__dict__.
    """
    module_name = "isolated_export_entrypoint"
    mod = types.ModuleType(module_name)
    mod.__file__ = str(EXPORT_PATH)
    sys.modules[module_name] = mod

    # Stub root and parent cognee modules with empty __path__ so local imports find stubs
    _stub_empty_package("cognee")
    _stub_empty_package("cognee.modules")
    _stub_empty_package("cognee.modules.data")
    _stub_empty_package("cognee.modules.data.constants")
    _stub_empty_package("cognee.modules.data.exceptions")
    _stub_empty_package("cognee.modules.data.exceptions.exceptions")
    _stub_empty_package("cognee.modules.data.methods")
    _stub_empty_package("cognee.modules.migration")
    _stub_empty_package("cognee.modules.migration.cogx")
    _stub_empty_package("cognee.modules.migration.formats")
    _stub_empty_package("cognee.modules.migration.snapshot")
    _stub_empty_package("cognee.modules.users")
    _stub_empty_package("cognee.modules.users.methods")
    _stub_empty_package("cognee.modules.graph")
    _stub_empty_package("cognee.modules.graph.utils")
    _stub_empty_package("cognee.modules.graph.utils.fact_conflicts")
    _stub_empty_package("cognee.context_global_variables")
    _stub_empty_package("cognee.infrastructure")
    _stub_empty_package("cognee.infrastructure.databases")
    _stub_empty_package("cognee.infrastructure.databases.graph")
    _stub_empty_package("cognee.infrastructure.databases.vector")
    _stub_empty_package("cognee.infrastructure.databases.vector.embeddings")
    _stub_empty_package("cognee.infrastructure.databases.vector.embeddings.config")
    _stub_empty_package("cognee.infrastructure.databases.relational")
    _stub_empty_package("cognee.shared")
    _stub_empty_package("cognee.shared.logging_utils")
    _stub_empty_package("cognee.shared.pipeline_names")

    # Wire sub-stubs with required callables
    fc_mod = sys.modules["cognee.modules.graph.utils.fact_conflicts"]
    setattr(fc_mod, "fact_status", lambda props: None)

    class GraphSnapshot:
        def __init__(self, nodes, edges, dataset_name=None, dataset_id=None, link_relations=False):
            self.nodes = nodes
            self.edges = edges
            self.dataset_name = dataset_name
            self.dataset_id = dataset_id
            self.link_relations = link_relations
            self.saved_destinations = []

        def save(self, destination):
            self.saved_destinations.append(str(destination))

    def build_snapshot(nodes, edges, dataset_name=None, dataset_id=None, link_relations=False):
        return GraphSnapshot(nodes, edges, dataset_name=dataset_name, dataset_id=dataset_id, link_relations=link_relations)

    # Base globals in mod.__dict__
    mod.__dict__.update({
        "__name__": module_name,
        "__file__": str(EXPORT_PATH),
        "DEFAULT_DATASET_NAME": "default_dataset",
        "GraphSnapshot": GraphSnapshot,
        "build_snapshot": build_snapshot,
        "json": json,
        "sqlite3": sqlite3,
        "tempfile": tempfile,
        "shutil": shutil,
        "pickle": pickle,
        "Path": Path,
        "UUID": UUID,
        "Any": Any,
        "dataclass": dataclass,
        "asyncio": asyncio,
        "get_logger": lambda name: logging.getLogger(name),
        "logger": logging.getLogger("test_export"),
        "COGXArchiveWriter": cogx_mod.COGXArchiveWriter,
        "COGXConfidence": cogx_mod.COGXConfidence,
        "COGXContributor": cogx_mod.COGXContributor,
        "COGXDocument": cogx_mod.COGXDocument,
        "COGXEntity": cogx_mod.COGXEntity,
        "COGXEvidence": cogx_mod.COGXEvidence,
        "COGXFact": cogx_mod.COGXFact,
        "COGXOrigin": cogx_mod.COGXOrigin,
        "header_from_graph_properties": cogx_mod.header_from_graph_properties,
        "parse_omp_header": cogx_mod.parse_omp_header,
        "parse_timestamp": cogx_mod.parse_timestamp,
        "write_social_layer": cogx_mod.write_social_layer,
        "write_json": MagicMock(),
        "write_graphml": MagicMock(),
        "write_cypher": MagicMock(),
        "COGNIFY_PIPELINE_NAME": "cognify",
    })

    with open(EXPORT_PATH, "r", encoding="utf-8") as f:
        src = f.read()

    tree = ast.parse(src, filename=str(EXPORT_PATH))

    # Strip top-level cognee imports to avoid any unstubbed import attempt
    filtered_body = [
        node for node in tree.body
        if not (
            (isinstance(node, ast.ImportFrom) and node.module and (node.module == "cognee" or node.module.startswith("cognee.")))
            or (isinstance(node, ast.Import) and any(alias.name == "cognee" or alias.name.startswith("cognee.") for alias in node.names))
        )
    ]
    tree.body = filtered_body
    ast.fix_missing_locations(tree)

    code = compile(tree, str(EXPORT_PATH), "exec")
    # Execute code strictly in mod.__dict__ (SINGLE globals dict registered in sys.modules)
    exec(code, mod.__dict__)
    return mod


@pytest.fixture(scope="session")
def cogx_mod():
    return load_cogx_module()


@pytest.fixture
def export_mod(cogx_mod):
    return _build_test_harness(cogx_mod)


def _setup_route_mocks(export_mod, dataset_obj, fake_graph_engine):
    """Stub the required local function imports for export_dataset execution."""
    class FakeContext:
        def __init__(self, ds_id, owner_id):
            self.ds_id = ds_id
            self.owner_id = owner_id

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    ctx_mod = sys.modules["cognee.context_global_variables"]
    setattr(ctx_mod, "set_database_global_context_variables", FakeContext)

    graph_mod = sys.modules["cognee.infrastructure.databases.graph"]
    setattr(graph_mod, "get_graph_engine", AsyncMock(return_value=fake_graph_engine))

    exc_mod = sys.modules["cognee.modules.data.exceptions.exceptions"]
    class DatasetNotFoundError(Exception):
        pass
    setattr(exc_mod, "DatasetNotFoundError", DatasetNotFoundError)

    data_methods = sys.modules["cognee.modules.data.methods"]
    setattr(data_methods, "get_authorized_existing_datasets", AsyncMock(return_value=[dataset_obj]))

    user_methods = sys.modules["cognee.modules.users.methods"]
    setattr(user_methods, "get_default_user", AsyncMock(return_value=types.SimpleNamespace(id=dataset_obj.owner_id)))

    emb_mod = sys.modules["cognee.infrastructure.databases.vector.embeddings.config"]
    setattr(emb_mod, "get_embedding_context_config", lambda: types.SimpleNamespace(embedding_model="text-embedding-3-small"))


@pytest.mark.asyncio
async def test_cogx_uses_stream_and_never_calls_get_graph_data(export_mod, monkeypatch, tmp_path):
    dataset_id = uuid4()
    owner_id = uuid4()
    dataset_obj = types.SimpleNamespace(id=dataset_id, owner_id=owner_id, name="stream_test_ds")

    fake_graph_engine = MagicMock()
    # If get_graph_data is called, raise an assertion error immediately
    fake_graph_engine.get_graph_data = AsyncMock(
        side_effect=AssertionError("get_graph_data must not be called under stream COGX export")
    )
    fake_graph_engine.stream_graph_data = MagicMock()

    stream_called = False

    async def fake_stream_graph_to_cogx(
        graph_engine,
        destination,
        dataset_name,
        embedding_model=None,
        migration_revision=None,
        facts=None,
        dataset_id=None,
    ):
        nonlocal stream_called
        stream_called = True
        assert graph_engine is fake_graph_engine
        assert dataset_name == "stream_test_ds"
        assert dataset_id == dataset_obj.id
        return 42, 17

    monkeypatch.setattr(export_mod, "_stream_graph_to_cogx", fake_stream_graph_to_cogx)
    monkeypatch.setattr(export_mod, "_stored_migration_revision", AsyncMock(return_value="rev-123"))

    _setup_route_mocks(export_mod, dataset_obj, fake_graph_engine)

    dest = tmp_path / "export_dest"
    result = await export_mod.export_dataset(
        dataset="stream_test_ds",
        format="cogx",
        destination=dest,
        user=types.SimpleNamespace(id=owner_id),
    )

    assert stream_called is True
    assert fake_graph_engine.get_graph_data.call_count == 0
    assert result.num_nodes == 42
    assert result.num_edges == 17
    assert result.format == "cogx"
    assert result.destination == str(dest)


@pytest.mark.asyncio
async def test_stream_graph_to_cogx_loads_batch_facts_and_provenance(
    export_mod, monkeypatch, tmp_path
):
    dest = tmp_path / "bounded_facts_dest"
    dataset_id = uuid4()
    node_id = "test-node-1"
    edge = ("test-node-1", "test-node-2", "relates", {"source_user": "alice@example.com"})

    fake_graph_engine = MagicMock()

    async def fake_stream():
        yield [(node_id, {"name": "TestNode", "type": "Entity", "source_user": "bob@example.com"})], [edge]

    fake_graph_engine.stream_graph_data = fake_stream

    actors_loaded = []

    async def fake_load_actors(nodes):
        actors_loaded.append(nodes)
        return {
            "bob@example.com": export_mod.Actor(kind="human", accountable="bob@example.com"),
            "alice@example.com": export_mod.Actor(kind="agent", accountable="owner@example.com"),
        }

    edge_support_loaded = []

    async def fake_load_edge_support(ds_id, edges):
        edge_support_loaded.append((ds_id, edges))
        return {
            "test-node-1:relates:test-node-2": [
                export_mod.EdgeSupport(chunk_id="chunk-1", kind="extracted", confidence=0.95)
            ]
        }

    # Module functions use module.__dict__, so patching export_mod via monkeypatch updates the single globals
    monkeypatch.setattr(export_mod, "_load_actors", fake_load_actors)
    monkeypatch.setattr(export_mod, "_load_edge_support", fake_load_edge_support)

    nodes_cnt, edges_cnt = await export_mod._stream_graph_to_cogx(
        graph_engine=fake_graph_engine,
        destination=dest,
        dataset_name="test_ds",
        facts=None,
        dataset_id=dataset_id,
    )

    assert nodes_cnt == 1
    assert edges_cnt == 1
    assert len(actors_loaded) == 2  # Once for node batch, once for edge batch pseudo_nodes
    assert len(edge_support_loaded) == 1
    assert edge_support_loaded[0][0] == dataset_id

    # Verify real COGX archive outputs provenance fields
    entities_file = dest / "entities.jsonl"
    assert entities_file.exists()
    with open(entities_file, "r", encoding="utf-8") as f:
        entity_record = json.loads(f.readline())
    assert entity_record["kind"] == "entity"
    assert entity_record["origin"]["id"] == "test-node-1"
    assert entity_record["accountable"] == "bob@example.com"
    assert any(c["actor"] == "bob@example.com" for c in entity_record["contributors"])

    facts_file = dest / "facts.jsonl"
    assert facts_file.exists()
    with open(facts_file, "r", encoding="utf-8") as f:
        fact_record = json.loads(f.readline())
    assert fact_record["kind"] == "fact"
    assert fact_record["ai_involvement"] == "full"
    assert len(fact_record["evidence"]) == 1
    assert fact_record["evidence"][0]["ref"] == "chunk-1"


@pytest.mark.asyncio
async def test_non_cogx_pydantic_destination_none_does_not_write_file(export_mod, tmp_path):
    dataset_id = uuid4()
    owner_id = uuid4()
    dataset_obj = types.SimpleNamespace(id=dataset_id, owner_id=owner_id, name="pydantic_test_ds")

    fake_graph_engine = MagicMock()
    fake_graph_engine.get_graph_data = AsyncMock(
        return_value=([("1", {"name": "Node1"})], [("1", "2", "rel", {})])
    )

    _setup_route_mocks(export_mod, dataset_obj, fake_graph_engine)

    # Calling export_dataset with format="pydantic" and destination=None
    snapshot = await export_mod.export_dataset(
        dataset="pydantic_test_ds",
        format="pydantic",
        destination=None,
        user=types.SimpleNamespace(id=owner_id),
    )

    assert fake_graph_engine.get_graph_data.call_count == 1
    assert isinstance(snapshot, export_mod.GraphSnapshot)
    assert len(snapshot.nodes) == 1
    assert len(snapshot.edges) == 1
    # Ensure no file was saved to destination
    assert snapshot.saved_destinations == []


def test_import_guard_denies_unstubbed_cognee_and_network():
    """Verify that intentional unstubbed Cognee imports and network calls fail loudly."""
    with pytest.raises(ImportError, match="forbidden during offline tests"):
        importlib.import_module("cognee.some_unstubbed_module")

    with pytest.raises(PermissionError, match="Network connections are denied"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", 8080))
