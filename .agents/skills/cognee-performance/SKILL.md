---
name: cognee-performance
description: Use when cognee is slow, expensive, or hitting rate limits — speeding up or throttling ingestion (remember/cognify batching, chunk size, LLM and embedding rate limits, per-stage models), cutting read latency, estimating cost before ingesting, running work in the background, or planning how to scale a deployment.
---

# Tune cognee's performance

Measure the selected pipeline before naming its bottleneck. The ordinary generative path performs graph extraction plus separate summarization, but deterministic summaries and local extraction can remove those LLM operations. OCR, embeddings, database writes and index construction can then dominate; do not assume they are negligible.

## Preserve the user's benchmark scope

- When Steve identifies an existing isolated dataset, test that dataset directly after confirming its UUID and backend route. Do not expand an indexing diagnostic into a new restore, synthetic ingestion, UI/MCP deployment, reboot test or production cutover.
- Apply explicit resource authorization to the actual runner, not merely the delegation prompt. If Steve permits full use of a dedicated host, remove artificial CPU/RAM caps while retaining telemetry and an agreed timeout; distinguish host capacity from the memory actually exposed to WSL.
- Keep routine heartbeat replies quiet unless a stage completes, a failure occurs or a decision is needed. Report meaningful milestones rather than narrating unchanged memory samples each minute.

## Interpret long-running benchmark telemetry conservatively

- Read stage events before naming the current phase or declaring progress. Container memory growth does not prove matrix traversal progress, result-buffer accumulation, remaining work or proximity to completion; report those as hypotheses unless independently instrumented.
- Distinguish configured CPU/thread availability from measured utilisation. A host exposing many CPUs does not prove a single graph query uses them, and a single CPU sample does not prove its entire execution is serial.
- Attribute concurrent stage timing at the blocking call boundary. If an async wrapper performs synchronous I/O and later yields, another task may run before its end event; do not present that inclusive interval as pure query or deserialization time. Record synchronous-call duration separately from coroutine wall time and event-loop lag.
- Verify benchmark completeness with independent expected counts and result-size settings before claiming parity. Equality on a truncated slice or partial entity pilot does not establish full-dataset equivalence; replacing Falkor edges with PostgreSQL ledger rows is a different data-source experiment until exact scope, identities, properties and freshness are reconciled.
- Label timeout outcomes precisely: distinguish database query timeout, total harness wall-clock termination and OOM. Stopping the client container need not cancel an executing database query; verify server activity has returned to baseline before starting another benchmark. Do not describe a harness-killed run as a completed build.
- Keep ordinary heartbeat responses brief and surface only meaningful milestones, failures or decisions. Do not narrate a speculative explanation for every memory sample.

## Isolated large-dataset benchmark discipline

- Before a costly run, compile the harness, smoke-test its transport, and verify imports and function signatures against installed source. Require expected stage-completion events: successful setup or an early return is not benchmark completion. Verify the exact dataset UUID and backend routes before execution, and label test API health separately from production.
- Distinguish per-query deadlines from the whole-run deadline; an overall cutoff can terminate a retry before its allotted query time expires. Report the actual reason rather than claiming the longer query budget was exhausted.

- Keep indexing and performance diagnostics strictly scoped to the bottleneck under test: when an isolated copy of a real dataset already exists, benchmark directly against it instead of creating synthetic datasets or expanding into UI, MCP, or cutover work.
- Choose resource limits for the experiment with the user's authorization. When unrestricted use of a dedicated host is explicitly approved, remove diagnostic CPU/RAM throttles while retaining telemetry and an explicit wall-clock policy. Report WSL/Docker-visible resources separately from physical host specifications. Internal networking, offline LLM/embedding endpoints and a pre-persistence boundary address different safety risks; they do not establish benchmark completeness.
- In standalone container probes against Cognee images, explicitly import community adapter registrations (for example `import cognee_community_hybrid_adapter_falkor.register`) and patch restored `dataset_database` hostnames in memory rather than mutating database rows. Hand environment secrets to Docker through a mode-`0600` temporary `--env-file` with reliable unlink cleanup, or an inherited memfd: `/proc/self/fd/...` requires preserving that descriptor in the Docker subprocess with `pass_fds`. Never print the environment values.
- When transferring diagnostic scripts over Windows OpenSSH into WSL (`ssh ... 'wsl.exe -d ...'`), stream payloads over `stdin` rather than inline `-c` base64 arguments—Windows `cmd.exe` rejects command lines exceeding 8,191 characters.

