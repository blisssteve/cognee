"""Regression test for Task 6: API-key auth must not starve the DB pool.

``get_by_token`` must resolve the API key AND the eagerly loaded User
(``roles``, ``tenants``) inside one short-lived relational-engine async
session, and must never touch FastAPI Users' request-scoped ``user_db.get``.
The request-scoped session stays open for the whole long recall request, so
borrowing its connection to run ``SELECT users ...`` leaves it
``idle in transaction`` and starves the QueuePool.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from cognee.modules.users.get_user_manager import UserManager


def _engine_yielding(session):
    """Build a relational engine whose ``get_async_session()`` yields ``session``."""

    @asynccontextmanager
    async def _ctx():
        yield session

    engine = MagicMock()
    engine.get_async_session = _ctx
    return engine


def _execute_result(scalar_value):
    result = MagicMock()
    result.scalar.return_value = scalar_value
    return result


@pytest.mark.asyncio
async def test_get_by_token_resolves_user_in_one_short_lived_session():
    """Known key: user is loaded eagerly in the engine session, never via user_db."""
    user_id = uuid4()
    api_key_row = MagicMock(user_id=user_id)
    user = MagicMock(id=user_id)

    session = AsyncMock()
    session.execute.side_effect = [_execute_result(api_key_row), _execute_result(user)]

    request_scoped_user_db = AsyncMock()  # must never be touched

    with (
        patch(
            "cognee.modules.users.get_user_manager.get_relational_engine",
            return_value=_engine_yielding(session),
        ) as engine_patch,
        patch(
            "cognee.modules.users.get_user_manager.prepare_api_key",
            return_value="PREPARED",
        ) as prepare,
    ):
        manager = UserManager(request_scoped_user_db)
        result = await manager.get_by_token("raw-token")

    # Token is routed through the canonical key-preparation helper.
    prepare.assert_called_once_with("raw-token")

    # The resolved user comes from the short-lived engine session, not user_db.
    assert result is user

    # Exactly one engine session is used, and it runs both queries.
    engine_patch.assert_called_once()
    assert session.execute.await_count == 2

    # The user lookup eagerly loads roles + tenants so the detached object is
    # safe for background/route use after the session closes.
    user_statement = session.execute.await_args_list[1].args[0]
    options = user_statement._with_options
    paths = " ".join(str(o.path) for o in options)
    assert "User.roles" in paths
    assert "User.tenants" in paths

    # Core regression: the request-scoped user_db was never used.
    request_scoped_user_db.get.assert_not_called()
    request_scoped_user_db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_get_by_token_returns_none_for_unknown_token():
    """Unknown key: returns None and still never touches the request-scoped db."""
    session = AsyncMock()
    session.execute.side_effect = [_execute_result(None)]  # no matching key

    request_scoped_user_db = AsyncMock()

    with (
        patch(
            "cognee.modules.users.get_user_manager.get_relational_engine",
            return_value=_engine_yielding(session),
        ),
        patch(
            "cognee.modules.users.get_user_manager.prepare_api_key",
            return_value="PREPARED",
        ) as prepare,
    ):
        manager = UserManager(request_scoped_user_db)
        result = await manager.get_by_token("unknown")

    assert result is None
    prepare.assert_called_once_with("unknown")
    assert session.execute.await_count == 1  # key lookup only, no user query
    request_scoped_user_db.get.assert_not_called()
    request_scoped_user_db.execute.assert_not_called()
