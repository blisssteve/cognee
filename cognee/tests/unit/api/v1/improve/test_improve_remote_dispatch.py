"""Remote SDK dispatch parity for cognee.improve()."""

from uuid import uuid4

import pytest


@pytest.mark.asyncio
async def test_improve_forwards_explicit_remote_controls(monkeypatch):
    import sys
    from cognee.api.v1.improve.improve import improve

    improve_module = sys.modules["cognee.api.v1.improve.improve"]

    captured = {}

    class FakeRemote:
        async def improve(self, dataset, **kwargs):
            captured["dataset"] = dataset
            captured.update(kwargs)
            return {"status": "running"}

    monkeypatch.setattr(improve_module, "get_remote_client", lambda: FakeRemote())
    dataset_id = uuid4()

    result = await improve(
        dataset=dataset_id,
        run_in_background=True,
        extraction_tasks=["extract_entities"],
        node_name=["hermes_agent"],
        session_ids=["session-1"],
        build_global_context_index=True,
        build_truth_subspace=True,
        review_conflicts=True,
    )

    assert result.memify_run == {"status": "running"}
    assert captured == {
        "dataset": dataset_id,
        "run_in_background": True,
        "extraction_tasks": ["extract_entities"],
        "node_name": ["hermes_agent"],
        "session_ids": ["session-1"],
        "build_global_context_index": True,
        "build_truth_subspace": True,
        "review_conflicts": True,
    }


def test_improve_config_defaults_review_conflicts_true():
    from cognee.modules.improve.config import ImproveConfig

    assert ImproveConfig().review_conflicts is True


def test_improve_payload_accepts_truth_subspace_flag():
    from cognee.api.v1.improve.routers.get_improve_router import ImprovePayloadDTO

    payload = ImprovePayloadDTO(
        dataset_name="main_dataset",
        build_global_context_index=True,
        build_truth_subspace=True,
    )
    assert payload.build_global_context_index is True
    assert payload.build_truth_subspace is True
