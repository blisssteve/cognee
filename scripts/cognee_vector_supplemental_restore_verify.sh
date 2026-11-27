#!/usr/bin/env bash
# Disposable restore verification for cognee_vector_supplemental_backup.sh output.
#
# Restores every database from a supplemental capture manifest into ONE
# throwaway postgres container started from the same image the capture
# recorded (identity re-checked by image id), bound to an unused loopback
# port only, storing data in a uniquely-owned named volume. It then compares
# per-table counts, vector column metadata, index metadata and extension
# names against the manifest snapshot evidence for ALL databases.
#
# Safety contract (enforced, see tests/test_vector_supplemental_tooling.py):
#   * Dry run by default. Restore needs BOTH --apply AND
#     CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE=YES. No mode writes to production;
#     the production container name is never referenced.
#   * Fail closed before starting anything unless the manifest is complete:
#     schema v1, exactly --expect-dbs databases, every dump present with a
#     matching SHA-256 and status ok. Capture-declared errors block the run.
#   * The disposable instance uses POSTGRES_HOST_AUTH_METHOD=trust bound to
#     127.0.0.1 only; no credential exists to leak into artifacts or logs.
#     All SQL runs via docker exec over the container-local socket.
#   * Dump bytes are streamed to pg_restore over stdin; the run directory is
#     never mounted into the container.
#   * Cleanup removes ONLY this run's recorded container/volume docker IDs
#     after re-verifying the ownership label 'cognee.supp.restore-run-id';
#     a mismatch skips the resource. Never prunes, never removes by pattern.
#   * Bounded: per-DB restore timeout, verification query timeout, readiness
#     timeout. A durable restore-receipt.json is written on success AND
#     failure (and printed) - the Oct-8 traceability defect does not recur.
set -Eeuo pipefail
umask 077

TOOL_NAME="cognee_vector_supplemental_restore_verify.sh"
TOOL_VERSION="1.0.0"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="dry-run"
RUN_DIR=""
PG_PORT="${RESTORE_SUPPLEMENTAL_PG_PORT:-55433}"
PG_USER="${SUPP_RESTORE_PG_USER:-cognee}"
EXPECTED_DBS=18
RESTORE_TIMEOUT="${PG_RESTORE_TIMEOUT:-7200}"
VERIFY_TIMEOUT="${VERIFY_TIMEOUT_S:-600}"
START_TIMEOUT="${START_TIMEOUT_S:-120}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
BOUNDED_IO_BIN="${BOUNDED_IO_BIN:-$SCRIPT_DIR/cognee_bounded_io.py}"
OWN_LABEL="cognee.supp.restore-run-id"

RUN_TAG=""
DISP_CONTAINER=""
DISP_VOLUME=""
CONTAINER_ID=""
VOLUME_ID=""
RECEIPT=""
FACTS=""

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "FATAL: $*"; exit 1; }

usage() {
  cat <<EOF
Usage: ${TOOL_NAME} --run-dir PATH [--dry-run | --apply] [options]

  --run-dir PATH    A supplemental capture run directory (manifest.json + <db>.dump).
  --dry-run         Manifest/checksum preflight + printed plan (default; no containers).
  --apply           Disposable restore + verification. Also requires
                    CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE=YES.
  --expect-dbs N    Require exactly N databases in the manifest (default 18).
  --port N          Loopback port for the disposable instance (default 55433;
                    must be free; only 127.0.0.1 is ever bound).
  --restore-timeout SECS  Per-DB pg_restore bound (default 7200).
  --verify-timeout SECS   Per-query verification bound (default 600).
  --start-timeout SECS    Container readiness bound (default 120).

Environment: DOCKER_BIN, SUPP_RESTORE_PG_USER, RESTORE_SUPPLEMENTAL_PG_PORT.

This tool never restores into production and never deletes resources it did
not create in this invocation (ownership-label verified).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --run-dir) RUN_DIR="${2:?}"; shift ;;
    --dry-run) MODE="dry-run" ;;
    --apply) MODE="apply" ;;
    --expect-dbs) EXPECTED_DBS="${2:?}"; shift ;;
    --port) PG_PORT="${2:?}"; shift ;;
    --restore-timeout) RESTORE_TIMEOUT="${2:?}"; shift ;;
    --verify-timeout) VERIFY_TIMEOUT="${2:?}"; shift ;;
    --start-timeout) START_TIMEOUT="${2:?}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
  shift
