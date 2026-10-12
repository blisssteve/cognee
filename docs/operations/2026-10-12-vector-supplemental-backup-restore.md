# Supplemental vector PostgreSQL backup + disposable restore verification (update t_cd25043d)

Scope: cover the per-dataset UUID vector stores that the native falkordb
scheduled backup deliberately excludes, with a dedicated streaming capture to
Windows and an isolated restore verifier. **Tooling only — no live dumps,
containers, builds, deploys, migrations, or merges have been run.** Live
execution is a parent-approved step, reviewed separately.

## Why

- `VECTOR_DB_PROVIDER=pgvector` runs on the same server as `cognee_db`.
- `scripts/cognee_falkordb_scheduled_backup.sh` dumps only `cognee_db` and
  excludes `public.dataset_database` row data (secret columns). The 17 UUID
  vector databases plus `cognee_db_broken_20260731_192141` are **not** in it.
- PostgreSQL data is bind-mounted at `/home/steve/cognee/data` on the WSL `/`
  filesystem (37 GB free of 1007 GB), so dumps must never stage in WSL.

## Verified facts (read-only, 2026-10-12)

| Fact | Value |
| --- | --- |
| Production container | `postgres` (running) |
| Image config / id | `pgvector/pgvector:pg17` / `sha256:9ae02a756ba16a2d69dd78058e25915e36e189bb36ddf01ceae86390d7ed786a` |
| Server version | PostgreSQL 17.6 (Debian 17.6-1.pgdg12+1) |
| psql role | `cognee` (there is no `postgres` role) |
| Non-template DBs | 17 UUID + `cognee_db` + `cognee_db_broken_20260731_192141` + `postgres` = 20 |
| In scope | 18 (17 UUID + legacy broken) |
| Excluded by design | `postgres` (maintenance), `cognee_db` (native archive) — recorded, never silent |
| Templates | `template0`, `template1` — recorded, never dumped |
| Inventory size (18 DBs) | 15 GB total |
| Disposable port | 55433 (free; 55432 is the native restore verifier's port) |
| Destination | `/mnt/c/cognee-vector-supplemental` (1.4 TB free; created on first apply) |
| Loopback 55433 | nothing listening |

## Files

| Path | Purpose |
| --- | --- |
| `scripts/cognee_vector_supplemental_backup.sh` | Read-only inventory + streaming `pg_dump -Fc` capture |
| `scripts/cognee_vector_supplemental_restore_verify.sh` | Disposable pinned-image restore + verification |
| `tests/test_vector_supplemental_tooling.py` | Fake-runtime tests (no docker, no production) |
| `docs/operations/2026-10-12-vector-supplemental-backup-restore.md` | This document |

## Safety contract

Both scripts are **dry-run by default**. Real work needs `--apply` **and** the
matching `CONFIRM_*` env var.

Capture (read-only against production):
- Identity gate: container running + image config match before anything else.
- Full inventory: every non-template DB classified. `postgres`/`cognee_db`
  `excluded_by_design`, templates recorded, everything else in scope.
- Fail closed: any DB that cannot be inventoried, connected, counted, or dumped
  is recorded with an error code and fails the run (exit 1). No silent drops,
  including orphan/broken databases.
- Capacity gate: free space on the target ≥ 1.15 × inventory bytes + 512 MiB.
- Target must be directly under `/mnt/c`, never under `/mnt/c/Users`.
- Secrets: `--exclude-table-data=public.dataset_database` always passed; if the
  table exists the DB is refused unless `--allow-dataset-database` is given.
  No credential on any command line, in any artifact, or in any log.
- Durable artifacts: per-DB `.dump` + metadata, `manifest.json` +
  `manifest.sha256`, and `run-receipt.json` written even on failure.
- Bounds: per-op timeouts (dump/count/inventory) and an flock against
  concurrent captures on the same target.
- Never stops, restarts, prunes, or writes to production.

Restore verification (disposable only):
- Preflight: schema v1, exactly 18 databases, every dump present with a
  matching SHA-256 and status `ok`; capture-declared errors block the run.
- Identity: the captured image id must exist locally — no substitution.
- One throwaway container on `127.0.0.1:55433` only, `POSTGRES_HOST_AUTH_METHOD=trust`
  (no credential exists to leak), uniquely-named volume, ownership label
  `cognee.supp.restore-run-id`.
- Port 5432 refused outright; the run fails closed if the port is in use.
- Dumps stream into `pg_restore` via stdin; the run directory is never mounted.
- Verifies every DB: presence, exact per-table counts, vector column metadata,
  index metadata, extension names.
- `restore-receipt.json` is written on success **and** failure (the Oct-12
  traceability defect does not recur).
- Cleanup removes only this run's recorded ids after re-verifying the
  ownership label; a mismatch refuses removal. Never prunes.

## Snapshot-consistency contract (no count race)

Default `--count-mode snapshot` runs, per database, inside one
`BEGIN ISOLATION LEVEL REPEATABLE READ` session:

1. `pg_export_snapshot()` → snapshot id.
2. Table list, per-table counts, vector columns, indexes, extensions read
   inside that transaction.
3. `pg_dump --snapshot=<id>` uses the same snapshot.

So counts and dump bytes cannot disagree because a writer committed between
them. Documented alternative: `--count-mode quiesced --quiesce-attestation TEXT`
for a parent-controlled writer-quiesced capture (counts taken before the dump,
attestation stored in the manifest). **Neither mode ever stops writers itself**
— no `pg_ctl stop`, no service halt, in tooling defaults.

## Command contract

### Capture — dry run (default, safe)

```bash
scripts/cognee_vector_supplemental_backup.sh \
  --target-root /mnt/c/cognee-vector-supplemental
```

Prints the classified inventory and the plan; writes nothing.

### Capture — apply (requires explicit approval)

```bash
CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES \
scripts/cognee_vector_supplemental_backup.sh \
  --apply \
  --target-root /mnt/c/cognee-vector-supplemental \
  --expect-in-scope 18
```

Writes to `/mnt/c/cognee-vector-supplemental/capture-<UTC>-run-<pid>/`.

Quiesced variant:

```bash
CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES \
scripts/cognee_vector_supplemental_backup.sh --apply \
  --target-root /mnt/c/cognee-vector-supplemental \
  --count-mode quiesced \
  --quiesce-attestation "quiesced by <who> at <UTC> because <reason>"
```

### Restore verification — dry run (default)

```bash
scripts/cognee_vector_supplemental_restore_verify.sh \
  --run-dir /mnt/c/cognee-vector-supplemental/capture-<UTC>-run-<pid>
```

### Restore verification — apply

```bash
CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE=YES \
scripts/cognee_vector_supplemental_restore_verify.sh \
  --run-dir /mnt/c/cognee-vector-supplemental/capture-<UTC>-run-<pid> \
  --apply --expect-dbs 18
```

Defaults: port 55433, per-DB restore timeout 7200 s, verify timeout 600 s,
start timeout 120 s — all overridable by flag.

## Tests

```bash
python3 -m unittest tests.test_vector_supplemental_tooling -v
```

Runs entirely against an in-process fake runtime (fake `docker`, `df`,
`sha256sum`, `flock`, `timeout`) with no containers and no production access.
`pytest` collection is broken in `/home/steve/cognee/.venv` for unrelated
reasons, so use `unittest`, matching the existing
`tests/test_cognee_falkordb_scheduled_backup.py` harness.

## Deliberate non-goals

- No live execution, no container builds, no migrations, no compose changes.
- No `git stash`/`reset --hard`/`clean`; no deletion of old archives or volumes.
- No prune/forget anywhere; production execution stays with the parent.
