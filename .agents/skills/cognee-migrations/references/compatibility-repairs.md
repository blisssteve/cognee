# Identity-bound additive compatibility repairs

Use when a newer relational migration breaks an older deployed application's schema contract. An additive repair can restore that contract without pretending the migration never ran. This recipe validates the database repair; it does not establish complete application recovery.

## 1. Establish authority and preservation

Freeze all writers and competing deployment owners before taking an incident-state dump. Retain the pre-migration dump separately. Checksum the completed incident archive, restore it to a new isolated database and compare schema, row counts and identity mappings. Do not substitute archive listing readability or a modified fixture database for restore proof.

Read the exact legacy model and migration to recover column type, nullability, default, index and foreign-key semantics; do not invent constraints. Inspect newer associations for ambiguity and orphans. Preserve the newer table and truthful migration head when adding a compatibility column.

## 2. Bind the SQL to one target

Require explicit operator-supplied expected database name, database OID, PostgreSQL system identifier and source row/link counts; provide no production defaults. With local Docker execution, inspect the exact container first and use its local Unix socket. Query the identifiers using the same connection that will execute the repair:

```sql
SELECT current_database(), oid FROM pg_database WHERE datname=current_database();
SELECT system_identifier FROM pg_control_system();
```

Fail closed on any identity mismatch before DDL. A revision check alone is insufficient because restored clones share revision values. Audit the shell wrapper independently: do not copy a clone's system identifier into a production guard, and do not derive both actual and expected identity from the same unchecked target. Require a freeze acknowledgement to equal the documented affirmative value, not merely be nonempty. Keep credentials internal and preserve the target container identity with the execution receipt. For host-resident SQL use `docker exec -i <verified-container> psql ... < /absolute/host/repair.sql`; `psql -f` resolves its path inside the container.

## 3. Apply and verify atomically

Use `psql -X -v ON_ERROR_STOP=1`, one explicit transaction, bounded lock/statement timeouts and locks covering every table whose invariants are checked. Under those locks:

1. Assert exact expected source schema, revision, counts, absent compatibility column/index and unambiguous association cardinality.
2. Capture deterministic fingerprints of pipeline rows, association pairs, dataset configuration, per-dataset/global migration metadata, revision and existing index definitions. Hash canonical row representations and aggregate in deterministic order; exclude only the intentionally added column/index from post-change comparison. Include counts and identity keys so empty tables or reordered rows cannot hide changes.
3. Add the legacy column, backfill through the actual relational row key and create the exact legacy index. Do not confuse operation/run identifiers with event-row primary keys.
4. Assert column/index definitions, exact association equality and unchanged fingerprints. Raise on any difference, then commit only after every assertion passes.
5. Read back schema, counts, associations and revision through a fresh connection; retain before/after fingerprints and successful COMMIT output as the receipt.

## 4. Prove failures roll back

On an isolated restored clone, run a committed positive trial and negative cases for wrong database identity, wrong expected count, ambiguous/orphan associations, preexisting target column and an injected post-DDL exception. Verify failed transactions leave no partial column or index. Record any fixture alteration explicitly; do not describe a reset-and-retested clone as an untouched incident image.

## 5. Diagnose migration metadata before proposing a correction

Compare complete per-dataset mapping rows and global markers against a verified pre-migration snapshot; match rows by stable identity, not error counts or text patterns alone. Trace the exact runner and traceback to the failure point. A connection-resolution failure before adapter initialization can explain bookkeeping-only changes, but does not by itself establish all-store integrity. Independently check provider routing, store existence and bounded data evidence for the affected UUIDs. Preserve preexisting failures and the original error evidence; do not classify all current failures as newly introduced. Restoring selected error fields or a deployment-version marker remains a separately reviewed operation requiring exact old/new state guards and a committed clone trial. Compare every stored column, including `updated_at`, and enumerate deliberately advanced timestamps separately; a selected-column comparison is not full-row equality. Embed the exact source-row identities and complete expected current values in the transaction so unrelated changes abort instead of being overwritten. Restore preexisting error text from the preserved source rather than replacing every failure with NULL.

Inspect version-change branches before restarting: the recorded deployment version can trigger adapter storage synchronisation even when every dataset is already at the migration-chain head. Do not stamp or clear markers merely to bypass that branch. A relational-only skip shim is a candidate until the effective API and MCP entrypoints, real migration guard and unguarded mutation routes are tested; do not confuse a tested clone candidate with a deployed recovery. Activate it through an explicit wrapper entry module or verified `sitecustomize` import, not merely a mounted file. Before skipping relational bootstrap, assert the expected existing database name, OID, cluster identifier, newer revision and restored compatibility column through the application's actual connection; fail closed on fresh or different databases. Override any shell entrypoint that would invoke unpatched migrations before the wrapper imports. Keep the real data-chain runner enabled only after proving its target revisions and version-change branch are safe. Do not claim blanket protection for deletion/forget routes that never consult the migration guard.

## 6. Separate repair acceptance from service acceptance

A matching schema and successful legacy ORM SELECT/INSERT prove only that contract. Inspect effective bind mounts as well as image digests: a host source mount hides the image package. Override or inspect every migration-running entrypoint, prevent background pipeline recovery in read-only rescue mode, and account for dotenv overrides before trusting environment switches. Preserve all approved deployment environment and routing deliberately; do not copy a clone's environment or fixture failure list into a live rescue instance. Test the effective old source, entrypoint, application lifespan and restart separately. An unauthenticated 401 or public documentation 200 is not authenticated retrieval or write-path validation. Preserve dataset failure metadata and keep mutation paths blocked until their guards and stores are verified. Do not publish an experimental rescue wrapper as a reliable recovery method before its real lifespan, authentication, retrieval and mutation denial have passed.

For a temporary legacy-writer period, designate the scalar or association representation as authoritative, preserve the original mapping baseline and require a writer freeze plus conflict-reviewed reconciliation before newer writers resume. Account for inserts, reassignment, nulls and deletions; do not rely on an already-stamped migration to repeat its copy. Keep historical audit-content restoration separate from operational compatibility recovery.
