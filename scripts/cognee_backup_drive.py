#!/usr/bin/env python3
"""Upload one Cognee backup to Drive, verify a full read-back, and prune safely.

Credentials are loaded from the existing service-account key path. Secret values are never
included in output or exceptions. The successful stdout value is one JSON receipt.

This module also owns the trust-based retention selection (verified receipts, not mtime),
the sanitized dataset_database projection (secret/connection columns omitted), the explicit
Drive folder identity check (never "first folder by name"), and the strict archive integrity
verifier (allowlisted regular relative members; no shell checksum parser).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

BACKUP_NAME_RE = re.compile(
    r"^cognee-falkordb-backup-\d{8}T\d{6}Z-[0-9]+\.tar\.gz$"
)
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-\d+$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"

# --- Blocker 2: secret-safe restorable projection of dataset_database -------------
# Only identity/provider/handler/name/audit columns are safe to archive. The
# *_url / *_key / *_connection_info columns carry credentials and are omitted at capture
# and restored as NULL / '{}' so a restored row still satisfies NOT NULL/FK constraints
# (see cognee/modules/users/models/DatasetDatabase.py: *_connection_info JSON columns are
# NOT NULL with server_default '{}'; *_url / *_key are nullable).
DATASET_DATABASE_SAFE_COLUMNS = (
    "dataset_id",
    "owner_id",
    "vector_database_name",
    "graph_database_name",
    "vector_database_provider",
    "graph_database_provider",
    "graph_dataset_database_handler",
    "vector_dataset_database_handler",
    "cognee_version",
    "migration_revision",
)
# Secret columns restored as NULL (nullable in the schema).
DATASET_DATABASE_SECRET_NULL_COLUMNS = (
    "vector_database_url",
    "graph_database_url",
    "vector_database_key",
    "graph_database_key",
)
# Secret columns that are NOT NULL JSON -> restored as empty JSON so the row is writable.
DATASET_DATABASE_SECRET_JSON_COLUMNS = (
    "graph_database_connection_info",
    "vector_database_connection_info",
)

# --- Blocker 3: which verification_result values count as a trusted restore point ---
_TRUSTED_RESULTS = frozenset({"verified", "verified_local", "verified_disposable_restore"})
_TRUST_FLOOR = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Schema version emitted by cognee_falkordb_scheduled_backup.sh; validate_manifest enforces it.
BACKUP_SCHEMA_VERSION = 1

# --- Blocker 7: exact allowlist of regular relative files an archive may contain ---
ARCHIVE_ALLOWLIST = frozenset(
    {
        "manifest.json",
        "SHA256SUMS",
        "postgres/cognee_db.dump",
        "falkor/falkor-data.tar.gz",
        "receipts/postgres_counts.tsv",
        "receipts/dataset_mappings.tsv",
        "receipts/falkor_graph_counts.tsv",
        "receipts/falkor_graph_counts_post.tsv",
        "receipts/services_pre.tsv",
        "receipts/services_post.tsv",
        "receipts/images.tsv",
        "receipts/pg_restore.list",
        "receipts/falkor_persistence.tsv",
        "receipts/falkor_source.sha256",
        "receipts/falkor_archive.sha256",
        "receipts/postgres_version.txt",
        "receipts/falkor_version.txt",
    }
)
ARCHIVE_ESSENTIAL = frozenset(
    {"manifest.json", "postgres/cognee_db.dump", "falkor/falkor-data.tar.gz"}
)


def _parse_drive_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _receipt_dt(receipt: Any) -> datetime:
    """Receipt creation time, or the floor if untrusted/unknown. Never falls back to mtime."""
    if not _is_trusted(receipt):
        return _TRUST_FLOOR
    created = receipt.get("created_utc")
    if not created:
        return _TRUST_FLOOR
    try:
        return _parse_drive_time(str(created))
    except (ValueError, TypeError):
        return _TRUST_FLOOR


def _is_trusted(receipt: Any) -> bool:
    return bool(receipt) and str(receipt.get("verification_result", "")) in _TRUSTED_RESULTS


def is_trusted_local(receipt: Any, root: Path) -> bool:
    """A local receipt is trusted only if its fields are well-formed AND its recorded
    digest/size match the actual local archive byte-for-byte (Blocker 6).

    A corrupt or mismatched receipt returns False and therefore can never protect or
    displace the newest verified restore point.
    """
    if not _is_trusted(receipt) or not isinstance(receipt, dict):
        return False
    name = receipt.get("archive")
    if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name):
        return False
    digest = receipt.get("archive_sha256")
    if not isinstance(digest, str) or not _HEX_RE.fullmatch(digest):
        return False
    size = receipt.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return False
    created = receipt.get("created_utc")
    if not isinstance(created, str):
        return False
    try:
        _parse_drive_time(created)
    except (ValueError, TypeError):
        return False
    path = Path(root) / name
    if not path.is_file() or path.is_symlink():
        return False
    if path.stat().st_size != size:
        return False
    return sha256_file(path) == digest


def is_trusted_remote(
    receipt: Any, file_meta: dict[str, Any], folder_id: str
) -> bool:
    """A remote receipt is trusted only when every recorded field is well-formed AND the
    live Drive file metadata matches the receipt's identity (Blocker 6).

    Requires: status, name, file_id, folder_id == canonical folder, 64-hex digest, integer
    size == remote_readback_size, digest == remote_readback_sha256, and the listed file's
    id/name/size equal the receipt's. Any mismatch -> False (never displaces newest verified).
    """
    if not _is_trusted(receipt) or not isinstance(receipt, dict) or not isinstance(file_meta, dict):
        return False
    name = receipt.get("name")
    if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name):
        return False
    file_id = receipt.get("file_id")
    if not isinstance(file_id, str) or not file_id:
        return False
    rfolder = receipt.get("folder_id")
    if not isinstance(rfolder, str) or rfolder != folder_id:
        return False
    digest = receipt.get("archive_sha256")
    if not isinstance(digest, str) or not _HEX_RE.fullmatch(digest):
        return False
    size = receipt.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return False
    if receipt.get("remote_readback_size") != size:
        return False
    if receipt.get("remote_readback_sha256") != digest:
        return False
    if str(file_meta.get("id", "")) != file_id:
        return False
    if str(file_meta.get("name", "")) != name:
        return False
    fsize = file_meta.get("size")
    try:
        if fsize is None or int(fsize) != size:
            return False
    except (TypeError, ValueError):
        return False
    return True


def sanitize_dataset_database_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop every secret/connection column, keeping only the safe projection.

    Rows are returned as plain dicts containing only DATASET_DATABASE_SAFE_COLUMNS, so a
    canary planted in *_url / *_key / *_connection_info can never reach a receipt, projection,
    manifest, or archive assembled from the sanitized output.
    """
    safe = set(DATASET_DATABASE_SAFE_COLUMNS)
    return [{key: row[key] for key in DATASET_DATABASE_SAFE_COLUMNS if key in row and key in safe}
            for row in rows]


