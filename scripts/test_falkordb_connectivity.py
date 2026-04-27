"""Connectivity test for the FalkorDB hybrid adapter."""

import asyncio
import sys

from cognee.infrastructure.databases.graph import get_graph_engine

from cognee_community_hybrid_adapter_falkor.register import (
    FalkorDBAdapter,
)


async def main():
    print("=== FalkorDB Connectivity Test ===\n")

    print("[1/4] Registering FalkorDB adapter...")
    print("      OK - adapter registered (FalkorDBAdapter imported)")

    print("[2/4] Getting graph engine...")
    try:
        graph_engine = await get_graph_engine()
        print(f"      OK - got {type(graph_engine).__name__}")
    except Exception as e:
        print(f"      FAIL - get_graph_engine(): {e}")
        sys.exit(1)

    print("[3/4] Checking is_empty()...")
    try:
        empty = await graph_engine.is_empty()
        print(f"      OK - is_empty() = {empty}")
    except Exception as e:
        print(f"      FAIL - is_empty(): {e}")
        sys.exit(1)

    print("[4/4] Running test Cypher query...")
    try:
        result = await graph_engine.query("RETURN 1 AS test", {})
        print(f"      OK - query returned: {result}")
    except Exception as e:
        print(f"      FAIL - query: {e}")
        sys.exit(1)

    print("\n=== All connectivity checks passed ===")


if __name__ == "__main__":
    asyncio.run(main())
