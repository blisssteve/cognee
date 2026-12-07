"""Patch falkor_adapter.py for Cognee compatibility.

The community Falkor adapter version currently used by the Docker images needs
local compatibility fixes until they are upstreamed:

1. Resolve FalkorDB password from api_key / env vars when the vector factory
   passes VECTOR_DB_KEY as api_key.
2. Implement GraphDBInterface.get_neighborhood(), which newer Cognee versions
   require as an abstract method. Without this, FalkorDBAdapter cannot be
   instantiated even when used as a vector engine.
3. Make has_edges() robust to FalkorDB duplicate OPTIONAL MATCH rows. The stock
   adapter assumed query result rows line up 1:1 with input edges and can raise
   IndexError when historical duplicate relationships exist.
4. Add bounded get_id_filtered_graph_data() support so Cognee graph completion
   does not fall back to projecting an entire FalkorDB graph.
5. Widen add_nodes()/add_edges() signatures for Cognee provenance kwargs and
   Cognee >= 1.6.11 keyword-only ``replace: bool = False`` on ``add_nodes()``,
   guarded by a build-time check that ``add_nodes`` -> ``add_node`` still
   performs unconditional in-place ``MERGE ... SET node += $properties``.
6. Filter stock 0.4.0 get_neighborhood()'s edge query by ``edge_types``
   (stock 0.4.0 applies ``rel_filter`` only to the neighbor path query and
   returns unfiltered edges between discovered nodes).
7. Add bounded ``count_relations()`` and ``get_edges_between()`` overrides
   for Cognee >= 1.6.12 hub reads using FalkorDB-compatible OpenCypher (no
   Neo4j ``CALL { ... }`` subqueries).
"""

import importlib
import pathlib
import re

mod = importlib.import_module("cognee_community_hybrid_adapter_falkor.falkor_adapter")
path = pathlib.Path(mod.__file__)

text = path.read_text()
changed = False

# Cognee 1.6.6 resolution reads request nodes only. Keep the 0.4.0 filter
# predicates and default edge behavior, but never issue an edge query when
# include_edges=False, including the unfiltered/empty-values fallback.
_filtered_start = text.find("    async def get_filtered_graph_data(")
if _filtered_start < 0:
    raise RuntimeError("Falkor adapter is missing get_filtered_graph_data")
_filtered_end = text.find("\n    async def ", _filtered_start + 1)
if _filtered_end < 0:
    raise RuntimeError("Cannot locate end of get_filtered_graph_data")
_filtered = text[_filtered_start:_filtered_end]
_old_sig = "self, attribute_filters: list[dict[str, list[str | int]]]\n    )"
_new_sig = "self, attribute_filters: list[dict[str, list[str | int]]], *, include_edges: bool = True\n    )"
if _old_sig in _filtered:
    _filtered = _filtered.replace(_old_sig, _new_sig, 1)
    _fallback = "return await self.get_graph_data()"
    if _filtered.count(_fallback) != 2:
        raise RuntimeError("Unexpected filtered graph fallback shape")
    _filtered = _filtered.replace(_fallback, "return await self._filtered_graph_unfiltered(include_edges)")
    _old_gather = """        result_nodes, result_edges = await asyncio.gather(
            self.query(query_nodes, params),
            self.query(query_edges, params),
        )"""
    _new_gather = """        if include_edges:
            result_nodes, result_edges = await asyncio.gather(
                self.query(query_nodes, params),
                self.query(query_edges, params),
            )
        else:
            result_nodes = await self.query(query_nodes, params)
            result_edges = None"""
    if _old_gather not in _filtered:
        raise RuntimeError("Unexpected filtered graph query shape")
    _filtered = _filtered.replace(_old_gather, _new_gather, 1)
    _filtered = _filtered.replace("for record in result_edges.result_set or []:", "for record in (result_edges.result_set or []) if result_edges is not None else []:", 1)
    _helper = '''    async def _filtered_graph_unfiltered(self, include_edges: bool):
        if include_edges:
            return await self.get_graph_data()
        result = await self.query(
            "MATCH (n) RETURN n.id AS id, properties(n) AS properties", {}
        )
        return [(str(row[0]), row[1] if isinstance(row[1], dict) else {})
                for row in result.result_set or []], []

'''
    if "    async def _filtered_graph_unfiltered(" in text:
        raise RuntimeError("Unexpected existing unfiltered helper")
    text = text[:_filtered_start] + _helper + _filtered + text[_filtered_end:]
    changed = True
elif _new_sig not in _filtered or "self._filtered_graph_unfiltered(include_edges)" not in _filtered:
    raise RuntimeError("Unexpected get_filtered_graph_data implementation")

