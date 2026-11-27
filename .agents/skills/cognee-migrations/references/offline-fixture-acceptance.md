# Offline migration fixture acceptance

## 1. Prepare the entire fixture before starting

- Before bulk staging, compare the selected archive's verified restore evidence with the required starting Alembic revision, application-version stamps and migration ledger. A pre-cutover backup can restore an older baseline than the release it helped deploy. Use a representative coherent capture or run the pinned preceding release's real migration on an isolated clone, then measure the resulting baseline before testing the target. Never stamp a revision or fabricate history to pass preflight; report the actual transition tested if exact baseline equivalence cannot be shown.
- Pin the pre-start singleton global ledger exactly. After stock startup in per-dataset mode, compare its ID, revision, historical error and creation time independently of the application version and ORM-managed `updated_at`. Verify the exact expected version and the timestamp transition against the observed startup window; check it again after retrieval. An actual version change advances `updated_at`, while a same-version replay need not. Hashing that timestamp as immutable can quarantine a healthy upgrade. Do not carry this invariant over to global mode without checking which ledger fields the global migration actually writes.
- Bind restored PostgreSQL, graph and vector stores to exact container/volume identities and canonical dataset UUID/owner. Keep production out of the fixture network and allow no external egress or paid inference.
- Set embedding configuration explicitly to match the restored vector dimensions; adapter construction may initialize an embedding engine even when the operation only builds indexes. For an OpenAI-compatible offline fixture, set `EMBEDDING_PROVIDER=openai`, a provider-qualified `EMBEDDING_MODEL`, `EMBEDDING_DIMENSIONS` matching the data, a fixture-only dummy key and `EMBEDDING_ENDPOINT=http://127.0.0.1:9/v1`. This makes accidental inference fail locally; it does not prove an operation never attempts inference.
- Preload required tokenizer assets into the stopped candidate, verify their expected checksum, and set `TIKTOKEN_CACHE_DIR` to the copied container directory. Test offline initialization before paying the cost of a full migration; a network-isolated run cannot fetch tokenizer resources implicitly.
- Inspect the effective candidate entrypoint, mounts, environment names and network. A migration probe should run the probe, not accidentally inherit the API server entrypoint. Exercise wrapper paths and actual orchestration functions in tests, not only mocked helpers.

## 2. Capture preservation evidence and migration checkpoints

Capture a before snapshot, execute the migration and adapter-storage synchronization, then capture an after snapshot. Require vector-row and metadata preservation as well as graph counts; equal counts alone do not establish content identity. Record the truthful data-chain revision and application version separately. A retry may begin with the chain already advanced by an earlier partial run: retain that provenance rather than claiming the retry independently exercised the original transition.

Adapter storage sync can create HNSW indexes after the data-chain head is recorded. Inspect index validity and sync failures before accepting completion. Existing production vectors should not be re-embedded merely to exercise migration compatibility.

## 3. Diagnose progress before retrying

Run read-only SQL in the exact cloned PostgreSQL instance, through the appropriate metadata database:

```sql
SELECT datname, state, wait_event_type, wait_event, left(query, 220)
FROM pg_stat_activity
WHERE pid <> pg_backend_pid() AND backend_type = 'client backend';

SELECT pid, command, phase, blocks_done, blocks_total,
       tuples_done, tuples_total
FROM pg_stat_progress_create_index;

SELECT migration_revision, cognee_version,
       migration_last_error IS NULL AS no_recorded_error
FROM dataset_database;
```

Scope mapping queries to the intended dataset using the inspected schema when several mappings exist. Active `CREATE INDEX` plus advancing progress is work, not a deadlock. Report block progress as phase-specific, never as a whole-migration ETA. A container's inherited HTTP healthcheck may be irrelevant to a Python-only job; combine actual process, SQL and stage evidence. If progress stops, inspect locks and activity rather than blindly increasing the timeout or relaunching.

## 4. Preserve and parse the result

Keep stdout, stderr, candidate exit code and stage diagnostics before removing the runner. Prefer a dedicated JSON receipt file with logs on stderr. If reading mixed output, use `json.JSONDecoder().raw_decode` at candidate object boundaries and require exactly one object containing the complete receipt schema, such as `status`, `dataset_id`, `verification`, `baseline` and `post_migration`.

Do not use `rfind('{\n')`: it selects the last nested object of pretty-printed JSON rather than the root receipt. Do not accept an arbitrary nested `status: SUCCESS` object either. Test parsing against actual retained output and against missing, ambiguous, nested and log-contaminated cases.

If the candidate exited successfully and all probe checks passed but receipt parsing failed, fix and exercise the actual parser against retained evidence. Preserve the original failed wrapper receipt and write a separate explicitly recovered receipt with source provenance. Do not rerun a long index build just to regenerate reporting output, and do not relabel the original wrapper exit as successful.

## 5. Verify cleanup and report scope

Read back the exact fixture containers: both must be stopped and attached only to `none`; verify the owned runner and temporary network are absent. Check production health/version separately. Distinguish probe acceptance from end-to-end wrapper success and from production cutover. A successful isolated integrity gate does not itself authorize deployment.
