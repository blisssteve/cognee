"""End-to-end unit tests for legacy chunk document_id resolution in chunk retrievers."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognee.context_global_variables import current_dataset_id
from cognee.modules.data.models import Data, Dataset
from cognee.modules.graph.models import Edge
from cognee.modules.recall.methods.normalize_search_payload import normalize_search_payload
from cognee.modules.recall.types.RecallResponse import ResponseGraphEntry
from cognee.modules.retrieval.bm25_retriever import BM25ChunksRetriever
from cognee.modules.retrieval.chunks_retriever import ChunksRetriever
from cognee.modules.retrieval.utils import document_sources
from cognee.modules.search.models.SearchResultPayload import SearchResultPayload
from cognee.modules.search.types import SearchType

DATASET_MAIN = uuid4()
DATASET_OTHER = uuid4()


@pytest_asyncio.fixture
async def sqlite_chunk_lineage(monkeypatch):
    """Real SQLite tables (Dataset, Data, Edge) covering 1:1, orphan, ambiguous, and cross-dataset."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    select_statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_select(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            select_statements.append(statement)

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Dataset.__table__.create)
        await conn.run_sync(Data.__table__.create)
        await conn.run_sync(Edge.__table__.create)

    owner = uuid4()
    data_valid = Data(id=uuid4(), dataset_id=DATASET_MAIN, name="legacy_notes.md", owner_id=owner)
    data_second = Data(id=uuid4(), dataset_id=DATASET_MAIN, name="second_notes.md", owner_id=owner)
    data_foreign = Data(id=uuid4(), dataset_id=DATASET_OTHER, name="foreign.md", owner_id=owner)

    chunk_valid = uuid4()
    chunk_orphan = uuid4()
    chunk_ambiguous = uuid4()
    chunk_wrong_dataset = uuid4()
    chunk_already_stamped = uuid4()

    async with sessions() as db:
        db.add_all(
            [
                Dataset(id=DATASET_MAIN, name="main_dataset", owner_id=owner),
                Dataset(id=DATASET_OTHER, name="other_dataset", owner_id=owner),
                data_valid,
                data_second,
                data_foreign,
                Edge(
                    id=uuid4(),
                    slug=uuid4(),
                    user_id=owner,
                    data_id=data_valid.id,
                    dataset_id=DATASET_MAIN,
                    source_node_id=chunk_valid,
                    destination_node_id=data_valid.id,
                    relationship_name="is_part_of",
                ),
                Edge(
                    id=uuid4(),
                    slug=uuid4(),
                    user_id=owner,
                    data_id=data_valid.id,
                    dataset_id=DATASET_MAIN,
                    source_node_id=chunk_ambiguous,
                    destination_node_id=data_valid.id,
                    relationship_name="is_part_of",
                ),
                Edge(
                    id=uuid4(),
                    slug=uuid4(),
                    user_id=owner,
                    data_id=data_second.id,
                    dataset_id=DATASET_MAIN,
                    source_node_id=chunk_ambiguous,
                    destination_node_id=data_second.id,
                    relationship_name="is_part_of",
                ),
                Edge(
                    id=uuid4(),
                    slug=uuid4(),
                    user_id=owner,
                    data_id=data_foreign.id,
                    dataset_id=DATASET_MAIN,
                    source_node_id=chunk_wrong_dataset,
                    destination_node_id=data_foreign.id,
                    relationship_name="is_part_of",
                ),
            ]
        )
        await db.commit()

    @asynccontextmanager
    async def get_async_session():
        async with sessions() as session:
            yield session

    monkeypatch.setattr(
        document_sources,
        "get_relational_engine",
        lambda: SimpleNamespace(get_async_session=get_async_session),
    )
    select_statements.clear()
    yield {
        "selects": select_statements,
        "data_valid": str(data_valid.id),
        "data_second": str(data_second.id),
        "chunk_valid": str(chunk_valid),
        "chunk_orphan": str(chunk_orphan),
        "chunk_ambiguous": str(chunk_ambiguous),
        "chunk_wrong_dataset": str(chunk_wrong_dataset),
        "chunk_already_stamped": str(chunk_already_stamped),
    }
    await engine.dispose()


