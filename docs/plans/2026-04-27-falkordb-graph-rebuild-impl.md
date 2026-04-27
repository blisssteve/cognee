# FalkorDB Graph Rebuild — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace Neo4j + LanceDB with FalkorDB as unified graph+vector store, configure constrained extraction using custom graph models and ontology profiles, and rebuild the knowledge graph from existing ingestion data.

**Architecture:** FalkorDB serves as both graph and vector engine via `cognee-community-hybrid-adapter-falkor`. Extraction is constrained through Pydantic DataPoint schemas (custom graph models) and OWL ontologies (RDFLibOntologyResolver). Existing postgres metadata and raw ingestion files are preserved; only graph+vector stores are wiped.

**Tech Stack:** FalkorDB (Docker), cognee-community-hybrid-adapter-falkor, RDFLib, Pydantic, Cognee `remember()` API

---

## Task 1: Install FalkorDB community adapter

**Files:**
- Modify: `pyproject.toml` (add dependency)
- Read: `cognee/infrastructure/databases/graph/get_graph_engine.py` (adapter registry)

**Step 1: Install the adapter package**

```bash
cd /home/steve/cognee && source .venv/bin/activate
uv pip install cognee-community-hybrid-adapter-falkor
```

**Step 2: Verify the package installed and exports `register`**

```bash
python -c "from cognee_community_hybrid_adapter_falkor import register; print('OK')"
```

Expected: `OK`

**Step 3: Commit**

```bash
git add -A && git commit -m "chore: install cognee-community-hybrid-adapter-falkor"
```

---

## Task 2: Configure .env for FalkorDB

**Files:**
- Modify: `.env` (FalkorDB config, disable Neo4j/LanceDB)

**Step 1: Add FalkorDB config block to .env**

Add/replace these lines in `.env`:

```env
# ── FalkorDB (unified graph + vector) ──
GRAPH_DATABASE_PROVIDER="falkor"
GRAPH_DATABASE_URL="localhost"
GRAPH_DATABASE_PORT="6379"
GRAPH_DATASET_DATABASE_HANDLER="falkor_graph_local"

VECTOR_DB_PROVIDER="falkor"
VECTOR_DB_URL="localhost"
VECTOR_DB_PORT="6379"
VECTOR_DATASET_DATABASE_HANDLER="falkor_vector_local"
```

Comment out or remove the old Neo4j and LanceDB config lines.

**Step 2: Verify Cognee picks up the config**

```bash
python -c "
from cognee.infrastructure.databases.graph.config import get_graph_config
from cognee.infrastructure.databases.vector.config import get_vectordb_config
gc = get_graph_config()
vc = get_vectordb_config()
print(f'Graph provider: {gc.graph_database_provider}')
print(f'Vector provider: {vc.vector_db_provider}')
"
```

Expected: `Graph provider: falkor` and `Vector provider: falkor`

**Step 3: Commit**

```bash
git add .env && git commit -m "chore: configure FalkorDB as graph+vector provider in .env"
```

---

## Task 3: Bring up FalkorDB containers

**Files:**
- Read: `docker-compose.yml` (already updated)

**Step 1: Pull FalkorDB images**

```bash
docker compose pull falkordb falkordb-mcp
```

