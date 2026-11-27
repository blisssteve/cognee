import importlib
import pathlib
import runpy
import zipfile
from types import SimpleNamespace

import pytest

ADAPTER_MODULE = "cognee_community_hybrid_adapter_falkor.falkor_adapter"
PROJECT_ROOT = next(
    parent
    for parent in pathlib.Path(__file__).resolve().parents
    if (parent / "patches" / "patch_adapter.py").is_file()
)
PATCH_SCRIPT = PROJECT_ROOT / "patches" / "patch_adapter.py"
PINNED_WHEEL = PROJECT_ROOT / "patches" / "cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl"


def _installed_adapter_bytes() -> bytes:
    with zipfile.ZipFile(PINNED_WHEEL) as zf:
        return zf.read("cognee_community_hybrid_adapter_falkor/falkor_adapter.py")


def _run_patch(monkeypatch: pytest.MonkeyPatch, adapter_path: pathlib.Path) -> None:
    original_import_module = importlib.import_module

    def import_module(name: str, package: str | None = None):
        if name == ADAPTER_MODULE:
            return SimpleNamespace(__file__=str(adapter_path))
        return original_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", import_module)
    runpy.run_path(str(PATCH_SCRIPT), run_name="__main__")


def test_patch_adds_seed_anchored_id_filter_and_is_idempotent(tmp_path, monkeypatch):
    adapter_path = tmp_path / "falkor_adapter.py"
    adapter_path.write_bytes(_installed_adapter_bytes())

    _run_patch(monkeypatch, adapter_path)
    first_pass = adapter_path.read_text()
    _run_patch(monkeypatch, adapter_path)

    assert adapter_path.read_text() == first_pass
    assert "MATCH (seed)-[r]->(other)" in first_pass
    assert "MATCH (other)-[r]->(seed)" in first_pass
    assert "MATCH (src)-[r]->(dst)" not in first_pass
    assert "edge_by_key: dict[tuple[str, str, str], EdgeData]" in first_pass


def test_patch_rejects_preexisting_unbounded_id_filter(tmp_path, monkeypatch):
    import re as _re

    adapter_path = tmp_path / "falkor_adapter.py"
    adapter_path.write_bytes(_installed_adapter_bytes())
    _run_patch(monkeypatch, adapter_path)
    source = adapter_path.read_text()
    bad_method = """    async def get_id_filtered_graph_data(self, target_ids: list[str]):
        result = await self.query(
            "MATCH (src)-[r]->(dst) WHERE src.id IN $target_ids OR dst.id IN $target_ids",
            {"target_ids": target_ids},
        )
        return result

"""
    # Replace the deployed (good) method with a single bad one — not prepend a
    # duplicate. The build always sees exactly one definition; prepending would
    # leave good+bad, and a first-match `find()` guard would pass over the bad
    # copy. The hardened guard now requires exactly one definition.
    source, replacements = _re.subn(
        r"    async def get_id_filtered_graph_data\(.*?\n(?=    async def )",
        bad_method,
        source,
        count=1,
        flags=_re.DOTALL,
    )
    assert replacements == 1, "test setup: could not locate the deployed method to replace"
    adapter_path.write_text(source)

    with pytest.raises(RuntimeError, match="seed-anchored ID-filtered retrieval"):
        _run_patch(monkeypatch, adapter_path)


