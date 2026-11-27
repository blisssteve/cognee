---
name: cognee-migrations
description: Use when dealing with cognee database migrations — understanding when they run automatically, checking or repairing migration state with cognee-cli upgrade/downgrade/stamp/current, a write blocked by a failed migration, authoring a new Alembic (relational schema) revision or a graph/vector data migration, or moving data between systems (relational DB import, memory export/import).
---

# Database migrations

cognee has **two migration chains**, run together:

| Chain | Changes | Lives in | Revision stored in |
|---|---|---|---|
| **Relational schema** (Alembic) | Tables and columns of the relational DB (users, datasets, ACLs, pipeline runs, …) | `cognee/alembic/` (`alembic.ini` is in `cognee/`) | `alembic_version` table |
| **Graph/vector data** | Cross-store data rewrites (re-keying node ids, adding graph columns) across graph DB, vector DB and relational ledger | `cognee/modules/migrations/` (`registry.py`, `versions/`) | Per dataset: `dataset_database.migration_revision` (access control on). Globally: `global_database_version.global_migration_revision` (access control off) |

## Use it

### Temporary old-runtime recovery

When an older runtime must serve an already-newer relational schema, preserve the truthful Alembic head and restore only the required legacy schema contract. Use a separately reviewed, identity-bound relational-only startup bypass rather than disabling all automatic migrations: the latter can also disable dataset write guards. Keep backend access control enabled, verify the effective startup path and recorded deployment-version branch, and prove existing dataset guards remain active. Read `references/compatibility-repairs.md` before proposing this transitional recovery; a compatibility shim is not an upgrade or a permanent deployment configuration.

### Recovery acceptance gates

Treat database compatibility, application startup, authenticated retrieval, safe mutation and restored automation as separate gates. A health endpoint can report ready while operation logging fails; an ORM test or read-only rescue endpoint does not establish normal API/MCP recovery. Keep a single explicit checklist and continue execution through the requested recovery scope, reporting partial availability accurately rather than restarting the review cycle after every subagent result.

Review every generated execution wrapper as well as its SQL: reject cloned cluster identifiers, dynamically accepted target identities, host paths passed to container-local `psql -f`, and freeze flags that accept any nonempty value. Read the real target identity independently, bind it inside the mutation transaction, and pass SQL via stdin when it remains on the host. See `references/compatibility-repairs.md` for the validated additive-repair recipe and service-boundary checks.

### Isolated upgrade acceptance

Before a production cutover, run the exact candidate against identity-bound restored stores and compare before/after graph counts, vector rows and metadata. Treat data-chain revision, adapter-storage synchronization and recorded application version as separate checkpoints: reaching the chain head does not prove adapter index building finished. Never infer a stall from a quiet wrapper log or an API healthcheck on a Python-only probe; inspect database activity and index-build progress first.

Preflight the complete offline fixture configuration before launching a long run, including embedding dimensions and tokenizer assets, so initialization does not unexpectedly download models or call paid inference. Keep one execution owner; delegate small bounded reviews with clear inputs and acceptance criteria, and investigate repeated harness failures directly rather than restarting broad delegation cycles.

Separate probe outcome, wrapper/reporting outcome and cleanup outcome. Preserve raw evidence before cleanup, parse exactly one complete structured receipt, and recover a reporting-only failure from retained evidence without rerunning expensive migrations. Label recovered receipts explicitly and preserve the original failure record. Report the crux first: actual database progress or verified result, remaining gate, and production state; never call a partial gate an upgrade completion.

Before executing a deployment wrapper, verify every snapshot table against the live catalog (`SELECT to_regclass('public.<table>')`) and derive the expected Alembic head from the pinned candidate's migration definitions, not release-number guesses. Compare preserved entity/vector/graph counts separately from migration versions: schema revisions can legitimately change, while an older application can already be serving a newer stamped schema. Record both heads and assert the independently established target after migration.

