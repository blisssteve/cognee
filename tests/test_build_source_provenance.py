"""Pure-stdlib fixture checks for the installed-source build gate."""

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "verify_installed_cognee_fixture", ROOT / "patches/verify_installed_cognee.py"
)
assert SPEC is not None and SPEC.loader is not None
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)


class SourceProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source/cognee"
        self.installed = self.root / "site/cognee"
        (self.source / "modules/migration").mkdir(parents=True)
        (self.source / "__init__.py").write_text("raise RuntimeError('must not import Cognee')\n")
        (self.source / "modules/migration/export.py").write_text("VALUE = 'current'\n")
        shutil.copytree(self.source, self.installed)
        dist = type(
            "FakeDistribution",
            (),
            {"version": "1.6.8", "locate_file": lambda obj, path: self.installed},
        )()
        self.mock = patch.object(GATE.metadata, "distribution", return_value=dist)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def test_matching_source_without_import(self):
        result = GATE.verify(self.source, "1.6.8")
        self.assertEqual(result["status"], "verified_installed_source")
        self.assertEqual(result["python_files_verified"], 2)

    def test_stale_source_rejected(self):
        (self.installed / "modules/migration/export.py").write_text("VALUE = 'stale'\n")
        with self.assertRaisesRegex(ValueError, "installed/source mismatch"):
            GATE.verify(self.source, "1.6.8")

    def test_missing_file_rejected(self):
        (self.installed / "modules/migration/export.py").rename(
            self.installed / "modules/migration/export.saved"
        )
        with self.assertRaisesRegex(ValueError, "installed/source mismatch"):
            GATE.verify(self.source, "1.6.8")

    def test_unexpected_installed_file_rejected(self):
        (self.installed / "stale_module.py").write_text("VALUE = 'obsolete'\n")
        with self.assertRaisesRegex(ValueError, "unexpected installed Python files"):
            GATE.verify(self.source, "1.6.8")

    def test_wrong_version_rejected(self):
        with self.assertRaisesRegex(ValueError, "installed version"):
            GATE.verify(self.source, "1.6.6")

    def test_source_alias_rejected(self):
        with patch.object(
            GATE.metadata,
            "distribution",
            return_value=type(
                "AliasDistribution",
                (),
                {"version": "1.6.8", "locate_file": lambda obj, path: self.source},
            )(),
        ):
            with self.assertRaisesRegex(ValueError, "resolves to source"):
                GATE.verify(self.source, "1.6.8")

    def test_api_gate_precedes_import_and_follows_install(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        install = dockerfile.index("--no-cache --reinstall --no-deps /app")
        gate = dockerfile.index("RUN /app/.venv/bin/python /tmp/verify_installed_cognee.py")
        adapter = dockerfile.index("RUN /app/.venv/bin/python /tmp/patch_adapter.py")
        gliner = dockerfile.index("/app/.venv/bin/python -m cognee.tasks.graph.gliner_demo.install")
        self.assertLess(install, gate)
        self.assertLess(gate, adapter)
        self.assertGreater(
            dockerfile.rindex("RUN /app/.venv/bin/python /tmp/verify_installed_cognee.py"), gliner
        )
        syncs = [line for line in dockerfile.splitlines() if "uv sync " in line]
        self.assertEqual(len(syncs), 2)
        self.assertTrue(all("--frozen" in line and "--extra tracing" in line for line in syncs))

    def test_verifier_is_explicitly_allowed_in_build_context(self):
        ignore = (ROOT / ".dockerignore").read_text().splitlines()
        self.assertIn("patches/*", ignore)
        self.assertIn("!patches/verify_installed_cognee.py", ignore)
        self.assertGreater(
            ignore.index("!patches/verify_installed_cognee.py"), ignore.index("patches/*")
        )
        self.assertIn(".env", ignore)
        self.assertIn(".env.*", ignore)

    def test_mcp_clean_install_and_gate_before_import(self):
        dockerfile = (ROOT / "cognee-mcp/Dockerfile").read_text()
        install = dockerfile.index(
            "uv pip install --python /app/.venv/bin/python --no-cache --reinstall --no-deps /app/cognee-core"
        )
        self.assertNotIn(
            "COPY --chown=cognee:cognee ./cognee /app/.venv/lib/python3.12/site-packages/cognee",
            dockerfile,
        )
        gate = dockerfile.index(
            "RUN /app/.venv/bin/python /tmp/verify_installed_cognee.py --source /tmp/cognee-build-source --version"
        )
        imported = dockerfile.index("from cognee_db_workers._kuzu_helpers import")
        self.assertLess(install, gate)
        self.assertLess(gate, imported)

    def test_both_image_gates_and_locks_match_core_source_version(self):
        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        for directory, gate_count in ((ROOT, 2), (ROOT / "cognee-mcp", 1)):
            with self.subTest(directory=directory):
                recipe = (directory / "Dockerfile").read_text()
                gates = [
                    line
                    for line in recipe.splitlines()
                    if line.startswith("RUN /app/.venv/bin/python /tmp/verify_installed_cognee.py ")
                ]
                self.assertEqual(len(gates), gate_count)
                self.assertTrue(all(line.endswith(f" --version {version}") for line in gates))
                lock = tomllib.loads((directory / "uv.lock").read_text())
                self.assertEqual(
                    [p["version"] for p in lock["package"] if p["name"] == "cognee"], [version]
                )

    def test_leftover_package_files_rejected(self):
        # Rationale: copying source files over an existing PyPI wheel installation
        # leaves behind extraneous files (e.g. tests/*.py or removed modules) that fail
        # source provenance verification. A clean reinstall without leftover files is required.
        (self.installed / "tests").mkdir(parents=True)
        (self.installed / "tests/leftover_test.py").write_text("# leftover from PyPI wheel\n")
        with self.assertRaisesRegex(ValueError, "unexpected installed Python files"):
            GATE.verify(self.source, "1.6.8")


if __name__ == "__main__":
    unittest.main()
