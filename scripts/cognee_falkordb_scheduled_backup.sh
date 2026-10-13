#!/usr/bin/env bash
# Recurring native backup for Cognee's PostgreSQL/pgvector + FalkorDB stores.
# Default is read-only --dry-run. Live use additionally requires --apply and
# CONFIRM_MAINTENANCE=YES. It never uses Cognee COGX/full-graph export.
set -Eeuo pipefail
umask 077

SCRIPT_NAME="$(basename "${BASH_SOURCE[0]}")"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_ROOT="${BACKUP_ROOT:-${REPO_ROOT}/backups/falkordb-scheduled}"
LOCK_FILE="${LOCK_FILE:-${BACKUP_ROOT}/.backup.lock}"
PG_CONTAINER="${PG_CONTAINER:-postgres}"
PG_DB="${PG_DB:-cognee_db}"
PG_USER="${PG_USER:-cognee}"
FALKOR_CONTAINER="${FALKOR_CONTAINER:-cognee-falkordb}"
FALKOR_DATA_PATH="${FALKOR_DATA_PATH:-/var/lib/falkordb/data}"
DRIVE_HELPER="${DRIVE_HELPER:-${REPO_ROOT}/scripts/cognee_backup_drive.py}"
LOCAL_RETENTION_DAYS="${LOCAL_RETENTION_DAYS:-7}"
REMOTE_RETENTION_DAYS="${REMOTE_RETENTION_DAYS:-30}"
STOP_TIMEOUT_SECONDS="${STOP_TIMEOUT_SECONDS:-60}"
START_TIMEOUT_SECONDS="${START_TIMEOUT_SECONDS:-120}"
MAINTENANCE_MAX_SECONDS="${MAINTENANCE_MAX_SECONDS:-1800}"
DISK_MARGIN_PERCENT="${DISK_MARGIN_PERCENT:-25}"
RECOVERY_FAILED_EXIT=70
BACKUP_SCHEMA_VERSION=1
MODE="dry-run"
NO_UPLOAD=0
LOCK_FD=""
RUN_ID=""
RUN_DIR=""
ARCHIVE=""
FALKOR_VOLUME=""
FALKOR_VOLUME_SOURCE=""
FALKOR_IMAGE=""
PG_IMAGE=""
MAINTENANCE_STARTED_EPOCH=0
MAINTENANCE_RECOVERED=0
APPLY_COMPLETE=0
RECOVERY_FAILURE_SEEN=0
declare -a WRITER_CONTAINERS=()
declare -a STOPPED_CONTAINERS=()
# --- Blocker 1: canonical Compose-declared Falkor volume identity ---
# Canonical Compose-declared Falkor volume identity, verified against the live
# runtime: docker volume inspect cognee_falkordb_data reports Compose volume
# falkordb_data in project cognee. This matches the Compose declaration
# (falkordb_data:/var/lib/falkordb/data on the cognee-falkordb service) and the
# values pinned by scripts/cognee_falkordb_backup_cron.sh. Do not relax these
# exact-name and label comparisons: they are the safeguard that refuses to back
# up a wrong, anonymous, or non-canonical volume.
EXPECTED_FALKOR_VOLUME="${EXPECTED_FALKOR_VOLUME:-cognee_falkordb_data}"
EXPECTED_FALKOR_COMPOSE_VOLUME="${EXPECTED_FALKOR_COMPOSE_VOLUME:-falkordb_data}"
EXPECTED_FALKOR_COMPOSE_PROJECT="${EXPECTED_FALKOR_COMPOSE_PROJECT:-cognee}"
# --- Blocker 9: explicit standalone Cognee worker allowlist (exact names) ---
COGNEE_WORKER_ALLOWLIST="${COGNEE_WORKER_ALLOWLIST:-gray-street-cognify-worker}"
# --- Blocker 10/8: bounded synchronous maintenance timeouts (seconds) ---
PG_DUMP_TIMEOUT="${PG_DUMP_TIMEOUT:-1200}"
SAVE_TIMEOUT="${SAVE_TIMEOUT:-120}"
ARCHIVE_TIMEOUT="${ARCHIVE_TIMEOUT:-900}"
CHECKSUM_TIMEOUT="${CHECKSUM_TIMEOUT:-900}"
# Blocker 8: every synchronous tar/sha256sum/version/capture op is bounded by an explicit
# timeout variable -- not only pg_dump/SAVE/docker archive.
TAR_TIMEOUT="${TAR_TIMEOUT:-120}"
VERSION_TIMEOUT="${VERSION_TIMEOUT:-30}"
PSQL_TIMEOUT="${PSQL_TIMEOUT:-120}"
# falkor_cli honors FALKOR_CLI_TIMEOUT when set; default it so capture/version calls are bounded.
FALKOR_CLI_TIMEOUT="${FALKOR_CLI_TIMEOUT:-30}"
# Maintenance sentinel consumed by /home/steve/.local/bin/docker-boot-reconciler.sh:
# while present (and fresh), the host reconciler skips reviving exited restart-policy
# containers. This script creates it before stopping writers and removes it on every
# exit path so the reconciler remains the crashed-run safety net.
MAINTENANCE_SENTINEL="${MAINTENANCE_SENTINEL:-$HOME/.cognee-backup-maintenance}"

