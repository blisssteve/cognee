from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


class DummySpan:
    def __init__(self):
        self.attributes = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def set_attribute(self, key, value):
        self.attributes[key] = value


@pytest.mark.asyncio
async def test_global_context_index_pipeline_calls_memify(monkeypatch):
    from cognee.memify_pipelines import global_context_index as pipeline_module

    memify_mock = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(pipeline_module, "memify", memify_mock)

    user = SimpleNamespace(id="user-id")

    result = await pipeline_module.global_context_index_pipeline(
        user=user,
        dataset="docs",
        max_bucket_size=7,
        placement_distance_threshold=0.8,
        rebuild=True,
        bucketing_strategy="graph",
        min_overlap=0.2,
    )

    assert result == {"status": "ok"}
    memify_mock.assert_awaited_once()
    call_kwargs = memify_mock.await_args.kwargs
    assert call_kwargs["dataset"] == "docs"
    assert call_kwargs["data"] == [{}]
    assert call_kwargs["user"] is user
    assert call_kwargs["run_in_background"] is False
    assert len(call_kwargs["extraction_tasks"]) == 1
    assert len(call_kwargs["enrichment_tasks"]) == 1
    task_kwargs = call_kwargs["enrichment_tasks"][0].default_params["kwargs"]
    assert task_kwargs["bucketing_strategy"] == "graph"
    assert task_kwargs["min_overlap"] == 0.2


@pytest.mark.asyncio
@pytest.mark.parametrize("build_global_context_index", [False, True])
async def test_improve_global_context_index_opt_in(monkeypatch, build_global_context_index):
    import cognee.shared.utils as shared_utils

    improve_module = import_module("cognee.api.v1.improve.improve")
    serve_state = import_module("cognee.api.v1.serve.state")
    memify_module = import_module("cognee.modules.memify")
    pipeline_module = import_module("cognee.memify_pipelines.global_context_index")
    monkeypatch.setattr(shared_utils, "send_telemetry", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve_state, "get_remote_client", lambda: None)
    monkeypatch.setattr(improve_module, "new_span", lambda _: DummySpan())

    memify_mock = AsyncMock(return_value={"status": "memify-ok"})
    global_context_mock = AsyncMock(return_value={"status": "global-context-ok"})
    monkeypatch.setattr(memify_module, "memify", memify_mock)
    monkeypatch.setattr(pipeline_module, "global_context_index_pipeline", global_context_mock)
    # Write-level dataset resolution hits the relational DB — stub it out.
    resolved = SimpleNamespace(id=uuid4(), name="docs")
    monkeypatch.setattr(
        improve_module,
        "resolve_authorized_user_datasets",
        AsyncMock(side_effect=lambda dataset, user: (user, [resolved])),
    )

    user = SimpleNamespace(id="user-id")

    result = await improve_module.improve(
        dataset="docs",
        user=user,
        build_global_context_index=build_global_context_index,
    )

    assert result == {"status": "memify-ok"}
    memify_mock.assert_awaited_once()
    if build_global_context_index:
        global_context_mock.assert_awaited_once_with(
            user=user,
            dataset="docs",
            run_in_background=False,
            bucketing_strategy="graph",
            max_bucket_size=4,
        )
    else:
        global_context_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_improve_skips_global_context_index_in_background(monkeypatch):
    import cognee.shared.utils as shared_utils

    improve_module = import_module("cognee.api.v1.improve.improve")
    serve_state = import_module("cognee.api.v1.serve.state")
    memify_module = import_module("cognee.modules.memify")
    pipeline_module = import_module("cognee.memify_pipelines.global_context_index")
    monkeypatch.setattr(shared_utils, "send_telemetry", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve_state, "get_remote_client", lambda: None)
    monkeypatch.setattr(improve_module, "new_span", lambda _: DummySpan())

    memify_mock = AsyncMock(return_value={"status": "memify-ok"})
    global_context_mock = AsyncMock(return_value={"status": "global-context-ok"})
    monkeypatch.setattr(memify_module, "memify", memify_mock)
    monkeypatch.setattr(pipeline_module, "global_context_index_pipeline", global_context_mock)
    # Write-level dataset resolution hits the relational DB — stub it out.
    resolved = SimpleNamespace(id=uuid4(), name="docs")
    monkeypatch.setattr(
        improve_module,
        "resolve_authorized_user_datasets",
        AsyncMock(side_effect=lambda dataset, user: (user, [resolved])),
    )

    result = await improve_module.improve(
        dataset="docs",
        user=SimpleNamespace(id="user-id"),
        run_in_background=True,
        build_global_context_index=True,
    )

    assert result == {"status": "memify-ok"}
    memify_mock.assert_awaited_once()
    global_context_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_node_name", "expected_node_name"),
    [
        (
            None,
            [
                "user_sessions_from_cache:session-1",
                "agent_trace_feedbacks:session-1",
                "session_learnings:session-1",
                "user_sessions_from_cache:session-2",
                "agent_trace_feedbacks:session-2",
                "session_learnings:session-2",
            ],
        ),
        (["explicit-scope"], ["explicit-scope"]),
    ],
)
@pytest.mark.parametrize("run_in_background", [False, True])
async def test_session_improve_bounds_default_enrichment(
    monkeypatch, requested_node_name, expected_node_name, run_in_background
):
    import cognee.shared.utils as shared_utils

    improve_module = import_module("cognee.api.v1.improve.improve")
    serve_state = import_module("cognee.api.v1.serve.state")
    memify_module = import_module("cognee.modules.memify")
    monkeypatch.setattr(shared_utils, "send_telemetry", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve_state, "get_remote_client", lambda: None)
    monkeypatch.setattr(improve_module, "new_span", lambda _: DummySpan())
    monkeypatch.setattr(improve_module, "_bridge_sessions", AsyncMock())
    monkeypatch.setattr(improve_module, "_persist_session_traces", AsyncMock())
    monkeypatch.setattr(improve_module, "_extract_agent_context", AsyncMock(return_value=0))
    monkeypatch.setattr(improve_module, "_distill_sessions", AsyncMock(return_value=0))
    memify_mock = AsyncMock(return_value={"status": "memify-ok"})
    monkeypatch.setattr(memify_module, "memify", memify_mock)
    user = SimpleNamespace(id=uuid4())
    resolved_dataset = SimpleNamespace(id=uuid4(), name="docs")
    resolve_datasets_mock = AsyncMock(return_value=(user, [resolved_dataset]))
    monkeypatch.setattr(
        improve_module,
        "resolve_authorized_user_datasets",
        resolve_datasets_mock,
    )

    result = await improve_module.improve(
        dataset="docs",
        user=user,
        session_ids=["session-1", "session-2"],
        node_name=requested_node_name,
        run_in_background=run_in_background,
    )

    assert result == {"status": "memify-ok"}
    resolve_datasets_mock.assert_awaited_once_with("docs", user)
    assert memify_mock.await_args is not None
    assert memify_mock.await_args.kwargs["node_name"] == expected_node_name
    assert memify_mock.await_args.kwargs["run_in_background"] is run_in_background


