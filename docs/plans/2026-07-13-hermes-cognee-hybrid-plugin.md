# Hermes Cognee Hybrid Plugin Implementation Plan

> **For Hermes:** Use focused implementation agents, then separate spec-compliance and code-quality reviews.

**Goal:** Combine the official Cognee Hermes integration's resilience and lifecycle patterns with Steve's production-safe canonical-dataset, node-set, typed-entry, ontology, and direct HTTP features, and restore healthy bounded recall.

**Architecture:** Keep Steve's HTTP API client as the production default whenever a Cognee URL is configured. Add official upstream ergonomics and hardening incrementally behind parity tests: canonical URL/key aliases, explicit mode resolution with no silent fallback, bounded/cancellable calls, deterministic shutdown, safe session IDs, and optional SDK-remote operation only when UUID/node-set/ontology forwarding is preserved. Fix the server API-key authentication query so an in-flight recall does not retain a request-scoped Postgres connection and starve the pool.

**Tech Stack:** Python 3.11/3.12, Hermes `MemoryProvider`, httpx/aiohttp, Cognee 1.3.0-local, FastAPI Users, SQLAlchemy async, pytest, ruff.

---

### Task 1: Lock down hybrid behavior with regression tests

**Objective:** Define preserved local invariants and newly adopted upstream behavior before implementation.

**Files:**
- Modify: `plugins/memory/cognee/tests/test_phase1_helpers.py`
- Create: `cognee/tests/unit/api/test_cloud_client_hermes_parity.py`
- Create: `cognee/tests/unit/modules/users/test_api_key_user_manager.py`

**Steps:**
1. Add tests for canonical URL/key aliases while preserving `COGNEE_API_URL` / `COGNEE_API_TOKEN` precedence.
2. Add tests that an explicitly requested SDK mode failure never silently falls back to HTTP.
3. Add tests for safe session components (`[A-Za-z0-9-_.]`, trim, 120-character cap) without changing ordinary UUID session IDs.
4. Add tests that bridge timeouts cancel the submitted future.
5. Add tests that configured recall/write/improve/connect/shutdown timeouts are parsed, bounded, and used.
6. Add tests that shutdown joins tracked threads, closes the HTTP client, disconnects SDK remote state, and stops only the provider's own bridge.
7. Add tests that default recall remains `CHUNKS`, `only_context=true`, canonical UUID-pinned, and node-set scoped; broadening requires the explicit `search_all_accessible=true` gate, not merely empty filters.
8. Add CloudClient tests for UUID, node-set, ontology key, session IDs, and auth-header forwarding.
9. Add UserManager test proving API-key resolution uses one self-contained session and never calls the request-scoped `user_db.get()`.
10. Add end-to-end router regressions for remote remember controls and UUID-only add/cognify/improve routing.
11. Run focused tests and confirm new tests fail for the intended missing behavior.

### Task 2: Adopt upstream connection/config semantics without losing local routing

**Objective:** Add canonical aliases and explicit deterministic modes while retaining HTTP API mode as Steve's configured production path.

**Files:**
- Modify: `plugins/memory/cognee/__init__.py`
- Modify: `plugins/memory/cognee/plugin.yaml`

**Steps:**
1. Resolve URL from `COGNEE_API_URL`, then `COGNEE_BASE_URL`/legacy service alias; resolve auth from `COGNEE_API_TOKEN`, then `COGNEE_API_KEY`.
2. Stop implicitly sending `LLM_API_KEY` as a Cognee auth credential; allow it only through an explicit legacy opt-in if retained.
3. Add explicit mode parsing (`auto`, `api`, `sdk-remote`, `direct`) and reject contradictory/missing prerequisites.
4. When SDK remote is explicitly selected, surface connection/parity errors and mark the provider inactive; never silently switch modes.
5. Preserve current `api` selection for Steve's profile and direct mode for explicit embedded/single-process use.
6. Record resolved mode and sanitized non-secret failure details in `cognee-state.json`.

### Task 3: Make asynchronous calls bounded and teardown deterministic

**Objective:** Prevent timed-out recall/write calls and plugin teardown from leaving ghost tasks, HTTP clients, or threads alive.

**Files:**
- Modify: `plugins/memory/cognee/__init__.py`

**Steps:**
1. Give each provider its own `AsyncBridge` instead of a module-global singleton.
2. Submit under the same lock used by shutdown; on `Future.result()` timeout, cancel the future and allow coroutine cleanup before returning the timeout.
3. Add configurable positive timeouts: connect, request, recall, write, improve, shutdown, and improve-trigger join.
4. Track all background threads (prefetch, sync, explicit memory write, pre-compress, delegation, improve trigger).
5. Reject new background work once shutdown begins.
6. In `shutdown()`, spend one shared deadline—including cancellation cleanup grace—across tracked-work joins, HTTP/SDK closure, task cancellation, and event-loop shutdown; atomically restore another provider's SDK compatibility-global client rather than disconnecting it.
7. Use operation-specific timeouts at every hook/tool call instead of hard-coded 20/45/60/120/300-second mixtures.

