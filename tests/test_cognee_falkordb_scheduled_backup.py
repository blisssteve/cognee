#!/usr/bin/env python3
"""Safety and fake-runtime tests for the FalkorDB-native backup workflow.

These tests never stop containers, write databases, upload files, or delete live resources.
Retention/secret assertions operate only on in-memory fakes and temporary directories.
"""
from __future__ import annotations

import gc
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import warnings
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BACKUP = REPO / "scripts" / "cognee_falkordb_scheduled_backup.sh"
RESTORE = REPO / "scripts" / "cognee_falkordb_restore_verify.sh"
DRIVE = REPO / "scripts" / "cognee_backup_drive.py"
CRON = REPO / "scripts" / "cognee_falkordb_backup_cron.sh"
COMPOSE = REPO / "docker-compose.yml"

CANONICAL_VOLUME = "cognee_falkordb_data"
CANONICAL_COMPOSE_VOLUME = "falkordb_data"
CANONICAL_COMPOSE_PROJECT = "cognee"
SECRET_COLUMNS = {
    "vector_database_url",
    "graph_database_url",
    "vector_database_key",
    "graph_database_key",
    "vector_database_connection_info",
    "graph_database_connection_info",
}


def _drive_member_bytes() -> dict[str, bytes]:
    """Bytes for every allowlisted member except SHA256SUMS (built separately)."""
    return {
        "manifest.json": b'{"backup_schema_version":1}',
        "postgres/cognee_db.dump": b"PGDMP-custom-format-no-row-data",
        "falkor/falkor-data.tar.gz": b"\x1f\x8b\x08\x00inner-falkor-bytes",
        "receipts/postgres_counts.tsv": b"database_size_bytes\t1\ntable:datasets\t1\n",
        "receipts/dataset_mappings.tsv": b"d1\tu1\tvdb\tgdb\tpgvector\tfalkor\tgh\tvh\t1.0\trev1\n",
        "receipts/falkor_graph_counts.tsv": b"g1\t1\t1\n",
        "receipts/falkor_graph_counts_post.tsv": b"g1\t1\t1\n",
        "receipts/services_pre.tsv": b"cognee\ttrue\n",
        "receipts/services_post.tsv": b"cognee\ttrue\n",
        "receipts/images.tsv": b"postgres\tpg:16\tsha256:pg\nfalkordb\tfalkor:7\tsha256:fk\n",
        "receipts/pg_restore.list": b";\n",
        "receipts/falkor_persistence.tsv": b"lastsave_before\t1\n",
        "receipts/falkor_source.sha256": b"0000000000000000000000000000000000000000000000000000000000000000  ./dump.rdb\n",
        "receipts/falkor_archive.sha256": b"0000000000000000000000000000000000000000000000000000000000000000  ./dump.rdb\n",
        "receipts/postgres_version.txt": b"pg_dump (PostgreSQL) 16.4\n",
        "receipts/falkor_version.txt": b"redis_version=7.4\n",
    }