def dataset_database_projection_tsv(rows: Iterable[dict[str, Any]]) -> str:
    """Render the sanitized projection as a psql ``-A -t -F'\\t'``-compatible TSV.

    Column order is exactly ``DATASET_DATABASE_SAFE_COLUMNS``; this is the single source of
    truth shared by the backup capture SQL and the restore transform, so the two never drift.
    """
    lines: list[str] = []
    for row in sanitize_dataset_database_rows(rows):
        cells: list[str] = []
        for col in DATASET_DATABASE_SAFE_COLUMNS:
            val = row.get(col)
            cells.append("" if val is None else str(val))
        lines.append("\t".join(cells))
    return "\n".join(lines) + ("\n" if lines else "")


def parse_dataset_mappings_tsv(path: Path | str) -> list[dict[str, Any]]:
    """Parse a ``dataset_mappings.tsv`` projection back into safe-column dicts."""
    rows: list[dict[str, Any]] = []
    expected = len(DATASET_DATABASE_SAFE_COLUMNS)
    for line in Path(path).read_text(encoding="utf-8").split("\n"):
        if line == "":
            continue
        cells = line.split("\t")
        if len(cells) != expected:
            raise ValueError(
                f"dataset_mappings row has {len(cells)} columns, expected {expected}"
            )
        rows.append(dict(zip(DATASET_DATABASE_SAFE_COLUMNS, cells)))
    return rows


def dataset_database_restore_sql(
    rows: Iterable[dict[str, Any]], *, table: str = "public.dataset_database"
) -> str:
    """Build a restorable INSERT for the sanitized projection (Blocker 1).

    Safe columns are written from the projection. Every secret column is restored as a
    fixed safe value -- NULL for the nullable ``*_url``/``*_key`` columns and ``'{}'`` for
    the NOT NULL JSON ``*_connection_info`` columns -- so the row satisfies the schema's
    NOT NULL/FK constraints without ever rehydrating a credential. Secrets are never read
    from ``rows``; a stray secret in a row dict is ignored, not emitted.
    """
    nullable = {"owner_id", "cognee_version", "migration_revision"}
    columns = (
        list(DATASET_DATABASE_SAFE_COLUMNS)
        + list(DATASET_DATABASE_SECRET_NULL_COLUMNS)
        + list(DATASET_DATABASE_SECRET_JSON_COLUMNS)
    )
    tuples: list[str] = []
    for row in rows:
        cells: list[str] = []
        for col in DATASET_DATABASE_SAFE_COLUMNS:
            val = row.get(col)
            if val is None or (col in nullable and val == ""):
                cells.append("NULL")
            else:
                cells.append("'" + str(val).replace("'", "''") + "'")
        cells += ["NULL"] * len(DATASET_DATABASE_SECRET_NULL_COLUMNS)
        cells += ["'{}'"] * len(DATASET_DATABASE_SECRET_JSON_COLUMNS)
        tuples.append("(" + ", ".join(cells) + ")")
    if not tuples:
        return ""
    cols_sql = ", ".join(f'"{c}"' for c in columns)
    return f"INSERT INTO {table} ({cols_sql}) VALUES\n  " + ",\n  ".join(tuples) + ";\n"


