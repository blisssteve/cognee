"""Regression tests for the empty-retrieval completion guard.

Production defect (2026-09-05): a search against a dataset whose knowledge
graph is empty produced ``empty_hybrid_result()`` → an all-whitespace context
string → ``generate_completion`` still called the LLM, which fabricated a
normal-looking answer delivered as an ordinary HTTP-200 success.

The first guard fixed that but over-blocked: it short-circuited *every*
``str`` completion over an empty context, even ones whose conversation history
could ground the answer (a follow-up such as "what did you just say?"), and its
marker prescribed recovery ("the dataset's knowledge graph may be empty or not
yet cognified — add data and run cognify") that no-match retrieval does not
justify.

Current contract for ``_is_empty_retrieval_context`` — the guard fires only
when ALL of these hold:

* ``response_model is str`` — structured planning/steering calls (the agentic
  retriever's ``AgentStep``) legitimately run context-free and must reach the
  LLM;
* the conversation history records no real QA turns — guidance channels
  (durable preferences, the active session guidance block, the bare
  ``Previous conversation:`` wrapper) ride the same parameter but are not
  evidence;
* the context is a string that is blank after stripping — a non-string payload
  is not judged for emptiness here.

When it fires, the marker is neutral: "no relevant information was found",
with no claim about *why* (never "graph may be empty", never "run cognify").

All tests are fully mocked: no LLM provider, database, cognify, or config
beyond the module's own imports is touched.
"""

from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel

from cognee.modules.retrieval.hybrid.context import format_hybrid_context
from cognee.modules.retrieval.hybrid.results import empty_hybrid_result
from cognee.modules.retrieval.utils.completion import (
    EMPTY_CONTEXT_COMPLETION,
    SessionPrompt,
    generate_answer,
    generate_completion,
)

SEARCH_LLM_ENV_VARS = (
    "SEARCH_LLM_MODEL",
    "SEARCH_LLM_ENDPOINT",
    "SEARCH_LLM_API_KEY",
    "SEARCH_LLM_ARGS",
)


@pytest.fixture(autouse=True)
def _no_search_llm_override(monkeypatch):
    """Keep ambient SEARCH_LLM_* env from steering the completion to the override path."""
    for var in SEARCH_LLM_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def make_session_history(turns=(("What is Cognee?", "A memory engine for AI agents."),)):
    """History exactly as SessionManager.format_entries renders QA entries."""
    lines = ["Previous conversation:\n\n"]
    for question, answer in turns:
        lines.append("[2026-09-05T10:00:00]\n")
        lines.append(f"QUESTION: {question}\n")
        lines.append(f"ANSWER: {answer}\n\n")
    return "".join(lines)


# Guidance channels that ride conversation_history without being evidence.
PREFERENCE_HISTORY = (
    "## What this user prefers\n"
    "Most recent first. When two lines conflict, follow the one nearer the top.\n"
    "- prefers concise answers\n"
    "- works in veterinary practice"
)
SESSION_GUIDANCE_HISTORY = (
    "## Active session guidance\n"
    "Items are listed oldest to newest within each section. "
    "When guidance conflicts, prefer the later item.\n"
    "### Preferences\n"
    "- prefers concise answers"
)
WRAPPER_ONLY_HISTORY = "Previous conversation:\n\n"


class TestEmptyContextGuard:
    @pytest.mark.asyncio
    async def test_empty_context_returns_marker_without_llm_call(self):
        """Empty context must yield the marker, with the LLM never invoked."""
        with patch(
            "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
            new_callable=AsyncMock,
        ) as mock_llm:
            result = await generate_completion(
                query="What are the main entities?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                system_prompt="Custom system prompt",
            )

        assert result == EMPTY_CONTEXT_COMPLETION
        mock_llm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_whitespace_context_returns_marker_without_llm_call(self):
        """``format_hybrid_context`` over an empty hybrid result joins zero sections to ''."""
        context = format_hybrid_context(global_context="", retrieved_objects=empty_hybrid_result())
        assert context == ""

        with patch(
            "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
            new_callable=AsyncMock,
        ) as mock_llm:
            result = await generate_completion(
                query="What are the main entities?",
                context=context,
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
            )

        assert result == EMPTY_CONTEXT_COMPLETION
        mock_llm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_nonempty_context_still_calls_llm(self):
        """The guard must not fire when retrieval actually returned context."""
        mock_llm_response = "Grounded answer"

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value=mock_llm_response,
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="What are the main entities?",
                context="## Relevant passages\nEntity A is related to Entity B.",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                system_prompt="Custom system prompt",
            )

        assert result == mock_llm_response
        mock_llm.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_structured_response_model_bypasses_guard(self):
        """Planning/steering calls (e.g. agentic AgentStep) legitimately run context-free."""

        class AgentStep(BaseModel):
            final_answer: str | None = None
            tool_call: dict | None = None

        step = AgentStep(final_answer=None, tool_call={"tool_name": "search"})

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value=step,
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="What are the main entities?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                response_model=AgentStep,
            )

        assert result is step
        mock_llm.assert_awaited_once()


