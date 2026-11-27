"""Hermetic offline regression tests for FalkorDBAdapter.add_nodes(replace=...)
and Cognee 1.6.11 patch_adapter.py invariants.

Run with:
    python3 -m unittest patches/test_add_nodes_replace_offline.py -v
"""

from __future__ import annotations

import ast
import asyncio
from collections import defaultdict
from enum import Enum
import hashlib
import importlib
import inspect
import json
import os
import pathlib
import re
import runpy
import socket
import sys
import tempfile
from textwrap import dedent
import types
from typing import Any, Dict, List, Optional, Tuple, Union
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATCH_SCRIPT = ROOT / "patches/patch_adapter.py"
WHEEL = ROOT / "patches/cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl"
EXPECTED_WHEEL_SHA256 = "99324b2ea8373968053b2d33e82c10730e2d480205e51938b0f97bd222e6c62b"
ADAPTER_MODULE = "cognee_community_hybrid_adapter_falkor.falkor_adapter"


class _DenyAmbientImportsFinder:
    """Fail immediately if any test attempts to import cognee or falkordb."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None):
        if (
            fullname == "cognee"
            or fullname.startswith("cognee.")
            or fullname == "falkordb"
            or fullname.startswith("falkordb.")
        ):
            raise ImportError(f"Ambient import forbidden in hermetic offline test: {fullname}")
        return None


def _deny_network(*_args: Any, **_kwargs: Any):
    raise PermissionError("Network access forbidden in hermetic offline test")


def _wheel_adapter_bytes() -> bytes:
    with zipfile.ZipFile(WHEEL) as zf:
        return zf.read(ADAPTER_MODULE.replace(".", "/") + ".py")


def _run_patch_on(path: pathlib.Path) -> str:
    original_import = importlib.import_module

    def fake_import(name: str, package: str | None = None):
        if name == ADAPTER_MODULE:
            return types.SimpleNamespace(__file__=str(path))
        return original_import(name, package)

    with patch("importlib.import_module", fake_import):
        runpy.run_path(str(PATCH_SCRIPT), run_name="__main__")
    return path.read_text()


class FakeDataPoint:
    """Minimal pure-stdlib stand-in matching Cognee DataPoint's adapter surface."""

    def __init__(
        self,
        *,
        id: UUID | None = None,
        name: str = "",
        description: str = "",
        node_type: str = "Entity",
        belongs_to_set: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        source_pipeline: str | None = None,
        source_task: str | None = None,
        source_user: str | None = None,
        feedback_weight: float = 0.5,
        ontology_uri: str | None = None,
    ) -> None:
        self.id = id or uuid4()
        self.name = name
        self.description = description
        self.type = node_type
        self.belongs_to_set = belongs_to_set
        self.metadata = (
            dict(metadata) if metadata is not None else {"index_fields": ["name"]}
        )
        self.source_pipeline = source_pipeline
        self.source_task = source_task
        self.source_user = source_user
        self.feedback_weight = feedback_weight
        self.ontology_uri = ontology_uri

    @classmethod
    def get_embeddable_property_names(cls, data_point: "FakeDataPoint") -> list[str]:
        return list((data_point.metadata or {}).get("index_fields") or [])

    def model_dump(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "type": self.type,
            "belongs_to_set": self.belongs_to_set,
            "metadata": dict(self.metadata),
            "source_pipeline": self.source_pipeline,
            "source_task": self.source_task,
            "source_user": self.source_user,
            "feedback_weight": self.feedback_weight,
            "ontology_uri": self.ontology_uri,
        }


class _RawResult:
    def __init__(self, rows: list[Any]) -> None:
        self.result_set = rows


