#!/usr/bin/env python3
"""Canonical-graph overlay replay — restore dataset c56b7913's FalkorDB graph
from the PostgreSQL ledger while RETAINING the live post-rebuild nodes.

The stock ``falkor_dataset_replay.py`` refuses non-empty targets
(``_assert_empty_target``), which is correct for clean replays but blocks the
one graph that must keep its live nodes (the post-2026-08-28 rebuild).  This
driver reuses the stock module's *pure* planning/batching/validation helpers
unchanged and adds only:

1. A pre-state duplicate guard (count(n) == count(DISTINCT n.id)).
2. A partitioned export of the live node ids / edge identities (retention
   baseline; byte-level rollback lives in the pre-restore volume tar).
3. A ``MATCH (n) SET n:RecoveryNode`` pre-label so the stock label-qualified
   ``MERGE (n:RecoveryNode {id})`` ADOPTS live nodes instead of duplicating
   them.
4. Stock bounded UNWIND batches (idempotent MERGE, never DELETE/DROP/REMOVE).
5. Exact-set validation against ``plan ∪ live`` (node ids; edge identity
   triples), plus count(n) == count(DISTINCT n.id) == |expected ids|.

Double opt-in: ``--apply`` requires ``--target`` equal to the canonical UUID.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from falkor_dataset_replay import (  # noqa: E402
    RECOVERY_NODE_LABEL,
    build_replay_plan,
    canonical_json,
    default_sanitizer,
    iter_edge_batches,
    iter_node_batches,
    _ensure_recovery_node_index,
    _query_rows,
    _read_ledger_rows,
    _sha256_hex,
    _target_graph,
)

CANONICAL = "c56b7913-dc61-5364-8efb-5a0298e47582"
HEX_PREFIXES = "0123456789abcdef"


def _counts(graph) -> tuple[int, int, int]:
    total = int(_query_rows(graph, "MATCH (n) RETURN count(n)")[0][0])
    uniq = int(_query_rows(graph, "MATCH (n) RETURN count(DISTINCT n.id)")[0][0])
    edges = int(_query_rows(graph, "MATCH ()-[r]->() RETURN count(r)")[0][0])
    return total, uniq, edges


def _partitioned_inventory(graph) -> tuple[set[str], set[tuple[str, str, str]]]:
    node_ids: set[str] = set()
    edge_ids: set[tuple[str, str, str]] = set()
    for prefix in HEX_PREFIXES:
        params = {"prefix": prefix}
        node_ids.update(
            str(row[0])
            for row in _query_rows(
                graph,
                "MATCH (n) WHERE toLower(n.id) STARTS WITH $prefix RETURN n.id",
                params,
            )
        )
        edge_ids.update(
            (str(row[0]), str(row[1]), str(row[2]))
            for row in _query_rows(
                graph,
                "MATCH (a)-[r]->(b) WHERE toLower(a.id) STARTS WITH $prefix "
                "RETURN a.id, b.id, type(r)",
                params,
            )
        )
    nonhex = {"prefixes": list(HEX_PREFIXES)}
    node_ids.update(
        str(row[0])
        for row in _query_rows(
            graph,
            "MATCH (n) WHERE NOT toLower(substring(n.id, 0, 1)) IN $prefixes RETURN n.id",
            nonhex,
        )
    )
    edge_ids.update(
        (str(row[0]), str(row[1]), str(row[2]))
        for row in _query_rows(
            graph,
            "MATCH (a)-[r]->(b) WHERE NOT toLower(substring(a.id, 0, 1)) IN $prefixes "
            "RETURN a.id, b.id, type(r)",
            nonhex,
        )
    )
    return node_ids, edge_ids


async def _run(args: argparse.Namespace) -> int:
    from uuid import UUID

    dataset = args.dataset
    dataset_uuid = UUID(dataset)
    print(" Reading ledger …", flush=True)
    node_rows, edge_rows = await _read_ledger_rows(dataset_uuid)
    print(f" ledger rows: nodes={len(node_rows)} edges={len(edge_rows)}", flush=True)

    sanitizer = default_sanitizer()
    plan = build_replay_plan(node_rows, edge_rows, dataset, sanitizer)
    plan_node_ids = {p["id"] for p in plan.node_payloads}
    plan_edge_ids = {(p["source"], p["target"], p["rel_type"]) for p in plan.edge_payloads}
    print(
        f" plan: nodes={plan.node_count} edges={plan.edge_count} "
        f"quarantine={ {k: len(v) for k, v in plan.quarantine.items()} }",
        flush=True,
    )

    graph = _target_graph(dataset)
    pre_total, pre_uniq, pre_edges = _counts(graph)
    print(f" live graph pre: nodes={pre_total} uniq_ids={pre_uniq} edges={pre_edges}", flush=True)
    if pre_total != pre_uniq:
        print("REFUSE: live graph already has duplicate ids; aborting.", flush=True)
        return 2

    live_ids, live_edges = _partitioned_inventory(graph)
    print(f" live inventory: {len(live_ids)} node ids, {len(live_edges)} edge identities", flush=True)

    expected_ids = plan_node_ids | live_ids
    expected_edges = plan_edge_ids | live_edges
    retained_only = sorted(live_ids - plan_node_ids)
    print(
        f" expected union: {len(expected_ids)} nodes / {len(expected_edges)} edges; "
        f"live-not-in-plan nodes: {len(retained_only)}",
        flush=True,
    )

    baseline = {
        "dataset": dataset,
        "mode": "apply" if args.apply else "dry-run",
        "plan_node_count": plan.node_count,
        "plan_edge_count": plan.edge_count,
        "live_node_count": len(live_ids),
        "live_edge_count": len(live_edges),
        "live_not_in_plan": len(retained_only),
        "expected_union_nodes": len(expected_ids),
        "expected_union_edges": len(expected_edges),
        "live_node_id_hash": _sha256_hex(canonical_json(sorted(live_ids))),
        "live_edge_id_hash": _sha256_hex(canonical_json(sorted(map(list, live_edges)))),
        "plan_node_id_hash": _sha256_hex(canonical_json(sorted(plan_node_ids))),
        "plan_edge_id_hash": _sha256_hex(canonical_json(sorted(map(list, plan_edge_ids)))),
    }

    if not args.apply:
        print(canonical_json(baseline), flush=True)
        return 0

    # 1) Adopt live nodes under the stable label so stock MERGE matches them.
    print(" pre-labeling live nodes as RecoveryNode …", flush=True)
    _query_rows(graph, f"MATCH (n) SET n:`{RECOVERY_NODE_LABEL}`")
    _ensure_recovery_node_index(graph)

    # 2) Stock bounded, idempotent batches.
    total_batches = 0
    for query, params in iter_node_batches(plan, args.batch_size):
        _query_rows(graph, query, params)
        total_batches += 1
        if total_batches % 20 == 0:
            print(f" node batches applied: {total_batches}", flush=True)
    print(f" node batches complete: {total_batches}", flush=True)
    edge_batches = 0
    for query, params in iter_edge_batches(plan, args.batch_size):
        _query_rows(graph, query, params)
        edge_batches += 1
        if edge_batches % 20 == 0:
            print(f" edge batches applied: {edge_batches}", flush=True)
    print(f" edge batches complete: {edge_batches}", flush=True)

    # 3) Exact-set validation against the union expectation.
    post_total, post_uniq, post_edges = _counts(graph)
    actual_ids, actual_edges = _partitioned_inventory(graph)
    report = dict(baseline)
    report.update(
        {
            "applied": True,
            "post_total": post_total,
            "post_uniq_ids": post_uniq,
            "post_edges": post_edges,
            "nodes_ok": post_total == post_uniq == len(expected_ids)
            and actual_ids == expected_ids,
            "edges_ok": len(actual_edges) == len(expected_edges)
            and actual_edges == expected_edges,
            "retained_live_ids_missing": len(live_ids - actual_ids),
            "post_node_id_hash": _sha256_hex(canonical_json(sorted(actual_ids))),
            "post_edge_id_hash": _sha256_hex(
                canonical_json(sorted(map(list, actual_edges)))
            ),
        }
    )
    ok = report["nodes_ok"] and report["edges_ok"]
    report["ok"] = ok
    print(canonical_json(report), flush=True)

    out = Path(args.report or f"/tmp/overlay-{CANONICAL}.json")
    out.write_text(canonical_json(report), encoding="utf-8")
    print(f" report written: {out}", flush=True)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", required=True, help="Exact dataset UUID to overlay-replay.")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--target", default=None, help="Must equal --dataset (double opt-in).")
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--report", default=None)
    args = ap.parse_args()
    if args.apply and args.target != args.dataset:
        print("REFUSE: --apply requires --target equal to --dataset (double opt-in).", flush=True)
        return 2
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