class TestHistoryGroundedCompletions:
    """Meaningful conversation history must reach the LLM even with an empty context."""

    @pytest.mark.asyncio
    async def test_meaningful_history_reaches_llm_over_empty_context(self):
        """A follow-up question is answerable from prior turns alone — no guard."""
        mock_llm_response = "As I said, Cognee is a memory engine."
        history = make_session_history()

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value=mock_llm_response,
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="What did you just say it was?",
                context="   ",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(history=history),
            )

        assert result == mock_llm_response
        mock_llm.assert_awaited_once()
        # The grounding turns must actually be in the prompt the LLM received.
        assert mock_llm.await_args is not None
        sent_text_input = mock_llm.await_args.kwargs["text_input"]
        assert sent_text_input.startswith(history)
        assert sent_text_input.startswith("Previous conversation:")
        assert "QUESTION: What is Cognee?" in sent_text_input

    @pytest.mark.asyncio
    async def test_meaningful_history_reaches_llm_with_whitespace_context(self):
        """Whitespace-only retrieval must not block a history-grounded answer either."""
        context = format_hybrid_context(global_context="", retrieved_objects=empty_hybrid_result())
        assert context == ""

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value="History-grounded answer",
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="Repeat your last answer",
                context=context,
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(
                    history=make_session_history(
                        turns=(("Summarize the report", "The report covers three risks."),)
                    )
                ),
            )

        assert result == "History-grounded answer"
        mock_llm.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "session",
        [
            pytest.param(SessionPrompt(guidance=PREFERENCE_HISTORY), id="preference-block"),
            pytest.param(
                SessionPrompt(guidance=SESSION_GUIDANCE_HISTORY), id="session-guidance-block"
            ),
            pytest.param(SessionPrompt(history=PREFERENCE_HISTORY), id="preference-in-history"),
            pytest.param(
                SessionPrompt(history=SESSION_GUIDANCE_HISTORY), id="session-guidance-in-history"
            ),
            pytest.param(SessionPrompt(history=WRAPPER_ONLY_HISTORY), id="blank-wrapper"),
            pytest.param(SessionPrompt(history="   \n\t\n"), id="whitespace-only"),
            pytest.param(None, id="none"),
            pytest.param(SessionPrompt(), id="empty-string"),
        ],
    )
    async def test_guidance_only_history_does_not_defeat_guard(self, session):
        """Preferences, session guidance, blank wrappers and whitespace are not evidence.

        The sessionless retrievers pass ``load_preference_text()`` and the session
        paths pass the active-context guidance block through ``SessionPrompt``
        (and even if placed into ``history`` directly, non-QA blocks are ignored).
        Letting those lift the guard would restore the original fabrication defect.
        """
        with patch(
            "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
            new_callable=AsyncMock,
        ) as mock_llm:
            result = await generate_completion(
                query="What are the main entities?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=session,
            )

        assert result == EMPTY_CONTEXT_COMPLETION
        mock_llm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_guidance_block_plus_history_grounds_answer(self):
        """SessionPrompt carrying both guidance and QA history still grounds the answer."""
        history = make_session_history()

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value="Grounded follow-up answer",
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="And what did you answer before?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(
                    history=history,
                    guidance=SESSION_GUIDANCE_HISTORY,
                ),
            )

        assert result == "Grounded follow-up answer"
        mock_llm.assert_awaited_once()
        assert mock_llm.await_args is not None
        sent_text_input = mock_llm.await_args.kwargs["text_input"]
        assert sent_text_input.startswith(history)
        assert sent_text_input.endswith(SESSION_GUIDANCE_HISTORY)

    @pytest.mark.asyncio
    async def test_blank_turn_lines_are_not_evidence(self):
        """A rendered turn with blank question AND answer is a wrapper, not history."""
        blank_turns = "Previous conversation:\n\n[10:00:00]\nQUESTION: \nANSWER: \n\n"

        with patch(
            "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
            new_callable=AsyncMock,
        ) as mock_llm:
            result = await generate_completion(
                query="What are the main entities?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(history=blank_turns),
            )

        assert result == EMPTY_CONTEXT_COMPLETION
        mock_llm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_structured_model_with_guidance_only_history_bypasses_guard(self):
        """Structured planning models are never blocked, regardless of history shape."""

        class Plan(BaseModel):
            next_action: str

        plan = Plan(next_action="search")

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value=plan,
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="Plan the next step",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(guidance=PREFERENCE_HISTORY),
                response_model=Plan,
            )

        assert result is plan
        mock_llm.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_non_string_context_is_not_judged_empty(self):
        """A non-string context payload cannot be strip-checked; it must reach the LLM."""
        opaque_context = {"sections": [{"text": "Entity A -> Entity B"}]}

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value="Answer from structured context",
            ) as mock_llm,
        ):
            result = await generate_completion(
                query="What are the main entities?",
                context=opaque_context,  # type: ignore[arg-type]  # deliberately non-str
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
            )

        assert result == "Answer from structured context"
        mock_llm.assert_awaited_once()


