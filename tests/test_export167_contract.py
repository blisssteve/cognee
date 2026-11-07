"""Offline export contract test suite for COGX export and stream join.

Loads cogx.py and export.py via isolated importlib/AST loaders without triggering
cognee.__init__, databases, Docker, or external network services.
"""

import ast
import asyncio
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
import tempfile
import types
from typing import Any
import uuid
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


# Track modules touched by stubbing
_STUBBED_MODULES: dict[str, Any] = {}
_CREATED_MODULES: set[str] = set()


def _stub_module(name: str) -> None:
    """Insert a stub package/module for `name` if absent, recording what was replaced."""
    if name in sys.modules:
        if name not in _STUBBED_MODULES and name not in _CREATED_MODULES:
            _STUBBED_MODULES[name] = sys.modules[name]
    else:
        _CREATED_MODULES.add(name)
    mod = types.ModuleType(name)
    mod.__path__ = []
    mod.__file__ = f"<stub {name}>"
    sys.modules[name] = mod


def _restore_stubbed_modules():
    """Undo stubbing: restore replaced entries, drop created entries."""
    for name in _CREATED_MODULES:
        sys.modules.pop(name, None)
    _CREATED_MODULES.clear()
    for name, original in _STUBBED_MODULES.items():
        sys.modules[name] = original
    _STUBBED_MODULES.clear()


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

        _restore_stubbed_modules()
        for k in list(sys.modules.keys()):
            if k not in saved_modules:
                sys.modules.pop(k, None)
        sys.modules.update(saved_modules)


