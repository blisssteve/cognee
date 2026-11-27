"""A cited connector chunk carries its document's title and link, read from its data record."""

import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognee.context_global_variables import current_dataset_id
from cognee.modules.data.models import Data, Dataset
from cognee.modules.graph.models.Node import Node
from cognee.modules.retrieval.utils import document_sources
from cognee.modules.retrieval.utils.document_sources import (
    _LEGACY_LINEAGE_BATCH_SIZE,
    name_chunk_documents,
    resolve_legacy_chunk_documents,
)

DATASET_A = uuid4()
DATASET_B = uuid4()
TITLE = "Orion  launch\tplan"
URL = 'HTTPS://wiki.example.com/orion?view=a|b&q="exact"'


@pytest_asyncio.fixture
async def relational(monkeypatch):
    """Two datasets on SQLite: a connector row in each, and a plain labelled note in A.

    The connector row's label differs from its title, as after a rename in Cognee Cloud:
    the payload must carry the title, never the label.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Dataset.__table__.create)
        await conn.run_sync(Data.__table__.create)
    rows = {
        DATASET_A: Data(
            id=uuid4(),
            dataset_id=DATASET_A,
            label="Renamed in Cloud",
            system_metadata={
                "source": "wiki",
                "title": TITLE,
                "url": URL,
                "structure": {"ancestors": [{"kind": "space", "id": "S1", "name": "#orion"}]},
            },
        ),
        DATASET_B: Data(
            id=uuid4(),
            dataset_id=DATASET_B,
            label="Other dataset's secret",
            system_metadata={"source": "wiki", "title": "Other dataset's secret"},
        ),
    }
    note = Data(id=uuid4(), dataset_id=DATASET_A, label="Budget call notes", system_metadata={})
    odd = Data(
        id=uuid4(), dataset_id=DATASET_A, label="Odd", system_metadata={"title": 42, "url": ["x"]}
    )
    async with sessions() as db:
        owner = uuid4()
        db.add_all([Dataset(id=d, name=str(d), owner_id=owner) for d in rows])
        db.add_all([*rows.values(), note, odd])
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
    yield {
        **{dataset: str(row.id) for dataset, row in rows.items()},
        "note": str(note.id),
        "odd": str(odd.id),
    }
    await engine.dispose()


def _chunk(data_id: str) -> SimpleNamespace:
    """A retrieved chunk as the vector stores return it (``ScoredResult``)."""
    return SimpleNamespace(payload={"document_id": data_id, "document_name": "text_5f1c"})


async def _name(chunks: list, dataset) -> None:
    """Name ``chunks`` inside the database context of ``dataset``, as a search does."""
    token = current_dataset_id.set(dataset)
    try:
        await name_chunk_documents(chunks)
    finally:
        current_dataset_id.reset(token)


@pytest.mark.asyncio
async def test_a_connector_chunk_carries_its_title_and_link_as_stored(relational):
    """The title from system_metadata, never the label; both exactly as the connector wrote them."""
    chunk = _chunk(relational[DATASET_A])

    await _name([chunk], DATASET_A)

    assert chunk.payload["document_title"] == TITLE
    assert chunk.payload["document_url"] == URL


@pytest.mark.asyncio
async def test_a_connector_chunk_names_the_place_its_row_sits_in(relational):
    """SDK-1502: the nearest ancestor's name from the row's structure (a Slack channel's
    ``#name``), which is never hashed, so naming it re-cognifies nothing."""
    chunk = _chunk(relational[DATASET_A])

    await _name([chunk], DATASET_A)

    assert chunk.payload["document_parent"] == "#orion"


@pytest.mark.asyncio
async def test_a_plain_document_payload_gains_nothing(relational):
    """A label given to ``add`` is not a connector title: the payload is untouched."""
    chunk = _chunk(relational["note"])

    await _name([chunk], DATASET_A)

    assert chunk.payload == {"document_id": relational["note"], "document_name": "text_5f1c"}


@pytest.mark.asyncio
async def test_only_the_searched_datasets_records_are_read(relational):
    """The scope is the search's own database context: another dataset's row is not read."""
    chunk = _chunk(relational[DATASET_B])

    await _name([chunk], DATASET_A)

    assert "document_title" not in chunk.payload


@pytest.mark.asyncio
async def test_without_a_dataset_the_documents_are_read_by_id(relational):
    """A search without a dataset context reads the ids this search's chunks carry."""
    chunk = _chunk(relational[DATASET_B])

    await _name([chunk], None)

    assert chunk.payload["document_title"] == "Other dataset's secret"
    assert "document_url" not in chunk.payload


@pytest.mark.asyncio
async def test_a_database_error_leaves_the_chunk_unnamed(monkeypatch):
    @asynccontextmanager
    async def failing_session():
        raise OperationalError("SELECT", {}, Exception("database is down"))
        yield

    monkeypatch.setattr(
        document_sources,
        "get_relational_engine",
        lambda: SimpleNamespace(get_async_session=failing_session),
    )
    chunk = _chunk(str(uuid4()))

    await _name([chunk], DATASET_A)

    assert "document_title" not in chunk.payload


@pytest.mark.asyncio
async def test_a_programming_error_is_not_swallowed(monkeypatch):
    def broken_engine():
        raise AttributeError("no such column")

    monkeypatch.setattr(document_sources, "get_relational_engine", broken_engine)

    with pytest.raises(AttributeError):
        await _name([_chunk(str(uuid4()))], DATASET_A)


@pytest.mark.asyncio
async def test_a_chunk_whose_document_id_is_not_a_uuid_is_skipped(relational):
    """``document_id`` is a free-form string on a chunk (a custom chunker, a community store);
    such a chunk is cited by its file as before, and the others are still named."""
    odd, connector = _chunk("legacy-doc-1"), _chunk(relational[DATASET_A])

    await _name([odd, connector], DATASET_A)

    assert odd.payload == {"document_id": "legacy-doc-1", "document_name": "text_5f1c"}
    assert connector.payload["document_title"] == TITLE


@pytest.mark.asyncio
async def test_a_title_or_link_that_is_not_text_is_left_out(relational):
    """A hand-built DataItem may set the keys to anything; only text is carried."""
    chunk = _chunk(relational["odd"])

    await _name([chunk], DATASET_A)

    assert "document_title" not in chunk.payload
    assert "document_url" not in chunk.payload


# ---------------------------------------------------------------------------
# Legacy chunk document_id resolution from dataset-scoped DocumentChunk nodes
# ---------------------------------------------------------------------------


def _set_sqlite_bind_limit(engine, limit: int) -> list[int]:
    """Enforce ``SQLITE_LIMIT_VARIABLE_NUMBER`` on every connection opened by ``engine``."""
    applied_limits: list[int] = []

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_limit(dbapi_connection, _connection_record):
        raw_conn = getattr(dbapi_connection, "_connection", dbapi_connection)
        raw_conn = getattr(raw_conn, "_conn", raw_conn)
        raw_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        applied_limits.append(raw_conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))

    return applied_limits


