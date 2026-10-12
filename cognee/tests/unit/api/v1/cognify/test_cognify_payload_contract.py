"""Bounded regression for the Cognify REST payload contract after D1-D3.

Locks in three properties of the stock-first merge in one place:

1. ``CognifyPayloadDTO.data_per_batch`` has exactly ONE field declaration whose
   default is ``None`` — the shadowed ``Field(default=20, ...)`` duplicate
   (review finding D1) must stay deleted, so an omitted value defers to the
   env-aware runtime default instead of silently becoming 20.
2. An explicit ``data_per_batch`` survives parsing unchanged.
3. The stock contradiction controls are gone from the REST surface: no DTO
   field, no ``cognify()`` parameter, and no deleted legacy task module comes
   back. (The runtime TypeError guard for ``functional_relationships`` and the
   ``CONTRADICTION_DETECTION`` warning shim are covered by
   ``cognee/tests/unit/modules/cognify/test_removed_contradiction_options.py``.)

Import-and-parse only: no DB, provider, network, or filesystem access.
"""

import ast
import importlib
import importlib.util
import inspect

import pytest

router_module = importlib.import_module("cognee.api.v1.cognify.routers.get_cognify_router")
cognify_module = importlib.import_module("cognee.api.v1.cognify.cognify")

CognifyPayloadDTO = router_module.CognifyPayloadDTO

# Legacy contradiction/temporal-subsystem control names (base-only, removed by
# upstream SDK-880 and retired stock-first by this merge).
CONTRADICTION_CONTROLS = (
    "check_contradictions",
    "functional_relationships",
)

# Task/utility modules deleted by the merge; none may return to the import system.
DELETED_MODULES = (
    "cognee.tasks.graph.detect_contradictions",
    "cognee.tasks.graph.resolve_temporal_contradictions",
    "cognee.modules.graph.utils.temporal_conflict_resolver",
)


def _count_dto_declarations(source: str) -> int:
    """Count annotated ``data_per_batch`` assignments in the DTO body."""
    return sum(
        1
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "data_per_batch"
    )


def test_data_per_batch_declared_once_with_none_default():
    # D1: exactly one declaration, default None, no residual 20 anywhere in
    # the DTO source. A second declaration would re-shadow the default and a
    # field reorder would silently flip the wire default back to 20.
    source = inspect.getsource(CognifyPayloadDTO)
    assert _count_dto_declarations(source) == 1
    assert "default=20" not in source
    assert CognifyPayloadDTO.model_fields["data_per_batch"].default is None


def test_omitted_data_per_batch_is_none(monkeypatch):
    # Omitted -> None regardless of env: the DTO itself must not resolve the
    # env default, so the router forwards None and cognify() applies
    # COGNEE_DATA_PER_BATCH at runtime.
    monkeypatch.setenv("COGNEE_DATA_PER_BATCH", "3")
    assert CognifyPayloadDTO().data_per_batch is None


def test_explicit_data_per_batch_is_retained():
    assert CognifyPayloadDTO(data_per_batch=8).data_per_batch == 8


def test_env_aware_default_applied_when_payload_omits_value(monkeypatch):
    # The effective default chain: DTO None -> env value -> fallback 4.
    monkeypatch.setenv("COGNEE_DATA_PER_BATCH", "3")
    assert cognify_module._get_default_data_per_batch() == 3
    monkeypatch.delenv("COGNEE_DATA_PER_BATCH", raising=False)
    assert cognify_module._get_default_data_per_batch() == 4


def test_router_docstring_documents_env_default_not_20():
    # D2: the OpenAPI description (the nested cognify() docstring) must not
    # advertise a default of 20; the data_per_batch line points at the env var.
    router = router_module.get_cognify_router()
    descriptions = " ".join(
        getattr(route, "description", "") or "" for route in router.routes
    )
    flattened = " ".join(descriptions.split())
    assert "Defaults to 20" not in flattened
    assert "COGNEE_DATA_PER_BATCH" in flattened


@pytest.mark.parametrize("control", CONTRADICTION_CONTROLS)
def test_contradiction_controls_removed_from_dto(control):
    # InDTO ignores unknown keys, so absence — not rejection — is the wire
    # contract: a legacy key must not bind a field under either naming.
    assert control not in CognifyPayloadDTO.model_fields
    payload = CognifyPayloadDTO.model_validate({control: True})
    assert getattr(payload, control, None) is None


@pytest.mark.parametrize("control", CONTRADICTION_CONTROLS)
def test_contradiction_controls_removed_from_cognify_signature(control):
    params = inspect.signature(cognify_module.cognify).parameters
    assert control not in params


def test_update_status_lock_stays_removed():
    # D3: the dead module-level lock stays deleted, and the asyncio import
    # went with it (nothing else in the module uses it).
    assert not hasattr(cognify_module, "update_status_lock")
    tree = ast.parse(inspect.getsource(cognify_module))
    asyncio_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and (
            getattr(node, "module", None) == "asyncio"
            or any(alias.name.split(".")[0] == "asyncio" for alias in node.names)
        )
    ]
    assert asyncio_imports == []


@pytest.mark.parametrize("module_name", DELETED_MODULES)
def test_contradiction_task_modules_stay_deleted(module_name):
    assert importlib.util.find_spec(module_name) is None
