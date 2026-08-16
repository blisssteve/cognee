#!/usr/bin/env python3
"""Simple test — write to stderr to survive log filtering."""
import sys, os, asyncio
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
from cognee.infrastructure.databases.graph import get_graph_engine

async def main():
    engine = await get_graph_engine()
    sys.stderr.write(f"Engine type: {type(engine).__name__}\n")
    sys.stderr.write(f"Has connection: {hasattr(engine, 'connection')}\n")
    
    if hasattr(engine, 'connection') and engine.connection:
        conn = engine.connection
        sys.stderr.write(f"Connection type: {type(conn).__name__}\n")
        
        try:
            res = conn.execute("MATCH (n:Entity) RETURN count(*)")
            sys.stderr.write(f"Entity count: {res[0][0] if res else 'None'}\n")
        except Exception as e:
            sys.stderr.write(f"Entity count error: {e}\n")
        
        try:
            res = conn.execute("MATCH (n:Entity) RETURN n.id, n.label LIMIT 3")
            for row in res:
                sys.stderr.write(f"  Row: {row}\n")
        except Exception as e:
            sys.stderr.write(f"Entity query error: {e}\n")

asyncio.run(main())