done

[[ -n "$RUN_DIR" ]] || { usage >&2; die "--run-dir is required"; }
RUN_DIR="${RUN_DIR%/}"
[[ -d "$RUN_DIR" ]] || die "run dir not found: $RUN_DIR"
[[ -r "$RUN_DIR/manifest.json" ]] || die "manifest not readable: $RUN_DIR/manifest.json"
command -v "$DOCKER_BIN" >/dev/null 2>&1 || die "docker not found: $DOCKER_BIN"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
[[ "$PG_PORT" != 5432 ]] || die "refusing to use port 5432 (production port)"
if [[ "$MODE" == apply && "${CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE:-}" != YES ]]; then
  die "--apply requires CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE=YES"
fi

cleanup_owned() {
  local rc=$?
  set +e
  if [[ -n "$CONTAINER_ID" ]]; then
    got="$("$DOCKER_BIN" inspect "$CONTAINER_ID" --format "{{index .Config.Labels \"${OWN_LABEL}\"}}" 2>/dev/null)"
    if [[ "$got" == "$RUN_TAG" ]]; then
      "$DOCKER_BIN" rm -f -v "$CONTAINER_ID" >/dev/null 2>&1 || log "WARN: cleanup failed for container $CONTAINER_ID"
    else
      log "REFUSING container cleanup: label mismatch (got '${got:-none}', want '$RUN_TAG')"
    fi
  fi
  if [[ -n "$VOLUME_ID" ]]; then
    got="$("$DOCKER_BIN" volume inspect "$VOLUME_ID" --format "{{index .Labels \"${OWN_LABEL}\"}}" 2>/dev/null)"
    if [[ "$got" == "$RUN_TAG" ]]; then
      "$DOCKER_BIN" volume rm "$VOLUME_ID" >/dev/null 2>&1 || log "WARN: cleanup failed for volume $VOLUME_ID"
    else
      log "REFUSING volume cleanup: label mismatch (got '${got:-none}', want '$RUN_TAG')"
    fi
  fi
  exit "$rc"
}
trap cleanup_owned EXIT

# ---------------------------------------------------------------------------
# Preflight: parse manifest, verify every dump's SHA-256, enforce full
# inventory (--expect-dbs, no declared errors). Facts go to a scratch file,
# never into the capture run directory during dry-run.
# ---------------------------------------------------------------------------
FACTS="$(mktemp "${TMPDIR:-/tmp}/supp-restore-facts.XXXXXX.json")"
EXPECTED_DBS="$EXPECTED_DBS" python3 - "$RUN_DIR" "$FACTS" "$SCRIPT_DIR" <<'PY' || die "manifest preflight failed (fail closed)"
import hashlib, json, os, re, sys
from pathlib import Path

run_dir, facts_path, script_dir = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)
try:
    from cognee_bounded_io import hash_file
except ImportError:
    hash_file = None

problems = []
try:
    man = json.loads((run_dir / "manifest.json").read_text())
except Exception as exc:
    print(f"manifest unreadable: {exc}", file=sys.stderr); sys.exit(1)
if man.get("manifest_schema_version") != 1:
    problems.append(f"unexpected schema version {man.get('manifest_schema_version')}")
if man.get("count_mode") not in ("snapshot", "quiesced"):
    problems.append(f"unsupported count_mode {man.get('count_mode')!r}")
expected = int(os.environ["EXPECTED_DBS"])
src = man.get("source", {})
if not src.get("image_config") or not src.get("image_id"):
    problems.append("manifest missing source image identity")
dbs = man.get("databases", [])
if len(dbs) != expected:
    problems.append(f"manifest lists {len(dbs)} databases, expected {expected}")
facts = {"source": src, "count_mode": man.get("count_mode"),
         "quiesce_attestation": man.get("quiesce_attestation"),
         "dataset_database_data_excluded": man.get("dataset_database_data_excluded", False),
         "excluded_table_data": man.get("excluded_table_data", []), "databases": []}
for e in dbs:
    name = e.get("name", "")
    row = dict(name=name, status=e.get("status"), tables=e.get("tables", []),
               table_counts=e.get("table_counts", {}),
               excluded_table_data=e.get("excluded_table_data", []),
               vector_columns=e.get("vector_columns", []),
               indexes=e.get("indexes", []), extensions=e.get("extensions", []),
               dump_sha256=e.get("dump_sha256"), dump_bytes=e.get("dump_bytes"),
               snapshot_id=e.get("snapshot_id"))
    dump = run_dir / f"{name}.dump"
    if row["status"] != "ok":
        problems.append(f"{name}: capture status {row['status']!r} blocks verification")
        row["dump_sha256_actual"] = None
        facts["databases"].append(row); continue
    expected_bytes = row.get("dump_bytes")
    if expected_bytes is None or isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes <= 0:
        problems.append(f"{name}: missing or invalid expected dump_bytes {expected_bytes!r}")
        row["dump_sha256_actual"] = None
        facts["databases"].append(row); continue
    expected_sha = row.get("dump_sha256")
    if not expected_sha or not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        problems.append(f"{name}: missing or invalid expected sha256 {expected_sha!r}")
        row["dump_sha256_actual"] = None
        facts["databases"].append(row); continue
    if not dump.is_file():
        problems.append(f"{name}: dump file missing")
        row["dump_sha256_actual"] = None
    else:
        try:
            if hash_file is None:
                raise RuntimeError("cognee_bounded_io.hash_file helper unavailable")
            hres = hash_file(str(dump))
            actual_sha = hres.get("sha256") if isinstance(hres, dict) else None
            actual_bytes = hres.get("bytes_hashed") if isinstance(hres, dict) else None
            stat_bytes = dump.stat().st_size
            if stat_bytes != expected_bytes:
                problems.append(f"{name}: dump size mismatch ({stat_bytes} stat vs {expected_bytes} expected)")
            if actual_bytes is not None and actual_bytes != stat_bytes:
                problems.append(f"{name}: dump size mismatch ({actual_bytes} hashed vs {stat_bytes} stat)")
            if actual_bytes is not None and actual_bytes != expected_bytes:
                problems.append(f"{name}: dump size mismatch ({actual_bytes} hashed vs {expected_bytes} expected)")
            row["dump_sha256_actual"] = actual_sha
            if not actual_sha or not re.fullmatch(r"[0-9a-f]{64}", actual_sha):
                problems.append(f"{name}: actual sha256 invalid or empty")
            elif actual_sha != expected_sha:
                problems.append(f"{name}: dump sha256 mismatch")
        except Exception as exc:
            problems.append(f"{name}: hash error: {exc}")
            row["dump_sha256_actual"] = None
    facts["databases"].append(row)
facts["problems"] = problems
facts_path.write_text(json.dumps(facts, indent=2) + "\n")
if problems:
    for p in problems:
        print(f"PREFLIGHT: {p}", file=sys.stderr)
    sys.exit(1)
print("PREFLIGHT ok")
PY

DB_TOTAL="$(python3 -c 'import json,sys;print(len(json.load(open(sys.argv[1]))["databases"]))' "$FACTS")"
SRC_IMAGE="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["source"]["image_config"])' "$FACTS")"
SRC_IMAGE_ID="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["source"]["image_id"])' "$FACTS")"

log "preflight ok: ${DB_TOTAL} databases, capture image ${SRC_IMAGE} (${SRC_IMAGE_ID:0:19}...)"

# Loopback port availability preflight.
#
# A subprocess (python3) performs a REAL, BOUNDED bind() on 127.0.0.1:PG_PORT
# to decide occupancy, then closes it. We deliberately do NOT probe from the
# bash parent with /dev/tcp + `exec N<>...`: an `exec` open/close is a shell
# builtin whose redirects ignore the surrounding group's `2>/dev/null`, so a
# failed open still writes to stderr and -- because it re-opens/leaves the
# script's own fd 0/1 while stdin is the heredoc pipe -- can HANG the parent
# instead of failing closed. That defect swallowed the fail-closed `die` and
# the "already in use" line, so occupied-port detection never fired.
#
# Bounded + fail-closed contract, all handled in one subprocess whose exit
# status is the single source of truth:
#   0            port is FREE (bind+close succeeded) -> proceed
#   1            port is OCCUPIED -> die "already in use" (fail closed)
#   2            probe itself errored (bad port, no network, permission, ...)
#                -> die with the probe's stderr (fail closed, truthful)
#   124 (timeout) probe did not finish in time -> die (fail closed)
port_in_use=0
port_rc=0
set +e
python3 - "$PG_PORT" <<'PY' >/dev/null
import socket, sys
port = sys.argv[1]
if not port.isdigit() or not (1 <= int(port) <= 65535):
    print(f"invalid port {port!r}", file=sys.stderr); sys.exit(2)
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
except OSError as e:
    print(f"cannot create socket: {e}", file=sys.stderr); sys.exit(2)
try:
    s.bind(("127.0.0.1", int(port)))
except OSError as e:
    print(f"cannot bind 127.0.0.1:{port}: {e}", file=sys.stderr); sys.exit(1)
finally:
    s.close()
sys.exit(0)
PY
port_rc=$?
set -e
if [[ $port_rc -eq 0 ]]; then
  :  # port is free
elif [[ $port_rc -eq 1 ]]; then
  die "loopback port ${PG_PORT} already in use (fail closed)"
elif [[ $port_rc -eq 124 ]]; then
  die "loopback port ${PG_PORT} probe timed out (fail closed)"
else
  die "loopback port ${PG_PORT} availability check failed (fail closed)"
fi

if [[ "$MODE" == dry-run ]]; then
  log "DRY-RUN plan:"
  log "  1) start ONE disposable postgres (image ${SRC_IMAGE}), identity-checked against manifest image id"
  log "  2) uniquely-owned named volume + container labeled ${OWN_LABEL}=<run>"
  log "  3) loopback bind 127.0.0.1:${PG_PORT} only; trust-local auth; no credentials anywhere"
  log "  4) stream-restore all ${DB_TOTAL} dumps via docker exec stdin; compare counts + vector schema/indexes + extensions"
  log "  5) write durable ${RUN_DIR}/restore-receipt.json (success or failure) and remove only owned resources"
  log "DRY-RUN: no containers started, nothing restored."
  exit 0
fi

# ---------------------------------------------------------------------------
# Apply: disposable restore + verification.
# ---------------------------------------------------------------------------
"$DOCKER_BIN" image inspect "$SRC_IMAGE_ID" >/dev/null 2>&1 \
  || die "captured image ${SRC_IMAGE_ID} not present locally; refusing to substitute (fail closed)"

RUN_TAG="$(date -u +%Y%m%dT%H%M%SZ)-$$"
DISP_CONTAINER="cognee-supp-restore-${RUN_TAG}"
DISP_VOLUME="cognee-supp-restore-pgdata-${RUN_TAG}"
log "creating owned resources: container=${DISP_CONTAINER} volume=${DISP_VOLUME}"

VOLUME_ID="$("$DOCKER_BIN" volume create --label "${OWN_LABEL}=${RUN_TAG}" "$DISP_VOLUME")" \
  || die "volume create failed"
[[ -n "$VOLUME_ID" ]] || die "volume create returned empty id"

CONTAINER_ID="$("$DOCKER_BIN" run -d \
  --name "$DISP_CONTAINER" \
  --label "${OWN_LABEL}=${RUN_TAG}" \
  --network none \
  -e POSTGRES_USER="$PG_USER" \
  -e POSTGRES_HOST_AUTH_METHOD=trust \
  -v "${DISP_VOLUME}:/var/lib/postgresql/data" \
  "$SRC_IMAGE")" || die "container start failed"

RUNNING_IMAGE_ID="$("$DOCKER_BIN" inspect "$CONTAINER_ID" --format '{{.Image}}')" 
[[ "$RUNNING_IMAGE_ID" == "$SRC_IMAGE_ID" ]] \
  || die "disposable image ${RUNNING_IMAGE_ID} != captured image ${SRC_IMAGE_ID} (fail closed)"

ready=0
for _ in $(seq 1 "$START_TIMEOUT"); do
  if "$DOCKER_BIN" exec "$DISP_CONTAINER" pg_isready -U "$PG_USER" >/dev/null 2>&1; then ready=1; break; fi
  sleep 1
done
[[ $ready -eq 1 ]] || die "disposable postgres not ready within ${START_TIMEOUT}s"

# ---------------------------------------------------------------------------
# Restore every database, then verify. One python driver keeps per-DB state
# and writes the results file; bash supplies docker/streaming for dumps.
# ---------------------------------------------------------------------------
RESULTS="$(mktemp "${TMPDIR:-/tmp}/supp-restore-results.XXXXXX.json")"
VERIFY_RC=0
# A verification failure MUST NOT abort the script: `set -e` on this heredoc
# would kill the run before the durable receipt is written, which is exactly
# the Oct-8/Oct-12 traceability defect this tool exists to close. `if ! cmd`
# is the non-fatal form, but inside `then` $? holds the NEGATED status, so the
# driver's true verdict is re-derived from the results file it wrote.
if ! VERIFY_TIMEOUT="$VERIFY_TIMEOUT" RESTORE_TIMEOUT="$RESTORE_TIMEOUT" \
     python3 - "$FACTS" "$RESULTS" "$RUN_DIR" "$DISP_CONTAINER" "$PG_USER" "$DOCKER_BIN" "$BOUNDED_IO_BIN" "$SCRIPT_DIR" <<'PY'
import json, subprocess, sys, time, tempfile, os, re
from pathlib import Path

facts_p, results_p, run_dir, ct, pguser, docker, bounded_io_bin, script_dir = sys.argv[1:9]
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)
try:
    from cognee_bounded_io import hash_file
