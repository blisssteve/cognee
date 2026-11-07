"""Fail closed unless installed Cognee Python files match the build checkout.

Uses distribution metadata and bytes only: importing this verifier never imports
Cognee or reads its application configuration. Run before any build-time Cognee
imports, and again after installers which could replace the distribution.
"""

from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
import json
from pathlib import Path
import sys


def verify(source: Path, expected_version: str) -> dict:
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("source must name the Cognee package directory")
    dist = metadata.distribution("cognee")
    if dist.version != expected_version:
        raise ValueError(f"installed version {dist.version!r} != {expected_version!r}")
    installed = Path(str(dist.locate_file("cognee"))).resolve(strict=True)
    if installed == source:
        raise ValueError("installed package resolves to source; cannot verify a non-editable build")
    paths = sorted(source.rglob("*.py"))
    if not paths or not (source / "modules/migration/export.py").is_file():
        raise ValueError("source checkout is incomplete")
    expected_paths = {src.relative_to(source) for src in paths}
    installed_paths = {dst.relative_to(installed) for dst in installed.rglob("*.py")}
    unexpected = sorted(str(path) for path in installed_paths - expected_paths)
    if unexpected:
        raise ValueError(f"unexpected installed Python files ({len(unexpected)}): {unexpected[:20]}")
    mismatches = []
    for src in paths:
        relative = src.relative_to(source)
        dst = installed / relative
        if src.is_symlink() or not dst.is_file() or dst.is_symlink():
            mismatches.append(str(relative))
            continue
        if hashlib.sha256(src.read_bytes()).digest() != hashlib.sha256(dst.read_bytes()).digest():
            mismatches.append(str(relative))
    if mismatches:
        raise ValueError(f"installed/source mismatch ({len(mismatches)} files): {mismatches[:20]}")
    return {
        "status": "verified_installed_source",
        "version": dist.version,
        "source": str(source),
        "installed": str(installed),
        "python_files_verified": len(paths),
        "export_sha256": hashlib.sha256((source / "modules/migration/export.py").read_bytes()).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        result = verify(args.source, args.version)
    except Exception as exc:
        print(json.dumps({"status": "failed_installed_source", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
