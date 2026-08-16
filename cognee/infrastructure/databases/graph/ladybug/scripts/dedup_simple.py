#!/usr/bin/env python3
"""
Simplified dedup — just delete all duplicate nodes.
For noise (A/C): just delete everything, no edge redirection needed.
For entities (B/D): use LadybugAdapter.add_edge + delete_node.
"""
import sys, os, json, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

# Canonical main_dataset
OWNER_ID = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")

PLAN_PATH = "/home/steve/cognee/data/merge_plan_delete.json"
IS_DELETE_PLAN = True  # True = A+C noise, just delete; False = B+D, merge

async def main():
    with open(PLAN_PATH) as f:
        plan = json.load(f)

    groups = plan.get("merge_groups", [])
    print(f"Loaded {len(groups)} groups")

    from cognee.context_global_variables import set_database_global_context_variables

    async with set_database_global_context_variables(DATASET_ID, OWNER_ID):
        from cognee.infrastructure.databases.graph import get_graph_engine
        engine = await get_graph_engine()

        for idx, group in enumerate(groups):
            label = group["label"]
            canonical_id = group["canonical_id"]
            dup_ids = group["duplicate_ids"]
            category = group.get("category", "Unknown")
            
            print(f"[{idx+1}/{len(groups)}] {label} ({len(dup_ids)} dupes) [{category}]")
            sys.stdout.flush()

            try:
                deleted = 0
                
                # For noise (A/C): just delete all duplicates. The canonical
                # node stays but that's fine — it's a single node.
                # For entity merge (B/D): redirect edges then delete.
                if IS_DELETE_PLAN:
                    # Just delete duplicates — no edge redirection
                    for dup_id in dup_ids:
                        try:
                            await engine.delete_node(dup_id)
                            deleted += 1
                        except Exception:
                            pass  # Already gone
                else:
                    # Redirect edges from each duplicate to canonical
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
                            pass  # Already gone
                        
                        try:
                            await engine.delete_node(dup_id)
                            deleted += 1
                        except Exception:
                            pass
                
                await engine.checkpoint()
                print(f"  Deleted: {deleted}")
                sys.stdout.flush()

            except Exception as e:
                print(f"  ERROR: {e}")
                traceback.print_exc()
                sys.stdout.flush()

        print(f"\n{'='*60}")
        print(f"COMPLETE: {len(groups)} groups processed")

asyncio.run(main())