# --- Runtime-local rehydration of the sanitized projection (Falkor + pgvector) -----
# The sanitized projection restores the secret columns as NULL/'{}'. In the disposable
# restore flow those rows are rehydrated with trusted runtime-local connection settings
# read from the ENVIRONMENT (never argv), emitted as UPDATE SQL into the existing private
# pipe to psql. Only the supported Falkor+pgvector pair is rehydrated; any other provider
# is rejected (fail-closed) rather than guessed. Secrets reach only the SQL stream -- never
# argv, logs, receipts, or the archive.
REHYDRATE_VECTOR_PROVIDERS = frozenset({"pgvector"})
REHYDRATE_GRAPH_PROVIDERS = frozenset({"falkor"})
# Disposable PostgreSQL identity created by cognee_falkordb_restore_verify.sh
# (POSTGRES_USER=cognee, POSTGRES_DB=cognee_db, loopback 127.0.0.1 publish) -- constants of
# this disposable flow, not guesses.
REHYDRATE_VECTOR_USER = "cognee"
REHYDRATE_VECTOR_DATABASE = "cognee_db"
REHYDRATE_DEFAULT_HOST = "127.0.0.1"
# column order shared by the backup capture SQL and this rehydrate transform.
_REHYDRATE_COLUMNS = (
    "vector_database_url",
    "vector_database_key",
    "vector_database_connection_info",
    "graph_database_url",
    "graph_database_key",
    "graph_database_connection_info",
)


def _sql_literal(value: str) -> str:
    """Single-quoted SQL string literal with ``'`` doubled. Never logs the value."""
    return "'" + str(value).replace("'", "''") + "'"


def _rehydrate_endpoint(environ: dict[str, str], prefix: str) -> tuple[str, str, str]:
    """Read a disposable ``(host, port, password)`` endpoint from env; fail closed.

    Host defaults to the loopback disposable publish address; port (numeric) and
    password are required. Only setting *names* appear in errors -- never secret values.
    """
    host = environ.get(f"{prefix}_HOST") or REHYDRATE_DEFAULT_HOST
    port = environ.get(f"{prefix}_PORT")
    password = environ.get(f"{prefix}_PASSWORD")
    if not port or not port.isdigit():
        raise ValueError(f"missing or non-numeric {prefix}_PORT")
    if not password:
        raise ValueError(f"missing {prefix}_PASSWORD")
    return host, port, password


def dataset_database_rehydrate_sql(
    rows: Iterable[dict[str, Any]],
    *,
    env: dict[str, str] | None = None,
    table: str = "public.dataset_database",
) -> str:
    """Rehydrate the sanitized projection's secret columns from runtime-local env.

    Emits one UPDATE per row setting the six ``*_url`` / ``*_key`` /
    ``*_connection_info`` columns to provider-appropriate disposable values built from
    environment settings (pgvector -> ``postgresql+asyncpg`` URL, falkor -> ``redis``
    URL). Every row must use the supported Falkor+pgvector pair, else ``ValueError`` is
    raised and NO SQL is emitted (fail-closed -- never guess a connection for an
    unsupported provider). Provider validation runs for all rows before any statement is
    produced. Secrets appear only in the returned SQL (the private psql pipe); the
    ``*_connection_info`` JSON holds non-secret metadata only.
    """
    rows = list(rows)
    if not rows:
        return ""
    environ = os.environ if env is None else dict(env)
    v_host, v_port, v_pass = _rehydrate_endpoint(environ, "RESTORE_VECTOR")
    g_host, g_port, g_pass = _rehydrate_endpoint(environ, "RESTORE_GRAPH")

    vector_url = (
        f"postgresql+asyncpg://{REHYDRATE_VECTOR_USER}:{v_pass}@{v_host}:{v_port}"
        f"/{REHYDRATE_VECTOR_DATABASE}"
    )
    graph_url = f"redis://:{g_pass}@{g_host}:{g_port}"
    vector_info = json.dumps(
        {
            "provider": "pgvector",
            "host": v_host,
            "port": int(v_port),
            "database": REHYDRATE_VECTOR_DATABASE,
            "user": REHYDRATE_VECTOR_USER,
        }
    )
    graph_info = json.dumps({"provider": "falkor", "host": g_host, "port": int(g_port)})
    values = {
        "vector_database_url": vector_url,
        "vector_database_key": v_pass,
        "vector_database_connection_info": vector_info,
        "graph_database_url": graph_url,
        "graph_database_key": g_pass,
        "graph_database_connection_info": graph_info,
    }

    statements: list[str] = []
    for row in rows:
        if row.get("vector_database_provider") not in REHYDRATE_VECTOR_PROVIDERS:
            raise ValueError(
                f"unsupported vector_database_provider: {row.get('vector_database_provider')!r}"
            )
        if row.get("graph_database_provider") not in REHYDRATE_GRAPH_PROVIDERS:
            raise ValueError(
                f"unsupported graph_database_provider: {row.get('graph_database_provider')!r}"
            )
        assigns = ", ".join(f'"{col}" = {_sql_literal(values[col])}' for col in _REHYDRATE_COLUMNS)
        where = f'WHERE "dataset_id" = {_sql_literal(str(row.get("dataset_id")))}'
        statements.append(f"UPDATE {table} SET\n    {assigns}\n  {where};")
    return "\n".join(statements) + "\n"