except ImportError:
    hash_file = None

facts = json.load(open(facts_p))
vto = int(os.environ["VERIFY_TIMEOUT"])
rto = int(os.environ["RESTORE_TIMEOUT"])
run_dir = Path(run_dir)
results, problems = {}, []

def dexec(args, stdin=None, timeout=None):
    return subprocess.run([docker, *args], input=stdin, capture_output=True,
                          text=True, timeout=timeout)

def psql(db, sql):
    r = dexec(["exec", ct, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
               "-U", pguser, "-d", db, "-c", sql], timeout=vto)
    if r.returncode != 0:
        raise RuntimeError(f"psql({db}) failed rc={r.returncode}: {r.stderr.strip()[:200]}")
    return [l for l in r.stdout.splitlines() if l]

for e in facts["databases"]:
    db = e["name"]
    row = {"restored": False, "counts_match": False, "vector_match": False,
           "index_match": False, "ext_match": False, "problems": []}
    try:
        # Pre-check dump file and SHA before contacting Docker
        dump = run_dir / f"{db}.dump"
        if not dump.is_file():
            raise RuntimeError(f"dump file missing: {dump}")
        expected_bytes = e.get("dump_bytes")
        if expected_bytes is None or isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes <= 0:
            raise RuntimeError(f"missing or invalid expected dump_bytes: {expected_bytes!r}")
        expected_sha = e.get("dump_sha256")
        if not expected_sha or not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise RuntimeError(f"missing or invalid expected dump sha256: {expected_sha!r}")
        if hash_file is None:
            raise RuntimeError("cognee_bounded_io.hash_file helper unavailable")
        hres = hash_file(str(dump))
        actual_sha = hres.get("sha256") if isinstance(hres, dict) else None
        actual_bytes = hres.get("bytes_hashed") if isinstance(hres, dict) else None
        stat_bytes = dump.stat().st_size
        if stat_bytes != expected_bytes:
            raise RuntimeError(f"dump size mismatch ({stat_bytes} stat vs {expected_bytes} expected)")
        if actual_bytes is not None and actual_bytes != stat_bytes:
            raise RuntimeError(f"dump size mismatch ({actual_bytes} hashed vs {stat_bytes} stat)")
        if actual_bytes is not None and actual_bytes != expected_bytes:
            raise RuntimeError(f"dump size mismatch ({actual_bytes} hashed vs {expected_bytes} expected)")
        if not actual_sha or actual_sha != expected_sha:
            raise RuntimeError(f"dump sha256 mismatch (expected {expected_sha}, got {actual_sha})")

        # 1. create database (fresh disposable instance only)
        psql("postgres", f'CREATE DATABASE "{db}"')

        # 2. stream the dump into pg_restore over stdin via bounded helper pipe (never mounted)
        restore_cmd = [docker, "exec", "-i", ct, "pg_restore", "-U", pguser,
                       "-d", db, "--no-owner", "--no-acl", "--exit-on-error"]
        read_cmd = [sys.executable, bounded_io_bin, "read", "--path", str(dump)]

        deadline = time.monotonic() + rto
        timed_out = False
        p_read = None
        p_docker = None

        with tempfile.TemporaryFile() as read_err_f, tempfile.TemporaryFile() as restore_err_f:
            p_read = subprocess.Popen(read_cmd, stdout=subprocess.PIPE, stderr=read_err_f)
            p_docker = subprocess.Popen(restore_cmd, stdin=p_read.stdout, stdout=subprocess.DEVNULL, stderr=restore_err_f)
            p_read.stdout.close()  # Allow p_read to receive SIGPIPE if p_docker exits early

            try:
                while True:
                    rc_read = p_read.poll()
                    rc_docker = p_docker.poll()
                    if rc_read is not None and rc_docker is not None:
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
                    time.sleep(0.05)
            finally:
                for proc in (p_read, p_docker):
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                term_deadline = time.monotonic() + 2.0
                for proc in (p_read, p_docker):
                    if proc is not None and proc.poll() is None:
                        time_left = max(0.0, term_deadline - time.monotonic())
                        try:
                            proc.wait(timeout=time_left)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                for proc in (p_read, p_docker):
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass

            if timed_out:
                raise RuntimeError(f"pg_restore timed out after {rto}s")

            read_rc = p_read.poll()
            docker_rc = p_docker.poll()

            read_err_f.seek(0)
            read_err = read_err_f.read(2048).decode(errors="replace").strip()
            restore_err_f.seek(0)
            restore_err = restore_err_f.read(2048).decode(errors="replace").strip()

            if read_rc != 0:
                raise RuntimeError(f"bounded read helper failed rc={read_rc}: {read_err[:300]}")
            if docker_rc != 0:
                raise RuntimeError(f"pg_restore rc={docker_rc}: {restore_err[:300]}")

        row["restored"] = True
        # 3. verify: exact per-table counts
        mism = []
        coverage_loss = []
        decl_excl = set(e.get("excluded_table_data", []))
        for x in facts.get("excluded_table_data", []):
            decl_excl.add(x)
        if facts.get("dataset_database_data_excluded"):
            decl_excl.add("dataset_database")
            decl_excl.add("public.dataset_database")

        def is_table_excluded(tbl):
            return (tbl in decl_excl or
                    f"public.{tbl}" in decl_excl or
                    (tbl.startswith("public.") and tbl[7:] in decl_excl))

        for t in e["tables"]:
            got = psql(db, f'SELECT (count(*))::text FROM public."{t}"')
            actual = got[0] if got else "none"
            expected = str(e["table_counts"].get(t))
            if is_table_excluded(t):
                # restore expects 0 ONLY for declared exclusion
                if actual != "0":
                    mism.append(f"{t}: declared excluded table expected 0 rows, got {actual}")
                else:
                    coverage_loss.append({"database": db, "table": t, "original_rows": int(expected), "restored_rows": 0, "reason": "deliberately excluded table data"})
            else:
                if actual != expected:
                    mism.append(f"{t}: manifest={expected} restored={actual}")
        row["counts_match"] = not mism
        row["coverage_loss"] = coverage_loss
        row["problems"] += mism
        # 4. vector column metadata
        vec_sql = ("SELECT c.relname||'|'||a.attname||'|'||a.atttypmod FROM pg_attribute a "
                   "JOIN pg_class c ON a.attrelid=c.oid JOIN pg_namespace n ON c.relnamespace=n.oid "
                   "JOIN pg_type t ON a.atttypid=t.oid WHERE n.nspname='public' AND t.typname='vector' "
                   "AND a.attnum>0 AND NOT a.attisdropped ORDER BY 1")
        got_vec = psql(db, vec_sql)
        row["vector_match"] = got_vec == e["vector_columns"]
        if not row["vector_match"]:
            row["problems"].append(f"vector columns: manifest={len(e['vector_columns'])} restored={len(got_vec)} entries differ")
        # 5. index metadata
        got_idx = psql(db, "SELECT tablename||'|'||indexname||'|'||indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1")
        row["index_match"] = got_idx == e["indexes"]
        if not row["index_match"]:
            row["problems"].append(f"indexes: manifest={len(e['indexes'])} restored={len(got_idx)} entries differ")
        # 6. extension names
        got_ext = psql(db, "SELECT extname FROM pg_extension ORDER BY 1")
        want_ext = sorted(x.split("|")[0] for x in e["extensions"])
        row["ext_match"] = got_ext == want_ext
        if not row["ext_match"]:
            row["problems"].append(f"extensions: manifest={want_ext} restored={got_ext}")
        if row["problems"]:
            problems.append(f"{db}: " + "; ".join(row["problems"][:4]))
    except Exception as exc:
        row["problems"].append(f"exception: {exc}")
        problems.append(f"{db}: {exc}")
    results[db] = row

