import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import cognee.tasks.codingagents.coding_rule_associations as rule_module
from cognee.modules.pipelines.models import PipelineContext


def _wire_rule_module(monkeypatch, edge):
    """Patch add_rule_associations' collaborators; return add_data_points."""
    monkeypatch.setattr(rule_module, "get_existing_rules", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        rule_module.LLMGateway,
        "acreate_structured_output",
        AsyncMock(
            return_value=rule_module.RuleSet(rules=[rule_module.Rule(text="Prefer clarity")])
        ),
    )
    monkeypatch.setattr(rule_module, "get_origin_edges", AsyncMock(return_value=[edge]))
    add_data_points = AsyncMock()
    monkeypatch.setattr(rule_module, "add_data_points", add_data_points)
    return add_data_points


def _ctx():
    return PipelineContext(
        user=SimpleNamespace(id=uuid4(), tenant_id=uuid4()),
        dataset=SimpleNamespace(id=uuid4()),
        data_item=SimpleNamespace(id=uuid4()),
        pipeline_run_id=uuid4(),
    )


@pytest.mark.asyncio
async def test_add_rule_associations_delegates_edges_and_context_to_storage(monkeypatch):
    edge = ("rule-id", "chunk-id", "rule_associated_from", {})
    ctx = _ctx()
    add_data_points = _wire_rule_module(monkeypatch, edge)

    await rule_module.add_rule_associations("please be clear", "rules", ctx=ctx)

    add_data_points.assert_awaited_once()
    await_args = add_data_points.await_args
    assert await_args is not None
    assert await_args.kwargs["custom_edges"] == [edge]
    assert await_args.kwargs["ctx"] is ctx
    assert await_args.kwargs["data_points"][0].text == "Prefer clarity"


def test_add_rule_associations_has_no_direct_edge_persistence_path():
    source = inspect.getsource(rule_module)

    assert "graph_provenance_write_kwargs" not in source
    assert "upsert_edges" not in source
    assert "index_graph_edges" not in source
    assert ".add_edges(" not in source
