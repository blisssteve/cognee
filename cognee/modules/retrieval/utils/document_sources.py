"""A cited connector chunk's document title and link, carried in the chunk's payload.

A document-mode connector row keeps them in its data record's ``system_metadata`` (``title``,
``url``, written by ``resolve_dlt_sources._build_document_data_item``), with the place it sits
in (``structure``); chunks carry only the stored file name. With references asked for, the
retrievers that cite chunks copy them into the payload as ``document_title`` /
``document_url`` / ``document_parent`` (the nearest ancestor's name), exactly as stored;
whoever prints them escapes them for its own format.
"""

from uuid import UUID

from sqlalchemy import String, and_, func, select
from sqlalchemy.exc import SQLAlchemyError

from cognee.context_global_variables import current_dataset_id
from cognee.infrastructure.databases.relational import get_relational_engine
from cognee.modules.data.models import Data
from cognee.modules.graph.models.Node import Node
from cognee.modules.retrieval.utils.results import payload, result_id
from cognee.shared.logging_utils import get_logger
from cognee.shared.utils import as_uuid

logger = get_logger("document_sources")

TITLE_KEY = "document_title"
URL_KEY = "document_url"
PARENT_KEY = "document_parent"
_LEGACY_LINEAGE_BATCH_SIZE = 500


def _unwrap_chunk(chunk: object) -> object:
    """Unwrap ``(payload, score)`` pairs returned by lexical chunk retrievers."""
    return chunk[0] if isinstance(chunk, tuple) and chunk else chunk


async def resolve_legacy_chunk_documents(chunks: list) -> None:
    """Populate missing ``document_id`` on legacy chunks from dataset-scoped ``DocumentChunk`` nodes.

    Scoped strictly to ``current_dataset_id`` and queried in bounded slices against
    ``index_node_dataset_slug``: only chunks with a single ``DocumentChunk`` ``Node.data_id``
    in the active dataset whose ``Data`` row belongs to that same dataset receive
    ``document_id`` (and ``document_name`` when unset). Chunks that already carry
    ``document_id``, orphans, non-``DocumentChunk`` nodes, ambiguous multi-parent chunks,
    cross-dataset targets, and database read errors leave payloads untouched.
    """
    if not chunks:
        return
    dataset_id = as_uuid(current_dataset_id.get())
    if dataset_id is None:
        return

    missing_by_chunk_id: dict[UUID, list[dict]] = {}
    for raw_chunk in chunks:
        chunk = _unwrap_chunk(raw_chunk)
        if not isinstance(chunk, dict) and not isinstance(getattr(chunk, "payload", None), dict):
            continue
        chunk_payload = payload(chunk)
        if chunk_payload.get("document_id") is not None:
            continue
        chunk_uuid = as_uuid(chunk_payload.get("id") or result_id(chunk))
        if chunk_uuid is not None:
            missing_by_chunk_id.setdefault(chunk_uuid, []).append(chunk_payload)

    if not missing_by_chunk_id:
        return

    chunk_ids = list(missing_by_chunk_id)
    try:
        async with get_relational_engine().get_async_session() as session:
            for start in range(0, len(chunk_ids), _LEGACY_LINEAGE_BATCH_SIZE):
                batch_ids = chunk_ids[start : start + _LEGACY_LINEAGE_BATCH_SIZE]
                statement = (
                    select(
                        Node.slug,
                        func.count(func.distinct(Node.data_id)),
                        func.count(func.distinct(Data.id)),
                        func.min(func.cast(Data.id, String)),
                        func.min(Data.name),
                    )
                    .select_from(Node)
                    .outerjoin(
                        Data,
                        and_(
                            Data.id == Node.data_id,
                            Data.dataset_id == Node.dataset_id,
                        ),
                    )
                    .where(
                        Node.dataset_id == dataset_id,
                        Node.slug.in_(batch_ids),
                        Node.type == "DocumentChunk",
                    )
                    .group_by(Node.slug)
                )
                rows = (await session.execute(statement)).all()
                for slug, parent_count, data_count, raw_data_id, data_name in rows:
                    chunk_uuid = as_uuid(slug)
                    data_uuid = as_uuid(raw_data_id)
                    if (
                        parent_count != 1
                        or data_count != 1
                        or chunk_uuid is None
                        or data_uuid is None
                    ):
                        continue
                    data_id_str = str(data_uuid)
                    for chunk_payload in missing_by_chunk_id.get(chunk_uuid, ()):
                        chunk_payload["document_id"] = data_id_str
                        if (
                            not chunk_payload.get("document_name")
                            and isinstance(data_name, str)
                            and data_name
                        ):
                            chunk_payload["document_name"] = data_name
    except SQLAlchemyError as error:
        logger.warning("Unable to resolve legacy chunk document ids: %s", error)
        return


async def name_chunk_documents(chunks: list) -> None:
    """Copy each connector chunk's document title and link into its payload, in one read.

    Only the records of the dataset the search runs in are read (``current_dataset_id``); a
    chunk of any other dataset keeps no title. Values that are not text are left out, and a
    chunk whose ``document_id`` is not a data id (a custom chunker's string) is left as is.
    """
    await resolve_legacy_chunk_documents(chunks)

    payloads_by_id: dict[UUID, list[dict]] = {}
    for raw_chunk in chunks:
        chunk_payload = payload(_unwrap_chunk(raw_chunk))
        data_id = as_uuid(chunk_payload.get("document_id"))
        if data_id is not None:
            payloads_by_id.setdefault(data_id, []).append(chunk_payload)
    if not payloads_by_id:
        return

    statement = select(Data.id, Data.system_metadata).where(Data.id.in_(payloads_by_id))
    dataset_id = current_dataset_id.get()
    if dataset_id is not None:
        statement = statement.where(Data.dataset_id == dataset_id)
    try:
        async with get_relational_engine().get_async_session() as session:
            rows = (await session.execute(statement)).all()
    except SQLAlchemyError as error:
        # A store that cannot be read leaves the chunks unnamed; it never fails the search.
        logger.warning("Unable to read the cited documents' titles: %s", error)
        return

    for data_id, system_metadata in rows:
        metadata = system_metadata or {}
        named = {
            key: metadata.get(field)
            for key, field in ((TITLE_KEY, "title"), (URL_KEY, "url"))
            if isinstance(metadata.get(field), str) and metadata.get(field)
        }
        parent = _parent_name(metadata.get("structure"))
        if parent:
            named[PARENT_KEY] = parent
        for chunk_payload in payloads_by_id[data_id]:
            chunk_payload.update(named)


def _parent_name(structure: object) -> str | None:
    """The name of the nearest place the row sits in (a Slack channel's ``#name``, a Notion
    page), from the structure its connector wrote; ``None`` when it names none."""
    ancestors = structure.get("ancestors") if isinstance(structure, dict) else None
    nearest = ancestors[0] if isinstance(ancestors, list) and ancestors else None
    name = nearest.get("name") if isinstance(nearest, dict) else None
    return name if isinstance(name, str) and name else None
