#!/usr/bin/env python3
"""Minimal probe — print everything to stderr."""
import sys, os, traceback, asyncio
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"

async def main():
    from cognee.infrastructure.databases.graph import get_graph_engine
    engine = await get_graph_engine()
    
    try:
        # Access underlying engine
        inner = engine._engine()
        sys.stderr.write(f"Inner type: {type(inner).__name__}\n")
        sys.stderr.write(f"Has connection: {hasattr(inner, 'connection')}\n")
        
        conn = inner.connection
        sys.stderr.write(f"Conn type: {type(conn).__name__}\n")
        
        res = conn.execute("MATCH (n) RETURN count(*)")
        sys.stderr.write(f"Total nodes: {res[0][0]}\n")
        
        res = conn.execute("MATCH (n:Entity) RETURN count(*)")
        sys.stderr.write(f"Entity nodes: {res[0][0]}\n")
        
        res = conn.execute("MATCH (n:Entity) RETURN n.id, n.label LIMIT 3")
        for row in res:
            sys.stderr.write(f"  Row: id={row[0]}, label={row[1]}\n")
    except Exception:
        sys.stderr.write(f"ERROR: {traceback.format_exc()}\n")

asyncio.run(main())