# FalkorDB Graph Rebuild Design

Date: 2026-04-27
Branch: `feature/falkordb-graph-rebuild`
Related: `/home/steve/cognee-graph-rebuild/PRD.md`

## Summary

Replace Neo4j + LanceDB with FalkorDB as a unified graph + vector store, rebuild the knowledge graph using constrained extraction with ontology profiles and custom graph models, and preserve all original ingestion files and postgres metadata.

## Why FalkorDB

- **No relationship type token limit** — Neo4j caps at ~65,536; FalkorDB has no equivalent hard limit
- **Native HNSW vector indexing** — eliminates the need for a separate LanceDB/PGVector layer
- **openCypher support** — same query language as Neo4j, minimal migration friction
- **Community adapter exists** — `cognee-community-hybrid-adapter-falkor` implements both `GraphDBInterface` and `VectorDBInterface`
- **Docker-first** — single container for graph + vector + browser UI

## What Changes

| Component | Before | After |
|-----------|--------|-------|
| Graph store | Neo4j (exhausted) | FalkorDB |
| Vector store | LanceDB | FalkorDB (native HNSW) |
| Graph + vector config | Separate | Unified |
| MCP graph tools | mcp-neo4j-cypher, mcp-neo4j-data-modeling | falkordb/mcpserver |
| Extraction prompts | Unconstrained (caused 26K relationship types) | Constrained via custom graph models + ontology profiles |
| Ingestion files | Preserved | Preserved (no change) |
| Postgres metadata | Preserved | Preserved (prune_system with metadata=False) |

## Prune Strategy

Preserve ingestion files and postgres metadata. Only wipe graph + vector stores:

```python
# Wipe graph + vector only (keep metadata and raw files)
await cognee.prune.prune_system(graph=True, vector=True, metadata=False, cache=True)
# Do NOT call prune_data() — that deletes raw ingestion files
# Do NOT call prune_system(metadata=True) — that deletes postgres records
```

After pruning graph+vector and switching FalkorDB config, re-cognify from the existing postgres metadata (datasets, data records) to rebuild the graph into FalkorDB.

## Docker Compose Changes

Add FalkorDB server + MCP server. Comment out (not remove) Neo4j and its MCP containers.

New services:
- `falkordb` — graph + vector engine on port 6379, browser on port 3000
- `falkordb-mcp` — MCP server for Claude Code integration on port 3001

Environment config:
```env
VECTOR_DB_PROVIDER=falkor
VECTOR_DB_URL=localhost
VECTOR_DB_PORT=6379
GRAPH_DATABASE_PROVIDER=falkor
GRAPH_DATABASE_URL=localhost
GRAPH_DATABASE_PORT=6379
```

## Extraction Architecture

### Problem (from graph diagnostics)

- 26,325 distinct relationship types in old graph
- 17,842 singleton types (67.8%) — LLM-generated noise
- Top 10 types cover 83% of all edges
- Root cause: unconstrained prompts in `cascade_extract` and `generate_graph_prompt.txt`

### Solution: Three-layer constraint

1. **Custom Graph Models** (Pydantic DataPoint schemas) — field names become relationship types, providing a closed vocabulary
2. **Ontology Profiles** (OWL via RDFLibOntologyResolver) — validate entity types and relationships against domain ontologies
3. **Custom Prompts** — constrain the LLM to extract only entities/relationships that fit the model

### Domain profiles

| Profile | Dataset | Ontology | Graph model |
|---------|---------|----------|-------------|
| `vet_clinical` | Veterinary articles, clinical notes | SNOMED CT vet subset | Condition, Sign, Drug, Procedure, Species, Anatomy |
| `gsv_business` | Gray Street Vet ops | Local business ontology | Client, Patient, Invoice, Appointment, Supplier |
| `project_ops` | Projects, tasks, decisions | PROV-O subset | Project, Task, Decision, Blocker, Milestone |
| `infrastructure` | Self-hosted stack | Infra ontology | Service, Container, Database, Endpoint, Job |
| `personal_second_brain` | Mixed KB | Blend | Topic, Note, Resource, Person |

### SNOMED veterinary ontology

Source: `/home/steve/snomed-owl-toolkit/robot/files/`
- Small smoke-test ontology: `/home/steve/cognee-graph-rebuild/fixtures/ontologies/vet_clinical_local.ttl` (57 triples)
- AAEP equine refset: 1,116 concepts
- Small Animal PDT refset: 4,103 concepts
- Label source: `snomed_class_labels.tsv` (408K terms)
- Full files too large for direct use (725–860 MB); must be sliced first

## Implementation Steps

1. Add FalkorDB + MCP to docker-compose
2. Install `cognee-community-hybrid-adapter-falkor`
3. Update `.env` with FalkorDB config
4. Prune graph + vector only (preserve metadata + files)
5. Write domain-specific custom graph models (Pydantic DataPoint schemas)
6. Write constrained extraction prompts
7. Prepare SNOMED vet ontology slice for first profile
8. Smoke test: small veterinary sample with ontology + custom model
9. Re-cognify existing datasets through new profiles
10. Validate: relationship type count, search quality, graph structure

## Success Criteria

- FalkorDB running with data, accessible via MCP
- Relationship type count stays under 100 (vs 26K before)
- Veterinary clinical queries return SNOMED-grounded results
- Existing ingestion files and postgres metadata preserved
- Graph + vector in single FalkorDB engine (no LanceDB)