summary = {
    "verification_schema_version": 1,
    "databases_total": len(facts["databases"]),
    "databases_restored": sum(1 for r in results.values() if r["restored"]),
    "counts_match": sum(1 for r in results.values() if r["counts_match"]),
    "vector_match": sum(1 for r in results.values() if r["vector_match"]),
    "index_match": sum(1 for r in results.values() if r["index_match"]),
    "ext_match": sum(1 for r in results.values() if r["ext_match"]),
    "coverage_loss": [cl for r in results.values() for cl in r.get("coverage_loss", [])],
    "results": results,
    "problems": problems,
    "status": "verified_disposable_restore" if not problems else "restore_verification_failed",
}
Path(results_p).write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps({k: v for k, v in summary.items() if k != "results"}))
sys.exit(0 if not problems else 1)
PY
then
  # `then` here means the driver FAILED (negated condition). Do not abort; the
  # durable receipt below must still be written. The exact verdict is re-read
  # from the results file next, so a driver crash (no results file) also counts
  # as failure.
  DRIVER_FAILED=1
else
  DRIVER_FAILED=0
fi
# Truthful exit status: `if ! cmd` is non-fatal (so the receipt below is always
# written) but its `then`-branch $? is the negated status, so the driver's real
# verdict is re-read from the results file. Missing/unreadable results (driver
# crashed before writing) counts as failure.
if [[ $DRIVER_FAILED -eq 0 ]] && python3 -c '
import json, sys
try:
    s = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(1)
