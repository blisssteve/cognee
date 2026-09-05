#!/usr/bin/env bash
# Restore-validation drill for archives produced by cognee_falkordb_scheduled_backup.sh.
# It creates isolated names/volumes and loopback-only non-production ports, and cleans up
# only resources recorded as created by this invocation.
set -Eeuo pipefail
umask 077

SCRIPT_NAME="$(basename "${BASH_SOURCE[0]}")"
MODE="dry-run"
ARCHIVE=""
PG_PORT="${RESTORE_PG_PORT:-55432}"
FALKOR_PORT="${RESTORE_FALKOR_PORT:-56379}"
LIVE_FALKOR_CONTAINER="${LIVE_FALKOR_CONTAINER:-cognee-falkordb}"
LIVE_FALKOR_DATA_PATH="${LIVE_FALKOR_DATA_PATH:-/var/lib/falkordb/data}"
LIVE_FALKOR_VOLUME=""
WORK_DIR=""
RESOURCE_ID=""
PG_CONTAINER=""
FALKOR_CONTAINER=""
PG_VOLUME=""
FALKOR_VOLUME=""
PG_IMAGE="${RESTORE_PG_IMAGE:-}"
FALKOR_IMAGE="${RESTORE_FALKOR_IMAGE:-}"
declare -a CREATED_CONTAINERS=()
declare -a CREATED_VOLUMES=()
declare -A CREATED_CONTAINER_IDS=()
declare -A CREATED_CONTAINER_TOKENS=()
declare -A CREATED_VOLUME_IDS=()
declare -A CREATED_VOLUME_CREATED_AT=()
DRIVE_HELPER="${DRIVE_HELPER:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cognee_backup_drive.py}"
RESTORE_CLEANUP_FAILED=0
# Blocker 8: every synchronous tar/checksum/version/restore/capture op is bounded by an
# explicit timeout variable -- not only pg_dump/SAVE/docker archive.
TAR_TIMEOUT="${TAR_TIMEOUT:-120}"
VERSION_TIMEOUT="${VERSION_TIMEOUT:-30}"
PG_RESTORE_TIMEOUT="${PG_RESTORE_TIMEOUT:-600}"
PSQL_TIMEOUT="${PSQL_TIMEOUT:-120}"
FALKOR_CLI_TIMEOUT="${FALKOR_CLI_TIMEOUT:-30}"

usage() {
  cat <<EOF
Usage: ${SCRIPT_NAME} --archive PATH [--dry-run | --apply]

  --dry-run  Verify archive structure/checksums and print disposable plan (default).
  --apply    Run isolated restore; also requires CONFIRM_DISPOSABLE_RESTORE=YES.
EOF
}
log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Keep production subprocesses bounded while allowing fake-runtime tests to replace a
# command (notably docker) with a shell function.
run_bounded() {
  local seconds="$1" command="$2"
  shift 2
  if declare -F "$command" >/dev/null; then
    "$command" "$@"
  else
    timeout "$seconds" "$command" "$@"
  fi
}

# Blocker 5: extract the semantic version (e.g. "16.4") from a PostgreSQL utility
# version string, so pg_dump --version and pg_restore --version compare by semver
# rather than by their differing literal prefixes.
pg_version_number() {
  printf '%s\n' "$1" | grep -oE '[0-9]+(\.[0-9]+)+' | head -n1
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --archive) shift; [[ $# -gt 0 ]] || die "missing archive path"; ARCHIVE="$1" ;;
      --dry-run) MODE="dry-run" ;;
      --apply) MODE="apply" ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "unknown argument" ;;
    esac
    shift
  done
  [[ -n "$ARCHIVE" && -f "$ARCHIVE" && ! -L "$ARCHIVE" ]] || die "regular archive is required"
  if [[ "$MODE" == apply && "${CONFIRM_DISPOSABLE_RESTORE:-}" != YES ]]; then
    die "--apply requires CONFIRM_DISPOSABLE_RESTORE=YES"
  fi
}

