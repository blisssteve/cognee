import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "cognee_vector_supplemental_backup.sh"
HELPER_PATH = REPO_ROOT / "scripts" / "cognee_bounded_io.py"

def make_fake_docker(dest_path: Path, mode: str):
    """
    mode:
      - 'ok': outputs b"PGDMP" + 100 bytes of zeros
      - 'bad_magic': outputs b"NOTPG" + 100 bytes
      - 'fail': exits with code 42
    """
    script = f'''#!/usr/bin/env bash
if [[ "$*" =~ exec.*pg_dump ]]; then
  if [[ "{mode}" == "ok" ]]; then
    python3 -c "import sys; sys.stdout.buffer.write(b'PGDMP' + b'\\x00'*100)"
    exit 0
  elif [[ "{mode}" == "bad_magic" ]]; then
    python3 -c "import sys; sys.stdout.buffer.write(b'NOTPG' + b'\\x00'*100)"
    exit 0
  elif [[ "{mode}" == "fail" ]]; then
    echo "pg_dump failed simulated" >&2
    exit 42
  fi
fi
'''
    dest_path.write_text(script)
    dest_path.chmod(0o755)

def run_backup_harness(run_dir: Path, docker_bin: Path, bounded_io_bin: Path, count_mode: str = "snapshot", db_name: str = "db_test"):
    harness_path = run_dir / "harness.sh"
    # Filter out top-level execution, option parsing and traps when sourcing
    src = SCRIPT_PATH.read_text()
    src = src.replace("set -Eeuo pipefail", "# set -Eeuo pipefail")
    src = src.replace("trap on_exit EXIT", "# trap on_exit EXIT")
    src = src.replace("set -e", "# set -e")
    # Replace the while argument parsing loop
    idx_loop = src.find("while [[ $# -gt 0 ]]; do")
    idx_end = src.find("done\n\n# Fail-closed guardrails", idx_loop)
    if idx_loop != -1 and idx_end != -1:
        src = src[:idx_loop] + src[idx_end + 5:]
    src = src.replace('if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then\n  main "$@"\nfi', '')
    sourced_script = run_dir / "sourced_backup.sh"
    sourced_script.write_text(src)
    return subprocess.run(["bash", "-c", f"""
source "{sourced_script}" || true
RUN_DIR="{run_dir}"
OVERALL_FAILED=0
DOCKER_BIN="{docker_bin}"
BOUNDED_IO_BIN="{bounded_io_bin}"
COUNT_MODE="{count_mode}"
session_open() {{ return 0; }}
session_send() {{ return 0; }}
session_read_until_var() {{
  local mode="$1"
  local -n out="$2"
  if [[ "$mode" == "snap" ]]; then
    out="00000003-00000001-1"
  elif [[ "$mode" == "tables" || "$mode" == "tbl" ]]; then
    out="tbl1"
  elif [[ "$mode" == "counts" || "$mode" == "cnt" ]]; then
    out="C|tbl1|42"
  elif [[ "$mode" == "vec" ]]; then
    out="tbl1|embedding|1536"
  elif [[ "$mode" == "idx" ]]; then
    out="tbl1|idx1|CREATE INDEX"
  elif [[ "$mode" == "ext" ]]; then
    out="vector|0.5.0"
  fi
  return 0
}}
session_close() {{ echo "SESSION_CLOSED" >> "$RUN_DIR/session.log"; return 0; }}
session_die() {{ echo "SESSION_DIED" >> "$RUN_DIR/session.log"; return 0; }}

trap - ERR
set +e
capture_one_db "{db_name}"
rc=$?
echo "EXIT_CODE=$rc"
echo "OVERALL_FAILED=$OVERALL_FAILED"
echo "DB_STATUS=${{DB_STATUS[{db_name}]:-unset}}"
echo "DB_ERRCODE=${{DB_ERRCODE[{db_name}]:-unset}}"
echo "DB_ERRMSG=${{DB_ERRMSG[{db_name}]:-unset}}"
echo "DB_DUMP_BYTES=${{DB_DUMP_BYTES[{db_name}]:-unset}}"
echo "DB_DUMP_SHA=${{DB_DUMP_SHA[{db_name}]:-unset}}"
exit $rc
"""], capture_output=True, text=True)

