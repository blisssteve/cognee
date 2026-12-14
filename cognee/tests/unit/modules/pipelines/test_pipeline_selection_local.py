"""From the repository root: python3 -ISB path/to/test_pipeline_selection_local.py -v.

Use the adjacent release copy if present, otherwise the in-tree orchestrator.
Only compile named definitions; never import Cognee or run module initializers.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import enum
import unittest
from contextlib import aclosing
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[5]
MODULES = ROOT / "cognee/modules"
PIPELINES = MODULES / "pipelines"
SOURCE = Path(__file__).with_name("pipeline.py")
if not SOURCE.is_file():
    SOURCE = PIPELINES / "operations/pipeline.py"
NAME = "cognify_pipeline"
CAP = "COGNEE_MAX_IMPLICIT_PIPELINE_ITEMS"
RETRY = "COGNEE_RETRY_ERRORED_ITEMS"


def load(scope, path, *names):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    nodes = [n for n in tree.body if getattr(n, "name", None) in names]
    tree.body = nodes
    exec(compile(tree, str(path), "exec"), scope)  # noqa: S102 - isolated definitions only


class Started(SimpleNamespace):
    pass


class Completed(SimpleNamespace):
    pass


class PipelineSelection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dataset = SimpleNamespace(id=uuid4())
        self.env = {CAP: "2"}
        self.rows = {self.dataset.id: []}
        self.locks = {self.dataset.id: asyncio.Lock()}
        self.held = ContextVar("held", default=frozenset())
        self.calls = []
        self.pending = set()
        self.queue = Mock()
        self.read = AsyncMock(
            side_effect=lambda dataset_id, *, pending_pipeline: self.rows[dataset_id]
        )
        self.selected = AsyncMock(side_effect=lambda dataset_id, data: data)
        preflight = SimpleNamespace(preflight_dataset_storage=AsyncMock())

        def stub_import(name, *args):
            if name == "cognee.infrastructure.databases.utils.preflight_dataset_storage":
                return preflight
            raise AssertionError(name)

        async def resolve(datasets, user):
            ids = datasets if isinstance(datasets, list) else [datasets]
            return user, [SimpleNamespace(id=i) for i in ids]

        async def run_tasks(tasks, dataset_id, data, user, pipeline_name, **kwargs):
            self.assertIn(dataset_id, self.held.get())
            self.calls.append((dataset_id, data, kwargs["reserved_run"]))
            info = dict(
                dataset_id=dataset_id, dataset_name=str(dataset_id), pipeline_run_id=uuid4()
            )
            yield Started(**info, payload=data)
            yield Completed(**info, data_ingestion_info=[])

        scope = dict(
            __builtins__=dict(vars(builtins), __import__=stub_import),
            enum=enum,
            os=SimpleNamespace(getenv=self.env.get),
            logger=Mock(),
            held_datasets=self.held,
            aclosing=aclosing,
            get_dataset_lock=AsyncMock(side_effect=self.locks.__getitem__),
            get_dataset_data=self.read,
            get_selected_dataset_data=self.selected,
            run_tasks=run_tasks,
            PipelineRunStarted=Started,
            PipelineRunCompleted=Completed,
            PipelineRunErrored=type("Errored", (), {}),
            PipelineRunProgress=SimpleNamespace,
            AfterRunHookError=type("HookError", (Exception,), {}),
            validate_pipeline_tasks=Mock(),
            pipeline_needs_llm=Mock(return_value=False),
            setup_and_check_environment=AsyncMock(),
            resolve_authorized_user_datasets=resolve,
            asyncio=asyncio,
            _BACKGROUND_PIPELINE_TASKS=self.pending,
            push_to_queue=self.queue,
            COGNIFY_PIPELINE_NAME=NAME,
            INDEXING_PIPELINE_NAME="indexing_pipeline",
            INDEXING_STAGE="indexing_pipeline",
            LEDGER_RUN_ID="ledger_run_id",
            cognify_rollback_handler=None,
            _SHARED_RUN_PARAMS=("incremental_loading", "data_cache"),
        )
        load(
            scope,
            PIPELINES / "models/DataItemStatus.py",
            "DataItemStatus",
            "is_data_item_completed",
            "is_item_stamped",
        )
        self.done = scope["DataItemStatus"].DATA_ITEM_PROCESSING_COMPLETED.value
        self.error = scope["DataItemStatus"].DATA_ITEM_PROCESSING_ERRORED.value
        load(
            scope,
            SOURCE,
            "run_pipeline",
            "run_pipeline_per_dataset",
            "drive_marking_held",
            "_should_retry_errored_items",
            "_filter_incremental_data_to_process",
            "_max_implicit_pipeline_items",
        )
        load(
            scope,
            PIPELINES / "layers/pipeline_execution_mode.py",
            "run_pipeline_as_background_process",
        )
        load(
            scope,
            MODULES / "cognify/memory_pipelines.py",
            "run_memory_pipelines",
            "_dataset_chain",
            "indexing_items",
            "_run_indexing",
            "_push_stage_progress",
            "_log_cognify_event",
            "_item_counts",
            "_failure",
        )
        self.pipeline = scope["run_pipeline"]
        self.background = scope["run_pipeline_as_background_process"]
        self.memory = scope["run_memory_pipelines"]

    def item(self, status):
        return SimpleNamespace(pipeline_status={NAME: {str(self.dataset.id): status}})

    async def run_one(self, **kwargs):
        run = self.pipeline(tasks=[], datasets=[self.dataset.id], pipeline_name=NAME, **kwargs)
        return [event async for event in run]

    async def test_explicit_ids_use_current_selection_even_if_empty_or_over_cap(self):
        ids = [uuid4(), uuid4(), uuid4()]
        for selection, current in [([], []), (ids, []), (ids, [self.item(self.done)] * 3)]:
            self.selected.side_effect = None
            self.selected.return_value = current
            before = AsyncMock()
            events = await self.run_one(data=selection, incremental_loading=True, before_run=before)
            self.selected.assert_awaited_with(self.dataset.id, selection)
            self.read.assert_not_awaited()
            before.assert_awaited_once_with(current, self.dataset)
            self.assertIs(self.calls.pop()[1], current)
            self.assertEqual(list(map(type, events)), [Started, Completed])

    async def test_pending_only_before_hook_and_cap(self):
        pending = [SimpleNamespace(), self.item(None)]
        for flag in ("incremental_loading", "data_cache"):
            with self.subTest(flag=flag):
                # Include legacy and structured stamps even if a reader returns a superset.
                self.rows[self.dataset.id] = [
                    self.item(self.done),
                    self.item({"status": self.done}),
                    self.item(self.error),
                    self.item({"status": self.error}),
                    *pending,
                ]

                async def before(rows, dataset):
                    self.assertIn(dataset.id, self.held.get())
                    self.assertTrue(self.locks[dataset.id].locked())
                    self.assertEqual(rows, pending)
                    self.assertFalse(self.calls)

                hook = AsyncMock(side_effect=before)
                await self.run_one(before_run=hook, **{flag: True})
                self.read.assert_awaited_with(dataset_id=self.dataset.id, pending_pipeline=NAME)
                hook.assert_awaited_once()
                self.assertIs(self.calls.pop()[1], hook.await_args.args[0])
                self.rows[self.dataset.id].append(self.item(None))
                with self.assertRaisesRegex(RuntimeError, "3 pending items exceeds"):
                    await self.run_one(before_run=hook, **{flag: True})
                hook.assert_awaited_once()
                self.assertFalse(self.calls)
                self.assertFalse(self.locks[self.dataset.id].locked())

    async def test_retry_opt_in_counts_against_cap(self):
        rows = [self.item(self.error), self.item({"status": self.error}), self.item(None)]
        self.rows[self.dataset.id] = rows
        self.env[RETRY] = "YES"
        with self.assertRaisesRegex(RuntimeError, CAP):
            await self.run_one(incremental_loading=True)
        self.env[CAP] = "0"
        await self.run_one(incremental_loading=True)
        self.assertEqual(self.calls.pop()[1], rows)

    async def test_default_limit_and_invalid_override_refuse_101_pending_rows(self):
        self.rows[self.dataset.id] = [self.item(None) for _ in range(101)]
        del self.env[CAP]
        for value in (None, "invalid"):
            if value is not None:
                self.env[CAP] = value
            with self.assertRaisesRegex(RuntimeError, f"{CAP}=100"):
                await self.run_one(incremental_loading=True)
        self.assertFalse(self.calls)

    async def test_full_rebuild_is_not_filtered_or_capped(self):
        rows = [self.item(self.done), self.item(self.error), self.item(None)]
        self.rows[self.dataset.id] = rows
        await self.run_one()
        self.read.assert_awaited_once_with(dataset_id=self.dataset.id, pending_pipeline=None)
        self.assertIs(self.calls.pop()[1], rows)

    async def test_empty_implicit_run_only_continues_a_reservation(self):
        hook = AsyncMock()
        self.rows[self.dataset.id] = [self.item(self.error)]
        self.assertEqual(await self.run_one(incremental_loading=True, before_run=hook), [])
        hook.assert_not_awaited()
        self.assertFalse(self.calls)
        reserved = Mock()
        events = await self.run_one(
            incremental_loading=True, reserved_run=reserved, before_run=hook
        )
        reserved.require_only_dataset.assert_called_once_with([self.dataset])
        hook.assert_awaited_once_with([], self.dataset)
        self.assertEqual(self.calls, [(self.dataset.id, [], reserved)])
        self.assertEqual(list(map(type, events)), [Started, Completed])

    async def test_background_omits_only_idle_datasets(self):
        left, idle, right = uuid4(), self.dataset.id, uuid4()
        for key in (left, right):
            self.rows[key] = [SimpleNamespace(pipeline_status={})]
            self.locks[key] = asyncio.Lock()
        for staged in (False, True):
            for ids, expected in [([idle], []), ([left, idle, right], [left, right])]:
                with self.subTest(staged=staged, ids=ids):
                    self.calls.clear()
                    self.queue.reset_mock()
                    started = await self.background(
                        self.memory,
                        tasks=[object()],
                        datasets=ids,
                        pipeline_name=NAME,
                        incremental_loading=True,
                        indexing_tasks=[object()] if staged else None,
                    )
                    self.assertEqual(list(started), expected)
                    self.assertTrue(all(event.payload == [] for event in started.values()))
                    self.assertEqual(len(self.pending), int(bool(expected)))
                    self.assertFalse(self.held.get())
                    await asyncio.gather(*self.pending)
                    self.assertEqual([c[0] for c in self.calls], expected * (2 if staged else 1))
                    completed = [
                        c.args[0]
                        for c in self.queue.call_args_list
                        if isinstance(c.args[1], Completed)
                    ]
                    self.assertEqual(completed, [s.pipeline_run_id for s in started.values()])
                    self.assertFalse(any(lock.locked() for lock in self.locks.values()))


if __name__ == "__main__":
    unittest.main()
