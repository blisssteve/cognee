"""List existing datasets from postgres metadata for re-cognify planning."""
import asyncio
import cognee

async def main():
    from cognee.infrastructure.databases.relational import get_relational_engine
    db = await get_relational_engine()

    try:
        datasets = await db.execute_query("SELECT name FROM dataset")
        print(f"Found {len(datasets)} datasets in postgres:")
        for d in datasets:
            name = d if isinstance(d, str) else list(d.values())[0]
            profile = map_to_profile(name)
            print(f"  - {name} -> profile: {profile}")
    except Exception as e:
        print(f"Error querying datasets: {e}")
        print("(This may mean the relational DB is empty or not yet migrated)")


def map_to_profile(dataset_name: str) -> str:
    """Map dataset name to ontology profile."""
    name = dataset_name.lower()
    if any(kw in name for kw in ["vet", "clinical", "equine", "canine", "medical"]):
        return "vet_clinical"
    elif any(kw in name for kw in ["gsv", "gray", "business", "invoice", "ezyvet"]):
        return "gsv_business"
    elif any(kw in name for kw in ["project", "task", "asana", "decision"]):
        return "project_ops"
    elif any(kw in name for kw in ["infra", "docker", "dokploy", "deploy", "server"]):
        return "infrastructure"
    return "personal_second_brain"


if __name__ == "__main__":
    asyncio.run(main())
