#!/usr/bin/env python3
"""Test what Ladybug node IDs look like vs HTTP API."""
import asyncio, os
os.environ["GRAPH_DATABASE_PROVIDER"] = "ladybug"
from cognee.infrastructure.databases.graph import get_graph_engine

async def test():
    engine = await get_graph_engine()

    # Count total nodes
    try:
        res = list(engine.graph_connection._connection.execute(
            "MATCH (n) RETURN count(*) AS cnt"))
        print(f"Total nodes: {res[0][0]}")
    except Exception as e:
        print(f"Count error: {e}")

    # Count Entity nodes
    try:
        res = list(engine.graph_connection._connection.execute(
            "MATCH (n:Entity) RETURN count(*)"))
        print(f"Entity nodes: {res[0][0]}")
    except Exception as e:
        print(f"Entity count error: {e}")

    # Get first 5 nodes with IDs and labels
    try:
        res = list(engine.graph_connection._connection.execute(
            "MATCH (n) RETURN n.id, n.label LIMIT 5"))
        print("\nFirst 5 nodes:")
        for r in res:
            print(f"  ID={r[0]}, Label={r[1]}")
    except Exception as e:
        print(f"Query error: {e}")

asyncio.run(test())