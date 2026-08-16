#!/usr/bin/env python3
"""Probe Kuzu DB from inside container — sync execute."""
import asyncio, os, sys
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
from cognee.infrastructure.databases.graph import get_graph_engine

async def test():
    engine = await get_graph_engine()
    
    conn = engine.connection
    if not conn:
        print("No connection object available")
        return
    
    # Count entity nodes
    res = conn.execute("MATCH (n:Entity) RETURN count(*)")
    print(f"Entity count: {res[0][0] if res else 0}")
    
    # Try labels
    res = conn.execute("MATCH (n) RETURN labels(n) AS labels, count(*) AS cnt GROUP BY labels(n) ORDER BY cnt DESC LIMIT 10")
    print("\nNode labels distribution:")
    for row in res:
        print(f"  {row}")
    
    # First 5 Entities
    res = conn.execute("MATCH (n:Entity) RETURN n.id, n.label LIMIT 5")
    print("\nFirst 5 Entity nodes:")
    for row in res:
        print(f"  {row}")
    
    # Find steve
    res = conn.execute("MATCH (n:Entity) WHERE n.label = 'steve' RETURN n.id, n.label, n.description LIMIT 3")
    print("\n'steve' entities:")
    for row in res:
        print(f"  {row}")
    
    # Show all node table names
    res = conn.execute("CALL show_tables() RETURN *")
    print("\nAll tables:")
    for row in res:
        print(f"  {row}")

asyncio.run(test())