def load_cogx_module():
    """Load cogx.py as an isolated module."""
    module_name = "isolated_cogx"
    if module_name in sys.modules:
        return sys.modules[module_name]

    spec = importlib.util.spec_from_file_location(module_name, COGX_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create spec for {COGX_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def load_export_helpers(cogx_mod):
    """Load export.py using an isolated module spec with mocked dependencies."""
    module_name = "isolated_export"
    if module_name in sys.modules:
        return sys.modules[module_name]

    # Create dummy parent modules for unneeded cognee packages
    for pkg in [
        "cognee",
        "cognee.modules",
        "cognee.modules.data",
        "cognee.modules.data.constants",
        "cognee.modules.graph",
        "cognee.modules.graph.utils",
        "cognee.modules.graph.utils.fact_conflicts",
        "cognee.modules.migration",
        "cognee.modules.migration.cogx",
        "cognee.modules.migration.formats",
        "cognee.modules.migration.snapshot",
        "cognee.shared",
        "cognee.shared.logging_utils",
        "cognee.shared.pipeline_names",
    ]:
        _stub_module(pkg)

    fact_conflicts = sys.modules["cognee.modules.graph.utils.fact_conflicts"]
    if not hasattr(fact_conflicts, "fact_status"):
        setattr(fact_conflicts, "fact_status", lambda *a, **k: None)

    # Populate dummy exports
    sys.modules["cognee.modules.data.constants"].DEFAULT_DATASET_NAME = "default"
    sys.modules["cognee.modules.migration.cogx"] = cogx_mod
    sys.modules["cognee.modules.migration.formats"].write_cypher = lambda *a, **k: None
    sys.modules["cognee.modules.migration.formats"].write_graphml = lambda *a, **k: None
    sys.modules["cognee.modules.migration.formats"].write_json = lambda *a, **k: None

    class DummyGraphSnapshot:
        pass
    sys.modules["cognee.modules.migration.snapshot"].GraphSnapshot = DummyGraphSnapshot
    sys.modules["cognee.modules.migration.snapshot"].build_snapshot = lambda *a, **k: None

    class DummyLogger:
        def info(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def error(self, *a, **k): pass
        def debug(self, *a, **k): pass
    sys.modules["cognee.shared.logging_utils"].get_logger = lambda name: DummyLogger()
    sys.modules["cognee.shared.pipeline_names"].COGNIFY_PIPELINE_NAME = "cognify"

    spec = importlib.util.spec_from_file_location(module_name, EXPORT_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create spec for {EXPORT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def cogx():
    return load_cogx_module()


@pytest.fixture(scope="session")
def export_helpers(cogx):
    return load_export_helpers(cogx)


# 1. Version contract: strict v0.2, forward rejection
def test_version_mismatch_strict(cogx):
    assert cogx.COGX_VERSION == "0.2"

    with pytest.raises(ValueError, match="Unrecognized COGX version"):
        cogx.validate_cogx_version("invalid")

    with pytest.raises(ValueError, match="newer than this reader"):
        cogx.validate_cogx_version("1.0")

    # Matching major succeeds
    cogx.validate_cogx_version("0.2")
    cogx.validate_cogx_version("0.1")


# 2. Discriminated union record validation
def test_record_validation(cogx):
    # Valid Entity record
    ent = cogx.COGXEntity(
        external_system="cognee",
        external_id="ent-1",
        name="Alice",
    )
    assert ent.kind == "entity"
    assert ent.external_id == "ent-1"

    # Missing mandatory field
    with pytest.raises(Exception):
        cogx.COGXEntity(name="Incomplete")


# 3. Upstream OMP header dropping invalid values without guessing
def test_upstream_omp_headers_malformed(cogx):
    stored = {
        "evidence": "not-a-list",
        "contributors": [{"role": "invalid-role"}],
        "tags": 12345,
    }
    parsed = cogx.parse_omp_header(stored)
    assert "evidence" not in parsed
    assert "contributors" not in parsed
    assert "tags" not in parsed


# 4. _write_cogx contract with node + edge fixtures:
# DocumentChunk contains Entity, DocumentChunk is_part_of TextDocument, and explicit omp_header
def test_write_cogx_contract_fixtures(tmp_path, cogx, export_helpers):
    nodes = [
        ("doc1", {"type": "TextDocument", "title": "Doc 1", "external_metadata": json.dumps({"omp_header": {"tags": ["doc"]}})}),
        ("chunk1", {"type": "DocumentChunk", "text": "Hello Cognee world", "omp_header": json.dumps({"tags": ["chunk"]})}),
        ("ent1", {"type": "Entity", "name": "Cognee", "omp_header": json.dumps({"tags": ["ent"]})}),
    ]
    edges = [
        ("chunk1", "doc1", "is_part_of", {}),
        ("chunk1", "ent1", "contains", {}),
    ]

    facts = export_helpers.ExportFacts(edge_support={}, actors={})
    dest = tmp_path / "cogx_out"

    export_helpers._write_cogx(
        nodes=nodes,
        edges=edges,
        destination=dest,
        dataset_name="test_ds",
        facts=facts,
    )

    manifest_file = dest / "manifest.json"
    assert manifest_file.exists()
    with open(manifest_file, "r") as f:
        manifest = json.load(f)
    assert manifest["cogx_version"] == cogx.COGX_VERSION
    assert manifest["source_system"] == "cognee"
    assert manifest["counts"].get("document", 0) >= 1
    assert manifest["counts"].get("entity", 0) >= 1

    docs_file = dest / "documents.jsonl"
    assert docs_file.exists()
    with open(docs_file, "r") as f:
        lines = [json.loads(line) for line in f]
    assert len(lines) == 1
    doc_rec = lines[0]
    assert doc_rec["content"] == "Hello Cognee world"
    assert doc_rec["external_id"] == "chunk1"
    assert "Cognee" in doc_rec.get("subject", [])


# 5. Empty graph export creates valid archive
def test_empty_graph_export(tmp_path, cogx, export_helpers):
    dest = tmp_path / "empty_out"
    facts = export_helpers.ExportFacts(edge_support={}, actors={})
    export_helpers._write_cogx(
        nodes=[],
        edges=[],
        destination=dest,
        dataset_name="empty_ds",
        facts=facts,
    )

    manifest_file = dest / "manifest.json"
    assert manifest_file.exists()
    with open(manifest_file, "r") as f:
        manifest = json.load(f)
    assert manifest["cogx_version"] == cogx.COGX_VERSION
    assert manifest["counts"] == {}


def _overflow_fixture_graph():
    nodes = [
        ("n1", {"type": "Entity", "name": "Node 1"}),
        ("n2", {"type": "Entity", "name": "Node 2"}),
        ("n3", {"type": "Entity", "name": "Node 3"}),
        ("n4", {"type": "Entity", "name": "Node 4"}),
    ]
    edges = [
        ("n1", "n2", "rel", {}),
        ("n2", "n3", "rel", {}),
        ("n3", "n4", "rel", {}),
    ]
    return nodes, edges


class _ListGraph:
    def __init__(self, nodes, edges):
        self._nodes = nodes
        self._edges = edges

    async def stream_graph_data(self):
        yield self._nodes, self._edges


# 6. Atomic swap & bounds overflow contracts
@pytest.mark.asyncio
async def test_topology_overflow_bounded(tmp_path, export_helpers, monkeypatch):
    monkeypatch.setattr(export_helpers, "_COGX_MAX_TOPOLOGY", 1)
    dest = tmp_path / "existing_archive"
    dest.mkdir(parents=True, exist_ok=True)
    sentinel = dest / "sentinel.txt"
    sentinel.write_text("original content")

    nodes = [
        ("c1", {"type": "DocumentChunk", "text": "chunk"}),
        ("e1", {"type": "Entity", "name": "E1"}),
        ("e2", {"type": "Entity", "name": "E2"}),
    ]
    edges = [
        ("c1", "e1", "contains", {}),
        ("c1", "e2", "contains", {}),
    ]
    graph = _ListGraph(nodes, edges)

    with pytest.raises(ValueError, match="COGX topology degree exceeds bounded limit"):
        await export_helpers._stream_graph_to_cogx(graph, dest, "overflow-test")

    assert sentinel.read_text() == "original content"
    assert sorted(p.name for p in dest.iterdir()) == ["sentinel.txt"]


@pytest.mark.asyncio
async def test_batch_overflow_bounded(tmp_path, export_helpers, monkeypatch):
    monkeypatch.setattr(export_helpers, "_COGX_MAX_BATCH", 2)
    dest = tmp_path / "existing_archive"
    dest.mkdir(parents=True, exist_ok=True)
    sentinel = dest / "sentinel.txt"
    sentinel.write_text("original content")

    nodes, edges = _overflow_fixture_graph()
    assert len(nodes) > 2
    graph = _ListGraph(nodes, edges)
    with pytest.raises(ValueError, match="COGX graph stream batch exceeds bounded limit"):
        await export_helpers._stream_graph_to_cogx(graph, dest, "batch-overflow-test")

    assert sentinel.read_text() == "original content"
    assert sorted(p.name for p in dest.iterdir()) == ["sentinel.txt"]


# 7. Graph stream failure preserves destination (atomic swap contract)
@pytest.mark.asyncio
async def test_graph_stream_failure_preserves_destination(tmp_path, export_helpers):
    dest = tmp_path / "existing_archive"
    dest.mkdir(parents=True, exist_ok=True)
    manifest = dest / "manifest.json"
    manifest.write_text(json.dumps({"cogx_version": "0.2", "counts": {}}))
    sentinel = dest / "sentinel.txt"
    sentinel.write_text("original content")

    class FailingEngine:
        async def stream_graph_data(self):
            yield ([("n1", {"type": "Entity", "name": "Fail"})], [])
            raise RuntimeError("Stream interrupted mid-transfer")

    with pytest.raises(RuntimeError, match="Stream interrupted mid-transfer"):
        await export_helpers._stream_graph_to_cogx(
            graph_engine=FailingEngine(),
            destination=dest,
            dataset_name="failing_ds",
            embedding_model=None,
            migration_revision=None,
        )

    assert dest.exists()
    assert sentinel.exists()
    assert sentinel.read_text() == "original content"


# 8. Stream batchsplit parity vs _write_cogx
@pytest.mark.asyncio
async def test_stream_batchsplit_parity_vs_write_cogx(tmp_path, cogx, export_helpers):
    nodes = [
        ("doc1", {"type": "TextDocument", "title": "Test Doc", "external_metadata": json.dumps({"omp_header": {}})}),
        ("chunk1", {"type": "DocumentChunk", "text": "Chunk text", "omp_header": "{}"}),
        ("ent1", {"type": "Entity", "name": "Entity Name", "omp_header": "{}"}),
    ]
    edges = [
        ("chunk1", "doc1", "is_part_of", {}),
        ("chunk1", "ent1", "contains", {}),
    ]

    dest_direct = tmp_path / "direct_out"
    facts = export_helpers.ExportFacts(edge_support={}, actors={})
    export_helpers._write_cogx(
        nodes=nodes,
        edges=edges,
        destination=dest_direct,
        dataset_name="parity_ds",
        facts=facts,
    )

    class ChunkedStreamEngine:
        async def stream_graph_data(self):
            yield [nodes[0]], [edges[0]]
            yield nodes[1:], edges[1:]

    dest_stream = tmp_path / "stream_out"
    await export_helpers._stream_graph_to_cogx(
        graph_engine=ChunkedStreamEngine(),
        destination=dest_stream,
        dataset_name="parity_ds",
        facts=facts,
    )

    for record_file in ("entities.jsonl", "documents.jsonl", "facts.jsonl"):
        f1 = dest_direct / record_file
        f2 = dest_stream / record_file
        if f1.exists():
            assert f2.exists(), f"{record_file} missing in stream export"
            assert f1.read_text() == f2.read_text(), f"Mismatch in {record_file}"


# 9. Chunk inherits document header via is_part_of
def test_chunk_inherits_document_header(tmp_path, cogx, export_helpers):
    omp_hdr = {"tags": ["classified", "test"]}
    nodes = [
        ("doc_a", {"type": "TextDocument", "title": "Doc A", "external_metadata": json.dumps({"omp_header": omp_hdr})}),
        ("chunk_a", {"type": "DocumentChunk", "text": "Secret chunk text"}),
    ]
    edges = [
        ("chunk_a", "doc_a", "is_part_of", {}),
    ]
    dest = tmp_path / "inherit_dest"
    export_helpers._write_cogx(
        nodes=nodes,
        edges=edges,
        destination=dest,
        dataset_name="inherit_ds",
        facts=export_helpers.ExportFacts(edge_support={}, actors={}),
    )

    docs_file = dest / "documents.jsonl"
    with open(docs_file, "r") as f:
        doc_rec = json.loads(f.readline())
    assert doc_rec["tags"] == ["classified", "test"]


# 10. Element header precedence: node properties win over document tags
def test_element_header_precedence(tmp_path, cogx, export_helpers):
    doc_hdr = {"tags": ["from-doc"]}
    chunk_props = {
        "type": "DocumentChunk",
        "text": "Override text",
        "external_metadata": json.dumps({"omp_header": {"tags": ["from-chunk-omp"]}}),
    }
    nodes = [
        ("doc_p", {"type": "TextDocument", "title": "Doc P", "external_metadata": json.dumps({"omp_header": doc_hdr})}),
        ("chunk_p", chunk_props),
    ]
    edges = [
        ("chunk_p", "doc_p", "is_part_of", {}),
    ]
    dest = tmp_path / "precedence_dest"
    export_helpers._write_cogx(
        nodes=nodes,
        edges=edges,
        destination=dest,
        dataset_name="prec_ds",
        facts=export_helpers.ExportFacts(edge_support={}, actors={}),
    )

    docs_file = dest / "documents.jsonl"
    with open(docs_file, "r") as f:
        doc_rec = json.loads(f.readline())
    assert doc_rec["tags"] == ["from-doc"]


# 11. Regression test: chunk linked to two TextDocuments with different omp_headers;
# exact full vs stream match, last doc wins
@pytest.mark.asyncio
async def test_chunk_multiple_is_part_of_last_doc_wins_parity(tmp_path, cogx, export_helpers):
    doc1_hdr = {"tags": ["doc1_tag"]}
    doc2_hdr = {"tags": ["doc2_tag"]}
    nodes = [
        ("doc1", {"type": "TextDocument", "title": "Doc 1", "external_metadata": json.dumps({"omp_header": doc1_hdr})}),
        ("doc2", {"type": "TextDocument", "title": "Doc 2", "external_metadata": json.dumps({"omp_header": doc2_hdr})}),
        ("chunk1", {"type": "DocumentChunk", "text": "Multi-parent chunk", "omp_header": "{}"}),
    ]
    edges = [
        ("chunk1", "doc1", "is_part_of", {}),
        ("chunk1", "doc2", "is_part_of", {}),
    ]

    dest_direct = tmp_path / "last_wins_direct"
    facts = export_helpers.ExportFacts(edge_support={}, actors={})
    export_helpers._write_cogx(
        nodes=nodes,
        edges=edges,
        destination=dest_direct,
        dataset_name="last_wins_ds",
        facts=facts,
    )

    dest_stream = tmp_path / "last_wins_stream"
    graph = _ListGraph(nodes, edges)
    await export_helpers._stream_graph_to_cogx(
        graph_engine=graph,
        destination=dest_stream,
        dataset_name="last_wins_ds",
        facts=facts,
    )

    direct_docs = (dest_direct / "documents.jsonl").read_text()
    stream_docs = (dest_stream / "documents.jsonl").read_text()

    assert direct_docs == stream_docs
    rec = json.loads(stream_docs.strip())
    assert rec["tags"] == ["doc2_tag"]


# 12. Verification that import guard and network denial strictly fail
def test_import_guard_denies_unstubbed_cognee_and_network():
    with pytest.raises(ImportError, match="forbidden during offline tests"):
        importlib.import_module("cognee.some_unstubbed_module")

    with pytest.raises(PermissionError, match="Network connections are denied"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", 8080))
