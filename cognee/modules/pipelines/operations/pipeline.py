import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

from cognee.infrastructure.databases.vector.embeddings.config import EmbeddingConfig
from cognee.infrastructure.llm.config import LLMConfig
from cognee.infrastructure.locks import get_dataset_lock, held_datasets
from cognee.modules.data.methods.get_dataset_data import get_dataset_data
from cognee.modules.data.models import Data, Dataset
from cognee.modules.pipelines.layers import validate_pipeline_tasks
from cognee.modules.pipelines.layers.check_pipeline_run_qualification import (
    check_pipeline_run_qualification,
)
from cognee.modules.pipelines.layers.resolve_authorized_user_datasets import (
    resolve_authorized_user_datasets,
)
from cognee.modules.pipelines.layers.setup_and_check_environment import (
    setup_and_check_environment,
)
from cognee.modules.pipelines.models.DataItemStatus import DataItemStatus
from cognee.modules.pipelines.operations.run_tasks import run_tasks
from cognee.modules.pipelines.tasks.task import Task, pipeline_needs_llm
from cognee.modules.users.models import User
from cognee.shared.logging_utils import get_logger

logger = get_logger("cognee.pipeline")

update_status_lock = asyncio.Lock()

# Per-dataset locks (shared with delete operations via cognee.infrastructure.locks)
# so concurrent runs on the SAME dataset are serialized: a run waits until any
# in-flight run for that dataset finishes, while different datasets still run in
# parallel. See cognee/infrastructure/locks/dataset_lock.py.


async def _drive_marking_held(dataset_id: UUID, source: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """Yield from ``source`` while ``dataset_id`` is recorded as locked.

    A pipeline body runs its work in child tasks (``run_tasks`` -> ``create_task``),
    which copy the current context, so marking the dataset held *while the body
    advances* lets a nested run on the same dataset (e.g. ``cognify_session`` ->
    ``add()``/``cognify()``) see it as locked and take the re-entrant path. The
    marker is reset before every yield so it never leaks into the foreground driver
    across a yield — which in background mode would make a later run wrongly skip
    the lock. See ``held_datasets``.
    """
    marked = held_datasets.get() | {dataset_id}
    while True:
        token = held_datasets.set(marked)
        try:
            item = await source.__anext__()
        except StopAsyncIteration:
            return
        finally:
            held_datasets.reset(token)
        yield item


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
    tasks: list[Task] | Callable[[Any], list[Task]] | None = None,
    data=None,
    datasets: str | list[str] | list[UUID] | None = None,
    user: User | None = None,
    pipeline_name: str = "custom_pipeline",
    use_pipeline_cache: bool = False,
    vector_db_config: dict | None = None,
    graph_db_config: dict | None = None,
    incremental_loading: bool = False,
    data_per_batch: int = 20,
    rollback_handler: Callable[..., Awaitable[None]] | None = None,
    llm_config: LLMConfig | None = None,
    embedding_config: EmbeddingConfig | None = None,
    data_cache: bool = False,
    skip_connection_test: bool = False,
    needs_llm: bool = True,
):
    """``tasks`` is either the task list every data item runs, or a callable
    mapping one item to its task list (a task resolver — see ``run_tasks``);
    items resolved to different lists still share one run per dataset.

    Whether the run needs the LLM drives the first-use LLM connection probe
    (skipped-but-never-marked-done when not needed; embeddings are always
    probed). For a task list it is derived from the tasks themselves — the
    union of ``Task.needs_llm`` — and the ``needs_llm`` parameter applies only
    when ``tasks`` is a resolver, whose caller must pass the union over every
    list the resolver can return."""
    if tasks is None:
        raise ValueError(
            "run_pipeline requires tasks: a task list or a per-item task resolver callable"
        )
    if not callable(tasks):
        validate_pipeline_tasks(tasks)
        needs_llm = pipeline_needs_llm(tasks)
    await setup_and_check_environment(
        vector_db_config,
        graph_db_config,
        skip_connection_test=skip_connection_test,
        needs_llm=needs_llm,
    )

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
            data_cache=data_cache,
        ):
            yield run_info


async def run_pipeline_per_dataset(
    dataset: Dataset,
    user: User,
    tasks: list[Task] | Callable[[Any], list[Task]] | None = None,
    data: list[Data] | None = None,
    pipeline_name: str = "custom_pipeline",
    use_pipeline_cache=False,
    incremental_loading=False,
    data_per_batch: int = 20,
    rollback_handler: Callable[..., Awaitable[None]] | None = None,
    llm_config: LLMConfig | None = None,
    embedding_config: EmbeddingConfig | None = None,
    data_cache=False,
):
    # The actual work of a single run, factored out so it can run either under
    # the per-dataset lock (normal case) or directly (re-entrant case below).
    async def _run_body():
        implicit_dataset_run = data is None
        body_data = data if data else await get_dataset_data(dataset_id=dataset.id)

        if implicit_dataset_run and incremental_loading:
            body_data, skipped_completed, skipped_errored = _filter_incremental_data_to_process(
                body_data, dataset, pipeline_name
            )
            logger.info(
                "Implicit incremental pipeline %s for dataset %s: pending=%s skipped_completed=%s skipped_errored=%s",
                pipeline_name,
                dataset.id,
                len(body_data),
                skipped_completed,
                skipped_errored,
            )
            if not body_data:
                logger.info(
                    "Implicit incremental pipeline %s for dataset %s has no pending data; skipping run.",
                    pipeline_name,
                    dataset.id,
                )
                return

            max_items = _max_implicit_pipeline_items()
            if max_items > 0 and len(body_data) > max_items:
                raise RuntimeError(
                    f"Refusing implicit incremental pipeline {pipeline_name} for dataset {dataset.id}: "
                    f"{len(body_data)} pending items exceeds COGNEE_MAX_IMPLICIT_PIPELINE_ITEMS={max_items}. "
                    "Run a targeted processor or raise the limit intentionally."
                )
        if use_pipeline_cache:
            # Caching path: if this dataset's pipeline is already running or has
            # already completed, return that status instead of re-processing.
            # When caching is disabled the run always proceeds — concurrent runs
            # are kept safe by the per-dataset lock, not by this check.
            process_pipeline_status = await check_pipeline_run_qualification(
                dataset, body_data, pipeline_name
            )
            if process_pipeline_status:
                yield process_pipeline_status
                return

        pipeline_run = run_tasks(
            tasks,
            dataset.id,
            body_data,
            user,
            pipeline_name,
            incremental_loading=incremental_loading,
            data_per_batch=data_per_batch,
            rollback_handler=rollback_handler,
            llm_config=llm_config,
            embedding_config=embedding_config,
            data_cache=data_cache,
        )

        async for pipeline_run_info in pipeline_run:
            yield pipeline_run_info

    if dataset.id in held_datasets.get():
        # Re-entrant run: an ancestor pipeline run on this dataset already holds
        # the lock (e.g. cognify_session calls add()/cognify() on the same dataset
        # from inside a memify run). Re-acquiring the non-reentrant lock from the
        # same execution would self-deadlock, so run without re-locking — external
        # runs stay excluded by the lock the ancestor holds.
        async for run_info in _run_body():
            yield run_info
        return

    # External run: serialize on the per-dataset lock, marking the dataset held so
    # any nested run on it takes the re-entrant path above.
    async with await get_dataset_lock(dataset.id):
        async for run_info in _drive_marking_held(dataset.id, _run_body()):
            yield run_info