# Add 'import os' if not already present.
if "import os" not in text:
    text = text.replace("import asyncio", "import asyncio\nimport os", 1)
    changed = True

old_init = """\
        self.driver = FalkorDB(
            host=url if url else graph_database_url,
            port=graph_database_port if graph_database_port else 6379,
            username=graph_database_username,
            password=graph_database_password,
        )"""

new_init = """\
        host = url or graph_database_url or os.environ.get("GRAPH_DATABASE_URL", "localhost")
        port = graph_database_port or int(os.environ.get("GRAPH_DATABASE_PORT", "6379"))
        username = graph_database_username or os.environ.get("GRAPH_DATABASE_USERNAME") or None
        password = (
            graph_database_password
            or api_key
            or os.environ.get("GRAPH_DATABASE_PASSWORD")
            or None
        )
        self.driver = FalkorDB(host=host, port=port, username=username, password=password)"""

if old_init in text:
    text = text.replace(old_init, new_init)
    changed = True
elif "or api_key" not in text:
    raise RuntimeError("Could not find FalkorDBAdapter __init__ patch target in " + str(path))

neighborhood_method = '''\
    async def get_neighborhood(
        self,
        node_ids: list[str],
        depth: int = 1,
        edge_types: Optional[list[str]] = None,
    ) -> tuple[list[tuple[str, dict]], list[tuple[str, str, str, dict]]]:
        """Get the k-hop neighborhood subgraph around seed nodes.

        Returns nodes and edges in the same shape as get_graph_data().
        """
        if not node_ids:
            return [], []

        depth = max(0, int(depth))
        if depth == 0:
            result = await self.query(
                """
                MATCH (n)
                WHERE n.id IN $node_ids
                RETURN n.id AS id, properties(n) AS properties
                """,
                {"node_ids": node_ids},
            )
            nodes = [(record[0], record[1]) for record in result.result_set]
            return nodes, []

        if edge_types:
            edge_filter = "WHERE ALL(rel IN relationships(path) WHERE TYPE(rel) IN $edge_types)"
            params = {"node_ids": node_ids, "edge_types": edge_types}
        else:
            edge_filter = ""
            params = {"node_ids": node_ids}

        node_query = f"""
        MATCH path = (seed)-[*0..{depth}]-(neighbor)
        WHERE seed.id IN $node_ids
        {edge_filter}
        RETURN DISTINCT neighbor.id AS id, properties(neighbor) AS properties
        """
        node_result = await self.query(node_query, params)
        nodes = [(record[0], record[1]) for record in node_result.result_set]
        subgraph_node_ids = [node_id for node_id, _ in nodes]

        if not subgraph_node_ids:
            return [], []

        edge_params = {"node_ids": subgraph_node_ids}
        edge_type_filter = ""
        if edge_types:
            edge_type_filter = "AND TYPE(r) IN $edge_types"
            edge_params["edge_types"] = edge_types

        edge_query = f"""
        MATCH (n)-[r]->(m)
        WHERE n.id IN $node_ids AND m.id IN $node_ids
        {edge_type_filter}
        RETURN n.id AS source, m.id AS target, TYPE(r) AS type, properties(r) AS properties
        """
        edge_result = await self.query(edge_query, edge_params)
        edges = [
            (record[0], record[1], record[2], record[3])
            for record in edge_result.result_set
        ]

        return nodes, edges

'''

if "async def get_neighborhood(" not in text:
    marker = "    async def delete_data_points("
    if marker not in text:
        raise RuntimeError("Could not find insertion point for get_neighborhood in " + str(path))
    text = text.replace(marker, neighborhood_method + marker, 1)
    changed = True
else:
    # Stock Falkor 0.4.0 implements get_neighborhood(), but applies `rel_filter`
    # only to the neighbor path query and omits it on the subsequent edge query.
    _old_stock_nb_edges = '''        edges_result = await self.query(
            """
            MATCH (n)-[r]->(m)
            WHERE n.id IN $ids AND m.id IN $ids
            RETURN n.id AS source, m.id AS target, type(r) AS rel, properties(r) AS props
            """,
            {"ids": all_ids},
        )'''
    _new_stock_nb_edges = '''        edges_result = await self.query(
            f"""
            MATCH (n)-[r{rel_filter}]->(m)
            WHERE n.id IN $ids AND m.id IN $ids
            RETURN n.id AS source, m.id AS target, type(r) AS rel, properties(r) AS props
            """,
            {"ids": all_ids},
        )'''
    if _old_stock_nb_edges in text:
        text = text.replace(_old_stock_nb_edges, _new_stock_nb_edges, 1)
        changed = True