def select_remote_prune_ids(
    files: Iterable[dict[str, Any]], *, cutoff: datetime, current_id: str,
    verified: dict[str, Any], folder_id: str,
) -> list[str]:
    """Prune only old *verified* backups; protect current and newest verified.

    ``verified`` maps file name -> receipt dict. Trust is established per-file by
    ``is_trusted_remote`` (field shape + live Drive metadata match); status alone is not
    enough. Unverified objects (no receipt, corrupt receipt, metadata mismatch, or a manual
    copy with a forged newer mtime) are neither protected nor pruned, so they can never
    displace the newest verified restore point.
    """
    trusted: list[tuple[str, datetime]] = []
    for item in files:
        name = str(item.get("name", ""))
        if not BACKUP_NAME_RE.fullmatch(name):
            continue
        receipt = verified.get(name)
        if not is_trusted_remote(receipt, item, folder_id):
            continue
        trusted.append((str(item["id"]), _receipt_dt(receipt)))
    if not trusted:
        return []
    newest_id = max(trusted, key=lambda pair: pair[1])[0]
    protected = {current_id, newest_id}
    return sorted(
        file_id
        for file_id, created in trusted
        if file_id not in protected and created < cutoff
    )


def select_local_prune_paths(
    root: Path, *, cutoff_epoch: float, current_path: Path, verified: dict[str, Any]
) -> list[Path]:
    """Select old verified local backups, protecting current and newest verified.

    Trust and ordering come from receipts (``verified``), never from mtime or filename.
    Unverified files are ignored entirely.
    """
    current_resolved = current_path.resolve()
    trusted: list[tuple[Path, datetime]] = []
    for path in root.iterdir():
        if not path.is_file() or path.is_symlink():
            continue
        if not BACKUP_NAME_RE.fullmatch(path.name):
            continue
        receipt = verified.get(path.name)
        if not is_trusted_local(receipt, root):
            continue
        trusted.append((path, _receipt_dt(receipt)))
    if not trusted:
        return []
    newest_path = max(trusted, key=lambda pair: pair[1])[0]
    protected = {current_resolved, newest_path.resolve()}
    return sorted(
        path
        for path, created in trusted
        if path.resolve() not in protected and created.timestamp() < cutoff_epoch
    )


def load_local_verified(root: Path) -> dict[str, Any]:
    """Index ``<archive>.verified.json`` receipts by the archive basename they reference."""
    index: dict[str, Any] = {}
    for path in root.glob("*.verified.json"):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        name = receipt.get("archive")
        if isinstance(name, str):
            index[name] = receipt
    return index