@pytest_asyncio.fixture
async def legacy_relational(monkeypatch):
    """In-memory SQLite with Dataset, Data, and Node tables plus SQL SELECT query tracking."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    select_statements: list[str] = []
    select_calls: list[tuple[str, tuple[object, ...]]] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_select(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            select_statements.append(statement)
            select_calls.append((statement, tuple(parameters)))

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Dataset.__table__.create)
        await conn.run_sync(Data.__table__.create)
        await conn.run_sync(Node.__table__.create)

    owner = uuid4()
    doc_a1 = Data(
        id=uuid4(),
        dataset_id=DATASET_A,
        name="orion_spec.md",
        owner_id=owner,
        system_metadata={"title": TITLE, "url": URL},
    )
    doc_a2 = Data(id=uuid4(), dataset_id=DATASET_A, name="orion_appendix.md", owner_id=owner)
    doc_b1 = Data(id=uuid4(), dataset_id=DATASET_B, name="other_dataset_doc.md", owner_id=owner)

    chunk_1_to_1 = uuid4()
    chunk_attr_id_only = uuid4()
    chunk_orphan = uuid4()
    chunk_non_chunk_type = uuid4()
    chunk_ambig_two_data = uuid4()
    chunk_ambig_dangling = uuid4()
    chunk_wrong_ds_data = uuid4()
    chunk_wrong_ds_node = uuid4()

    async with sessions() as db:
        db.add_all(
            [
                Dataset(id=DATASET_A, name="dataset_a", owner_id=owner),
                Dataset(id=DATASET_B, name="dataset_b", owner_id=owner),
                doc_a1,
                doc_a2,
                doc_b1,
                # Unambiguous 1:1 DocumentChunk nodes in DATASET_A
                Node(
                    id=uuid4(),
                    slug=chunk_1_to_1,
                    user_id=owner,
                    data_id=doc_a1.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                Node(
                    id=uuid4(),
                    slug=chunk_attr_id_only,
                    user_id=owner,
                    data_id=doc_a2.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                # Non-DocumentChunk node type in DATASET_A must be ignored
                Node(
                    id=uuid4(),
                    slug=chunk_non_chunk_type,
                    user_id=owner,
                    data_id=doc_a1.id,
                    dataset_id=DATASET_A,
                    type="Entity",
                    indexed_fields=[],
                ),
                # Ambiguous: 2 distinct valid Data parents in DATASET_A
                Node(
                    id=uuid4(),
                    slug=chunk_ambig_two_data,
                    user_id=owner,
                    data_id=doc_a1.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                Node(
                    id=uuid4(),
                    slug=chunk_ambig_two_data,
                    user_id=owner,
                    data_id=doc_a2.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                # Ambiguous: 1 valid Data parent + 1 dangling data_id in DATASET_A
                Node(
                    id=uuid4(),
                    slug=chunk_ambig_dangling,
                    user_id=owner,
                    data_id=doc_a1.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                Node(
                    id=uuid4(),
                    slug=chunk_ambig_dangling,
                    user_id=owner,
                    data_id=uuid4(),
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                # Wrong-dataset Data parent: Node in DATASET_A -> Data in DATASET_B
                Node(
                    id=uuid4(),
                    slug=chunk_wrong_ds_data,
                    user_id=owner,
                    data_id=doc_b1.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                ),
                # Node recorded only in DATASET_B (must be invisible when searching DATASET_A)
                Node(
                    id=uuid4(),
                    slug=chunk_wrong_ds_node,
                    user_id=owner,
                    data_id=doc_b1.id,
                    dataset_id=DATASET_B,
                    type="DocumentChunk",
                    indexed_fields=[],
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
    select_calls.clear()
    yield {
        "engine": engine,
        "selects": select_statements,
        "select_calls": select_calls,
        "doc_a1": str(doc_a1.id),
        "doc_a2": str(doc_a2.id),
        "doc_b1": str(doc_b1.id),
        "chunk_1_to_1": str(chunk_1_to_1),
        "chunk_attr_id_only": str(chunk_attr_id_only),
        "chunk_orphan": str(chunk_orphan),
        "chunk_non_chunk_type": str(chunk_non_chunk_type),
        "chunk_ambig_two_data": str(chunk_ambig_two_data),
        "chunk_ambig_dangling": str(chunk_ambig_dangling),
        "chunk_wrong_ds_data": str(chunk_wrong_ds_data),
        "chunk_wrong_ds_node": str(chunk_wrong_ds_node),
    }
    await engine.dispose()


async def _resolve(chunks: list, dataset) -> None:
    token = current_dataset_id.set(dataset)
    try:
        await resolve_legacy_chunk_documents(chunks)
    finally:
        current_dataset_id.reset(token)


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_zero_queries_when_document_id_present(
    legacy_relational,
):
    chunks = [
        SimpleNamespace(
            id=legacy_relational["chunk_1_to_1"],
            payload={"id": legacy_relational["chunk_1_to_1"], "document_id": "existing-doc-id"},
        ),
        {"id": str(uuid4()), "document_id": legacy_relational["doc_a2"]},
    ]

    await _resolve(chunks, DATASET_A)

    assert legacy_relational["selects"] == []
    assert chunks[0].payload["document_id"] == "existing-doc-id"
    assert chunks[1]["document_id"] == legacy_relational["doc_a2"]


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_zero_queries_on_empty_or_non_uuid_chunks(
    legacy_relational,
):
    await _resolve([], DATASET_A)
    await _resolve(
        [
            {"id": "custom-chunk-1", "text": "non-uuid chunk id"},
            SimpleNamespace(id=legacy_relational["chunk_1_to_1"], payload=None),
        ],
        DATASET_A,
    )

    assert legacy_relational["selects"] == []


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_noop_when_current_dataset_id_none(
    legacy_relational,
):
    chunk = SimpleNamespace(payload={"id": legacy_relational["chunk_1_to_1"], "text": "legacy"})

    await _resolve([chunk], None)

    assert legacy_relational["selects"] == []
    assert "document_id" not in chunk.payload


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_resolves_1_to_1_in_one_batched_query(
    legacy_relational,
):
    scored_hit = SimpleNamespace(
        payload={"id": legacy_relational["chunk_1_to_1"], "text": "first"},
    )
    duplicate_with_custom_name = {
        "id": legacy_relational["chunk_1_to_1"],
        "document_name": "preserved_name.md",
        "text": "first duplicate",
    }
    attr_id_hit = SimpleNamespace(
        id=legacy_relational["chunk_attr_id_only"],
        payload={"text": "id on outer result only"},
    )
    lexical_tuple_hit = ({"id": legacy_relational["chunk_1_to_1"], "text": "lexical"}, 1.5)

    await _resolve(
        [scored_hit, duplicate_with_custom_name, attr_id_hit, lexical_tuple_hit],
        DATASET_A,
    )

    assert len(legacy_relational["selects"]) == 1
    assert scored_hit.payload["document_id"] == legacy_relational["doc_a1"]
    assert scored_hit.payload["document_name"] == "orion_spec.md"
    assert duplicate_with_custom_name["document_id"] == legacy_relational["doc_a1"]
    assert duplicate_with_custom_name["document_name"] == "preserved_name.md"
    assert attr_id_hit.payload["document_id"] == legacy_relational["doc_a2"]
    assert attr_id_hit.payload["document_name"] == "orion_appendix.md"
    assert lexical_tuple_hit[0]["document_id"] == legacy_relational["doc_a1"]
    assert lexical_tuple_hit[0]["document_name"] == "orion_spec.md"


@pytest.mark.asyncio
async def test_name_chunk_documents_resolves_legacy_connector_chunk_and_copies_metadata(
    legacy_relational,
):
    chunk = SimpleNamespace(payload={"id": legacy_relational["chunk_1_to_1"], "text": "legacy"})

    await _name([chunk], DATASET_A)

    assert len(legacy_relational["selects"]) == 2
    assert chunk.payload["document_id"] == legacy_relational["doc_a1"]
    assert chunk.payload["document_name"] == "orion_spec.md"
    assert chunk.payload["document_title"] == TITLE
    assert chunk.payload["document_url"] == URL


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_leaves_orphan_ambiguous_non_chunk_and_wrong_dataset_unset(
    legacy_relational,
):
    chunks = {
        key: SimpleNamespace(payload={"id": legacy_relational[key], "text": key})
        for key in (
            "chunk_orphan",
            "chunk_non_chunk_type",
            "chunk_ambig_two_data",
            "chunk_ambig_dangling",
            "chunk_wrong_ds_data",
            "chunk_wrong_ds_node",
        )
    }

    await _resolve(list(chunks.values()), DATASET_A)

    assert len(legacy_relational["selects"]) == 1
    for key, chunk in chunks.items():
        assert "document_id" not in chunk.payload, key
        assert "document_name" not in chunk.payload, key


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_query_plan_uses_dataset_slug_index_and_data_pk(
    legacy_relational,
):
    chunks = [
        SimpleNamespace(payload={"id": legacy_relational["chunk_1_to_1"], "text": "first"}),
        SimpleNamespace(payload={"id": legacy_relational["chunk_attr_id_only"], "text": "second"}),
    ]

    await _resolve(chunks, DATASET_A)

    assert len(legacy_relational["select_calls"]) == 1
    sql, params = legacy_relational["select_calls"][0]
    async with legacy_relational["engine"].connect() as conn:
        plan_rows = (await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params)).all()

    plan_details = [row[-1] for row in plan_rows]
    assert any(
        "SEARCH nodes USING INDEX index_node_dataset_slug" in detail for detail in plan_details
    ), plan_details
    assert any(
        "SEARCH data USING INDEX sqlite_autoindex_data_1" in detail
        or "SEARCH data USING INTEGER PRIMARY KEY" in detail
        for detail in plan_details
    ), plan_details
    assert not any("SCAN nodes" in detail for detail in plan_details), plan_details
    assert not any("SCAN data" in detail for detail in plan_details), plan_details


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_batches_1200_chunks_under_sqlite_999_bind_limit(
    monkeypatch,
):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    applied_limits = _set_sqlite_bind_limit(engine, 999)
    select_calls: list[tuple[str, tuple[object, ...]]] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_select(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            select_calls.append((statement, tuple(parameters)))

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Dataset.__table__.create)
        await conn.run_sync(Data.__table__.create)
        await conn.run_sync(Node.__table__.create)

    owner = uuid4()
    docs = [
        Data(id=uuid4(), dataset_id=DATASET_A, name="batch_doc_0.md", owner_id=owner),
        Data(id=uuid4(), dataset_id=DATASET_A, name="batch_doc_1.md", owner_id=owner),
    ]
    total_chunks = 1200
    chunk_ids = [uuid4() for _ in range(total_chunks)]
    expected_doc_by_chunk = {str(cid): docs[i % len(docs)] for i, cid in enumerate(chunk_ids)}

    async with sessions() as db:
        db.add(Dataset(id=DATASET_A, name="dataset_a", owner_id=owner))
        db.add_all(docs)
        db.add_all(
            [
                Node(
                    id=uuid4(),
                    slug=cid,
                    user_id=owner,
                    data_id=docs[i % len(docs)].id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                )
                for i, cid in enumerate(chunk_ids)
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

    try:
        assert applied_limits == [999]
        # Prove the connection actually rejects an unbatched 1,000-bind query
        async with engine.connect() as conn:
            placeholders = ", ".join("?" for _ in range(1000))
            with pytest.raises(OperationalError, match="too many SQL variables"):
                await conn.exec_driver_sql(
                    f"SELECT slug FROM nodes WHERE slug IN ({placeholders})",
                    tuple(str(uuid4()) for _ in range(1000)),
                )

        select_calls.clear()
        chunks = [
            SimpleNamespace(payload={"id": str(cid), "text": f"chunk {i}"})
            for i, cid in enumerate(chunk_ids)
        ]

        await _resolve(chunks, DATASET_A)

        assert len(select_calls) == 3
        param_counts = [len(params) for _sql, params in select_calls]
        # Each batch binds dataset_id + <= 500 chunk slugs + type='DocumentChunk'
        assert param_counts == [_LEGACY_LINEAGE_BATCH_SIZE + 2, _LEGACY_LINEAGE_BATCH_SIZE + 2, 202]
        assert all(count <= 999 for count in param_counts)

        resolved_count = 0
        for chunk in chunks:
            expected_doc = expected_doc_by_chunk[chunk.payload["id"]]
            assert chunk.payload["document_id"] == str(expected_doc.id)
            assert chunk.payload["document_name"] == expected_doc.name
            resolved_count += 1
        assert resolved_count == total_chunks
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_preserves_earlier_batches_when_later_batch_fails(
    monkeypatch,
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Dataset.__table__.create)
        await conn.run_sync(Data.__table__.create)
        await conn.run_sync(Node.__table__.create)

    owner = uuid4()
    doc = Data(id=uuid4(), dataset_id=DATASET_A, name="partial_doc.md", owner_id=owner)
    chunk_ids = [uuid4() for _ in range(_LEGACY_LINEAGE_BATCH_SIZE + 100)]

    async with sessions() as db:
        db.add(Dataset(id=DATASET_A, name="dataset_a", owner_id=owner))
        db.add(doc)
        db.add_all(
            [
                Node(
                    id=uuid4(),
                    slug=cid,
                    user_id=owner,
                    data_id=doc.id,
                    dataset_id=DATASET_A,
                    type="DocumentChunk",
                    indexed_fields=[],
                )
                for cid in chunk_ids
            ]
        )
        await db.commit()

    execute_calls = 0

    @asynccontextmanager
    async def failing_second_batch_session():
        async with sessions() as session:
            real_execute = session.execute

            async def flaky_execute(statement, *args, **kwargs):
                nonlocal execute_calls
                execute_calls += 1
                if execute_calls == 2:
                    raise OperationalError("SELECT", {}, Exception("batch 2 failed"))
                return await real_execute(statement, *args, **kwargs)

            session.execute = flaky_execute
            yield session

    monkeypatch.setattr(
        document_sources,
        "get_relational_engine",
        lambda: SimpleNamespace(get_async_session=failing_second_batch_session),
    )

    try:
        chunks = [SimpleNamespace(payload={"id": str(cid), "text": "legacy"}) for cid in chunk_ids]

        await _resolve(chunks, DATASET_A)

        assert execute_calls == 2
        for chunk in chunks[:_LEGACY_LINEAGE_BATCH_SIZE]:
            assert chunk.payload["document_id"] == str(doc.id)
            assert chunk.payload["document_name"] == "partial_doc.md"
        for chunk in chunks[_LEGACY_LINEAGE_BATCH_SIZE:]:
            assert "document_id" not in chunk.payload
            assert "document_name" not in chunk.payload
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_resolve_legacy_chunk_documents_fails_open_on_sqlalchemy_error(monkeypatch):
    @asynccontextmanager
    async def failing_session():
        raise OperationalError("SELECT", {}, Exception("database is down"))
        yield

    monkeypatch.setattr(
        document_sources,
        "get_relational_engine",
        lambda: SimpleNamespace(get_async_session=failing_session),
    )
    chunk = SimpleNamespace(payload={"id": str(uuid4()), "text": "legacy"})

    await _resolve([chunk], DATASET_A)

    assert chunk.payload == {"id": chunk.payload["id"], "text": "legacy"}
