#!/usr/bin/env python3
"""
Dedup Merge Executor — merges duplicate Entity nodes in Ladybug.

SAFETY: This script DELETES nodes and creates new edges.
Always run with --dry-run first to review the plan.
Stop the Cognee API container before running this for real.

Usage:
  # Stop API first:
  docker compose stop cognee

  # Dry run (read-only):
  docker exec cognee bash -c 'cd /app && \
    GRAPH_DATABASE_PROVIDER=ladybug python3 scripts/dedup_merge.py --plan /tmp/plan.json --dry-run'

  # Execute merge:
  docker exec cognee bash -c 'cd /app && \
    GRAPH_DATABASE_PROVIDER=ladybug python3 scripts/dedup_merge.py --plan /tmp/plan.json --execute'

  # Restart API:
  docker compose start cognee

  # Verify:
  python3 scripts/dedup_survey.py
"""

import json
import argparse
import os
import sys
import datetime
import asyncio
from uuid import UUID


def load_plan(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


async def execute_merge(plan: dict, dry_run: bool = False, owner_id: str = None):
    """Execute the merge plan against the Ladybug graph engine."""
    # Must set these BEFORE importing cognee
    os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

    dataset_id = plan.get("dataset_id")
    if isinstance(dataset_id, str):
        dataset_id = UUID(dataset_id)
    if not owner_id:
        # Default: blissy48@emeraldvet.com (canonical main_dataset owner)
        owner_id = "e9a220eb-a20c-4459-bfee-b697f5b2a85b"
    if isinstance(owner_id, str):
        owner_id = UUID(owner_id)

    from cognee.context_global_variables import set_database_global_context_variables
    from cognee.infrastructure.databases.graph import get_graph_engine

    async with set_database_global_context_variables(dataset_id, owner_id):
        engine = await get_graph_engine()

    merge_groups = plan.get("merge_groups", [])
    merge_log = {
        "executed_at": datetime.datetime.utcnow().isoformat() + "Z",
        "dataset_id": plan.get("dataset_id"),
        "dry_run": dry_run,
        "operations": [],
        "errors": [],
    }

    total_deleted = 0
    total_edges_redirected = 0

    for group_idx, group in enumerate(merge_groups):
        label = group["label"]
        canonical_id = group["canonical_id"]
        dup_ids = group["duplicate_ids"]
        category = group.get("category", "Unknown")

        print(f"\n[{group_idx + 1}/{len(merge_groups)}] Processing '{label}' "
              f"({len(dup_ids)} duplicates, category: {category})")

        if dry_run:
            # Verify canonical node exists
            node = await engine.extract_node(canonical_id)
            if node:
                print(f"  Canonical: {canonical_id[:20]}... OK")
            else:
                print(f"  WARNING: Canonical {canonical_id[:20]}... not found!")
            for dup_id in dup_ids:
                dup = await engine.extract_node(dup_id)
                if dup:
                    edges = await engine.get_edges(dup_id)
                    print(f"  Would delete: {dup_id[:20]}... ({len(edges)} edges to redirect)")
                else:
                    print(f"  SKIP: {dup_id[:20]}... already gone")
            continue

        # --- REAL EXECUTION ---
        operation = {
            "label": label,
            "canonical_id": canonical_id,
            "duplicate_ids": dup_ids,
        }

        # Track edges already present on canonical (to avoid duplication)
        canonical_edges = await engine.get_edges(canonical_id)
        existing_edge_pairs = set()
        for src, rel_name, tgt in canonical_edges:
            src_id = src.get("id", "") if isinstance(src, dict) else ""
            tgt_id = tgt.get("id", "") if isinstance(tgt, dict) else ""
            if src_id:
                existing_edge_pairs.add((src_id, rel_name, tgt_id))

        dup_ids_processed = []
        for dup_id in dup_ids:
            try:
                dup_edges = await engine.get_edges(dup_id)
                edges_redirected = 0

                for src, rel_name, tgt in dup_edges:
                    src_id = src.get("id", "") if isinstance(src, dict) else ""
                    tgt_id = tgt.get("id", "") if isinstance(tgt, dict) else ""

                    if src_id == dup_id and tgt_id:
                        # Edge: duplicate -> target => canonical -> target
                        edge_key = (canonical_id, rel_name, tgt_id)
                        if edge_key not in existing_edge_pairs:
                            await engine.add_edge(
                                str(canonical_id), str(tgt_id),
                                str(rel_name), {}
                            )
                            edges_redirected += 1
                            existing_edge_pairs.add(edge_key)
                    elif tgt_id == dup_id and src_id:
                        # Edge: source -> duplicate => source -> canonical
                        edge_key = (src_id, rel_name, canonical_id)
                        if edge_key not in existing_edge_pairs:
                            await engine.add_edge(
                                str(src_id), str(canonical_id),
                                str(rel_name), {}
                            )
                            edges_redirected += 1
                            existing_edge_pairs.add(edge_key)

                # Delete duplicate (DETACH DELETE removes remaining edges)
                await engine.delete_node(dup_id)
                dup_ids_processed.append(dup_id)
                total_edges_redirected += edges_redirected
                total_deleted += 1

            except Exception as e:
                err_msg = f"Failed on {dup_id[:20]}... for '{label}': {e}"
                print(f"  ERROR: {err_msg}")
                merge_log["errors"].append(err_msg)

        # Checkpoint after each group for WAL durability
        await engine.checkpoint()

        operation["edges_redirected"] = total_edges_redirected
        operation["nodes_deleted"] = total_deleted
        merge_log["operations"].append(operation)

        print(f"  Deleted: {len(dup_ids_processed)}, Edges redirected: {total_edges_redirected}")

    # Final checkpoint
    await engine.checkpoint()

    merge_log["total_nodes_deleted"] = total_deleted
    merge_log["total_edges_redirected"] = total_edges_redirected
    merge_log["status"] = "completed_with_errors" if merge_log["errors"] else "completed"

    print(f"\n{'='*60}")
    print(f"MERGE COMPLETE")
    print(f"{'='*60}")
    print(f"  Groups processed: {len(merge_groups)}")
    print(f"  Nodes deleted:    {total_deleted}")
    print(f"  Edges redirected: {total_edges_redirected}")
    print(f"  Errors:           {len(merge_log['errors'])}")

    return merge_log


async def main():
    parser = argparse.ArgumentParser(description="Execute dedup merge against Ladybug")
    parser.add_argument("--plan", required=True, help="Path to merge plan JSON")
    parser.add_argument("--dry-run", action="store_true", help="Read-only verification")
    parser.add_argument("--execute", action="store_true", help="Apply the merge")
    parser.add_argument("--log", help="Path to save merge log (default: auto)")
    parser.add_argument("--owner-id", help="Dataset owner UUID (default: canonical main_dataset owner)")
    args = parser.parse_args()

    if not args.dry_run and not args.execute:
        print("ERROR: Must specify --dry-run or --execute")
        sys.exit(1)

    if not os.path.exists(args.plan):
        print(f"ERROR: Plan file not found: {args.plan}")
        sys.exit(1)

    plan = load_plan(args.plan)
    is_dry_run = args.dry_run

    print(f"Loading merge plan: {args.plan}")
    print(f"Groups: {len(plan.get('merge_groups', []))}")
    print(f"Dry run: {is_dry_run}")

    merge_log = await execute_merge(plan, dry_run=is_dry_run, owner_id=args.owner_id)

    ts = datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%S')
    log_path = args.log or f"/tmp/merge_log_{ts}.json"
    with open(log_path, "w") as f:
        json.dump(merge_log, f, indent=2, default=str)
    print(f"\nMerge log saved to: {log_path}")

    if is_dry_run:
        print("\nThis was a DRY RUN. No changes were made.")
        print("Run with --execute to apply the merge.")
    else:
        print("\nMerge executed. Restart the Cognee API and verify.")


if __name__ == "__main__":
    asyncio.run(main())