class TestVectorBackupIOIntegration(unittest.TestCase):
    def test_pipeline_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            run_dir = tmp / "run"
            run_dir.mkdir()
            (run_dir / "meta" / "db_test").mkdir(parents=True)

            fake_docker = tmp / "fake_docker.sh"
            make_fake_docker(fake_docker, "ok")

            proc = run_backup_harness(run_dir, fake_docker, HELPER_PATH)
            assert proc.returncode == 0, f"stdout: {proc.stdout}, stderr: {proc.stderr}"
            assert "EXIT_CODE=0" in proc.stdout
            assert "DB_STATUS=ok" in proc.stdout
            assert "DB_DUMP_BYTES=105" in proc.stdout
            assert "SESSION_CLOSED" in (run_dir / "session.log").read_text()
            assert (run_dir / "db_test.dump").is_file()
            assert (run_dir / "db_test.dump.sha256").is_file()
            assert (run_dir / "db_test.dump.meta.json").is_file()
            assert not (run_dir / "db_test.dump.part").exists()
            assert not (run_dir / "db_test.dump.part.meta.json").exists()

    def test_pipeline_producer_fail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            run_dir = tmp / "run"
            run_dir.mkdir()
            (run_dir / "meta" / "db_test").mkdir(parents=True)

            fake_docker = tmp / "fake_docker.sh"
            make_fake_docker(fake_docker, "fail")

            proc = run_backup_harness(run_dir, fake_docker, HELPER_PATH)
            assert proc.returncode == 1
            assert "DB_STATUS=error" in proc.stdout
            assert "DB_ERRCODE=pg_dump_failed" in proc.stdout
            assert "SESSION_CLOSED" in (run_dir / "session.log").read_text()
            assert not (run_dir / "db_test.dump").exists()

    def test_pipeline_writer_fail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            run_dir = tmp / "run"
            run_dir.mkdir()
            (run_dir / "meta" / "db_test").mkdir(parents=True)

            fake_docker = tmp / "fake_docker.sh"
            make_fake_docker(fake_docker, "ok")

            fake_writer = tmp / "fake_writer.py"
            fake_writer.write_text("import sys; sys.exit(77)\n")

            proc = run_backup_harness(run_dir, fake_docker, fake_writer)
            assert proc.returncode == 1
            assert "DB_STATUS=error" in proc.stdout
            assert "DB_ERRCODE=bounded_writer_failed" in proc.stdout
            assert "SESSION_CLOSED" in (run_dir / "session.log").read_text()
            assert not (run_dir / "db_test.dump").exists()

    def test_pipeline_bad_magic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            run_dir = tmp / "run"
            run_dir.mkdir()
            (run_dir / "meta" / "db_test").mkdir(parents=True)

            fake_docker = tmp / "fake_docker.sh"
            make_fake_docker(fake_docker, "bad_magic")

            proc = run_backup_harness(run_dir, fake_docker, HELPER_PATH)
            assert proc.returncode == 1
            assert "DB_STATUS=error" in proc.stdout
            assert "DB_ERRCODE=dump_magic_invalid" in proc.stdout
            assert not (run_dir / "db_test.dump").exists()

    def test_pipeline_missing_sha(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            run_dir = tmp / "run"
            run_dir.mkdir()
            (run_dir / "meta" / "db_test").mkdir(parents=True)

            fake_docker = tmp / "fake_docker.sh"
            make_fake_docker(fake_docker, "ok")

            fake_writer = tmp / "fake_writer.py"
            # Emits JSON without valid SHA
            fake_writer.write_text("""import sys, json, os, pathlib
args = sys.argv[1:]
out = args[args.index("--output") + 1]
pathlib.Path(out).write_bytes(sys.stdin.buffer.read())
print(json.dumps({"status": "ok", "bytes_written": 105, "path": out, "sha256": "invalid_sha"}))
""")

            proc = run_backup_harness(run_dir, fake_docker, fake_writer)
            assert proc.returncode == 1
            assert "DB_STATUS=error" in proc.stdout
            assert "DB_ERRCODE=bounded_metadata_invalid" in proc.stdout
            assert not (run_dir / "db_test.dump").exists()


if __name__ == "__main__":
    unittest.main()
