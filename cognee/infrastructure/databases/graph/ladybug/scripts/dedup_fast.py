#!/usr/bin/env python3
"""
Efficient Kuzu dedup merge — batch queries per group, one checkpoint per batch.
"""
import sys, os, json, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

OWNER_ID = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")

async def main():
    plan_path = sys.argv[1]
    with open(plan_path) as f:
        plan = json.load(f)
    
    groups = plan.get("merge_groups", [])
    is_delete = (len(sys.argv) > 2 and sys.argv[2] == "delete")
    print(f"Loaded {len(groups)} groups, mode={'DELETE' if is_delete else 'MERGE'}")
    sys.stdout.flush()
    
    from cognee.context_global_variables import set_database_global_context_variables
    
    async with set_database_global_context_variables(DATASET_ID, OWNER_ID):
        from cognee.infrastructure.databases.graph import get_graph_engine
        engine = await get_graph_engine()
        total_deleted = 0
        
        for idx, group in enumerate(groups):
            label = group["label"]
            canonical_id = group["canonical_id"]
            dup_ids = group["duplicate_ids"]
            
            print(f"[{idx+1}/{len(groups)}] {label} ({len(dup_ids)} dupes)")
            sys.stdout.flush()
            
            try:
                deleted = 0
                
                if is_delete:
                    for dup_id in dup_ids:
                        try:
                            await engine.delete_node(dup_id)
                            deleted += 1
                        except Exception:
                            pass
                else:
                    # BATCH: get ALL edges in one query per direction
                    dup_ids_list = dup_ids
                    
                    # Get all outgoing edges from any duplicate
                    try:
                        from_edges = await engine.query(
                            "MATCH (dup:Node)-[r]->(target:Node) "
                            "WHERE dup.id IN $dup_ids AND target.id <> dup.id "
                            "RETURN target.id, r.relationship_name, COUNT(*) AS cnt",
                            {"dup_ids": dup_ids_list}
                        )
                        for row in from_edges:
                            try:
                                await engine.add_edge(
                                    str(canonical_id), str(row[0]), str(row[1]), {}
                                )
                            except Exception:
                                pass
                    except Exception as e:
                        print(f"  FROM query error: {e}")
                    
                    # Get all incoming edges to any duplicate
                    try:
                        to_edges = await engine.query(
                            "MATCH (source:Node)-[r]->(dup:Node) "
                            "WHERE dup.id IN $dup_ids AND source.id <> dup.id "
                            "RETURN source.id, r.relationship_name, COUNT(*) AS cnt",
                            {"dup_ids": dup_ids_list}
                        )
                        for row in to_edges:
                            try:
                                await engine.add_edge(
                                    str(row[0]), str(canonical_id), str(row[1]), {}
                                )
                            except Exception:
                                pass
                    except Exception as e:
                        print(f"  TO query error: {e}")
                    
                    # Delete all duplicates
                    for dup_id in dup_ids:
                        try:
                            await engine.delete_node(dup_id)
                            deleted += 1
                        except Exception:
                            pass
                
                await engine.checkpoint()
                total_deleted += deleted
                print(f"  Deleted: {deleted} (total: {total_deleted})")
                sys.stdout.flush()
                
            except Exception as e:
                print(f"  ERROR: {e}")
                traceback.print_exc()
                sys.stdout.flush()
        
        print(f"\n{'='*60}")
        print(f"COMPLETE: {len(groups)} groups, {total_deleted} nodes deleted")

if __name__ == "__main__":
    asyncio.run(main())