**Step 2: Start FalkorDB and postgres (don't start full stack yet)**

```bash
docker compose up -d falkordb postgres
```

**Step 3: Wait for healthcheck and verify**

```bash
docker compose ps falkordb
docker exec falkordb-server redis-cli -a falkordb ping
```

Expected: `PONG`

**Step 4: Start FalkorDB MCP server**

```bash
docker compose up -d falkordb-mcp
```

**Step 5: Verify MCP server is responding**

```bash
curl -s http://localhost:3001/health || curl -s http://localhost:3001/ | head -5
```

Expected: some response (HTTP 200 or MCP protocol response)

---

## Task 4: Register adapter and test connectivity

**Files:**
- Create: `scripts/test_falkordb_connectivity.py`

**Step 1: Write a connectivity test script**

```python
"""Quick test that Cognee can connect to FalkorDB."""
import asyncio
import cognee
from cognee_community_hybrid_adapter_falkor import register

register()  # Register the FalkorDB adapter with Cognee

async def main():
    from cognee.infrastructure.databases.graph import get_graph_engine
    graph_engine = await get_graph_engine()
    is_empty = await graph_engine.is_empty()
    print(f"Connected to FalkorDB. Is empty: {is_empty}")

asyncio.run(main())
```

**Step 2: Run it**

```bash
cd /home/steve/cognee && python scripts/test_falkordb_connectivity.py
```

Expected: `Connected to FalkorDB. Is empty: True`

**Step 3: Commit**

```bash
git add scripts/test_falkordb_connectivity.py && git commit -m "chore: add FalkorDB connectivity test script"
```

---

## Task 5: Prune old graph + vector stores (preserve metadata)

**Files:**
- Create: `scripts/prune_graph_vector_only.py`

**Step 1: Write the prune script**

```python
"""Prune graph + vector stores only. Preserves postgres metadata and raw files."""
import asyncio
import cognee

async def main():
    print("Pruning graph + vector stores (keeping metadata + raw files)...")
    await cognee.prune.prune_system(
        graph=True,
        vector=True,
        metadata=False,  # DO NOT delete postgres records
        cache=True,
    )
    print("Done. Graph and vector stores wiped. Metadata and files preserved.")

if __name__ == "__main__":
    asyncio.run(main())
```

**Step 2: Run it**

```bash
python scripts/prune_graph_vector_only.py
```

Expected: `Done. Graph and vector stores wiped. Metadata and files preserved.`

**Step 3: Verify postgres metadata survived**

```bash
python -c "
import asyncio, cognee
async def check():
    from cognee.infrastructure.databases.relational import get_relational_engine
    db = await get_relational_engine()
    # Check that datasets still exist
    result = await db.execute_query('SELECT count(*) FROM dataset')
    print(f'Datasets in postgres: {result}')
asyncio.run(check())
"
```

**Step 4: Commit**

```bash
git add scripts/prune_graph_vector_only.py && git commit -m "chore: add prune script that preserves postgres metadata"
```

---

## Task 6: Write veterinary custom graph model

**Files:**
- Create: `cognee-graph-rebuild/src/cognee_graph_rebuild/models/vet_falkor.py`

This model defines the Pydantic DataPoint schemas that constrain LLM extraction for veterinary content. Field names become relationship types in FalkorDB.

**Step 1: Write the veterinary graph model**

```python
"""Veterinary clinical graph model for constrained extraction via Cognee.

Field names on DataPoint subclasses become FalkorDB relationship types.
This model constrains the LLM to produce a closed vocabulary of edge types
instead of arbitrary predicates.

Adapted from:
  - cognee-graph-rebuild/src/cognee_graph_rebuild/models/veterinary.py
  - cognee-graph-rebuild/fixtures/ontologies/vet_clinical_local.ttl
"""
from __future__ import annotations

from typing import Any, List

from cognee.infrastructure.engine import DataPoint


class Species(DataPoint):
    name: str
    metadata: dict = {"index_fields": ["name"]}


class Breed(DataPoint):
    name: str
    is_species: Any = None  # -> Species
    metadata: dict = {"index_fields": ["name"]}


class BodySystem(DataPoint):
    name: str
    metadata: dict = {"index_fields": ["name"]}


class Anatomy(DataPoint):
    name: str
    is_body_system: Any = None  # -> BodySystem
    metadata: dict = {"index_fields": ["name"]}


class ClinicalSign(DataPoint):
    name: str
    description: str = ""
    metadata: dict = {"index_fields": ["name", "description"]}


class Medication(DataPoint):
    name: str
    metadata: dict = {"index_fields": ["name"]}


class Pathogen(DataPoint):
    name: str
    metadata: dict = {"index_fields": ["name"]}


class Diagnosis(DataPoint):
    """A veterinary diagnosis linking signs, treatments, and anatomy."""
    name: str
    description: str = ""
    has_clinical_sign: Any = None  # -> List[ClinicalSign]
    treated_with: Any = None       # -> List[Treatment]
    affected_anatomy: Any = None   # -> List[Anatomy]
    metadata: dict = {"index_fields": ["name", "description"]}


class Procedure(DataPoint):
    name: str
    description: str = ""
    metadata: dict = {"index_fields": ["name"]}


class Treatment(DataPoint):
    """Treatment combining medications and/or procedures."""
    name: str
    uses_medication: Any = None    # -> List[Medication]
    involves_procedure: Any = None # -> List[Procedure]
    metadata: dict = {"index_fields": ["name"]}


class VeterinaryCase(DataPoint):
    """Top-level extraction target: a clinical case or finding."""
    name: str
    description: str = ""
    species: Any = None            # -> Species
    breed: Any = None              # -> Breed
    has_diagnosis: Any = None      # -> List[Diagnosis]
    metadata: dict = {"index_fields": ["name", "description"]}
```

**Step 2: Commit**

```bash
git add cognee-graph-rebuild/ && git commit -m "feat: add veterinary custom graph model with constrained relationship types"
```

---

## Task 7: Write constrained veterinary extraction prompt

**Files:**
- Create: `cognee-graph-rebuild/prompts/vet_clinical_extraction.txt`

**Step 1: Write the prompt**

```
You are extracting a veterinary clinical knowledge graph. Extract ONLY these entity types:
- Species (e.g., "equine", "canine", "feline")
- Breed (e.g., "Thoroughbred", "Labrador Retriever")
- BodySystem (e.g., "respiratory", "musculoskeletal", "gastrointestinal")
- Anatomy (e.g., "lung", "stifle", "stomach")
- ClinicalSign (e.g., "lameness", "pyrexia", "cough")
- Diagnosis (e.g., "recurrent airway obstruction", "gastric dilatation-volvulus")
- Medication (e.g., "prednisolone", "omeprazole", "phenylbutazone")
- Procedure (e.g., "trot-up", "endoscopy", "radiography")
- Treatment (named treatment protocols or plans)
- VeterinaryCase (the case or clinical scenario described)

Use ONLY these relationship types (field names):
- is_species (Breed -> Species)
- is_body_system (Anatomy -> BodySystem)
- has_clinical_sign (Diagnosis -> ClinicalSign)
- treated_with (Diagnosis -> Treatment)
- affected_anatomy (Diagnosis -> Anatomy)
- uses_medication (Treatment -> Medication)
- involves_procedure (Treatment -> Procedure)
- has_diagnosis (VeterinaryCase -> Diagnosis)
- species (VeterinaryCase -> Species)
- breed (VeterinaryCase -> Breed)

DO NOT invent new relationship types. If a relationship does not fit the above, omit it.

Extract entities grounded in the SNOMED veterinary ontology where possible.
Use standard veterinary terminology for entity names.
```

**Step 2: Commit**

```bash
git add cognee-graph-rebuild/prompts/ && git commit -m "feat: add constrained veterinary extraction prompt"
```

---

## Task 8: Write veterinary smoke test

**Files:**
- Create: `scripts/smoke_test_vet_falkor.py`

**Step 1: Write the smoke test**

```python
"""Smoke test: ingest a tiny veterinary sample into FalkorDB with constrained extraction."""
import asyncio
import os
import sys

# Ensure the cognee-graph-rebuild models are importable
sys.path.insert(0, "/home/steve/cognee-graph-rebuild/src")

import cognee
from cognee_community_hybrid_adapter_falkor import register
from cognee.modules.ontology.rdf_xml.RDFLibOntologyResolver import RDFLibOntologyResolver
from cognee.modules.ontology.ontology_config import Config

register()

ONTOLOGY_PATH = "/home/steve/cognee-graph-rebuild/fixtures/ontologies/vet_clinical_local.ttl"
CUSTOM_PROMPT = open("/home/steve/cognee-graph-rebuild/prompts/vet_clinical_extraction.txt").read()

SAMPLE_TEXTS = [
    "A 12-year-old Thoroughbred mare presented with chronic cough and nasal discharge. "
    "Endoscopy revealed mucopurulent discharge in the trachea. Diagnosis: recurrent airway "
    "obstruction (heaves). Treatment included dexamethasone and clenbuterol, with environmental "
    "management to reduce dust exposure.",

    "A 5-year-old Labrador Retriever was presented with acute non-productive retching and "
    "a distended abdomen. Radiographs confirmed gastric dilatation-volvulus (GDV). Emergency "
    "surgery involved gastropexy and splenectomy. Post-operative treatment included omeprazole "
    "and intravenous fluids.",
]

async def main():
    # Use existing data (don't prune — just add to a new dataset)
    dataset_name = "vet_clinical_smoke_test"

    print(f"Adding {len(SAMPLE_TEXTS)} samples to dataset '{dataset_name}'...")
    await cognee.add(SAMPLE_TEXTS, dataset_name=dataset_name)

    # Set up ontology resolver
    config: Config = {
        "ontology_config": {
            "ontology_resolver": RDFLibOntologyResolver(ontology_file=ONTOLOGY_PATH)
        }
    }

    print("Running cognify with constrained veterinary extraction...")
    await cognee.cognify(
        datasets=[dataset_name],
        custom_prompt=CUSTOM_PROMPT,
        config=config,
    )

    print("Searching for clinical sign...")
    from cognee.api.v1.search import SearchType
    results = await cognee.search(
        query_text="What are the clinical signs of recurrent airway obstruction in horses?",
        query_type=SearchType.GRAPH_COMPLETION,
    )
    for r in results:
        print(f"  - {r}")

    print("\nSmoke test complete.")

if __name__ == "__main__":
    asyncio.run(main())
```

**Step 2: Run the smoke test**

```bash
cd /home/steve/cognee && python scripts/smoke_test_vet_falkor.py
```

Expected: Text added, cognify completes, search returns clinical results.

**Step 3: Verify graph structure in FalkorDB**

```bash
docker exec falkordb-server redis-cli -a falkordb GRAPH.QUERY vet_clinical_smoke_test "MATCH (n) RETURN labels(n), count(n)"
docker exec falkordb-server redis-cli -a falkordb GRAPH.QUERY vet_clinical_smoke_test "MATCH ()-[r]->() RETURN type(r), count(r) ORDER BY count(r) DESC"
docker exec falkordb-server redis-cli -a falkordb GRAPH.QUERY vet_clinical_smoke_test "MATCH ()-[r]->() RETURN count(DISTINCT type(r))"
```

Expected: Small number of relationship types (under 20), all from the constrained vocabulary.

**Step 4: Commit**

```bash
git add scripts/smoke_test_vet_falkor.py && git commit -m "feat: add veterinary smoke test with constrained extraction"
```

---

## Task 9: Re-cognify existing datasets (after smoke test passes)

**Files:**
- Create: `scripts/recognize_datasets.py`

**Step 1: List existing datasets from postgres**

```python
"""Re-cognify existing datasets through FalkorDB with constrained profiles."""
import asyncio
import cognee
from cognee_community_hybrid_adapter_falkor import register

register()

async def main():
    from cognee.infrastructure.databases.relational import get_relational_engine
    db = await get_relational_engine()
    datasets = await db.execute_query("SELECT name FROM dataset")
    print("Existing datasets:")
    for d in datasets:
        print(f"  - {d}")

if __name__ == "__main__":
    asyncio.run(main())
```

**Step 2: Run to see what datasets exist**

```bash
python scripts/recognize_datasets.py
```

**Step 3: Based on output, write profile-specific cognify calls per dataset**

This step is intentionally open-ended — the datasets determine which profile/prompt to use. Map each dataset to its ontology profile:

| Dataset pattern | Profile | Prompt |
|---|---|---|
| `vet_*`, `clinical_*` | `vet_clinical` | `vet_clinical_extraction.txt` |
| `gsv_*`, `gray*` | `gsv_business` | TBD (write when needed) |
| `project*`, `task*` | `project_ops` | TBD |
| `infra*`, `docker*`, `dokploy*` | `infrastructure` | TBD |
| Everything else | `personal_second_brain` | Generic constrained prompt |

**Step 4: Commit**

```bash
git add scripts/recognize_datasets.py && git commit -m "chore: add dataset listing script for re-cognify planning"
```

---

## Task 10: Validate and compare graph quality

**Files:**
- Create: `scripts/validate_graph.py`

**Step 1: Write validation script**

```python
"""Compare old Neo4j graph stats vs new FalkorDB graph stats."""
import asyncio
from falkordb import FalkorDB

async def main():
    db = FalkorDB(host="localhost", port=6379, password="falkordb")
    graphs = db.list()

    print("FalkorDB graphs:")
    total_reltypes = set()
    for graph_name in graphs:
        g = db.select_graph(graph_name)
        try:
            result = g.query("MATCH ()-[r]->() RETURN type(r) AS t, count(r) AS c ORDER BY c DESC")
            reltypes = {row[0] for row in result.result_set}
            total_reltypes.update(reltypes)
            node_result = g.query("MATCH (n) RETURN count(n)")
            node_count = node_result.result_set[0][0] if node_result.result_set else 0
            print(f"\n  {graph_name}: {node_count} nodes, {len(reltypes)} relationship types")
            for row in result.result_set[:10]:
                print(f"    {row[0]}: {row[1]}")
        except Exception as e:
            print(f"  {graph_name}: error - {e}")

    print(f"\nTotal distinct relationship types across all graphs: {len(total_reltypes)}")
    print(f"Old Neo4j graph had: 26,325 relationship types (67.8% singletons)")
    print(f"Target: under 100 relationship types total")

if __name__ == "__main__":
    asyncio.run(main())
```

**Step 2: Run validation**

```bash
python scripts/validate_graph.py
```

Expected: Relationship type count well under 100.

**Step 3: Commit**

```bash
git add scripts/validate_graph.py && git commit -m "chore: add graph quality validation script"
```

---

## Summary of files to create/modify

| File | Action | Task |
|------|--------|------|
| `.env` | Modify | Task 2 |
| `docker-compose.yml` | Already done | Task 3 |
| `scripts/test_falkordb_connectivity.py` | Create | Task 4 |
| `scripts/prune_graph_vector_only.py` | Create | Task 5 |
| `cognee-graph-rebuild/src/.../models/vet_falkor.py` | Create | Task 6 |
| `cognee-graph-rebuild/prompts/vet_clinical_extraction.txt` | Create | Task 7 |
| `scripts/smoke_test_vet_falkor.py` | Create | Task 8 |
| `scripts/recognize_datasets.py` | Create | Task 9 |
| `scripts/validate_graph.py` | Create | Task 10 |

## Key risks

| Risk | Mitigation |
|------|-----------|
| Community adapter incompatible with Cognee version | Test connectivity first (Task 4) before pruning |
| FalkorDB MCP server image doesn't exist or has different port | Fall back to direct redis-cli queries |
| LLM ignores prompt constraints | Custom graph model (Task 6) provides schema-level enforcement |
| SNOMED ontology too large for RDFLib | Use small local TTL file (57 triples) for smoke test |
| Existing datasets have no clear profile mapping | Task 9 lists datasets first, then maps incrementally |
