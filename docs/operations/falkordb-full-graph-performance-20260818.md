# FalkorDB full-graph query performance investigation

Date: 2026-08-18 UTC
Dataset: `main_dataset`
Dataset UUID / physical graph: `c56b7913-dc61-5364-8efb-5a0298e47582`
Scope: read-only production measurements; no unbounded full-graph query was executed; no configuration or service changes were made.

## Executive finding

The slow full-graph path is not caused by node count, graph memory, Docker limits, basic counting, or endpoint traversal. It is caused by **wildcard relationship-object hydration over 12,928 physical relationship types**.

FalkorDB stores one global type-agnostic adjacency matrix plus one dedicated matrix for each relationship type. Cognee's deployed Falkor adapter maps every semantic `relationship_name` to a physical Cypher relationship type. The canonical graph therefore has 12,928 relationship matrices for 486,284 edges. Endpoint traversal through the global matrix is fast; requesting `ID(r)`, `TYPE(r)`, or `properties(r)` forces Falkor to resolve wildcard relationships across the type-specific matrices and becomes effectively single-core and linear in returned edges.

## Exact runtime baseline

| Item | Measured value |
|---|---:|
| Falkor graph module | 4.16.2 (`ver=41602`) |
| Redis compatibility server | 8.2.3 |
| Nodes | 139,199 |
| Edges | 486,284 |
| Unique endpoint pairs | 472,903 |
| Parallel-edge excess | 13,381 (2.75%) |
| Node labels | 10 |
| Relationship types | 12,928 |
| Graph memory | 637 MB |
| Relationship matrices | 43 MB |
| Edge attributes | 124 MB |
| Query workers | `THREAD_COUNT=4` |
| Per-query GraphBLAS ceiling | `OMP_THREAD_COUNT=16` |
| Legacy read timeout | 60,000 ms |
| Result-set limit | 1,000,000 |
| Query memory cap | unlimited |
| Container CPU/memory limit | none; 16 logical CPUs visible |

The graph is healthy at rest: Falkor PING and Cognee `/health` were responsive; Falkor used ~1.2 GiB RSS and ~0.4% CPU before testing.

## Deployed full-graph query shape

`FalkorDBAdapter.get_graph_data()` executes two unbounded queries:

1. `MATCH (n) RETURN ID(n), labels(n), properties(n)`
2. `MATCH (n)-[r]->(m) RETURN ID(n), ID(m), TYPE(r), properties(r)`

The second plan is:

```text
Results
  Project
    Conditional Traverse | (n)-[r]->(m)
      All Node Scan | (n)
```

`CogneeGraph._get_full_or_id_filtered_graph()` reaches this method whenever `relevant_ids_to_filter is None` and no NodeSet/filter/neighborhood path was selected (`cognee/modules/graph/cognee_graph/CogneeGraph.py:118-145`). `get_memory_fragment()` defaults to that projection when callers omit bounds (`cognee/modules/retrieval/utils/brute_force_triplet_search.py:50-117`). One confirmed unconditional caller is access tracking (`cognee/modules/retrieval/utils/access_tracking.py:45-53`).

The deployed `add_edges()` implementation confirms the schema source: it computes `rel_type = sanitize_relationship_name(edge[2])`, groups by that value, then creates `MERGE (source)-[r:{rel_type}]->(target)` while also preserving the original `relationship_name` property.

## Bounded benchmark results

All queries used server-side caps of 10–15 seconds.

### Nodes

| Query | Falkor internal | End-to-end | Payload |
|---|---:|---:|---:|
| `count(n)` | 0.28–0.55 ms | ~1 ms | scalar |
| 10k node IDs | 1.29 ms | 28.6 ms | 80 KB |
| 10k nodes with labels/properties | 32.6 ms | 1.34 s | 20.1 MB |

Node scanning is fast. Client transfer/decoding dominates property-rich node pages. The observed payload averages ~2,014 bytes/node; extrapolated node result size is ~280 MB before Python-object overhead.

### Wildcard relationships

| Query | Rows | Falkor internal |
|---|---:|---:|
| endpoints/type, no properties | 100 | 245 ms |
| endpoints/type, no properties | 1,000 | 2.63 s |
| endpoints/type, no properties | 5,000 | 13.52 s |
| endpoints/type, no properties | 10,000 | timeout >15 s |
| endpoints/type/properties | 5,000 | 14.40 s |
| endpoints/type/properties | 10,000 | timeout >15 s |