assert_disposable_name() {
  local value="$1"
  [[ "$value" =~ ^cognee-restore-verify-[a-z0-9-]+$ ]] || die "unsafe disposable resource name"
  [[ "$value" != postgres && "$value" != cognee-falkordb && "$value" != cognee && "$value" != cognee-mcp ]] \
    || die "live resource name rejected"
}

resolve_live_volume() {
  local mount
  mount="$(docker inspect -f \
    '{{range .Mounts}}{{if eq .Destination "'"${LIVE_FALKOR_DATA_PATH}"'"}}{{.Name}}{{end}}{{end}}' \
    "$LIVE_FALKOR_CONTAINER" 2>/dev/null || true)"
  [[ -n "$mount" ]] || die "could not resolve live Falkor volume safety guard"
  LIVE_FALKOR_VOLUME="$mount"
}

safe_extract() {
  WORK_DIR="$(mktemp -d -t cognee-restore-verify-XXXXXXXX)"
  chmod 700 "$WORK_DIR"
  # Outer integrity: exact allowlist of regular relative members + SHA256SUMS coverage.
  timeout "$TAR_TIMEOUT" python3 "$DRIVE_HELPER" verify-archive --archive "$ARCHIVE" >/dev/null \
    || die "archive integrity verification failed"
  timeout "$TAR_TIMEOUT" python3 - "$ARCHIVE" "$WORK_DIR" <<'PY'
import sys, tarfile
from pathlib import Path
archive, target = Path(sys.argv[1]), Path(sys.argv[2])
with tarfile.open(archive, "r:gz") as tf:
    for member in tf.getmembers():
        path = Path(member.name)
        if member.issym() or member.islnk() or path.is_absolute() or ".." in path.parts:
            raise SystemExit("unsafe archive member")
    tf.extractall(target, filter="data")
PY
  [[ -s "$WORK_DIR/postgres/cognee_db.dump" ]] || die "PostgreSQL dump missing"
  [[ -s "$WORK_DIR/falkor/falkor-data.tar.gz" ]] || die "Falkor archive missing"
  [[ -s "$WORK_DIR/manifest.json" ]] || die "manifest missing"
  # Blocker 7: validate the full manifest structure before any receipt is used (this runs
  # before load_images_and_names / version / count comparisons consume it).
  timeout "$TAR_TIMEOUT" python3 "$DRIVE_HELPER" validate-manifest --root "$WORK_DIR" >/dev/null \
    || die "manifest validation failed"
  # Blocker 4: validate the inner Falkor archive (regular relative members + exact 1:1
  # checksum coverage against receipts/falkor_source.sha256) before the seed helper extracts it.
  timeout "$TAR_TIMEOUT" python3 "$DRIVE_HELPER" verify-falkor-inner \
    --archive "$WORK_DIR/falkor/falkor-data.tar.gz" \
    --sums "$WORK_DIR/receipts/falkor_source.sha256" >/dev/null \
    || die "inner Falkor archive validation failed"
}

load_images_and_names() {
  PG_IMAGE="${PG_IMAGE:-$(awk -F'\t' '$1=="postgres" {print $2; exit}' "$WORK_DIR/receipts/images.tsv")}"
  FALKOR_IMAGE="${FALKOR_IMAGE:-$(awk -F'\t' '$1=="falkordb" {print $2; exit}' "$WORK_DIR/receipts/images.tsv")}"
  [[ -n "$PG_IMAGE" && -n "$FALKOR_IMAGE" ]] || die "restore images unavailable"
  RESOURCE_ID="$(date -u +%Y%m%d%H%M%S)-$$"
  PG_CONTAINER="cognee-restore-verify-pg-${RESOURCE_ID}"
  FALKOR_CONTAINER="cognee-restore-verify-falkor-${RESOURCE_ID}"
  PG_VOLUME="cognee-restore-verify-pgdata-${RESOURCE_ID}"
  FALKOR_VOLUME="cognee-restore-verify-falkordata-${RESOURCE_ID}"
  for value in "$PG_CONTAINER" "$FALKOR_CONTAINER" "$PG_VOLUME" "$FALKOR_VOLUME"; do
    assert_disposable_name "$value"
  done
  [[ "$FALKOR_VOLUME" != "$LIVE_FALKOR_VOLUME" ]] || die "disposable volume equals live volume"
}

