"""Deprecated import path of ``memify()`` (SDK-1115), kept for one release.

Until SDK-1115 this module held the public ``cognee.memify``. It now forwards
to the deprecated shim in ``cognee.api.v1.memify``, with the same signature
and behaviour. The internal runner the improve stages use is
``cognee.modules.memify.run_memify_tasks``.
"""

import json
import warnings
from collections.abc import Sequence
from importlib import import_module
from typing import Any
from uuid import UUID

from cognee.modules.data.constants import DEFAULT_DATASET_NAME
from cognee.modules.engine.models.node_set import NodeSet
from cognee.modules.pipelines.tasks.task import Task
from cognee.modules.users.models import User

_MEMIFY_TASK_NAME_MAP = {
    # Public improve/memify API task names for entity-description consolidation.
    "get_entities_with_neighborhood": "cognee.memify_pipelines.consolidate_entity_descriptions.get_entities_with_neighborhood",
    "generate_consolidated_entities": "cognee.memify_pipelines.consolidate_entity_descriptions.generate_consolidated_entities",
    "add_data_points": "cognee.tasks.storage.add_data_points",
}


def _resolve_task_reference(task_reference: Task | str) -> Task:
    """Resolve API-provided task names into Task instances.

    The Python API accepts Task objects, while the HTTP DTO documents task lists
    as strings. Support simple registered names plus fully-qualified function
    paths so POST /api/v1/improve can run enrichment pipelines.
    """
    if isinstance(task_reference, Task):
        return task_reference
    if not isinstance(task_reference, str):
        raise TypeError(
            f"Memify task references must be Task objects or strings, got {type(task_reference).__name__}."
        )

    dotted_path = _MEMIFY_TASK_NAME_MAP.get(task_reference, task_reference)
    module_path, _, attribute_name = dotted_path.rpartition(".")
    if not module_path or not attribute_name:
        raise ValueError(f"Unknown memify task reference: {task_reference!r}")

    module = import_module(module_path)
    executable = getattr(module, attribute_name)
    return Task(executable)


def _resolve_task_list(task_list: list[Task] | list[str]) -> list[Task]:
    return [_resolve_task_reference(task_reference) for task_reference in task_list]


def _task_list_contains(task_list: list[Task], task_name: str) -> bool:
    return any(getattr(task.executable, "__name__", "") == task_name for task in task_list)


def _merge_node_name_into_data(data: Any | None, node_name: list[str] | None) -> Any:
    """Expose top-level improve/memify node_name to custom extraction tasks.

    The standard memify path only uses node_name when no explicit data is passed.
    Entity consolidation needs a JSON control payload (for example limit), so
    merge the filter into that payload instead of letting it be ignored.
    """
    if not node_name:
        return data

    if isinstance(data, str):
        stripped_data = data.strip()
        if stripped_data:
            try:
                parsed_data: dict[str, Any] = json.loads(stripped_data)
            except json.JSONDecodeError:
                parsed_data = {"value": data}
        else:
            parsed_data = {}
    elif isinstance(data, dict):
        parsed_data = dict(data)
    elif data is None:
        parsed_data = {}
    else:
        return data

    if "nodeName" not in parsed_data:
        parsed_data["nodeName"] = node_name
    return json.dumps(parsed_data)


async def memify(
    extraction_tasks: Sequence[Task | str] | None = None,
    enrichment_tasks: Sequence[Task | str] | None = None,
    data: Any | None = None,
    dataset: str | UUID = DEFAULT_DATASET_NAME,
    user: User = None,
    node_type: type | None = NodeSet,
    node_name: list[str] | None = None,
    vector_db_config: dict | None = None,
    graph_db_config: dict | None = None,
    run_in_background: bool = False,
):
    """Deprecated: same as ``cognee.memify()``. Removed in the next release."""
    from cognee.api.v1.memify.memify import MEMIFY_DEPRECATION_MESSAGE, run_legacy_memify

    warnings.warn(MEMIFY_DEPRECATION_MESSAGE, FutureWarning, stacklevel=2)
    return await run_legacy_memify(
        extraction_tasks=extraction_tasks,
        enrichment_tasks=enrichment_tasks,
        data=data,
        dataset=dataset,
        user=user,
        node_type=node_type,
        node_name=node_name,
        vector_db_config=vector_db_config,
        graph_db_config=graph_db_config,
        run_in_background=run_in_background,
    )