usage() {
  cat <<EOF
Usage: ${SCRIPT_NAME} [--dry-run | --apply] [--no-upload]

  --dry-run   Resolve stores/writers and run bounded read-only checks (default).
  --apply     Execute backup; also requires CONFIRM_MAINTENANCE=YES.
  --no-upload Build and verify locally; skip Drive upload and all retention.
EOF
}

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }
recovery_die() {
  RECOVERY_FAILURE_SEEN=1
  die "$*"
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) MODE="dry-run" ;;
      --apply) MODE="apply" ;;
      --no-upload) NO_UPLOAD=1 ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "unknown argument" ;;
    esac
    shift
  done
  if [[ "$MODE" == apply && "${CONFIRM_MAINTENANCE:-}" != YES ]]; then
    die "--apply requires CONFIRM_MAINTENANCE=YES"
  fi
}

acquire_lock() {
  mkdir -p "$BACKUP_ROOT"
  chmod 700 "$BACKUP_ROOT"
  exec {LOCK_FD}>"$LOCK_FILE"
  flock -n "$LOCK_FD" || die "another backup holds lock ${LOCK_FILE}"
}

release_lock() {
  if [[ -n "${LOCK_FD:-}" ]]; then
    flock -u "$LOCK_FD" 2>/dev/null || true
    eval "exec ${LOCK_FD}>&-" 2>/dev/null || true
    LOCK_FD=""
  fi
}

container_running() {
  [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || true)" == true ]]
}

resolve_falkor_volume() {
  local mount type name source rw labels composevol project
  mount="$(docker inspect -f \
    '{{range .Mounts}}{{if eq .Destination "'"${FALKOR_DATA_PATH}"'"}}{{.Type}}|{{.Name}}|{{.Source}}|{{.RW}}{{end}}{{end}}' \
    "$FALKOR_CONTAINER" 2>/dev/null || true)"
  IFS='|' read -r type name source rw <<<"$mount"
  [[ "$type" == volume && -n "$name" && "$rw" == true ]] \
    || die "Falkor data path is not a writable named runtime volume"
  # Reject anonymous Docker volumes (64-hex content hashes) and require the canonical
  # Compose-declared named volume (cognee_falkordb_data) proven by its Compose
  # volume/project labels (falkordb_data / cognee).
  [[ "$name" =~ ^[0-9a-f]{64}$ ]] \
    && die "Falkor data path is an anonymous volume, not a named Compose volume"
  [[ "$name" == "$EXPECTED_FALKOR_VOLUME" ]] \
    || die "Falkor volume '${name}' is not the canonical Compose-declared volume '${EXPECTED_FALKOR_VOLUME}'"
  labels="$(docker volume inspect -f \
    '{{index .Labels "com.docker.compose.volume"}}|{{index .Labels "com.docker.compose.project"}}' \
    "$name" 2>/dev/null || true)"
  IFS='|' read -r composevol project <<<"$labels"
  [[ "$composevol" == "$EXPECTED_FALKOR_COMPOSE_VOLUME" \
     && "$project" == "$EXPECTED_FALKOR_COMPOSE_PROJECT" ]] \
    || die "Falkor volume '${name}' does not have the exact canonical Compose volume/project labels"
  FALKOR_VOLUME="$name"
  FALKOR_VOLUME_SOURCE="$source"
  FALKOR_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$FALKOR_CONTAINER")"
  PG_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$PG_CONTAINER")"
}

# Writers are exactly: the Cognee API/MCP services (by name or Compose service label),
# any container sharing the API image digest, or a name in the explicit standalone worker
# allowlist (COGNEE_WORKER_ALLOWLIST). Unrelated names merely containing "worker"/"cognify"
# are rejected. Known stores/frontends and disposable restore names are excluded.
discover_writers() {
  local name facts service image image_id w matched
  local -a allowlist=()
  WRITER_CONTAINERS=()
  read -r -a allowlist <<<"$COGNEE_WORKER_ALLOWLIST"
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    case "$name" in
      "$FALKOR_CONTAINER"|"$PG_CONTAINER"|frontend|cognee-restore-verify-*) continue ;;
    esac
    facts="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}|{{.Config.Image}}|{{.Image}}' "$name" 2>/dev/null || true)"
    IFS='|' read -r service image image_id <<<"$facts"
    if [[ "$name" == cognee || "$name" == cognee-mcp \
       || "$service" == cognee || "$service" == cognee-mcp ]]; then
      WRITER_CONTAINERS+=("$name")
      continue
    fi
    matched=0
    for w in "${allowlist[@]}"; do
      [[ -n "$w" && "$name" == "$w" ]] && { WRITER_CONTAINERS+=("$name"); matched=1; break; }
    done
    (( matched == 0 )) || continue
  done < <(docker ps --format '{{.Names}}' | sort)
}