def _unified_with_hits(hits: list):
    return SimpleNamespace(
        vector=SimpleNamespace(search=AsyncMock(return_value=hits)),
        graph=SimpleNamespace(
            get_filtered_graph_data=AsyncMock(return_value=([], [])),
            get_neighborhood=AsyncMock(return_value=([], [])),
        ),
    )


@pytest.mark.asyncio
async def test_chunks_retriever_end_to_end_resolves_only_unambiguous_legacy_chunks(
    sqlite_chunk_lineage,
):
    hits = [
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_valid"],
            payload={
                "id": sqlite_chunk_lineage["chunk_valid"],
                "text": "Unambiguous legacy chunk text.",
                "chunk_index": 0,
            },
            score=0.05,
        ),
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_already_stamped"],
            payload={
                "id": sqlite_chunk_lineage["chunk_already_stamped"],
                "document_id": sqlite_chunk_lineage["data_second"],
                "document_name": "stamped.md",
                "text": "Modern chunk already carrying document_id.",
                "chunk_index": 1,
            },
            score=0.10,
        ),
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_orphan"],
            payload={"id": sqlite_chunk_lineage["chunk_orphan"], "text": "Orphan chunk."},
            score=0.15,
        ),
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_ambiguous"],
            payload={"id": sqlite_chunk_lineage["chunk_ambiguous"], "text": "Ambiguous chunk."},
            score=0.20,
        ),
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_wrong_dataset"],
            payload={
                "id": sqlite_chunk_lineage["chunk_wrong_dataset"],
                "text": "Wrong-dataset Data parent chunk.",
            },
            score=0.25,
        ),
    ]

    retriever = ChunksRetriever(top_k=5)
    token = current_dataset_id.set(DATASET_MAIN)
    try:
        with patch(
            "cognee.modules.retrieval.chunks_retriever.get_unified_engine",
            AsyncMock(return_value=_unified_with_hits(hits)),
        ):
            retrieved = await retriever.get_retrieved_objects("legacy chunk")
            completion = await retriever.get_completion_from_context(
                "legacy chunk", retrieved, context=None
            )
    finally:
        current_dataset_id.reset(token)

    assert len(sqlite_chunk_lineage["selects"]) == 1

    search_payload = SearchResultPayload(
        result_object=retrieved,
        completion=completion,
        search_type=SearchType.CHUNKS,
        dataset_id=DATASET_MAIN,
        dataset_name="main_dataset",
    )
    items = normalize_search_payload(search_payload)
    entries = [ResponseGraphEntry(**item.model_dump(), source="graph") for item in items]

    assert len(entries) == 5
    # 1. Unambiguous 1:1 legacy chunk gets canonical data_id and document_name
    assert entries[0].metadata == {
        "data_id": sqlite_chunk_lineage["data_valid"],
        "chunk_id": sqlite_chunk_lineage["chunk_valid"],
        "chunk_index": 0,
        "document_name": "legacy_notes.md",
    }
    # 2. Already-stamped chunk keeps its own document_id and document_name
    assert entries[1].metadata == {
        "data_id": sqlite_chunk_lineage["data_second"],
        "chunk_id": sqlite_chunk_lineage["chunk_already_stamped"],
        "chunk_index": 1,
        "document_name": "stamped.md",
    }
    # 3-5. Orphan, ambiguous, and wrong-dataset Data rows must NOT gain data_id
    assert "data_id" not in entries[2].metadata
    assert "data_id" not in entries[3].metadata
    assert "data_id" not in entries[4].metadata


@pytest.mark.asyncio
async def test_chunks_retriever_zero_sql_queries_when_document_id_already_present(
    sqlite_chunk_lineage,
):
    hits = [
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_valid"],
            payload={
                "id": sqlite_chunk_lineage["chunk_valid"],
                "document_id": sqlite_chunk_lineage["data_second"],
                "text": "Already populated.",
            },
            score=0.04,
        )
    ]

    retriever = ChunksRetriever(top_k=5)
    token = current_dataset_id.set(DATASET_MAIN)
    try:
        with patch(
            "cognee.modules.retrieval.chunks_retriever.get_unified_engine",
            AsyncMock(return_value=_unified_with_hits(hits)),
        ):
            retrieved = await retriever.get_retrieved_objects("populated")
            completion = await retriever.get_completion_from_context("populated", retrieved, None)
    finally:
        current_dataset_id.reset(token)

    assert sqlite_chunk_lineage["selects"] == []
    assert completion[0]["document_id"] == sqlite_chunk_lineage["data_second"]