## Validate large-graph benchmark completeness

- Inspect FalkorDB `RESULTSET_SIZE` and query timeouts before interpreting a successful loader run. Server-side row caps can silently truncate results; compare returned node/edge counts with independent, identically scoped counts and reject incomplete runs as correctness failures.
- Treat a PostgreSQL-ledger substitution as a different data source, not a proven equivalent optimization. Require full scoped coverage and output-parity evidence against the live graph before recommending replacement; partial-sample overlap does not establish equivalence.
- Separate a supervisor's wall-clock termination, a database query timeout and OOM. Inspect stop reason and `OOMKilled`, then check whether a server-side query remains active after the client exits. Killing its diagnostic container does not prove query cancellation or graceful cleanup.
- Read phase events before reporting progress. Memory growth or a plateau cannot establish traversal progress, response-buffer contents or proximity to completion. Health checks on a separate API process also do not prove that the diagnostic code would leave its own API event loop responsive.
- Avoid putting `await` points inside synchronous query-timing intervals when sibling node/edge tasks can run there: their work can inflate another query's elapsed time and misattribute event-loop lag. Measure query execution, response parsing and total phase duration separately.

## Preserve retrieval scoring contracts

Before changing vector precision for speed, trace candidate selection, selected distance, final reranking and downstream thresholds separately. An HNSW expression index on `halfvec` can already serve `ORDER BY` while `SELECT` deliberately computes full-precision cosine for the returned candidates. Retain exact scores and reranking unless a reviewed quality evaluation explicitly accepts changing them; matching a few top IDs does not validate threshold-boundary behavior. Do not claim a target-list halfvec cast avoids de-TOAST: it can still read the heap vector. Benchmark the actual adapter and inspect generated SQL before diagnosing an index bypass.

For A/B timing, randomize execution order, distinguish process warm-up from storage-cache state, and use identical recorded vectors against the same UUID database. A later candidate run is not a controlled cold-cache comparison. Report planner settings the application forces, and label prerecorded-vector replay separately from live embedding/API acceptance.

## Controlled pgvector index completion

For incomplete HNSW builds, follow `references/pgvector-index-validation.md`: inspect active builds first, identify missing versus invalid indexes, run one bounded build at a time with measured session-local resources, then prove the actual application query uses the index. Never equate a valid index with an accelerated retrieval path. Compare the same dataset UUID database, table, embedding space and query vectors on both hosts; legacy core vector tables are not interchangeable with per-dataset stores.

## Safety gate for migration retry optimizations

Trace repeated missing-database messages to the migration runner before changing memory-query scoping: a fleet-wide migration scan can retry unrelated mappings even when retrieval supplies an exact UUID. Do not use a process-global cached success or failed-ID list as authorization across changing database, backend-access-control or mapping contexts. Reproduce failure-A followed by target-B and success-A followed by target-B, including asynchronous changes and concurrent callers, before accepting suppression. A best-effort `migration_last_error` field is diagnostic evidence, not an authoritative permission to write: absence of a recorded failure does not prove readiness. Preserve target-specific fail-closed guards and errors; do not create empty databases or clear stale mappings merely to silence retries. If safe retry-state persistence cannot be established, leave retry behavior unchanged and disclose the remaining noise rather than deploying a cooldown that can fail open.

## Graph-work mitigations and replay

