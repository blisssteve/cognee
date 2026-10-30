"""Graph provider dispatch remains independent of the vector provider."""
import importlib


def test_falkor_graph_factory_uses_registered_graph_adapter(monkeypatch):
    factory = importlib.import_module("cognee.infrastructure.databases.graph.get_graph_engine")
    calls = []
    graph = object()

    def falkor(**kwargs):
        calls.append(kwargs)
        return graph

    monkeypatch.setattr(factory, "supported_databases", {"falkor": falkor})
    create = factory._create_graph_engine.__wrapped__
    result = create(graph_database_provider="falkor", graph_file_path="", graph_database_name="dataset")
    assert result is graph
    assert len(calls) == 1
    assert calls[0]["database_name"] == "dataset"


def test_falkor_truth_state_capability_is_disabled():
    from cognee_community_hybrid_adapter_falkor.falkor_adapter import FalkorDBAdapter
    from cognee.modules.improve.capabilities import probe_graph_capabilities

    adapter = object.__new__(FalkorDBAdapter)
    capabilities = probe_graph_capabilities(adapter)
    assert capabilities.supports_truth_state is False
    assert capabilities.supports_feedback_weights is False