### Task 4: Make ontology registration safe and idempotent

**Objective:** Eliminate repeated startup HTTP 400 responses while ensuring changed TTL content creates a new usable ontology key.

**Files:**
- Modify: `plugins/memory/cognee/__init__.py`
- Modify: `plugins/memory/cognee/tests/test_phase1_helpers.py`

**Steps:**
1. Convert Turtle to deterministic RDF/XML bytes as today.
2. Derive a safe ontology key from stem plus a short SHA-256 content digest.
3. List existing ontologies once via `GET /api/v1/ontologies` and skip upload when the digest key already exists.
4. Treat a duplicate-key race as idempotent success only when the server error explicitly says that exact key already exists.
5. In SDK-remote mode, use the same authenticated API sidecar for ontology registration and pass resulting `ontology_key` values through remote remembers.
6. Set `ontology_profile=true` only when every configured file is loaded or registered.

### Task 5: Bring the native SDK remote path to feature parity

**Objective:** Keep SDK remote opt-in, but make it preserve Steve's routing when enabled.

**Files:**
- Modify: `cognee/api/v1/serve/cloud_client.py`
- Create/modify: `cognee/tests/unit/api/test_cloud_client_hermes_parity.py`
- Modify: `plugins/memory/cognee/__init__.py`

**Steps:**
1. Forward `dataset_id` as `datasetId` instead of always sending `datasetName`.
2. Forward `node_set`, `ontology_key`, supported graph/config controls, session IDs, and explicit background flags.
3. Detect JWT-like tokens and use `Authorization: Bearer <redacted>`; use `X-Api-Key` for opaque keys.
4. In plugin SDK calls, pass `dataset_ids=[UUID(...)]` to recall and a UUID to improve instead of leaking a singular string `dataset_id` into incompatible signatures.
5. Add a local signature-aware parity check before SDK-remote activation and leave HTTP mode as the documented default until all parity tests pass.
6. Route all SDK-remote operations through the provider's returned instance client and require callable `remember`, `remember_entry`, `recall`, `improve`, and `forget` capabilities that accept the production keyword contract.
7. Forward improve customization plus remember `self_improvement`/plural `session_ids` through CloudClient and both HTTP routers.

### Task 6: Remove API-key authentication pool starvation

**Objective:** Ensure long recall requests do not hold a request-scoped Postgres connection after API-key authentication.

**Files:**
- Modify: `cognee/modules/users/get_user_manager.py`
- Create: `cognee/tests/unit/modules/users/test_api_key_user_manager.py`

**Steps:**
1. Resolve the API key and eagerly loaded user in the same short-lived local SQLAlchemy session.
2. Do not call `self.get()` on FastAPI Users' request-scoped `user_db` from `get_by_token()`.
3. Preserve eager `roles`/`tenants` loading so returned detached users remain safe for background/route use.
4. Run focused auth tests and inspect `pg_stat_activity` after repeated authenticated health/recall probes.

### Task 7: Documentation, review, and live verification

**Objective:** Prove the hybrid works from unit tests through the running Hermes profile.

**Files:**
- Modify: `plugins/memory/cognee/README.md`
- Modify: `plugins/memory/cognee/plugin.yaml`
- Create: `cognee/tests/unit/api/v1/remember/test_remember_router_controls.py`
- Update Cognee operations reference after verified results.

**Steps:**
1. Document preserved local features, adopted upstream behavior, aliases, fail-closed UUID/node-set scoping, modes, timeouts, ownership, and SDK parity gate.
2. Run ruff/format/py_compile on changed files.
3. Run plugin, CloudClient, auth, recall, and ontology focused tests.
4. Run an independent spec-compliance review against all invariants.
5. Run an independent code-quality/security review and fix findings.
6. Rebuild/recreate only affected services (`cognee`; `cognee-mcp` only if shared installed code requires it).
7. Verify `/health`, zero long-lived `idle in transaction` auth sessions, zero fresh QueuePool timeout lines, and active Hermes plugin state.
8. Run authenticated UUID/node-set-scoped CHUNKS recall and `cognee_search`; require bounded successful responses.
9. Reinitialize the profile twice and verify ontology registration remains successful/idempotent with `ontology_profile=true` and no fresh HTTP 400.
10. Commit only intended plugin/core/test/docs paths; do not add unrelated untracked operational files.