Properties add relatively little server cost. At the measured 2.70 ms per edge, unbounded edge hydration extrapolates to ~21.9 minutes before client decoding and in-memory `CogneeGraph` construction. The global 60-second timeout is therefore guaranteed to abort it.

The edge payload averages ~463 bytes/edge; extrapolated edge result size is ~225 MB. Node plus edge serialized results are approximately 505 MB before Python/Falkor client object overhead and Cognee's second in-memory graph representation.

### Exact trigger isolation

For 5,000 rows:

| Pattern | Falkor internal |
|---|---:|
| `MATCH (n)-->(m) RETURN ID(n), ID(m)` | 2.35 ms |
| `MATCH (n)-[r]->(m) RETURN ID(n), ID(m)` without reading `r` | 2.28 ms |
| request `ID(r)` | timeout >15 s |
| request `TYPE(r)` | timeout >15 s |
| request `properties(r)` | timeout >15 s |

This proves the global adjacency traversal is healthy. Relationship-object hydration is the bottleneck.

### Exact-type traversal

For common explicit types, 1,000 fully hydrated edges took roughly 4–31 ms internal (some sparse types 70–116 ms), versus 2.3–3.3 seconds for wildcard traversal: typically **20–70× faster**.

A 5,000-row query over one frequent type took 11.6 ms internal. Explicit unions of 5/20/100/250 frequent types took 19.5/48/156/344 ms internal. Sparse unions remain expensive because Falkor scans 139k nodes against many mostly empty type matrices: a 100-type sparse union took 7.85 seconds for only 550 rows.

### Concurrency

The wildcard operator consumes approximately one CPU core. Four simultaneous bounded 1,000-edge queries all finished in ~2.6 seconds, matching the single-query wall time. `THREAD_COUNT=4` therefore supplies nearly linear aggregate throughput across four independent queries. `OMP_THREAD_COUNT=16` does not accelerate this operator.

## Current streaming workaround

`stream_graph_data()` pages 1,000 source nodes, then queries outgoing relationships for that source window with a 10,000-edge limit. In ten measured windows:

- node pages: ~14–23 ms internal;
- first edge page: ~5.9–10.5 s internal;
- guaranteed-empty second edge page: ~6.6–10.3 s internal;
- average complete window: 17.11 s.

At ~140 windows, this extrapolates to ~39.9 minutes. It avoids individual 60-second query timeouts but does not solve the relationship hydration cost.

Immediate implementation defect: after a page returns fewer than `edge_batch_size` rows, the loop still executes another empty query. Add `if len(edge_rows) < edge_batch_size: break` after yielding/updating the cursor. That should approximately halve this workload to ~20 minutes for the current data distribution.

## Root cause hierarchy

1. **Primary:** 12,928 physical relationship types/matrices created from open-ended semantic relationship names.
2. **Primary query consequence:** wildcard relationship hydration (`ID/TYPE/properties(r)`) must resolve across those matrices.
3. **Caller defect:** online code paths still permit unbounded `get_graph_data()` instead of requiring IDs, neighborhoods, NodeSets, or filters.
4. **Adapter workaround cost:** source-node paging repeatedly performs expensive wildcard hydration and an unnecessary empty-page probe.
5. **Secondary:** ~505 MB serialized full result plus multiple Python representations causes substantial client memory/decoding overhead even after server execution is fixed.
6. **Not root causes:** graph memory (637 MB), node scan, endpoint-only traversal, Redis transport, Docker cgroup limits, or lack of CPU availability.

## Recommended remediation

### P0 — prevent online full projection

1. Make Falkor full-graph projection explicit/offline-only. Online retrieval should fail closed or require an operator flag rather than silently calling `get_graph_data()`.
2. Fix confirmed callers to pass exact IDs/neighborhoods or selective NodeSets/filters. Start with access tracking and any `get_memory_fragment()` call lacking `relevant_ids_to_filter`, `node_name`, `memory_fragment_filter`, or `neighborhood_depth`.
3. Add structured timing/row-count logs around node and edge adapter phases so future incidents identify the exact phase without reproducing a full query.
4. For vector-selected IDs, resolve a bounded seed set first and traverse outgoing and incoming directions separately. Enforce seed-count, degree/edge, depth, response-size, and deadline budgets; a high-degree seed can still be expensive.
5. Treat an empty bounded result as valid. Never fall back from an empty ID/neighborhood result to unbounded `get_graph_data()`.

