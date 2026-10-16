import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError

from cognee.infrastructure.databases.vector.pgvector.PGVectorAdapter import (
    _is_retryable_connection_error,
)


def test_retryable_connection_error_detects_asyncpg_drop():
    error = asyncpg.exceptions.ConnectionDoesNotExistError(
        "connection was closed in the middle of operation"
    )

    assert _is_retryable_connection_error(error) is True


def test_retryable_connection_error_detects_sqlalchemy_wrapped_asyncpg_drop():
    original = asyncpg.exceptions.ConnectionDoesNotExistError(
        "connection was closed in the middle of operation"
    )
    error = DBAPIError.instance(
        statement="insert into vectors values (...) ",
        params=(),
        orig=original,
        dbapi_base_err=asyncpg.PostgresError,
    )

    assert _is_retryable_connection_error(error) is True


@pytest.mark.parametrize("message", ["syntax error", "duplicate key value violates unique constraint"])
def test_retryable_connection_error_ignores_non_connection_errors(message):
    assert _is_retryable_connection_error(RuntimeError(message)) is False