Trace each expensive improve stage into the installed adapter before changing it: a typed node projection can still be costly, but distinguish it from a truly unfiltered projection and do not attribute a large response to a particular caller without request or stack evidence. Where supported by the exact runtime, `IMPROVE_STAGES_DISABLED=global_context_index` is a reversible, stage-specific containment option; obtain approval for the API-only recreation, preserve `CACHING`, then verify actual stage configuration, UUID-scoped retrieval and health latency. Report the global routing/index refresh as paused—not completed—and track a controlled rebuild: disabling the stage does not guarantee skipped work will replay. Confirm cache retention before promising lossless recovery.

Do not call an implementation bounded merely because a query returns `LIMIT` rows or paginates by an ID: inspect the execution plan for traversal, sorting and filtering before the limit, account for high-degree nodes and large properties, and enforce an actionable fail-fast policy rather than silently truncating or clearing prior summaries. Prove shared-entity, stale-summary cleanup and dataset-isolation semantics before enabling a replacement loader.

## Diagnose an overloaded service

1. Capture a timestamped, bounded log window, repeated direct API health latency, per-container CPU/RSS and restart state; distinguish a slow or timed-out request from a healthy Docker status, and do not claim worker saturation as the root cause without request or stack evidence.
2. Correlate timeout timestamps with PostgreSQL activity and lock waits and FalkorDB slowlog query shapes. Report statement duration and response-byte observations separately from request attribution; a slow query or large transfer alone does not identify the active caller. Do not reproduce a full-graph scan merely to diagnose it.
3. Trace the exact caller through the runtime adapter: inspect whether graph nodes and edges are materialized before dataset/document filtering in Python. A type-filtered node query is not an unfiltered result even if its execution may scan broadly; ID-filtered methods are not necessarily bounded when they return every adjacent edge. Scope and paginate at the backend while preserving graph topology, empty-result semantics, provenance, and session-memory behavior; prove parity with isolated tests before deployment.
4. Investigate repeated migration errors separately from graph pressure: compare each dataset UUID and its physical backend to stored migration state. If the migration completion flag is set only on universal success, unrelated writes can repeatedly retry a failed dataset. Any backoff must preserve target-specific ACL-aware write denial, retry after recovery, and concurrency correctness; never clear errors, fabricate databases, or remove mappings just to stop retries.
5. Distinguish host disk exhaustion from a PostgreSQL container's `/dev/shm` limit before diagnosing HNSW index failures. Verify which indexes exist and whether exact/full-scan fallback is working; changing container memory or retrying index builds requires a reviewed maintenance plan. If Steve is managing disk space elsewhere, coordinate ownership and avoid concurrent cleanup or changes to backups and volumes.

## Choosing cheaper extraction

1. Pin the installed code and upstream snapshot, then trace extractor selection, actual default checkpoint, relation mapping and summary generation. Report source support, optional-runtime installation, selected production configuration and observed execution separately; supported does not mean enabled. Verify current names before suggesting `extractor="gliner"` or `extractor="gliner_demo"`.
2. Compare the existing low-cost options before proposing an upgrade or custom integration. Check whether `summary_method="from_extraction"` removes a separate generative summary call. Trace whether the local GLiNER runtime extracts both entities and relations; do not assume a separate GLiREL stage or mistake credential-based automatic selection for confidence-based escalation.
3. Match each candidate to its contract: schema-guided span/entity/relation extraction, bounded typed judgments, or open-ended generative graph extraction. A decision model such as Jev can validate/select discovered candidates but cannot be assumed to generate arbitrary entity strings. A hosted span extractor requires explicit field descriptions, response mapping and source-offset handling; merely replacing `LLM_MODEL` does not satisfy Cognee's graph-output contract.
4. Evaluate a labelled representative corpus before switching. Measure entity and relation precision/recall, endpoint resolution, negation, temporality, source attribution, dropped relations, latency and total cost. Preserve existing production data and use an isolated dataset with verified identity/ACL. Do not send private clinical or business text to a hosted service without approval.
5. For reading recommendations, prefer the model author's architecture/benchmark write-up plus Cognee's actual integration guide. Identify vendor-authored results, model generation and NER-versus-complete-graph scope; do not extrapolate entity F1 to clinical relationship quality. Inspect executable examples for global prune/reset before recommending them.

