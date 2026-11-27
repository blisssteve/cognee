"""Tests for cognee_vector_supplemental_restore_verify.sh bounded I/O integration.
Covers:
- Child helper failure during restore streaming
- Missing SHA / corrupted SHA fail-closed behavior before Docker invocation
- Content corruption / SHA mismatch detection
- Restore streaming timeout and process reaping
"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RESTORE_SCRIPT = REPO / "scripts" / "cognee_vector_supplemental_restore_verify.sh"
BOUNDED_IO_SCRIPT = REPO / "scripts" / "cognee_bounded_io.py"


class TestVectorRestoreIOIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test-restore-io-")
        self.tmp_path = Path(self.tmp)
        self.run_dir = self.tmp_path / "run"
        self.run_dir.mkdir(parents=True)
        self.bin_dir = self.tmp_path / "bin"
        self.bin_dir.mkdir(parents=True)

        # Make a fake docker binary
        self.fake_docker_log = self.tmp_path / "docker.log"
        self.fake_docker = self.bin_dir / "docker"
        docker_code = f"""#!/usr/bin/env python3
import sys, os

log_p = {repr(str(self.fake_docker_log))}
args = sys.argv[1:]
with open(log_p, "a") as f:
    f.write(" ".join(args) + "\\n")
""" + r'''
if "image" in args and "inspect" in args:
    sys.stdout.write("sha256:fakeimage1234567890abcdef\n")
    sys.exit(0)
if "inspect" in args:
    if "--format" in args:
        fmt_idx = args.index("--format")
        fmt = args[fmt_idx + 1]
        if ".Image" in fmt:
            sys.stdout.write("sha256:fakeimage1234567890abcdef\n")
            sys.exit(0)
        target_name = args[-1]
        tag = target_name.replace("cognee-supp-restore-pgdata-", "").replace("cognee-supp-restore-", "")
        sys.stdout.write(tag + "\n")
        sys.exit(0)
    sys.stdout.write("sha256:fakeimage1234567890abcdef\n")
    sys.exit(0)
if "run" in args:
    sys.stdout.write("fake-cid-12345\n")
    sys.exit(0)
if "volume" in args and "create" in args:
    sys.stdout.write("fake-vol-12345\n")
    sys.exit(0)
if "volume" in args and "inspect" in args:
    sys.stdout.write("cognee-restore-test-run\n")
    sys.exit(0)
if "rm" in args or ("volume" in args and "rm" in args):
    sys.exit(0)
if "exec" in args:
    if "pg_isready" in args:
        sys.exit(0)
    if "psql" in args:
        cmd_idx = args.index("-c") if "-c" in args else -1
        sql = args[cmd_idx + 1] if cmd_idx != -1 else ""
        if "CREATE DATABASE" in sql:
            sys.exit(0)
        if "count(*)" in sql:
            sys.stdout.write("10\n")
            sys.exit(0)
        if "vector_dims" in sql or "pg_am" in sql or "pg_extension" in sql:
            sys.stdout.write("\n")
            sys.exit(0)
        sys.exit(0)
    if "pg_restore" in args:
        mode = os.environ.get("FAKE_PG_RESTORE_MODE", "ok")
        if mode == "fail":
            sys.stderr.write("pg_restore simulated fatal error\n")
            sys.exit(1)
        elif mode == "hang":
            import time
            time.sleep(30)
            sys.exit(0)
        else:
            sys.stdin.buffer.read()
            sys.exit(0)
sys.exit(0)
'''
        self.fake_docker.write_text(docker_code)
        self.fake_docker.chmod(self.fake_docker.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_dump_and_manifest(self, db_name="test_db", content=b"PGDMP test content", corrupt_sha=None, dump_bytes=None, omit_dump_bytes=False):
        dump_file = self.run_dir / f"{db_name}.dump"
        dump_file.write_bytes(content)
        real_sha = hashlib.sha256(content).hexdigest()
        manifest_sha = corrupt_sha if corrupt_sha is not None else real_sha
        db_entry = {
            "name": db_name,
            "status": "ok",
            "dump_sha256": manifest_sha,
            "tables": ["table1"],
            "table_counts": {"table1": 10},
            "vector_columns": [],
            "indexes": [],
            "extensions": []
        }
        if not omit_dump_bytes:
            db_entry["dump_bytes"] = dump_bytes if dump_bytes is not None else len(content)

        manifest = {
            "manifest_schema_version": 1,
            "count_mode": "quiesced",
            "source": {
                "image_config": "pgvector/pgvector:pg17",
                "image_id": "sha256:fakeimage1234567890abcdef"
            },
            "databases": [db_entry]
        }
        (self.run_dir / "manifest.json").write_text(json.dumps(manifest))
        return real_sha

    def _get_free_port(self):
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _run_restore(self, extra_env=None, expect_fail=False):
        port = str(self._get_free_port())
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["DOCKER_BIN"] = str(self.fake_docker)
        env["BOUNDED_IO_BIN"] = str(BOUNDED_IO_SCRIPT)
        env["CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE"] = "YES"
        env["RESTORE_SUPPLEMENTAL_PG_PORT"] = port
        if extra_env:
            env.update(extra_env)

        cmd = [
            str(RESTORE_SCRIPT),
            "--run-dir", str(self.run_dir),
            "--apply",
            "--expect-dbs", "1",
            "--port", port
        ]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if expect_fail:
            self.assertNotEqual(res.returncode, 0, f"Expected failure, got 0. Stderr: {res.stderr}\nStdout: {res.stdout}")
        return res

    def test_preflight_fails_on_missing_or_corrupt_sha(self):
        # 1. Invalid hex sha in manifest
        self._create_dump_and_manifest(corrupt_sha="not-a-valid-sha")
        res = self._run_restore(expect_fail=True)
        self.assertIn("missing or invalid expected sha256", res.stderr)

        # 2. Mismatched sha
        bad_sha = "0" * 64
        self._create_dump_and_manifest(corrupt_sha=bad_sha)
        res = self._run_restore(expect_fail=True)
        self.assertIn("dump sha256 mismatch", res.stderr)

    def test_child_helper_fail_during_restore(self):
        self._create_dump_and_manifest()
        # Create a failing bounded_io wrapper
        failing_io = self.tmp_path / "failing_io.py"
        failing_io.write_text("""#!/usr/bin/env python3
