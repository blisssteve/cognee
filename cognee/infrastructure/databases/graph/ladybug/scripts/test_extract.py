#!/usr/bin/env python3
"""Test extract_node through the handle delegation path."""
import sys, os, traceback, asyncio
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

async def main():
    from cognee.infrastructure.databases.graph import get_graph_engine
    engine = await get_graph_engine()
    
    # Test extract_node with a node that should exist
    # Use the HTTP API to find a real node ID first
    import json, urllib.request
    
    url = "http://localhost:8000/api/v1/datasets/c56b7913-dc61-5364-8efb-5a0298e47582/graph"
    req = urllib.request.Request(url, headers={"X-Api-Key": "cognee-admin-key-2026"})
    
    try:
        resp = urllib.request.urlopen(req, timeout=60)
        data = json.loads(resp.read().decode())
    except Exception as e:
        sys.stderr.write(f"HTTP API error: {e}\n")
        return
    
    # Find a 'steve' or 'hermes' entity node
    entity_nodes = [n for n in data.get('nodes', []) if n.get('type') == 'Entity']
    steve_nodes = [n for n in entity_nodes if n.get('label', '').lower() == 'steve']
    
    sys.stderr.write(f"Total entity nodes from API: {len(entity_nodes)}\n")
    sys.stderr.write(f"'steve' nodes from API: {len(steve_nodes)}\n")
    
    if steve_nodes:
        node_id = steve_nodes[0]['id']
        sys.stderr.write(f"Testing extract_node with API id: {node_id}\n")
        
        result = await engine.extract_node(node_id)
        if result:
            sys.stderr.write(f"extract_node SUCCESS: {str(result)[:200]}\n")
        else:
            sys.stderr.write(f"extract_node FAILED: returned None for API-provided ID\n")
        
        # Also try the raw Kuzu query
        try:
            inner = engine._engine()
            lut = inner.graph_dataset_database_handler.get_dataset_lut()
            sys.stderr.write(f"LUT type: {type(lut).__name__}\n")
        except Exception as e:
            sys.stderr.write(f"LUT error: {e}\n")
    else:
        sys.stderr.write("No 'steve' nodes found via API either\n")

asyncio.run(main())