Treat local extraction as avoiding generative extraction/summary token charges, not as free ingestion: parsing, model downloads, CPU/GPU, embeddings, storage, querying and later enrichment remain. Quote hosted prices and cookbook results as vendor/sample figures rather than measured savings. Span confidence is not calibrated factual correctness; verify source slices and evaluate Unicode offset conventions. Record an untested cascade as a design candidate, not a validated workflow.

## Use it

### 1. Estimate before you ingest

```python
estimate = await cognee.remember("./docs", dry_run=True)
print(estimate)  # per-stage token counts and approximate cost; no LLM calls
```

The estimate covers graph extraction and summarization only, not
`improve()` or embeddings. Not available with
GLiNER or a remote instance.

### 2. Ingestion knobs

All are `remember()` arguments (and `cognify()` ones):

| Knob | Default | What it controls |
|---|---|---|
| `data_per_batch` | 20 | How many documents are processed **at the same time** (a concurrency limit, not a batch). Lower it to reduce load; raise it for many small files. |
| `chunks_per_batch` | 2000 (env `CHUNKS_PER_BATCH`) | How many chunks each extraction/storage call receives. Lower it to spread load and fail smaller. The DLT pipeline defaults to 100. |
| `chunk_size` | min(embedding max tokens, LLM max tokens / 2); about 8191 tokens with default OpenAI models | Max tokens per chunk. Fewer, bigger chunks mean fewer LLM calls; smaller chunks mean finer-grained graphs. |
| `run_in_background` | `False` | Return immediately (`status="running"`); `await result` later. |
| `self_improvement` | `True` | `improve()` after the graph is built. `False` (or `IMPROVE_AUTO_ENABLED=false`) skips that extra work. |

Worst-case concurrent LLM calls are about
`data_per_batch × min(chunks per document, chunks_per_batch) × 2`, all in
flight at once unless `LLM_MAX_CONCURRENT_REQUESTS` is set (below). The rate
limiter only spaces out when calls start; the concurrency cap bounds how many
run at the same time.

Several datasets in one `cognify(datasets=[...])` call run one after
another, not in parallel.

### 3. LLM throttling and models