cleanup_files() {
  [[ -n "${WORK_DIR:-}" && -d "$WORK_DIR" ]] || return 0
  local failed=0
  find "$WORK_DIR" -depth -type f -exec unlink {} \; 2>/dev/null || failed=1
  find "$WORK_DIR" -depth -type d -empty -exec rmdir {} \; 2>/dev/null || failed=1
  [[ ! -e "$WORK_DIR" ]] || failed=1
  (( failed == 0 ))
}

# Blocker 5: re-inspect identity immediately before each removal. A disposable name whose
# live label no longer matches this run (a delete-time replacement race) is never removed --
# cleanup fails closed instead of touching an unrelated resource.
assert_owned_container() {
  local name="$1" expected_id expected_token facts got_id got_name got_run got_token
  assert_disposable_name "$name" || return 1
  expected_id="${CREATED_CONTAINER_IDS[$name]:-}"
  expected_token="${CREATED_CONTAINER_TOKENS[$name]:-}"
  [[ -n "$expected_id" && -n "$expected_token" ]] || return 1
  facts="$(docker inspect -f '{{.Id}}|{{.Name}}|{{index .Config.Labels "cognee.restore.run"}}|{{index .Config.Labels "cognee.restore.id"}}' "$name" 2>/dev/null || true)"
  IFS='|' read -r got_id got_name got_run got_token <<<"$facts"
  [[ "$got_id" == "$expected_id" && "$got_name" == "/$name" \
     && "$got_run" == "$RESOURCE_ID" && "$got_token" == "$expected_token" ]]
}

assert_owned_volume() {
  local name="$1" expected_id expected_created facts got_name got_run got_id got_created
  assert_disposable_name "$name" || return 1
  [[ "$name" != "${LIVE_FALKOR_VOLUME:-}" ]] || return 1
  expected_id="${CREATED_VOLUME_IDS[$name]:-}"
  expected_created="${CREATED_VOLUME_CREATED_AT[$name]:-}"
  [[ -n "$expected_id" && -n "$expected_created" ]] || return 1
  # Local Docker volumes expose no engine-assigned object ID. The immutable per-creation
  # cognee.restore.id label plus CreatedAt fingerprint detects delete/name-reuse races.
  facts="$(docker volume inspect -f '{{.Name}}|{{index .Labels "cognee.restore.run"}}|{{index .Labels "cognee.restore.id"}}|{{.CreatedAt}}' "$name" 2>/dev/null || true)"
  IFS='|' read -r got_name got_run got_id got_created <<<"$facts"
  [[ "$got_name" == "$name" && "$got_run" == "$RESOURCE_ID" \
     && "$got_id" == "$expected_id" && "$got_created" == "$expected_created" ]]
}

new_resource_id() { python3 -c 'import secrets; print(secrets.token_hex(16))'; }

track_container() {
  local name="$1" expected_id="$2" token="$3"
  CREATED_CONTAINERS+=("$name")
  CREATED_CONTAINER_IDS["$name"]="$expected_id"
  CREATED_CONTAINER_TOKENS["$name"]="$token"
  assert_owned_container "$name"
}

track_volume() {
  local name="$1" token="$2" facts got_name got_run got_id got_created
  facts="$(docker volume inspect -f '{{.Name}}|{{index .Labels "cognee.restore.run"}}|{{index .Labels "cognee.restore.id"}}|{{.CreatedAt}}' "$name" 2>/dev/null || true)"
  IFS='|' read -r got_name got_run got_id got_created <<<"$facts"
  CREATED_VOLUMES+=("$name")
  CREATED_VOLUME_IDS["$name"]="$token"
  CREATED_VOLUME_CREATED_AT["$name"]="$got_created"
  [[ "$got_name" == "$name" && "$got_run" == "$RESOURCE_ID" \
     && "$got_id" == "$token" && -n "$got_created" ]]
}