def load_remote_verified(root: Path) -> dict[str, Any]:
    """Index ``<archive>.drive-receipt.json`` receipts by the archive name they reference."""
    index: dict[str, Any] = {}
    for path in root.glob("*.drive-receipt.json"):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        name = receipt.get("name")
        if isinstance(name, str):
            index[name] = receipt
    return index


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_backup_archive(archive: Path) -> dict[str, Any]:
    """Strict outer-archive integrity (Blocker 3).

    The member set must equal the exact archive allowlist (regular relative files only --
    no symlinks/hardlinks, absolute paths or ``..`` traversal). ``SHA256SUMS`` is mandatory
    and must itself NOT be checksummed, and must cover every other present member exactly
    once with a matching digest. Missing, duplicate, unknown, malformed, self-checksum and
    checksum-mismatch entries are all rejected. No shell checksum parser is used.
    """
    members: list[str] = []
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            parts = Path(name).parts
            if member.issym() or member.islnk():
                raise ValueError(f"archive member is a link: {name}")
            if not member.isfile():
                raise ValueError(f"archive member is not a regular file: {name}")
            if Path(name).is_absolute() or ".." in parts:
                raise ValueError(f"archive member is not a safe relative path: {name}")
            if name not in ARCHIVE_ALLOWLIST:
                raise ValueError(f"archive member is not allowlisted: {name}")
            members.append(name)
        member_set = set(members)
        if len(members) != len(member_set):
            raise ValueError("archive contains duplicate members")
        missing = sorted(ARCHIVE_ALLOWLIST - member_set)
        if missing:
            raise ValueError(f"archive is not the exact allowlist; missing: {missing}")
        # SHA256SUMS is mandatory.
        sums_handle = tf.extractfile("SHA256SUMS")
        if sums_handle is None:
            raise ValueError("SHA256SUMS member is not a regular file")
        covered: dict[str, str] = {}
        payload = member_set - {"SHA256SUMS"}
        for line in sums_handle.read().decode("utf-8", "replace").splitlines():
            if line.strip() == "":
                continue
            digest, sep, fname = line.partition("  ")
            if not sep:
                raise ValueError(f"malformed SHA256SUMS entry: {line!r}")
            digest = digest.strip()
            fname = fname.strip()
            if not _HEX_RE.fullmatch(digest):
                raise ValueError(f"malformed SHA256SUMS digest: {line!r}")
            rel = fname[2:] if fname.startswith("./") else fname
            if rel == "SHA256SUMS":
                raise ValueError("SHA256SUMS must not checksum itself")
            if rel not in payload:
                raise ValueError(f"SHA256SUMS references unknown/absent member: {rel}")
            if rel in covered:
                raise ValueError(f"SHA256SUMS duplicate coverage: {rel}")
            covered[rel] = digest
        if set(covered) != payload:
            missing_cov = sorted(payload - set(covered))
            extra_cov = sorted(set(covered) - payload)
            raise ValueError(
                f"SHA256SUMS coverage mismatch (missing={missing_cov}, extra={extra_cov})"
            )
        for rel, digest in covered.items():
            data = tf.extractfile(rel).read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"checksum mismatch: {rel}")
    return {"verification_result": "verified_archive", "members": sorted(members)}


