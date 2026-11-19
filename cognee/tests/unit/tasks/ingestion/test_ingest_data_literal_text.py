"""``DataItem.literal_text`` must stop URL/path sniffing at the storage boundary.

A document synced from an external source (e.g. an untitled Notion page) or an
archived document restored via COGX preserve-mode can have content that is just
a URL or a path that happens to exist on the host.

``ingest_data`` passes the complete ``DataItem`` to storage so literal content
and paths produced by Cognee itself retain their distinct provenance.
The central helper ``save_data_item_to_storage_detailed`` handles ``literal_text``:
it validates that the payload is a string and writes it verbatim without
fetching URLs, interpreting S3 locators, or reading host files. The tests use
the real storage helper with its external I/O mocked.
"""

import importlib
import os
import tempfile
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from cognee.infrastructure.databases.relational.sqlalchemy.SqlAlchemyAdapter import (
    SQLAlchemyAdapter,
)
from cognee.infrastructure.files.utils.get_file_metadata import FileMetadata
from cognee.infrastructure.loaders.LoaderInterface import LoaderResult
from cognee.modules.data.models import Data, Dataset
from cognee.modules.ingestion import StoredFile
from cognee.modules.ingestion.exceptions import IngestionError
from cognee.tasks.ingestion.data_item import DataItem

ingest_module = importlib.import_module("cognee.tasks.ingestion.ingest_data")
storage_module = importlib.import_module("cognee.tasks.ingestion.save_data_item_to_storage")

USER = SimpleNamespace(id=uuid4(), tenant_id=None)
DATASET_ID = uuid4()


@pytest.fixture(autouse=True)
def _isolate_cache_env(monkeypatch):
    """Ensure temporary sqlite migration does not collide with host .env CACHE_BACKEND."""
    monkeypatch.setenv("CACHE_BACKEND", "sqlite")
    monkeypatch.delenv("CACHE_DB_URL", raising=False)


def _metadata(content_hash: str = "hash-1") -> FileMetadata:
    return {
        "name": "doc",
        "file_path": "/tmp/doc.txt",
        "mime_type": "text/plain",
        "extension": "txt",
        "content_hash": content_hash,
        "file_size": 11,
    }


async def _make_engine():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name
    engine = SQLAlchemyAdapter(f"sqlite+aiosqlite:///{db_path}")
    await engine.create_database()
    return engine, db_path


async def _run_ingest(
    data_item,
    text_save_mock=None,
    fetch_mock=None,
    spy_storage_input=None,
):
    engine, db_path = await _make_engine()
    dataset = Dataset(id=DATASET_ID, name="ds", owner_id=USER.id)
    ctx = SimpleNamespace(dataset=dataset, user=USER, extras={})
    try:
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(ingest_module, "get_relational_engine", lambda: engine)
            )
            stack.enter_context(patch.object(ingest_module, "get_data_file_path", lambda p: p))
            stack.enter_context(
                patch.object(
                    ingest_module,
                    "data_item_to_text_file",
                    AsyncMock(
                        return_value=(
                            LoaderResult(file_path="/tmp/doc.txt", file_metadata=_metadata()),
                            SimpleNamespace(loader_name="text_loader"),
                        )
                    ),
                )
            )

            # Central helper safety: patch leaf file-saving and web-fetcher inside storage_module,
            # but exercise the real save_data_item_to_storage_detailed logic.
            if text_save_mock is not None:
                stack.enter_context(
                    patch.object(storage_module, "save_data_to_file_detailed", text_save_mock)
                )
            if fetch_mock is not None:
                stack.enter_context(patch.object(storage_module, "fetch_page_content", fetch_mock))

            # Spy on actual helper invocation without bypassing it
            if spy_storage_input is not None:
                orig_helper = ingest_module.save_data_item_to_storage_detailed

                async def _spy_helper(arg):
                    spy_storage_input(arg)
                    return await orig_helper(arg)

                stack.enter_context(
                    patch.object(
                        ingest_module,
                        "save_data_item_to_storage_detailed",
                        _spy_helper,
                    )
                )

            rows = await ingest_module.ingest_data(
                data=data_item,
                dataset_name="ds",
                user=USER,
                dataset_id=DATASET_ID,
                ctx=ctx,
            )
        async with engine.get_async_session() as session:
            stored = await session.get(Data, rows[0].id)
        return stored
    finally:
        await engine.engine.dispose()
        os.unlink(db_path)


@pytest.mark.asyncio
async def test_literal_text_url_content_is_stored_as_text_not_fetched():
    content = "https://example.com/x"
    fetch_mock = AsyncMock(side_effect=AssertionError("URL was fetched"))
    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )

    stored = await _run_ingest(
        DataItem(data=content, literal_text=True),
        text_save_mock=text_save_mock,
        fetch_mock=fetch_mock,
    )

    assert stored is not None
    fetch_mock.assert_not_called()
    text_save_mock.assert_awaited_once_with(content)


@pytest.mark.asyncio
async def test_literal_text_existing_path_content_is_stored_as_text_not_read(tmp_path):
    existing_file = tmp_path / "secret.txt"
    existing_file.write_text("do not leak this", encoding="utf-8")
    content = str(existing_file)

    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )

    stored = await _run_ingest(
        DataItem(data=content, literal_text=True),
        text_save_mock=text_save_mock,
    )

    assert stored is not None
    text_save_mock.assert_awaited_once_with(content)


