#!/usr/bin/env python3
"""Look up dataset owner and verify graph context works."""
import sys, os, asyncio

# Set DB env for Cognee
os.environ["DB_HOST"] = "postgres"

from cognee.infrastructure.databases.relational import get_relational_engine

# Not async
engine = get_relational_engine()

rows = list(engine.db_type._connection.execute(
    "SELECT id, name, owner_id FROM datasets WHERE name = 'main_dataset'"
))
for row in rows:
    print(f"dataset_id={row[0]}, name={row[1]}, owner_id={row[2]}")

rows2 = list(engine.db_type._connection.execute(
    "SELECT id, email FROM users LIMIT 5"
))
for row in rows2:
    print(f"user_id={row[0]}, email={row[1]}")