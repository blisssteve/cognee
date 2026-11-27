#!/usr/bin/env bash
# Supplemental vector-database capture for per-dataset UUID PostgreSQL stores.
#
# Scope (update t_cd25043d): the native falkordb scheduled backup dumps only
# cognee_db (dataset_database data excluded). The per-dataset UUID vector
# databases (17 UUID DBs + legacy cognee_db_broken_20260731_192141) are NOT
# covered by it. This tool captures every non-template database that the
# native archive does not cover, streaming pg_dump -Fc directly to a dedicated
# /mnt/c root so the 37 GB WSL / filesystem is never used for staging.
#
# Safety contract (enforced, see tests/test_vector_supplemental_tooling.py):
#   * Dry run by default. Real capture needs BOTH --apply AND
#     CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES.
#   * Read-only against production: only SELECT / BEGIN / COMMIT / SET and
#     pg_dump (ACCESS SHARE locks only). Never stops, restarts, or writes to
#     the production server, and never halts writers itself.
#   * Snapshot-consistent count evidence: per DB, table counts and vector
#     metadata are captured inside a REPEATABLE READ transaction whose
#     exported snapshot is then handed to pg_dump via --snapshot, so counts
#     and dump share one snapshot. Alternative documented mode:
#     --count-mode quiesced --quiesce-attestation TEXT for parent-controlled
#     writer-quiesced capture (counts captured pre-dump, attestation stored
#     in the manifest). No writer stop is ever performed by this tool.
#   * Full inventory inclusion: every non-template database is classified.
#     postgres + cognee_db are excluded_by_design (recorded, never silent);
#     everything else (including orphan/broken DBs) is dumped. Any DB that
#     cannot be inventoried, connected, counted or dumped is recorded as an
#     error and FAILS the run (exit 1) - never silently dropped.
#   * Fail-closed guards: production container/image identity check, target
#     root must live directly under /mnt/c (never under /mnt/c/Users), free
#     capacity floor, per-op timeouts, flock against concurrent captures.
#   * Secret safety: dumps UNCONDITIONALLY exclude public.dataset_database
#     row data (--exclude-table-data=public.dataset_database; Blocker 2).
#     Databases containing dataset_database are refused unless
#     --allow-dataset-database permits capturing their schema with ZERO secret rows.
#     No credential is ever placed on a command line, in a receipt, or in a log.
#   * Durable artifacts: per-DB dump + .sha256 + metadata, manifest.json +
#     manifest.sha256, run-receipt.json (written even on failure via EXIT
#     trap) all under the run directory on /mnt/c.
#
# Companion verifier: cognee_vector_supplemental_restore_verify.sh
set -Eeuo pipefail
umask 077

TOOL_NAME="cognee_vector_supplemental_backup.sh"
TOOL_VERSION="1.0.0"
MANIFEST_SCHEMA_VERSION=1
MODE="dry-run"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOUNDED_IO_BIN="${BOUNDED_IO_BIN:-$SCRIPT_DIR/cognee_bounded_io.py}"

DOCKER_BIN="${DOCKER_BIN:-docker}"
DF_BIN="${DF_BIN:-df}"
SHA256SUM_BIN="${SHA256SUM_BIN:-sha256sum}"
FLOCK_BIN="${FLOCK_BIN:-flock}"
PG_CONTAINER="${PG_CONTAINER:-postgres}"
PG_USER="${PG_USER:-cognee}"
TARGET_ROOT="${VECTOR_SUPPLEMENTAL_TARGET_ROOT:-/mnt/c/cognee-vector-supplemental}"
EXPECTED_IMAGE_CONFIG="${EXPECTED_PG_IMAGE_CONFIG:-pgvector/pgvector:pg17}"
COUNT_MODE="snapshot"
QUIESCE_ATTESTATION=""
DB_INCLUDE_LIST=""
EXPECT_IN_SCOPE=18
DUMP_TIMEOUT="${PG_DUMP_TIMEOUT:-14400}"
COUNT_TIMEOUT="${COUNT_TIMEOUT:-1800}"
INVENTORY_TIMEOUT="${INVENTORY_TIMEOUT:-120}"
CAPACITY_FACTOR_NUM=115   # require ~1.15x inventory bytes + slack, dump is compressed
CAPACITY_SLACK_BYTES=$((512 * 1024 * 1024))
MIN_FREE_BYTES_OVERRIDE=0
ALLOW_DATASET_DATABASE=0
ALLOW_OFF_MNT_C=0
RUN_ID=""
RUN_DIR=""
LOCK_FD=""
RECEIPT_PATH=""
RECEIPT_WRITTEN=0
OVERALL_FAILED=0

declare -a INVENTORY_ORDER=()
declare -A DB_SIZE_BYTES DB_ALLOWCONN DB_CLASS DB_STATUS DB_ERRCODE DB_ERRMSG
declare -A DB_SNAPSHOT_ID DB_DUMP_BYTES DB_DUMP_SHA DB_TABLES_TSV DB_COUNTS_TSV
declare -A DB_VECTOR_TSV DB_INDEXES_TSV DB_EXTS_TSV
declare -a EXCLUDED_BY_DESIGN=()
declare -a TEMPLATE_SEEN=()

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

die() { log "FATAL: $*"; exit 1; }

usage() {
  cat <<EOF
Usage: ${TOOL_NAME} [--dry-run | --apply] [options]

Supplemental pg_dump -Fc capture of every per-dataset UUID vector database to
a dedicated /mnt/c root. Streams directly to the destination (no WSL staging).

  --dry-run                    Inventory + plan only; writes nothing (default).
  --apply                      Perform the capture. Also requires
                               CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES.
  --target-root DIR            Destination root (default /mnt/c/cognee-vector-supplemental).
                               Must live directly under /mnt/c, never under /mnt/c/Users.
  --count-mode snapshot        Per-DB counts inside the same exported snapshot as
                               pg_dump (default).
  --count-mode quiesced        Documented alternative: writers quiesced by the
                               parent; requires --quiesce-attestation TEXT.
  --quiesce-attestation TEXT   Record who/when/how writers were quiesced.
  --db-include-list FILE       Pin the exact expected database list (one name per
                               line). Missing names fail the run.
  --expect-in-scope N          Fail closed unless exactly N databases are in
                               scope (default 18: 17 UUID + 1 legacy broken).
  --dump-timeout SECS          Per-DB pg_dump bound (default 14400).
  --count-timeout SECS         Statement/read bound for count session (default 1800).
  --min-free-bytes BYTES       Capacity floor override (default: computed from sizes).
  --allow-dataset-database     Permit capture of DBs containing public.dataset_database
                               (schema captured, row data UNCONDITIONALLY excluded).
  --allow-off-mnt-c            Permit a target root outside /mnt/c (tests only).
Environment overrides: DOCKER_BIN, DF_BIN, SHA256SUM_BIN, FLOCK_BIN, PG_CONTAINER,
PG_USER, EXPECTED_PG_IMAGE_CONFIG, VECTOR_SUPPLEMENTAL_TARGET_ROOT.
EOF
}