Reproduce each review finding against the exact reviewed file and a focused test before applying its proposed fix. A reviewer can cite nonexistent code or an unrelated migration revision; preserve the review, distinguish confirmed blockers from disproven claims, and verify the final artifact rather than accepting the verdict or running unchanged baseline tests.

Mark a failed create/start call as an uncertain candidate-start attempt until actual container identity, start time and database state resolve it; Compose can partially start a candidate before returning nonzero. Do not automatically resume old code merely because the deployment command failed. Restrict automatic pre-candidate recovery to independently verified original container IDs/images and their recorded restart policies, and stop the maintenance-hold refresh thread before removing its sentinel so it cannot recreate the hold after successful recovery.

Read [offline fixture acceptance](references/offline-fixture-acceptance.md) for configuration, database progress queries and receipt recovery.

### They run by themselves

`run_migrations()` applies the relational chain first, then the data chain.
It runs:

- at API server startup (and in the Docker `entrypoint.sh` before gunicorn);
- on the first write in an SDK or CLI process (`remember`, `add`, `cognify`,
  `improve`, memory imports), once per process;
- when you call `await cognee.run_migrations()`.

A fresh database is built by running the whole chain (no stamping). At
head, the first run in each process still does a no-op Alembic upgrade plus
a scan of the per-database revision rows; later calls in the same process
are skipped by an in-memory flag. `ENABLE_AUTO_MIGRATIONS=false`
turns off all automatic runs; then run `cognee-cli upgrade` yourself.

Concurrent processes are serialized by a migration lock: a Postgres advisory
lock (works across hosts) or a file lock next to the SQLite DB (one host
only).

### Contain an application/schema mismatch before repair

1. Read schema state directly through a read-only database connection and compare it with the exact running application's models and startup code. A healthy HTTP endpoint does not prove operation safety: exercise representative reads and event/session recording only after repair is reviewed and isolated.
2. Freeze application and SDK writers with approval; keep database engines running. Inspect reconcilers, timers and backup cleanup before relying on a maintenance sentinel: its freshness may expire or another job may remove it. Record original container restart policies and relevant job/timer states before changing them. For a reconciler that revives exited restart-policy containers, temporarily set only the affected app containers to `--restart=no` and verify both their exited state and effective policy; stop the relevant timer/service and pause writer jobs when necessary. A Compose recreation or explicit start can bypass this freeze, so retain one mutation owner and prohibit competing deployment work. Verify remaining database activity and distinguish preservation `pg_dump` connections from application writers. Restore only recorded prior automation states after recovery acceptance, not indiscriminately.
3. Preserve distinct pre-change and incident-state dumps with checksums and restore verification; never overwrite the only pre-migration copy. Wait for the dump process to exit successfully before handing the archive to a restore worker; a growing file is not a completed backup. A readable `pg_restore -l` proves only archive-table-of-contents readability, not a successful restore. Restore into a fresh isolated database and verify schema, row counts and identity mappings; do not reuse a deliberately altered fixture clone as full-fidelity incident evidence. Check free space before duplicating large archives or databases. Keep graph/vector consistency and post-backup writes in view before considering a whole-database restore.
4. Rehearse any repair against an incident-state clone and review it independently before production. Use [identity-bound compatibility repairs](references/compatibility-repairs.md) for fail-closed target checks, transactional fingerprints and negative tests. A proposed additive compatibility column is not a validated recovery until the exact old runtime reads/writes, startup and restart behaviour pass on the clone. Inspect both the running image and its effective source mounts, not just the checkout or image digest: a host bind can hide packaged code, and an old Alembic script set may reject a newer stored revision even after the missing column is restored. Review entrypoint migration execution separately from application lifespan and first-write hooks; bypassing only one entry point does not prevent the others. If considering `ENABLE_AUTO_MIGRATIONS=false`, trace its effect on both startup and write guards in that exact image; disabling migration execution can also bypass failed-dataset write protection. Do not resume writes to unverified datasets without an independently enforced restriction. Preserve newer association tables and inspect cardinality before backfill; do not choose arbitrary values for multi-valued mappings.
5. Keep migration markers truthful. Do not blindly downgrade, stamp backward, clear dataset failures or reset the global marker to make the old app appear healthy. Inspect both migration chains and the candidate's down functions: JSON-key deletion can be irreversible, and a many-to-many association cannot always downgrade to one column without loss.
6. If old and new session representations coexist temporarily, designate a single writer generation and define a frozen reconciliation before a later upgrade. Restoring a legacy column does not make old writers populate the new association table, and an already-stamped migration will not automatically repeat its copy. Avoid adding untested bidirectional triggers as an incident shortcut. Define reconciliation for reassignment, nulling and deletion as well as insertion; an insert-only union leaves stale associations behind. Preserve a frozen association baseline so later reconciliation can detect conflicts rather than invent authority. Preserve preexisting and newly introduced error markers separately; counts of failed dataset migrations alone prove neither corruption nor safety. Keep the upgrade blocked until recovery is verified, and document unresolved historical-data recovery separately from service restoration.

