import asyncio
import os
from contextvars import ContextVar
from uuid import UUID
from typing import AsyncIterator, Awaitable, Callable, Optional, Union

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
from cognee.modules.pipelines.models.DataItemStatus import DataItemStatus
from typing import Any

logger = get_logger("cognee.pipeline")

update_status_lock = asyncio.Lock()

# Per-dataset locks so concurrent pipeline runs on the SAME dataset are serialized:
# a run waits until any in-flight run for that dataset finishes, while different
# datasets still run in parallel.
# NOTE: process-local only (asyncio) — this does NOT protect against multiple
# processes/workers running against the same dataset. To be replaced by a
# cross-process mechanism (e.g. DB-backed lock) later.
_dataset_locks: dict[UUID, asyncio.Lock] = {}
_dataset_locks_guard = asyncio.Lock()

# Tracks the dataset ids whose per-dataset lock is already held by the current
# execution. A pipeline task may legitimately start another pipeline on the same
# dataset (e.g. cognify_session -> add()/cognify()); without this, re-acquiring the
# non-reentrant _dataset_locks[dataset_id] from the same execution self-deadlocks.
# ContextVar propagates into the child tasks run_tasks spawns via asyncio.create_task.
_held_datasets: ContextVar[frozenset] = ContextVar("_held_datasets", default=frozenset())


async def _get_dataset_lock(dataset_id: UUID) -> asyncio.Lock:
    """Return the asyncio.Lock for a dataset, creating it on first use."""
    async with _dataset_locks_guard:
        lock = _dataset_locks.get(dataset_id)
        if lock is None:
            lock = asyncio.Lock()
            _dataset_locks[dataset_id] = lock
        return lock


async def _drive_marking_held(dataset_id: UUID, source: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """Yield from ``source`` while ``dataset_id`` is recorded as locked.

    A pipeline body runs its work in child tasks (``run_tasks`` -> ``create_task``),
    which copy the current context, so marking the dataset held *while the body
    advances* lets a nested run on the same dataset (e.g. ``cognify_session`` ->
    ``add()``/``cognify()``) see it as locked and take the re-entrant path. The
    marker is reset before every yield so it never leaks into the foreground driver
    across a yield — which in background mode would make a later run wrongly skip
    the lock. See ``_held_datasets``.
    """
    marked = _held_datasets.get() | {dataset_id}
    while True:
        token = _held_datasets.set(marked)
        try:
            item = await source.__anext__()
        except StopAsyncIteration:
            return
        finally:
            _held_datasets.reset(token)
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
    data_cache: bool = False,
    skip_connection_test: bool = False,
):
    validate_pipeline_tasks(tasks)
    await setup_and_check_environment(
        vector_db_config, graph_db_config, skip_connection_test=skip_connection_test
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
    tasks: list[Task],
    data: Optional[list[Data]] = None,
    pipeline_name: str = "custom_pipeline",
    use_pipeline_cache=False,
    incremental_loading=False,
    data_per_batch: int = 20,
    rollback_handler: Optional[Callable[..., Awaitable[None]]] = None,
    llm_config: Optional[LLMConfig] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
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

    if dataset.id in _held_datasets.get():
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
    async with await _get_dataset_lock(dataset.id):
        async for run_info in _drive_marking_held(dataset.id, _run_body()):
            yield run_info