old_has_edges_block = """\
            for i, row in enumerate(result.result_set):
                if row[3]:  # edge_exists
                    existing_edges.append(group[i])
        return existing_edges
"""

new_has_edges_block = """\
            # FalkorDB can return more rows than input items when OPTIONAL MATCH
            # matches multiple relationships for the same source/target/type
            # (for example duplicate historical edges with/without relationship_name).
            # The previous implementation assumed result row order/count exactly
            # matched `group` and used group[i], which raised IndexError when
            # Falkor returned duplicate rows. Match rows back to input edges by
            # (source_id, target_id, rel_name) instead and de-duplicate results.
            edge_by_key: dict[tuple[str, str, str], EdgeData] = {
                (str(e[0]), str(e[1]), str(e[2])): e for e in group
            }
            seen_keys: set[tuple[str, str, str]] = set()
            for row in result.result_set:
                if len(row) < 4 or not row[3]:  # edge_exists
                    continue
                key = (str(row[0]), str(row[1]), str(row[2]))
                edge = edge_by_key.get(key)
                if edge is not None and key not in seen_keys:
                    existing_edges.append(edge)
                    seen_keys.add(key)
        return existing_edges
"""

if old_has_edges_block in text:
    text = text.replace(old_has_edges_block, new_has_edges_block, 1)
    changed = True
elif (
    "edge_by_key: dict[tuple[str, str, str], EdgeData]" not in text
    and "existing_indexes: set[int]" not in text
):
    raise RuntimeError("Could not find has_edges IndexError patch target in " + str(path))

deserialize_method = '''\
    @staticmethod
    def _deserialize_node_properties(properties: Dict[str, Any]) -> Dict[str, Any]:
        """Restore dict-valued metadata encoded for FalkorDB storage."""
        metadata = properties.get("metadata")
        if isinstance(metadata, str):
            try:
                properties["metadata"] = json.loads(metadata)
            except (ValueError, TypeError):
                pass
        return properties

'''

if "def _deserialize_node_properties(" not in text:
    marker = "    async def get_graph_data("
    if marker not in text:
        raise RuntimeError("Could not find insertion point for node deserializer in " + str(path))
    text = text.replace(marker, deserialize_method + marker, 1)
    changed = True

id_filtered_method = '''\
    async def get_id_filtered_graph_data(
        self, target_ids: list[str]
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[Tuple[str, str, str, Dict[str, Any]]]]:
        """Retrieve edges touching target IDs and their endpoint nodes."""
        if not target_ids:
            return [], []

        edge_queries = (
            """
            MATCH (seed)
            WHERE seed.id IN $target_ids
            WITH seed
            MATCH (seed)-[r]->(other)
            RETURN seed.id AS source_id, other.id AS target_id,
                   TYPE(r) AS type, properties(r) AS properties
            """,
            """
            MATCH (seed)
            WHERE seed.id IN $target_ids
            WITH seed
            MATCH (other)-[r]->(seed)
            RETURN other.id AS source_id, seed.id AS target_id,
                   TYPE(r) AS type, properties(r) AS properties
            """,
        )

        edge_by_key: dict[
            tuple[str, str, str], tuple[str, str, str, Dict[str, Any]]
        ] = {}
        endpoint_ids: set[str] = set()
        for edge_query in edge_queries:
            edge_result = await self.query(edge_query, {"target_ids": list(target_ids)})
            for record in edge_result.result_set or []:
                source_id = str(record[0])
                target_id = str(record[1])
                rel_type = str(record[2])
                properties = record[3] if isinstance(record[3], dict) else {}
                resolved_source = str(properties.get("source_node_id", source_id))
                resolved_target = str(properties.get("target_node_id", target_id))
                relationship_name = str(properties.get("relationship_name", rel_type))
                edge_key = (resolved_source, resolved_target, relationship_name)
                edge_by_key.setdefault(
                    edge_key,
                    (resolved_source, resolved_target, rel_type, properties),
                )
                endpoint_ids.add(resolved_source)
                endpoint_ids.add(resolved_target)

        if not endpoint_ids:
            return [], []

        node_query = """
        MATCH (n)
        WHERE n.id IN $endpoint_ids
        RETURN n.id AS id, properties(n) AS properties
        """
        node_result = await self.query(node_query, {"endpoint_ids": list(endpoint_ids)})
        nodes = [
            (
                str(record[0]),
                self._deserialize_node_properties(
                    record[1] if isinstance(record[1], dict) else {}
                ),
            )
            for record in node_result.result_set or []
        ]
        return nodes, list(edge_by_key.values())

'''

