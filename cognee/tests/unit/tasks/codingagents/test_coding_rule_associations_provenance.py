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
async def test_add_rule_associations_uses_stock_upstream_save_path(monkeypatch):
    """2026-09-09: upstream-verbatim selected (mainline preference over the
    former local custom_edges delegation). Save path: add_data_points(ctx=)
    then direct graph add_edges with provenance kwargs, relational ledger
    upsert when not stamped in-graph, and edge indexing."""
    edge = ("rule-id", "chunk-id", "rule_associated_from", {})
    ctx = _ctx()
    add_data_points = _wire_rule_module(monkeypatch, edge)

    graph_engine = SimpleNamespace(add_edges=AsyncMock())
    monkeypatch.setattr(rule_module, "get_graph_engine", AsyncMock(return_value=graph_engine))
    monkeypatch.setattr(
        rule_module,
        "graph_provenance_write_kwargs",
        AsyncMock(return_value={"source_ref_key": None, "pipeline_run_id": None}),
    )
    upsert_edges = AsyncMock()
    monkeypatch.setattr(rule_module, "upsert_edges", upsert_edges)
    index_graph_edges = AsyncMock()
    monkeypatch.setattr(rule_module, "index_graph_edges", index_graph_edges)

    await rule_module.add_rule_associations("please be clear", "rules", ctx=ctx)

    add_data_points.assert_awaited_once()
    await_args = add_data_points.await_args
    assert await_args is not None
    assert "custom_edges" not in await_args.kwargs  # upstream: no delegation kwarg
    assert await_args.kwargs["ctx"] is ctx
    assert await_args.kwargs["data_points"][0].text == "Prefer clarity"

    graph_engine.add_edges.assert_awaited_once_with(
        edge and [edge], source_ref_key=None, pipeline_run_id=None
    )
    upsert_edges.assert_awaited_once_with(
        [edge],
        tenant_id=ctx.user.tenant_id,
        user_id=ctx.user.id,
        dataset_id=ctx.dataset.id,
        data_id=ctx.data_item.id,
        pipeline_run_id=ctx.pipeline_run_id,
    )
    index_graph_edges.assert_awaited_once_with([edge])


def test_add_rule_associations_pins_stock_upstream_persistence_contract():
    source = inspect.getsource(rule_module)

    assert "graph_provenance_write_kwargs" in source
    assert "upsert_edges" in source
    assert "index_graph_edges" in source
    assert ".add_edges(" in source
    assert "custom_edges" not in source