import sys
if sys.argv[1:] and sys.argv[1] == "read":
    sys.stderr.write("Simulated bounded read I/O error\\n")
    sys.exit(3)
else:
    # Delegate to real bounded io
    import runpy
    runpy.run_path(sys.argv[0] + "_real.py", run_name="__main__")
""")
        failing_io.chmod(failing_io.stat().st_mode | stat.S_IEXEC)
        shutil.copy(BOUNDED_IO_SCRIPT, str(failing_io) + "_real.py")

        res = self._run_restore(extra_env={"BOUNDED_IO_BIN": str(failing_io)}, expect_fail=True)
        # Verify receipt or stderr notes bounded read helper failure
        self.assertTrue(
            "bounded read helper failed" in res.stderr or "Simulated bounded read I/O error" in res.stderr or "bounded read helper failed" in res.stdout,
            f"Expected bounded read failure log, got:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )

    def test_restore_deadline_timeout_and_reaping(self):
        self._create_dump_and_manifest()
        # Set restore timeout to 2 seconds, and fake pg_restore to hang
        res = self._run_restore(
            extra_env={
                "FAKE_PG_RESTORE_MODE": "hang",
                "PG_RESTORE_TIMEOUT": "2"
            },
            expect_fail=True
        )
        self.assertTrue(
            "timed out after 2s" in res.stderr or "timed out after 2s" in res.stdout,
            f"Expected timeout log, got:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )

    def test_preflight_fails_on_missing_or_corrupt_manifest_size(self):
        # 1. Missing dump_bytes in manifest entry
        self._create_dump_and_manifest(omit_dump_bytes=True)
        res = self._run_restore(expect_fail=True)
        self.assertIn("missing or invalid expected dump_bytes", res.stderr)

        # 2. Boolean dump_bytes (e.g. True/False must fail closed)
        self._create_dump_and_manifest(dump_bytes=True)
        res = self._run_restore(expect_fail=True)
        self.assertIn("missing or invalid expected dump_bytes", res.stderr)

        # 3. Non-positive dump_bytes (e.g. 0 or negative)
        self._create_dump_and_manifest(dump_bytes=0)
        res = self._run_restore(expect_fail=True)
        self.assertIn("missing or invalid expected dump_bytes", res.stderr)

        self._create_dump_and_manifest(dump_bytes=-42)
        res = self._run_restore(expect_fail=True)
        self.assertIn("missing or invalid expected dump_bytes", res.stderr)

        # 4. Mismatched dump_bytes with perfectly valid sha256 checksum
        # Content is 18 bytes, declare 9999 bytes
        self._create_dump_and_manifest(content=b"PGDMP test content", dump_bytes=9999)
        res = self._run_restore(expect_fail=True)
        self.assertIn("dump size mismatch", res.stderr)
        self.assertIn("18 stat vs 9999 expected", res.stderr)


if __name__ == "__main__":
    unittest.main()
