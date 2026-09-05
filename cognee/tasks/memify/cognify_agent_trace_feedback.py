from typing import Optional
from uuid import UUID

import cognee

from cognee.exceptions import CogneeSystemError, CogneeValidationError
from cognee.modules.pipelines.models.PipelineRunInfo import get_errored_run_info
from cognee.modules.users.models import User
from cognee.shared.logging_utils import get_logger

logger = get_logger("cognify_agent_trace_feedback")


def _coerce_feedback_documents(data: str | list[str]) -> list[str]:
    """Normalize ``str | list[str]`` into non-empty document strings.

    The pipeline feeds this task either a single document or the list of per-session
    documents yielded by ``extract_agent_trace_feedbacks``. Caller data is never
    mutated: a new list is built and only references to the original strings are kept.
    """
    if isinstance(data, list):
        items = data
    elif isinstance(data, str):
        items = [data]
    else:  # Defensive: unexpected type yields no documents -> caller-visible validation error.
        items = []
    return [item for item in items if isinstance(item, str) and item.strip()]


def _session_node_sets(document: str, node_set_name: str) -> list[str]:
    """Base node set plus a per-session node set when the document leads with 'Session ID:'.

    Preserves Steve's local per-session node-set behavior: every document gets the base
    set, and one parsed from a leading ``Session ID: <id>`` line additionally.
    """
    node_sets = [node_set_name]
    lines = document.splitlines()
    first_line = lines[0].strip() if lines else ""
    if first_line.startswith("Session ID:"):
        session_id = first_line.removeprefix("Session ID:").strip()
        if session_id:
            node_sets.append(f"{node_set_name}:{session_id}")
    return node_sets


async def cognify_agent_trace_feedback(
    data: str | list[str],
    dataset_id: Optional[UUID | str] = None,
    node_set_name: str = "agent_trace_feedbacks",
    user: Optional[User] = None,
) -> None:
    """
    Process and cognify agent trace session text into the knowledge graph.

    Accepts a single document or a list of documents (one per session, as emitted by
    ``extract_agent_trace_feedbacks``). Each document is added with its own base node
    set plus an optional session-specific node set parsed from a leading
    ``Session ID: <id>`` line, then the dataset is cognified once. Empty or
    whitespace-only documents are skipped rather than crashing on ``splitlines``.

    Args:
        data: A single agent-trace document, or a list of per-session documents.
        dataset_id: Dataset identifier to write to.
        node_set_name: Node-set name used when adding the trace text.
        user: User the add/cognify calls run as. Without it they fall back to
            the default user, which has no write ACL on multi-tenant deployments.

    Raises:
        CogneeValidationError: If data contains no non-empty documents.
        CogneeSystemError: If cognee operations fail.
    """
    try:
        documents = _coerce_feedback_documents(data)
        if not documents:
            logger.warning(
                "Empty agent trace content provided to cognify_agent_trace_feedback task, skipping"
            )
            raise CogneeValidationError(
                message="Agent trace content cannot be empty",
                log=False,
            )

        logger.info("Processing %d agent trace document(s) for cognification", len(documents))

        for document in documents:
            node_sets = _session_node_sets(document, node_set_name)
            await cognee.add(document, dataset_id=dataset_id, node_set=node_sets, user=user)
            logger.debug(
                "Agent trace content added to cognee with node_set: %s",
                node_sets,
            )

        # raise_on_error=False: one trace session's failed build must not kill
        # the whole memify run — log the cause and let the remaining sessions
        # proceed (the pre-loud-cognify behavior, now with the error visible).
        cognify_result = await cognee.cognify(
            datasets=[dataset_id], user=user, raise_on_error=False
        )
        errored_run = get_errored_run_info(cognify_result)
        if errored_run is not None:
            logger.error(
                "Cognify failed for agent trace content (%s: %s); continuing with the run",
                errored_run.error_class,
                errored_run.error_message,
            )
            return
        logger.info("Agent trace content successfully cognified")

    except CogneeValidationError:
        raise
    except Exception as error:
        logger.error("Error cognifying agent trace content: %s", error)
        raise CogneeSystemError(
            message=f"Failed to cognify agent trace content: {error}",
            log=False,
        )