def verify_falkor_inner_archive(inner_archive: Path, sums_path: Path) -> dict[str, Any]:
    """Validate the inner ``falkor-data.tar.gz`` before extraction (Blocker 4).

    Every member must be a regular relative file (reject symlinks/hardlinks, absolute and
    ``..`` paths, non-regular entries). ``receipts/falkor_source.sha256`` is parsed safely in
    Python and must cover every inner regular file exactly once with a matching digest --
    duplicate, extra, missing and bad-digest members are rejected. Archive-controlled paths
    are never executed.
    """
    sums_text = Path(sums_path).read_text(encoding="utf-8")
    expected: dict[str, str] = {}
    for line in sums_text.split("\n"):
        if line == "":
            continue
        digest, sep, fname = line.partition("  ")
        if not sep or not _HEX_RE.fullmatch(digest):
            raise ValueError(f"malformed falkor_source.sha256 entry: {line!r}")
        rel = fname.strip()
        rel = rel[2:] if rel.startswith("./") else rel
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError(f"falkor_source.sha256 unsafe path: {rel}")
        if rel in expected:
            raise ValueError(f"falkor_source.sha256 duplicate member: {rel}")
        expected[rel] = digest
    if not expected:
        raise ValueError("falkor_source.sha256 lists no files")
    seen: dict[str, Any] = {}
    with tarfile.open(inner_archive, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            rel = name[2:] if name.startswith("./") else name
            parts = Path(rel).parts
            if member.issym() or member.islnk():
                raise ValueError(f"inner archive member is a link: {name}")
            if not member.isfile():
                raise ValueError(f"inner archive member is not a regular file: {name}")
            if Path(name).is_absolute() or ".." in parts:
                raise ValueError(f"inner archive member is not a safe relative path: {name}")
            if rel in seen:
                raise ValueError(f"inner archive duplicate member: {rel}")
            seen[rel] = member
        if set(seen) != set(expected):
            missing = sorted(set(expected) - set(seen))
            extra = sorted(set(seen) - set(expected))
            raise ValueError(
                f"inner archive coverage mismatch (missing={missing}, extra={extra})"
            )
        for rel, member in seen.items():
            data = tf.extractfile(member).read()
            if hashlib.sha256(data).hexdigest() != expected[rel]:
                raise ValueError(f"inner archive checksum mismatch: {rel}")
    return {"verification_result": "verified_falkor_inner", "members": sorted(seen)}


# Manifest receipt paths are fixed; a manifest naming anything else is rejected.
MANIFEST_RECEIPT_PATHS = {
    "postgres_counts": "receipts/postgres_counts.tsv",
    "dataset_mappings": "receipts/dataset_mappings.tsv",
    "graph_counts": "receipts/falkor_graph_counts.tsv",
    "service_pre_state": "receipts/services_pre.tsv",
    "service_post_state": "receipts/services_post.tsv",
    "images": "receipts/images.tsv",
}


def validate_manifest(
    manifest: Any, *, files_root: Path | str | None = None
) -> dict[str, Any]:
    """Validate the backup manifest structure before any receipt is used (Blocker 7).

    Checks: exact schema/version, run_id format, required store/configuration keys, exact
    receipt paths, well-formed numeric counts/graph counts, non-empty image rows, and file
    metadata (relative paths, nonnegative sizes, exact coverage of the extracted tree when
    ``files_root`` is given). Raises ``ValueError`` on any violation.
    """
    if not isinstance(manifest, dict):
        raise ValueError("manifest is not a JSON object")
    if manifest.get("backup_schema_version") != BACKUP_SCHEMA_VERSION:
        raise ValueError("unsupported backup schema version")
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("manifest run_id has invalid format")
    created = manifest.get("created_utc")
    if not isinstance(created, str):
        raise ValueError("manifest created_utc missing")
    try:
        _parse_drive_time(created)
    except (ValueError, TypeError):
        raise ValueError("manifest created_utc is not parseable") from None
    stores = manifest.get("stores")
    if not isinstance(stores, dict):
        raise ValueError("manifest stores missing")
    required_stores = {
        "postgres": ("container", "database"),
        "falkordb": ("container", "volume", "volume_source", "data_path"),
    }
    for store, keys in required_stores.items():
        sub = stores.get(store)
        if not isinstance(sub, dict):
            raise ValueError(f"manifest stores.{store} missing")
        for key in keys:
            if not isinstance(sub.get(key), str) or not sub[key]:
                raise ValueError(f"manifest stores.{store}.{key} invalid")
    config = manifest.get("configuration")
    if not isinstance(config, dict):
        raise ValueError("manifest configuration missing")
    for key in ("cogx_export", "credentials_archived", "ladybug_archived"):
        if config.get(key) is not False:
            raise ValueError(f"manifest configuration.{key} must be false")
    receipts = manifest.get("receipts")
    if not isinstance(receipts, dict):
        raise ValueError("manifest receipts missing")
    if receipts != MANIFEST_RECEIPT_PATHS:
        raise ValueError("manifest receipts must exactly match the receipt contract")
    for key, path in MANIFEST_RECEIPT_PATHS.items():
        if receipts.get(key) != path:
            raise ValueError(f"manifest receipts.{key} path mismatch")
    counts = manifest.get("database_counts")
    if not isinstance(counts, dict) or not counts:
        raise ValueError("manifest database_counts missing")
    for key, value in counts.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"manifest database_counts.{key} is not a nonnegative integer")
    graph_counts = manifest.get("graph_counts")
    if not isinstance(graph_counts, list):
        raise ValueError("manifest graph_counts missing")
    for item in graph_counts:
        if not isinstance(item, dict):
            raise ValueError("manifest graph_counts entry is not an object")
        if not isinstance(item.get("graph"), str) or not item["graph"]:
            raise ValueError("manifest graph_counts.graph invalid")
        for key in ("nodes", "edges"):
            value = item.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"manifest graph_counts.{key} is not a nonnegative integer")
    images = manifest.get("images")
    if not isinstance(images, list) or not images:
        raise ValueError("manifest images missing")
    for item in images:
        if not isinstance(item, dict):
            raise ValueError("manifest images entry is not an object")
        for key in ("role", "reference", "digest"):
            if not isinstance(item.get(key), str) or not item[key]:
                raise ValueError(f"manifest images.{key} invalid")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise ValueError("manifest files missing")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("manifest files entry is not an object")
        path = item.get("path")
        size = item.get("size")
        if not isinstance(path, str) or not path:
            raise ValueError("manifest files.path invalid")
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"manifest files.path is not a safe relative path: {path}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"manifest files.size invalid: {path}")
        if path in seen:
            raise ValueError(f"manifest files duplicate path: {path}")
        seen.add(path)
        if files_root is not None:
            actual = Path(files_root) / path
            if not actual.is_file():
                raise ValueError(f"manifest files.path not present in archive: {path}")
            if actual.stat().st_size != size:
                raise ValueError(f"manifest files.size mismatch: {path}")
    if files_root is not None:
        on_disk = sorted(
            str(p.relative_to(Path(files_root)))
            for p in Path(files_root).rglob("*")
            if p.is_file() and p.name not in {"manifest.json", "SHA256SUMS"}
        )
        if on_disk != sorted(seen):
            raise ValueError("manifest files[] does not exactly cover extracted files")
    return manifest


