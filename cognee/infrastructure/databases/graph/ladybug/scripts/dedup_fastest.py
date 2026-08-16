#!/usr/bin/env python3
"""
Ultra-fast dedup — runs via docker exec into the running API container.
Uses the engine's delete_node only (DETACH DELETE in Kuzu).
"""
import sys, os, json, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

OWNER_ID = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")

async def main():
    plan_path = "/home/steve/cognee/data/merge_plan_merge.json"
    with open(plan_path) as f:
        plan = json.load(f)
    
    all_groups = plan.get("merge_groups", [])
    print(f"Loaded {len(all_groups)} groups")
    sys.stdout.flush()
    
    from cognee.context_global_variables import set_database_global_context_variables
    from cognee.infrastructure.databases.graph import get_graph_engine
    
    async with set_database_global_context_variables(DATASET_ID, OWNER_ID):
        engine = await get_graph_engine()
        total_deleted = 0
        
        for idx, group in enumerate(all_groups):
            label = group["label"]
            dup_ids = group["duplicate_ids"]
            
            deleted = 0
            for dup_id in dup_ids:
                try:
                    await engine.delete_node(dup_id)
                    deleted += 1
                    total_deleted += 1
                except Exception:
                    pass
            
            await engine.checkpoint()
            print(f"[{idx+1}/{len(all_groups)}] {label}: deleted {deleted}")
            sys.stdout.flush()
        
        print(f"\n{'='*60}")
        print(f"COMPLETE: {total_deleted} nodes deleted from {len(all_groups)} groups")

asyncio.run(main())