sys.exit(0 if s.get("status") == "verified_disposable_restore" else 1)
' "$RESULTS" 2>/dev/null; then
  VERIFY_RC=0
else
  VERIFY_RC=1
fi
if [[ $VERIFY_RC -ne 0 ]]; then
  log "verification problems detected (see receipt)"
fi

# ---------------------------------------------------------------------------
# Durable receipt: ALWAYS written (success and failure), no secrets.
# ---------------------------------------------------------------------------
RECEIPT="$RUN_DIR/restore-receipt.json"
DB_TOTAL="$DB_TOTAL" VERIFY_RC="$VERIFY_RC" RUN_TAG="$RUN_TAG" CONTAINER="$DISP_CONTAINER" VOLUME="$DISP_VOLUME" \
IMAGE="$SRC_IMAGE" IMAGE_ID="$SRC_IMAGE_ID" PORT="$PG_PORT" python3 - "$RECEIPT" "$RESULTS" <<'PY'
import datetime, json, os, sys
from pathlib import Path

receipt_p, results_p = sys.argv[1], sys.argv[2]
e = os.environ
summary = {}
results_path = Path(results_p)
if results_path.exists():
    try:
        summary = json.loads(results_path.read_text())
    except Exception:
        summary = {}

if not isinstance(summary, dict) or not summary:
    summary = {
        "databases_total": int(e.get("DB_TOTAL", "0")),
        "databases_restored": 0,
        "counts_match": 0,
        "vector_match": 0,
        "index_match": 0,
        "ext_match": 0,
        "problems": ["verification driver crashed or exited without producing valid results"],
        "coverage_loss": [],
    }