class FakeFalkorGraph:
    """Hermetic in-memory FalkorDB graph boundary enforcing primitive storage rules."""

    _MERGE_NODE_RE = re.compile(
        r"^MERGE \(node:(?P<label>[A-Za-z_][A-Za-z0-9_]*) \{id: \$node_id\}\)\s+"
        r"SET node \+= \$properties, node\.updated_at = timestamp\(\)"
        r"(?P<vectors>(?:,\s*node\.[A-Za-z_][A-Za-z0-9_]* = vecf32\(\[[^\]]*\]\))*)\s*$"
    )
    _VECTOR_SET_RE = re.compile(
        r",\s*node\.(?P<key>[A-Za-z_][A-Za-z0-9_]*) = vecf32\((?P<vec>\[[^\]]*\])\)"
    )

    def __init__(self) -> None:
        self.nodes: dict[int, dict[str, Any]] = {}
        self.edges: dict[int, dict[str, Any]] = {}
        self._next_node_id = 1
        self._next_edge_id = 100
        self._clock = 1_700_000_000_000
        self.write_queries: list[tuple[str, dict[str, Any]]] = []
        self.ro_queries: list[tuple[str, dict[str, Any], int | None]] = []

    @staticmethod
    def _assert_falkor_storable(key: str, value: Any) -> None:
        if isinstance(value, (bool, int, float, str)):
            return
        if isinstance(value, list) and all(
            item is not None and isinstance(item, (bool, int, float, str)) for item in value
        ):
            return
        raise ValueError(f"FalkorDB rejects non-primitive property {key}={value!r}")

    def find_by_external_id(self, ext_id: str) -> tuple[int, dict[str, Any]] | None:
        matches = [
            (nid, rec)
            for nid, rec in self.nodes.items()
            if rec["props"].get("id") == ext_id
        ]
        if not matches:
            return None
        if len(matches) > 1:
            raise AssertionError(f"Duplicate graph nodes created for id={ext_id}: {matches}")
        return matches[0]

    def add_incident_edge(
        self, source_nid: int, target_nid: int, rel_type: str, props: dict[str, Any]
    ) -> int:
        eid = self._next_edge_id
        self._next_edge_id += 1
        self.edges[eid] = {
            "source": source_nid,
            "target": target_nid,
            "type": rel_type,
            "props": dict(props),
        }
        return eid

    def query(self, cypher: str, params: dict[str, Any] | None = None) -> _RawResult:
        bound = dict(params or {})
        self.write_queries.append((cypher, bound))

        m = self._MERGE_NODE_RE.match(cypher.strip())
        if m:
            label = m.group("label")
            node_id = bound["node_id"]
            incoming_props = bound["properties"]
            for k, v in incoming_props.items():
                self._assert_falkor_storable(k, v)

            existing = next(
                (
                    (nid, rec)
                    for nid, rec in self.nodes.items()
                    if rec["label"] == label and rec["props"].get("id") == node_id
                ),
                None,
            )
            if existing is None:
                nid = self._next_node_id
                self._next_node_id += 1
                rec = {"label": label, "props": {}}
                self.nodes[nid] = rec
            else:
                nid, rec = existing

            # Cypher ``SET node += $properties`` updates keys in $properties in place
            # and preserves keys absent from $properties (as well as incident edges).
            rec["props"].update(incoming_props)
            self._clock += 1
            rec["props"]["updated_at"] = self._clock

            for vm in self._VECTOR_SET_RE.finditer(m.group("vectors") or ""):
                vec_key = vm.group("key")
                vec_vals = json.loads(vm.group("vec"))
                rec["props"][vec_key] = ("vecf32", vec_vals)

            return _RawResult([])

        if "MATCH (n)" in cypher and "RETURN n.id AS id, properties(n) AS properties" in cypher:
            rows = []
            for rec in self.nodes.values():
                props = dict(rec["props"])
                keep = True
                for k, allowed in bound.items():
                    if k.startswith("values_0_"):
                        attr = k[len("values_0_") :]
                        if props.get(attr) not in allowed:
                            keep = False
                            break
                if keep:
                    rows.append((props.get("id"), props))
            return _RawResult(rows)

        raise AssertionError(f"Unexpected Cypher query at fake boundary: {cypher!r}")

    def ro_query(
        self, cypher: str, params: dict[str, Any] | None = None, timeout: int | None = None
    ) -> _RawResult:
        bound = dict(params or {})
        self.ro_queries.append((cypher, bound, timeout))
        if "WHERE ID(n) > $low" in cypher:
            low = bound["low"]
            limit = bound["node_batch"]
            rows = [
                (nid, dict(rec["props"]))
                for nid, rec in sorted(self.nodes.items())
                if nid > low
            ][:limit]
            return _RawResult(rows)
        if "WHERE ID(n) = $source_id AND ID(r) > $edge_water" in cypher:
            src_nid = bound["source_id"]
            water = bound["edge_water"]
            limit = bound["edge_batch"]
            rows = []
            for eid, erec in sorted(self.edges.items()):
                if erec["source"] == src_nid and eid > water:
                    s_id = self.nodes[erec["source"]]["props"].get("id")
                    t_id = self.nodes[erec["target"]]["props"].get("id")
                    rows.append(
                        (
                            eid,
                            erec["source"],
                            erec["target"],
                            erec["type"],
                            dict(erec["props"]),
                            s_id,
                            t_id,
                        )
                    )
            return _RawResult(rows[:limit])
        raise AssertionError(f"Unexpected RO Cypher query at fake boundary: {cypher!r}")


