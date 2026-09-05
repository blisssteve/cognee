from unittest.mock import AsyncMock, patch

import pytest

from cognee.exceptions import CogneeSystemError, CogneeValidationError
from cognee.tasks.memify.cognify_agent_trace_feedback import cognify_agent_trace_feedback


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_success():
    trace_content = "Session ID: trace_session\n\ndraft plan succeeded.\nwrite_summary failed."

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        await cognify_agent_trace_feedback(trace_content, dataset_id="123")

    mock_add.assert_called_once_with(
        trace_content,
        dataset_id="123",
        node_set=["agent_trace_feedbacks", "agent_trace_feedbacks:trace_session"],
        user=None,
    )
    mock_cognify.assert_called_once_with(datasets=["123"], user=None, raise_on_error=False)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_forwards_user():
    """Test user is forwarded to cognee.add/cognee.cognify."""
    trace_content = "Session ID: trace_session\n\ndraft plan succeeded."
    user = object()

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        await cognify_agent_trace_feedback(trace_content, dataset_id="123", user=user)

    mock_add.assert_called_once_with(
        trace_content,
        dataset_id="123",
        node_set=["agent_trace_feedbacks", "agent_trace_feedbacks:trace_session"],
        user=user,
    )
    mock_cognify.assert_called_once_with(datasets=["123"], user=user, raise_on_error=False)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_custom_node_set_name():
    trace_content = "Session ID: trace_session\n\ndraft plan succeeded."

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock),
    ):
        await cognify_agent_trace_feedback(
            trace_content,
            dataset_id="123",
            node_set_name="custom_trace_feedbacks",
        )

    mock_add.assert_called_once_with(
        trace_content,
        dataset_id="123",
        node_set=["custom_trace_feedbacks", "custom_trace_feedbacks:trace_session"],
        user=None,
    )


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_without_session_header_uses_base_node_set():
    trace_content = "draft plan succeeded."

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock),
    ):
        await cognify_agent_trace_feedback(trace_content, dataset_id="123")

    mock_add.assert_called_once_with(
        trace_content,
        dataset_id="123",
        node_set=["agent_trace_feedbacks"],
        user=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "   \n\t  ", None])
async def test_cognify_agent_trace_feedback_rejects_empty_input(value):
    with pytest.raises(CogneeValidationError, match="Agent trace content cannot be empty"):
        await cognify_agent_trace_feedback(value)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_add_failure():
    trace_content = "Session ID: trace_session\n\nfeedback"

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock),
    ):
        mock_add.side_effect = Exception("Add operation failed")

        with pytest.raises(CogneeSystemError, match="Failed to cognify agent trace content"):
            await cognify_agent_trace_feedback(trace_content)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_does_not_cognify_partial_list_add():
    documents = [
        "Session ID: session_a\n\nfeedback A",
        "Session ID: session_b\n\nfeedback B",
    ]

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        mock_add.side_effect = [None, Exception("Second add failed")]

        with pytest.raises(CogneeSystemError, match="Failed to cognify agent trace content"):
            await cognify_agent_trace_feedback(documents, dataset_id="123")

    assert mock_add.await_count == 2
    mock_cognify.assert_not_awaited()


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_cognify_failure():
    trace_content = "Session ID: trace_session\n\nfeedback"

    with (
        patch("cognee.add", new_callable=AsyncMock),
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        mock_cognify.side_effect = Exception("Cognify operation failed")

        with pytest.raises(CogneeSystemError, match="Failed to cognify agent trace content"):
            await cognify_agent_trace_feedback(trace_content)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_handles_list_of_session_documents():
    """The extractor yields one document per session; a list must add each document with its
    own session-specific node set and run cognify once."""
    documents = [
        "Session ID: session_a\n\nfeedback A",
        "Session ID: session_b\n\nfeedback B",
    ]

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        await cognify_agent_trace_feedback(documents, dataset_id="123")

    assert mock_add.call_count == 2
    mock_add.assert_any_call(
        documents[0],
        dataset_id="123",
        node_set=["agent_trace_feedbacks", "agent_trace_feedbacks:session_a"],
        user=None,
    )
    mock_add.assert_any_call(
        documents[1],
        dataset_id="123",
        node_set=["agent_trace_feedbacks", "agent_trace_feedbacks:session_b"],
        user=None,
    )
    mock_cognify.assert_called_once_with(
        datasets=["123"], user=None, raise_on_error=False
    )


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_skips_empty_entries_in_list():
    """Malformed/empty entries inside a list are skipped; only valid documents are added."""
    documents = ["", "   \n  ", "Session ID: only_valid\n\nfeedback"]

    with (
        patch("cognee.add", new_callable=AsyncMock) as mock_add,
        patch("cognee.cognify", new_callable=AsyncMock) as mock_cognify,
    ):
        await cognify_agent_trace_feedback(documents, dataset_id="123")

    mock_add.assert_called_once_with(
        "Session ID: only_valid\n\nfeedback",
        dataset_id="123",
        node_set=["agent_trace_feedbacks", "agent_trace_feedbacks:only_valid"],
        user=None,
    )
    mock_cognify.assert_called_once_with(
        datasets=["123"], user=None, raise_on_error=False
    )


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_does_not_mutate_caller_list():
    documents = ["Session ID: session_a\n\nfeedback A", "  ", ""]
    original = list(documents)

    with (
        patch("cognee.add", new_callable=AsyncMock),
        patch("cognee.cognify", new_callable=AsyncMock),
    ):
        await cognify_agent_trace_feedback(documents, dataset_id="123")

    assert documents == original


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [[], [""], ["   \n\t  ", ""]])
async def test_cognify_agent_trace_feedback_rejects_empty_list(value):
    with pytest.raises(CogneeValidationError, match="Agent trace content cannot be empty"):
        await cognify_agent_trace_feedback(value)


@pytest.mark.asyncio
async def test_cognify_agent_trace_feedback_errored_run_info_does_not_raise():
    """An errored build (raise_on_error=False path) is logged, not raised,
    so one bad trace session can't kill the whole memify run."""
    from uuid import uuid4