### Check and repair

```bash
cognee-cli current                   # stamped revision per database, and the last failure
cognee-cli history                   # the data chain, newest first
cognee-cli upgrade                   # relational to head, then data chain to head
cognee-cli upgrade <slug>            # data chain up to and including <slug>
cognee-cli upgrade --alembic <rev>   # pin the relational target
cognee-cli downgrade <slug|base> [--dataset UUID ...] [--alembic REV] [--force]
cognee-cli stamp <head|base|slug> [--dataset UUID ...] [--force]
```

- The positional revision is always a **data-chain slug**; relational
  targets go through `--alembic`.
- `downgrade` rewrites data and asks for confirmation. It only reverts
  spans where every migration defines a `down()`, and leaves the relational
  schema alone unless you pass `--alembic`.
- `stamp` changes only the stored data-chain revision, without running
  anything. Use `stamp base --dataset <id>` and then `upgrade` when a
  database's data drifted from its stamp (for example after restoring a
  backup); the chain is idempotent and converges it.
- `upgrade` runs even with `ENABLE_AUTO_MIGRATIONS=false`.

### Repeated migration failures and retry suppression

Correlate repeated missing-catalog errors with exact dataset UUIDs, mappings, owners, activity and existing failure state before proposing cleanup; duplicate dataset names are not identity, and inactivity alone does not establish retirement. Keep failed targets blocked and preserve their mappings and errors until their owner and lifecycle are verified.

Do not deploy a process-wide cooldown that returns cached failed UUIDs or cached success across a change of effective database, ACL mode or dataset mappings: the write guard could authorize a different target using stale results. Do not treat a missing `migration_last_error` as proof of success unless failure recording and reads are authoritative and fail closed; best-effort audit bookkeeping can itself fail. A safe retry design must establish current target identity and effective user/ACL, preserve target-specific blocking, coordinate concurrent runs and cancellation, and test scope changes, explicit retry and recovery. If these guarantees cannot be demonstrated, leave the existing behavior intact rather than trade safety for quieter logs.

### A write is blocked

If a dataset's data migration failed, writes to that dataset are refused
until it succeeds (with access control off, any failure blocks all writes).
The server still starts. Run `cognee-cli current` to see the error, fix the
cause, then `cognee-cli upgrade`. A failed run is retried on the next start
or write.

### Moving data between systems (not schema migrations)