class FakeDriver:
    def __init__(self, graph: FakeFalkorGraph) -> None:
        self._graph = graph
        self.selected_graphs: list[str] = []

    def select_graph(self, name: str) -> FakeFalkorGraph:
        self.selected_graphs.append(name)
        return self._graph


class FakeEmbeddingEngine:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed_text(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(t)), float(sum(ord(c) for c in t) % 97)] for t in texts]


def _compile_adapter_methods(source: str, method_names: set[str]) -> type:
    tree = ast.parse(source)
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "FalkorDBAdapter"
    )
    selected: list[ast.stmt] = [
        n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in method_names
    ]
    found = {
        n.name for n in selected if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    missing = method_names - found
    if missing:
        raise AssertionError(f"Missing methods in FalkorDBAdapter: {missing}")

    cls_def: ast.stmt = ast.ClassDef(
        name="FalkorDBAdapter",
        bases=[],
        keywords=[],
        body=selected,
        decorator_list=[],
    )
    mod_node = ast.Module(
        body=[cls_def],
        type_ignores=[],
    )
    ns: dict[str, Any] = {
        "Any": Any,
        "Dict": Dict,
        "EdgeData": tuple,
        "Enum": Enum,
        "List": List,
        "Node": tuple,
        "NodeData": dict,
        "Optional": Optional,
        "Tuple": Tuple,
        "UUID": UUID,
        "Union": Union,
        "DataPoint": FakeDataPoint,
        "asyncio": asyncio,
        "defaultdict": defaultdict,
        "dedent": dedent,
        "json": json,
        "os": os,
    }
    exec(compile(ast.fix_missing_locations(mod_node), "<patched_falkor_wheel>", "exec"), ns)
    ns["FalkorDBAdapter"] = ns["FalkorDBAdapter"]
    return ns["FalkorDBAdapter"]


class FalkorAddNodesReplaceOfflineTests(unittest.IsolatedAsyncioTestCase):
    REQUIRED_METHODS = {
        "_coerce_stored_value",
        "_coerce_param_value",
        "_sanitize_cypher_params",
        "query",
        "embed_data",
        "sanitize_relationship_name",
        "add_node",
        "add_nodes",
        "_deserialize_node_properties",
        "_ro_query",
        "stream_graph_data",
        "_filtered_graph_unfiltered",
        "get_filtered_graph_data",
    }

    def setUp(self) -> None:
        self._saved_meta_path = list(sys.meta_path)
        self._saved_modules = {
            k: v
            for k, v in sys.modules.items()
            if k == "cognee"
            or k.startswith("cognee.")
            or k == "falkordb"
            or k.startswith("falkordb.")
        }
        for k in list(self._saved_modules):
            sys.modules.pop(k, None)
        self._finder = _DenyAmbientImportsFinder()
        sys.meta_path.insert(0, self._finder)

        self._connect_patch = patch.object(socket.socket, "connect", _deny_network)
        self._create_conn_patch = patch.object(socket, "create_connection", _deny_network)
        self._connect_patch.start()
        self._create_conn_patch.start()

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_hermetic_guards)

        self.adapter_file = pathlib.Path(self.tmp.name) / "falkor_adapter.py"
        self.raw_bytes = _wheel_adapter_bytes()
        self.adapter_file.write_bytes(self.raw_bytes)
        self.patched_text = _run_patch_on(self.adapter_file)

        adapter_cls = _compile_adapter_methods(self.patched_text, self.REQUIRED_METHODS)
        self.graph = FakeFalkorGraph()
        self.driver = FakeDriver(self.graph)
        self.embedder = FakeEmbeddingEngine()

        self.adapter = adapter_cls()
        self.adapter.driver = self.driver
        self.adapter.graph_name = "test_graph"
        self.adapter.embedding_engine = self.embedder

    def _cleanup_hermetic_guards(self) -> None:
        self.tmp.cleanup()
        self._create_conn_patch.stop()
        self._connect_patch.stop()
        if self._finder in sys.meta_path:
            sys.meta_path.remove(self._finder)
        sys.meta_path[:] = self._saved_meta_path
        sys.modules.update(self._saved_modules)

    def test_hermetic_guards_reject_cognee_imports_and_network(self) -> None:
        with self.assertRaises(ImportError):
            importlib.import_module("cognee")
        with self.assertRaises(ImportError):
            importlib.import_module("falkordb")
        with self.assertRaises(PermissionError):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.connect(("127.0.0.1", 6379))
            finally:
                s.close()

    def test_pinned_wheel_hash_and_patch_repeatability(self) -> None:
        actual_sha = hashlib.sha256(WHEEL.read_bytes()).hexdigest()
        self.assertEqual(actual_sha, EXPECTED_WHEEL_SHA256)
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn(EXPECTED_WHEEL_SHA256, dockerfile)

        second_pass = _run_patch_on(self.adapter_file)
        self.assertEqual(self.patched_text, second_pass)
        self.assertEqual(self.adapter_file.read_bytes(), second_pass.encode())
        # Full patched file must compile cleanly with zero syntax issues.
        compile(ast.parse(self.patched_text), "falkor_adapter.py", "exec")

    async def test_unpatched_wheel_rejects_replace_and_patched_matches_1_6_11_interface(
        self,
    ) -> None:
        unpatched_cls = _compile_adapter_methods(
            self.raw_bytes.decode(), {"add_nodes", "add_node", "sanitize_relationship_name"}
        )
        unpatched = unpatched_cls()
        with self.assertRaisesRegex(TypeError, "unexpected keyword argument 'replace'"):
            await unpatched.add_nodes([], replace=True)

        # Compare patched signature directly against 1.6.11 GraphDBInterface AST (no import).
        iface_tree = ast.parse(
            (ROOT / "cognee/infrastructure/databases/graph/graph_db_interface.py").read_text()
        )
        iface_cls = next(
            n for n in iface_tree.body if isinstance(n, ast.ClassDef) and n.name == "GraphDBInterface"
        )
        iface_add_nodes = next(
            n
            for n in iface_cls.body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "add_nodes"
        )
        self.assertEqual([a.arg for a in iface_add_nodes.args.args], [
            "self",
            "nodes",
            "source_ref_key",
            "pipeline_run_id",
        ])
        self.assertEqual([a.arg for a in iface_add_nodes.args.kwonlyargs], ["replace"])

        sig = inspect.signature(self.adapter.add_nodes)
        self.assertEqual(
            list(sig.parameters),
            ["nodes", "source_ref_key", "pipeline_run_id", "replace"],
        )
        self.assertEqual(sig.parameters["replace"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(sig.parameters["replace"].default, False)

        # Positional 4th argument must fail because replace is keyword-only.
        with self.assertRaises(TypeError):
            await self.adapter.add_nodes([], None, None, True)

    async def test_datapoint_replace_overwrites_retained_values_and_preserves_identity_edges_and_unrelated_props(
        self,
    ) -> None:
        node_uuid = uuid4()
        other_uuid = uuid4()

        first = FakeDataPoint(
            id=node_uuid,
            name="paris",
            description="A city.",
            belongs_to_set=["dataset_a"],
            source_pipeline="cognify",
            source_task="extract",
            feedback_weight=0.75,
        )
        other = FakeDataPoint(
            id=other_uuid,
            name="france",
            description="A country.",
        )
        await self.adapter.add_nodes([first, other])

        found_first = self.graph.find_by_external_id(str(node_uuid))
        found_other = self.graph.find_by_external_id(str(other_uuid))
        assert found_first is not None and found_other is not None
        paris_nid, paris_rec = found_first
        france_nid, _ = found_other

        # Simulate an unrelated property already stored on the node and an incident edge.
        paris_rec["props"]["retained_custom_prop"] = "must_survive"
        initial_updated_at = paris_rec["props"]["updated_at"]
        edge_id = self.graph.add_incident_edge(
            paris_nid, france_nid, "located_in", {"source_node_id": str(node_uuid), "target_node_id": str(other_uuid)}
        )

        # Rewrite via consolidate_entities / add_data_points(replace_nodes=True) contract.
        rewritten = FakeDataPoint(
            id=node_uuid,
            name="paris",
            description="The capital and largest city of France.",
            belongs_to_set=["dataset_a", "dataset_b"],
            source_pipeline="memify",
            source_task="consolidate",
            feedback_weight=0.75,
        )
        await self.adapter.add_nodes(
            [rewritten],
            source_ref_key="source_ref:v1:ds:doc",
            pipeline_run_id="run-123",
            replace=True,
        )

        after = self.graph.find_by_external_id(str(node_uuid))
        assert after is not None
        after_nid, after_rec = after
        self.assertEqual(after_nid, paris_nid, "Graph node internal identity must be preserved")
        self.assertEqual(len(self.graph.nodes), 2, "Must not create duplicate nodes")
        self.assertIn(edge_id, self.graph.edges, "Incident edge must be preserved")
        self.assertEqual(
            after_rec["props"]["description"],
            "The capital and largest city of France.",
        )
        self.assertEqual(after_rec["props"]["belongs_to_set"], ["dataset_a", "dataset_b"])
        self.assertEqual(after_rec["props"]["source_pipeline"], "memify")
        self.assertEqual(after_rec["props"]["source_task"], "consolidate")
        self.assertEqual(
            after_rec["props"]["retained_custom_prop"],
            "must_survive",
            "Unrelated existing properties must not be wiped",
        )
        self.assertEqual(after_rec["props"]["name_vector"][0], "vecf32")
        self.assertGreater(after_rec["props"]["updated_at"], initial_updated_at)

        # Also verify overwriting with an empty string "" (falsy but non-None) overwrites,
        # and duplicate ids within a single replace=True batch collapse to the later write.
        cleared = FakeDataPoint(
            id=node_uuid,
            name="paris",
            description="",
            belongs_to_set=[],
        )
        final_in_batch = FakeDataPoint(
            id=node_uuid,
            name="paris",
            description="Final batch description.",
            belongs_to_set=["dataset_final"],
        )
        await self.adapter.add_nodes([cleared, final_in_batch], replace=True)
        self.assertEqual(after_rec["props"]["description"], "Final batch description.")
        self.assertEqual(after_rec["props"]["belongs_to_set"], ["dataset_final"])
        self.assertEqual(after_rec["props"]["retained_custom_prop"], "must_survive")

        await self.adapter.add_nodes([cleared], replace=True)
        self.assertEqual(after_rec["props"]["description"], "")
        self.assertEqual(after_rec["props"]["belongs_to_set"], [])
        self.assertEqual(after_rec["props"]["retained_custom_prop"], "must_survive")

    async def test_tuple_nodes_and_empty_batch_with_replace_true(self) -> None:
        self.graph.write_queries.clear()
        self.embedder.calls.clear()
        await self.adapter.add_nodes([], replace=True)
        self.assertEqual(self.graph.write_queries, [])
        self.assertEqual(self.embedder.calls, [])

        await self.adapter.add_nodes(
            [("tuple-1", {"type": "Entity", "name": "nyc", "description": "Old", "keep": "yes"})]
        )
        found = self.graph.find_by_external_id("tuple-1")
        assert found is not None
        nid_before, rec = found
        self.graph.add_incident_edge(nid_before, nid_before, "self_ref", {})

        await self.adapter.add_nodes(
            [("tuple-1", {"type": "Entity", "name": "nyc", "description": "Merged description", "rank": 0, "active": False})],
            replace=True,
        )
        found_after = self.graph.find_by_external_id("tuple-1")
        assert found_after is not None
        nid_after, rec_after = found_after
        self.assertEqual(nid_after, nid_before)
        self.assertEqual(rec_after["props"]["description"], "Merged description")
        self.assertEqual(rec_after["props"]["rank"], 0)
        self.assertIs(rec_after["props"]["active"], False)
        self.assertEqual(rec_after["props"]["keep"], "yes")
        self.assertEqual(len(self.graph.edges), 1)

        # Single-node add_node(DataPoint) delegation remains intact.
        dp = FakeDataPoint(name="berlin", description="Capital of Germany.")
        await self.adapter.add_node(dp)
        berlin = self.graph.find_by_external_id(str(dp.id))
        self.assertIsNotNone(berlin)

    async def test_bounded_cogx_streaming_and_node_only_filtered_reads_preserved(self) -> None:
        u1, u2 = uuid4(), uuid4()
        await self.adapter.add_nodes(
            [
                FakeDataPoint(id=u1, name="alice", description="v1"),
                FakeDataPoint(id=u2, name="bob", description="peer"),
            ]
        )
        n1 = self.graph.find_by_external_id(str(u1))
        n2 = self.graph.find_by_external_id(str(u2))
        assert n1 is not None and n2 is not None
        self.graph.add_incident_edge(n1[0], n2[0], "knows", {"weight": 1})

        # Update alice via replace=True and verify bounded stream_graph_data reflects it.
        await self.adapter.add_nodes(
            [FakeDataPoint(id=u1, name="alice", description="v2_consolidated")],
            replace=True,
        )
        writes_before_stream = len(self.graph.write_queries)

        streamed_nodes: list[tuple[str, dict[str, Any]]] = []
        streamed_edges: list[tuple[str, str, str, dict[str, Any]]] = []
        async for n_batch, e_batch in self.adapter.stream_graph_data(batch_size=1):
            streamed_nodes.extend(n_batch)
            streamed_edges.extend(e_batch)

        self.assertEqual(
            len(self.graph.write_queries),
            writes_before_stream,
            "stream_graph_data must use ro_query only, never write-locking query()",
        )
        self.assertGreaterEqual(len(self.graph.ro_queries), 3)
        self.assertTrue(all(timeout == 55_000 for _, _, timeout in self.graph.ro_queries))
        by_id = dict(streamed_nodes)
        self.assertEqual(by_id[str(u1)]["description"], "v2_consolidated")
        self.assertIsInstance(by_id[str(u1)]["metadata"], dict)
        self.assertEqual(len(streamed_edges), 1)
        self.assertEqual(streamed_edges[0][:3], (str(u1), str(u2), "knows"))

        # Verify node-only filtered read never queries edges.
        writes_before_filter = len(self.graph.write_queries)
        filtered_nodes, filtered_edges = await self.adapter.get_filtered_graph_data(
            [{"type": ["Entity"]}], include_edges=False
        )
        self.assertEqual(filtered_edges, [])
        self.assertEqual(len(filtered_nodes), 2)
        self.assertEqual(len(self.graph.write_queries) - writes_before_filter, 1)
        self.assertNotIn("-[r]->", self.graph.write_queries[-1][0])

    def test_patch_upgrades_legacy_signatures_and_fails_closed_on_unsafe_mutations(self) -> None:
        raw_text = self.raw_bytes.decode()

        # 1. Pre-1.6.11 patched signature upgrades cleanly and idempotently.
        legacy_patched = raw_text.replace(
            "    async def add_nodes(\n"
            "        self,\n"
            "        nodes: list[Node] | list[DataPoint],\n"
            "        source_ref_key: str | None = None,\n"
            "        pipeline_run_id: str | None = None,\n"
            "    ) -> None:",
            "    async def add_nodes(\n"
            "        self,\n"
            "        nodes: list[Node] | list[DataPoint],\n"
            "        source_ref_key=None,\n"
            "        pipeline_run_id: Optional[str] = None,\n"
            "    ) -> None:",
            1,
        )
        p_legacy = pathlib.Path(self.tmp.name) / "legacy_adapter.py"
        p_legacy.write_text(legacy_patched)
        upgraded = _run_patch_on(p_legacy)
        self.assertEqual(upgraded, _run_patch_on(p_legacy))
        self.assertIn("replace: bool = False", upgraded)

        # 2. Unknown add_nodes signature fails closed.
        bad_sig = raw_text.replace(
            "    async def add_nodes(\n"
            "        self,\n"
            "        nodes: list[Node] | list[DataPoint],\n"
            "        source_ref_key: str | None = None,\n"
            "        pipeline_run_id: str | None = None,\n"
            "    ) -> None:",
            "    async def add_nodes(self, items) -> None:",
            1,
        )
        p_bad_sig = pathlib.Path(self.tmp.name) / "bad_sig.py"
        p_bad_sig.write_text(bad_sig)
        with self.assertRaisesRegex(RuntimeError, "Unexpected add_nodes signature"):
            _run_patch_on(p_bad_sig)

        def _mutate_in_add_node(old_frag: str, new_frag: str) -> str:
            idx = raw_text.index("    async def add_node(")
            tail = raw_text[idx:]
            self.assertIn(old_frag, tail)
            return raw_text[:idx] + tail.replace(old_frag, new_frag, 1)

        # 3. Mutated add_node with ON CREATE SET (retaining old props on match) fails closed.
        bad_on_create = _mutate_in_add_node(
            "SET node += $properties, node.updated_at = timestamp()",
            "ON CREATE SET node += $properties, node.updated_at = timestamp()",
        )
        p_on_create = pathlib.Path(self.tmp.name) / "bad_on_create.py"
        p_on_create.write_text(bad_on_create)
        with self.assertRaisesRegex(RuntimeError, "unconditional in-place property overwrite"):
            _run_patch_on(p_on_create)

        # 4. Mutated add_node with whole-property overwrite ``SET node = $properties`` fails closed.
        bad_whole_wipe = _mutate_in_add_node(
            "SET node += $properties, node.updated_at = timestamp()",
            "SET node = $properties, node.updated_at = timestamp()",
        )
        p_whole_wipe = pathlib.Path(self.tmp.name) / "bad_whole_wipe.py"
        p_whole_wipe.write_text(bad_whole_wipe)
        with self.assertRaisesRegex(RuntimeError, "unconditional in-place property overwrite"):
            _run_patch_on(p_whole_wipe)

        # 5. Mutated add_node with DETACH DELETE fails closed.
        bad_detach = _mutate_in_add_node(
            "MERGE (node:{node_label} {{id: $node_id}})",
            "MATCH (node:{node_label} {{id: $node_id}}) DETACH DELETE node\n            MERGE (node:{node_label} {{id: $node_id}})",
        )
        p_detach = pathlib.Path(self.tmp.name) / "bad_detach.py"
        p_detach.write_text(bad_detach)
        with self.assertRaisesRegex(RuntimeError, "unconditional in-place property overwrite"):
            _run_patch_on(p_detach)

    def test_1_6_11_callers_match_patched_add_nodes_contract(self) -> None:
        # Verify consolidate_entities.py passes replace=True to add_nodes via AST.
        ce_tree = ast.parse((ROOT / "cognee/tasks/memify/consolidate_entities.py").read_text())
        replace_calls = [
            node
            for node in ast.walk(ce_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_nodes"
            and any(kw.arg == "replace" for kw in node.keywords)
        ]
        self.assertEqual(len(replace_calls), 1)
        sig = inspect.signature(self.adapter.add_nodes)
        sig.bind([], replace=True)
        sig.bind([], source_ref_key="k", pipeline_run_id="r", replace=True)


if __name__ == "__main__":
    unittest.main()