class TestNeutralNoResultsMessage:
    def test_marker_is_neutral(self):
        """No-match is not graph-empty: the marker prescribes no recovery action."""
        lowered = EMPTY_CONTEXT_COMPLETION.lower()
        for forbidden in ("cognify", "graph", "dataset", "add data", "empty"):
            assert forbidden not in lowered, f"marker must not mention {forbidden!r}"
        assert EMPTY_CONTEXT_COMPLETION.startswith("No relevant information was found")


class TestStreamingFinalContract:
    """generate_answer over the guard path: no deltas, sink left open, payload authoritative."""

    @pytest.fixture
    def streaming_enabled(self, monkeypatch):
        """Turn the answer-scope preconditions on without touching real config."""
        from cognee.infrastructure.llm.config import get_llm_context_config
        from cognee.infrastructure.llm.streaming.token_sink import (
            TokenSink,
            requested_token_sink,
        )

        class _Cfg:
            llm_answer_streaming = True

        monkeypatch.setattr(
            "cognee.infrastructure.llm.config.get_llm_context_config", lambda: _Cfg()
        )
        from cognee.infrastructure.llm.LLMGateway import LLMGateway as LLMGatewayClass

        monkeypatch.setattr(
            LLMGatewayClass, "supports_answer_streaming", classmethod(lambda cls: True)
        )
        sink = TokenSink()
        token = requested_token_sink.set(sink)
        yield sink
        requested_token_sink.reset(token)

    @staticmethod
    async def _drain(sink):
        from cognee.infrastructure.llm.streaming.token_sink import StreamEvent

        sink.close()
        events = []
        async for event in sink:
            events.append(event)
        return events

    @pytest.mark.asyncio
    async def test_guard_path_emits_no_deltas_and_returns_marker(self, streaming_enabled):
        """Empty context + no history: the marker is the final payload; nothing streams."""
        sink = streaming_enabled

        result = await generate_answer(
            query="What are the main entities?",
            context="",
            user_prompt_path="user_prompt.txt",
            system_prompt_path="system_prompt.txt",
            system_prompt="Custom system prompt",
        )

        assert result == EMPTY_CONTEXT_COMPLETION
        events = await self._drain(sink)
        # At most a stage frame — never a delta, reset or answer_done: the guard
        # ran no LLM, so a consumer must take the returned value as the answer.
        assert all(event.type == "stage" for event in events), events
        assert not sink.emitted_any

    @pytest.mark.asyncio
    async def test_history_grounded_path_streams_the_answer_payload(self, streaming_enabled):
        """Meaningful history: the answer call runs and its return value wins."""
        sink = streaming_enabled

        with (
            patch(
                "cognee.modules.retrieval.utils.completion.render_prompt",
                return_value="User prompt text",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.read_query_prompt",
                return_value="System prompt from file",
            ),
            patch(
                "cognee.modules.retrieval.utils.completion.LLMGateway.acreate_structured_output",
                new_callable=AsyncMock,
                return_value="Grounded streamed answer",
            ) as mock_llm,
        ):
            result = await generate_answer(
                query="What did you just say?",
                context="",
                user_prompt_path="user_prompt.txt",
                system_prompt_path="system_prompt.txt",
                session=SessionPrompt(history=make_session_history()),
            )

        assert result == "Grounded streamed answer"
        mock_llm.assert_awaited_once()
        events = await self._drain(sink)
        assert all(event.type == "stage" for event in events), events