def drive_client(key_path: Path, subject: str):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    credentials = service_account.Credentials.from_service_account_file(
        str(key_path), scopes=[DRIVE_SCOPE], subject=subject
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False), credentials


def resolve_folder_identity(
    service: Any,
    folder_id: str,
    *,
    expected_name: str | None = None,
    expected_parent_id: str | None = None,
) -> dict[str, Any]:
    """Resolve an explicit Drive folder by ID and verify its identity.

    Never selects a folder by name or "first match". Fails closed on a missing id, a
    non-folder id, a name mismatch, or a parent mismatch (Blocker 4).
    """
    if not folder_id:
        raise ValueError("explicit Drive folder id is required")
    got = service.files().get(fileId=folder_id, fields="id,name,mimeType,parents").execute()
    if str(got.get("mimeType", "")) != "application/vnd.google-apps.folder":
        raise ValueError("Drive id does not refer to a folder")
    if expected_name is not None and str(got.get("name", "")) != expected_name:
        raise ValueError("Drive folder name does not match expected identity")
    if expected_parent_id is not None and expected_parent_id not in (got.get("parents") or []):
        raise ValueError("Drive folder parent does not match expected identity")
    return got


def full_readback_sha256(credentials: Any, file_id: str) -> tuple[int, str]:
    """Stream the remote object through a hash; no read-back copy is persisted."""
    from google.auth.transport.requests import AuthorizedSession

    session = AuthorizedSession(credentials)
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
    # Blocker 12: close the streaming response so no file/socket handle leaks.
    with session.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        digest = hashlib.sha256()
        size = 0
        for chunk in response.iter_content(chunk_size=8 * 1024 * 1024):
            if chunk:
                digest.update(chunk)
                size += len(chunk)
    return size, digest.hexdigest()


def list_folder_files(service: Any, folder_id: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        result = (
            service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed=false",
                spaces="drive",
                fields="nextPageToken,files(id,name,size,modifiedTime)",
                pageSize=1000,
                pageToken=token,
            )
            .execute()
        )
        files.extend(result.get("files", []))
        token = result.get("nextPageToken")
        if not token:
            return files


def upload_and_verify(args: argparse.Namespace) -> dict[str, Any]:
    from googleapiclient.http import MediaFileUpload

    archive = args.archive.resolve()
    if not archive.is_file() or archive.is_symlink():
        raise ValueError("archive must be a regular non-symlink file")
    if not BACKUP_NAME_RE.fullmatch(archive.name):
        raise ValueError("archive filename does not match the Cognee backup prefix")
    if not args.credentials.is_file():
        raise ValueError("service-account credentials file is unavailable")

    local_size = archive.stat().st_size
    local_sha = sha256_file(archive)
    service, credentials = drive_client(args.credentials, args.subject)
    folder = resolve_folder_identity(
        service,
        args.folder_id,
        expected_name=args.expected_folder_name,
        expected_parent_id=args.expected_parent_id,
    )
    folder_id = str(folder["id"])
    media = MediaFileUpload(str(archive), mimetype="application/gzip", resumable=True)
    uploaded = (
        service.files()
        .create(
            body={"name": archive.name, "parents": [folder_id]},
            media_body=media,
            fields="id,name,size,modifiedTime",
        )
        .execute()
    )
    file_id = str(uploaded["id"])
    remote_size, remote_sha = full_readback_sha256(credentials, file_id)
    verified = remote_size == local_size and remote_sha == local_sha
    if not verified:
        raise RuntimeError("remote read-back verification failed")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=args.remote_retention_days)
    remote_pruned: list[str] = []
    if args.remote_retention_days > 0:
        files = list_folder_files(service, folder_id)
        verified_remote = load_remote_verified(archive.parent)
        for prune_id in select_remote_prune_ids(
            files, cutoff=cutoff, current_id=file_id, verified=verified_remote,
            folder_id=folder_id,
        ):
            service.files().update(fileId=prune_id, body={"trashed": True}).execute()
            remote_pruned.append(prune_id)

    local_pruned: list[str] = []
    if args.local_retention_days > 0:
        local_cutoff = now.timestamp() - args.local_retention_days * 86400
        verified_local = load_local_verified(archive.parent)
        for path in select_local_prune_paths(
            archive.parent, cutoff_epoch=local_cutoff, current_path=archive, verified=verified_local
        ):
            os.unlink(path)
            local_pruned.append(path.name)

    return {
        "schema_version": 1,
        "file_id": file_id,
        "folder_id": folder_id,
        "folder_name": folder.get("name"),
        "name": archive.name,
        "size": local_size,
        "archive_sha256": local_sha,
        "remote_readback_size": remote_size,
        "remote_readback_sha256": remote_sha,
        "verification_result": "verified",
        "created_utc": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "remote_pruned_ids": remote_pruned,
        "local_pruned_names": local_pruned,
    }


