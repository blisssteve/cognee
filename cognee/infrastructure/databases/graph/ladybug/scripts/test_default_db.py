#!/usr/bin/env python3
"""
Direct Ladybug/Kuzu dedup — bypass Cognee's context/config.
Opens the Kuzu database file directly from the Docker volume.
"""
import sys, os, asyncio, json, traceback

# The actual Kuzu DB is stored at this path inside the container
# It's a file at /data/ladybug/cognee_graph_ladybug (which is a Kuzu-SERIALIZED database)
KUZU_DB_FILE = "/data/ladybug/cognee_graph_ladybug"

async def main():
    os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
    
    from cognee.infrastructure.databases.graph import get_graph_engine
    from cognee.infrastructure.databases.graph.config import get_graph_config
    
    # First, let's see what config the API server ACTUALLY uses
    cfg = get_graph_config()
    sys.stderr.write(f"Config graph_file_path: {cfg.graph_file_path}\n")
    
    # The issue is that graph_file_path = /data/ladybug/cognee_graph_ladybug (a file, not a dir)
    # But Kuzu expects a directory. Let me check if it's a Kuzu serialized file
    # by trying to use it

    # Let me try using the graph engine WITHOUT overriding graph_file_path
    engine = await get_graph_engine()
    
    inner = engine._engine()
    sys.stderr.write(f"Inner type: {type(inner).__name__}\n")
    if hasattr(inner, 'db_path'):
        sys.stderr.write(f"Inner db_path: {inner.db_path}\n")
    
    nodes, edges = await engine.get_graph_data()
    sys.stderr.write(f"get_graph_data: {len(nodes)} nodes, {len(edges)} edges\n")
    
    if nodes:
        for node_id, props in nodes[:3]:
            sys.stderr.write(f"  id={node_id}, name={props.get('name','?')}, type={props.get('type','?')}\n")
    else:
        sys.stderr.write("No nodes — maybe wrong database\n")
        # Check what .lbug files are in the root db path
        kub_dir = os.path.dirname(cfg.graph_file_path)
        sys.stderr.write(f"DB dir: {kub_dir}\n")
        if os.path.exists(kub_dir):
            for f in os.listdir(kub_dir):
                sys.stderr.write(f"  {f}\n")

asyncio.run(main())