if "async def get_id_filtered_graph_data(" not in text:
    marker = "    async def delete_data_points("
    if marker not in text:
        raise RuntimeError(
            "Could not find insertion point for ID-filtered retrieval in " + str(path)
        )
    text = text.replace(marker, id_filtered_method + marker, 1)
    changed = True

# 5. Widen add_nodes/add_edges signatures for Cognee >= 1.5.3.dev provenance
# kwargs and Cognee >= 1.6.11 keyword-only ``replace: bool = False`` on
# add_nodes. Upstream's add_data_points passes source_ref_key=/pipeline_run_id=
# on EVERY graph write (None when the backend does not store provenance in the
# graph, which is this adapter's case — its base-interface metadata methods
# raise UnsupportedProvenanceCapability). Entity consolidation and
# consolidate_entity_descriptions also pass ``replace=True`` so backends that
# otherwise retain an entity's first description/stamps (PostgresDemoAdapter)
# rewrite the stored node with incoming properties.
#
# In Falkor 0.4.0, every add_nodes() call routes through add_node(), which
# issues an unconditional ``MERGE (node:{node_label} {id: $node_id})`` +
# ``SET node += $properties, node.updated_at = timestamp()`` (and vector field
# updates). Thus incoming non-None properties always overwrite retained values
# in place without deleting unrelated properties or edges. The build-time guard
# assert_replace_compatible_node_upserts() below fails closed if this contract
# ever drifts.
old_add_nodes_sigs = (
    (
        "    async def add_nodes(\n"
        "        self,\n"
        "        nodes: list[Node] | list[DataPoint],\n"
        "        source_ref_key: str | None = None,\n"
        "        pipeline_run_id: str | None = None,\n"
        "    ) -> None:"
    ),
    "    async def add_nodes(self, nodes: list[Node] | list[DataPoint]) -> None:",
    (
        "    async def add_nodes(\n"
        "        self,\n"
        "        nodes: list[Node] | list[DataPoint],\n"
        "        source_ref_key=None,\n"
        "        pipeline_run_id: Optional[str] = None,\n"
        "    ) -> None:"
    ),
)
new_add_nodes_sig = (
    "    async def add_nodes(\n"
    "        self,\n"
    "        nodes: list[Node] | list[DataPoint],\n"
    "        source_ref_key: str | None = None,\n"
    "        pipeline_run_id: str | None = None,\n"
    "        *,\n"
    "        replace: bool = False,\n"
    "    ) -> None:"
)
if new_add_nodes_sig in text:
    pass
elif any(sig in text for sig in old_add_nodes_sigs):
    for sig in old_add_nodes_sigs:
        if sig in text:
            text = text.replace(sig, new_add_nodes_sig, 1)
            changed = True
            break
else:
    raise RuntimeError("Unexpected add_nodes signature in " + str(path))

old_add_edges_sig = "    async def add_edges(self, edges: list[EdgeData]) -> None:"
new_add_edges_sig = (
    "    async def add_edges(\n"
    "        self,\n"
    "        edges: list[EdgeData],\n"
    "        source_ref_key=None,\n"
    "        pipeline_run_id: Optional[str] = None,\n"
    "    ) -> None:"
)
if old_add_edges_sig in text:
    text = text.replace(old_add_edges_sig, new_add_edges_sig, 1)
    changed = True
elif "async def add_edges(" in text and "source_ref_key" not in text.split("async def add_edges(")[1][:400]:
    raise RuntimeError("Unexpected add_edges signature in " + str(path))