@pytest.mark.asyncio
async def test_literal_text_s3_content_is_stored_as_text_not_treated_as_s3_path():
    content = "s3://some-bucket/some-key"
    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )

    stored = await _run_ingest(
        DataItem(data=content, literal_text=True),
        text_save_mock=text_save_mock,
    )

    assert stored is not None
    text_save_mock.assert_awaited_once_with(content)


@pytest.mark.asyncio
async def test_literal_text_file_uri_content_is_stored_as_text_not_read():
    content = "file:///etc/passwd"
    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )

    stored = await _run_ingest(
        DataItem(data=content, literal_text=True),
        text_save_mock=text_save_mock,
    )

    assert stored is not None
    text_save_mock.assert_awaited_once_with(content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(12345, id="integer"),
        pytest.param(["list"], id="list"),
        pytest.param({"text": "https://example.com/x"}, id="dict"),
        pytest.param(b"https://example.com/x", id="bytes-url"),
        pytest.param(Path("/etc/passwd"), id="path-object"),
        pytest.param(SimpleNamespace(file=BytesIO(b"bytes"), filename="report.txt"), id="upload"),
    ],
)
async def test_literal_text_rejects_non_string(content):
    """Strict validation also applies through ingest_data's actual storage helper."""
    save_mock = AsyncMock(side_effect=AssertionError("storage must not run for non-string"))
    fetch_mock = AsyncMock(side_effect=AssertionError("fetch must not run for non-string"))

    with pytest.raises(IngestionError, match="literal_text requires a string payload"):
        await _run_ingest(
            DataItem(data=content, literal_text=True),
            text_save_mock=save_mock,
            fetch_mock=fetch_mock,
        )

    save_mock.assert_not_awaited()
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_titled_row_without_literal_text_takes_the_normal_storage_path():
    content = "# My Page\n\nbody text"
    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )

    stored = await _run_ingest(
        DataItem(data=content),
        text_save_mock=text_save_mock,
    )

    assert stored is not None
    text_save_mock.assert_awaited_once_with(content)


@pytest.mark.asyncio
async def test_normal_nonliteral_routing_unchanged(tmp_path):
    # 1. URL without literal_text triggers outbound fetch
    url = "https://example.com/fetched-page"
    fetch_mock = AsyncMock(return_value={url: "<html>example</html>"})
    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )
    with patch.object(storage_module, "validate_outbound_url", AsyncMock()):
        await _run_ingest(
            DataItem(data=url, literal_text=False),
            text_save_mock=text_save_mock,
            fetch_mock=fetch_mock,
        )
    fetch_mock.assert_awaited_once_with(url)

    # 2. Existing file without literal_text routes to local file URI without calling text save
    existing_file = tmp_path / "normal_file.txt"
    existing_file.write_text("file content", encoding="utf-8")
    text_save_mock_file = AsyncMock(
        side_effect=AssertionError("Should not call text save for existing file")
    )
    with patch.object(ingest_module, "open_data_file") as mock_open:
        mock_open.return_value.__aenter__.return_value = SimpleNamespace()
        with patch.object(ingest_module.ingestion, "classify") as mock_classify:
            mock_classified = SimpleNamespace(aget_metadata=AsyncMock(return_value=_metadata()))
            mock_classify.return_value = mock_classified
            stored = await _run_ingest(
                DataItem(data=str(existing_file), literal_text=False),
                text_save_mock=text_save_mock_file,
            )
            assert stored is not None


@pytest.mark.asyncio
async def test_cogx_data_item_wrapper_retention():
    # Preserves DataItem wrapper when literal_text=True (used by COGX restore)
    literal_item = DataItem(data="archived raw markdown", literal_text=True)
    captured_inputs = []

    text_save_mock = AsyncMock(
        return_value=StoredFile(file_path="/tmp/doc.txt", metadata=_metadata())
    )
    await _run_ingest(
        literal_item,
        text_save_mock=text_save_mock,
        spy_storage_input=captured_inputs.append,
    )

    assert len(captured_inputs) == 1
    assert captured_inputs[0] is literal_item
    assert isinstance(captured_inputs[0], DataItem)
    assert captured_inputs[0].literal_text is True


@pytest.mark.asyncio
async def test_internal_path_retains_provenance_when_caller_paths_are_disabled(
    tmp_path, monkeypatch
):
    cloned_file = tmp_path / "README.md"
    cloned_file.write_text("cloned repository text")
    monkeypatch.setattr(storage_module.settings, "accept_local_file_path", False)
    # Keep the test independent of the configured allowlist. Only the cloned file
    # may reach path resolution; the same path from a caller must fail at the gate.
    classified = SimpleNamespace(aget_metadata=AsyncMock(return_value=_metadata()))
    with (
        patch.object(storage_module, "resolve_local_path", return_value=cloned_file) as resolve,
        patch.object(ingest_module, "open_data_file") as opened,
        patch.object(ingest_module.ingestion, "classify", return_value=classified),
    ):
        item = DataItem(data=str(cloned_file), cognee_path=True)
        captured_inputs = []
        await _run_ingest(item, spy_storage_input=captured_inputs.append)
        assert len(captured_inputs) == 1 and captured_inputs[0] is item
        resolve.assert_called_once_with(str(cloned_file), must_exist=True)
        opened.assert_called_once_with(cloned_file.as_uri())
        resolve.reset_mock()
        opened.reset_mock()
        with pytest.raises(IngestionError, match="Server-side paths are not accepted"):
            await _run_ingest(DataItem(data=str(cloned_file)))
        resolve.assert_not_called()
        opened.assert_not_called()
