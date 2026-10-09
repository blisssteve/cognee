# Cognee Memory Provider for Hermes Agent

A memory provider plugin that gives Hermes persistent, cross-session knowledge storage using [Cognee 1.x](https://github.com/topoteretes/cognee)'s session-aware knowledge graph APIs.

## How It Works

### Two-Tier Memory Model

```
Session Cache (fast, <100ms)     Permanent Graph (slow, 2-5s)
╔══════════════════════════╗     ╔══════════════════════════╗
║ remember(session_id=...)  ║──►  ║ improve() bridges data   ║
║ recall(session_id=...)    ║     ║ into graph with entities ║
║ No LLM extraction needed ║     ║ relationships, summaries ║
╚══════════════════════════╝     ╚══════════════════════════╝
```

1. **sync_turn**: Each conversation turn is cached in the session (fast, no LLM call).
2. **prefetch**: `recall()` searches session cache first, then falls back to the permanent graph.
3. **on_session_end**: `improve()` bridges all session data into the permanent graph via a 4-stage pipeline (feedback weights → persist Q&A → triplet enrichment → sync back).

### Deployment Modes

The plugin supports three execution modes:

| Mode | Config | Client path | Use Case |
|------|--------|-------------|----------|
| **Direct** (default) | leave `COGNEE_API_URL` blank (or `COGNEE_MODE=direct`) | local `import cognee` | Cognee installed in-process with Hermes |
| **API** (default for a URL) | `COGNEE_API_URL=http://host:port` | lightweight HTTP wrapper | Safest remote mode; no local SDK dependency beyond plugin |
| **SDK remote** (opt-in) | `COGNEE_MODE=sdk-remote` (or `COGNEE_USE_SDK_REMOTE=true`) + a URL | `await cognee.serve(url=..., api_key=...)`, then official SDK methods | Remote Cognee via supported Python SDK surface |

Mode resolution is deterministic with **no silent fallback**. `COGNEE_MODE=auto` (default) selects **api** when a URL is configured and **direct** otherwise; the legacy `COGNEE_USE_SDK_REMOTE=true` still opts into sdk-remote. An explicit `api`/`sdk-remote` without a URL, the legacy sdk-remote flag without a URL, or an unknown mode value is a hard error that leaves the provider inactive. If an explicitly requested **sdk-remote** cannot connect (`cognee.serve(...)` fails or the SDK is missing), the plugin logs the sanitized reason and stays inactive — it never silently switches to API mode. Run a smoke test before persisting sdk-remote.

`LLM_API_KEY` is **not** an implicit Cognee credential. Use `COGNEE_API_TOKEN` (alias `COGNEE_API_KEY`); the legacy `LLM_API_KEY` reuse is gated behind `COGNEE_ALLOW_LLM_KEY_CREDENTIAL=true`.

## Selectively adopted upstream fixes

The hardened provider adapts official `de659ea` (unreadable recall filtering) and `c05bf00` (content-addressed upload filenames), rather than replacing its routing/lifecycle architecture:

- API memory uploads use `memory-<SHA-256 of UTF-8 content, first 32 hex characters>.txt`. Identical content retains the same name; differing content no longer shares `data.txt` and triggers the server's explicit-document-update guard.
- Recall discards items without readable text, supports text/answer/content/chunk/summary and model results, preserves useful metadata in tool output, and reports the retained memory count. Reference blocks retain QA question/context and never inject arbitrary object reprs or empty/error envelopes.
- Canonical UUID, profile node sets, ontology and session-plus-graph retrieval remain unchanged. No dependency pin or official graph-only recall switch was adopted.
- Cognee 1.6.3 rejects session-scoped `remember` requests containing ontology keys. The API client omits only `ontology_key` when a nonempty `session_id` is present, retaining the session ID and all other request fields. Permanent graph writes retain ontology keys; caller configuration is not mutated.
- Existing Hermes processes may hold the previous imported class. Start a fresh Hermes process and resume the saved conversation to load the updated provider; merely switching chats may not reload it. No Cognee service restart is required.

## Setup

### 1. Environment Variables

The plugin auto-loads `~/cognee/.env` so all LLM, embedding, graph DB, and vector DB settings stay in sync with the main Cognee installation. You only need one `.env` file.

Required variables in `~/cognee/.env`:
```bash
# LLM (required)
LLM_API_KEY=sk-...
LLM_MODEL=gpt-4o-mini
LLM_PROVIDER=openai      # or custom_api_base for OmniRoute

# Optional: LLM endpoint override
LLM_ENDPOINT=https://api.openai.com/v1

# Graph DB (defaults to local kuzu)
GRAPH_DATABASE_PROVIDER=neo4j          # or kuzu
GRAPH_DATABASE_URL=bolt://localhost:7687
GRAPH_DATABASE_USERNAME=neo4j
GRAPH_DATABASE_PASSWORD=...

# Vector DB (defaults to local lancedb)
VECTOR_DB_PROVIDER=lancedb             # or pgvector, chromadb

# Remote deployment (optional — leave blank for local)
COGNEE_API_URL=                        # e.g., http://dokploy-host:8000 (alias: COGNEE_BASE_URL)
COGNEE_API_TOKEN=***                   # API token or JWT for the remote server (alias: COGNEE_API_KEY)
COGNEE_MODE=auto                       # auto | api | sdk-remote | direct (no silent fallback)
COGNEE_USE_SDK_REMOTE=false            # legacy alias: selects sdk-remote when a URL is set
COGNEE_ALLOW_LLM_KEY_CREDENTIAL=false  # legacy opt-in: reuse LLM_API_KEY as the Cognee credential
COGNEE_DATASET_ID=replace-with-canonical-dataset-uuid  # required in API/sdk-remote modes
COGNEE_NODE_SET=hermes_memory           # write scope; also the default recall scope
COGNEE_AGENT_NAME=Hermes Agent
COGNEE_AGENT_EMAIL=                    # e.g., hermes-agent-001@cognee.agent after provisioning
COGNEE_TRACE_ENABLED=true
```

### 2. Configure via Hermes

```bash
hermes memory setup
# Select "cognee" when prompted
# Enter your LLM API key
# Optionally configure COGNEE_API_URL for remote deployment
```

### 3. Or configure manually

Create `$HERMES_HOME/cognee.json` (overrides `.env` values):
```json
{
  "LLM_MODEL": "gpt-4o-mini",
  "GRAPH_DATABASE_PROVIDER": "neo4j",
  "VECTOR_DB_PROVIDER": "lancedb",
  "COGNEE_API_URL": "https://cognee.example.com",
  "COGNEE_API_TOKEN": "<redacted>",
  "COGNEE_USE_SDK_REMOTE": "false",
  "COGNEE_DATASET_NAME": "main_dataset",
  "COGNEE_DATASET_ID": "<canonical-dataset-uuid>",
  "COGNEE_NODE_SET": "hermes_memory",
  "COGNEE_RECALL_NODE_NAME": "hermes_memory",
  "COGNEE_AGENT_NAME": "Hermes Agent",
  "COGNEE_AGENT_EMAIL": "hermes-agent-001@cognee.agent",
  "COGNEE_TRACE_ENABLED": "true"
}
```

## Dependencies

### Local mode (default)
- `cognee` package (installed from this repo)
- LLM API key (`LLM_API_KEY`)
- Graph DB running (Neo4j or local Kùzu)
- No additional Python packages needed

### Remote/API mode (Dokploy)
- `COGNEE_API_URL` set to remote Cognee API server
- `COGNEE_API_TOKEN` set to an API key or JWT accepted by the server
- API fallback (`COGNEE_USE_SDK_REMOTE=false`) uses the plugin's small HTTP client
- SDK remote (`COGNEE_USE_SDK_REMOTE=true`) requires the local `cognee` SDK and calls `cognee.serve(...)`; activation requires callable `remember`, `remember_entry`, `recall`, `improve`, and `forget` methods on the returned remote client

### Env loading order
1. `~/cognee/.env` — Base config (auto-loaded)
2. System environment — Can override any value
3. Hermes provider kwargs — Override ambient defaults; every allowlisted field accepts blank/`false` as a real value
4. `$HERMES_HOME/cognee.json` — Profile-local overrides (highest priority, including blank/`false`)

## Tools

| Tool | Description |
|------|-------------|
| `cognee_add` | Add text to knowledge graph (session cache or permanent) |
| `cognee_search` | Search with auto-routing (session → graph fallback) |
| `cognee_graph_query` | Run a direct Cypher query on the graph |
| `cognee_status` | Check pipeline health and processing status |
| `cognee_forget` | Delete data from memory (specific dataset or all) |
| `cognee_improve` | Manually bridge session data to permanent graph |

## Search Types

| Type | Speed | Description |
|------|-------|-------------|
| **auto** (default) | Variable | Auto-routes to best strategy |
| **GRAPH_COMPLETION** | Slow | Natural language Q&A with full graph context |
| **CHUNKS** | Fast | Raw text segments matching semantically |
| **SUMMARIES** | Fast | Pre-generated hierarchical summaries |
| **RAG_COMPLETION** | Medium | Traditional RAG without graph structure |
| **FEELING_LUCKY** | Variable | Intelligently selects best search type |

## Architecture

```
┌───────────────────────────────────────────────────┐
│  Hermes Agent (sync MemoryProvider API)             │
│  ┌───────────────────────────────────────────────┐ │
│  │  CogneeMemoryProvider                         │ │
│  │  ├── sync_turn()       ──► daemon thread      │ │
│  │  ├── queue_prefetch()  ──► background recall   │ │
│  │  ├── on_session_end()  ──► improve() bridge   │ │
│  │  ├── on_pre_compress() ──► preserve to cache  │ │
│  │  ├── tools             ──► handle_tool_call() │ │
│  │  └── _AsyncBridge      ──► event loop thread  │ │
│  └───────────────────────────────────────────────┘ │
│                      │                             │
│         CogneeClient (direct OR http)              │
│                      │                             │
│  ┌ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┐  │
│   DIRECT MODE             │  API MODE              │
│   import cognee           │  HTTP → COGNEE_API_URL │
│   (in-process, 0ms)       │  (remote, ~10-50ms)    │
│  └ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┘  │
│                      │                             │
│  ┌ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┐  │
│   Cognee 1.x APIs                                 │
│   remember() → recall() → improve() → forget()    │
│  └ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┘  │
│                      │                             │
│  ┌──────────┐  ┌──────────┐  ┌────────────┐       │
│  │ Graph DB │  │Vector DB │  │ Relational │       │
│  │Neo4j/Kùzu│  │LanceDB/PG│  │  SQLite    │       │
│  └──────────┘  └──────────┘  └────────────┘       │
└───────────────────────────────────────────────────┘
```

## Configuration Reference

| Key | Env Var | Default | Description |
|-----|---------|---------|-------------|
| `api_key` | `LLM_API_KEY` | — | LLM API key (required for LLM calls; not used as a Cognee credential unless `COGNEE_ALLOW_LLM_KEY_CREDENTIAL=true`) |
| `LLM_MODEL` | `LLM_MODEL` | `gpt-4o-mini` | LLM model name |
| `COGNEE_API_URL` | `COGNEE_API_URL` (alias `COGNEE_BASE_URL`) | (blank) | Remote Cognee server URL |
| `COGNEE_API_TOKEN` | `COGNEE_API_TOKEN` (alias `COGNEE_API_KEY`) | (blank) | Remote Cognee auth token/API key |
| `COGNEE_MODE` | `COGNEE_MODE` | `auto` | Explicit mode: `auto`/`api`/`sdk-remote`/`direct` (no silent fallback) |
| `COGNEE_ALLOW_LLM_KEY_CREDENTIAL` | `COGNEE_ALLOW_LLM_KEY_CREDENTIAL` | `false` | Legacy opt-in to reuse `LLM_API_KEY` as the Cognee credential |
| `COGNEE_USE_SDK_REMOTE` | `COGNEE_USE_SDK_REMOTE` | `false` | Legacy alias: selects sdk-remote when a URL is set |
| `COGNEE_DATASET_NAME` | `COGNEE_DATASET_NAME` | `main_dataset` | Dataset name for reads/writes |
| `COGNEE_DATASET_ID` | `COGNEE_DATASET_ID` | (blank) | Canonical dataset UUID; required and UUID-validated in API/sdk-remote modes |
| `COGNEE_NODE_SET` | `COGNEE_NODE_SET` | `hermes_memory` | Comma-separated node-set tags |
| `COGNEE_RECALL_NODE_NAME` | `COGNEE_RECALL_NODE_NAME` | (blank) | Optional recall scopes; blank inherits `COGNEE_NODE_SET` rather than broadening |
| `COGNEE_AGENT_NAME` | `COGNEE_AGENT_NAME` | `Hermes Agent` | Agent display name for prompts/state |
| `COGNEE_AGENT_EMAIL` | `COGNEE_AGENT_EMAIL` | (blank) | Expected Cognee identity; use @cognee.agent after provisioning |
| `COGNEE_TRACE_ENABLED` | `COGNEE_TRACE_ENABLED` | `true` | Enables trace-ready helpers and future typed entry writes |
| `COGNEE_CB_ENABLED` | `COGNEE_CB_ENABLED` | `true` | Enable circuit breaker protection around backend calls |
| `COGNEE_CB_FAILURE_THRESHOLD` | `COGNEE_CB_FAILURE_THRESHOLD` | `5` | Consecutive backend failures before the circuit opens |
| `COGNEE_CB_RESET_TIMEOUT` | `COGNEE_CB_RESET_TIMEOUT` | `60` | Seconds before an open circuit allows a half-open retry |
| `COGNEE_STABLE_SESSION_ID` | `COGNEE_STABLE_SESSION_ID` | (blank) | Optional stable Cognee session id override |
| `COGNEE_SESSION_NAMESPACE` | `COGNEE_SESSION_NAMESPACE` | (blank) | Optional namespace prefix for stable session ids |
| `GRAPH_DATABASE_PROVIDER` | `GRAPH_DATABASE_PROVIDER` | `kuzu` | Graph DB backend |
| `VECTOR_DB_PROVIDER` | `VECTOR_DB_PROVIDER` | `lancedb` | Vector DB backend |

## Data Isolation

Direct-mode local storage is rooted under `$HERMES_HOME/cognee-data/`; remote modes store data on the configured Cognee backend. The `COGNEE_DATA_DIR` env var is set during initialization for local SDK components.

For remote/API-mode profiles, isolation is normally controlled by Cognee dataset and node-set config:

- Set a valid `COGNEE_DATASET_ID` in every remote profile. API/sdk-remote availability and activation use the same URL/mode/UUID validation and fail closed without it; SDK-remote availability also requires the Cognee SDK/serve module. A present but malformed profile-local `cognee.json` also fails closed instead of inheriting ambient settings. This prevents advertising an invalid activation path or accidentally broad cross-dataset recall.
- Use `COGNEE_NODE_SET` to tag writes with one or more logical profile scopes, e.g. `cognee,hermes_agent`.
- Use `COGNEE_RECALL_NODE_NAME` to make default recall/search stay inside those node-set scopes while still allowing explicit broad searches.
- Use `COGNEE_STABLE_SESSION_ID` only when an embedding host needs a deterministic Cognee session id; optionally set `COGNEE_SESSION_NAMESPACE` to avoid collisions across platforms/workspaces. Native, stable, and namespace components are sanitized to `[A-Za-z0-9_.-]`, capped at 120 characters, and joined with `_`.
- The `cognee_search` tool accepts `search_all_accessible=true` to intentionally bypass the profile's default dataset/node-set filters and search all data the configured Cognee identity can read.
- Empty `dataset_ids`, `datasets`, or `node_name` arrays do not broaden recall by themselves; profile defaults are reapplied unless `search_all_accessible=true` is present.
- Remote forget is pinned to the profile's canonical UUID and serializes it as `dataset_id`; a per-call target outside the configured profile dataset is rejected.

## Resilience

The provider includes a circuit breaker around Cognee backend calls so a dead or slow backend does not get hammered by every hook/tool call. It opens after consecutive failures, skips backend calls during the cooldown, and then admits exactly one concurrent half-open probe. Automatic HTTP retries are limited to read-only calls and deterministically keyed ontology registration; ambiguous failed remember, typed-entry, improve, and forget POSTs are not retried because the server may already have committed them.

| Env Var | Default | Description |
|---------|---------|-------------|
| `COGNEE_CB_ENABLED` | `true` | Enable circuit breaker protection |
| `COGNEE_CB_FAILURE_THRESHOLD` | `5` | Consecutive failures before opening the circuit |
| `COGNEE_CB_RESET_TIMEOUT` | `60` | Seconds before allowing a half-open retry |

## Timeouts & Teardown

Every async operation runs under a positive, configurable timeout. A timed-out call cancels its in-flight coroutine instead of leaving a ghost task on the bridge loop.

| Env Var | Default | Description |
|---------|---------|-------------|
| `COGNEE_TIMEOUT_CONNECT` | `30` | SDK remote connect (`cognee.serve(...)`) |
| `COGNEE_TIMEOUT_REQUEST` | `300` | One HTTP / ontology API request; operation-specific outer timeouts still cancel sooner |
| `COGNEE_RECALL_TIMEOUT` | `60` | Recall / search calls (alias: `COGNEE_TIMEOUT_RECALL`) |
| `COGNEE_WRITE_TIMEOUT` | `120` | Remember / typed-entry writes (alias: `COGNEE_TIMEOUT_WRITE`) |
| `COGNEE_IMPROVE_TIMEOUT` | `300` | Improve calls (alias: `COGNEE_TIMEOUT_IMPROVE`) |
| `COGNEE_TIMEOUT_SHUTDOWN` | `10` | Join background work during shutdown |
| `COGNEE_IMPROVE_JOIN_TIMEOUT` | `12` | Wait for the API improve trigger on session end |

Invalid (non-positive / non-numeric) values fall back to the default with a warning. Each provider owns its own `AsyncBridge`, so tearing one down never cancels another provider's work. Calls made under an explicit shutdown deadline reserve up to 25% (capped at one second) for cancellation delivery/cleanup; cleanup remains inside the same total deadline. Background threads (prefetch, sync, memory write, pre-compress, delegation, improve trigger) are tracked without a start/shutdown race, and new background work is rejected once `shutdown()` begins. `shutdown()` is idempotent and spends one shared deadline across thread joins, HTTP/SDK closure, task cancellation, and loop shutdown. SDK-remote operations use the provider's instance client and require methods whose signatures accept the production keyword contract; owner registration/publication is atomic with shutdown restoration. Lifecycle improve uses the provider's resolved session ID and waits for or defers behind the final sync write, so enrichment cannot overtake the last session entry. The latest sync generation records completed/failed state; a failed or still-stuck final write leaves improve retryable instead of consuming the session marker.

## Ontology Registration

When `COGNEE_ONTOLOGY_PROFILE` points at `.ttl` file(s):

- **Direct** mode loads them in-process via `RDFLibOntologyResolver`.
- **API** and **sdk-remote** modes register them through the authenticated Cognee REST API (sdk-remote uses the API as a sidecar; remembers still go over the SDK surface).

Each file is converted to valid RDF/XML and keyed by `ont_<stem>_<short semantic sha256>`. The digest is computed from canonical, sorted N-Triples rather than RDF/XML serializer order, so identical ontology semantics re-register to the same key across processes. The provider lists existing ontologies once via `GET /api/v1/ontologies` and skips any key that already exists; a duplicate-key upload race is treated as idempotent success only when the server names that exact key. A configured ontology profile is an activation requirement: every file must load/register, otherwise initialization cleans up and leaves the provider inactive. `ontology_profile` in `cognee-state.json` is therefore `true` only for a complete profile.

## Deploying to Dokploy

To move Cognee to a remote server:

1. Deploy Cognee API using the `cognee-mcp` Docker image:
   ```bash
   docker run -e TRANSPORT_MODE=http --env-file ./.env -p 8000:8000 cognee/cognee-mcp:main
   ```

2. Set remote mode locally:
   ```bash
   cat >> ~/cognee/.env <<'EOF'
   COGNEE_API_URL=http://your-dokploy-host:8000
   COGNEE_API_TOKEN=<redacted>
   COGNEE_USE_SDK_REMOTE=false
   EOF
   ```

3. Smoke-test API fallback first. After that passes, test SDK remote in a temporary shell with `COGNEE_USE_SDK_REMOTE=true`; only persist the flag after `cognee.serve(...)`, `recall`, and `remember` succeed.