| Env var | Default | Notes |
|---|---|---|
| `LLM_RATE_LIMIT_ENABLED` | `false` | Turn on a requests-per-interval limit |
| `LLM_RATE_LIMIT_REQUESTS` / `LLM_RATE_LIMIT_INTERVAL` | 60 / 60 s | 10 requests for local providers (Ollama, llama.cpp, LM Studio) |
| `AUTO_RATE_LIMIT` | `true` | On a 429/503/529 or timeout, throttles through the limiter until no such error has been seen for 900 s (LLM calls) or 60 s (embedding calls); each side throttles on its own |
| `LLM_MAX_CONCURRENT_REQUESTS` | `0` (unlimited) | Max LLM requests in flight at once, per model and per process. Off for every provider until set. For a serial local server (Ollama, llama.cpp) match what it runs in parallel (Ollama's `OLLAMA_NUM_PARALLEL`), usually 1 to 4 |
| `LLM_EXTRACTION_MODEL` / `_PROVIDER` / `_ENDPOINT` / `_API_KEY` / `_API_VERSION` | the main model | Use a cheaper or faster model just for graph extraction |
| `LLM_SUMMARIZATION_*`, `LLM_QUERY_*` | the main model | Same, for summaries and for answering queries |
| `LLM_MAX_COMPLETION_TOKENS` | 16384 | Also caps the default chunk size (half of it) |
| `LLM_ARGS` | — | Extra litellm arguments merged into every call, e.g. a request `timeout` |

Structured-output calls retry with exponential backoff for at least two
attempts and four minutes before failing; auth, not-found, and quota errors
are not retried.

The rate limiter is built from the main model's settings. A stage routed to
a local model does not get the local default of 10 requests; set
`LLM_RATE_LIMIT_REQUESTS` yourself.

### 4. Embeddings

| Env var | Default |
|---|---|
| `EMBEDDING_BATCH_SIZE` | 32 texts per request |
| `EMBEDDING_MAX_CONCURRENT_REQUESTS` | Requests in flight at once for the whole process; 0 = no cap. Unless set: 128 for hosted APIs, 16 for `openai_compatible` (use it for self-hosted servers such as TEI), 4 for Ollama, LM Studio and fastembed. Indexing write batches admitted at once follow it; with 0, half of the free memory bounds them |
| `VECTOR_WRITE_BATCH_SIZE` | 128 rows per vector write, embedded in 32-text requests under the shared request concurrency limit |
| `EMBEDDING_RATE_LIMIT_ENABLED` / `_REQUESTS` / `_INTERVAL` | off / 60 / 60 s |

Embedding calls retry transient errors, rate-limit 429s included, with
exponential jitter until at least 3 attempts and 128 s have passed
(budget-exhaustion errors are terminal, not retried).
With `AUTO_RATE_LIMIT` on, an overload also throttles embedding calls by
itself until 300 s pass without one; set `EMBEDDING_RATE_LIMIT_ENABLED` to throttle them all
the time. Without any
credentials cognee embeds locally with fastembed (`perplexity-ai/pplx-embed-v1-0.6b`,
a 0.6B-parameter model), which runs on the CPU and blocks while it works: a few
chunks per second on a laptop. `EMBEDDING_PROVIDER=fastembed` with
`EMBEDDING_MODEL=BAAI/bge-small-en-v1.5` is about ten times faster and less accurate.

### 5. Skip the LLM for extraction

`remember(data, extractor="gliner")` builds the graph and summaries with a
local GLiNER model: no LLM calls, embeddings still run. The runtime installs
on first use (`GLINER_AUTO_INSTALL=false` to disable; then `pip install
"cognee[gliner]"`). See the `cognee-ingestion` skill for its limits.

### 6. Read latency

- **`AUTO_FEEDBACK=false`** is the biggest win for chat-style use: by default
  every answered turn (the default session is used when no `session_id` is
  passed) makes one extra LLM call to analyze feedback. Keep `CACHING=true` so session memory still works.
- **Pick a type without an LLM** when you need passages, not an answer:
  `CHUNKS`, `CHUNKS_LEXICAL`, `SUMMARIES`, `CODE`, `SKILLS`. Completion types
  make one LLM call; `GRAPH_COMPLETION_COT`, `_DECOMPOSITION`,
  `_CONTEXT_EXTENSION`, `GRAPH_SUMMARY_COMPLETION` and `TEMPORAL` make
  several; `NATURAL_LANGUAGE` makes one and retries (up to 3 attempts) only
  on an empty or failed query; `FEELING_LUCKY` adds one to pick the type.
- **Narrow the search**: pass `datasets=[...]` (one search runs per dataset)
  and a smaller `top_k` (per dataset, default 15; HYBRID gives it to each
  of its lanes, so its context grows and shrinks with it).
- `SESSION_SEARCH_MODE=concurrent` (default) overlaps the feedback analysis
  with the answer; `sequential` runs them back to back.

### 7. Several datasets at once

With access control on (the default), each dataset has its own databases.
`DATASET_QUEUE_MAX_CONCURRENT` (default 6, from `DATABASE_MAX_LRU_CACHE_SIZE`)
caps how many datasets are processed at once in one process, and
`SUBPROCESS_IDLE_TTL_SECONDS` (600) keeps idle database workers warm.
`DATASET_QUEUE_ENABLED` (default true) enforces that cap, releases
subprocess engines when a dataset's last scope exits (they stay warm for
`SUBPROCESS_IDLE_TTL_SECONDS` and close at once only when it is 0) and pins
in-use engines against eviction.
Setting it false removes the cap rather than disabling parallelism, and
risks file-lock leaks and engine eviction under parallel load, so keep it
on.

### 8. Scaling a deployment

Open-source cognee scales **vertically, in one process**:

- The API server runs one worker (`gunicorn -w 1`), and the improve and
  session locks, caches and semaphores are in-process only. More workers or
  replicas against the same data are not coordinated (the Helm chart README
  says to validate before scaling past one replica).
- The default embedded databases (SQLite, LanceDB, Ladybug) live on local
  disk. For production, use Postgres + PGVector and a graph-native backend
  such as Neo4j.
- `distributed/deploy/` holds one-click deploy templates (Modal, Fly,
  Railway, Render, Daytona), not a distributed runner.

> **For production scale:** horizontal scaling (distributed ingestion across
> workers), cognee's enterprise GLiNER extraction, and the production
> Postgres graph adapter are part of cognee's proprietary offering. Contact
> social@cognee.ai.

## Pitfalls

- **`CHUNK_SIZE`, `CHUNK_OVERLAP`, `CHUNK_STRATEGY`** (in `.env.template`) and
  `cognee.config.set_chunk_size()` etc. **have no effect on ingestion.** Pass
  `chunk_size=` to `remember()` instead.
- **`LLM_RATE_LIMIT_TOKENS` and `EMBEDDING_RATE_LIMIT_TOKENS` do nothing**;
  only request-count limits are enforced.
- **`FALLBACK_MODEL`** is used only when the main model rejects content on
  policy grounds, not when it is slow, down, or rate-limited.
- **`data_per_batch=None` crashes.** Omit the argument to get the default.
- **A background `cognify()`** is not tracked by
  `cognee.wait_for_background_tasks()` (a background `remember()` or
  `improve()` is). Await its pipeline status yourself.
- **Big default chunks with a small local embedder.** The default chunk size
  follows the configured embedding limit (8191), even for fastembed's
  512-token model. Pass a smaller `chunk_size` for local embedding models.
- Benchmark with `CACHING=true`: with it off you measure cognee without its
  memory layer.

## How it works

`remember()` → `add()` → `cognify()`: every document of the dataset is
scheduled at once, `data_per_batch` of them run concurrently, and each runs
the task chain (classify, chunk, extract graph + summarize, store). Tasks
receive their input in batches of `chunks_per_batch`.
`extract_graph_and_summarize` runs extraction and summarization together,
each gathering one LLM call per chunk in the batch. Every LLM call passes
through one process-wide rate limiter and, when `LLM_MAX_CONCURRENT_REQUESTS`
is set, waits for a free slot of its model's concurrency cap (a streamed
answer holds its slot until the stream ends).

- Cognify task list and defaults: `cognee/api/v1/cognify/cognify.py`
- Concurrency (`data_per_batch` semaphore): `cognee/modules/pipelines/operations/run_tasks.py`
- Task batching: `cognee/modules/pipelines/tasks/task.py`, `run_tasks_base.py`
- LLM calls per chunk: `cognee/tasks/graph/extract_graph_and_summarize.py`
- Chunk-size default: `cognee/infrastructure/llm/utils.py:get_max_chunk_tokens`
- LLM config, rate limits, stage routing: `cognee/infrastructure/llm/config.py`,
  `cognee/shared/rate_limiting.py`, `cognee/shared/overload_policy.py`,
  `cognee/infrastructure/llm/retry_config.py`
- Embedding config: `cognee/infrastructure/databases/vector/embeddings/config.py`
- Dataset queue: `cognee/infrastructure/databases/dataset_queue/queue.py`
- Cost estimate: `cognee/modules/cognify/estimator.py`

## Extending it

- Benchmarks: `cognee/tests/performance/` (`batch_add_cognify_test.py`,
  `locust_performance_analysis.py`, and `statistics_percentile/` for p50–p99
  runs with mocked or replayed LLM calls). Measure before and after a change.
- Retrieval quality and cost: `cognee/eval_framework/` (`python -m
  cognee.eval_framework`; Modal runs cost money).
- A new pipeline task that calls an LLM should keep `needs_llm=True` and go
  through `LLMGateway`, so it shares the rate limiter and retry policy.
