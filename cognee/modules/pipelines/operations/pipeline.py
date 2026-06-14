import asyncio
import os
from uuid import UUID
from typing import Awaitable, Callable, Optional, Union

from cognee.modules.pipelines.layers.setup_and_check_environment import (
    setup_and_check_environment,
)

from cognee.shared.logging_utils import get_logger
from cognee.modules.data.methods.get_dataset_data import get_dataset_data
from cognee.modules.data.models import Data, Dataset
from cognee.modules.pipelines.operations.run_tasks import run_tasks
from cognee.modules.pipelines.layers import validate_pipeline_tasks
from cognee.modules.pipelines.tasks.task import Task
from cognee.modules.users.models import User
from cognee.infrastructure.databases.vector.embeddings.config import EmbeddingConfig
from cognee.infrastructure.llm.config import LLMConfig

from cognee.modules.pipelines.layers.resolve_authorized_user_datasets import (
    resolve_authorized_user_datasets,
)
from cognee.modules.pipelines.layers.check_pipeline_run_qualification import (
    check_pipeline_run_qualification,
)
from cognee.modules.pipelines.models.PipelineRunInfo import (
    PipelineRunStarted,
)
from cognee.modules.pipelines.models.DataItemStatus import DataItemStatus
from typing import Any

logger = get_logger("cognee.pipeline")

update_status_lock = asyncio.Lock()


def _should_retry_errored_items() -> bool:
    return os.getenv("COGNEE_RETRY_ERRORED_ITEMS", "false").lower() in ("true", "1", "yes")


def _filter_incremental_data_to_process(data: list[Data], dataset: Dataset, pipeline_name: str):
    """Return only non-terminal data items for implicit incremental dataset runs."""

    retry_errored = _should_retry_errored_items()
    pending = []
    skipped_completed = 0
    skipped_errored = 0
    dataset_id = str(dataset.id)

    for item in data:
        status = (item.pipeline_status or {}).get(pipeline_name, {}).get(dataset_id)
        if status == DataItemStatus.DATA_ITEM_PROCESSING_COMPLETED:
            skipped_completed += 1
            continue
        if status == DataItemStatus.DATA_ITEM_PROCESSING_ERRORED and not retry_errored:
            skipped_errored += 1
            continue
        pending.append(item)

    return pending, skipped_completed, skipped_errored


def _max_implicit_pipeline_items() -> int:
    try:
        return int(os.getenv("COGNEE_MAX_IMPLICIT_PIPELINE_ITEMS", "100"))
    except ValueError:
        return 100


async def run_pipeline(
    tasks: list[Task],
    data=None,
    datasets: Optional[Union[str, list[str], list[UUID]]] = None,
    user: Optional[User] = None,
    pipeline_name: str = "custom_pipeline",
    use_pipeline_cache: bool = False,
    vector_db_config: Optional[dict] = None,
    graph_db_config: Optional[dict] = None,
    incremental_loading: bool = False,
    data_per_batch: int = 20,
    rollback_handler: Optional[Callable[..., Awaitable[None]]] = None,
    llm_config: Optional[LLMConfig] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
):
    validate_pipeline_tasks(tasks)
    await setup_and_check_environment(vector_db_config, graph_db_config)

    user, authorized_datasets = await resolve_authorized_user_datasets(datasets, user)

    # TODO: If multiple datasets are provided, we currently run them sequentially to avoid overwhelming the system with too many concurrent pipeline runs.
    #       In the future, we could consider adding concurrency here with proper resource management and limits.
    for dataset in authorized_datasets:
        async for run_info in run_pipeline_per_dataset(
            dataset=dataset,
            user=user,
            tasks=tasks,
            data=data,
            pipeline_name=pipeline_name,
            use_pipeline_cache=use_pipeline_cache,
            incremental_loading=incremental_loading,
            data_per_batch=data_per_batch,
            rollback_handler=rollback_handler,
            llm_config=llm_config,
            embedding_config=embedding_config,
        ):
            yield run_info


async def run_pipeline_per_dataset(
    dataset: Dataset,
    user: User,
    tasks: list[Task],
    data: Optional[list[Data]] = None,
    pipeline_name: str = "custom_pipeline",
    use_pipeline_cache=False,
    incremental_loading=False,
    data_per_batch: int = 20,
    rollback_handler: Optional[Callable[..., Awaitable[None]]] = None,
    llm_config: Optional[LLMConfig] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
):
    implicit_dataset_run = data is None
    if not data:
        data = await get_dataset_data(dataset_id=dataset.id)

    if implicit_dataset_run and incremental_loading:
        data, skipped_completed, skipped_errored = _filter_incremental_data_to_process(
            data, dataset, pipeline_name
        )
        logger.info(
            "Implicit incremental pipeline %s for dataset %s: pending=%s skipped_completed=%s skipped_errored=%s",
            pipeline_name,
            dataset.id,
            len(data),
            skipped_completed,
            skipped_errored,
        )
        if not data:
            logger.info(
                "Implicit incremental pipeline %s for dataset %s has no pending data; skipping run.",
                pipeline_name,
                dataset.id,
            )
            return

        max_items = _max_implicit_pipeline_items()
        if max_items > 0 and len(data) > max_items:
            raise RuntimeError(
                f"Refusing implicit incremental pipeline {pipeline_name} for dataset {dataset.id}: "
                f"{len(data)} pending items exceeds COGNEE_MAX_IMPLICIT_PIPELINE_ITEMS={max_items}. "
                "Run a targeted processor or raise the limit intentionally."
            )

    process_pipeline_status = await check_pipeline_run_qualification(dataset, data, pipeline_name)
    if process_pipeline_status:
        # If pipeline was already processed or is currently being processed
        # return status information to async generator and finish execution
        if use_pipeline_cache:
            # If pipeline caching is enabled we do not proceed with re-processing
            yield process_pipeline_status
            return
        else:
            # If pipeline caching is disabled we always return pipeline started information and proceed with re-processing
            yield PipelineRunStarted(
                pipeline_run_id=process_pipeline_status.pipeline_run_id,
                dataset_id=dataset.id,
                dataset_name=dataset.name,
                payload=data,
            )

    pipeline_run = run_tasks(
        tasks,
        dataset.id,
        data,
        user,
        pipeline_name,
        incremental_loading=incremental_loading,
        data_per_batch=data_per_batch,
        rollback_handler=rollback_handler,
        llm_config=llm_config,
        embedding_config=embedding_config,
    )

    async for pipeline_run_info in pipeline_run:
        yield pipeline_run_info