on_exit() {
  local rc=$?
  if [[ -n "$RUN_DIR" && $RECEIPT_WRITTEN -eq 0 ]]; then
    write_receipt "$rc" >/dev/null 2>&1 || true
  fi
  if [[ -n "$LOCK_FD" ]]; then
    eval "exec ${LOCK_FD}>&-" 2>/dev/null || true
  fi
  exit "$rc"
}
trap on_exit EXIT

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) MODE="dry-run" ;;
    --apply) MODE="apply" ;;
    --target-root) TARGET_ROOT="${2:?}"; shift ;;
    --count-mode)
      COUNT_MODE="${2:?}"; shift
      [[ "$COUNT_MODE" == snapshot || "$COUNT_MODE" == quiesced ]] \
        || die "--count-mode must be snapshot or quiesced" ;;
    --quiesce-attestation) QUIESCE_ATTESTATION="${2:?}"; shift ;;
    --db-include-list) DB_INCLUDE_LIST="${2:?}"; shift ;;
    --expect-in-scope) EXPECT_IN_SCOPE="${2:?}"; shift ;;
    --dump-timeout) DUMP_TIMEOUT="${2:?}"; shift ;;
    --count-timeout) COUNT_TIMEOUT="${2:?}"; shift ;;
    --min-free-bytes) MIN_FREE_BYTES_OVERRIDE="${2:?}"; shift ;;
    --allow-dataset-database) ALLOW_DATASET_DATABASE=1 ;;
    --allow-off-mnt-c) ALLOW_OFF_MNT_C=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
  shift
done

[[ "$COUNT_MODE" == quiesced && -z "$QUIESCE_ATTESTATION" ]] \
  && die "--count-mode quiesced requires --quiesce-attestation documenting the parent-controlled writer quiesce"

if [[ "$MODE" == apply && "${CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP:-}" != YES ]]; then
  die "--apply requires CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES"
fi

require_bin() { command -v "$1" >/dev/null 2>&1 || die "required binary not found: $1"; }
require_bin "$DOCKER_BIN"; require_bin python3; require_bin timeout
require_bin "$SHA256SUM_BIN"
[[ "$MODE" == apply ]] && { require_bin "$DF_BIN"; require_bin "$FLOCK_BIN"; }

# ---------------------------------------------------------------------------
# Identity guard: the read-only source must be the production postgres
# container running the expected pgvector image.
# ---------------------------------------------------------------------------
verify_source_identity() {
  local running image_config image_id
  running="$(timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" ps --filter "name=^${PG_CONTAINER}\$" --format '{{.Names}}' 2>/dev/null | head -n1 || true)"
  [[ "$running" == "$PG_CONTAINER" ]] || die "production container '${PG_CONTAINER}' is not running (found: '${running:-none}')"
  image_config="$(timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" inspect "$PG_CONTAINER" --format '{{.Config.Image}}' 2>/dev/null || true)"
  [[ "$image_config" == "$EXPECTED_IMAGE_CONFIG" ]] \
    || die "container ${PG_CONTAINER} image '${image_config}' != expected '${EXPECTED_IMAGE_CONFIG}'"
  image_id="$(timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" inspect "$PG_CONTAINER" --format '{{.Image}}' 2>/dev/null || true)"
  [[ -n "$image_id" ]] || die "could not read image id of ${PG_CONTAINER}"
  PROD_IMAGE_CONFIG="$image_config"
  PROD_IMAGE_ID="$image_id"
  PROD_REPO_DIGESTS="$(timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" image inspect "$image_id" --format '{{json .RepoDigests}}' 2>/dev/null || echo '[]')"
  PG_SERVER_VERSION="$(timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" exec "$PG_CONTAINER" psql -X -U "$PG_USER" -d postgres -tAc 'SHOW server_version' 2>/dev/null | head -n1 || true)"
  [[ -n "$PG_SERVER_VERSION" ]] || die "could not read server version from ${PG_CONTAINER}"
  timeout "$INVENTORY_TIMEOUT" "$DOCKER_BIN" exec "$PG_CONTAINER" pg_dump --version >/dev/null 2>&1 \
    || die "pg_dump not available inside ${PG_CONTAINER}"
}

# Single-shot scalar/vector query helper (read-only, bounded).
pg_query_lines() { # $1=db $2=sql
  timeout "$COUNT_TIMEOUT" "$DOCKER_BIN" exec "$PG_CONTAINER" psql -X -qAt -v ON_ERROR_STOP=1 \
    -U "$PG_USER" -d "$1" -c "$2" 2>/dev/null
}