def _verify_archive_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py verify-archive")
    parser.add_argument("--archive", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.archive.is_file() or args.archive.is_symlink():
        print("drive_backup_error=invalid_archive", file=sys.stderr)
        return 1
    result = verify_backup_archive(args.archive.resolve())
    result["archive"] = args.archive.name
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


def _verify_falkor_inner_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py verify-falkor-inner")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--sums", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.archive.is_file() or args.archive.is_symlink():
        print("drive_backup_error=invalid_inner_archive", file=sys.stderr)
        return 1
    if not args.sums.is_file() or args.sums.is_symlink():
        print("drive_backup_error=invalid_sums", file=sys.stderr)
        return 1
    result = verify_falkor_inner_archive(args.archive.resolve(), args.sums.resolve())
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


def _validate_manifest_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py validate-manifest")
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args(argv)
    manifest_path = args.root / "manifest.json"
    if not manifest_path.is_file():
        print("drive_backup_error=missing_manifest", file=sys.stderr)
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        validate_manifest(manifest, files_root=args.root)
    except (OSError, ValueError) as exc:
        print(f"drive_backup_error=invalid_manifest:{type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"verification_result": "verified_manifest"}, sort_keys=True,
                     separators=(",", ":")))
    return 0


def _restore_dataset_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py restore-dataset-projection")
    parser.add_argument("--mappings", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.mappings.is_file() or args.mappings.is_symlink():
        print("drive_backup_error=invalid_mappings", file=sys.stderr)
        return 1
    try:
        rows = parse_dataset_mappings_tsv(args.mappings.resolve())
    except (OSError, ValueError) as exc:
        print(f"drive_backup_error=invalid_mappings:{type(exc).__name__}", file=sys.stderr)
        return 1
    sys.stdout.write(dataset_database_restore_sql(rows))
    return 0


def _rehydrate_dataset_cli(argv: list[str]) -> int:
    """Rehydrate the sanitized projection's secret columns from runtime-local env.

    Reads ephemeral graph/vector connection settings from the environment (never argv)
    and emits UPDATE SQL to stdout for the existing private pipe to psql. The mappings
    path is the only non-flag argument; secrets never appear on the command line. Any
    missing setting or unsupported provider fails closed with no SQL emitted.
    """
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py rehydrate-dataset-connections")
    parser.add_argument("--mappings", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.mappings.is_file() or args.mappings.is_symlink():
        print("drive_backup_error=invalid_mappings", file=sys.stderr)
        return 1
    try:
        rows = parse_dataset_mappings_tsv(args.mappings.resolve())
        sql = dataset_database_rehydrate_sql(rows)
    except (OSError, ValueError) as exc:
        print(f"drive_backup_error=rehydrate_failed:{type(exc).__name__}", file=sys.stderr)
        return 1
    sys.stdout.write(sql)
    return 0


def _upload_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cognee_backup_drive.py")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--credentials", type=Path,
                        default=Path.home() / ".config/gws/gws-admin-key.json")
    parser.add_argument("--subject", default="blissy48@emeraldvet.com")
    parser.add_argument("--folder-id", required=True,
                        help="canonical Drive folder id; never auto-selected by name")
    parser.add_argument("--expected-folder-name", default=None)
    parser.add_argument("--expected-parent-id", default=None)
    parser.add_argument("--remote-retention-days", type=int, default=30)
    parser.add_argument("--local-retention-days", type=int, default=7)
    args = parser.parse_args(argv)
    if args.remote_retention_days < 0 or args.local_retention_days < 0:
        parser.error("retention values must be non-negative")
    try:
        receipt = upload_and_verify(args)
    except Exception as exc:  # Deliberately sanitized: API exceptions may contain request details.
        print(f"drive_backup_error={type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "verify-archive":
        return _verify_archive_cli(args[1:])
    if args and args[0] == "verify-falkor-inner":
        return _verify_falkor_inner_cli(args[1:])
    if args and args[0] == "validate-manifest":
        return _validate_manifest_cli(args[1:])
    if args and args[0] == "restore-dataset-projection":
        return _restore_dataset_cli(args[1:])
    if args and args[0] == "rehydrate-dataset-connections":
        return _rehydrate_dataset_cli(args[1:])
    return _upload_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
