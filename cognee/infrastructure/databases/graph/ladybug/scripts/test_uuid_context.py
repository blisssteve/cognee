#!/usr/bin/env python3
"""Test: pass UUID objects to set_database_global_context_variables."""
import sys, os, asyncio
from uuid import UUID
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

OWNER_ID = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
DATASET_ID = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")

async def main():
    from cognee.context_global_variables import set_database_global_context_variables
    
    async with set_database_global_context_variables(DATASET_ID, OWNER_ID):
        from cognee.infrastructure.databases.graph import get_graph_engine
        engine = await get_graph_engine()
        
        inner = engine._engine()
        sys.stderr.write(f"Inner: {type(inner).__name__}\n")
        if hasattr(inner, 'db_path'):
            sys.stderr.write(f"DB path: {inner.db_path}\n")
        
        nodes, edges = await engine.get_graph_data()
        sys.stderr.write(f"get_graph_data: {len(nodes)} nodes, {len(edges)} edges\n")
        
        if nodes:
            # Count Entity nodes
            entity_count = sum(1 for _, p in nodes if p.get('type') == 'Entity')
            sys.stderr.write(f"Entity nodes: {entity_count}\n")
            for node_id, props in nodes[:3]:
                sys.stderr.write(f"  id={node_id}, name={props.get('name','?')}, type={props.get('type','?')}\n")

asyncio.run(main())