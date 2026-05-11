from types import SimpleNamespace
from uuid import uuid4

from cognee.modules.pipelines.models.DataItemStatus import DataItemStatus
from cognee.modules.pipelines.operations.pipeline import _filter_incremental_data_to_process


def _item(status=None, dataset_id=None):
    if status is None:
        pipeline_status = {}
    else:
        pipeline_status = {"cognify_pipeline": {str(dataset_id): status}}
    return SimpleNamespace(pipeline_status=pipeline_status)


def test_implicit_incremental_filter_skips_completed_and_errored_by_default(monkeypatch):
    monkeypatch.delenv("COGNEE_RETRY_ERRORED_ITEMS", raising=False)
    dataset_id = uuid4()
    dataset = SimpleNamespace(id=dataset_id)
    pending = _item()
    completed = _item(DataItemStatus.DATA_ITEM_PROCESSING_COMPLETED, dataset_id)
    errored = _item(DataItemStatus.DATA_ITEM_PROCESSING_ERRORED, dataset_id)

    filtered, skipped_completed, skipped_errored = _filter_incremental_data_to_process(
        [pending, completed, errored], dataset, "cognify_pipeline"
    )

    assert filtered == [pending]
    assert skipped_completed == 1
    assert skipped_errored == 1


def test_implicit_incremental_filter_can_retry_errored_items(monkeypatch):
    monkeypatch.setenv("COGNEE_RETRY_ERRORED_ITEMS", "true")
    dataset_id = uuid4()
    dataset = SimpleNamespace(id=dataset_id)
    errored = _item(DataItemStatus.DATA_ITEM_PROCESSING_ERRORED, dataset_id)

    filtered, skipped_completed, skipped_errored = _filter_incremental_data_to_process(
        [errored], dataset, "cognify_pipeline"
    )

    assert filtered == [errored]
    assert skipped_completed == 0
    assert skipped_errored == 0
