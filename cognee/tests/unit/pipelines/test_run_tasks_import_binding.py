import subprocess
import sys
from pathlib import Path


def test_run_tasks_import_binding_is_function_not_module():
    """Regression test for the import-order circular-import bug (fixed e6ed938b6).

    Importing cognee.modules.pipelines.operations.run_tasks before the
    cognee.tasks.ingestion package finished initializing used to bind
    resolve_data_directories to the SUBMODULE instead of the re-exported
    function, raising "TypeError: 'module' object is not callable" at
    pipeline runtime (broke POST /api/v1/add and background remember()).

    A subprocess importing ONLY run_tasks reproduces the worst-case import
    order deterministically.
    """
    repo_root = Path(__file__).resolve().parents[3]
    code = (
        "import cognee.modules.pipelines.operations.run_tasks as rt; "
        "import types; "
        "assert not isinstance(rt.resolve_data_directories, types.ModuleType), "
        "'resolve_data_directories bound to module (circular-import shadowing)'; "
        "assert callable(rt.resolve_data_directories)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=repo_root,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, (
        f"Import-order binding regression reproduced:\n{result.stderr[-2000:]}"
    )
