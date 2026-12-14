"""Run directly with `python3 -ISB <this file> -v` (stdlib only).

Execute the source functions, not package initializers. The route's SDK entry
and external services are replaced with in-memory fixtures.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import enum
import logging
import os
import unittest
from contextlib import aclosing
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[5]
PIPELINES = "cognee/modules/pipelines"
COGNIFY = "cognify_pipeline"
INDEXING = "indexing_pipeline"


def extract(path: str, scope: dict[str, Any], *names: str) -> dict[str, Any]:
    """Load named definitions without executing the enclosing module or decorators."""
    file = ROOT / path
    tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
    nodes = []
    for name in names:
        node = tree
        for part in name.split("."):
            node = next(node for node in node.body if getattr(node, "name", None) == part)
            assert isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        assert not isinstance(node, ast.Module)
        node.decorator_list = []
        nodes.append(node)
    code = compile(
        ast.Module(body=nodes, type_ignores=[]), str(file), "exec", flags=annotations.compiler_flag
    )
    exec(code, scope)  # noqa: S102 - fixed, in-tree source paths only
    return scope


class Started(SimpleNamespace):
    pass


class Completed(SimpleNamespace):
    pass


class Errored(SimpleNamespace):
    pass


class AfterRunHookError(Exception):
    pass


class CognifyCompletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"COGNEE_MAX_IMPLICIT_PIPELINE_ITEMS": "2"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.datasets = {}
        self.rows = {}
        self.runs = []
        self.push = Mock()
        self.schedule = Mock(wraps=asyncio.create_task)
        self.tasks = set()
        self.locks = {}
        scope = extract(
            f"{PIPELINES}/models/DataItemStatus.py",
            {"enum": enum},
            "DataItemStatus",
            "is_data_item_completed",
            "is_item_stamped",
        )
        self.complete = scope["DataItemStatus"].DATA_ITEM_PROCESSING_COMPLETED.value
        preflight = SimpleNamespace(preflight_dataset_storage=AsyncMock())

        def stub_import(name, *args):
            if name == "cognee.infrastructure.databases.utils.preflight_dataset_storage":
                return preflight
            raise AssertionError(name)

        scope.update(
            __builtins__=dict(vars(builtins), __import__=stub_import),
            aclosing=aclosing,
            os=os,
            logger=logging.getLogger(__name__),
            held_datasets=ContextVar("held_datasets", default=frozenset()),
            get_dataset_lock=AsyncMock(side_effect=self.locks.__getitem__),
            get_dataset_data=AsyncMock(
                side_effect=lambda dataset_id, pending_pipeline=None: self.rows[dataset_id]
            ),
            get_selected_dataset_data=AsyncMock(side_effect=lambda _, data: data),
            resolve_authorized_user_datasets=self.resolve,
            setup_and_check_environment=AsyncMock(),
            validate_pipeline_tasks=Mock(),
            pipeline_needs_llm=Mock(return_value=False),
            run_tasks=self.run_tasks,
            AfterRunHookError=AfterRunHookError,
            PipelineRunStarted=Started,
            PipelineRunCompleted=Completed,
            PipelineRunErrored=Errored,
            PipelineRunProgress=SimpleNamespace,
            push_to_queue=self.push,
            COGNIFY_PIPELINE_NAME=COGNIFY,
            INDEXING_PIPELINE_NAME=INDEXING,
            INDEXING_STAGE=INDEXING,
            LEDGER_RUN_ID="ledger_run_id",
            cognify_rollback_handler=None,
        )
        extract(
            f"{PIPELINES}/operations/pipeline.py",
            scope,
            "run_pipeline",
            "run_pipeline_per_dataset",
            "drive_marking_held",
            "_should_retry_errored_items",
            "_filter_incremental_data_to_process",
            "_max_implicit_pipeline_items",
        )
        self.run_per_dataset = scope["run_pipeline_per_dataset"]
        extract(
            "cognee/modules/cognify/memory_pipelines.py",
            scope,
            "run_memory_pipelines",
            "_dataset_chain",
            "indexing_items",
            "_run_indexing",
            "_push_stage_progress",
            "_log_cognify_event",
            "_item_counts",
            "_failure",
        )
        scope.update(
            _SHARED_RUN_PARAMS=("incremental_loading", "data_cache"),
            PipelineRunAlreadyCompleted=type("AlreadyCompleted", (), {}),
            asyncio=SimpleNamespace(create_task=self.schedule),
            _BACKGROUND_PIPELINE_TASKS=self.tasks,
        )
        self.memory = scope["run_memory_pipelines"]
        self.background = extract(
            f"{PIPELINES}/layers/pipeline_execution_mode.py",
            scope,
            "run_pipeline_as_background_process",
        )["run_pipeline_as_background_process"]

    def dataset(self, completed=(), pending=0):
        dataset = SimpleNamespace(id=uuid4())
        self.datasets[dataset.id] = dataset
        self.locks[dataset.id] = asyncio.Lock()
        self.rows[dataset.id] = [
            SimpleNamespace(pipeline_status={COGNIFY: {str(dataset.id): stamp}})
            for stamp in completed
        ] + [SimpleNamespace(pipeline_status={}) for _ in range(pending)]
        return dataset

    async def resolve(self, datasets, user):
        if not isinstance(datasets, list):
            datasets = [datasets]
        return user, [self.datasets[dataset_id] for dataset_id in datasets]

    async def run_tasks(self, tasks, dataset_id, data, user, pipeline_name, **kwargs):
        self.runs.append((pipeline_name, dataset_id, data))
        info = {
            "dataset_id": dataset_id,
            "dataset_name": str(dataset_id),
            "pipeline_run_id": uuid4(),
        }
        yield Started(**info, payload=data)
        yield Completed(**info, data_ingestion_info=[])

    async def request(self, datasets, staged):
        async def sdk(dataset_ids, user, *, run_in_background, raise_on_error, **kwargs):
            self.assertTrue(run_in_background)
            self.assertFalse(raise_on_error)
            return await self.background(
                self.memory,
                datasets=dataset_ids,
                user=user,
                tasks=[object()],
                indexing_tasks=[object()] if staged else None,
                pipeline_name=COGNIFY,
                incremental_loading=True,
            )

        # Only the two function-local imports reached by this request are supplied.
        modules = {
            "cognee.api.v1.cognify": SimpleNamespace(cognify=sdk),
            "cognee.api.v1.ontologies.ontologies": SimpleNamespace(OntologyService=None),
        }
        route = extract(
            "cognee/api/v1/cognify/routers/get_cognify_router.py",
            {
                "__builtins__": dict(vars(builtins), __import__=lambda name, *args: modules[name]),
                "Depends": lambda _: None,
                "get_authenticated_user": None,
                "send_telemetry": Mock(),
                "cognee_version": "test",
                "PipelineRunErrored": Errored,
                "LLMPaymentRequiredError": type("LLMPaymentRequiredError", (Exception,), {}),
                "CogneeApiError": type("CogneeApiError", (Exception,), {}),
                "CogneeValidationError": type("CogneeValidationError", (Exception,), {}),
                "checked_codegraph_config": lambda cfg: cfg,
                "JSONResponse": SimpleNamespace,
                "ErrorResponse": lambda **kwargs: SimpleNamespace(model_dump=lambda: kwargs),
                "status": SimpleNamespace(HTTP_500_INTERNAL_SERVER_ERROR=500),
                "logger": Mock(),
            },
            "get_cognify_router.cognify",
        )["cognify"]
        payload = SimpleNamespace(
            datasets=None,
            dataset_ids=[dataset.id for dataset in datasets],
            data_ids=None,
            codegraph_config=None,
            run_in_background=True,
            ontology_key=None,
            graph_model=None,
            custom_prompt=None,
            chunk_size=None,
            chunks_per_batch=None,
            data_per_batch=None,
        )
        return await route(payload, user=object())

    async def test_background_all_complete_returns_empty_run_map(self):
        for staged in (True, False):
            with self.subTest(staged=staged):
                done = [self.dataset(completed=[self.complete]) for _ in range(2)]
                self.assertEqual(await self.request(done, staged), {})
                self.assertEqual(self.runs, [])
                self.schedule.assert_not_called()
                self.push.assert_not_called()
                self.assertFalse(any(self.locks[d.id].locked() for d in done))

    async def test_background_mixed_schedules_pending_before_and_after_complete(self):
        for staged in (True, False):
            with self.subTest(staged=staged):
                first = self.dataset(completed=[self.complete], pending=1)
                done = self.dataset(completed=[self.complete])
                last = self.dataset(pending=1)
                response = await self.request([first, done, last], staged)
                self.assertIsInstance(response, dict, response)
                self.assertEqual(list(response), [first.id, last.id])
                for started in response.values():
                    self.assertIsInstance(started, Started)
                    self.assertEqual(started.payload, [])
                self.assertEqual(len(self.tasks), 1)
                await asyncio.gather(*self.tasks)
                self.assertFalse(self.tasks)
                self.assertFalse(any(self.locks[d.id].locked() for d in (first, done, last)))
                # The executor primes both Cognify runs before scheduling their work.
                expected = [(COGNIFY, d.id, self.rows[d.id][-1:]) for d in (first, last)]
                if staged:
                    expected.extend((INDEXING, d.id, self.rows[d.id][-1:]) for d in (first, last))
                self.assertEqual(self.runs, expected)
                events = [call.args for call in self.push.call_args_list]
                self.assertEqual({event.dataset_id for _, event in events}, {first.id, last.id})
                self.assertEqual(
                    [
                        (run_id, event.dataset_id)
                        for run_id, event in events
                        if isinstance(event, Completed)
                    ],
                    [
                        (started.pipeline_run_id, dataset_id)
                        for dataset_id, started in response.items()
                    ],
                )
                self.runs.clear()
                self.push.reset_mock()

    async def per_dataset(self, dataset):
        async with aclosing(
            self.run_per_dataset(dataset, object(), pipeline_name=COGNIFY, incremental_loading=True)
        ) as run:
            return [event async for event in run]

    async def test_implicit_cap_admits_exact_limit_of_pending_items(self):
        for stamp in (self.complete, {"status": self.complete, "content_hash": "fixture"}):
            with self.subTest(stamp=stamp):
                dataset = self.dataset(completed=[stamp] * 3, pending=2)
                events = await self.per_dataset(dataset)
                self.assertEqual([type(event) for event in events], [Started, Completed])
                self.assertEqual(self.runs.pop(), (COGNIFY, dataset.id, self.rows[dataset.id][-2:]))

    async def test_implicit_cap_refuses_over_limit_of_pending_items(self):
        for stamp in (self.complete, {"status": self.complete, "content_hash": "fixture"}):
            with self.subTest(stamp=stamp):
                dataset = self.dataset(completed=[stamp] * 3, pending=3)
                with self.assertRaisesRegex(RuntimeError, "3 pending items exceeds"):
                    await self.per_dataset(dataset)
                self.assertEqual(self.runs, [])

    async def test_explicit_empty_data_runs_empty_without_dataset_sweep(self):
        dataset = self.dataset(pending=3)
        async with aclosing(
            self.run_per_dataset(
                dataset,
                object(),
                data=[],
                pipeline_name=COGNIFY,
                incremental_loading=True,
            )
        ) as run:
            events = [event async for event in run]
        self.assertEqual([type(event) for event in events], [Started, Completed])
        self.assertEqual(self.runs, [(COGNIFY, dataset.id, [])])


if __name__ == "__main__":
    unittest.main()