| Goal | Use |
|---|---|
| Turn an existing relational database into a graph | `migrate_relational_database(graph_db, schema)` (`cognee/tasks/ingestion/migrate_relational_database.py`), with the source DB set by `MIGRATION_DB_PROVIDER` / `_PATH` / `_NAME` / `_HOST` / `_PORT` / `_USERNAME` / `_PASSWORD`. Examples: `examples/demos/ingestion_and_migration/` |
| Back up a dataset, or move it to another cognee instance | A COGX archive, see below |
| Export a dataset's graph for other tools | `await cognee.export(dataset, format=...)`: `"json"`, `"graphml"` or `"cypher"` write a file (one way: cognee can't import them back); `"pydantic"` (default) returns typed DataPoint objects in memory |
| Import from another memory system (Mem0, Zep/Graphiti, Letta, LangMem) | Build a `MemorySource` (`cognee/modules/migration/sources/`) and pass it to `await cognee.remember(source, dataset_name=...)` |

There is no tool that moves a whole deployment from one database backend to
another.

#### COGX archives

COGX (Cognee eXchange, `cognee/modules/migration/cogx.py`) is cognee's
portable memory format and the only export format cognee can import back.
An archive is a directory with a `manifest.json` (COGX version, source
system, the dataset's data-migration revision) and one JSONL file per record
kind (`documents`, `episodes`, `entities`, `facts`, `memories`,
`memory_blocks`), plus `nodes.jsonl` with the raw graph nodes. The Mem0,
Zep, Letta and LangMem importers also translate into COGX records first.

Since COGX 0.2 every record also carries an optional OMP header, the fields
proposed to the Open Memory Protocol exchange group: `origin` (first system
and id, kept across copies), `content_hash` (sha256 of the body, for dedupe;
distinct from an integrity checksum), `subject`, `semantic_kind` (fact,
decision, commitment, procedure, preference, observation, other),
`valid_from`/`valid_to` with `invalidated_by`, `evidence[]` (role, ref,
confidence), `confidence` (outcome, verified_at, verified_by, score),
`version`, `content_type` (the body's format), `tags`, a record `checksum`
stamped by the writer, and provenance as `contributors[]` (role, actor,
kind, at) with the `accountable` human and `ai_involvement`. The
cognee exporter fills what it can read from the graph and declares the rest
in the manifest's `coverage` map. The loader keeps the header as one
`omp_header` JSON in a data item's external metadata, on Entity nodes and on
fact edges, so a re-export preserves it; a chunk re-exports with its
document's header. A record with no `origin` originates at its own
`external_system`/`external_id`, so a Mem0 memory stays Mem0's.
0.1 archives read unchanged.

Use it to back up and restore a dataset, or to copy one to another cognee
instance:

```python
from cognee.migration import COGXArchiveSource

await cognee.export("my_dataset", format="cogx", destination="backup_cogx")
await cognee.remember(COGXArchiveSource("backup_cogx"), dataset_name="my_dataset")
```

- A restore defaults to `mode="preserve"`: the archived graph is written
  back as-is, with no LLM calls. `mode="hybrid"` also re-cognifies the raw
  content; `mode="re-derive"` ignores the archived graph and extracts again
  (costs LLM tokens).
- `cognee.push()` / `cognee-cli push` does the same to Cognee Cloud: it
  exports to COGX, packs it as a `.cogx.tar.gz` and uploads it, and the
  receiving instance restores it (preserve mode unless you pass `mode=`).
- `export(..., include_permissions=True)` also writes `permissions.json`
  with the dataset owner and ACL grants, **including password hashes**, so
  the restore recreates working accounts. Treat that archive as a secret.
- An archive written by a newer major COGX version is rejected with a
  `ValueError`; upgrade cognee on the importing side.

## Pitfalls

- **Never regenerate `cognee/alembic/frozen_schema.py`.** It is the
  certified base schema the initial revision builds from, pinned by
  `cognee/tests/unit/test_frozen_schema_seal.py`. Schema changes ship as
  new revisions at head.
- **Never hand-type an Alembic revision id.** Hand-typed patterns
  (`a1b2c3d4e5f6`, …) already collided with a downstream chain that vendors
  this one (`b2c3d4e5f6a7`). Generate ids with `alembic revision`.
- **Never rename, remove, or reorder a data-chain entry.** The slug is what
  deployed databases store; an unknown stored slug disables the chain for
  that database.
- **A model change and its migration land together.** CI's "Migration/Model
  Lockstep Guard" fails otherwise.
- **The relational schema cannot be downgraded below the data-bookkeeping
  revisions** unless the data chain goes to `base` in the same call.
- `alembic.ini` is always the packaged one; `COGNEE_ALEMBIC_PATH` or
  `--alembic-path` only changes the scripts directory (for vendored chains).

## How it works

`run_migrations()` (`cognee/modules/migrations/startup.py`) takes the
migration lock, decides fresh vs existing (a `users` or `alembic_version`
table exists), runs Alembic in-process on a worker thread, then walks the
data chain per database with `runner.run_database_migrations`, stamping
after every step. After the chain, it syncs vector-adapter storage when the
recorded `cognee_version` differs from the library's
(`versions/adapter_storage_migration.py`, not a chain entry).

- Relational: `cognee/alembic.ini`, `cognee/alembic/env.py`,
  `cognee/alembic/versions/`, `cognee/alembic/frozen_schema.py`
- Data chain: `cognee/modules/migrations/` (`README.md` is the authoring
  contract; `registry.py`, `migration.py`, `runner.py`, `startup.py`,
  `versions/`)
- CLI: `cognee/cli/commands/migrate_command.py`

## Extending it

### A new Alembic revision

```bash
cd cognee                              # the directory with alembic.ini
uv run alembic revision -m "add foo to data"
```

The DB URL comes from the live relational engine, so your normal `.env`
settings apply. Follow the recent revisions (for example
`versions/e7f9a1c3d5b8_add_data_dataset_created_index.py`):

- **Idempotent and guarded:** inspect first (`sa.inspect(op.get_bind())`)
  and skip when the table is missing or the column/index already exists.
- **Branch on dialect** (`conn.dialect.name == "postgresql"`) for
  Postgres-only SQL. For Postgres enums use `postgresql.ENUM(...,
  create_type=False)` and create the type up front with `checkfirst`.
- **SQLite cannot drop or alter columns in place:** use
  `op.batch_alter_table(...)`.
- **Indexes:** plain `CREATE INDEX IF NOT EXISTS` inside the migration
  transaction, not `CONCURRENTLY` (which releases the version-row lock and
  lets concurrent workers into the same build). Repair invalid Postgres
  indexes via `pg_index.indisvalid`.
- A new model module outside the usual import path must be imported in
  `cognee/alembic/env.py`, or autogenerate will not see it.

### A new data migration

Read `cognee/modules/migrations/README.md` first. In short:

1. Write a module in `cognee/modules/migrations/versions/` with
   `async def migrate(context)` (and optionally `async def downgrade(context)`);
   step 2 registers them as `up=` / `down=`.
2. Append `Migration(slug=..., cognee_version=..., up=..., down_revision=<previous slug>, down=...)`
   to `MIGRATIONS` in `registry.py`. The chain is validated at import
   (linear, unique slugs).
3. Make it idempotent and cheap on empty stores, and crash-safe: re-key
   derived stores (vectors, ledger) first and rename in the graph last.
4. Freeze private copies of any logic you depend on; never import live
   models that may change later.

### Tests

- `cognee/tests/e2e/migrations/test_migration_model_lockstep.py` (+
  `schema_baseline.json`): the lockstep CI job.
- `cognee/tests/unit/test_run_migrations.py`: single Alembic head, startup
  behaviour.
- `cognee/tests/unit/test_frozen_schema_seal.py`: frozen schema fingerprint.
- `cognee/tests/unit/modules/migrations/`: data-chain unit tests.
- `cognee/tests/migrations/test_migration_lockstep.py`: data chain against
  real stores (seed, down, up, verify).
