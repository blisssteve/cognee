"""Regression tests for the resolve_data_directories import binding in the task runners.

The package-level import ``from cognee.tasks.ingestion import resolve_data_directories``
is ambiguous: the ``cognee.tasks.ingestion`` subpackage exposes both a submodule and a
function named ``resolve_data_directories``. Depending on import order the bound name can
resolve to the *module* rather than the function, at which point
``await resolve_data_directories(data)`` raises ``TypeError: 'module' object is not
callable``. The runners must bind the function itself.
"""

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "cognee.modules.pipelines.operations.run_tasks",
        "cognee.modules.pipelines.operations.run_tasks_distributed",
    ],
)
def test_runner_binds_resolve_data_directories_function_in_fresh_process(module_name):
    """Exercise the import order that previously bound the ingestion submodule."""
    script = """
import importlib
import sys
import types

runner = importlib.import_module(sys.argv[1])
from cognee.tasks.ingestion.resolve_data_directories import resolve_data_directories

bound = runner.resolve_data_directories
assert not isinstance(bound, types.ModuleType)
assert callable(bound)
assert bound is resolve_data_directories
"""
    env = os.environ.copy()
    env.pop("LLM_ARGS", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    subprocess.run(
        [sys.executable, "-c", script, module_name],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
