#!/usr/bin/env python3
"""Test: bypass context, set graph_file_path directly."""
import sys, os, asyncio
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
os.environ["GRAPH_FILE_PATH"] = "/app/cognee/.cognee_system/databases/e9a220eb-a20c-4459-bfee-b697f5b2a85b/c56b7913-dc61-5364-8efb-5a0298e47582.lbug"

async def main():
    from cognee.infrastructure.databases.graph.config import get_graph_config
    from cognee.infrastructure.databases.graph import get_graph_engine
    
    # Override graph_file_path
    cfg = get_graph_config()
    sys.stderr.write(f"Default graph_file_path: {cfg.graph_file_path}\n")
    
    # Set it manually before get_graph_engine
    from cognee.infrastructure.databases.graph.get_graph_engine import create_graph_engine
    
    engine = await get_graph_engine()
    
    # Get actual DB path
    if hasattr(engine, '_engine'):
        inner = engine._engine()
        sys.stderr.write(f"Inner: {type(inner).__name__}\n")
        if hasattr(inner, 'db_path'):
            sys.stderr.write(f"DB path: {inner.db_path}\n")
    
    # Try get_graph_data
    nodes, edges = await engine.get_graph_data()
    sys.stderr.write(f"Graph data: {len(nodes)} nodes, {len(edges)} edges\n")
    
    if nodes:
        for node_id, props in nodes[:3]:
            sys.stderr.write(f"  id={node_id}, name={props.get('name','?')}\n")

asyncio.run(main())