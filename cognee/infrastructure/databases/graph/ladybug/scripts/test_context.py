#!/usr/bin/env python3
"""Test: set context → get_graph_data → find steve → extract_node(id)."""
import sys, os, asyncio, traceback
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

OWNER_ID = "e9a220eb-a20c-4459-bfee-b697f5b2a85b"
DATASET_ID = "c56b7913-dc61-5364-8efb-5a0298e47582"

async def main():
    from cognee.context_global_variables import set_database_global_context_variables
    ctx = set_database_global_context_variables(DATASET_ID, OWNER_ID)
    await ctx
    
    from cognee.infrastructure.databases.graph import get_graph_engine
    engine = await get_graph_engine()
    
    sys.stderr.write(f"Engine type: {type(engine).__name__}\n")
    if hasattr(engine, '_engine'):
        inner = engine._engine()
        sys.stderr.write(f"Inner: {type(inner).__name__}\n")
        sys.stderr.write(f"DB path: {inner.db_path}\n")
    
    # Get graph data
    nodes, edges = await engine.get_graph_data()
    sys.stderr.write(f"Graph data: {len(nodes)} nodes, {len(edges)} edges\n")
    
    # Find steve
    for node_id, props in nodes:
        if props.get('name', '').lower() == 'steve':
            sys.stderr.write(f"Found 'steve': id={node_id}, props={props}\n")
            # Now try extract_node with this ID
            extracted = await engine.extract_node(node_id)
            if extracted:
                sys.stderr.write(f"extract_node SUCCESS: {str(extracted)[:200]}\n")
            else:
                sys.stderr.write(f"extract_node FAILED for id={node_id}\n")
            break
    else:
        sys.stderr.write("No 'steve' node found in get_graph_data\n")
    
    # Also try the first entity
    for node_id, props in nodes[:5]:
        sys.stderr.write(f"First node: id={node_id}, name={props.get('name','?')}, type={props.get('type','?')}\n")

asyncio.run(main())