stream_graph_method = '''\
    async def _ro_query(self, query, params=None, timeout=55_000):
        """Read-only, timeout-bounded, non-blocking query for streaming export.

        GRAPH.RO_QUERY takes no write lock, so a long export never stalls
        concurrent cognify ingestion; asyncio.to_thread keeps the synchronous
        FalkorDB client off the event loop; timeout caps each per-batch query
        well under the server deadline.
        """
        if params is None:
            params = {}
        params = self._sanitize_cypher_params(params)
        graph = self.driver.select_graph(self.graph_name)
        return await asyncio.to_thread(graph.ro_query, query, params, timeout=timeout)

    async def stream_graph_data(self, batch_size: int = 1000):
        """Bounded, keyset-paged retrieval of the whole graph for export.

        get_graph_data() issues a single MATCH over every edge and times out
        on large graphs. This pages nodes by internal-id keyset and, for each
        node row in the window, pages that node's outgoing edges by
        relationship internal id — so every query is small, read-only, and
        LIMIT-bounded.

        - One node batch per window, then per source node in that window,
          zero or more edge-only batches. Edges are anchored on the exact
          source `ID(n) = $source_id` (proven 7-13ms live, index-backed) —
          never a `low < ID(n) <= high` source range, which FalkorDB
          rescans the whole edge table to evaluate (proven 625k-edge
          timeout). A 1000-ID UNWIND anchor also times out live; only the
          single-ID anchor is bounded.
        - Every node once; every directed edge once (anchored on its source
          node). Edges are keyed on ID(r), so a high-degree source pages
          across edge batches without loss.
        - The cursor is the last row's id, never an aggregate (MAX/count
          re-scan the whole graph and can hit the deadline).
        - No offset-based pagination: O(n^2) at large offsets.

        Snapshot consistency: a sequence of read-only queries, not one
        transaction. FalkorDB reuses internal ids on delete, so a concurrent
        delete+insert can make the ID(n)/ID(r) cursor skip a reused-low id or
        emit a ghost row. Export is a best-effort point-in-time snapshot — run
        COGX exports against a quiescent graph when the archive is a durable
        backup.
        """
        # Edge pages bound the properties payload per query (1000 rows keeps
        # the RO_QUERY response small); a high-degree source simply spans more
        # pages. Independently tunable for unusually dense deployments without
        # changing the public interface.
        edge_batch_size = max(1, int(os.environ.get("COGX_EDGE_BATCH_SIZE", "1000")))
        low = -1
        while True:
            node_result = await self._ro_query(
                "MATCH (n) WHERE ID(n) > $low "
                "RETURN ID(n) AS nid, properties(n) AS properties "
                "ORDER BY ID(n) LIMIT $node_batch",
                {"low": low, "node_batch": int(batch_size)},
            )
            node_rows = node_result.result_set if (node_result and node_result.result_set) else []
            if not node_rows:
                break
            nodes = []
            for row in node_rows:
                props = row[1] if isinstance(row[1], dict) else {}
                node_id = str(props.get("id") or f"internal_{row[0]}")
                nodes.append((node_id, self._deserialize_node_properties(props)))
            high = node_rows[-1][0]
            yield nodes, []

            for row in node_rows:
                source_id = row[0]
                edge_water = -1
                while True:
                    edge_result = await self._ro_query(
                        "MATCH (n)-[r]->(m) "
                        "WHERE ID(n) = $source_id AND ID(r) > $edge_water "
                        "RETURN ID(r), ID(n), ID(m), TYPE(r), properties(r), n.id, m.id "
                        "ORDER BY ID(r) LIMIT $edge_batch",
                        {
                            "source_id": source_id,
                            "edge_water": edge_water,
                            "edge_batch": edge_batch_size,
                        },
                    )
                    edge_rows = (
                        edge_result.result_set
                        if (edge_result and edge_result.result_set)
                        else []
                    )
                    if not edge_rows:
                        break
                    edges = []
                    for erow in edge_rows:
                        props = erow[4] if isinstance(erow[4], dict) else {}
                        # The current endpoint node ids are authoritative. Edge
                        # provenance fields can retain pre-migration ids after a
                        # node re-key and must not create dangling COGX facts.
                        source = str(
                            erow[5] or props.get("source_node_id") or f"internal_{erow[1]}"
                        )
                        target = str(
                            erow[6] or props.get("target_node_id") or f"internal_{erow[2]}"
                        )
                        edges.append((source, target, erow[3], props))
                    yield [], edges
                    edge_water = edge_rows[-1][0]
            low = high

'''