# ---------------------------------------------------------------------------
# Inventory: every non-template database, classified. Fail closed on anything
# that cannot be inventoried or connected.
# ---------------------------------------------------------------------------
read_inventory() {
  local line name size allowconn istemplate
  # NOTE: the < <(...) redirection and IFS= are both part of the WHILE
  # compound command, so IFS is correctly exported to the command's
  # environment inside the process-substitution subshell.
  while IFS='|' read -r name size allowconn istemplate; do
    [[ -n "$name" ]] || continue
    INVENTORY_ORDER+=("$name")
    DB_SIZE_BYTES["$name"]="$size"
    DB_ALLOWCONN["$name"]="$allowconn"
    if [[ "$istemplate" == t || "$istemplate" == true ]]; then
      DB_CLASS["$name"]="template"
      TEMPLATE_SEEN+=("$name")
      continue
    fi
    case "$name" in
      postgres)
        DB_CLASS["$name"]="excluded_by_design"
        DB_STATUS["$name"]="excluded"
        EXCLUDED_BY_DESIGN+=("postgres|maintenance database (no user vector data)") ;;
      cognee_db)
        DB_CLASS["$name"]="excluded_by_design"
        DB_STATUS["$name"]="excluded"
        EXCLUDED_BY_DESIGN+=("cognee_db|covered by native cognee_falkordb_scheduled_backup.sh archive") ;;
      *)
        DB_CLASS["$name"]="in_scope"
        DB_STATUS["$name"]="pending" ;;
    esac
  done < <(
    IFS='|' pg_query_lines postgres \
      "SELECT datname||'|'||pg_database_size(datname)||'|'||datallowconn||'|'||datistemplate FROM pg_database ORDER BY datname" \
      || die "inventory query failed on ${PG_CONTAINER}"
  )
  [[ ${#INVENTORY_ORDER[@]} -gt 0 ]] || die "inventory returned no databases (fail closed)"
}

apply_include_list() {
  local want name found_missing=0
  [[ -z "$DB_INCLUDE_LIST" ]] && return 0
  [[ -r "$DB_INCLUDE_LIST" ]] || die "cannot read --db-include-list $DB_INCLUDE_LIST"
  while IFS= read -r want; do
    want="${want%%#*}"; want="$(echo "$want" | tr -d '[:space:]')"
    [[ -z "$want" ]] && continue
    [[ "$want" =~ ^[A-Za-z0-9_.-]+$ ]] || die "invalid database name in include list: $want"
    found=0
    for name in "${INVENTORY_ORDER[@]}"; do
      if [[ "$name" == "$want" ]]; then found=1; break; fi
    done
    if [[ $found -ne 1 ]]; then
      log "ERROR: include-list database missing from live inventory: $want"
      found_missing=1
    fi
  done <"$DB_INCLUDE_LIST"
  [[ $found_missing -eq 0 ]] || die "include list does not match live inventory (fail closed)"
  for name in "${INVENTORY_ORDER[@]}"; do
    if [[ "${DB_CLASS[$name]:-}" == in_scope ]] && ! grep -qxF "$name" "$DB_INCLUDE_LIST"; then
      DB_CLASS["$name"]="out_of_list"
      DB_STATUS["$name"]="excluded"
    fi
  done
}

count_in_scope() {
  local name n=0
  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] && n=$((n+1))
  done
  echo "$n"
}

check_scope() {
  local n
  n="$(count_in_scope)"
  [[ "$n" -eq "$EXPECT_IN_SCOPE" ]] || {
    log "in-scope database count $n != expected $EXPECT_IN_SCOPE; in-scope set:"
    for name in "${INVENTORY_ORDER[@]}"; do
      [[ "${DB_CLASS[$name]:-}" == in_scope ]] && log "  in-scope: $name" >&2
    done
    die "inventory scope mismatch (fail closed)"
  }
}

check_connectable() {
  local name out
  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] || continue
    if [[ "${DB_ALLOWCONN[$name]}" != t && "${DB_ALLOWCONN[$name]}" != true ]]; then
      DB_STATUS["$name"]="error"
      DB_ERRCODE["$name"]="datallowconn_false"
      DB_ERRMSG["$name"]="datallowconn=false; cannot dump - parent decision required"
      OVERALL_FAILED=1
      continue
    fi
    # Plain (non-coproc) read; the snapshot coproc only exists later.
    if ! out="$(pg_query_lines "$name" 'SELECT 1')" || [[ "$out" != "1" ]]; then
      DB_STATUS["$name"]="error"
      DB_ERRCODE["$name"]="connect_failed"
      DB_ERRMSG["$name"]="could not connect/read (SELECT 1 failed)"
      OVERALL_FAILED=1
    fi
  done
}

# ---------------------------------------------------------------------------
# Capacity: fail closed unless the destination root has headroom for the full
# in-scope inventory (compressed dumps are smaller; 1.15x + 512MiB slack).
# ---------------------------------------------------------------------------
check_capacity() {
  local avail need probe sum=0 name
  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] && sum=$((sum + DB_SIZE_BYTES[$name]))
  done
  need=$(( sum * CAPACITY_FACTOR_NUM / 100 + CAPACITY_SLACK_BYTES ))
  [[ $MIN_FREE_BYTES_OVERRIDE -gt 0 ]] && need=$MIN_FREE_BYTES_OVERRIDE
  probe="$TARGET_ROOT"
  [[ -d "$probe" ]] || probe="$(dirname "$TARGET_ROOT")"
  avail="$("$DF_BIN" -B1 --output=avail "$probe" 2>&1 | awk 'NR==2 {print $1}')"
  [[ -n "$avail" ]] || die "could not determine free space at $probe (fail closed)"
  CAPACITY_AVAILABLE_BYTES="$avail"
  CAPACITY_REQUIRED_BYTES="$need"
  [[ "$avail" -ge "$need" ]] || die "insufficient capacity at ${TARGET_ROOT}: need ${need} bytes, have ${avail} (fail closed)"
}