def test_patch_self_heals_unbounded_stream_graph_data(tmp_path, monkeypatch):
    """A stale/unbounded stream_graph_data in the file is replaced, not left.

    The patch fully owns stream_graph_data + _ro_query: it removes any prior
    copy (old shape, bad shape, or duplicate) and reinserts the canonical
    bounded keyset implementation, so a drifted deployed file is repaired by
    re-running the patch instead of diverging (the F-5-class hazard an
    insert-only patch would suffer). The build guard then validates the
    canonical output.
    """
    import re as _re

    adapter_path = tmp_path / "falkor_adapter.py"
    adapter_path.write_bytes(_installed_adapter_bytes())
    _run_patch(monkeypatch, adapter_path)
    source = adapter_path.read_text()
    bad_stream = """    async def stream_graph_data(self, batch_size: int = 1000):
        return await self.get_graph_data()

"""
    source, replacements = _re.subn(
        r"    async def stream_graph_data\(.*?\n(?=    async def )",
        bad_stream,
        source,
        count=1,
        flags=_re.DOTALL,
    )
    assert replacements == 1, "test setup: could not locate stream_graph_data to replace"
    adapter_path.write_text(source)

    _run_patch(monkeypatch, adapter_path)  # must not raise: bad method is overwritten

    patched = adapter_path.read_text()
    # The bad one-line method is gone: the patch owns stream_graph_data, so it
    # removed the stale def and reinserted the canonical bounded one. Other
    # methods legitimately call get_graph_data() as a no-filter fallback, so
    # prove replacement via exactly-one-def + keyset markers, not substring
    # absence.
    assert patched.count("async def stream_graph_data(") == 1
    assert patched.count("async def _ro_query(") == 1
    assert "WHERE ID(n) = $source_id AND ID(r) > $edge_water" in patched
    assert "ORDER BY ID(r) LIMIT $edge_batch" in patched
    assert "properties(r), n.id, m.id" in patched
    assert 'erow[5] or props.get("source_node_id")' in patched
    assert 'erow[6] or props.get("target_node_id")' in patched
    assert "asyncio.to_thread(graph.ro_query" in patched
    # The old source-range edge predicate (whole-edge-table rescan) must not
    # survive anywhere in the patched method body.
    assert "ID(n) > $low AND ID(n) <= $high" not in patched


def test_fresh_subprocess_direct_handler_import_registers_falkor_handlers(tmp_path):
    """Importing supported_dataset_database_handlers directly in a fresh Python
    process must register falkor_graph_local and falkor_vector_local without
    hitting a circular-import TypeError on use_dataset_database_handler."""
    import importlib.util
    import json
    import os
    import subprocess
    import sys

    wheel_dir = tmp_path / "wheel"
    with zipfile.ZipFile(PINNED_WHEEL) as zf:
        zf.extractall(wheel_dir)

    if importlib.util.find_spec("falkordb") is None:
        falkordb_pkg = wheel_dir / "falkordb"
        (falkordb_pkg / "asyncio").mkdir(parents=True)
        (falkordb_pkg / "__init__.py").write_text(
            "class FalkorDB:\n    pass\nclass Graph:\n    pass\n"
        )
        (falkordb_pkg / "asyncio" / "__init__.py").write_text(
            "class FalkorDB:\n    pass\n"
        )

    empty_env = tmp_path / "empty.env"
    empty_env.write_text("")

    probe_code = (
        "import json; "
        "from cognee.infrastructure.databases.dataset_database_handler.supported_dataset_database_handlers "
        "import supported_dataset_database_handlers; "
        "print('FALKOR_HANDLERS:' + json.dumps({"
        "'graph': supported_dataset_database_handlers['falkor_graph_local']['handler_provider'], "
        "'vector': supported_dataset_database_handlers['falkor_vector_local']['handler_provider']"
        "}))"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path),
        "COGNEE_ENV_FILE": str(empty_env),
        "SYSTEM_ROOT_DIRECTORY": str(tmp_path / "sys"),
        "DATA_ROOT_DIRECTORY": str(tmp_path / "data"),
        "PYTHONPATH": f"{wheel_dir}{os.pathsep}{PROJECT_ROOT}",
        "LITELLM_MODE": "PRODUCTION",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    marker = next(
        line for line in proc.stdout.splitlines() if line.startswith("FALKOR_HANDLERS:")
    )
    payload = json.loads(marker.removeprefix("FALKOR_HANDLERS:"))
    assert payload == {"graph": "falkor", "vector": "falkor"}