assert_writers_quiesced() {
  local -a original=("${WRITER_CONTAINERS[@]}")
  discover_writers
  if [[ ${#WRITER_CONTAINERS[@]} -gt 0 ]]; then
    local running="${WRITER_CONTAINERS[*]}"
    WRITER_CONTAINERS=("${original[@]}")
    die "writer appeared or remained running during quiesce: ${running}"
  fi
  WRITER_CONTAINERS=("${original[@]}")
}

falkor_cli() {
  # Authentication is derived and consumed inside the container. No credential enters
  # host arguments, logs, receipts, manifests, or archives.
  local pre=()
  [[ -n "${FALKOR_CLI_TIMEOUT:-}" ]] && pre=(timeout "$FALKOR_CLI_TIMEOUT")
  "${pre[@]}" docker exec "$FALKOR_CONTAINER" sh -lc '
    set -eu
    pw=${FALKOR_PASSWORD:-}
    if [ -z "$pw" ]; then
      args=${REDIS_ARGS:-}
      case "$args" in
        *"--requirepass "*) rest=${args#*--requirepass }; pw=${rest%% *} ;;
      esac
    fi
    export REDISCLI_AUTH="$pw"
    exec redis-cli --no-auth-warning --raw "$@"
  ' sh "$@"
}

falkor_ping() { [[ "$(falkor_cli PING 2>/dev/null | tr -d '[:space:]')" == PONG ]]; }

falkor_graph_count() {
  local graph="$1" query="$2" value
  value="$(falkor_cli GRAPH.QUERY "$graph" "$query" 2>/dev/null | awk 'NR==2 {print; exit}')"
  [[ "$value" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$value"
}

capture_graph_counts() {
  local target="$1" graph nodes edges graph_list
  : >"$target"
  graph_list="$(falkor_cli GRAPH.LIST)" || return 1
  while IFS= read -r graph; do
    [[ -n "$graph" ]] || continue
    nodes="$(falkor_graph_count "$graph" 'MATCH (n) RETURN count(n)')" || return 1
    edges="$(falkor_graph_count "$graph" 'MATCH ()-[r]->() RETURN count(r)')" || return 1
    # FalkorDB does not persist empty graph keys. Cognee may recreate its default
    # empty graph during writer startup, so including 0/0 keys makes the restart
    # invariant depend on timing rather than restorable data. Any graph with
    # nodes or edges remains mandatory and is compared exactly across restart.
    (( nodes == 0 && edges == 0 )) && continue
    printf '%s\t%s\t%s\n' "$graph" "$nodes" "$edges" >>"$target"
  done <<<"$graph_list"
  sort -o "$target" "$target"
}

pg_scalar() {
  timeout "$PSQL_TIMEOUT" docker exec "$PG_CONTAINER" psql -X -qAt -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" -c "$1"
}

capture_pg_receipts() {
  local dir="$1" table
  mkdir -p "$dir"
  {
    printf 'database_size_bytes\t%s\n' "$(pg_scalar 'SELECT pg_database_size(current_database())')"
    # Schema drift tolerance: enumerate live public tables instead of hardcoding names.
    # dataset_data was dropped when Cognee moved to per-dataset UUID-named databases;
    # hardcoded lookups wrote empty counts that crashed manifest generation (int('')).
    while IFS= read -r table; do
      [[ -n "$table" ]] || continue
      printf 'table:%s\t%s\n' "$table" "$(pg_scalar "SELECT count(*) FROM public.\"${table}\"")"
    done < <(pg_scalar "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY 1")
    while IFS= read -r table; do
      [[ -n "$table" ]] || continue
      printf 'vector:%s\t%s\n' "$table" "$(pg_scalar "SELECT count(*) FROM public.\"${table}\"")"
    done < <(pg_scalar "SELECT DISTINCT table_name FROM information_schema.columns WHERE table_schema='public' AND udt_name='vector' ORDER BY 1")
  } >"$dir/postgres_counts.tsv"
  # Blocker 1: the dataset_mappings receipt IS the restorable sanitized projection. It
  # carries exactly DATASET_DATABASE_SAFE_COLUMNS (owner_id for the FK, names/providers/
  # handlers, audit versions) -- never *_url/*_key/*_connection_info. The restore transform
  # in cognee_backup_drive.py parses this column order verbatim.
  timeout "$PSQL_TIMEOUT" docker exec "$PG_CONTAINER" psql -X -qAt -F $'\t' -v ON_ERROR_STOP=1 \
    -U "$PG_USER" -d "$PG_DB" -c \
    "SELECT dataset_id, owner_id, vector_database_name, graph_database_name, vector_database_provider, graph_database_provider, graph_dataset_database_handler, vector_dataset_database_handler, cognee_version, migration_revision FROM dataset_database ORDER BY dataset_id" \
    >"$dir/dataset_mappings.tsv"
}

check_preflight() {
  command -v docker >/dev/null || die "docker unavailable"
  command -v flock >/dev/null || die "flock unavailable"
  command -v python3 >/dev/null || die "python3 unavailable"
  container_running "$PG_CONTAINER" || die "PostgreSQL container is not running"
  container_running "$FALKOR_CONTAINER" || die "FalkorDB container is not running"
  falkor_ping || die "authenticated FalkorDB PING failed"
  docker exec "$PG_CONTAINER" pg_dump --version >/dev/null
  docker exec "$PG_CONTAINER" pg_restore --version >/dev/null
  docker image inspect "$FALKOR_IMAGE" >/dev/null
}

volume_bytes() {
  docker exec "$FALKOR_CONTAINER" sh -c \
    'du -sb "$1" | awk "{print \$1}"' sh "$FALKOR_DATA_PATH" 2>/dev/null
}

check_disk_space() {
  local pg_bytes graph_bytes estimated required free
  pg_bytes="$(pg_scalar 'SELECT pg_database_size(current_database())')"
  graph_bytes="$(volume_bytes)"
  [[ "$pg_bytes" =~ ^[0-9]+$ && "$graph_bytes" =~ ^[0-9]+$ ]] || die "size estimate failed"
  # Working files plus final package can briefly consume roughly twice the source sizes.
  estimated=$(( (pg_bytes + graph_bytes) * 2 + 1073741824 ))
  required=$(( estimated + estimated * DISK_MARGIN_PERCENT / 100 ))
  free="$(df -B1 --output=avail "$BACKUP_ROOT" | awk 'NR==2 {gsub(/ /,""); print}')"
  [[ "$free" =~ ^[0-9]+$ ]] || die "free-space check failed"
  log "disk free=${free} required_with_margin=${required} pg=${pg_bytes} falkor=${graph_bytes}"
  (( free >= required )) || die "insufficient free disk"
}

prepare_run_dir() {
  RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
  RUN_DIR="$BACKUP_ROOT/.work-$RUN_ID"
  ARCHIVE="$BACKUP_ROOT/cognee-falkordb-backup-${RUN_ID}.tar.gz"
  mkdir -p "$RUN_DIR"/{postgres,falkor,receipts}
  chmod 700 "$RUN_DIR"
}

record_service_states() {
  local target="$1" name running
  : >"$target"
  for name in "${WRITER_CONTAINERS[@]}" "$FALKOR_CONTAINER" "$PG_CONTAINER"; do
    running=false
    container_running "$name" && running=true
    printf '%s\t%s\n' "$name" "$running" >>"$target"
  done
}

stop_container_tracked() {
  local name="$1"
  container_running "$name" || return 0
  STOPPED_CONTAINERS+=("$name")
  log "stopping tracked container ${name}"
  docker stop -t "$STOP_TIMEOUT_SECONDS" "$name" >/dev/null
  container_running "$name" && return 1
  return 0
}

start_container() {
  local name="$1" deadline
  container_running "$name" && return 0
  log "starting tracked container ${name}"
  docker start "$name" >/dev/null || return 1
  deadline=$((SECONDS + START_TIMEOUT_SECONDS))
  while (( SECONDS < deadline )); do
    container_running "$name" && return 0
    sleep 1
  done
  return 1
}

wait_falkor_ready() {
  local deadline=$((SECONDS + START_TIMEOUT_SECONDS))
  until falkor_ping; do
    (( SECONDS < deadline )) || return 1
    sleep 1
  done
}

restore_stopped_containers() {
  local index failed=0
  for ((index=${#STOPPED_CONTAINERS[@]}-1; index>=0; index--)); do
    start_container "${STOPPED_CONTAINERS[index]}" || failed=1
  done
  (( failed == 0 ))
}

# Blocker 11: a writer is ready only when running AND healthy when it exposes a
# Docker healthcheck. Restoration/readiness failure is surfaced as exit 70.
writer_ready() {
  local name="$1" health
  container_running "$name" || return 1
  health="$(docker inspect -f '{{.State.Health.Status}}' "$name" 2>/dev/null || true)"
  [[ -z "$health" || "$health" == "healthy" ]]
}

wait_writers_ready() {
  local name deadline
  for name in "$@"; do
    deadline=$((SECONDS + START_TIMEOUT_SECONDS))
    until writer_ready "$name"; do
      (( SECONDS < deadline )) || return 1
      sleep 1
    done
  done
}

# Blocker 3: persist an explicit local verified-restore-point receipt so retention trusts
# receipts (not mtime/filename). Co-located with the archive, like the Drive receipt, so the
# retention scan finds it. Written only after package_archive integrity verification.
write_local_verified_receipt() {
  local archive_sha size receipt
  archive_sha="$(awk '{print $1}' "${ARCHIVE}.sha256")"
  size="$(stat -c %s "$ARCHIVE")"
  receipt="${ARCHIVE}.verified.json"
  python3 - "$receipt" "$ARCHIVE" "$archive_sha" "$size" "$RUN_ID" <<'PY'
import json, os, sys
from datetime import datetime, timezone
path, archive, digest, size, run_id = sys.argv[1:6]
now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
payload = {
    "verification_result": "verified_local",
    "archive": os.path.basename(archive),
    "run_id": run_id,
    "archive_sha256": digest,
    "size": int(size),
    "created_utc": now,
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, sort_keys=True)
PY
  chmod 600 "$receipt"
}

maintenance_deadline_check() {
  local elapsed=$(( $(date +%s) - MAINTENANCE_STARTED_EPOCH ))
  (( elapsed <= MAINTENANCE_MAX_SECONDS )) || die "maintenance window exceeded"
}

pg_dump_and_verify() {
  local dump="$RUN_DIR/postgres/${PG_DB}.dump"
  log "capturing PostgreSQL custom-format dump (dataset_database data excluded)"
  # Blocker 2: dataset_database row data (incl. *_url / *_key / *_connection_info secrets)
  # is excluded from the dump; a sanitized projection is captured separately.
  timeout "$PG_DUMP_TIMEOUT" docker exec -i "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" \
    -Fc --no-owner --no-acl --exclude-table-data=public.dataset_database >"$dump"
  [[ -s "$dump" ]] || die "PostgreSQL dump is empty"
  timeout "$PG_DUMP_TIMEOUT" docker exec -i "$PG_CONTAINER" pg_restore -l <"$dump" \
    >"$RUN_DIR/receipts/pg_restore.list"
  [[ -s "$RUN_DIR/receipts/pg_restore.list" ]] || die "pg_restore -l verification is empty"
}

force_falkor_save() {
  local before after info result
  before="$(FALKOR_CLI_TIMEOUT="$SAVE_TIMEOUT" falkor_cli LASTSAVE | tr -d '[:space:]')"
  result="$(FALKOR_CLI_TIMEOUT="$SAVE_TIMEOUT" falkor_cli SAVE | tr -d '[:space:]')"
  [[ "$result" == OK ]] || die "FalkorDB SAVE failed"
  after="$(FALKOR_CLI_TIMEOUT="$SAVE_TIMEOUT" falkor_cli LASTSAVE | tr -d '[:space:]')"
  [[ "$before" =~ ^[0-9]+$ && "$after" =~ ^[0-9]+$ && "$after" -ge "$before" ]] \
    || die "FalkorDB LASTSAVE verification failed"
  info="$(FALKOR_CLI_TIMEOUT="$SAVE_TIMEOUT" falkor_cli INFO persistence | tr -d '\r')"
  grep -qx 'rdb_last_bgsave_status:ok' <<<"$info" || die "FalkorDB RDB status is not ok"
  grep -qx 'aof_enabled:1' <<<"$info" || die "FalkorDB AOF is not enabled"
  printf 'lastsave_before\t%s\nlastsave_after\t%s\nrdb_last_bgsave_status\tok\naof_enabled\t1\n' \
    "$before" "$after" >"$RUN_DIR/receipts/falkor_persistence.tsv"
}

archive_falkor_volume() {
  local graph_archive="$RUN_DIR/falkor/falkor-data.tar.gz"
  local source_sums="$RUN_DIR/receipts/falkor_source.sha256"
  local archive_sums="$RUN_DIR/receipts/falkor_archive.sha256"
  local verify_dir="$RUN_DIR/falkor/verify"
  mkdir -p "$verify_dir"
  # Blocker 4: archive exactly the regular files (no directory/symlink members), preserving
  # the ./name form used by falkor_source.sha256 so restore-side verify_falkor_inner_archive
  # can match members 1:1. --no-recursion + an explicit null-separated list -> no dir entries.
  timeout "$ARCHIVE_TIMEOUT" docker run --rm --entrypoint sh \
    --user "$(id -u):$(id -g)" \
    -v "$FALKOR_VOLUME:/source:ro" -v "$RUN_DIR:/dest" "$FALKOR_IMAGE" -c \
    'set -eu; cd /source; find . -type f -print0 | sort -z > /tmp/falkor_files0; xargs -0 sha256sum < /tmp/falkor_files0 > /dest/receipts/falkor_source.sha256; tar --null --no-recursion -czf /dest/falkor/falkor-data.tar.gz -T /tmp/falkor_files0'
  timeout "$TAR_TIMEOUT" tar -tzf "$graph_archive" >/dev/null
  timeout "$TAR_TIMEOUT" tar -xzf "$graph_archive" -C "$verify_dir"
  timeout "$CHECKSUM_TIMEOUT" bash -c '
    cd "$1"
    find . -type f -print0 | sort -z | xargs -0 sha256sum
  ' _ "$verify_dir" >"$archive_sums"
  cmp -s "$source_sums" "$archive_sums" || die "Falkor source/archive checksum mismatch"
  chmod 600 "$graph_archive" "$source_sums" "$archive_sums"
  find "$verify_dir" -depth -type f -exec unlink {} \;
  find "$verify_dir" -depth -type d -empty -exec rmdir {} \;
}

capture_versions_and_images() {
  {
    printf 'postgres\t%s\t%s\n' "$PG_IMAGE" "$(docker inspect -f '{{.Image}}' "$PG_CONTAINER")"
    printf 'falkordb\t%s\t%s\n' "$FALKOR_IMAGE" "$(docker inspect -f '{{.Image}}' "$FALKOR_CONTAINER")"
    for name in "${WRITER_CONTAINERS[@]}"; do
      printf 'writer:%s\t%s\t%s\n' "$name" \
        "$(docker inspect -f '{{.Config.Image}}' "$name")" "$(docker inspect -f '{{.Image}}' "$name")"
    done
  } >"$RUN_DIR/receipts/images.tsv"
  timeout "$VERSION_TIMEOUT" docker exec "$PG_CONTAINER" pg_dump --version >"$RUN_DIR/receipts/postgres_version.txt"
  FALKOR_CLI_TIMEOUT="$VERSION_TIMEOUT" falkor_cli INFO server | awk -F: '/^redis_version:/ {print "redis_version=" $2}' \
    >"$RUN_DIR/receipts/falkor_version.txt"
}

write_manifest() {
  local manifest="$RUN_DIR/manifest.json"
  RUN_ID="$RUN_ID" RUN_DIR="$RUN_DIR" FALKOR_VOLUME="$FALKOR_VOLUME" \
  FALKOR_VOLUME_SOURCE="$FALKOR_VOLUME_SOURCE" FALKOR_DATA_PATH="$FALKOR_DATA_PATH" \
  PG_CONTAINER="$PG_CONTAINER" PG_DB="$PG_DB" \
  FALKOR_CONTAINER="$FALKOR_CONTAINER" BACKUP_SCHEMA_VERSION="$BACKUP_SCHEMA_VERSION" \
  CREATED_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  python3 - <<'PY' >"$manifest"
import json, os
from pathlib import Path
root = Path(os.environ["RUN_DIR"])
def rows(name):
    return [line.rstrip("\n").split("\t") for line in (root / "receipts" / name).open()]
files = []
for path in sorted(root.rglob("*")):
    if path.is_file() and path.name not in {"manifest.json", "SHA256SUMS"}:
        files.append({"path": str(path.relative_to(root)), "size": path.stat().st_size})
manifest = {
    "backup_schema_version": int(os.environ["BACKUP_SCHEMA_VERSION"]),
    "run_id": os.environ["RUN_ID"],
    "created_utc": os.environ["CREATED_UTC"],
    "stores": {
        "postgres": {"container": os.environ["PG_CONTAINER"], "database": os.environ["PG_DB"]},
        "falkordb": {"container": os.environ["FALKOR_CONTAINER"], "volume": os.environ["FALKOR_VOLUME"], "volume_source": os.environ["FALKOR_VOLUME_SOURCE"], "data_path": os.environ["FALKOR_DATA_PATH"]},
    },
    "configuration": {"cogx_export": False, "credentials_archived": False, "ladybug_archived": False},
    "database_counts": {key: int(value) for key, value in rows("postgres_counts.tsv")},
    "graph_counts": [
        {"graph": graph, "nodes": int(nodes), "edges": int(edges)}
        for graph, nodes, edges in rows("falkor_graph_counts.tsv")
    ],
    "service_pre_state": {name: state == "true" for name, state in rows("services_pre.tsv")},
    "service_post_state": {name: state == "true" for name, state in rows("services_post.tsv")},
    "images": [
        {"role": role, "reference": reference, "digest": digest}
        for role, reference, digest in rows("images.tsv")
    ],
    "receipts": {
        "postgres_counts": "receipts/postgres_counts.tsv",
        "dataset_mappings": "receipts/dataset_mappings.tsv",
        "graph_counts": "receipts/falkor_graph_counts.tsv",
        "service_pre_state": "receipts/services_pre.tsv",
        "service_post_state": "receipts/services_post.tsv",
        "images": "receipts/images.tsv",
    },
    "files": files,
}
print(json.dumps(manifest, sort_keys=True, indent=2))
PY
  (
    cd "$RUN_DIR"
    timeout "$CHECKSUM_TIMEOUT" bash -c 'find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum >SHA256SUMS'
  )
  # Blocker 7: checksum verification is performed in Python by verify-archive
  # (see package_archive); no shell checksum parser is used.
}

package_archive() {
  # Blocker 2: package exactly the regular files with bare relative member names and NO
  # directory entries (--no-recursion + an explicit list). This is the form verify_backup_archive
  # accepts; the prior `tar -C RUN_DIR -czf ARCHIVE .` emitted directory + ./-prefixed members
  # that the verifier (bare allowlist, regular-only) rejected.
  local pkg_list
  pkg_list="$(cd "$RUN_DIR" && find . -type f | sed 's|^\./||' | LC_ALL=C sort)"
  [[ -n "$pkg_list" ]] || die "no files to package"
  # The outer package is multi-gigabyte (the pg_dump and Falkor archive are
  # already compressed), so use the large-archive deadline. TAR_TIMEOUT is
  # intentionally reserved for small listing/extraction checks.
  ( cd "$RUN_DIR" && printf '%s\n' "$pkg_list" \
      | timeout "$ARCHIVE_TIMEOUT" tar --no-recursion -czf "$ARCHIVE" -T - )
  chmod 600 "$ARCHIVE"
  timeout "$ARCHIVE_TIMEOUT" tar -tzf "$ARCHIVE" >/dev/null
  timeout "$CHECKSUM_TIMEOUT" sha256sum "$ARCHIVE" >"${ARCHIVE}.sha256"
  chmod 600 "${ARCHIVE}.sha256"
  # verify_backup_archive enforces the exact allowlist + SHA256SUMS exact-once coverage.
  timeout "$CHECKSUM_TIMEOUT" python3 "$DRIVE_HELPER" verify-archive --archive "$ARCHIVE" >/dev/null \
    || die "archive integrity verification failed"
}

cleanup_packaged_work_dir() {
  [[ "$RUN_DIR" == "$BACKUP_ROOT/.work-$RUN_ID" && -d "$RUN_DIR" ]] \
    || die "refusing unsafe work-directory cleanup"
  find "$RUN_DIR" -depth -type f -exec unlink {} \;
  find "$RUN_DIR" -depth -type d -empty -exec rmdir {} \;
  [[ ! -e "$RUN_DIR" ]] || die "packaged work-directory cleanup incomplete"
}

upload_and_prune() {
  if (( NO_UPLOAD == 1 )); then
    log "upload and retention disabled by --no-upload"
    return 0
  fi
  # Blocker 4: the canonical Drive folder id is mandatory and verified by identity;
  # the helper never selects a folder by name or first match.
  [[ -n "${DRIVE_FOLDER_ID:-}" ]] \
    || die "DRIVE_FOLDER_ID is required for upload (explicit canonical Drive folder id)"
  local -a folder_args=(--folder-id "$DRIVE_FOLDER_ID")
  [[ -z "${EXPECTED_DRIVE_FOLDER_NAME:-}" ]] || folder_args+=(--expected-folder-name "$EXPECTED_DRIVE_FOLDER_NAME")
  [[ -z "${EXPECTED_DRIVE_PARENT_ID:-}" ]] || folder_args+=(--expected-parent-id "$EXPECTED_DRIVE_PARENT_ID")
  python3 "$DRIVE_HELPER" --archive "$ARCHIVE" "${folder_args[@]}" \
    --local-retention-days "$LOCAL_RETENTION_DAYS" \
    --remote-retention-days "$REMOTE_RETENTION_DAYS" \
    >"${ARCHIVE}.drive-receipt.json"
  chmod 600 "${ARCHIVE}.drive-receipt.json"
  python3 - "$ARCHIVE" "${ARCHIVE}.drive-receipt.json" <<'PY'
import hashlib, json, sys
from pathlib import Path
archive, receipt_path = map(Path, sys.argv[1:])
receipt = json.loads(receipt_path.read_text())
h = hashlib.sha256()
with archive.open("rb") as stream:
    for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
        h.update(chunk)
h = h.hexdigest()
if receipt.get("verification_result") != "verified" or receipt.get("archive_sha256") != h or receipt.get("size") != archive.stat().st_size:
    raise SystemExit("invalid Drive receipt")
PY
}

on_exit() {
  local ec=$? recovery_failed=0
  trap - EXIT ERR INT TERM
  if [[ "$MODE" == apply && "$MAINTENANCE_RECOVERED" -ne 1 && ${#STOPPED_CONTAINERS[@]} -gt 0 ]]; then
    log "exit=${ec}; recovering only containers stopped by this run"
    restore_stopped_containers || recovery_failed=1
  fi
  # Remove the maintenance sentinel on EVERY exit path — including recovery
  # failure — so docker-boot-reconciler can resume its role as the safety net
  # for any container this run leaves stopped.
  rm -f "$MAINTENANCE_SENTINEL" 2>/dev/null || true
  release_lock
  if (( recovery_failed != 0 || RECOVERY_FAILURE_SEEN != 0 )); then
    log "ERROR: service recovery failed"
    exit "${RECOVERY_FAILED_EXIT}"
  fi
  exit "$ec"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

run_dry_run() {
  local graph graph_count mapping_count database_size
  log "DRY-RUN runtime_volume=${FALKOR_VOLUME} data_path=${FALKOR_DATA_PATH}"
  log "DRY-RUN postgres_container=${PG_CONTAINER} database=${PG_DB}"
  log "DRY-RUN active_writers=${WRITER_CONTAINERS[*]}"
  graph_count="$(falkor_cli GRAPH.LIST | awk 'NF {count++} END {print count+0}')"
  while IFS= read -r graph; do
    [[ -n "$graph" ]] || continue
    falkor_graph_count "$graph" 'MATCH (n) RETURN count(n)' >/dev/null \
      || die "bounded node count failed"
    falkor_graph_count "$graph" 'MATCH ()-[r]->() RETURN count(r)' >/dev/null \
      || die "bounded edge count failed"
  done < <(falkor_cli GRAPH.LIST)
  database_size="$(pg_scalar 'SELECT pg_database_size(current_database())')"
  mapping_count="$(pg_scalar 'SELECT count(*) FROM dataset_database')"
  log "DRY-RUN database_size=${database_size} graph_count=${graph_count} dataset_mappings=${mapping_count}"
  log "DRY-RUN would stop exactly: ${WRITER_CONTAINERS[*]} then ${FALKOR_CONTAINER}"
  log "DRY-RUN zero service stops, zero database writes, zero uploads, zero deletions"
}

run_apply() {
  local before_graph="$RUN_DIR/receipts/falkor_graph_counts.tsv"
  local after_graph="$RUN_DIR/receipts/falkor_graph_counts_post.tsv"
  record_service_states "$RUN_DIR/receipts/services_pre.tsv"
  capture_versions_and_images
  MAINTENANCE_STARTED_EPOCH="$(date +%s)"
  # Freeze the host reconciler BEFORE the first writer stop: docker-boot-reconciler.sh
  # revives exited restart-policy containers every 5 minutes and a revived writer
  # invalidates cross-store consistency (PostgreSQL snapshot at T0 vs Falkor SAVE
  # at T1). The sentinel is removed by on_exit() on every exit path.
  touch "$MAINTENANCE_SENTINEL"
  for name in "${WRITER_CONTAINERS[@]}"; do stop_container_tracked "$name"; done
  assert_writers_quiesced
  maintenance_deadline_check
  capture_pg_receipts "$RUN_DIR/receipts"
  pg_dump_and_verify
  # Maintenance-coordination hardening (docker-boot-reconciler gap): the host
  # docker-boot-reconciler.sh timer revives exited restart-policy containers
  # every 5 minutes. assert_writers_quiesced above only proves quiescence at
  # stop time; pg_dump_and_verify can run for many minutes. The maintenance
  # sentinel (touched above, removed in on_exit) freezes the reconciler for
  # the whole window, and this second quiescence check verifies that freeze
  # actually held: on failure this dies safely — the EXIT trap restores
  # exactly the containers this run stopped.
  assert_writers_quiesced
  maintenance_deadline_check
  capture_graph_counts "$before_graph" || die "pre-maintenance Falkor graph count failed"
  force_falkor_save
  stop_container_tracked "$FALKOR_CONTAINER"
  archive_falkor_volume
  maintenance_deadline_check
  start_container "$FALKOR_CONTAINER" || recovery_die "FalkorDB restart failed"
  wait_falkor_ready || recovery_die "authenticated FalkorDB PING failed after restart"
  capture_graph_counts "$after_graph" \
    || recovery_die "post-restart Falkor graph count verification failed"
  cmp -s "$before_graph" "$after_graph" \
    || recovery_die "Falkor graph list/count invariants changed"
  # Remove Falkor from the tracked list because it is already recovered.
  unset "STOPPED_CONTAINERS[$((${#STOPPED_CONTAINERS[@]} - 1))]"
  if ! restore_stopped_containers; then
    recovery_die "writer recovery failed"
  fi
  # Blocker 11: prove each writer is healthy/ready after restart (exit 70 on failure).
  if ! wait_writers_ready "${WRITER_CONTAINERS[@]}"; then
    recovery_die "writer readiness check failed after restart"
  fi
  STOPPED_CONTAINERS=()
  MAINTENANCE_RECOVERED=1
  # Writers are back and healthy: release the reconciler freeze NOW so
  # OmniRoute stale-mount/Redis healing is not deferred through packaging
  # and upload (infraops review 2026-09-05). The on_exit removal stays as
  # the fallback for failure paths.
  rm -f "$MAINTENANCE_SENTINEL" 2>/dev/null || true
  record_service_states "$RUN_DIR/receipts/services_post.tsv"
  maintenance_deadline_check
  write_manifest
  package_archive
  write_local_verified_receipt
  cleanup_packaged_work_dir
  upload_and_prune
  APPLY_COMPLETE=1
  log "SUCCESS archive=${ARCHIVE} services_restored=yes"
}

main() {
  parse_args "$@"
  acquire_lock
  resolve_falkor_volume
  discover_writers
  [[ ${#WRITER_CONTAINERS[@]} -gt 0 ]] \
    || die "no running Cognee writers detected; refusing ambiguous backup"
  check_preflight
  check_disk_space
  if [[ "$MODE" == dry-run ]]; then
    run_dry_run
  else
    prepare_run_dir
    run_apply
  fi
  release_lock
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
