#!/usr/bin/env python3
"""Probe Kuzu DB from inside container to understand node storage."""
import asyncio, os, json
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
from cognee.infrastructure.databases.graph import get_graph_engine

async def test():
    engine = await get_graph_engine()
    
    # Try Kuzu raw queries through the connection object
    from cognee.infrastructure.databases.graph.kuzu.subprocess.proxy import RemoteKuzuConnection
    
    if hasattr(engine, 'connection') and engine.connection:
        conn = engine.connection
        print(f"Connection type: {type(conn).__name__}")
        
        # List all node table names
        try:
            res = await conn.execute("CALL show_tables() RETURN *")
            print("\n=== Tables ===")
            for row in res:
                print(f"  {row}")
        except Exception as e:
            print(f"show_tables error: {e}")
        
        # Count nodes per label
        try:
            res = await conn.execute("MATCH (n) RETURN labels(n) AS labels, count(*) AS cnt GROUP BY labels(n) ORDER BY cnt DESC LIMIT 10")
            print("\n=== Node labels ===")
            for row in res:
                print(f"  {row}")
        except Exception as e:
            print(f"labels query error: {e}")
        
        # Try to find Entity nodes with label property
        try:
            res = await conn.execute("MATCH (n:Entity) RETURN n.id, n.label LIMIT 10")
            print("\n=== Entity nodes (first 10) ===")
            for row in res:
                print(f"  {row}")
        except Exception as e:
            print(f"Entity query error: {e}")
        
        # Try to count Entity nodes
        try:
            res = await conn.execute("MATCH (n:Entity) RETURN count(*)")
            print(f"\nTotal Entity nodes: {res[0][0] if res else 'N/A'}")
        except Exception as e:
            print(f"Entity count error: {e}")
        
        # Find steve
        try:
            res = await conn.execute("MATCH (n:Entity) WHERE n.label = 'steve' RETURN n.id, n.label LIMIT 5")
            print(f"\n=== 'steve' entities: ===")
            for row in res:
                print(f"  {row}")
        except Exception as e:
            print(f"steve query error: {e}")

asyncio.run(test())