@pytest.mark.asyncio
async def test_chunks_retriever_noop_without_dataset_context(sqlite_chunk_lineage):
    hits = [
        SimpleNamespace(
            id=sqlite_chunk_lineage["chunk_valid"],
            payload={"id": sqlite_chunk_lineage["chunk_valid"], "text": "Unscoped search."},
            score=0.04,
        )
    ]

    retriever = ChunksRetriever(top_k=5)
    token = current_dataset_id.set(None)
    try:
        with patch(
            "cognee.modules.retrieval.chunks_retriever.get_unified_engine",
            AsyncMock(return_value=_unified_with_hits(hits)),
        ):
            retrieved = await retriever.get_retrieved_objects("unscoped")
            completion = await retriever.get_completion_from_context("unscoped", retrieved, None)
    finally:
        current_dataset_id.reset(token)

    assert sqlite_chunk_lineage["selects"] == []
    items = normalize_search_payload(
        SearchResultPayload(completion=completion, search_type=SearchType.CHUNKS)
    )
    assert "data_id" not in items[0].metadata


@pytest.mark.asyncio
async def test_chunks_retriever_fails_open_on_sqlalchemy_error(monkeypatch):
    @asynccontextmanager
    async def failing_session():
        raise OperationalError("SELECT", {}, Exception("relational offline"))
        yield

    monkeypatch.setattr(
        document_sources,
        "get_relational_engine",
        lambda: SimpleNamespace(get_async_session=failing_session),
    )
    chunk_id = str(uuid4())
    hits = [
        SimpleNamespace(
            id=chunk_id,
            payload={"id": chunk_id, "text": "Resilient chunk retrieval."},
            score=0.07,
        )
    ]

    retriever = ChunksRetriever(top_k=5)
    token = current_dataset_id.set(DATASET_MAIN)
    try:
        with patch(
            "cognee.modules.retrieval.chunks_retriever.get_unified_engine",
            AsyncMock(return_value=_unified_with_hits(hits)),
        ):
            retrieved = await retriever.get_retrieved_objects("resilient")
            completion = await retriever.get_completion_from_context("resilient", retrieved, None)
    finally:
        current_dataset_id.reset(token)

    assert len(completion) == 1
    assert completion[0]["text"] == "Resilient chunk retrieval."
    assert "document_id" not in completion[0]


@pytest.mark.asyncio
async def test_bm25_chunks_retriever_resolves_legacy_chunk_without_mutating_cache(
    sqlite_chunk_lineage,
):
    chunk_id = sqlite_chunk_lineage["chunk_valid"]
    graph = SimpleNamespace(
        get_filtered_graph_data=AsyncMock(
            return_value=(
                [(chunk_id, {"type": "DocumentChunk", "text": "legacy lexical passage"})],
                [],
            )
        ),
        get_neighborhood=AsyncMock(return_value=([], [])),
    )
    retriever = BM25ChunksRetriever(top_k=1)

    token = current_dataset_id.set(DATASET_MAIN)
    try:
        with (
            patch(
                "cognee.modules.retrieval.lexical_retriever.get_graph_engine",
                AsyncMock(return_value=graph),
            ),
            patch(
                "cognee.modules.retrieval.utils.conflict_context.get_graph_engine",
                AsyncMock(return_value=graph),
            ),
        ):
            retrieved = await retriever.get_retrieved_objects("lexical")
            completion = await retriever.get_completion_from_context("lexical", retrieved, None)
    finally:
        current_dataset_id.reset(token)

    assert "document_id" not in retriever.payloads[chunk_id]
    items = normalize_search_payload(
        SearchResultPayload(
            completion=completion,
            search_type=SearchType.CHUNKS_LEXICAL,
            dataset_id=DATASET_MAIN,
            dataset_name="main_dataset",
        )
    )
    assert items[0].metadata["data_id"] == sqlite_chunk_lineage["data_valid"]
    assert items[0].metadata["document_name"] == "legacy_notes.md"
