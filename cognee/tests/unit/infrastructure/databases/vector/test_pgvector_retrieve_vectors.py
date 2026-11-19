"""Unit tests for PGVectorAdapter.retrieve_vectors (bulk raw-vector loader)."""

from __future__ import annotations

from uuid import uuid4

import numpy as np
import pytest
from pgvector.sqlalchemy import HalfVector
from sqlalchemy import column, table

from cognee.infrastructure.databases.vector.pgvector.PGVectorAdapter import (
    PGVectorAdapter,
    CollectionNotFoundError,
)


class _Row:
    def __init__(self, row_id, vector):
        self.id = row_id
        self.vector = vector


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    """Executes selects against a fixed id->vector mapping."""

    def __init__(self, table_data):
        self.table_data = table_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, query):
        compiled = query.compile()
        id_values = None
        for value in compiled.params.values():
            if isinstance(value, (list, tuple)) and value and isinstance(value[0], str):
                id_values = list(value)
                break
        rows = [_Row(i, self.table_data[i]) for i in (id_values or []) if i in self.table_data]
        return _FakeResult(rows)


class _FakeTable:
    def __init__(self):
        self.c = table("pgvector_data_point", column("id"), column("payload"), column("vector")).c


def _make_adapter(table_data, missing_collection=False):
    adapter = PGVectorAdapter.__new__(PGVectorAdapter)
    adapter.get_async_session = lambda: _FakeSession(table_data)  # type: ignore[assignment]

    async def get_table(collection_name):
        if missing_collection:
            raise CollectionNotFoundError(collection_name)
        return _FakeTable()

    adapter.get_table = get_table  # type: ignore[method-assign]
    return adapter


@pytest.mark.asyncio
async def test_retrieve_vectors_returns_only_present_ids():
    id_a, id_b, id_c = str(uuid4()), str(uuid4()), str(uuid4())
    table_data = {id_a: [0.1, 0.2], id_b: None, id_c: [0.3]}
    adapter = _make_adapter(table_data)

    result = await adapter.retrieve_vectors("Entity_name", [id_a, id_b, id_c, str(uuid4())])

    assert set(result.keys()) == {id_a, id_c}
    assert result[id_a] == [0.1, 0.2]
    assert result[id_c] == [0.3]


@pytest.mark.asyncio
async def test_retrieve_vectors_missing_collection_returns_empty():
    adapter = _make_adapter({}, missing_collection=True)

    result = await adapter.retrieve_vectors("missing_collection", [str(uuid4())])
    assert result == {}


@pytest.mark.asyncio
async def test_retrieve_vectors_converts_numpy_rows():
    id_a = str(uuid4())

    adapter = _make_adapter({id_a: np.array([1.0, 2.0, 3.0], dtype=np.float32)})
    result = await adapter.retrieve_vectors("Entity_name", [id_a])
    assert result[id_a] == [1.0, 2.0, 3.0]


@pytest.mark.asyncio
async def test_retrieve_vectors_plaintext_vector_iterates_fine():
    id_a = str(uuid4())

    class _IterableLike:
        def __iter__(self):
            return iter([0.5, 0.5])

    adapter = _make_adapter({id_a: _IterableLike()})
    result = await adapter.retrieve_vectors("Entity_name", [id_a])
    assert result[id_a] == [0.5, 0.5]


@pytest.mark.asyncio
async def test_retrieve_vectors_converts_halfvec_rows():
    id_a = str(uuid4())
    adapter = _make_adapter({id_a: HalfVector([0.25, -0.5])})
    result = await adapter.retrieve_vectors("Entity_name", [id_a])
    assert result == {id_a: [0.25, -0.5]}