check_target_root() {
  # Canonicalize BEFORE any guard: a raw glob can be defeated by a trivial
  # spelling - /mnt/c//Users, /mnt/c/./Users and /mnt/c/../c/Users all mean a
  # Windows user profile but none of them match the literal "/mnt/c/Users/*"
  # pattern. realpath -m resolves //, /./, /../ and symlinks without requiring
  # the path to exist (so the guard still applies on a first-ever run), and
  # fails closed if it cannot resolve.
  local canonical
  canonical="$(realpath -m -- "$TARGET_ROOT" 2>/dev/null)" \
    || die "could not canonicalize target root: $TARGET_ROOT (fail closed)"
  [[ -n "$canonical" ]] || die "canonical target root is empty: $TARGET_ROOT (fail closed)"
  TARGET_ROOT="$canonical"

  case "$TARGET_ROOT" in
    /mnt/c/Users|/mnt/c/Users/*) die "target root must not be under /mnt/c/Users (no user-folder guessing)" ;;
  esac
  if [[ "$TARGET_ROOT" != /mnt/c/* ]]; then
    [[ $ALLOW_OFF_MNT_C -eq 1 ]] || die "target root must be directly under /mnt/c (got ${TARGET_ROOT}); use --allow-off-mnt-c only for tests"
  fi
  # Everything above is now evaluated on the canonical spelling, so //, /./,
  # /../ and symlinked spellings can no longer bypass any of these guards.
  [[ ! -e "$TARGET_ROOT" || -d "$TARGET_ROOT" ]] || die "target root exists but is not a directory: $TARGET_ROOT"
  if [[ -L "$TARGET_ROOT" ]]; then die "target root must not be a symlink"; fi
}

# ---------------------------------------------------------------------------
# Per-DB snapshot session: one psql coproc, REPEATABLE READ, exported
# snapshot shared with pg_dump. Counts + vector metadata come from the same
# snapshot as the dump. Sentinel protocol: each batch ends with
# SELECT '<tag>-EOS' and the reader consumes until that exact line.
# ---------------------------------------------------------------------------
CSP_PID=""
CSP_OUT=""
CSP_IN=""

session_open() { # $1=db
  local errf="$RUN_DIR/meta/$1.session.stderr"
  if ! coproc CSP { "$DOCKER_BIN" exec -i "$PG_CONTAINER" psql -X -qAt -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$1" 2>"$errf"; } \
      || [[ -z "${CSP_PID:-}" ]]; then
    CSP_PID=""
    return 1
  fi
  # Duplicate Bash's close-on-exec coprocess descriptors for subshell readers.
  exec {CSP_OUT}<&"${CSP[0]}"
  exec {CSP_IN}>&"${CSP[1]}"
}

session_send() {
  local sql="$1"
  [[ "$sql" == \\* || "$sql" == *';' ]] || sql+=';'
  printf '%s\n' "$sql" >&"${CSP_IN}" 2>/dev/null || return 1
}

session_read_until_var() { # $1=tag $2=varname
  local tag="$1" varname="$2" line accum="" saw_eos=0 read_timeout="$COUNT_TIMEOUT"
  case "$tag" in setup|begin|snap) read_timeout=8 ;; esac
  while IFS= read -r -t "$read_timeout" line <&"${CSP_OUT}"; do
    if [[ "$line" == "${tag}-EOS" ]]; then
      saw_eos=1
      break
    fi
    if [[ -n "$line" ]]; then
      if [[ -z "$accum" ]]; then
        accum="$line"
      else
        accum+=$'\n'"$line"
      fi
    fi
  done
  printf -v "$varname" '%s' "$accum"
  [[ $saw_eos -eq 1 ]]
}

session_read_until() { # $1=tag  -> echoes lines before the sentinel
  local out=""
  if session_read_until_var "$1" out; then
    [[ -n "$out" ]] && printf '%s\n' "$out"
    return 0
  fi
  return 1
}

session_close() {
  [[ -n "$CSP_PID" ]] || return 0
  session_send 'COMMIT' >/dev/null 2>&1 || true
  session_send '\q' >/dev/null 2>&1 || true
  { exec {CSP_IN}>&-; } 2>/dev/null || true
  wait "$CSP_PID" 2>/dev/null || true
  CSP_PID=""
}

session_die() { # unrecoverable session failure
  [[ -n "${CSP_PID:-}" ]] && { kill "$CSP_PID" 2>/dev/null || true; wait "$CSP_PID" 2>/dev/null || true; }
  CSP_PID=""
}

sql_quote_ident() { printf '%s' "$1" | sed 's/"/""/g'; }

capture_one_db() { # $1=db
  local db="$1" tables_tsv counts_tsv vec_tsv idx_tsv ext_tsv snap t
  local meta_dir="$RUN_DIR/meta/$db"
  mkdir -p "$meta_dir"
  DB_STATUS["$db"]="running"

  local counts_sql=""
  if [[ "$COUNT_MODE" == snapshot ]]; then
    if ! session_open "$db"; then
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="session_open_failed"
      DB_ERRMSG["$db"]="could not open snapshot psql session"; OVERALL_FAILED=1; return 1
    fi
    if ! { session_send "SET statement_timeout = '${COUNT_TIMEOUT}s';" \
        && session_send "SET idle_in_transaction_session_timeout = '0';" \
        && session_send "SELECT 'setup-EOS'"; }; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="session_send_failed"
      DB_ERRMSG["$db"]="snapshot session died during setup"; OVERALL_FAILED=1; return 1
    fi
    local dummy_eos=""
    if ! session_read_until_var setup dummy_eos; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="session_setup_failed"
      DB_ERRMSG["$db"]="snapshot session setup timed out or died"; OVERALL_FAILED=1; return 1
    fi
    if ! session_send "BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT 'begin-EOS';"; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="begin_failed"
      DB_ERRMSG["$db"]="could not begin repeatable read"; OVERALL_FAILED=1; return 1
    fi
    if ! session_read_until_var begin dummy_eos; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="begin_failed"
      DB_ERRMSG["$db"]="snapshot session begin timed out or died"; OVERALL_FAILED=1; return 1
    fi
    session_send "SELECT pg_export_snapshot(); SELECT 'snap-EOS'" || {
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="export_snapshot_failed"
      DB_ERRMSG["$db"]="snapshot session died requesting pg_export_snapshot"; OVERALL_FAILED=1; return 1
    }
    snap=""
    if ! session_read_until_var snap snap || [[ -z "$snap" ]]; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="export_snapshot_failed"
      DB_ERRMSG["$db"]="pg_export_snapshot returned empty (session dead or timeout)"; OVERALL_FAILED=1; return 1
    fi
    DB_SNAPSHOT_ID["$db"]="$snap"
  fi

  # Table list inside the session transaction (snapshot mode) or standalone
  # read-only query (quiesced mode, counts pre-dump per attestation).
  local table_list_sql="SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r','p') ORDER BY 1"
  if [[ "$COUNT_MODE" == snapshot ]]; then
    if ! session_send "${table_list_sql}; SELECT 'tables-EOS';"; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="tables_failed"; DB_ERRMSG["$db"]="session died listing tables"; OVERALL_FAILED=1; return 1
    fi
    if ! session_read_until_var tables tables_tsv; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="tables_failed"; DB_ERRMSG["$db"]="snapshot session died or missing tables-EOS sentinel"; OVERALL_FAILED=1; return 1
    fi
  else
    if ! tables_tsv="$(pg_query_lines "$db" "$table_list_sql")"; then
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="tables_failed"; DB_ERRMSG["$db"]="pg_query_lines failed listing tables"; OVERALL_FAILED=1; return 1
    fi
  fi
  [[ -n "$tables_tsv" ]] || tables_tsv=""

  # Secret guard: refuse to capture databases containing dataset_database without explicit opt-in.
  if [[ $ALLOW_DATASET_DATABASE -eq 0 ]] && grep -qxF 'dataset_database' <<<"$tables_tsv"; then
    session_close 2>/dev/null || session_die
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="secret_table_present"
    DB_ERRMSG["$db"]="public.dataset_database present; refusing to capture without --allow-dataset-database"
    OVERALL_FAILED=1; return 1
  fi

  # Exact per-table counts within the same snapshot/attested window.
  counts_sql=""
  while IFS= read -r t; do
    [[ -n "$t" ]] || continue
    counts_sql+="SELECT 'C|${t}'||'|'||(count(*))::text FROM public.\"$(sql_quote_ident "$t")\";"
  done <<<"$tables_tsv"
  if [[ "$COUNT_MODE" == snapshot ]]; then
    if ! session_send "${counts_sql} SELECT 'counts-EOS';"; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="counts_failed"; DB_ERRMSG["$db"]="session died during counts"; OVERALL_FAILED=1; return 1
    fi
    if ! session_read_until_var counts counts_tsv; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="counts_failed"; DB_ERRMSG["$db"]="snapshot session died or missing counts-EOS sentinel"; OVERALL_FAILED=1; return 1
    fi
  else
    if [[ -n "$counts_sql" ]]; then
      if ! counts_tsv="$(pg_query_lines "$db" "${counts_sql%;}")"; then
        DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="counts_failed"; DB_ERRMSG["$db"]="pg_query_lines failed reading counts"; OVERALL_FAILED=1; return 1
      fi
    else
      counts_tsv=""
    fi
  fi
  [[ -n "$counts_tsv" ]] || counts_tsv=""

  # Verify exact count coverage equals table list (fail closed on missing/empty counts).
  local -A seen_counts=()
  local c_prefix c_t c_n
  while IFS='|' read -r c_prefix c_t c_n; do
    if [[ "$c_prefix" == "C" && -n "$c_t" && "$c_n" =~ ^[0-9]+$ ]]; then
      seen_counts["$c_t"]="$c_n"
    fi
  done <<<"$counts_tsv"

  local tbl_count=0 missing_counts=0
  if [[ -n "$tables_tsv" ]]; then
    while IFS= read -r t; do
      [[ -n "$t" ]] || continue
      tbl_count=$((tbl_count + 1))
      if [[ ! -v seen_counts["$t"] ]]; then
        missing_counts=$((missing_counts + 1))
      fi
    done <<<"$tables_tsv"
  fi

  if [[ $tbl_count -ne ${#seen_counts[@]} || $missing_counts -ne 0 ]]; then
    session_close 2>/dev/null || session_die
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="counts_coverage_mismatch"
    DB_ERRMSG["$db"]="count coverage (${#seen_counts[@]}) does not equal table list (${tbl_count}); missing=${missing_counts}"
    OVERALL_FAILED=1; return 1
  fi

  local vec_sql="SELECT c.relname||'|'||a.attname||'|'||a.atttypmod FROM pg_attribute a JOIN pg_class c ON a.attrelid = c.oid JOIN pg_namespace n ON c.relnamespace = n.oid JOIN pg_type t ON a.atttypid = t.oid WHERE n.nspname = 'public' AND t.typname = 'vector' AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1"
  local idx_sql="SELECT tablename||'|'||indexname||'|'||indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1"
  local ext_sql="SELECT extname||'|'||extversion FROM pg_extension ORDER BY 1"
  if [[ "$COUNT_MODE" == snapshot ]]; then
    session_send "${vec_sql}; SELECT 'vec-EOS';" || { session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="vector_meta_failed"; DB_ERRMSG["$db"]="session died reading vector metadata"; OVERALL_FAILED=1; return 1; }
    if ! session_read_until_var vec vec_tsv; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="vector_meta_failed"; DB_ERRMSG["$db"]="snapshot session died or missing vector metadata sentinel"; OVERALL_FAILED=1; return 1; fi
    session_send "${idx_sql}; SELECT 'idx-EOS';" || { session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="index_meta_failed"; DB_ERRMSG["$db"]="session died reading index metadata"; OVERALL_FAILED=1; return 1; }
    if ! session_read_until_var idx idx_tsv; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="index_meta_failed"; DB_ERRMSG["$db"]="snapshot session died or missing index metadata sentinel"; OVERALL_FAILED=1; return 1; fi
    session_send "${ext_sql}; SELECT 'ext-EOS';" || { session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="ext_meta_failed"; DB_ERRMSG["$db"]="session died reading extensions"; OVERALL_FAILED=1; return 1; }
    if ! session_read_until_var ext ext_tsv; then
      session_die; DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="ext_meta_failed"; DB_ERRMSG["$db"]="snapshot session died or missing extensions sentinel"; OVERALL_FAILED=1; return 1; fi
  else
    if ! vec_tsv="$(pg_query_lines "$db" "$vec_sql")"; then
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="vector_meta_failed"; DB_ERRMSG["$db"]="pg_query_lines failed reading vector metadata"; OVERALL_FAILED=1; return 1
    fi
    if ! idx_tsv="$(pg_query_lines "$db" "$idx_sql")"; then
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="index_meta_failed"; DB_ERRMSG["$db"]="pg_query_lines failed reading index metadata"; OVERALL_FAILED=1; return 1
    fi
    if ! ext_tsv="$(pg_query_lines "$db" "$ext_sql")"; then
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="ext_meta_failed"; DB_ERRMSG["$db"]="pg_query_lines failed reading extensions"; OVERALL_FAILED=1; return 1
    fi
  fi

  DB_TABLES_TSV["$db"]="$tables_tsv"
  DB_COUNTS_TSV["$db"]="$counts_tsv"
  DB_VECTOR_TSV["$db"]="$vec_tsv"
  DB_INDEXES_TSV["$db"]="$idx_tsv"
  DB_EXTS_TSV["$db"]="$ext_tsv"

  printf '%s\n' "$tables_tsv" >"$meta_dir/tables.txt"
  printf '%s\n' "$counts_tsv" >"$meta_dir/counts.tsv"
  printf '%s\n' "$vec_tsv" >"$meta_dir/vector_columns.tsv"
  printf '%s\n' "$idx_tsv" >"$meta_dir/indexes.tsv"
  printf '%s\n' "$ext_tsv" >"$meta_dir/extensions.tsv"

  local dump_args=(-U "$PG_USER" -d "$db" -Fc --no-owner --no-acl --exclude-table-data=public.dataset_database)
  if [[ "$COUNT_MODE" == snapshot ]]; then
    dump_args+=(--snapshot="$snap")
  fi

  local part="$RUN_DIR/${db}.dump.part"
  local part_meta="$RUN_DIR/${db}.dump.part.meta.json"
  local dump_stdout="$RUN_DIR/${db}.dump.helper.stdout"
  local helper_stderr="$meta_dir/bounded_io.stderr"
  local dump_stderr="$meta_dir/pg_dump.stderr"

  # Never overwrite or unlink evidence from an earlier capture.
  local existing
  for existing in "$part" "$part_meta" "$dump_stdout" "$helper_stderr" "$RUN_DIR/${db}.dump" "$RUN_DIR/${db}.dump.meta.json" "$RUN_DIR/${db}.dump.sha256"; do
    if [[ -e "$existing" || -L "$existing" ]]; then
      [[ "$COUNT_MODE" != snapshot ]] || session_close || session_die
      DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="capture_path_exists"
      DB_ERRMSG["$db"]="capture artifact already exists; preserving evidence"
      OVERALL_FAILED=1; return 1
    fi
  done

  local dump_pipe_rc=0
  local writer_pipe_rc=0
  local pipe_failed=0

  # Run pipeline: pg_dump streamed into bounded IO helper
  # Note: Capture explicit PIPESTATUS inside compound command before any other command resets PIPESTATUS
  set +e
  timeout "$DUMP_TIMEOUT" "$DOCKER_BIN" exec -i "$PG_CONTAINER" pg_dump "${dump_args[@]}" 2>"$dump_stderr" | \
    python3 "$BOUNDED_IO_BIN" write --output "$part" >"$dump_stdout" 2>"$helper_stderr"
  local -a pipe_statuses=("${PIPESTATUS[@]}")
  set -e
  dump_pipe_rc=${pipe_statuses[0]:-1}
  writer_pipe_rc=${pipe_statuses[1]:-1}

  # Clean up snapshot session on all branches now that dump producer has finished reading snapshot
  if [[ "$COUNT_MODE" == snapshot ]]; then
    session_close || session_die
  fi

  if [[ $dump_pipe_rc -ne 0 ]]; then
    pipe_failed=1
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="pg_dump_failed"
    DB_ERRMSG["$db"]="pg_dump exited nonzero ($dump_pipe_rc) (see meta/${db}/pg_dump.stderr)"
  elif [[ $writer_pipe_rc -ne 0 ]]; then
    pipe_failed=1
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="bounded_writer_failed"
    DB_ERRMSG["$db"]="bounded IO helper exited nonzero ($writer_pipe_rc) (see meta/${db}/bounded_io.stderr)"
  fi

  if [[ $pipe_failed -ne 0 ]]; then
    OVERALL_FAILED=1; return 1
  fi

  # Validate helper JSON: status ok, path expected, size int > 0, sha 64 hex
  local helper_val_err=""
  helper_val_err="$(python3 - "$dump_stdout" "$part" "$part_meta" <<'PY'
import json, sys, re, os
stdout_path, expected_part, meta_out = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(stdout_path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    data = json.loads(raw)
except Exception as exc:
    print(f"invalid_helper_json: {exc}")
    sys.exit(1)

if not isinstance(data, dict):
    print("helper_json_not_object")
    sys.exit(1)
if data.get("status") != "ok":
    print(f"helper_status_not_ok: {data.get('status')}")
    sys.exit(1)

out_path = data.get("path")
if not out_path or os.path.abspath(str(out_path)) != os.path.abspath(expected_part):
    print(f"helper_path_mismatch: {out_path} != {expected_part}")
    sys.exit(1)

bytes_written = data.get("bytes_written")
if type(bytes_written) is not int or isinstance(bytes_written, bool) or bytes_written <= 0:
    print(f"helper_bytes_invalid: {bytes_written}")
    sys.exit(1)

try:
    actual_part_size = os.path.getsize(expected_part)
except Exception as exc:
    print(f"helper_part_stat_failed: {exc}")
    sys.exit(1)

if bytes_written != actual_part_size:
    print(f"helper_bytes_mismatch: {bytes_written} != {actual_part_size}")
    sys.exit(1)

sha = data.get("sha256")
if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
    print(f"helper_sha_invalid: {sha}")
    sys.exit(1)

# Write metadata json file failclosed
try:
    with open(meta_out, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
except Exception as exc:
    print(f"meta_write_failed: {exc}")
    sys.exit(1)
PY
)" || {
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="bounded_metadata_invalid"
    DB_ERRMSG["$db"]="bounded IO helper metadata invalid or failed to write: ${helper_val_err:-unknown}"
    OVERALL_FAILED=1; return 1
  }

  # Inspect PGDMP header via bounded helper import _read_chunk_bounded / os.pread without head/sha256sum
  local header_val_err=""
  header_val_err="$(python3 - "$BOUNDED_IO_BIN" "$part" <<'PY'
import importlib.util, os, sys
helper_path, part_file = sys.argv[1], sys.argv[2]
try:
    spec = importlib.util.spec_from_file_location("cognee_bounded_io", helper_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fd = os.open(part_file, os.O_RDONLY)
    try:
        if hasattr(mod, "_read_chunk_bounded") and hasattr(mod, "DEFAULT_MAX_RETRIES"):
            buf = mod._read_chunk_bounded(
                fd, 5, 0,
                mod.DEFAULT_MAX_RETRIES,
                mod.DEFAULT_INITIAL_BACKOFF,
                mod.DEFAULT_BACKOFF_FACTOR,
                mod.DEFAULT_MAX_BACKOFF,
                mod.DEFAULT_RETRY_DEADLINE
            )
        else:
            buf = os.pread(fd, 5, 0)
    finally:
        os.close(fd)
    if buf != b"PGDMP":
        print(f"header_mismatch: {buf!r}")
        sys.exit(1)
except Exception as exc:
    print(f"header_check_error: {exc}")
    sys.exit(1)
PY
)" || {
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="dump_magic_invalid"
    DB_ERRMSG["$db"]="dump does not start with PGDMP magic: ${header_val_err:-unknown}"
    OVERALL_FAILED=1; return 1
  }

  # Parse validated values from helper stdout JSON (tab-separated via guarded command substitution)
  local parsed_meta=""
  parsed_meta="$(python3 - "$dump_stdout" <<'PY'
import json, sys
with open(sys.argv[1], "r", encoding="utf-8") as f:
    d = json.load(f)
print(f"{d['bytes_written']}\t{d['sha256']}")
PY
)" || {
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="metadata_parse_failed"
    DB_ERRMSG["$db"]="failed to parse validated values from helper stdout"
    OVERALL_FAILED=1; return 1
  }

  local captured_bytes=""
  local captured_sha=""
  IFS=$'\t' read -r captured_bytes captured_sha <<< "$parsed_meta" || {
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="metadata_read_failed"
    DB_ERRMSG["$db"]="failed to read parsed metadata fields"
    OVERALL_FAILED=1; return 1
  }

  if [[ -z "$captured_bytes" || -z "$captured_sha" ]]; then
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="metadata_empty_fields"
    DB_ERRMSG["$db"]="parsed metadata fields empty: bytes='$captured_bytes' sha='$captured_sha'"
    OVERALL_FAILED=1; return 1
  fi

  local final="$RUN_DIR/${db}.dump"
  local final_sha_file="$RUN_DIR/${db}.dump.sha256"
  local final_meta="$RUN_DIR/${db}.dump.meta.json"

  if ! mv -f "$part" "$final"; then
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="artifact_promotion_failed"
    DB_ERRMSG["$db"]="failed to promote part file to $final"
    OVERALL_FAILED=1; return 1
  fi

  if ! mv -f "$part_meta" "$final_meta"; then
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="meta_promotion_failed"
    DB_ERRMSG["$db"]="failed to promote part meta file to $final_meta"
    OVERALL_FAILED=1; return 1
  fi

  if ! printf '%s  %s.dump\n' "$captured_sha" "$db" >"$final_sha_file"; then
    DB_STATUS["$db"]="error"; DB_ERRCODE["$db"]="checksum_write_failed"
    DB_ERRMSG["$db"]="failed to write checksum file $final_sha_file"
    OVERALL_FAILED=1; return 1
  fi

  rm -f "$dump_stdout"

  DB_DUMP_BYTES["$db"]="$captured_bytes"
  DB_DUMP_SHA["$db"]="$captured_sha"
  DB_STATUS["$db"]="ok"
  log "captured ${db}: bytes=${DB_DUMP_BYTES[$db]} snapshot=${snap:-quiesced}"
  return 0
}

# ---------------------------------------------------------------------------
# Manifest + receipt assembly (python3, deterministic key order).
# ---------------------------------------------------------------------------
write_manifest() {
  MODE_VAL="$MODE" TOOLV="$TOOL_VERSION" SCHEMAV="$MANIFEST_SCHEMA_VERSION" \
  RUNIDV="$RUN_ID" PGCONT="$PG_CONTAINER" PGUSERV="$PG_USER" PGVERV="$PG_SERVER_VERSION" \
  IMGCFG="$PROD_IMAGE_CONFIG" IMGID="$PROD_IMAGE_ID" IMGDIG="$PROD_REPO_DIGESTS" \
  TROOT="$TARGET_ROOT" RDIR="$RUN_DIR" CMODE="$COUNT_MODE" QATT="$QUIESCE_ATTESTATION" \
  CAPHAVE="$CAPACITY_AVAILABLE_BYTES" CAPNEED="$CAPACITY_REQUIRED_BYTES" \
  EXPECT="$EXPECT_IN_SCOPE" DUMPT="$DUMP_TIMEOUT" COUNTT="$COUNT_TIMEOUT" \
  ALLOWDD="$ALLOW_DATASET_DATABASE" python3 - "$RUN_DIR" <<'PY'
import json, os, sys
from pathlib import Path

run_dir = Path(sys.argv[1])
e = os.environ
manifest = {
    "manifest_schema_version": int(e["SCHEMAV"]),
    "tool": "cognee_vector_supplemental_backup.sh",
    "tool_version": e["TOOLV"],
    "run_id": e["RUNIDV"],
    "created_utc": e["RUNIDV"].split("-run-")[0].replace("capture-", ""),
    "mode": e["MODE_VAL"],
    "count_mode": e["CMODE"],
    "quiesce_attestation": e["QATT"] or None,
    "source": {
        "container": e["PGCONT"],
        "pg_user": e["PGUSERV"],
        "pg_server_version": e["PGVERV"],
        "image_config": e["IMGCFG"],
        "image_id": e["IMGID"],
        "image_repo_digests": json.loads(e["IMGDIG"]),
    },
    "target_root": e["TROOT"],
    "run_dir": e["RDIR"],
    "bounds": {
        "dump_timeout_s": int(e["DUMPT"]),
        "count_timeout_s": int(e["COUNTT"]),
        "capacity_available_bytes": int(e["CAPHAVE"]),
        "capacity_required_bytes": int(e["CAPNEED"]),
        "expected_in_scope": int(e["EXPECT"]),
    },
    "dataset_database_data_excluded": True,
    "excluded_table_data": ["public.dataset_database"],
    "excluded_by_design": [x for x in []],
    "databases": [],
}
meta_root = run_dir / "meta"
for dbdir in sorted(meta_root.iterdir()):
    if not dbdir.is_dir():
        continue
    name = dbdir.name
    def rd(fn, default=""):
        p = dbdir / fn
        return p.read_text() if p.exists() else default
    status = rd("status.txt", "unknown").strip() or "unknown"
    tbl_lines = [l for l in rd("tables.txt").splitlines() if l]
    has_dd = "dataset_database" in tbl_lines or "public.dataset_database" in tbl_lines
    entry = {
        "name": name,
        "classification": "in_scope",
        "status": status,
        "size_bytes_at_inventory": int(rd("size_bytes.txt", "0").strip() or 0),
        "snapshot_id": (rd("snapshot_id.txt").strip() or None) or None,
        "dump_file": f"{name}.dump" if status == "ok" else None,
        "dump_bytes": int(rd("dump_bytes.txt", "0").strip() or 0) or None,
        "dump_sha256": (rd("dump_sha256.txt").strip() or None) or None,
        "tables": tbl_lines,
        "table_counts": {},
        "excluded_table_data": ["public.dataset_database"] if has_dd else [],
        "vector_columns": [l for l in rd("vector_columns.tsv").splitlines() if l],
        "indexes": [l for l in rd("indexes.tsv").splitlines() if l],
        "extensions": [l for l in rd("extensions.tsv").splitlines() if l],
        "error": None,
    }
    for line in rd("counts.tsv").splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] == "C":
            entry["table_counts"][parts[1]] = int(parts[2])
    if has_dd:
        cnt = entry["table_counts"].get("dataset_database", 0)
        entry["coverage_loss"] = f"public.dataset_database row data excluded ({cnt} secret rows omitted; covered in sanitized main ledger mapping)"
    err = rd("error.tsv").strip()
    if err:
        code, msg = (err.split("|", 1) + [""])[:2]
        entry["error"] = {"code": code, "message": msg}
    manifest["databases"].append(entry)

manifest["coverage_loss"] = [
    d["coverage_loss"] for d in manifest["databases"] if d.get("coverage_loss")
]

excl_path = run_dir / "meta" / "excluded_by_design.tsv"
if excl_path.exists():
    manifest["excluded_by_design"] = [
        {"name": l.split("|", 1)[0], "reason": l.split("|", 1)[1]}
        for l in excl_path.read_text().splitlines() if "|" in l
    ]
tmpl_path = run_dir / "meta" / "templates.txt"
if tmpl_path.exists():
    manifest["templates_seen"] = [l for l in tmpl_path.read_text().splitlines() if l]

(run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
PY
  "$SHA256SUM_BIN" "$RUN_DIR/manifest.json" | awk '{print $1}' >"$RUN_DIR/manifest.sha256"
}

write_receipt() { # $1=exit code (0 ok)
  local rc="${1:-0}"
  [[ -n "$RUN_DIR" ]] || return 0
  local ok=0 err=0 name
  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] || continue
    if [[ "${DB_STATUS[$name]}" == ok ]]; then ok=$((ok+1));
    else err=$((err+1)); fi
  done
  RUNRC="$rc" OKCOUNT="$ok" ERRCount="$err" python3 - "$RUN_DIR" <<'PY'
import json, os, sys
from pathlib import Path
run_dir = Path(sys.argv[1]); e = os.environ
receipt = {
    "receipt_schema_version": 1,
    "tool": "cognee_vector_supplemental_backup.sh",
    "run_dir": str(run_dir),
    "status": "verified_supplemental_capture" if e["RUNRC"] == "0" and e["ERRCount"] == "0" else "failed_supplemental_capture",
    "exit_code": int(e["RUNRC"]),
    "databases_ok": int(e["OKCOUNT"]),
    "databases_error": int(e["ERRCount"]),
    "manifest_sha256": (run_dir / "manifest.sha256").read_text().strip() if (run_dir / "manifest.sha256").exists() else None,
}
(run_dir / "run-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
PY
  RECEIPT_WRITTEN=1
  cat "$RUN_DIR/run-receipt.json"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
main() {
  verify_source_identity
  read_inventory
  apply_include_list
  check_scope
  check_connectable
  check_target_root

  log "inventory: ${#INVENTORY_ORDER[@]} non-template-eligible databases; in-scope=$(count_in_scope) expected=$EXPECT_IN_SCOPE"
  for name in "${INVENTORY_ORDER[@]}"; do
    log "  ${name}: class=${DB_CLASS[$name]:-?} size=${DB_SIZE_BYTES[$name]} status=${DB_STATUS[$name]:-pending}${DB_ERRMSG[$name]:+ error=${DB_ERRCODE[$name]}}"
  done

  if [[ "$MODE" == dry-run ]]; then
    log "DRY-RUN: no files written. Plan:"
    log "  count-mode=$COUNT_MODE target-root=$TARGET_ROOT"
    log "  would dump $(count_in_scope) in-scope databases (streamed direct to target, no WSL staging)"
    if [[ $OVERALL_FAILED -ne 0 ]]; then
      log "DRY-RUN: fail-closed errors present (see above); --apply would refuse or record errors"
    fi
    [[ $OVERALL_FAILED -eq 0 ]] || exit 1
    exit 0
  fi

  check_capacity

  RUN_ID="capture-$(date -u +%Y%m%dT%H%M%SZ)-run-$$"
  RUN_DIR="${TARGET_ROOT%/}/${RUN_ID}"
  mkdir -p "$RUN_DIR/meta"

  exec 9>"${TARGET_ROOT%/}/.vector-supplemental.lock"
  LOCK_FD=9
  "$FLOCK_BIN" -n 9 || die "another vector supplemental capture holds the target lock (fail closed)"

  # Persist classification bookkeeping for the manifest assembler.
  printf '%s\n' "${EXCLUDED_BY_DESIGN[@]:-}" >"$RUN_DIR/meta/excluded_by_design.tsv"
  printf '%s\n' "${TEMPLATE_SEEN[@]:-}" >"$RUN_DIR/meta/templates.txt"
  local name
  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] || continue
    mkdir -p "$RUN_DIR/meta/$name"
    printf '%s\n' "${DB_SIZE_BYTES[$name]}" >"$RUN_DIR/meta/$name/size_bytes.txt"
    printf '%s\n' "${DB_STATUS[$name]}" >"$RUN_DIR/meta/$name/status.txt"
    [[ -n "${DB_SNAPSHOT_ID[$name]:-}" ]] && printf '%s\n' "${DB_SNAPSHOT_ID[$name]}" >"$RUN_DIR/meta/$name/snapshot_id.txt"
    if [[ "${DB_STATUS[$name]}" == error ]]; then
      printf '%s|%s\n' "${DB_ERRCODE[$name]}" "${DB_ERRMSG[$name]}" >"$RUN_DIR/meta/$name/error.tsv"
    fi
  done

  for name in "${INVENTORY_ORDER[@]}"; do
    [[ "${DB_CLASS[$name]:-}" == in_scope ]] || continue
    if [[ "${DB_STATUS[$name]}" == error ]]; then
      log "skipping dump for ${name}: already classified error (${DB_ERRCODE[$name]})"
      continue
    fi
    if ! capture_one_db "$name"; then
      log "capture failed: ${name} (${DB_ERRCODE[$name]}: ${DB_ERRMSG[$name]})"
      case "${DB_ERRCODE[$name]}" in
        session_*|begin_failed|export_snapshot_failed)
          log "global snapshot protocol failure; aborting remaining database captures"
          break ;;
      esac
    fi
    # Refresh status bookkeeping after each DB.
    printf '%s\n' "${DB_STATUS[$name]}" >"$RUN_DIR/meta/$name/status.txt"
    [[ -n "${DB_SNAPSHOT_ID[$name]:-}" ]] && printf '%s\n' "${DB_SNAPSHOT_ID[$name]}" >"$RUN_DIR/meta/$name/snapshot_id.txt"
    printf '%s\n' "${DB_DUMP_BYTES[$name]:-0}" >"$RUN_DIR/meta/$name/dump_bytes.txt"
    [[ -n "${DB_DUMP_SHA[$name]:-}" ]] && printf '%s\n' "${DB_DUMP_SHA[$name]}" >"$RUN_DIR/meta/$name/dump_sha256.txt"
    if [[ "${DB_STATUS[$name]}" == error ]]; then
      printf '%s|%s\n' "${DB_ERRCODE[$name]}" "${DB_ERRMSG[$name]}" >"$RUN_DIR/meta/$name/error.tsv"
    fi
  done

  write_manifest
  local final_rc=0
  [[ $OVERALL_FAILED -eq 0 ]] || final_rc=1
  write_receipt "$final_rc"
  if [[ $final_rc -eq 0 ]]; then
    log "SUCCESS manifest=${RUN_DIR}/manifest.json receipt=${RUN_DIR}/run-receipt.json"
  else
    log "FAILED capture (errors recorded; artifacts kept for forensics) receipt=${RUN_DIR}/run-receipt.json"
  fi
  exit "$final_rc"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