@pytest.mark.asyncio
async def test_session_enrichment_scope_uses_nodeset_projection_not_full_graph():
    from cognee.api.v1.improve.improve import get_session_enrichment_node_sets
    from cognee.modules.engine.models.node_set import NodeSet
    from cognee.modules.retrieval.utils.brute_force_triplet_search import get_memory_fragment

    graph_engine = SimpleNamespace(
        get_nodeset_subgraph=AsyncMock(
            return_value=(
                [("node-1", {"id": "node-1"}), ("node-2", {"id": "node-2"})],
                [("node-1", "node-2", "RELATED_TO", {})],
            )
        ),
        get_graph_data=AsyncMock(side_effect=AssertionError("full graph projection invoked")),
    )

    session_node_sets = get_session_enrichment_node_sets(["session-1"])
    memory_fragment = await get_memory_fragment(
        node_type=NodeSet,
        node_name=session_node_sets,
        graph_engine=graph_engine,
    )

    graph_engine.get_nodeset_subgraph.assert_awaited_once_with(
        node_type=NodeSet,
        node_name=session_node_sets,
        node_name_filter_operator="OR",
    )
    graph_engine.get_graph_data.assert_not_awaited()
    assert set(memory_fragment.nodes) == {"node-1", "node-2"}


def test_improve_payload_global_context_index_defaults_to_false():
    router_module = import_module("cognee.api.v1.improve.routers.get_improve_router")

    payload = router_module.ImprovePayloadDTO(dataset_name="docs")
    enabled_payload = router_module.ImprovePayloadDTO(
        dataset_name="docs",
        build_global_context_index=True,
    )

    assert payload.build_global_context_index is False
    assert enabled_payload.build_global_context_index is True