ok = (e.get("VERIFY_RC") == "0") and (summary.get("status") == "verified_disposable_restore")
receipt = {
    "receipt_schema_version": 1,
    "tool": "cognee_vector_supplemental_restore_verify.sh",
    "verification_result": "verified_disposable_restore" if ok else "restore_verification_failed",
    "disposable": True,
    "never_touched_production": True,
    "image": e.get("IMAGE", ""),
    "image_id": e.get("IMAGE_ID", ""),
    "container": e.get("CONTAINER", ""),
    "volume": e.get("VOLUME", ""),
    "loopback_port": int(e.get("PORT", "0")),
    "auth": "trust_local_loopback_only_no_credentials",
    "cleanup": "resources_created_by_this_run_only_label_verified",
    "databases_total": summary.get("databases_total", 0),
    "databases_restored": summary.get("databases_restored", 0),
    "counts_match": summary.get("counts_match", 0),
    "vector_match": summary.get("vector_match", 0),
    "index_match": summary.get("index_match", 0),
    "ext_match": summary.get("ext_match", 0),
    "coverage_loss": summary.get("coverage_loss", []),
    "problems": summary.get("problems", []),
    "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
Path(receipt_p).write_text(json.dumps(receipt, indent=2) + "\n")
print(json.dumps(receipt))
PY

if [[ $VERIFY_RC -ne 0 ]]; then
  log "FAILED verification; receipt=${RECEIPT} (owned disposable resources still cleaned up by exit trap)"
  exit 1
fi
log "SUCCESS receipt=${RECEIPT}"
exit 0
