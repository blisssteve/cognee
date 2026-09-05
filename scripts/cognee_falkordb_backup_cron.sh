#!/usr/bin/env bash
# Silent-on-success wrapper for the recurring native Cognee PostgreSQL + FalkorDB backup.
set -Eeuo pipefail
umask 077

readonly REPO_ROOT="/home/steve/cognee"
readonly BACKUP_SCRIPT="${REPO_ROOT}/scripts/cognee_falkordb_scheduled_backup.sh"
output="$(mktemp)"
cleanup() { rm -f "$output"; }
trap cleanup EXIT INT TERM

set +e
CONFIRM_MAINTENANCE=YES \
DRIVE_FOLDER_ID="1Hk-Mh6ZptHaKCb8BgfmK97TSsqZlKN-N" \
EXPECTED_DRIVE_FOLDER_NAME="Cognee Backups" \
EXPECTED_DRIVE_PARENT_ID="0AOF5LVTTJhGiUk9PVA" \
LOCAL_RETENTION_DAYS=7 \
REMOTE_RETENTION_DAYS=30 \
EXPECTED_FALKOR_VOLUME="cognee_falkordb_data" \
EXPECTED_FALKOR_COMPOSE_VOLUME="falkordb_data" \
EXPECTED_FALKOR_COMPOSE_PROJECT="cognee" \
  "$BACKUP_SCRIPT" --apply >"$output" 2>&1
status=$?
set -e

if (( status == 0 )); then
  exit 0
fi

python3 - "$output" "$status" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
status = sys.argv[2]
lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
print(f"Cognee native backup failed (exit {status}). Last {min(80, len(lines))} lines:")
print("\n".join(lines[-80:]))
PY
exit "$status"
