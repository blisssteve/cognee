#!/usr/bin/env python3
"""Minimal execution test — just first 3 groups."""
import sys, os, asyncio, traceback
from uuid import UUID

os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

async def test():
    from cognee.context_global_variables import set_database_global_context_variables
    from cognee.infrastructure.databases.graph import get_graph_engine
    
    dataset_id = UUID("c56b7913-dc61-5364-8efb-5a0298e47582")
    owner_id = UUID("e9a220eb-a20c-4459-bfee-b697f5b2a85b")
    
    async with set_database_global_context_variables(dataset_id, owner_id):
        sys.stderr.write("Context set, getting engine...\n")
        engine = await get_graph_engine()
        sys.stderr.write(f"Engine: {type(engine).__name__}\n")
        
        # Test: try to extract a known node
        node = await engine.extract_node("e68e8e1e-a49c-5ee6-8d87-479ce9c7339d")
        sys.stderr.write(f"extract_node result: {node}\n")
        
        sys.stderr.write("Test completed successfully\n")

asyncio.run(test())