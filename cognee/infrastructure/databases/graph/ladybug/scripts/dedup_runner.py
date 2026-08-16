#!/usr/bin/env python3
"""
Dedup merge runner — handles both DELETE and MERGE plans.
Usage: python3 dedup_runner.py <plan_path> <delete|merge> [owner_id]
"""
import sys, os, json, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
OWNER_ID_DEFAULT = "e9a220eb-a20c-4459-bfee-b697f5b2a85b"
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")

async def main():
    plan_path = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "delete"
    owner_id_str = sys.argv[3] if len(sys.argv) > 3 else OWNER_ID_DEFAULT
    owner_id = UUID(owner_id_str)
    
    with open(plan_path) as f:
        plan = json.load(f)
    
    groups = plan.get("merge_groups", [])
    is_delete = (mode == "delete")
    print(f"Loaded {len(groups)} groups, mode={'DELETE' if is_delete else 'MERGE'}")
    sys.stdout.flush()
    
    from cognee.context_global_variables import set_database_global_context_variables
    
    async with set_database_global_context_variables(DATASET_ID, owner_id):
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
                    # Just delete duplicates — noise entities
                    for dup_id in dup_ids:
                        try:
                            await engine.delete_node(dup_id)
                            deleted += 1
                        except Exception:
                            pass
                else:
                    # Redirect edges then delete
                    for dup_id in dup_ids:
                        try:
                            # Get edges FROM duplicate
                            edges_from = await engine.query(
                                "MATCH (dup:Node)-[r]->(target:Node) "
                                "WHERE dup.id = $dup_id AND target.id <> $dup_id "
                                "RETURN target.id, r.relationship_name",
                                {"dup_id": dup_id}
                            )
                            for row in edges_from:
                                try:
                                    await engine.add_edge(
                                        str(canonical_id), str(row[0]), str(row[1]), {}
                                    )
                                except Exception:
                                    pass
                            
                            # Get edges TO duplicate
                            edges_to = await engine.query(
                                "MATCH (source:Node)-[r]->(dup:Node) "
                                "WHERE dup.id = $dup_id AND source.id <> $dup_id "
                                "RETURN source.id, r.relationship_name",
                                {"dup_id": dup_id}
                            )
                            for row in edges_to:
                                try:
                                    await engine.add_edge(
                                        str(row[0]), str(canonical_id), str(row[1]), {}
                                    )
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        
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
    if len(sys.argv) < 2:
        print("Usage: python3 dedup_runner.py <plan.json> <delete|merge> [owner_id]")
        sys.exit(1)
    asyncio.run(main())