import errno
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

# Add scripts directory to path
SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import cognee_bounded_io


class TestCogneeBoundedIO(unittest.TestCase):
    def setUp(self):
        # Ensure we use isolated scratch directory as specified
        scratch_dir = os.environ.get("TMPDIR") or tempfile.gettempdir()
        self.test_dir = tempfile.mkdtemp(prefix="bounded_io_test_", dir=scratch_dir)

    def tearDown(self):
        import shutil
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_write_and_hash_roundtrip(self):
        """Verify write and hash subcommands match exact byte content and SHA256."""
        payload = b"Hello, 64KiB bounded world!" * 4096  # ~110 KiB, spans multiple chunks
        target_path = os.path.join(self.test_dir, "roundtrip.bin")

        with patch("sys.stdin.buffer.read", side_effect=[payload[:65536], payload[65536:], b""]):
            res = cognee_bounded_io.write_from_stdin(target_path)

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["bytes_written"], len(payload))
        expected_sha = hashlib.sha256(payload).hexdigest()
        self.assertEqual(res["sha256"], expected_sha)

        # Hash verification
        hash_res = cognee_bounded_io.hash_file(target_path)
        self.assertEqual(hash_res["status"], "ok")
        self.assertEqual(hash_res["bytes_hashed"], len(payload))
        self.assertEqual(hash_res["sha256"], expected_sha)

        # File mode verification (0600)
        mode = os.stat(target_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_read_to_stdout(self):
        """Verify read_to_stdout outputs exact byte sequence."""
        payload = b"Streamed contents test" * 1024
        target_path = os.path.join(self.test_dir, "read_test.bin")
        with open(target_path, "wb") as f:
            f.write(payload)

        with patch("sys.stdout.buffer.write", side_effect=lambda b: len(b)) as mock_stdout_write, \
             patch("sys.stdout.buffer.flush") as mock_flush:
            total = cognee_bounded_io.read_to_stdout(target_path)
            self.assertEqual(total, len(payload))
            written_bytes = b"".join([call.args[0] for call in mock_stdout_write.call_args_list])
            self.assertEqual(written_bytes, payload)

    def test_write_transient_enomem_retry_success(self):
        """Verify transient ENOMEM retries and successfully completes without double-hashing."""
        payload = b"A" * 1000
        target_path = os.path.join(self.test_dir, "retry_enomem.bin")

        real_pwrite = os.pwrite
        calls = {"count": 0}

        def mock_pwrite(fd, data, offset):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise OSError(errno.ENOMEM, "Out of memory (simulated 9p transient error)")
            return real_pwrite(fd, data, offset)

        with patch("os.pwrite", side_effect=mock_pwrite), \
             patch("sys.stdin.buffer.read", side_effect=[payload, b""]):
            res = cognee_bounded_io.write_from_stdin(
                target_path,
                max_retries=3,
                initial_backoff=0.001
            )

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["bytes_written"], len(payload))
        self.assertEqual(res["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(calls["count"], 3)

    def test_write_exhausted_enomem_failure(self):
        """Verify failure when ENOMEM persists beyond max retries, preserving partial output."""
        payload = b"Partial data preserved"
        target_path = os.path.join(self.test_dir, "exhausted_enomem.bin")

        def mock_pwrite(fd, data, offset):
            raise OSError(errno.ENOMEM, "Persistent out of memory")

        with patch("os.pwrite", side_effect=mock_pwrite), \
             patch("sys.stdin.buffer.read", side_effect=[payload, b""]):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.write_from_stdin(
                    target_path,
                    max_retries=2,
                    initial_backoff=0.001
                )
            self.assertEqual(ctx.exception.errno, errno.ENOMEM)

        # Artifact must be preserved on disk, not unlinked!
        self.assertTrue(os.path.exists(target_path))

    def test_write_partial_pwrite_progress(self):
        """Verify partial pwrite advances offset correctly across chunks."""
        payload = b"1234567890" * 10  # 100 bytes
        target_path = os.path.join(self.test_dir, "partial_pwrite.bin")

        real_pwrite = os.pwrite
        def mock_pwrite(fd, data, offset):
            # Write at most 17 bytes per call
            to_write = data[:17]
            return real_pwrite(fd, to_write, offset)

        with patch("os.pwrite", side_effect=mock_pwrite), \
             patch("sys.stdin.buffer.read", side_effect=[payload, b""]):
            res = cognee_bounded_io.write_from_stdin(target_path)

        self.assertEqual(res["bytes_written"], 100)
        with open(target_path, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_zero_write_raises_eio(self):
        """Verify zero-progress write immediately raises EIO."""
        payload = b"Some data"
        target_path = os.path.join(self.test_dir, "zero_write.bin")

        with patch("os.pwrite", return_value=0), \
             patch("sys.stdin.buffer.read", side_effect=[payload, b""]):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.write_from_stdin(target_path)
            self.assertEqual(ctx.exception.errno, errno.EIO)

    def test_fsync_failure(self):
        """Verify fsync failure propagates and leaves no false success report."""
        payload = b"Data before sync fail"
        target_path = os.path.join(self.test_dir, "fsync_fail.bin")

        with patch("os.fsync", side_effect=OSError(errno.EIO, "Sync I/O error")), \
             patch("sys.stdin.buffer.read", side_effect=[payload, b""]):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.write_from_stdin(target_path)
            self.assertEqual(ctx.exception.errno, errno.EIO)

    def test_hash_transient_enomem_retry(self):
        """Verify read/hash handles transient ENOMEM via pread and recovers."""
        payload = b"Hash test with pread retry"
        target_path = os.path.join(self.test_dir, "pread_retry.bin")
        with open(target_path, "wb") as f:
            f.write(payload)

        real_pread = os.pread
        calls = {"count": 0}

        def mock_pread(fd, count, offset):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError(errno.ENOMEM, "Transient ENOMEM on read")
            return real_pread(fd, count, offset)

        with patch("os.pread", side_effect=mock_pread):
            res = cognee_bounded_io.hash_file(
                target_path,
                max_retries=2,
                initial_backoff=0.001
            )

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(calls["count"], 4)

    # --- NEW TESTS ADDRESSING HARDENING REQUIREMENTS ---

    def test_exclusive_creation_no_silent_truncation(self):
        """Verify existing file causes FileExistsError / EEXIST rather than silent truncation."""
        target_path = os.path.join(self.test_dir, "existing_file.bin")
        with open(target_path, "wb") as f:
            f.write(b"pre-existing content that must not be clobbered")

        with self.assertRaises(FileExistsError):
            cognee_bounded_io.write_from_stdin(target_path)

        with open(target_path, "rb") as f:
            self.assertEqual(f.read(), b"pre-existing content that must not be clobbered")

    def test_fail_closed_if_fchmod_fails(self):
        """Verify write fails closed (raises OSError) if fchmod cannot enforce requested mode."""
        target_path = os.path.join(self.test_dir, "fchmod_fail.bin")

        with patch("os.fchmod", side_effect=OSError(errno.EPERM, "Operation not permitted")), \
             patch("sys.stdin.buffer.read", side_effect=[b"sample", b""]):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.write_from_stdin(target_path)
            self.assertEqual(ctx.exception.errno, errno.EPERM)

    def test_monotonic_deadline_timeout(self):
        """Verify retry deadline stops retrying when deadline is exceeded even if max_retries remain."""
        target_path = os.path.join(self.test_dir, "deadline_timeout.bin")

        with patch("os.pwrite", side_effect=OSError(errno.ENOMEM, "ENOMEM")), \
             patch("sys.stdin.buffer.read", side_effect=[b"sample", b""]):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.write_from_stdin(
                    target_path,
                    max_retries=1000,
                    initial_backoff=0.05,
                    retry_deadline=0.01  # very short deadline
                )
            self.assertEqual(ctx.exception.errno, errno.ENOMEM)
            self.assertIn("Exceeded stall retry deadline", str(ctx.exception))

    def test_read_short_pread_handled_properly(self):
        """Verify short preads are repeated until requested count or EOF."""
        payload = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 100  # 2600 bytes
        target_path = os.path.join(self.test_dir, "short_pread.bin")
        with open(target_path, "wb") as f:
            f.write(payload)

        real_pread = os.pread
        def mock_short_pread(fd, count, offset):
            # Return at most 13 bytes per pread call
            return real_pread(fd, min(count, 13), offset)

        with patch("os.pread", side_effect=mock_short_pread):
            res = cognee_bounded_io.hash_file(target_path)

        self.assertEqual(res["bytes_hashed"], len(payload))
        self.assertEqual(res["sha256"], hashlib.sha256(payload).hexdigest())

    def test_read_permanent_enomem_fails(self):
        """Verify persistent ENOMEM on read raises OSError and does not infinite loop."""
        target_path = os.path.join(self.test_dir, "read_enomem.bin")
        with open(target_path, "wb") as f:
            f.write(b"data to read")

        with patch("os.pread", side_effect=OSError(errno.ENOMEM, "Persistent read ENOMEM")):
            with self.assertRaises(OSError) as ctx:
                cognee_bounded_io.hash_file(target_path, max_retries=2, initial_backoff=0.001)
            self.assertEqual(ctx.exception.errno, errno.ENOMEM)

    def test_robust_stdout_write_handling(self):
        """Verify robust stdout writing handles short writes, None, and zero writes."""
        payload = b"Robust stdout test data" * 10
        target_path = os.path.join(self.test_dir, "robust_stdout.bin")
        with open(target_path, "wb") as f:
            f.write(payload)

        # Mock stdout write to return short writes (e.g. 5 bytes at a time)
        written_chunks = []
        def mock_write(b):
            part = b[:5]
            written_chunks.append(part)
            return len(part)

        with patch("sys.stdout.buffer.write", side_effect=mock_write), \
             patch("sys.stdout.buffer.flush"):
            total = cognee_bounded_io.read_to_stdout(target_path)

        self.assertEqual(total, len(payload))
        self.assertEqual(b"".join(written_chunks), payload)

    def test_cli_global_options_before_subcommand(self):
        """Verify CLI contract requires/supports global options BEFORE subcommand."""
        script = os.path.join(SCRIPTS_DIR, "cognee_bounded_io.py")
        out_file = os.path.join(self.test_dir, "cli_contract.bin")
        data = b"Testing global options before subcommand\n"

        # Global options BEFORE subcommand
        cmd = [
            sys.executable, script,
            "--max-retries", "3",
            "--retry-deadline", "15.0",
            "--initial-backoff", "0.01",
            "write",
            "--output", out_file
        ]
        p = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        res = json.loads(p.stdout.decode())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["bytes_written"], len(data))

        # CLI hash with global option before subcommand
        p_hash = subprocess.run(
            [sys.executable, script, "--max-retries", "2", "hash", "--path", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        res_hash = json.loads(p_hash.stdout.decode())
        self.assertEqual(res_hash["status"], "ok")
        self.assertEqual(res_hash["sha256"], res["sha256"])

        # CLI read with global option before subcommand
        p_read = subprocess.run(
            [sys.executable, script, "--retry-deadline", "10.0", "read", "--path", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        self.assertEqual(p_read.stdout, data)

    def test_cli_positive_finite_argument_validation(self):
        """Verify CLI rejects negative or invalid options with non-zero exit."""
        script = os.path.join(SCRIPTS_DIR, "cognee_bounded_io.py")
        out_file = os.path.join(self.test_dir, "cli_val.bin")

        # Negative retry-deadline
        p = subprocess.run(
            [sys.executable, script, "--retry-deadline", "-5.0", "write", "--output", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        self.assertNotEqual(p.returncode, 0)

        # Negative max-retries
        p = subprocess.run(
            [sys.executable, script, "--max-retries", "-1", "write", "--output", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        self.assertNotEqual(p.returncode, 0)

    def test_cli_subcommands_e2e(self):
        """Run CLI invocations to verify contract, exit codes, and JSON outputs."""
        script = os.path.join(SCRIPTS_DIR, "cognee_bounded_io.py")
        out_file = os.path.join(self.test_dir, "cli_test.bin")
        data = b"Command line contract test content\n" * 50

        # CLI write
        p_write = subprocess.run(
            [sys.executable, script, "write", "--output", out_file],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        res_write = json.loads(p_write.stdout.decode())
        self.assertEqual(res_write["status"], "ok")
        self.assertEqual(res_write["bytes_written"], len(data))
        self.assertEqual(res_write["sha256"], hashlib.sha256(data).hexdigest())

        # CLI hash
        p_hash = subprocess.run(
            [sys.executable, script, "hash", "--path", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        res_hash = json.loads(p_hash.stdout.decode())
        self.assertEqual(res_hash["status"], "ok")
        self.assertEqual(res_hash["sha256"], res_write["sha256"])

        # CLI read
        p_read = subprocess.run(
            [sys.executable, script, "read", "--path", out_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        self.assertEqual(p_read.stdout, data)

        # CLI failure mode on non-existent file
        p_err = subprocess.run(
            [sys.executable, script, "hash", "--path", "/nonexistent/path/for/test"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        self.assertNotEqual(p_err.returncode, 0)
        err_res = json.loads(p_err.stderr.decode())
        self.assertEqual(err_res["status"], "error")


if __name__ == "__main__":
    unittest.main()