hub_reads_methods = '''\
    async def count_relations(self, node_ids: list[str], at_most: int) -> dict[str, int]:
        """How many edges touch each of ``node_ids``, counted up to ``at_most``.

        Bounded FalkorDB-compatible OpenCypher (no Neo4j ``CALL { ... }``
        subqueries): issues one ``LIMIT $at_most`` query per distinct node id
        via ``asyncio.gather`` so a high-degree hub never scans past ``at_most``.
        """
        if at_most < 0:
            raise ValueError("at_most must be >= 0")
        ids = list(dict.fromkeys(str(node_id) for node_id in node_ids))
        if not ids:
            return {}
        limit = int(at_most)
        if limit == 0:
            return {node_id: 0 for node_id in ids}

        count_query = """
        MATCH (n {id: $node_id})-[r]-()
        WITH DISTINCT r
        LIMIT $at_most
        RETURN count(r) AS edges
        """

        async def _count_one(node_id: str) -> int:
            result = await self.query(
                count_query,
                {"node_id": node_id, "at_most": limit},
            )
            rows = result.result_set if (result and result.result_set) else []
            count = int(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else 0
            return min(count, limit)

        counts = await asyncio.gather(*(_count_one(node_id) for node_id in ids))
        return dict(zip(ids, counts))

    async def get_edges_between(
        self, node_ids: list[str], other_ids: list[str]
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[Tuple[str, str, str, Dict[str, Any]]]]:
        """Retrieve edges with one end in ``node_ids`` and the other in ``other_ids``,
        in either direction, and the endpoint nodes in ``get_neighborhood()`` shape.

        Anchors each directed query on ``other_ids`` first (``WITH b``) so a
        high-degree hub in ``node_ids`` does not expand its unrelated edges.
        Uses FalkorDB-compatible OpenCypher (no ``CALL { ... }`` subqueries or
        ``OR`` predicates across endpoints).
        """
        first = list(dict.fromkeys(str(node_id) for node_id in node_ids))
        second = list(dict.fromkeys(str(node_id) for node_id in other_ids))
        if not first or not second:
            return [], []

        if set(first) == set(second):
            same_set_query = """
            MATCH (a)
            WHERE a.id IN $node_ids
            WITH a
            MATCH (a)-[r]->(b)
            WHERE b.id IN $other_ids
            RETURN DISTINCT a.id AS source, b.id AS target,
                   TYPE(r) AS type, properties(r) AS properties
            """
            edge_results = [
                await self.query(
                    same_set_query,
                    {"node_ids": first, "other_ids": second},
                )
            ]
        else:
            incoming_to_other = """
            MATCH (b)
            WHERE b.id IN $other_ids
            WITH b
            MATCH (a)-[r]->(b)
            WHERE a.id IN $node_ids
            RETURN DISTINCT a.id AS source, b.id AS target,
                   TYPE(r) AS type, properties(r) AS properties
            """
            outgoing_from_other = """
            MATCH (b)
            WHERE b.id IN $other_ids
            WITH b
            MATCH (b)-[r]->(a)
            WHERE a.id IN $node_ids
            RETURN DISTINCT b.id AS source, a.id AS target,
                   TYPE(r) AS type, properties(r) AS properties
            """
            edge_results = list(
                await asyncio.gather(
                    self.query(incoming_to_other, {"node_ids": first, "other_ids": second}),
                    self.query(outgoing_from_other, {"node_ids": first, "other_ids": second}),
                )
            )

        found: dict[tuple[str, str, str], tuple[str, str, str, Dict[str, Any]]] = {}
        for edge_result in edge_results:
            rows = edge_result.result_set if (edge_result and edge_result.result_set) else []
            for record in rows:
                source_id = str(record[0])
                target_id = str(record[1])
                rel_type = str(record[2])
                properties = record[3] if isinstance(record[3], dict) else {}
                resolved_source = str(properties.get("source_node_id", source_id))
                resolved_target = str(properties.get("target_node_id", target_id))
                edge = (resolved_source, resolved_target, rel_type, properties)
                found[edge[:3]] = edge

        edges = list(found.values())
        ends = list(dict.fromkeys(end for edge in edges for end in edge[:2]))
        if not ends:
            return [], []

        node_query = """
        MATCH (n)
        WHERE n.id IN $endpoint_ids
        RETURN n.id AS id, properties(n) AS properties
        """
        node_result = await self.query(node_query, {"endpoint_ids": ends})
        node_rows = node_result.result_set if (node_result and node_result.result_set) else []
        nodes = [
            (
                str(record[0]),
                self._deserialize_node_properties(
                    record[1] if isinstance(record[1], dict) else {}
                ),
            )
            for record in node_rows
        ]
        return nodes, edges

'''

# _ro_query + stream_graph_data + count_relations + get_edges_between are fully
# owned by this patch: remove any prior copy (old shape or current) then insert
# the current implementation, so a re-run is a content-stable no-op (idempotent)
# and a shape change self-heals the deployed file without a fresh reinstall.
_before_owned = text
for _owned_def in (
    "    async def _ro_query(",
    "    async def stream_graph_data(",
    "    async def count_relations(",
    "    async def get_edges_between(",
):
    text = re.sub(
        re.escape(_owned_def) + r".*?\n(?=    (?:async )?def |\Z)",
        "",
        text,
        flags=re.DOTALL,
    )
marker = "    async def delete_data_points("
if marker not in text:
    raise RuntimeError("Could not find insertion point for stream_graph_data in " + str(path))
text = text.replace(marker, stream_graph_method + hub_reads_methods + marker, 1)
if text != _before_owned:
    changed = True


