#!/usr/bin/env python3
"""Quick Entity count — uses Kuzu query directly."""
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
        
        # Fast count queries
        res = await engine.query("MATCH (n:Entity) RETURN count(*)")
        entities = res[0][0] if res else 0
        
        res = await engine.query("MATCH (n) RETURN count(*)")
        total = res[0][0] if res else 0
        
        print(f"Total nodes: {total}")
        print(f"Entity nodes: {entities}")

asyncio.run(main())