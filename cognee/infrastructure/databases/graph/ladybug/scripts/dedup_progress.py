#!/usr/bin/env python3
"""Check graph progress during merge."""
import sys, os, asyncio
from uuid import UUID
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

async def main():
    from cognee.context_global_variables import set_database_global_context_variables
    from cognee.infrastructure.databases.graph import get_graph_engine
    
    async with set_database_global_context_variables(
        UUID("c56b7913-dc61-5364-8efb-5a0298e47582"),
        UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
    ):
        engine = await get_graph_engine()
        nodes, edges = await engine.get_graph_data()
        entities = [n for n in nodes if n[1].get("type") == "Entity"]
        print(f"Total nodes: {len(nodes)}")
        print(f"Total edges: {len(edges)}")
        print(f"Entity nodes: {len(entities)}")

asyncio.run(main())