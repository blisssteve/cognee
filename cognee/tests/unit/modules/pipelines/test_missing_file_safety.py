from pathlib import Path
from types import SimpleNamespace

from cognee.modules.pipelines.models.DataItemStatus import DataItemStatus
from cognee.modules.pipelines.operations.run_tasks_data_item import (
    _assign_pipeline_status_slot,
    _missing_local_file_reason,
    _should_retry_errored_items,
)


def test_data_item_status_supports_terminal_errored_state():
    assert DataItemStatus.DATA_ITEM_PROCESSING_ERRORED == "DATA_ITEM_PROCESSING_ERRORED"


def test_missing_local_file_reason_detects_missing_file(tmp_path):
    missing = tmp_path / "missing.txt"
    data = SimpleNamespace(raw_data_location=f"file://{missing}")

    reason = _missing_local_file_reason(data)

    assert reason == f"Missing local raw data file: {missing}"


def test_missing_local_file_reason_allows_existing_file(tmp_path):
    existing = tmp_path / "existing.txt"
    existing.write_text("ok")
    data = SimpleNamespace(raw_data_location=f"file://{existing}")

    assert _missing_local_file_reason(data) is None


def test_missing_local_file_reason_ignores_non_file_locations():
    data = SimpleNamespace(raw_data_location="s3://bucket/missing.txt")

    assert _missing_local_file_reason(data) is None


def test_retry_errored_items_defaults_to_false(monkeypatch):
    monkeypatch.delenv("COGNEE_RETRY_ERRORED_ITEMS", raising=False)

    assert _should_retry_errored_items() is False


def test_retry_errored_items_env_override(monkeypatch):
    monkeypatch.setenv("COGNEE_RETRY_ERRORED_ITEMS", "true")

    assert _should_retry_errored_items() is True


def test_assign_pipeline_status_slot_replaces_outer_and_inner_dicts():
    original_inner = {"other-ds": "DATA_ITEM_PROCESSING_COMPLETED"}
    original_outer = {"cognify_pipeline": original_inner}
    data = SimpleNamespace(pipeline_status=original_outer)

    _assign_pipeline_status_slot(
        data,
        "cognify_pipeline",
        "target-ds",
        DataItemStatus.DATA_ITEM_PROCESSING_ERRORED,
    )

    assert data.pipeline_status is not original_outer
    assert data.pipeline_status["cognify_pipeline"] is not original_inner
    assert original_inner == {"other-ds": "DATA_ITEM_PROCESSING_COMPLETED"}
    assert data.pipeline_status == {
        "cognify_pipeline": {
            "other-ds": "DATA_ITEM_PROCESSING_COMPLETED",
            "target-ds": DataItemStatus.DATA_ITEM_PROCESSING_ERRORED,
        }
    }
