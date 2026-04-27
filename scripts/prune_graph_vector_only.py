"""
Prune graph and vector stores while preserving postgres metadata.

This script wipes the graph database and vector store but PRESERVES:
  - Postgres metadata (datasets, data records, pipeline state)
  - Raw ingestion files

CRITICAL: This does NOT call prune_data(), which would delete raw
ingestion files. It also does NOT set metadata=True, which would
delete postgres records.

Usage:
    python scripts/prune_graph_vector_only.py
"""

import asyncio

from cognee.api.v1.prune import prune


async def main():
    print("=" * 60)
    print("Pruning graph and vector stores ONLY")
    print("=" * 60)
    print()
    print("  graph=True    -> Graph database will be WIPED")
    print("  vector=True   -> Vector store will be WIPED")
    print("  metadata=False -> Postgres metadata PRESERVED (datasets, data, pipeline state)")
    print("  cache=True    -> Caches will be cleared")
    print()
    print("Raw ingestion files are NOT affected (prune_data is NOT called).")
    print()
    print("Starting prune...")

    await prune.prune_system(
        graph=True,
        vector=True,
        metadata=False,
        cache=True,
    )

    print()
    print("Done. Graph and vector stores have been pruned.")
    print("Postgres metadata and raw ingestion files are intact.")


if __name__ == "__main__":
    asyncio.run(main())