`LIMIT`, `SKIP`, relationship-ID predicates, and keyset cursors placed above the wildcard `Conditional Traverse` limit returned rows but do not avoid the underlying relationship-resolution work. They are not sufficient online safety boundaries by themselves.

### P1 — improve read-only full-graph extraction

1. Add the short-page break to `stream_graph_data()` immediately.
2. Prototype a type-aware extractor on a disposable graph/backup:
   - enumerate physical types with `CALL db.relationshipTypes()`;
   - query explicit type or bounded type-union batches;
   - page high-volume types by relationship internal ID;
   - execute at most four batches concurrently (matching `THREAD_COUNT=4`);
   - retain per-query 10–15s caps and bounded result pages;
   - preserve deterministic completeness checks: node count, edge count, endpoint validity, and per-type totals.
3. Do not use `OFFSET`; keep keyset cursors.
4. Do not treat endpoint-only global adjacency output as a complete edge export: 2.75% of edges are parallel edges and endpoint pairs alone lose type/property/multiplicity.
5. Run durable exports against a quiescent graph or define explicit overlap/deduplication semantics. Falkor internal IDs may be reused after deletes, and a multi-query export is not a transactional snapshot.

The exact-type benchmark was sampled and capped; it proves the query-shape differential, not the total runtime of every one of the 12,928 types. A production extractor needs bounded concurrency, per-type cursors, retry semantics, and count reconciliation.

### P2 — bound the physical relationship schema

Evaluate on a canary/rebuild, not the live graph:

- Store open-ended semantic labels in `r.relationship_name`, not as one physical Falkor type per phrase.
- Use either one generic physical type (for example `EDGE`) or a small curated set of structural types plus a generic semantic type.
- Audit all code that relies on `TYPE(r)`, type-specific Cypher patterns, deduplication keys, ontology traversal, visualization, COGX import/export, and migration/replay logic before choosing the model.
- Revisit edge identity and uniqueness. Once many semantic names share one physical type, source/type/target is no longer sufficient; include `relationship_name` or a stable relationship identity in merge, delete, update, and deduplication operations.
- Benchmark/index `relationship_name` according to Falkor capabilities and representative semantic traversal workloads; moving semantics from `TYPE(r)` to a property can regress targeted reads without a supporting query strategy.
- Rebuild/cut over rather than attempting an in-place rewrite without a validated rollback.

This aligns the graph with Falkor's matrix model: a bounded number of useful relationship matrices rather than thousands of sparse matrices.

### Configuration experiments (secondary)

- Keep `THREAD_COUNT=4` for now; measured concurrency is linear and the root issue is query/model shape.
- Test `OMP_THREAD_COUNT=1–4` on a disposable copy. It does not help wildcard hydration and `16 × 4` risks oversubscription for other GraphBLAS-heavy concurrent queries.
- Migrate from deprecated legacy `TIMEOUT` to explicit `TIMEOUT_DEFAULT`/`TIMEOUT_MAX` and per-query limits after validating version behavior. Do not raise the global timeout to 30 minutes as a production fix.
- Keep large `RESULTSET_SIZE`/unlimited query memory under review, but pagination must be fixed before lowering limits; otherwise exports may truncate/fail rather than become faster.

## Sources

- FalkorDB design: https://docs.falkordb.com/design/ — global adjacency matrix plus one matrix per relationship type.
- FalkorDB query command: https://docs.falkordb.com/commands/graph.query.html — per-query timeout, compact result mode, plan cache.
- FalkorDB configuration: https://docs.falkordb.com/getting-started/configuration — thread count, OMP threads, timeout, result and memory controls.
- FalkorDB graph memory: https://docs.falkordb.com/commands/graph.memory.html.
- FalkorDB EXPLAIN/PROFILE: https://docs.falkordb.com/commands/graph.explain.html and https://docs.falkordb.com/commands/graph.profile.html.

## Evidence files

`docs/evidence/falkordb-full-graph-20260818/`

- `bounded-benchmark.json`
- `edge-shapes.json`
- `exact-type-benchmark.json`
- `type-union-benchmark.json`
- `memory-config.json`
