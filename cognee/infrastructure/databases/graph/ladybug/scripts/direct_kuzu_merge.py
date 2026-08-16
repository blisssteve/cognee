#!/usr/bin/env python3
"""
Direct Kuzu dedup merge — bypasses the LadybugAdapter high-level API.
Runs as a single sequential Cypher script inside the container.
"""
import sys, os, json, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
OS_ENVIRON = os.environ

OWNER_ID = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")
PLAN_PATH = "/home/steve/cognee/data/merge_plan_delete.json"

async def main():
    # Load plan
    with open(PLAN_PATH) as f:
        plan = json.load(f)

    merge_groups = plan.get("merge_groups", [])
    print(f"Loaded {len(merge_groups)} groups")

    from cognee.context_global_variables import set_database_global_context_variables

    async with set_database_global_context_variables(DATASET_ID, OWNER_ID):
        from cognee.infrastructure.databases.graph import get_graph_engine
        engine = await get_graph_engine()
        
        # Access the Kuzu connection directly through the handle
        inner = engine._engine()
        
        # For shared_ladybug_lock mode, we need to use engine.query()
        # which goes through the LadybugAdapter's query() method
        # This handles the subprocess proxy correctly
        
        total_deleted = 0
        total_edges = 0
        
        for idx, group in enumerate(merge_groups):
            label = group["label"]
            canonical_id = group["canonical_id"]
            dup_ids = group["duplicate_ids"]
            
            print(f"[{idx+1}/{len(merge_groups)}] {label} ({len(dup_ids)} dupes)")
            sys.stdout.flush()
            
            try:
                # Step 1: Get all edges from duplicate nodes to canonical
                for dup_id in dup_ids:
                    # Get edges FROM duplicate
                    edges_from = await engine.query("""
                        MATCH (dup:Node)-[r]->(target:Node)
                        WHERE dup.id = $dup_id AND target.id != $dup_id
                        RETURN target.id, r.relationship_name
                    """, {"dup_id": dup_id})
                    
                    for row in edges_from:
                        target_id = row[0]
                        rel_name = row[1]
                        # Create edge: canonical -> target
                        try:
                            await engine.add_edge(str(canonical_id), str(target_id), str(rel_name), {})
                            total_edges += 1
                        except Exception:
                            pass  # Edge may already exist
                    
                    # Get edges TO duplicate
                    edges_to = await engine.query("""
                        MATCH (source:Node)-[r]->(dup:Node)
                        WHERE dup.id = $dup_id AND source.id != $dup_id
                        RETURN source.id, r.relationship_name
                    """, {"dup_id": dup_id})
                    
                    for row in edges_to:
                        source_id = row[0]
                        rel_name = row[1]
                        try:
                            await engine.add_edge(str(source_id), str(canonical_id), str(rel_name), {})
                            total_edges += 1
                        except Exception:
                            pass
                    
                    # Delete duplicate
                    await engine.delete_node(dup_id)
                    total_deleted += 1
                
                # Checkpoint WAL
                await engine.checkpoint()
                print(f"  Deleted: {len(dup_ids)}, Edges redirected: {total_edges}")
                sys.stdout.flush()
                
            except Exception as e:
                print(f"  ERROR on '{label}': {e}")
                traceback.print_exc()
                sys.stdout.flush()
                continue
        
        print(f"\n{'='*60}")
        print(f"DELETE PLAN COMPLETE")
        print(f"{'='*60}")
        print(f"Groups: {len(merge_groups)}")
        print(f"Nodes deleted: {total_deleted}")
        print(f"Edges redirected: {total_edges}")

asyncio.run(main())