def _exactly_one(source: str, marker: str) -> int:
    """Start offset of the single ``marker`` def, or raise.

    ``find()`` returns only the first match, so a stale method left beside a
    fresh one would let a guard inspect only the first and miss a regressive
    second copy. Require exactly one definition.
    """
    occurrences = [m.start() for m in re.finditer(re.escape(marker), source)]
    if len(occurrences) != 1:
        raise RuntimeError(
            f"Expected exactly one {marker.strip()} definition in "
            + str(path)
            + f", found {len(occurrences)}"
        )
    return occurrences[0]


def _method_body(source: str, start: int, marker: str) -> str:
    end = source.find("\n    async def ", start + len(marker))
    if end < 0:
        end = source.find("\n    def ", start + len(marker))
    if end < 0:
        end = len(source)
    return source[start:end]


def assert_read_only_streaming(source: str) -> None:
    """Fail the build if the streaming read path is not read-only/timeout-bounded."""
    marker = "    async def _ro_query("
    body = _method_body(source, _exactly_one(source, marker), marker)
    required = ("asyncio.to_thread", "ro_query", "timeout=55_000")
    forbidden = ("graph.query(",)
    missing = [f for f in required if f not in body]
    found_bad = [f for f in forbidden if f in body]
    if missing or found_bad:
        raise RuntimeError(
            "FalkorDB _ro_query is not read-only/timeout-bounded in "
            + str(path)
            + f": missing={missing}, forbidden={found_bad}"
        )


def assert_bounded_streaming_retrieval(source: str) -> None:
    """Fail the image build if streaming export can regress to an unbounded scan.

    Guards the failure modes this method exists to prevent: a single
    whole-graph MATCH (the original timeout), offset-based pagination
    (O(n^2) at large offsets), and routing reads through the write-lock
    GRAPH.QUERY path. Forbidden tokens are checked against the method body
    with its docstring stripped, so documenting what we avoid does not trip
    the guard.
    """
    marker = "    async def stream_graph_data("
    method_source = _method_body(source, _exactly_one(source, marker), marker)
    code_without_docstring = re.sub(r'"""[\s\S]*?"""', "", method_source, count=1)

    required_fragments = (
        "WHERE ID(n) > $low",
        "ORDER BY ID(n)",
        "LIMIT $node_batch",
        "WHERE ID(n) = $source_id AND ID(r) > $edge_water",
        "ORDER BY ID(r)",
        "LIMIT $edge_batch",
        "properties(r), n.id, m.id",
        'erow[5] or props.get("source_node_id")',
        'erow[6] or props.get("target_node_id")',
        "COGX_EDGE_BATCH_SIZE",
        "self._ro_query(",
    )
    forbidden_fragments = (
        "SKIP",
        "get_graph_data(",
        "MAX(",
        "count(",
        "self.query(",
        "ID(n) > $low AND ID(n) <= $high",
        "UNWIND",
    )
    missing = [f for f in required_fragments if f not in method_source]
    found_bad = [f for f in forbidden_fragments if f in code_without_docstring]
    if missing or found_bad:
        raise RuntimeError(
            "FalkorDB stream_graph_data is not bounded/keyset retrieval in "
            + str(path)
            + f": missing={missing}, forbidden={found_bad}"
        )


def assert_seed_anchored_id_filtered_retrieval(source: str) -> None:
    """Fail the image build if ID-filtered retrieval can regress to a full scan."""
    marker = "    async def get_id_filtered_graph_data("
    method_source = _method_body(source, _exactly_one(source, marker), marker)

    required_fragments = (
        "MATCH (seed)-[r]->(other)",
        "MATCH (other)-[r]->(seed)",
        "WHERE seed.id IN $target_ids",
        "WHERE n.id IN $endpoint_ids",
    )
    has_required_fragments = all(fragment in method_source for fragment in required_fragments)
    has_two_seed_filters = method_source.count("WHERE seed.id IN $target_ids") == 2
    forbidden_fragments = ("MATCH (src)-[r]->(dst)", "get_graph_data(", "[*")
    has_forbidden_fragment = any(fragment in method_source for fragment in forbidden_fragments)

    if not has_required_fragments or not has_two_seed_filters or has_forbidden_fragment:
        raise RuntimeError(
            "FalkorDB adapter does not provide seed-anchored ID-filtered retrieval in " + str(path)
        )


