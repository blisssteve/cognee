---
name: cognee-docker
description: Use when the user wants to run cognee with Docker or docker compose — trying it out from the prebuilt image, starting the API server in a container, or bringing up the full stack (UI, MCP, Postgres, Neo4j) with compose profiles.
---

# Start cognee from the Docker image

## Existing deployments: canonical stack and end-to-end acceptance

1. Inspect the effective Compose project, service labels, image IDs, code-shadowing mounts, ports and runtime versions before editing. Treat the examples below as upstream starting points, not the configuration of an existing deployment.
2. Keep the API, MCP, frontend and data services in the existing canonical Compose project and service names. A replacement that works outside the original project is an intermediate recovery state, not a completed update. Update the default manifest so an ordinary future Compose invocation cannot silently restore old images or source binds.
3. Pin reviewed images and remove only application source binds that would shadow their packaged code. Preserve private environment files, actual database volumes, networks and database service definitions—including FalkorDB `FALKORDB_ARGS` (`TIMEOUT 60000 RESULTSET_SIZE 1000000`), because unconfigured FalkorDB defaults (`TIMEOUT 1000`, `RESULTSET_SIZE 10000`) fail or silently truncate large graph queries to 10,000 rows without error. Keep `cognee-mcp` host port bindings on `127.0.0.1` unless fronted by an authenticating proxy: its `COGNEE_API_KEY` authenticates MCP outbound to the Cognee API, not inbound MCP clients. Validate with `docker compose config --quiet`, then use explicitly named application services with `up -d --no-deps --no-build`; do not bring down or recreate databases to regroup application containers.
4. Compare PostgreSQL/Falkor container IDs and start times before and after application cutover. Verify API and MCP runtime package versions separately; an updated source overlay can conceal an older installed SDK dependency. Check the frontend source revision as well as its HTTP status. Compare the frontend subtree against the deployed backend's actual source commit, not only the stock release tag: an older image revision can contain identical UI source, while a stock tag diff can reflect fork-only fixes. Check the live API and connector UI handlers before treating an integrations card as a supported self-hosted workflow; a hosted-control-plane stub can still render a card.
5. Verify the browser path users actually use, including its remote hostname: page rendering, login request destination, cookies/CORS, authenticated dataset listing and canonical UUID-scoped retrieval. HTTP 200 and a healthy container do not establish a usable UI. Follow `references/remote-ui-routing.md` for local versus tailnet URL checks.
6. After verified replacement, inventory obsolete containers by exact ID and remove only the approved incident/test containers. Use container-only removal without `-v`; preserve database clone volumes, forensic material, backups and rollback images unless separately approved. Recheck the inventory immediately before removal because other sessions may be changing it.
7. Reconcile name-dependent backup writer discovery, watchdogs and restart automation before resuming schedules. A read-only backup dry-run proves discovery/preflight only, not a successful backup. Keep a capacity-blocked backup paused and report that risk explicitly; never solve it with an unapproved global prune.

## Fastest path: prebuilt image, one file

For a local try-out, do NOT clone or build anything. Follow
`docs/minimal-docker-compose.md`: save this as `docker-compose.yml` in an
empty directory:

```yaml
services:
  cognee:
    image: cognee/cognee:main
    ports:
      - "8000:8000"
    environment:
      LLM_API_KEY: ${LLM_API_KEY:?set LLM_API_KEY to your OpenAI API key}
      # Single-user try-out: no auth, shared local databases.
      ENABLE_BACKEND_ACCESS_CONTROL: "false"
```

Then:

```bash
export LLM_API_KEY="sk-..."   # OpenAI key (default LLM + embedding provider)
docker compose up
curl http://localhost:8000/health
```

Interactive API reference: http://localhost:8000/docs. First requests:

```bash
echo "Cognee turns documents into AI memory." > note.txt
# remember = ingest + build the graph in one call (multipart form)
curl -X POST http://localhost:8000/api/v1/remember -F "data=@note.txt" -F "datasetName=main_dataset"
# recall = query it (JSON)
curl -X POST http://localhost:8000/api/v1/recall -H "Content-Type: application/json" \
  -d '{"query": "What does Cognee do?", "datasets": ["main_dataset"]}'
```

`/api/v1/recall` takes the question as `query`. Omit `search_type` (or pass
`null`) and the query is auto-routed by the same rule-based router the SDK
`recall()` uses, with `HYBRID_COMPLETION` as the fallback; pass a value such as
`"search_type": "GRAPH_COMPLETION"` to pin a strategy. The rule table is in
`docs/recall-vs-search.md`.

Request DTOs accept both `snake_case` and `camelCase` for every field
(`alias_generator=to_camel` + `populate_by_name` in `cognee/api/DTO.py`), so
`search_type` and `searchType` are equally valid.

The legacy `/api/v1/add` + `/api/v1/cognify` + `/api/v1/search` endpoints still
exist and are what `remember`/`recall` call underneath; use them only when you
need a single stage on its own. `/api/v1/improve` and `/api/v1/forget` complete
the memory API.

Data lives inside the container by default. To persist it, set
`DATA_ROOT_DIRECTORY=/cognee-data/data` and
`SYSTEM_ROOT_DIRECTORY=/cognee-data/system` and mount a named volume at
`/cognee-data` (full example in `docs/minimal-docker-compose.md`).

## Full stack from the repo

The repository's `docker-compose.yml` builds from source and adds opt-in
profiles. From the repo root (needs a `.env` with at least `LLM_API_KEY`;
copy `.env.template`):

```bash
docker compose up                                  # API server only, port 8000
docker compose --profile ui up                     # + frontend on port 3000
docker compose --profile mcp up                    # + MCP server on port 8001
docker compose --profile postgres --profile neo4j up   # + databases
```

Postgres profile: pgvector/pg17, user/password/db `cognee`/`cognee`/`cognee_db`
on 5432. Neo4j profile: `neo4j`/`pleaseletmein` on 7474/7687. When cognee runs
in a container and the database on the host, use `DB_HOST=host.docker.internal`.

## Gotchas

- With `ENABLE_BACKEND_ACCESS_CONTROL` unset (defaults to true), every API
  call requires authentication — the single-user try-out sets it to `false`.
- The image defaults to OpenAI for both LLM and embeddings; configuring only
  one of them leaves the other on OpenAI, so keep a valid OpenAI key or
  configure both (see the cognee-integrations skill).