start_disposable_falkor() {
  local password="$1" token="$2" env_file="$WORK_DIR/.falkor-runtime.env" container_id
  printf 'FALKOR_PASSWORD=%s\nREDIS_ARGS=--requirepass %s\n' "$password" "$password" \
    >"$env_file"
  chmod 600 "$env_file"
  if ! container_id="$(docker run -d --name "$FALKOR_CONTAINER" \
    --label cognee.restore.run="$RESOURCE_ID" --label cognee.restore.id="$token" \
    --env-file "$env_file" -p "127.0.0.1:${FALKOR_PORT}:6379" \
    -v "$FALKOR_VOLUME:/var/lib/falkordb/data" "$FALKOR_IMAGE")"; then
    unlink "$env_file"
    return 1
  fi
  unlink "$env_file"
  [[ -n "$container_id" ]] || return 1
  track_container "$FALKOR_CONTAINER" "$container_id" "$token"
}

cleanup_resources() {
  local index name failed=0
  for ((index=${#CREATED_CONTAINERS[@]}-1; index>=0; index--)); do
    name="${CREATED_CONTAINERS[index]}"
    assert_owned_container "$name" || { failed=1; continue; }
    docker rm -f "${CREATED_CONTAINER_IDS[$name]}" >/dev/null 2>&1 || failed=1
  done
  for ((index=${#CREATED_VOLUMES[@]}-1; index>=0; index--)); do
    name="${CREATED_VOLUMES[index]}"
    assert_owned_volume "$name" || { failed=1; continue; }
    docker volume rm "$name" >/dev/null 2>&1 || failed=1
  done
  (( failed == 0 ))
}

on_exit() {
  local ec=$?
  trap - EXIT INT TERM
  # Blocker 8: any cleanup failure fails the drill (exit 70). Only resources created by
  # this run -- exact disposable IDs carrying this run's label -- are removed (best effort).
  cleanup_resources || RESTORE_CLEANUP_FAILED=1
  cleanup_files || RESTORE_CLEANUP_FAILED=1
  if (( RESTORE_CLEANUP_FAILED != 0 )); then
    log "ERROR: disposable restore cleanup failed"
    exit 70
  fi
  exit "$ec"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

wait_postgres() {
  local deadline=$((SECONDS + 120))
  while (( SECONDS < deadline )); do
    docker exec "$PG_CONTAINER" pg_isready -U cognee -d cognee_db >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

falkor_cli() {
  run_bounded "$FALKOR_CLI_TIMEOUT" docker exec "$FALKOR_CONTAINER" sh -lc '
    set -eu
    export REDISCLI_AUTH=${FALKOR_PASSWORD:-}
    exec redis-cli --no-auth-warning --raw "$@"
  ' sh "$@"
}

wait_falkor() {
  local deadline=$((SECONDS + 120))
  while (( SECONDS < deadline )); do
    [[ "$(falkor_cli PING 2>/dev/null | tr -d '[:space:]' || true)" == PONG ]] && return 0
    sleep 1
  done
  return 1
}

verify_falkor_auth() {
  local unauth
  unauth="$(run_bounded "$FALKOR_CLI_TIMEOUT" docker exec "$FALKOR_CONTAINER" \
    redis-cli --no-auth-warning --raw PING 2>&1 || true)"
  [[ "$unauth" == *NOAUTH* ]] || return 1
  wait_falkor
}

pg_scalar() {
  timeout "$PSQL_TIMEOUT" docker exec "$PG_CONTAINER" psql -X -qAt -v ON_ERROR_STOP=1 -U cognee -d cognee_db -c "$1"
}

capture_pg_actual() {
  local dir="$1" table
  {
    printf 'database_size_bytes\t%s\n' "$(pg_scalar 'SELECT pg_database_size(current_database())')"
    # Schema drift tolerance: mirror the backup's dynamic public-table enumeration
    # instead of hardcoding names. dataset_data was dropped when Cognee moved to
    # per-dataset UUID-named databases (see capture_pg_receipts in the backup script);
    # a hardcoded probe errors under ON_ERROR_STOP and corrupts the count capture.
    while IFS= read -r table; do
      [[ -n "$table" ]] || continue
      printf 'table:%s\t%s\n' "$table" "$(pg_scalar "SELECT count(*) FROM public.\"${table}\"")"
    done < <(pg_scalar "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY 1")
    while IFS= read -r table; do
      [[ -n "$table" ]] || continue
      printf 'vector:%s\t%s\n' "$table" "$(pg_scalar "SELECT count(*) FROM public.\"${table}\"")"
    done < <(pg_scalar "SELECT DISTINCT table_name FROM information_schema.columns WHERE table_schema='public' AND udt_name='vector' ORDER BY 1")
  } >"$dir/postgres_counts_actual.tsv"
  # Blocker 1: capture the same 10-column safe projection the backup wrote, so the restored
  # dataset_database rows (re-inserted from the sanitized projection) compare like-for-like.
  timeout "$PSQL_TIMEOUT" docker exec "$PG_CONTAINER" psql -X -qAt -F $'\t' -v ON_ERROR_STOP=1 -U cognee -d cognee_db -c \
    "SELECT dataset_id, owner_id, vector_database_name, graph_database_name, vector_database_provider, graph_database_provider, graph_dataset_database_handler, vector_dataset_database_handler, cognee_version, migration_revision FROM dataset_database ORDER BY dataset_id" \
    >"$dir/dataset_mappings_actual.tsv"
}

capture_graph_actual() {
  local target="$1" graph nodes edges
  : >"$target"
  while IFS= read -r graph; do
    [[ -n "$graph" ]] || continue
    nodes="$(falkor_cli GRAPH.QUERY "$graph" 'MATCH (n) RETURN count(n)' | awk 'NR==2 {print; exit}')"
    edges="$(falkor_cli GRAPH.QUERY "$graph" 'MATCH ()-[r]->() RETURN count(r)' | awk 'NR==2 {print; exit}')"
    [[ "$nodes" =~ ^[0-9]+$ && "$edges" =~ ^[0-9]+$ ]] || die "invalid restored graph count"
    # Mirror the backup receipt's skip rule exactly: FalkorDB does not persist empty
    # graph keys, but an empty key (Cognee's default cognee_graph) can be serialized
    # into dump.rdb by the forced SAVE. The receipt omits 0/0 graphs; recording them
    # here would fail cmp on an extra line despite a byte-correct restore.
    (( nodes == 0 && edges == 0 )) && continue
    printf '%s\t%s\t%s\n' "$graph" "$nodes" "$edges" >>"$target"
  done < <(falkor_cli GRAPH.LIST)
  sort -o "$target" "$target"
}

seed_falkor_volume() {
  # Blocker 5: track the seed helper as an owned named container -- create, inspect the
  # exact name/label that proves this run created it, record it, start -a to wait for exit,
  # then remove and untrack on success. On failure it remains tracked so on_exit cleans it up.
  local seed="cognee-restore-verify-seed-${RESOURCE_ID}"
  local created_id resource_token i
  assert_disposable_name "$seed" || die "unsafe disposable seed name"
  docker inspect "$seed" >/dev/null 2>&1 && die "disposable seed container already exists"
  resource_token="$(new_resource_id)"
  created_id="$(run_bounded "$TAR_TIMEOUT" docker create --name "$seed" --entrypoint sh \
    --label cognee.restore.run="$RESOURCE_ID" --label cognee.restore.id="$resource_token" \
    -v "$FALKOR_VOLUME:/target" \
    -v "$WORK_DIR/falkor/falkor-data.tar.gz:/restore/falkor-data.tar.gz:ro" "$FALKOR_IMAGE" \
    -c 'set -eu; test -z "$(find /target -mindepth 1 -print -quit)"; tar -xzf /restore/falkor-data.tar.gz -C /target')" \
    || die "could not create Falkor seed container"
  [[ -n "$created_id" ]] || die "seed create returned no Docker ID"
  track_container "$seed" "$created_id" "$resource_token" \
    || die "created seed container identity mismatch"
  if ! run_bounded "$TAR_TIMEOUT" docker start -a "$seed" >/dev/null; then
    log "ERROR: Falkor seed failed; container left tracked for trap cleanup"
    return 1
  fi
  # Seed succeeded: re-confirm ownership, remove, and untrack (not deferred to the trap).
  assert_owned_container "$seed" || return 1
  docker rm -f "${CREATED_CONTAINER_IDS[$seed]}" >/dev/null 2>&1 || return 1
  for i in "${!CREATED_CONTAINERS[@]}"; do
    if [[ "${CREATED_CONTAINERS[i]}" == "$seed" ]]; then
      unset "CREATED_CONTAINERS[i]"
      unset "CREATED_CONTAINER_IDS[$seed]" "CREATED_CONTAINER_TOKENS[$seed]"
      break
    fi
  done
  CREATED_CONTAINERS=("${CREATED_CONTAINERS[@]}")
}

run_restore() {
  local pg_password falkor_password actual="$WORK_DIR/actual"
  local backup_pg_ver restore_pg_ver pg_id pg_token falkor_token
  local pg_volume_token falkor_volume_token
  mkdir -p "$actual"
  # Blocker 8: create each disposable volume, then record it only after inspecting the
  # identity label that proves this run created it.
  docker volume inspect "$PG_VOLUME" >/dev/null 2>&1 \
    && die "disposable PostgreSQL volume already exists"
  pg_volume_token="$(new_resource_id)"
  [[ "$(docker volume create "$PG_VOLUME" --label cognee.restore.run="$RESOURCE_ID" \
    --label cognee.restore.id="$pg_volume_token")" == "$PG_VOLUME" ]] \
    || die "created PostgreSQL volume name mismatch"
  track_volume "$PG_VOLUME" "$pg_volume_token" || die "created PostgreSQL volume identity mismatch"
  docker volume inspect "$FALKOR_VOLUME" >/dev/null 2>&1 \
    && die "disposable Falkor volume already exists"
  falkor_volume_token="$(new_resource_id)"
  [[ "$(docker volume create "$FALKOR_VOLUME" --label cognee.restore.run="$RESOURCE_ID" \
    --label cognee.restore.id="$falkor_volume_token")" == "$FALKOR_VOLUME" ]] \
    || die "created Falkor volume name mismatch"
  track_volume "$FALKOR_VOLUME" "$falkor_volume_token" || die "created Falkor volume identity mismatch"
  [[ "$FALKOR_VOLUME" != "$LIVE_FALKOR_VOLUME" ]] || die "refusing live volume attachment"

  # Blocker 5: the Falkor seed is an owned, tracked disposable container (create -> inspect ->
  # record -> start -a -> remove + untrack); on failure it stays tracked for the exit trap.
  seed_falkor_volume || die "Falkor seed failed"

  pg_password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  falkor_password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  docker inspect "$PG_CONTAINER" >/dev/null 2>&1 \
    && die "disposable PostgreSQL container already exists"
  pg_token="$(new_resource_id)"
  pg_id="$(POSTGRES_PASSWORD="$pg_password" docker run -d --name "$PG_CONTAINER" \
    --label cognee.restore.run="$RESOURCE_ID" --label cognee.restore.id="$pg_token" \
    -e POSTGRES_PASSWORD -e POSTGRES_USER=cognee -e POSTGRES_DB=cognee_db \
    -p "127.0.0.1:${PG_PORT}:5432" -v "$PG_VOLUME:/var/lib/postgresql/data" "$PG_IMAGE")"
  [[ -n "$pg_id" ]] || die "PostgreSQL run returned no Docker ID"
  track_container "$PG_CONTAINER" "$pg_id" "$pg_token" \
    || die "created PostgreSQL container identity mismatch"
  docker inspect "$FALKOR_CONTAINER" >/dev/null 2>&1 \
    && die "disposable Falkor container already exists"
  # The ephemeral Falkor credential is delivered through a private env-file. Its value is
  # never present in host argv, logs, receipts, or archives; only that protected file carries it.
  falkor_token="$(new_resource_id)"
  start_disposable_falkor "$falkor_password" "$falkor_token" \
    || die "could not start or identify disposable Falkor container"

  wait_postgres || die "disposable PostgreSQL failed readiness"
  # Prove unauthenticated rejection before trusting authenticated readiness/PING.
  verify_falkor_auth || die "disposable Falkor authentication verification failed"
  # Blocker 5: compare parsed PostgreSQL semantic versions, not literal pg_dump/pg_restore prefixes.
  backup_pg_ver="$(pg_version_number "$(<"$WORK_DIR/receipts/postgres_version.txt")")"
  restore_pg_ver="$(pg_version_number "$(timeout "$VERSION_TIMEOUT" docker exec "$PG_CONTAINER" pg_restore --version)")"
  [[ -n "$backup_pg_ver" && "$backup_pg_ver" == "$restore_pg_ver" ]] \
    || die "restored pg_restore version differs from backup version (${backup_pg_ver:-?} vs ${restore_pg_ver:-?})"
  restored_falkor_ver="$(FALKOR_CLI_TIMEOUT="$VERSION_TIMEOUT" falkor_cli INFO server \
    | awk -F: '/^redis_version:/ {print "redis_version=" $2}')"
  [[ -n "$restored_falkor_ver" && "$restored_falkor_ver" == "$(<"$WORK_DIR/receipts/falkor_version.txt")" ]] \
    || die "restored FalkorDB version differs from backup version"
  timeout "$PG_RESTORE_TIMEOUT" docker exec -i "$PG_CONTAINER" pg_restore -l <"$WORK_DIR/postgres/cognee_db.dump" >/dev/null
  timeout "$PG_RESTORE_TIMEOUT" docker exec -i "$PG_CONTAINER" pg_restore -U cognee -d cognee_db \
    --no-owner --no-acl <"$WORK_DIR/postgres/cognee_db.dump"
  # Blocker 1: the dump excluded dataset_database row data, so re-insert the sanitized
  # projection (secrets restored as NULL/'{}', only safe columns written) before the
  # count/mapping comparison. Empty projection -> no-op.
  if [[ -s "$WORK_DIR/receipts/dataset_mappings.tsv" ]]; then
    python3 "$DRIVE_HELPER" restore-dataset-projection \
      --mappings "$WORK_DIR/receipts/dataset_mappings.tsv" \
      | timeout "$PSQL_TIMEOUT" docker exec -i "$PG_CONTAINER" psql -X -qAt \
        -v ON_ERROR_STOP=1 -U cognee -d cognee_db \
      || die "dataset_database projection restore failed"
  fi

  # Rehydrate the sanitized projection's secret columns with trusted runtime-local
  # disposable settings read from the ENVIRONMENT (never argv). The emitted SQL flows
  # only through the existing private pipe to psql; secrets never reach argv, logs,
  # receipts, or the archive. Unsupported providers fail closed inside the helper.
  if [[ -s "$WORK_DIR/receipts/dataset_mappings.tsv" ]]; then
    RESTORE_VECTOR_HOST=127.0.0.1 RESTORE_VECTOR_PORT="$PG_PORT" RESTORE_VECTOR_PASSWORD="$pg_password" \
    RESTORE_GRAPH_HOST=127.0.0.1 RESTORE_GRAPH_PORT="$FALKOR_PORT" RESTORE_GRAPH_PASSWORD="$falkor_password" \
      python3 "$DRIVE_HELPER" rehydrate-dataset-connections \
        --mappings "$WORK_DIR/receipts/dataset_mappings.tsv" \
      | timeout "$PSQL_TIMEOUT" docker exec -i "$PG_CONTAINER" psql -X -qAt \
        -v ON_ERROR_STOP=1 -U cognee -d cognee_db \
      || die "dataset_database connection rehydration failed"
    # Fail closed unless every row now has nonempty provider-appropriate connection
    # fields (vector + graph url/key/connection_info), checked before the receipt
    # count/mapping comparison. connection_info is JSON -> compare via ::text ('{}' has
    # no '=' operator on json). The query carries no secret -- only column names.
    incomplete="$(pg_scalar "SELECT count(*) FROM public.dataset_database WHERE \"vector_database_url\" IS NULL OR \"vector_database_url\" = '' OR \"vector_database_key\" IS NULL OR \"vector_database_key\" = '' OR \"vector_database_connection_info\" IS NULL OR \"vector_database_connection_info\"::text = '{}' OR \"graph_database_url\" IS NULL OR \"graph_database_url\" = '' OR \"graph_database_key\" IS NULL OR \"graph_database_key\" = '' OR \"graph_database_connection_info\" IS NULL OR \"graph_database_connection_info\"::text = '{}'")"
    [[ "$incomplete" == 0 ]] \
      || die "dataset_database rows have incomplete connection fields after rehydration"
  fi

  capture_pg_actual "$actual"
  # Database physical size may change on restore; logical row/count receipts must match.
  grep -v '^database_size_bytes' "$WORK_DIR/receipts/postgres_counts.tsv" >"$actual/postgres_expected.tsv"
  grep -v '^database_size_bytes' "$actual/postgres_counts_actual.tsv" >"$actual/postgres_actual.tsv"
  cmp -s "$actual/postgres_expected.tsv" "$actual/postgres_actual.tsv" \
    || die "PostgreSQL logical/vector counts differ"
  cmp -s "$WORK_DIR/receipts/dataset_mappings.tsv" "$actual/dataset_mappings_actual.tsv" \
    || die "dataset mappings differ"
  capture_graph_actual "$actual/falkor_graph_counts_actual.tsv"
  cmp -s "$WORK_DIR/receipts/falkor_graph_counts.tsv" "$actual/falkor_graph_counts_actual.tsv" \
    || die "Falkor graph names/counts differ"

  timeout "$TAR_TIMEOUT" python3 - "$ARCHIVE" "$PG_CONTAINER" "$FALKOR_CONTAINER" <<'PY'
import hashlib, json, sys
from pathlib import Path
archive = Path(sys.argv[1])
h = hashlib.sha256()
with archive.open("rb") as stream:
    for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
        h.update(chunk)
print(json.dumps({
    "schema_version": 1,
    "archive": archive.name,
    "archive_sha256": h.hexdigest(),
    "verification_result": "verified_disposable_restore",
    "postgres_container": sys.argv[2],
    "falkordb_container": sys.argv[3],
    "cleanup": "resources_created_by_this_run_only",
}, sort_keys=True, separators=(",", ":")))
PY
}

main() {
  parse_args "$@"
  command -v docker >/dev/null || die "docker unavailable"
  resolve_live_volume
  safe_extract
  load_images_and_names
  log "archive checksums verified; live_falkor_volume=${LIVE_FALKOR_VOLUME}"
  log "disposable names pg=${PG_CONTAINER} falkor=${FALKOR_CONTAINER} volumes=${PG_VOLUME},${FALKOR_VOLUME}"
  log "non-production loopback ports pg=${PG_PORT} falkor=${FALKOR_PORT}"
  if [[ "$MODE" == dry-run ]]; then
    log "DRY-RUN no containers or volumes created; no live resources attached"
  else
    run_restore
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