def assert_replace_compatible_node_upserts(source: str) -> None:
    """Fail the image build unless add_nodes(replace=True) unconditionally overwrites
    incoming properties in place while preserving node identity, edges, and unrelated
    stored properties.
    """
    add_nodes_marker = "    async def add_nodes("
    add_nodes_src = _method_body(source, _exactly_one(source, add_nodes_marker), add_nodes_marker)
    add_nodes_code = re.sub(r'"""[\s\S]*?"""', "", add_nodes_src, count=1)
    if new_add_nodes_sig not in add_nodes_src:
        raise RuntimeError(
            "FalkorDB add_nodes does not expose keyword-only replace: bool = False in " + str(path)
        )
    required_add_nodes = (
        "await self.add_node(node_id, properties)",
        "await self.add_node(str(node.id), properties)",
    )
    missing_nodes = [f for f in required_add_nodes if f not in add_nodes_code]
    if missing_nodes:
        raise RuntimeError(
            "FalkorDB add_nodes does not route tuple and DataPoint writes to add_node in "
            + str(path)
            + f": missing={missing_nodes}"
        )

    for writer_marker in ("    async def add_node(", "    async def create_data_point_query("):
        writer_src = _method_body(source, _exactly_one(source, writer_marker), writer_marker)
        writer_code = re.sub(r'"""[\s\S]*?"""', "", writer_src, count=1)
        required_writer = (
            "MERGE (node:{node_label} {{id: $node_id}})",
            "SET node += $properties, node.updated_at = timestamp()",
        )
        forbidden_writer = (
            "ON CREATE SET",
            "ON MATCH",
            "SET node =",
            "DETACH DELETE",
        )
        missing_node = [f for f in required_writer if f not in writer_code]
        found_bad = [f for f in forbidden_writer if f in writer_code]
        if missing_node or found_bad:
            raise RuntimeError(
                f"FalkorDB {writer_marker.strip()} does not guarantee unconditional "
                "in-place property overwrite in "
                + str(path)
                + f": missing={missing_node}, forbidden={found_bad}"
            )


def assert_neighborhood_filters_edge_types(source: str) -> None:
    """Fail the build if get_neighborhood omits edge_types filtering on its edge query."""
    marker = "    async def get_neighborhood("
    method_source = _method_body(source, _exactly_one(source, marker), marker)
    code_without_docstring = re.sub(r'"""[\s\S]*?"""', "", method_source, count=1)
    has_rel_filter = "MATCH (n)-[r{rel_filter}]->(m)" in code_without_docstring
    has_type_filter = "TYPE(r) IN $edge_types" in code_without_docstring
    if not (has_rel_filter or has_type_filter):
        raise RuntimeError(
            "FalkorDB get_neighborhood does not filter edges by edge_types in " + str(path)
        )


def assert_bounded_hub_reads(source: str) -> None:
    """Fail the build if count_relations/get_edges_between use Neo4j CALL subqueries
    or regress to unbounded graph reads."""
    count_marker = "    async def count_relations("
    count_src = _method_body(source, _exactly_one(source, count_marker), count_marker)
    count_code = re.sub(r'"""[\s\S]*?"""', "", count_src, count=1)
    count_required = (
        "MATCH (n {id: $node_id})-[r]-()",
        "WITH DISTINCT r",
        "LIMIT $at_most",
        "RETURN count(r)",
        "asyncio.gather(",
    )
    count_forbidden = ("CALL {", "get_edges(", "get_graph_data(")
    missing_count = [f for f in count_required if f not in count_code]
    bad_count = [f for f in count_forbidden if f in count_code]
    if missing_count or bad_count:
        raise RuntimeError(
            "FalkorDB count_relations is not FalkorDB-safe bounded retrieval in "
            + str(path)
            + f": missing={missing_count}, forbidden={bad_count}"
        )

    between_marker = "    async def get_edges_between("
    between_src = _method_body(source, _exactly_one(source, between_marker), between_marker)
    between_code = re.sub(r'"""[\s\S]*?"""', "", between_src, count=1)
    between_required = (
        "RETURN DISTINCT",
        "WHERE a.id IN $node_ids",
        "WHERE b.id IN $other_ids",
        "WHERE n.id IN $endpoint_ids",
    )
    between_forbidden = ("CALL {", "get_neighborhood(", "get_graph_data(")
    missing_between = [f for f in between_required if f not in between_code]
    bad_between = [f for f in between_forbidden if f in between_code]
    if missing_between or bad_between:
        raise RuntimeError(
            "FalkorDB get_edges_between is not FalkorDB-safe bounded retrieval in "
            + str(path)
            + f": missing={missing_between}, forbidden={bad_between}"
        )


assert_seed_anchored_id_filtered_retrieval(text)
assert_bounded_streaming_retrieval(text)
assert_read_only_streaming(text)
assert_replace_compatible_node_upserts(text)
assert_neighborhood_filters_edge_types(text)
assert_bounded_hub_reads(text)

if changed:
    path.write_text(text)
    print("Patched", path)
else:
    print("Already patched", path)