## Intended working-tree paths

Stage only these exact repository paths if Steve later requests a commit:

- Plugin: `plugins/memory/cognee/__init__.py`, `plugins/memory/cognee/plugin.yaml`, `plugins/memory/cognee/README.md`, `plugins/memory/cognee/tests/test_phase1_helpers.py`.
- Core: `cognee/api/v1/serve/cloud_client.py`, `cognee/api/v1/remember/remember.py`, `cognee/api/v1/remember/routers/get_remember_router.py`, `cognee/api/v1/improve/improve.py`, `cognee/api/v1/improve/routers/get_improve_router.py`, `cognee/modules/users/get_user_manager.py`.
- Tests: `cognee/tests/unit/api/test_cloud_client_hermes_parity.py`, `cognee/tests/unit/api/v1/session/test_session_memory_flows.py`, `cognee/tests/unit/api/v1/remember/test_remember_router_controls.py`, `cognee/tests/unit/api/v1/improve/test_improve_remote_dispatch.py`, `cognee/tests/unit/modules/users/test_api_key_user_manager.py`.
- Plan: `docs/plans/2026-07-13-hermes-cognee-hybrid-plugin.md`.

The profile-scoped durable operations reference lives outside this repository at `~/.hermes/profiles/cognee/skills/cognee/cognee-operations/references/`; it was updated separately and must not be staged into Cognee. Never use `git add .` in this working tree because it contains unrelated operational and secret-bearing untracked files.

## Execution results

Implementation and initial runtime acceptance completed on the post-merge `cognee-ladybug` tree.

- Initial focused hybrid/plugin/core/session suite: `148 passed`.
- Post-review-fix combined plugin/CloudClient/session/improve/router suite: `170 passed`; Ruff, byte-compilation, and `git diff --check` passed on the intended paths.
- Final independent-review fix set plus neighboring remember-entry/improve/auth contracts: `210 passed`; Ruff check, Ruff format check, byte-compilation, and `git diff --check` passed. Added an actual FastAPI multipart route regression, canonical `dataset_id` forget transport coverage, session-id merge/deduplication, strict SDK signature validation, profile-aware fail-closed availability (including malformed profile JSON and the SDK/serve prerequisite), deadline-budgeted cancellation delivery/cleanup, initialization/shutdown owner-race coverage, stable-session switch routing, and generation-aware final-write-before-improve sequencing that leaves failed writes retryable.
- Ad-hoc `/tmp/hermes-verify-*` behavioral verifier: passed mode hard-failure, semantic ontology identity, bridge closure, safe retry policy, CloudClient auth/improve parity, and UUID-only permanent remember routing; the temporary verifier and older `/tmp/verify_cognee_*` scripts were removed afterward.
- Broader API run: `273 passed`; it exposed one real UUID-only permanent remember duplicate-keyword defect, which was fixed and then passed its complete `36`-test session-memory file. The remaining `17` errors are the suite's shared asyncpg engine crossing per-test event loops, not failures in the changed call paths.
- Review fixes added fail-closed remote UUID validation, node-set-inheriting recall defaults, all-transport `only_context`, complete kwargs/profile blank/false precedence, instance-local SDK/API routing, one-probe half-open behavior, one-deadline cleanup, required-ontology fail-closed initialization, deduplicated lifecycle improve, and observable/redacted improve failures. Empty plural filters now reapply profile scope unless `search_all_accessible=true`; remote forget is canonical-UUID pinned and rejects alternate per-call targets.
- API container health after restart: `ready`, `healthy`, version `1.3.0-local`.
- Five authenticated canonical-UUID/node-set-scoped CHUNKS recalls: HTTP 200 in 1.3–2.2 seconds each.
- Postgres after repeated API and SDK recalls: zero `idle in transaction` sessions; no fresh pool, traceback, recall, or ontology errors since the container's current `StartedAt`.
- API ontology initialization produced `ont_kanban_d9f4053836bc`; a second initialization was instrumented to fail on any upload attempt and performed no duplicate upload. `ontology_profile=true`.
- Opt-in SDK-remote read-only smoke: connected, canonical scoped recall succeeded, and shutdown disconnected/cleared remote state.
- Hermes activation: `cognee (local) ← active`; integrated `cognee_search` returned scoped results.

The live runtime acceptance above predates the final review-fix source changes. Those changes are unit/quality verified but have not been rebuilt into the running container; repeat the bounded runtime acceptance before deployment rather than treating the earlier container smoke as proof of the final source revision.

No commit was made because Steve did not explicitly request one. The intended files remain isolated for review; unrelated untracked operational files were not staged or modified.