def _build_run_dir(root: Path, members: dict[str, bytes]) -> None:
    """Write every (relative path -> bytes) member under root (bare relative paths)."""
    for rel, data in members.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _write_sha256sums(root: Path, members: dict[str, bytes]) -> None:
    """Write SHA256SUMS covering every member (bare names, two-space sha256sum format)."""
    lines = [
        f"{hashlib.sha256(members[name]).hexdigest()}  {name}" for name in sorted(members)
    ]
    (root / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _package(root: Path, archive: Path, extra: list[tuple[str, str, bytes]] | None = None) -> Path:
    """Tar the run dir with bare relative member names + no directory entries, mirroring the
    shell packaging (Blocker 2). ``extra`` adds adversarial members: (name, kind, bytes)
    where kind in {file, symlink, abs, dotdot}."""
    with tarfile.open(archive, "w:gz") as tf:
        for p in sorted((p for p in root.rglob("*") if p.is_file()),
                        key=lambda q: str(q.relative_to(root))):
            tf.add(p, arcname=str(p.relative_to(root)))
        for name, kind, data in (extra or []):
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                info.size = 0
                tf.addfile(info)
                continue
            if kind == "abs":
                info.name = "/abs/secret"
            elif kind == "dotdot":
                info.name = "../escape"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return archive


def _load_drive_module():
    spec = importlib.util.spec_from_file_location("cognee_backup_drive", DRIVE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ShellTestCase(unittest.TestCase):
    def run_bash(self, body: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        merged = os.environ.copy()
        if env:
            merged.update(env)
        return subprocess.run(
            ["bash", "-c", body], capture_output=True, text=True, check=False, env=merged
        )


class TestScheduledBackupStatic(ShellTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.backup = BACKUP.read_text(encoding="utf-8")
        cls.restore = RESTORE.read_text(encoding="utf-8")

    def test_bash_syntax(self) -> None:
        for script in (BACKUP, RESTORE):
            with self.subTest(script=script.name):
                proc = subprocess.run(
                    ["bash", "-n", str(script)], capture_output=True, text=True, check=False
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_strict_private_fail_closed_defaults(self) -> None:
        self.assertIn("set -Eeuo pipefail", self.backup)
        self.assertIn("umask 077", self.backup)
        self.assertIn("flock -n", self.backup)
        self.assertIn("RECOVERY_FAILED_EXIT=70", self.backup)
        self.assertIn('MODE="dry-run"', self.backup)
        self.assertIn("check_disk_space", self.backup)

    # --- Blocker 1: canonical Compose-declared Falkor volume identity ---
    def test_canonical_volume_identity_enforced(self) -> None:
        self.assertIn("EXPECTED_FALKOR_VOLUME", self.backup)
        self.assertIn(CANONICAL_VOLUME, self.backup)
        self.assertIn("com.docker.compose.volume", self.backup)
        # Anonymous (64-hex) and noncanonical writable mounts must be rejected.
        self.assertIn("anonymous", self.backup.lower())

    # --- Blocker 2: secret-safe restorable PostgreSQL capture ---
    def test_dataset_database_data_excluded_from_custom_dump(self) -> None:
        self.assertIn("--exclude-table-data=public.dataset_database", self.backup)

    def test_falkor_archive_helper_writes_as_calling_user(self) -> None:
        self.assertIn('--user "$(id -u):$(id -g)"', self.backup)

    # --- Blocker 3: explicit persisted verified receipts ---
    def test_verified_receipts_persisted(self) -> None:
        self.assertIn("verified", self.backup)
        self.assertIn("verification_result", self.backup)

    # --- Blocker 9: writer scope allowlist ---
    def test_writer_detection_uses_allowlist_not_substring(self) -> None:
        for token in ("discover_writers", "COGNEE_WORKER_ALLOWLIST", "gray-street-cognify-worker"):
            self.assertIn(token, self.backup)

    # --- Blocker 10: process timeouts ---
    def test_synchronous_maintenance_has_timeouts(self) -> None:
        for label in ("PG_DUMP_TIMEOUT", "SAVE_TIMEOUT", "ARCHIVE_TIMEOUT", "CHECKSUM_TIMEOUT"):
            with self.subTest(label=label):
                self.assertIn(label, self.backup)
        self.assertIn("timeout", self.backup)

    def test_native_dump_save_and_bounded_counts(self) -> None:
        for token in (
            "pg_dump",
            "-Fc",
            "--no-owner",
            "--no-acl",
            "pg_restore -l",
            "GRAPH.LIST",
            "MATCH (n) RETURN count(n)",
            "MATCH ()-[r]->() RETURN count(r)",
            "SAVE",
            "rdb_last_bgsave_status:ok",
            "aof_enabled:1",
        ):
            self.assertIn(token, self.backup)
        self.assertNotIn("RETURN n,r", self.backup)
        self.assertNotIn("cognee.export", self.backup)

    def test_success_and_failure_restore_only_tracked_containers(self) -> None:
        self.assertIn("STOPPED_CONTAINERS", self.backup)
        self.assertIn("restore_stopped_containers", self.backup)
        self.assertIn("MAINTENANCE_RECOVERED=1", self.backup)
        self.assertIn('exit "${RECOVERY_FAILED_EXIT}"', self.backup)
        self.assertNotIn("docker compose down", self.backup)

    # --- Maintenance-coordination gap: docker-boot-reconciler revives exited
    # restart-policy writers every 5 minutes, so quiescence must be re-verified
    # AFTER the long pg_dump window and immediately before Falkor capture/SAVE.
    def test_writers_rechecked_after_pg_dump_before_falkor_save(self) -> None:
        run_apply = self.backup[self.backup.index("run_apply()"):]
        dump_pos = run_apply.index("pg_dump_and_verify")
        recheck_pos = run_apply.index("assert_writers_quiesced", dump_pos)
        save_pos = run_apply.index("force_falkor_save")
        self.assertLess(dump_pos, recheck_pos)
        self.assertLess(recheck_pos, save_pos)
        # Exactly two call sites in run_apply: once after stopping writers and
        # once after the pg_dump window (comment mentions do not count).
        calls = [ln for ln in run_apply.splitlines() if ln.strip() == "assert_writers_quiesced"]
        self.assertEqual(len(calls), 2)

    # --- Maintenance-coordination closure: the reconciler freeze sentinel ---
    def test_maintenance_sentinel_touched_before_first_writer_stop(self) -> None:
        run_apply = self.backup[self.backup.index("run_apply()"):]
        touch_pos = run_apply.index('touch "$MAINTENANCE_SENTINEL"')
        first_stop = run_apply.index("stop_container_tracked")
        self.assertLess(touch_pos, first_stop)
        touches = [ln for ln in run_apply.splitlines() if ln.strip() == 'touch "$MAINTENANCE_SENTINEL"']
        self.assertEqual(len(touches), 1)

    def test_maintenance_sentinel_default_path_is_overridable(self) -> None:
        self.assertIn(
            'MAINTENANCE_SENTINEL="${MAINTENANCE_SENTINEL:-$HOME/.cognee-backup-maintenance}"',
            self.backup,
        )

    def test_on_exit_removes_sentinel_unconditionally(self) -> None:
        on_exit = self.backup[self.backup.index("on_exit()") : self.backup.index("trap on_exit EXIT")]
        self.assertIn('rm -f "$MAINTENANCE_SENTINEL" 2>/dev/null || true', on_exit)
        # The removal must not be nested inside any conditional recovery branch:
        # indent level of the rm line equals the release_lock line (function body
        # top level), so every exit path removes it.
        rm_line = next(
            ln for ln in on_exit.splitlines() if ln.strip().startswith("rm -f \"$MAINTENANCE_SENTINEL\"")
        )
        release_line = next(ln for ln in on_exit.splitlines() if ln.strip() == "release_lock")
        self.assertEqual(len(rm_line) - len(rm_line.lstrip()), len(release_line) - len(release_line.lstrip()))

    def test_sentinel_released_after_writer_readiness_before_packaging(self) -> None:
        # infraops review: the reconciler freeze must not outlive the actual
        # maintenance window — OmniRoute stale-mount/Redis healing should not
        # be deferred through packaging/upload.
        run_apply = self.backup[self.backup.index("run_apply()"):]
        ready_pos = run_apply.index("wait_writers_ready")
        release_pos = run_apply.index('rm -f "$MAINTENANCE_SENTINEL"', ready_pos)
        post_states_pos = run_apply.index('record_service_states "$RUN_DIR/receipts/services_post.tsv"')
        manifest_pos = run_apply.index("write_manifest")
        self.assertLess(ready_pos, release_pos)
        self.assertLess(release_pos, post_states_pos)
        self.assertLess(post_states_pos, manifest_pos)
        # Exactly one release inside run_apply; on_exit removal is the fallback.
        releases = [
            ln for ln in run_apply.splitlines() if ln.strip() == 'rm -f "$MAINTENANCE_SENTINEL" 2>/dev/null || true'
        ]
        self.assertEqual(len(releases), 1)

    def test_no_secret_or_env_archive_patterns(self) -> None:
        combined = self.backup + self.restore
        self.assertNotRegex(combined, r"cp\s+[^\n]*\.env")
        self.assertNotRegex(combined, r"docker\s+inspect[^\n]*\.Config\.Env")
        self.assertNotRegex(combined, r"log[^\n]*(?:PASSWORD|REDIS_ARGS)")
        self.assertNotIn("--requirepass ${", combined)
        self.assertIn('--env-file "$env_file"', self.restore)
        self.assertNotRegex(self.restore, r"docker run[^\n]*-e REDIS_ARGS=")

    def test_forbidden_destructive_commands_absent_from_backup(self) -> None:
        code = "\n".join(
            line for line in self.backup.splitlines() if not line.lstrip().startswith("#")
        )
        forbidden = (
            r"\brm\s+-rf\b",
            r"\bDROP\s+DATABASE\b",
            r"\bTRUNCATE\b",
            r"\bdocker\s+volume\s+rm\b",
            r"\bdocker\s+system\s+prune\b",
            r"\bfind\b[^\n]*-delete",
            r"\brsync\b[^\n]*--delete",
        )
        for pattern in forbidden:
            with self.subTest(pattern=pattern):
                self.assertIsNone(re.search(pattern, code, re.IGNORECASE))

    # --- Blocker 5/6/7/8 restore-side static guards ---
    def test_restore_has_live_resource_guards_and_strict_integrity(self) -> None:
        for token in (
            "assert_disposable_name",
            "assert_owned_container",
            "assert_owned_volume",
            "seed_falkor_volume",
            "LIVE_FALKOR_VOLUME",
            "cognee-restore-verify-",
            "CREATED_CONTAINERS",
            "CREATED_VOLUMES",
            "127.0.0.1",
            "validate-manifest",
            "verify-falkor-inner",
            "verify-archive",
            "restore-dataset-projection",
            "pg_version_number",
            "REDIS_ARGS",
            "--requirepass",
        ):
            with self.subTest(token=token):
                self.assertIn(token, self.restore)
        self.assertNotIn("--volumes-from", self.restore)
        # Blocker 7: no shell checksum parser on the restore path.
        self.assertNotIn("sha256sum -c", self.restore)

    # --- Rehydrate: disposable connection rehydration wired into the restore flow ---
    def test_restore_rehydrates_connections_before_count_comparison(self) -> None:
        # After the safe projection insert, the disposable flow rehydrates every row's
        # secret columns from env (never argv) via the private psql pipe, then verifies
        # every row has nonempty provider-appropriate connection fields before the
        # unchanged 10-column receipt comparison.
        self.assertIn("rehydrate-dataset-connections", self.restore)
        self.assertIn("RESTORE_VECTOR_PASSWORD", self.restore)
        self.assertIn("RESTORE_GRAPH_PASSWORD", self.restore)
        # Secrets are read from env, not passed on the docker/python command line.
        self.assertIn('docker exec -i "$PG_CONTAINER" psql', self.restore)
        self.assertIn('--mappings "$WORK_DIR/receipts/dataset_mappings.tsv"', self.restore)
        # Fail-closed verification that every row has nonempty connection fields.
        self.assertIn("vector_database_connection_info", self.restore)
        self.assertIn("incomplete", self.restore)
        # The unchanged 10-column receipt comparison is still intact ...
        self.assertIn('cmp -s "$WORK_DIR/receipts/dataset_mappings.tsv"', self.restore)
        # ... and the rehydrate step precedes it (text unique to the comparison call site,
        # not the capture_pg_actual definition which is textually earlier).
        self.assertLess(
            self.restore.index("rehydrate-dataset-connections"),
            self.restore.index("dataset mappings differ"),
        )

    # --- Schema drift: count capture must enumerate, not hardcode table names ---
    def test_restore_pg_count_capture_enumerates_live_tables(self) -> None:
        # The drill's actual-count capture must mirror the backup's information_schema
        # enumeration. A hardcoded dataset_data probe (a table dropped when Cognee moved
        # to per-dataset UUID-named databases) errors under ON_ERROR_STOP and made the
        # first real drill fail after restore with "PostgreSQL logical/vector counts
        # differ" even though the restore itself was byte-correct.
        self.assertNotIn("for table in datasets dataset_database data dataset_data", self.restore)
        self.assertIn(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY 1",
            self.restore,
        )
        # Both capture sites (table rows and vector rows) use the same enumeration shape.
        self.assertEqual(self.restore.count("information_schema.tables"), 1)
        self.assertEqual(
            self.restore.count("information_schema.columns WHERE table_schema='public' "
                               "AND udt_name='vector'"),
            1,
        )

    # --- Graph count capture must mirror the backup receipt's 0/0 skip rule ---
    def test_restore_graph_capture_skips_empty_graphs_like_receipt(self) -> None:
        # The forced SAVE serializes empty graph keys (Cognee's default cognee_graph)
        # into dump.rdb; the backup receipt skips 0/0 graphs. Without the identical
        # skip rule here, the drill fails cmp on an extra line despite a byte-correct
        # restore (observed in the 2026-09-06 drill: receipt had 1 graph, restored
        # GRAPH.LIST had cognee_graph 0/0 + the canonical graph at 818/3295).
        self.assertIn("(( nodes == 0 && edges == 0 )) && continue", self.restore)
        # The skip happens after count validation and before the row is written.
        self.assertLess(
            self.restore.index("invalid restored graph count"),
            self.restore.index("(( nodes == 0 && edges == 0 )) && continue"),
        )

    # --- Blocker 4: Drive folder must not select first folder by name ---
    def test_drive_never_selects_first_folder_by_name(self) -> None:
        drive = DRIVE.read_text(encoding="utf-8")
        self.assertIn("resolve_folder_identity", drive)
        self.assertIn("--folder-id", drive)
        self.assertIsNone(re.search(r"folders\[0\]", drive))


class TestBackupFakeRuntime(ShellTestCase):
    # --- Blocker 1: canonical volume resolution ---
    def test_resolve_canonical_volume_succeeds(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{CANONICAL_VOLUME}|/var/lib/docker/volumes/canon/_data|true\\n'
    return 0
  fi
  if [[ "$1 $2" == "volume inspect" ]]; then
    printf '{CANONICAL_COMPOSE_VOLUME}|{CANONICAL_COMPOSE_PROJECT}\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
printf '%s\\n' "$FALKOR_VOLUME"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), CANONICAL_VOLUME)

    def test_resolve_rejects_anonymous_volume(self) -> None:
        anon = "a" * 64
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{anon}|/var/lib/docker/volumes/anon/_data|true\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("anonymous", proc.stderr.lower())

    def test_resolve_rejects_noncanonical_named_volume(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|some-other-volume|/var/lib/docker/volumes/other/_data|true\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_resolve_rejects_bind_mount(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'bind||/home/steve/falkor|true\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_expected_volume_env_overrides_canonical_for_tests(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
EXPECTED_FALKOR_VOLUME=runtime-falkor-volume
EXPECTED_FALKOR_COMPOSE_VOLUME=runtime-falkor-volume
EXPECTED_FALKOR_COMPOSE_PROJECT=test-project
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|runtime-falkor-volume|/data|true\\n'; return 0
  fi
  if [[ "$1 $2" == "volume inspect" ]]; then printf 'runtime-falkor-volume|test-project\\n'; return 0; fi
  return 0
}}
resolve_falkor_volume
printf '%s|%s\\n' "$FALKOR_VOLUME" "$FALKOR_VOLUME_SOURCE"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "runtime-falkor-volume|/data")

    # --- Blocker 1: defaults must match the verified production identity ---
    def test_defaults_match_verified_production_identity(self) -> None:
        """The in-script defaults must equal the live Compose volume/project.

        Guards against the stale cognee-main-recovery-* defaults ever being
        reintroduced: they would make an unadorned run refuse the real volume.
        """
        defaults = self.run_bash(
            f"""
source {BACKUP!s}
printf '%s|%s|%s\\n' \\
  "$EXPECTED_FALKOR_VOLUME" \\
  "$EXPECTED_FALKOR_COMPOSE_VOLUME" \\
  "$EXPECTED_FALKOR_COMPOSE_PROJECT"
"""
        )
        self.assertEqual(defaults.returncode, 0, defaults.stderr)
        self.assertEqual(
            defaults.stdout.strip(),
            f"{CANONICAL_VOLUME}|{CANONICAL_COMPOSE_VOLUME}|{CANONICAL_COMPOSE_PROJECT}",
        )
        self.assertNotIn("cognee-main-recovery", BACKUP.read_text(encoding="utf-8"))

    def test_defaults_agree_with_cron_wrapper(self) -> None:
        """The cron wrapper pins the same identity, so defaults and cron cannot drift."""
        cron = CRON.read_text(encoding="utf-8")
        self.assertIn(f'EXPECTED_FALKOR_VOLUME="{CANONICAL_VOLUME}"', cron)
        self.assertIn(f'EXPECTED_FALKOR_COMPOSE_VOLUME="{CANONICAL_COMPOSE_VOLUME}"', cron)
        self.assertIn(f'EXPECTED_FALKOR_COMPOSE_PROJECT="{CANONICAL_COMPOSE_PROJECT}"', cron)

    def test_defaults_agree_with_compose_declaration(self) -> None:
        """The Compose file really declares the compose volume/project we default to."""
        compose = COMPOSE.read_text(encoding="utf-8")
        lines = compose.splitlines()

        # The falkordb service mounts the Compose volume at the Falkor data path.
        self.assertTrue(
            any(
                line.strip() == f"- {CANONICAL_COMPOSE_VOLUME}:/var/lib/falkordb/data"
                for line in lines
            ),
            "Compose must mount the canonical volume at the Falkor data path",
        )

        # ...and the volume is declared as a top-level named volume (a bare
        # "  <name>:" line under volumes:, not a "volumes:" service key and not
        # a "- <name>:/path" mount entry).
        declared = [
            line
            for line in lines
            if line.strip() == f"{CANONICAL_COMPOSE_VOLUME}:" and line.startswith(" ")
        ]
        self.assertEqual(
            len(declared),
            1,
            "the canonical compose volume must be declared exactly once at top level",
        )

        # The container that owns the mount must be the canonical falkordb service.
        self.assertTrue(
            any(line.strip() == "container_name: cognee-falkordb" for line in lines),
            "Compose must declare the cognee-falkordb container",
        )

    def test_resolve_accepts_production_identity_via_defaults_only(self) -> None:
        """No EXPECTED_FALKOR_* env set: defaults alone must accept the real volume.

        This is the regression that the stale defaults would have failed.
        """
        proc = self.run_bash(
            f"""
run_env_minus_expectations() {{
  unset EXPECTED_FALKOR_VOLUME EXPECTED_FALKOR_COMPOSE_VOLUME EXPECTED_FALKOR_COMPOSE_PROJECT
  set -Eeuo pipefail
  source {BACKUP!s}
  docker() {{
    if [[ "$1 $2" == "inspect -f" ]]; then
      printf 'volume|{CANONICAL_VOLUME}|/var/lib/docker/volumes/cognee/_data|true\\n'
      return 0
    fi
    if [[ "$1 $2" == "volume inspect" ]]; then
      printf '{CANONICAL_COMPOSE_VOLUME}|{CANONICAL_COMPOSE_PROJECT}\\n'
      return 0
    fi
    return 0
  }}
  resolve_falkor_volume
  printf '%s|%s\\n' "$FALKOR_VOLUME" "$FALKOR_VOLUME_SOURCE"
}}
run_env_minus_expectations
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip(),
            f"{CANONICAL_VOLUME}|/var/lib/docker/volumes/cognee/_data",
        )

    def test_resolve_rejects_correct_volume_with_wrong_project_label(self) -> None:
        """Right volume name but a wrong Compose project label must still be refused."""
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{CANONICAL_VOLUME}|/var/lib/docker/volumes/cognee/_data|true\\n'
    return 0
  fi
  if [[ "$1 $2" == "volume inspect" ]]; then
    printf '{CANONICAL_COMPOSE_VOLUME}|cognee-main-recovery\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("compose volume/project labels", proc.stderr.lower())

    def test_resolve_rejects_correct_volume_with_wrong_compose_volume_label(self) -> None:
        """Right volume name but a wrong Compose volume label must still be refused."""
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{CANONICAL_VOLUME}|/var/lib/docker/volumes/cognee/_data|true\\n'
    return 0
  fi
  if [[ "$1 $2" == "volume inspect" ]]; then
    printf 'cognee-main-recovery-falkor-data|{CANONICAL_COMPOSE_PROJECT}\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("compose volume/project labels", proc.stderr.lower())

    def test_resolve_rejects_stale_recovery_volume(self) -> None:
        """The old cognee-main-recovery-falkor-data volume must no longer be accepted."""
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|cognee-main-recovery-falkor-data|/var/lib/docker/volumes/rec/_data|true\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertRegex(proc.stderr, r"not the canonical Compose-declared volume")

    def test_resolve_rejects_readonly_named_volume(self) -> None:
        """A correctly named volume mounted read-only is not a safe backup source."""
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{CANONICAL_VOLUME}|/var/lib/docker/volumes/cognee/_data|false\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not a writable named runtime volume", proc.stderr.lower())

    def test_resolve_rejects_anonymous_volume_named_like_canonical_case(self) -> None:
        """Anonymous volume rejection stays ahead of any name/label comparison."""
        anon = "0" * 64
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'volume|{anon}|/var/lib/docker/volumes/anon/_data|true\\n'
    return 0
  fi
  return 0
}}
resolve_falkor_volume
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("anonymous", proc.stderr.lower())

    # --- Blocker 9: writer scope allowlist ---
    def test_writer_detection_selects_allowlisted_and_rejects_substring_only(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
docker() {{
  if [[ "$1 $2" == "ps --format" ]]; then
    printf '%s\\n' cognee cognee-mcp gray-street-cognify-worker unrelated-worker some-cognify-tool cognee-falkordb postgres frontend
    return 0
  fi
  if [[ "$1" == inspect && "$2" == -f ]]; then
    local name="${{@: -1}}"
    case "$name" in
      cognee|gray-street-cognify-worker) printf 'cognee|cognee-cognee|sha256:api\\n' ;;
      cognee-mcp) printf 'cognee-mcp|cognee-cognee-mcp|sha256:mcp\\n' ;;
      *) printf 'other|other|sha256:other\\n' ;;
    esac
    return 0
  fi
  return 99
}}
discover_writers
printf '%s\\n' "${{WRITER_CONTAINERS[@]}}"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(), ["cognee", "cognee-mcp", "gray-street-cognify-worker"]
        )

    # --- Blocker 12: quiesce race ---
    def test_quiesce_race_detects_newly_appeared_writer(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
WRITER_CONTAINERS=(cognee)
# Simulate a writer that appeared during quiesce: the rescan finds it running.
discover_writers() {{ WRITER_CONTAINERS=(late-worker); }}
assert_writers_quiesced
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("late-worker", proc.stderr)

    def test_recovery_starts_only_tracked_containers_in_reverse(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
STOPPED_CONTAINERS=(api worker falkor)
start_container() {{ printf 'start:%s\\n' "$1"; }}
restore_stopped_containers
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["start:falkor", "start:worker", "start:api"])

    def test_successful_tracked_stop_returns_zero(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
state=running
container_running() {{
  if [[ "$state" == running ]]; then
    state=stopped
    return 0
  fi
  return 1
}}
docker() {{ return 0; }}
STOPPED_CONTAINERS=()
stop_container_tracked api
printf '%s\n' "${{STOPPED_CONTAINERS[*]}}"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "api")

    def test_start_container_is_idempotent_when_already_running(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
container_running() {{ return 0; }}
docker() {{ printf 'unexpected docker start\n'; return 1; }}
start_container falkor
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_wait_falkor_ready_retries_until_ping_succeeds(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
START_TIMEOUT_SECONDS=3
attempts=0
falkor_ping() {{
  attempts=$((attempts + 1))
  (( attempts >= 2 ))
}}
wait_falkor_ready
printf '%s\n' "$attempts"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "2")

    def test_recovery_failure_is_reported(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
STOPPED_CONTAINERS=(api worker)
start_container() {{ [[ "$1" != worker ]]; }}
if restore_stopped_containers; then exit 9; fi
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    # --- Blocker 11: recovery readiness exit 70 ---
    def test_recovery_failure_uses_exit_70(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
MODE=apply
STOPPED_CONTAINERS=(api)
start_container() {{ return 1; }}
release_lock() {{ :; }}
set +e
false
on_exit
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)

    def test_post_restart_ping_failure_uses_exit_70(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
MODE=apply
STOPPED_CONTAINERS=(falkor)
start_container() {{ return 0; }}
falkor_ping() {{ return 1; }}
release_lock() {{ :; }}
start_container falkor || recovery_die restart
falkor_ping || recovery_die "authenticated FalkorDB PING failed after restart"
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)
        self.assertIn("PING failed", proc.stderr)

    def test_post_restart_count_failure_uses_exit_70(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
MODE=apply
STOPPED_CONTAINERS=(falkor)
start_container() {{ return 0; }}
falkor_cli() {{
  if [[ "$1" == GRAPH.LIST ]]; then printf 'graph-1\\n'; return 0; fi
  printf 'header\\nnot-a-count\\n'; return 0
}}
release_lock() {{ :; }}
capture_graph_counts /tmp/unused || recovery_die "post-restart Falkor graph count verification failed"
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)
        self.assertIn("graph count verification failed", proc.stderr)

    def test_ordinary_backup_failure_preserves_original_status_after_recovery(self) -> None:
        proc = self.run_bash(
            f"""
source {BACKUP!s}
MODE=apply
STOPPED_CONTAINERS=(api)
start_container() {{ return 0; }}
release_lock() {{ :; }}
set +e
(exit 23)
on_exit
"""
        )
        self.assertEqual(proc.returncode, 23, proc.stderr)

    def test_lock_is_exclusive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="backup-lock-test-") as td:
            lock = Path(td) / "lock"
            first = subprocess.Popen(
                ["flock", str(lock), "sleep", "2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                proc = self.run_bash(
                    f"source {BACKUP!s}; BACKUP_ROOT={td!s}; LOCK_FILE={lock!s}; acquire_lock"
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("another backup holds lock", proc.stderr)
            finally:
                first.terminate()
                first.wait(timeout=5)

    def test_fake_capture_package_and_receipts_exclude_seeded_database_canary(self) -> None:
        canary = b"CANARY_DATABASE_CONNECTION_SECRET"
        with tempfile.TemporaryDirectory(prefix="fake-capture-") as td:
            root = Path(td) / "run"
            (root / "postgres").mkdir(parents=True)
            (root / "receipts").mkdir()
            (root / "falkor").mkdir()
            argv_log = Path(td) / "argv.log"
            proc = self.run_bash(
                f"""
source {BACKUP!s}
RUN_DIR={root!s}
RAW_DATABASE_CANARY={canary.decode()!r}
ARGV_LOG={argv_log!s}
timeout() {{ shift; "$@"; }}
docker() {{
  printf '%q ' "$@" >>"$ARGV_LOG"; printf '\\n' >>"$ARGV_LOG"
  args="$*"
  if [[ "$args" == *"pg_dump "* ]]; then
    [[ "$args" == *"--exclude-table-data=public.dataset_database"* ]] || return 91
    printf 'PGDMP-secret-table-data-excluded'; return 0
  fi
  if [[ "$args" == *"pg_restore -l"* ]]; then printf '; fake list\\n'; return 0; fi
  if [[ "$args" == *"SELECT dataset_id, owner_id"* ]]; then
    [[ "$args" != *"database_url"* && "$args" != *"database_key"* \
       && "$args" != *"connection_info"* ]] || return 92
    printf 'd1\\tu1\\tvdb\\tgdb\\tpgvector\\tfalkor\\tgh\\tvh\\t1.2\\trev\\n'; return 0
  fi
  if [[ "$args" == *"SELECT DISTINCT table_name"* ]]; then return 0; fi
  if [[ "$args" == *"psql "* ]]; then printf '1\\n'; return 0; fi
  return 99
}}
capture_pg_receipts "$RUN_DIR/receipts"
pg_dump_and_verify
"""
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            generated = {
                str(path.relative_to(root)): path.read_bytes()
                for path in root.rglob("*")
                if path.is_file()
            }
            self.assertIn("postgres/cognee_db.dump", generated)
            self.assertIn("receipts/dataset_mappings.tsv", generated)
            members = _drive_member_bytes()
            members.update(generated)
            _build_run_dir(root, members)
            _write_sha256sums(root, members)
            archive = Path(td) / "cognee-falkordb-backup-20260724T000000Z-1.tar.gz"
            _package(root, archive)
            receipt = json.dumps(
                {
                    "verification_result": "verified_local",
                    "archive": archive.name,
                    "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                    "size": archive.stat().st_size,
                }
            ).encode()

            scanned = [argv_log.read_bytes(), receipt]
            with tarfile.open(archive, "r:gz") as tf:
                for member in tf.getmembers():
                    extracted = tf.extractfile(member)
                    self.assertIsNotNone(extracted)
                    scanned.append(extracted.read())  # type: ignore[union-attr]
            for blob in scanned:
                self.assertNotIn(canary, blob)


    # --- Maintenance-coordination closure: sentinel lifecycle in on_exit ---
    def test_on_exit_removes_sentinel_on_clean_apply_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel"
            proc = self.run_bash(
                f"""
source {BACKUP!s}
trap - EXIT
MODE=apply
MAINTENANCE_SENTINEL='{sentinel}'
STOPPED_CONTAINERS=()
touch "$MAINTENANCE_SENTINEL"
( true; on_exit )
printf 'rc=%s exists=%s\\n' "$?" "$([[ -e "$MAINTENANCE_SENTINEL" ]] && printf yes || printf no)"
"""
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("rc=0 exists=no", proc.stdout)

    def test_on_exit_removes_sentinel_even_on_recovery_failure_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel"
            proc = self.run_bash(
                f"""
source {BACKUP!s}
trap - EXIT
MODE=apply
MAINTENANCE_SENTINEL='{sentinel}'
STOPPED_CONTAINERS=()
RECOVERY_FAILURE_SEEN=1
touch "$MAINTENANCE_SENTINEL"
( on_exit ) || true
printf 'exists=%s\\n' "$([[ -e "$MAINTENANCE_SENTINEL" ]] && printf yes || printf no)"
"""
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("exists=no", proc.stdout)


class TestReconcilerMaintenanceSentinel(ShellTestCase):
    """The host reconciler must skip revival while a fresh backup sentinel exists.

    docker-boot-reconciler.sh lives outside the repo, so these tests skip when
    it is absent (e.g. CI). The reconciler resolves docker via DOCKERCMD
    (env-overridable, default /usr/bin/docker), so every test exports
    DOCKERCMD to a shim — no invocation reaches the real docker binary. The
    fresh-sentinel case must exit before any docker call (failing shim);
    the stale-sentinel case runs fully against a permissive no-op shim.
    """

    RECONCILER = Path.home() / ".local" / "bin" / "docker-boot-reconciler.sh"

    def _run_reconciler(self, sentinel: Path, docker_shim: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            shim_dir = Path(tmp) / "bin"
            shim_dir.mkdir()
            (shim_dir / "docker").write_text(docker_shim, encoding="utf-8")
            (shim_dir / "docker").chmod(0o755)
            return self.run_bash(
                f"""
export DOCKERCMD="{shim_dir}/docker"
export COGNEE_BACKUP_MAINTENANCE_SENTINEL='{sentinel}'
"{self.RECONCILER}"
""",
            )

    @unittest.skipUnless(RECONCILER.is_file(), "host docker-boot-reconciler.sh not present")
    def test_fresh_sentinel_skips_before_any_docker_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel"
            sentinel.touch()
            proc = self._run_reconciler(
                sentinel,
                "#!/usr/bin/env bash\necho DOCKER-CALLED >&2\nexit 42\n",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("maintenance sentinel active", proc.stdout)
            self.assertNotIn("DOCKER-CALLED", proc.stderr)

    @unittest.skipUnless(RECONCILER.is_file(), "host docker-boot-reconciler.sh not present")
    def test_stale_sentinel_is_ignored_and_run_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel"
            sentinel.touch()
            # Age the sentinel past the 120-minute staleness bound.
            import time

            stale = time.time() - 7200 - 60
            os.utime(sentinel, (stale, stale))
            proc = self._run_reconciler(
                sentinel,
                "#!/usr/bin/env bash\nexit 0\n",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("stale maintenance sentinel", proc.stdout)
            self.assertIn("reconcile complete", proc.stdout)

    @unittest.skipUnless(RECONCILER.is_file(), "host docker-boot-reconciler.sh not present")
    def test_guard_precedes_every_docker_invocation_in_source(self) -> None:
        src = self.RECONCILER.read_text(encoding="utf-8")
        guard_pos = src.index("MAINTENANCE_SENTINEL=")
        first_docker = min(
            pos
            for pos in (src.find('"$DOCKERCMD"'), src.find("$DOCKERCMD "))
            if pos != -1
        )
        self.assertLess(guard_pos, first_docker)
        self.assertIn("-mmin -120", src)


class TestRestoreFakeRuntime(ShellTestCase):
    # --- Blocker 5: semantic Postgres version compare ---
    def test_pg_version_number_extracts_semver(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
printf '%s\\n' "$(pg_version_number 'pg_dump (PostgreSQL) 16.4')"
printf '%s\\n' "$(pg_version_number 'pg_restore (PostgreSQL) 16.4')"
"""
        )
        a, b = proc.stdout.splitlines()
        self.assertEqual(a, "16.4")
        self.assertEqual(b, "16.4")
        self.assertEqual(a, b)

    def test_pg_version_number_handles_differing_majors(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
printf '%s\\n' "$(pg_version_number 'pg_dump (PostgreSQL) 15.10')"
"""
        )
        self.assertEqual(proc.stdout.strip(), "15.10")

    # --- Blocker 8: cleanup failure fails the drill ---
    def test_cleanup_failure_fails_drill(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=x
CREATED_CONTAINERS=(cognee-restore-verify-falkor-x)
CREATED_CONTAINER_IDS[cognee-restore-verify-falkor-x]=cid
CREATED_CONTAINER_TOKENS[cognee-restore-verify-falkor-x]=token
CREATED_VOLUMES=()
LIVE_FALKOR_VOLUME=live
WORK_DIR=""
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'cid|/cognee-restore-verify-falkor-x|x|token\\n'; return 0
  fi
  if [[ "$1" == rm ]]; then echo "rm failed" >&2; return 1; fi
  return 0
}}
on_exit
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)

    def test_authentication_rejects_unauthenticated_before_authenticated_ping(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
events=$(mktemp)
run_bounded() {{ printf 'unauth\\n' >>"$events"; printf 'NOAUTH Authentication required.\\n'; }}
wait_falkor() {{ printf 'auth\\n' >>"$events"; return 0; }}
verify_falkor_auth
cat "$events"
unlink "$events"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["unauth", "auth"])

    def test_authentication_fails_on_missing_noauth_or_bad_authenticated_ping(self) -> None:
        cases = (("PONG", 0), ("NOAUTH Authentication required.", 1))
        for unauth, auth_rc in cases:
            with self.subTest(unauth=unauth, auth_rc=auth_rc):
                proc = self.run_bash(
                    f"""
source {RESTORE!s}
run_bounded() {{ printf '%s\\n' {unauth!r}; }}
wait_falkor() {{ return {auth_rc}; }}
verify_falkor_auth
"""
                )
                self.assertNotEqual(proc.returncode, 0)

    def test_ephemeral_falkor_secret_absent_from_argv_logs_and_files_after_start(self) -> None:
        secret = "CANARY_EPHEMERAL_FALKOR_SECRET"
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=run-1
WORK_DIR=$(mktemp -d)
FALKOR_CONTAINER=cognee-restore-verify-falkor-run-1
FALKOR_VOLUME=cognee-restore-verify-falkordata-run-1
FALKOR_IMAGE=falkor:7
argv_log="$WORK_DIR/argv.log"
docker() {{
  if [[ "$1" == run ]]; then
    printf '%q ' "$@" >"$argv_log"; printf '\\n' >>"$argv_log"
    env_path=""
    while [[ $# -gt 0 ]]; do
      [[ "$1" == --env-file ]] && {{ shift; env_path="$1"; }}
      shift || true
    done
    [[ -n "$env_path" && "$(stat -c %a "$env_path")" == 600 ]] || return 9
    grep -q {secret!r} "$env_path" || return 10
    printf 'cid\\n'; return 0
  fi
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'cid|/%s|%s|token\\n' "$FALKOR_CONTAINER" "$RESOURCE_ID"; return 0
  fi
  if [[ "$1 $2" == "rm -f" ]]; then return 0; fi
  return 1
}}
start_disposable_falkor {secret!r} token
test ! -e "$WORK_DIR/.falkor-runtime.env"
! grep -q {secret!r} "$argv_log"
cat "$argv_log"
find "$WORK_DIR" -type f -exec unlink {{}} \\;
rmdir "$WORK_DIR"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn(secret, proc.stdout + proc.stderr)
        self.assertIn("--env-file", proc.stdout)


class TestDriveHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_drive_module()

    # --- Blocker 2: secret-safe sanitizer ---
    def test_safe_columns_exclude_secrets(self) -> None:
        safe = set(self.module.DATASET_DATABASE_SAFE_COLUMNS)
        self.assertTrue(SECRET_COLUMNS.isdisjoint(safe))
        for required in ("dataset_id", "vector_database_provider", "graph_database_name"):
            self.assertIn(required, safe)

    def test_sanitize_strips_canary_keeps_nonsecret(self) -> None:
        rows = [
            {
                "dataset_id": "d1",
                "owner_id": "u1",
                "vector_database_name": "vdb",
                "graph_database_name": "gdb",
                "vector_database_provider": "pgvector",
                "graph_database_provider": "falkor",
                "graph_dataset_database_handler": "gh",
                "vector_dataset_database_handler": "vh",
                "vector_database_key": "CANARY_KEY_TOKEN",
                "graph_database_url": "postgres://user:CANARY_PASS@host/db",
                "vector_database_connection_info": {"token": "CANARY_CONN_TOKEN"},
            }
        ]
        sanitized = self.module.sanitize_dataset_database_rows(rows)
        blob = json.dumps(sanitized)
        self.assertNotIn("CANARY", blob)
        self.assertEqual(sanitized[0]["vector_database_provider"], "pgvector")
        self.assertEqual(sanitized[0]["graph_database_name"], "gdb")
        self.assertNotIn("vector_database_key", sanitized[0])

    # --- Blocker 2: canary absent from generated fake archive/receipt ---
    def test_canary_absent_from_generated_fake_archive_and_receipt(self) -> None:
        sanitized = self.module.sanitize_dataset_database_rows(
            [
                {
                    "dataset_id": "d1",
                    "vector_database_provider": "pgvector",
                    "graph_database_name": "gdb",
                    "vector_database_key": "CANARY_ARCHIVE_TOKEN",
                    "graph_database_url": "postgres://CANARY_URL_CREDS@host",
                }
            ]
        )
        with tempfile.TemporaryDirectory(prefix="canary-archive-") as td:
            root = Path(td)
            (root / "postgres").mkdir()
            (root / "receipts").mkdir()
            (root / "falkor").mkdir()
            # The custom dump excludes dataset_database table data, so the dump
            # artifact carries no row payloads (and therefore no canary).
            (root / "postgres" / "cognee_db.dump").write_bytes(b"PGDMP-custom-format-no-row-data")
            (root / "falkor" / "falkor-data.tar.gz").write_bytes(b"\x1f\x8b\x08\x00")
            mapping = "".join(
                f"{row.get('dataset_id','')}\t{row.get('vector_database_provider','')}\t{row.get('graph_database_name','')}\n"
                for row in sanitized
            )
            (root / "receipts" / "dataset_mappings.tsv").write_text(mapping)
            manifest = {"backup_schema_version": 1, "configuration": {"credentials_archived": False}}
            (root / "manifest.json").write_text(json.dumps(manifest))
            archive = root / "cognee-falkordb-backup-20260724T000000Z-1.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                for path in sorted(root.rglob("*")):
                    if path.is_file() and path != archive:
                        tf.add(path, arcname=str(path.relative_to(root)))

            # Receipt mirrors the sanitized projection only.
            receipt = {"verification_result": "verified_local", "rows": sanitized}
            receipt_blob = json.dumps(receipt)

            for blob in (archive.read_bytes(), receipt_blob.encode(), mapping.encode()):
                self.assertNotIn(b"CANARY", blob)
            # Nonsecret rows survive into the (decompressed) archive -> restorable.
            with tarfile.open(archive, "r:gz") as tf:
                restored_mapping = tf.extractfile("receipts/dataset_mappings.tsv").read()
            self.assertIn(b"pgvector", restored_mapping)

    # --- Blocker 3: trust-based local retention ---
    def test_local_retention_protects_newest_verified_ignores_mtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="local-retention-") as td:
            root = Path(td)
            old = root / "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
            newest = root / "cognee-falkordb-backup-20260724T000000Z-2.tar.gz"
            corrupt = root / "cognee-falkordb-backup-20260601T000000Z-3.tar.gz"
            manual = root / "cognee-falkordb-backup-20260801T000000Z-9.tar.gz"
            for path in (old, newest, corrupt, manual):
                path.write_text("x", encoding="utf-8")
            # Forge a newer mtime on the manual/unverified object to try to displace.
            os.utime(manual, (2e9, 2e9))
            os.utime(newest, (1e9, 1e9))
            os.utime(old, (1, 1))
            digest_x = hashlib.sha256(b"x").hexdigest()

            def receipt(name, created):
                return {"verification_result": "verified", "archive": name,
                        "archive_sha256": digest_x, "size": 1, "created_utc": created}

            verified = {
                old.name: receipt(old.name, "2026-01-01T00:00:00Z"),
                newest.name: receipt(newest.name, "2026-07-24T00:00:00Z"),
                corrupt.name: {"verification_result": "corrupt"},
                # manual has NO receipt (untrusted).
            }
            selected = self.module.select_local_prune_paths(
                root,
                cutoff_epoch=datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp(),
                current_path=newest,
                verified=verified,
            )
            # Only the old verified-and-expired file is pruned; newest verified is protected,
            # and the newer-mtime unverified manual object cannot displace it.
            self.assertEqual([p.name for p in selected], [old.name])
            self.assertNotIn(manual.name, [p.name for p in selected])
            self.assertNotIn(newest.name, [p.name for p in selected])

    def test_local_retention_corrupt_receipt_does_not_displace_newest(self) -> None:
        # Blocker 6: a receipt whose digest/size do not match the local archive is untrusted,
        # so it cannot protect itself or displace the newest verified file.
        with tempfile.TemporaryDirectory(prefix="local-corrupt-") as td:
            root = Path(td)
            newest = root / "cognee-falkordb-backup-20260724T000000Z-2.tar.gz"
            stale = root / "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
            newest.write_bytes(b"good")
            stale.write_bytes(b"good")
            os.utime(stale, (1, 1))
            digest_good = hashlib.sha256(b"good").hexdigest()
            verified = {
                newest.name: {"verification_result": "verified", "archive": newest.name,
                              "archive_sha256": digest_good, "size": 4,
                              "created_utc": "2026-07-24T00:00:00Z"},
                # stale's receipt claims a digest that does NOT match its bytes.
                stale.name: {"verification_result": "verified", "archive": stale.name,
                             "archive_sha256": "f" * 64, "size": 4,
                             "created_utc": "2026-12-31T00:00:00Z"},
            }
            selected = self.module.select_local_prune_paths(
                root, cutoff_epoch=datetime(2026, 12, 31, tzinfo=timezone.utc).timestamp(),
                current_path=newest, verified=verified,
            )
            self.assertEqual(selected, [])

    def test_load_local_verified_discovers_colocated_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="local-verified-") as td:
            root = Path(td)
            archive = root / "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
            archive.write_text("x")
            digest_x = hashlib.sha256(b"x").hexdigest()
            (root / f"{archive.name}.verified.json").write_text(
                json.dumps({"verification_result": "verified_local",
                            "archive": archive.name, "archive_sha256": digest_x, "size": 1,
                            "created_utc": "2026-01-01T00:00:00Z"})
            )
            index = self.module.load_local_verified(root)
            self.assertIn(archive.name, index)
            # With the co-located receipt discovered and validated against the archive bytes,
            # retention trusts the file and protects it (current == the only verified file).
            selected = self.module.select_local_prune_paths(
                root, cutoff_epoch=100, current_path=archive, verified=index
            )
            self.assertEqual(selected, [])

    def test_local_retention_skips_unverified_only_set(self) -> None:
        with tempfile.TemporaryDirectory(prefix="local-retention-") as td:
            root = Path(td)
            only = root / "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
            only.write_text("x")
            os.utime(only, (1, 1))
            selected = self.module.select_local_prune_paths(
                root,
                cutoff_epoch=100,
                current_path=only,
                verified={},  # nothing verified -> nothing trusted -> nothing pruned
            )
            self.assertEqual(selected, [])

    # --- Blocker 3/6: trust-based remote retention ---
    def test_remote_retention_protects_newest_verified_and_current(self) -> None:
        digest = "a" * 64
        folder = "FOLDER_CANON"
        files = [
            {"id": "old", "name": "cognee-falkordb-backup-20260101T000000Z-1.tar.gz",
             "size": "10", "modifiedTime": "2026-01-01T00:00:00Z"},
            {"id": "newest", "name": "cognee-falkordb-backup-20260724T000000Z-2.tar.gz",
             "size": "10", "modifiedTime": "2026-07-24T00:00:00Z"},
            {"id": "intruder", "name": "cognee-falkordb-backup-20260801T000000Z-9.tar.gz",
             "size": "10", "modifiedTime": "2026-08-01T00:00:00Z"},
            {"id": "other", "name": "family-photos.tar.gz", "size": "1",
             "modifiedTime": "2020-01-01T00:00:00Z"},
        ]
        cutoff = datetime(2026, 7, 1, tzinfo=timezone.utc)

        def receipt(fid, name, created):
            return {"verification_result": "verified", "name": name, "file_id": fid,
                    "folder_id": folder, "archive_sha256": digest, "size": 10,
                    "remote_readback_size": 10, "remote_readback_sha256": digest,
                    "created_utc": created}

        old_name = "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
        new_name = "cognee-falkordb-backup-20260724T000000Z-2.tar.gz"
        verified = {
            old_name: receipt("old", old_name, "2026-01-01T00:00:00Z"),
            new_name: receipt("newest", new_name, "2026-07-24T00:00:00Z"),
            # intruder is newer by mtime but UNVERIFIED -> must not displace newest.
        }
        selected = self.module.select_remote_prune_ids(
            files, cutoff=cutoff, current_id="newest", verified=verified, folder_id=folder
        )
        self.assertEqual(selected, ["old"])

    def test_remote_retention_rejects_folder_and_metadata_mismatch(self) -> None:
        # Blocker 6: a remote receipt whose folder_id or file metadata does not match the
        # live listing is untrusted and is neither pruned nor allowed to displace newest.
        digest = "b" * 64
        folder = "FOLDER_CANON"
        files = [
            {"id": "newest", "name": "cognee-falkordb-backup-20260724T000000Z-2.tar.gz",
             "size": "10", "modifiedTime": "2026-07-24T00:00:00Z"},
            {"id": "wrongfolder", "name": "cognee-falkordb-backup-20260101T000000Z-1.tar.gz",
             "size": "10", "modifiedTime": "2026-01-01T00:00:00Z"},
            {"id": "wrongmeta", "name": "cognee-falkordb-backup-20260201T000000Z-1.tar.gz",
             "size": "999", "modifiedTime": "2026-02-01T00:00:00Z"},
        ]

        def receipt(fid, name, rfolder, size):
            return {"verification_result": "verified", "name": name, "file_id": fid,
                    "folder_id": rfolder, "archive_sha256": digest, "size": size,
                    "remote_readback_size": size, "remote_readback_sha256": digest,
                    "created_utc": "2026-01-01T00:00:00Z"}

        new_name = "cognee-falkordb-backup-20260724T000000Z-2.tar.gz"
        wf_name = "cognee-falkordb-backup-20260101T000000Z-1.tar.gz"
        wm_name = "cognee-falkordb-backup-20260201T000000Z-1.tar.gz"
        verified = {
            new_name: receipt("newest", new_name, folder, 10),
            wf_name: receipt("wrongfolder", wf_name, "OTHER_FOLDER", 10),  # folder mismatch
            wm_name: receipt("wrongmeta", wm_name, folder, 10),  # size metadata mismatch (999)
        }
        cutoff = datetime(2026, 7, 1, tzinfo=timezone.utc)
        selected = self.module.select_remote_prune_ids(
            files, cutoff=cutoff, current_id="newest", verified=verified, folder_id=folder
        )
        self.assertEqual(selected, [])

    # --- Blocker 4: explicit folder identity ---
    def test_resolve_folder_identity_rejects_mismatch(self) -> None:
        class FakeFiles:
            def __init__(self, payload):
                self._payload = payload

            def get(self, **_):
                class _Req:
                    def __init__(self, payload):
                        self._payload = payload

                    def execute(self):
                        return self._payload

                return _Req(self._payload)

        class FakeService:
            def __init__(self, payload):
                self._files = FakeFiles(payload)

            def files(self):
                return self._files

        ok = FakeService({"id": "FID", "name": "Cognee FalkorDB Backups",
                          "mimeType": "application/vnd.google-apps.folder", "parents": ["PARENT"]})
        self.module.resolve_folder_identity(
            ok, "FID", expected_name="Cognee FalkorDB Backups", expected_parent_id="PARENT"
        )
        bad_name = FakeService({"id": "FID", "name": "Wrong",
                                "mimeType": "application/vnd.google-apps.folder", "parents": []})
        with self.assertRaises(Exception):
            self.module.resolve_folder_identity(bad_name, "FID", expected_name="Cognee FalkorDB Backups")
        not_folder = FakeService({"id": "FID", "name": "x", "mimeType": "application/pdf", "parents": []})
        with self.assertRaises(Exception):
            self.module.resolve_folder_identity(not_folder, "FID")

    # --- Blocker 3: strict outer-archive integrity (exact allowlist + SHA256SUMS) ---
    def _full_dir(self, td: str) -> Path:
        root = Path(td)
        _build_run_dir(root, _drive_member_bytes())
        _write_sha256sums(root, _drive_member_bytes())
        return root

    def test_archive_verifier_accepts_complete_package(self) -> None:
        with tempfile.TemporaryDirectory(prefix="archive-ok-") as td:
            root = self._full_dir(td)
            archive = Path(td).parent / "ok.tar.gz"
            _package(root, archive)
            result = self.module.verify_backup_archive(archive)
            self.assertEqual(result["verification_result"], "verified_archive")

    def test_archive_verifier_rejects_extra_symlink_abs_dotdot(self) -> None:
        cases = [
            ("extra", [("stray.txt", "file", b"x")]),
            ("symlink", [("link", "symlink", b"")]),
            ("abs", [("abs", "abs", b"z")]),
            ("dotdot", [("dd", "dotdot", b"z")]),
        ]
        for label, extra in cases:
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory(prefix=f"archive-{label}-") as td:
                    root = self._full_dir(td)
                    archive = Path(td).parent / f"{label}.tar.gz"
                    _package(root, archive, extra=extra)
                    with self.assertRaises(Exception):
                        self.module.verify_backup_archive(archive)

    def test_archive_verifier_requires_sha256sums(self) -> None:
        with tempfile.TemporaryDirectory(prefix="archive-nosums-") as td:
            root = self._full_dir(td)
            (root / "SHA256SUMS").unlink()
            archive = Path(td).parent / "nosums.tar.gz"
            _package(root, archive)
            with self.assertRaises(Exception):
                self.module.verify_backup_archive(archive)

    def test_archive_verifier_rejects_sums_tamper(self) -> None:
        base = _drive_member_bytes()
        cases = [
            ("missing_payload", lambda lines: [ln for ln in lines if "manifest.json" not in ln]),
            ("duplicate", lambda lines: lines + [lines[0]]),
            ("self_checksum", lambda lines: lines + [f"{hashlib.sha256(b'x').hexdigest()}  SHA256SUMS"]),
            ("unknown", lambda lines: lines + [f"{hashlib.sha256(b'x').hexdigest()}  receipts/stray.tsv"]),
            ("malformed", lambda lines: ["zzz  " + lines[0].split("  ", 1)[1]] + lines[1:]),
            ("bad_digest", lambda lines: [
                (ln.split("  ", 1)[0].replace("a", "0", 1) + "  " + ln.split("  ", 1)[1])
                if "manifest.json" in ln else ln for ln in lines]),
        ]
        for label, mutate in cases:
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory(prefix=f"archive-{label}-") as td:
                    root = Path(td)
                    _build_run_dir(root, base)
                    _write_sha256sums(root, base)
                    sums_path = root / "SHA256SUMS"
                    original = sums_path.read_text(encoding="utf-8").splitlines()
                    sums_path.write_text("\n".join(mutate(original)) + "\n", encoding="utf-8")
                    archive = Path(td).parent / f"{label}.tar.gz"
                    _package(root, archive)
                    with self.assertRaises(Exception):
                        self.module.verify_backup_archive(archive)

    # --- Blocker 12: no ResourceWarnings from pure helpers / module import ---
    def test_pure_helpers_emit_no_resource_warnings(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            _load_drive_module()  # fresh import
            self.module.sanitize_dataset_database_rows([])
            with tempfile.TemporaryDirectory() as td:
                self.module.select_local_prune_paths(
                    Path(td), cutoff_epoch=100, current_path=Path(td) / "x",
                    verified={},
                )
                self.module.select_remote_prune_ids([], cutoff=datetime(2026, 1, 1, tzinfo=timezone.utc),
                                                   current_id="c", verified={}, folder_id="FOLDER")
            gc.collect()


class TestProjectionRestore(unittest.TestCase):
    """Blocker 1: sanitized projection generation + restorable transform (no Docker)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_drive_module()

    ROWS = [
        {
            "dataset_id": "d1",
            "owner_id": "u1",
            "vector_database_name": "vdb",
            "graph_database_name": "gdb",
            "vector_database_provider": "pgvector",
            "graph_database_provider": "falkor",
            "graph_dataset_database_handler": "gh",
            "vector_dataset_database_handler": "vh",
            "cognee_version": "1.2.3",
            "migration_revision": "rev1",
            "vector_database_key": "CANARY_KEY",
            "graph_database_url": "postgres://CANARY@h",
            "vector_database_connection_info": {"token": "CANARY_CONN"},
        }
    ]

    def _parse(self, tsv: str) -> list[dict]:
        return [
            dict(zip(self.module.DATASET_DATABASE_SAFE_COLUMNS, line.split("\t")))
            for line in tsv.split("\n")
            if line
        ]

    def test_projection_strips_secrets_and_restores_safe_defaults(self) -> None:
        tsv = self.module.dataset_database_projection_tsv(self.ROWS)
        sql = self.module.dataset_database_restore_sql(self._parse(tsv))
        for blob in (tsv, sql):
            self.assertNotIn("CANARY", blob)
        for value in ("d1", "u1", "vdb", "gdb", "pgvector", "falkor", "gh", "vh", "1.2.3", "rev1"):
            self.assertIn(value, sql)
        # NOT NULL JSON connection_info -> '{}' (x2); nullable url/key -> NULL (x4).
        self.assertEqual(sql.count("'{}'"), 2)
        self.assertEqual(sql.count("NULL"), 4)
        self.assertIn("INSERT INTO public.dataset_database", sql)
        self.assertTrue(sql.strip().endswith(";"))

    def test_round_trip_recovers_exact_nonsecret_rows(self) -> None:
        two = self.ROWS + [{**self.ROWS[0], "dataset_id": "d2", "owner_id": ""}]
        sql = self.module.dataset_database_restore_sql(self._parse(
            self.module.dataset_database_projection_tsv(two)))
        self.assertEqual(sql.count("INSERT INTO"), 1)
        self.assertIn("'d1'", sql)
        self.assertIn("'d2'", sql)
        # Empty owner_id (nullable) is restored as NULL, not an empty string.
        self.assertGreater(sql.count("NULL"), 4)

    def test_empty_projection_is_noop(self) -> None:
        self.assertEqual(self.module.dataset_database_restore_sql([]), "")

    def test_restore_cli_emits_secret_free_sql(self) -> None:
        with tempfile.TemporaryDirectory(prefix="proj-cli-") as td:
            mappings = Path(td) / "dataset_mappings.tsv"
            mappings.write_text(self.module.dataset_database_projection_tsv(self.ROWS))
            proc = subprocess.run(
                [sys.executable, str(DRIVE), "restore-dataset-projection", "--mappings", str(mappings)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("CANARY", proc.stdout)
            self.assertIn("INSERT INTO public.dataset_database", proc.stdout)
            self.assertIn("'{}'", proc.stdout)


class TestFalkorInnerArchive(unittest.TestCase):
    """Blocker 4: inner Falkor archive restore validation (pure Python)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_drive_module()

    @staticmethod
    def _make(root: str, files: dict[str, bytes], sums_lines: list[str] | None = None,
              extra: list[tuple[str, str]] | None = None) -> tuple[Path, Path]:
        inner = Path(root) / "falkor-data.tar.gz"
        with tarfile.open(inner, "w:gz") as tf:
            for name in sorted(files):
                data = files[name]
                info = tarfile.TarInfo("./" + name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            for name, kind in (extra or []):
                info = tarfile.TarInfo(name)
                if kind == "symlink":
                    info.type, info.linkname, info.size = tarfile.SYMTYPE, "/etc/passwd", 0
                    tf.addfile(info)
                elif kind == "hardlink":
                    info.type, info.linkname, info.size = tarfile.LNKTYPE, "./dump.rdb", 0
                    tf.addfile(info)
                else:
                    info.size = 1
                    tf.addfile(info, io.BytesIO(b"z"))
        sums = Path(root) / "falkor_source.sha256"
        if sums_lines is None:
            sums_lines = [f"{hashlib.sha256(files[n]).hexdigest()}  ./{n}" for n in sorted(files)]
        sums.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
        return inner, sums

    def test_clean_inner_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(td, {"dump.rdb": b"rdb", "appendonly/aof": b"aof"})
            result = self.module.verify_falkor_inner_archive(inner, sums)
            self.assertEqual(result["verification_result"], "verified_falkor_inner")
            self.assertEqual(sorted(result["members"]), ["appendonly/aof", "dump.rdb"])

    def test_rejects_unsafe_members(self) -> None:
        for label, extra in [("symlink", [("link", "symlink")]),
                             ("hardlink", [("hard", "hardlink")]),
                             ("abs", [("/abs/secret", "file")]),
                             ("dotdot", [("../escape", "file")])]:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                inner, sums = self._make(td, {"dump.rdb": b"x"}, extra=extra)
                with self.assertRaises(Exception):
                    self.module.verify_falkor_inner_archive(inner, sums)

    def test_rejects_missing_member_in_sums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(
                td, {"dump.rdb": b"x"},
                sums_lines=[f"{hashlib.sha256(b'x').hexdigest()}  ./dump.rdb",
                            f"{hashlib.sha256(b'y').hexdigest()}  ./nodes"])
            with self.assertRaises(Exception):
                self.module.verify_falkor_inner_archive(inner, sums)

    def test_rejects_extra_member_not_in_sums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(
                td, {"dump.rdb": b"x", "nodes": b"y"},
                sums_lines=[f"{hashlib.sha256(b'x').hexdigest()}  ./dump.rdb"])
            with self.assertRaises(Exception):
                self.module.verify_falkor_inner_archive(inner, sums)

    def test_rejects_duplicate_and_bad_digest(self) -> None:
        digest = hashlib.sha256(b"x").hexdigest()
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(td, {"dump.rdb": b"x"},
                                     sums_lines=[f"{digest}  ./dump.rdb", f"{digest}  ./dump.rdb"])
            with self.assertRaises(Exception):
                self.module.verify_falkor_inner_archive(inner, sums)
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(td, {"dump.rdb": b"x"},
                                     sums_lines=[f"{'0' * 64}  ./dump.rdb"])
            with self.assertRaises(Exception):
                self.module.verify_falkor_inner_archive(inner, sums)

    def test_verify_falkor_inner_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inner, sums = self._make(td, {"dump.rdb": b"abc"})
            proc = subprocess.run(
                [sys.executable, str(DRIVE), "verify-falkor-inner",
                 "--archive", str(inner), "--sums", str(sums)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("verified_falkor_inner", proc.stdout)


class TestManifestValidation(unittest.TestCase):
    """Blocker 7: strict manifest validation before receipt use."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_drive_module()

    def _valid(self) -> dict:
        return {
            "backup_schema_version": 1,
            "run_id": "20260724T120000Z-12345",
            "created_utc": "2026-07-24T12:00:00Z",
            "stores": {
                "postgres": {"container": "postgres", "database": "cognee_db"},
                "falkordb": {"container": "cognee-falkordb", "volume": "vol",
                             "volume_source": "/src", "data_path": "/data"},
            },
            "configuration": {"cogx_export": False, "credentials_archived": False,
                              "ladybug_archived": False},
            "database_counts": {"database_size_bytes": 100, "table:datasets": 1},
            "graph_counts": [{"graph": "g1", "nodes": 5, "edges": 6}],
            "images": [{"role": "postgres", "reference": "pg:16", "digest": "sha256:pg"}],
            "receipts": dict(self.module.MANIFEST_RECEIPT_PATHS),
            "files": [{"path": "postgres/cognee_db.dump", "size": 10}],
        }

    def test_valid_manifest_passes(self) -> None:
        self.module.validate_manifest(self._valid())

    def test_tampered_manifests_rejected(self) -> None:
        cases = {
            "schema_version": lambda m: m.update(backup_schema_version=2),
            "run_id": lambda m: m.update(run_id="not-a-run-id"),
            "created_utc": lambda m: m.update(created_utc="nope"),
            "missing_store": lambda m: m["stores"].pop("falkordb"),
            "credentials_archived": lambda m: m["configuration"].update(credentials_archived=True),
            "receipt_path": lambda m: m["receipts"].update(images="receipts/other.tsv"),
            "db_count_negative": lambda m: m["database_counts"].update(table_datasets=-1),
            "graph_nodes_negative": lambda m: m["graph_counts"][0].update(nodes=-1),
            "images_empty": lambda m: m.update(images=[]),
            "files_absolute": lambda m: m.update(files=[{"path": "/abs", "size": 1}]),
            "files_duplicate": lambda m: m.update(
                files=[{"path": "a", "size": 1}, {"path": "a", "size": 1}]),
            "files_negative_size": lambda m: m.update(files=[{"path": "a", "size": -1}]),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label):
                manifest = self._valid()
                mutate(manifest)
                with self.assertRaises(Exception):
                    self.module.validate_manifest(manifest)

    def test_files_coverage_and_size_checked_against_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "postgres").mkdir()
            (root / "postgres" / "cognee_db.dump").write_bytes(b"0123456789")  # 10 bytes
            self.module.validate_manifest(self._valid(), files_root=root)
            bad_size = self._valid()
            bad_size["files"][0]["size"] = 999
            with self.assertRaises(Exception):
                self.module.validate_manifest(bad_size, files_root=root)
            (root / "receipts").mkdir()
            (root / "receipts" / "stray.tsv").write_text("x")  # uncovered file on disk
            with self.assertRaises(Exception):
                self.module.validate_manifest(self._valid(), files_root=root)


class TestPackageArchiveContract(unittest.TestCase):
    """Blocker 2: realistic package matches shell packaging (bare allowlisted regular files)."""

    def test_realistic_package_matches_allowlist_and_passes_verify(self) -> None:
        module = _load_drive_module()
        with tempfile.TemporaryDirectory(prefix="pkg-") as td:
            root = Path(td)
            _build_run_dir(root, _drive_member_bytes())
            _write_sha256sums(root, _drive_member_bytes())
            archive = root.parent / "cognee-falkordb-backup-20260724T000000Z-1.tar.gz"
            _package(root, archive)
            with tarfile.open(archive, "r:gz") as tf:
                members = tf.getmembers()
            # Mirrors the shell contract: only regular files, bare relative names, exact allowlist.
            self.assertTrue(all(m.isfile() for m in members))
            self.assertFalse(any(m.issym() or m.islnk() or m.isdir() for m in members))
            self.assertFalse(any(m.name.startswith("./") for m in members))
            self.assertEqual({m.name for m in members}, module.ARCHIVE_ALLOWLIST)
            module.verify_backup_archive(archive)

    def test_shell_package_uses_allowlisted_regular_files(self) -> None:
        text = BACKUP.read_text(encoding="utf-8")
        self.assertIn("--no-recursion", text)
        self.assertIn("package_archive", text)
        package_body = text.split("package_archive() {", 1)[1].split("\n}", 1)[0]
        self.assertIn('timeout "$ARCHIVE_TIMEOUT" tar --no-recursion -czf', package_body)
        self.assertIn('timeout "$ARCHIVE_TIMEOUT" tar -tzf', package_body)
        # The old self-defeating form (whole-dir archive incl. "./" prefixes and dir entries) is gone.
        self.assertNotIn('-czf "$ARCHIVE" .', text)


class TestTimeouts(unittest.TestCase):
    """Blocker 8: every synchronous maintenance/restore op is bounded by an explicit timeout."""

    def test_backup_binds_tar_version_psql_checksum_timeouts(self) -> None:
        text = BACKUP.read_text(encoding="utf-8")
        for token in ("TAR_TIMEOUT=", "VERSION_TIMEOUT=", "PSQL_TIMEOUT=",
                      "CHECKSUM_TIMEOUT=", "FALKOR_CLI_TIMEOUT="):
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertIn('timeout "$TAR_TIMEOUT"', text)
        self.assertIn('timeout "$VERSION_TIMEOUT"', text)

    def test_restore_binds_tar_version_pgrestore_psql_timeouts(self) -> None:
        text = RESTORE.read_text(encoding="utf-8")
        for token in ("TAR_TIMEOUT=", "VERSION_TIMEOUT=", "PG_RESTORE_TIMEOUT=", "PSQL_TIMEOUT="):
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertIn('timeout "$TAR_TIMEOUT"', text)


class TestRestoreCleanupRace(ShellTestCase):
    """Blocker 5: cleanup re-inspects identity before removal; seed helper is tracked."""

    def test_cleanup_fails_closed_on_label_mismatch(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=20260724120000-12345
CREATED_CONTAINERS=(cognee-restore-verify-pg-20260724120000-12345)
CREATED_CONTAINER_IDS[cognee-restore-verify-pg-20260724120000-12345]=original-id
CREATED_CONTAINER_TOKENS[cognee-restore-verify-pg-20260724120000-12345]=original-token
CREATED_VOLUMES=()
LIVE_FALKOR_VOLUME=live-vol
WORK_DIR=""
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then printf 'NOT-OUR-RUN\\n'; return 0; fi
  if [[ "$1 $2" == "volume inspect" ]]; then printf 'NOT-OUR-RUN\\n'; return 0; fi
  if [[ "$1 $2" == "rm -f" ]]; then echo 'RM_CALLED' >&2; return 0; fi
  return 0
}}
on_exit
"""
        )
        self.assertNotEqual(proc.returncode, 0)
        # Fail-closed: a name whose live label does not match this run is NOT removed.
        self.assertNotIn("RM_CALLED", proc.stderr)

    def test_cleanup_fails_closed_on_same_name_same_run_replacement_id(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=20260724120000-12345
name=cognee-restore-verify-pg-20260724120000-12345
CREATED_CONTAINERS=("$name")
CREATED_CONTAINER_IDS["$name"]=original-id
CREATED_CONTAINER_TOKENS["$name"]=original-token
WORK_DIR=""
docker() {{
  if [[ "$1 $2" == "inspect -f" ]]; then
    printf 'replacement-id|/%s|%s|original-token\\n' "$name" "$RESOURCE_ID"; return 0
  fi
  [[ "$1 $2" == "rm -f" ]] && echo RM_CALLED >&2
  return 0
}}
on_exit
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)
        self.assertNotIn("RM_CALLED", proc.stderr)

    def test_volume_cleanup_fails_closed_on_name_reuse(self) -> None:
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=20260724120000-12345
name=cognee-restore-verify-pgdata-20260724120000-12345
CREATED_CONTAINERS=()
CREATED_VOLUMES=("$name")
CREATED_VOLUME_IDS["$name"]=original-token
CREATED_VOLUME_CREATED_AT["$name"]=created-original
LIVE_FALKOR_VOLUME=live
WORK_DIR=""
docker() {{
  if [[ "$1 $2 $3" == "volume inspect -f" ]]; then
    printf '%s|%s|replacement-token|created-replacement\\n' "$name" "$RESOURCE_ID"; return 0
  fi
  [[ "$1 $2" == "volume rm" ]] && echo VOLUME_RM_CALLED >&2
  return 0
}}
on_exit
"""
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)
        self.assertNotIn("VOLUME_RM_CALLED", proc.stderr)

    def test_seed_helper_is_tracked_then_untracked_on_success(self) -> None:
        # create/start/rm all redirect their output to /dev/null in the helper, so observe
        # them via marker files (a side channel unaffected by the redirects).
        proc = self.run_bash(
            f"""
source {RESTORE!s}
RESOURCE_ID=20260724120000-12345
FALKOR_VOLUME=cognee-restore-verify-falkordata-20260724120000-12345
WORK_DIR="$(mktemp -d)"
FALKOR_IMAGE=falkor:7
LIVE_FALKOR_VOLUME=live-vol
MARKER_DIR="$(mktemp -d)"
new_resource_id() {{ printf 'token\\n'; }}
mkdir -p "$WORK_DIR/falkor"
printf 'x' >"$WORK_DIR/falkor/falkor-data.tar.gz"
docker() {{
  if [[ "$1" == inspect && "$2" != -f ]]; then return 1; fi
  if [[ "$1" == inspect && "$2" == -f ]]; then
    local name="${{@: -1}}"
    printf 'cid|/%s|%s|token\\n' "$name" "$RESOURCE_ID"
    return 0
  fi
  case "$1 $2" in
    "create --name") : > "$MARKER_DIR/created"; printf 'cid\\n' ;;
    "start -a") : > "$MARKER_DIR/started" ;;
    "rm -f") : > "$MARKER_DIR/removed" ;;
  esac
  return 0
}}
seed_falkor_volume
rc=$?
echo "SEED_RC=$rc"
echo "CREATED_AFTER=${{#CREATED_CONTAINERS[@]}}"
find "$MARKER_DIR" -type f -printf '%f\\n' | LC_ALL=C sort
rm -rf "$WORK_DIR" "$MARKER_DIR"
exit $rc
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SEED_RC=0", proc.stdout)
        # create -> inspect -> record -> start -a -> remove -> untrack, in that control flow.
        self.assertEqual(proc.stdout.count("created"), 1)
        self.assertEqual(proc.stdout.count("started"), 1)
        self.assertEqual(proc.stdout.count("removed"), 1)
        self.assertIn("CREATED_AFTER=0", proc.stdout)


class TestRehydrateDatasetConnections(ShellTestCase):
    """Runtime-local rehydration of the sanitized projection (Falkor + pgvector).

    The rehydrate helper reads ephemeral connection settings from the environment and
    emits UPDATE SQL into the existing private pipe to psql. Secrets never appear in
    argv, logs, receipts, the archive, or the sanitized projection -- only in the SQL
    stream that flows to psql. Unsupported provider pairs fail closed (no SQL emitted).
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_drive_module()

    ROWS = [
        {
            "dataset_id": "d1",
            "owner_id": "u1",
            "vector_database_name": "vdb",
            "graph_database_name": "gdb",
            "vector_database_provider": "pgvector",
            "graph_database_provider": "falkor",
            "graph_dataset_database_handler": "gh",
            "vector_dataset_database_handler": "vh",
            "cognee_version": "1.2.3",
            "migration_revision": "rev1",
        }
    ]

    def _env(self, **over) -> dict[str, str]:
        env = {
            "RESTORE_VECTOR_HOST": "127.0.0.1",
            "RESTORE_VECTOR_PORT": "55432",
            "RESTORE_VECTOR_PASSWORD": "FAKE_PG_PASS",
            "RESTORE_GRAPH_HOST": "127.0.0.1",
            "RESTORE_GRAPH_PORT": "56379",
            "RESTORE_GRAPH_PASSWORD": "FAKE_FALKOR_PASS",
        }
        env.update(over)
        return env

    def test_emits_provider_appropriate_update_sql(self) -> None:
        sql = self.module.dataset_database_rehydrate_sql(self.ROWS, env=self._env())
        self.assertIn("UPDATE public.dataset_database", sql)
        self.assertIn('"vector_database_url"', sql)
        self.assertIn('"graph_database_connection_info"', sql)
        self.assertIn("WHERE \"dataset_id\" = 'd1'", sql)
        self.assertTrue(sql.strip().endswith(";"))
        # Provider-appropriate connection URLs (pgvector -> postgres URL, falkor -> redis URL).
        self.assertIn("postgresql+asyncpg://cognee:FAKE_PG_PASS@127.0.0.1:55432/cognee_db", sql)
        self.assertIn("redis://:FAKE_FALKOR_PASS@127.0.0.1:56379", sql)
        # Nonempty provider-tagged connection_info metadata (no secret lives in the metadata).
        self.assertIn('"provider": "pgvector"', sql)
        self.assertIn('"provider": "falkor"', sql)
        # The disposable credentials populate url AND key for each provider.
        self.assertGreaterEqual(sql.count("FAKE_PG_PASS"), 2)
        self.assertGreaterEqual(sql.count("FAKE_FALKOR_PASS"), 2)

    def test_empty_mappings_is_noop(self) -> None:
        self.assertEqual(self.module.dataset_database_rehydrate_sql([], env=self._env()), "")

    def test_rejects_unsupported_vector_provider(self) -> None:
        bad = [{**self.ROWS[0], "vector_database_provider": "lancedb"}]
        with self.assertRaises(ValueError):
            self.module.dataset_database_rehydrate_sql(bad, env=self._env())

    def test_rejects_unsupported_graph_provider(self) -> None:
        bad = [{**self.ROWS[0], "graph_database_provider": "neo4j"}]
        with self.assertRaises(ValueError):
            self.module.dataset_database_rehydrate_sql(bad, env=self._env())

    def test_missing_env_fails_closed(self) -> None:
        for missing in (
            "RESTORE_VECTOR_PORT",
            "RESTORE_VECTOR_PASSWORD",
            "RESTORE_GRAPH_PORT",
            "RESTORE_GRAPH_PASSWORD",
        ):
            with self.subTest(missing=missing):
                env = self._env()
                del env[missing]
                with self.assertRaises(ValueError):
                    self.module.dataset_database_rehydrate_sql(self.ROWS, env=env)

    def test_cli_reads_secrets_from_env_not_argv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rehydrate-cli-") as td:
            mappings = Path(td) / "dataset_mappings.tsv"
            mappings.write_text(self.module.dataset_database_projection_tsv(self.ROWS))
            proc = subprocess.run(
                [
                    sys.executable,
                    str(DRIVE),
                    "rehydrate-dataset-connections",
                    "--mappings",
                    str(mappings),
                ],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **self._env()},
            )
            # Secrets are read from env, never passed on the command line.
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("FAKE_PG_PASS", " ".join(proc.args))
            self.assertNotIn("FAKE_FALKOR_PASS", " ".join(proc.args))
            # The env-supplied disposable settings reach the psql pipe as UPDATE SQL.
            self.assertIn("UPDATE public.dataset_database", proc.stdout)
            self.assertIn("postgresql+asyncpg://cognee:FAKE_PG_PASS@", proc.stdout)

    def test_cli_rejects_unsupported_provider_emitting_no_sql(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rehydrate-bad-") as td:
            mappings = Path(td) / "dataset_mappings.tsv"
            bad = [{**self.ROWS[0], "graph_database_provider": "neo4j"}]
            mappings.write_text(self.module.dataset_database_projection_tsv(bad))
            proc = subprocess.run(
                [
                    sys.executable,
                    str(DRIVE),
                    "rehydrate-dataset-connections",
                    "--mappings",
                    str(mappings),
                ],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **self._env()},
            )
            # Fail closed: nonzero exit, the rehydrate error marker (not argparse fallthrough),
            # no SQL reaches the pipe, and no secret leaks to stderr.
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("rehydrate_failed", proc.stderr)
            self.assertNotIn("UPDATE", proc.stdout)
            self.assertNotIn("FAKE", proc.stderr)

    def test_rehydrate_writes_secrets_only_to_pipe_not_projection(self) -> None:
        # The archived projection stays secret-free; rehydrate emits SQL only to stdout.
        with tempfile.TemporaryDirectory(prefix="rehydrate-proj-") as td:
            mappings = Path(td) / "receipts" / "dataset_mappings.tsv"
            mappings.parent.mkdir(parents=True)
            mappings.write_text(self.module.dataset_database_projection_tsv(self.ROWS))
            before = mappings.read_bytes()
            sql = self.module.dataset_database_rehydrate_sql(self.ROWS, env=self._env())
            # The projection/archive file is untouched and still carries no secret.
            self.assertEqual(mappings.read_bytes(), before)
            self.assertNotIn(b"FAKE", before)
            # Only the SQL stream (the psql pipe) carries the disposable credentials.
            self.assertIn("FAKE_PG_PASS", sql)
            self.assertNotIn("CANARY", sql)


if __name__ == "__main__":
    unittest.main(verbosity=2)
