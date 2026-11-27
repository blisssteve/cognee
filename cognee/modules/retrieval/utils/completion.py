import asyncio
import json
import logging
import os
from typing import Any, NamedTuple

from cognee.infrastructure.llm.LLMGateway import LLMGateway
from cognee.infrastructure.llm.pipeline_stage import pipeline_stage
from cognee.infrastructure.llm.prompts import read_query_prompt, render_prompt
from cognee.infrastructure.llm.streaming.token_sink import answer_scope
from cognee.modules.observability import COGNEE_RESULT_SUMMARY, new_span


def _get_search_llm_override():
    """Get search-specific LLM configuration override if set."""
    search_model = os.environ.get("SEARCH_LLM_MODEL")
    search_endpoint = os.environ.get("SEARCH_LLM_ENDPOINT")
    search_api_key = os.environ.get("SEARCH_LLM_API_KEY")
    search_args = os.environ.get("SEARCH_LLM_ARGS")

    if search_model and search_endpoint and search_api_key:
        options = {
            "model": search_model,
            "base_url": search_endpoint,
            "api_key": search_api_key,
            # BAML's non-streaming OpenAI call path expects one JSON response body.
            # Some OpenAI-compatible routers default to SSE if stream is omitted.
            "stream": False,
        }

        if search_args:
            try:
                extra_options = json.loads(search_args)
            except json.JSONDecodeError as error:
                logging.getLogger(__name__).warning(
                    "Ignoring invalid SEARCH_LLM_ARGS JSON",
                    extra={"error_type": type(error).__name__},
                )
            else:
                if isinstance(extra_options, dict):
                    options.update(extra_options)
                else:
                    logging.getLogger(__name__).warning(
                        "Ignoring SEARCH_LLM_ARGS because it is not a JSON object",
                        extra={"value_type": type(extra_options).__name__},
                    )

        # BAML's override path requires one JSON response body. Do not allow
        # SEARCH_LLM_ARGS to re-enable SSE after merging custom options.
        options["stream"] = False

        return {
            "model": search_model,
            "endpoint": search_endpoint,
            "api_key": search_api_key,
            "options": options,
        }
    return None


async def _generate_completion_with_override(
    text_input: str,
    system_prompt: str,
    response_model: type,
    override_config: dict,
) -> Any:
    """Generate completion using a custom LLM configuration (bypasses BAML cache)."""
    try:
        from baml_py import ClientRegistry

        from cognee.infrastructure.llm.structured_output_framework.baml.baml_client import b
        from cognee.infrastructure.llm.structured_output_framework.baml.baml_client.type_builder import (
            TypeBuilder,
        )
        from cognee.infrastructure.llm.structured_output_framework.baml.baml_src.extraction.create_dynamic_baml_type import (
            create_dynamic_baml_type,
        )

        # Create a custom client registry for search
        registry = ClientRegistry()
        registry.add_llm_client(
            name="search_client",
            provider="openai",
            options=override_config["options"],
        )
        registry.set_primary("search_client")

        # Create dynamic type for response
        tb = TypeBuilder()
        type_builder = create_dynamic_baml_type(tb, tb.ResponseModel, response_model)

        result = await b.AcreateStructuredOutput(
            text_input=text_input,
            system_prompt=system_prompt,
            baml_options={"client_registry": registry, "tb": type_builder},
        )

        if response_model is str:
            return str(result.text)
        return response_model.model_validate(result.dict())
    except Exception as e:
        # Fall back to default on error without dumping the full prompt/context into logs.
        logging.getLogger(__name__).warning(
            "Search LLM override failed, using default",
            extra={"error_type": type(e).__name__},
        )
        return await LLMGateway.acreate_structured_output(
            text_input=text_input,
            system_prompt=system_prompt,
            response_model=response_model,
        )


class SessionPrompt(NamedTuple):
    """The session layer of a completion: the conversation history and the guidance
    block (session guidance, or the durable preference block when sessionless). Either
    may be empty; ``SessionPrompt()`` is the sessionless, preference-free layer.
    """

    history: str = ""
    guidance: str = ""


def build_completion_prompts(
    *,
    query: str,
    context: Any,
    user_prompt_path: str,
    system_prompt_path: str,
    system_prompt: str | None = None,
    session: SessionPrompt | None = None,
) -> tuple[str, str]:
    """Assemble the exact ``(user_prompt, system_prompt)`` pair a completion sends.

    The system prompt is the retriever's task template, nothing else. The user prompt is
    the session history, then the rendered question and context, then the guidance block
    last; empty layers are skipped. The order is measured, not chosen by taste: see
    "Completion prompt layout" in docs/retrieval-internals.md before moving anything.

    Pure and side-effect free. ``generate_completion`` builds its prompts here, and so
    does the ``only_context`` preview, so a caller asking what the LLM *would* receive
    gets the real strings instead of a reconstruction that drifts as templates change.
    """
    rendered = render_prompt(user_prompt_path, {"question": query, "context": context})
    resolved_system_prompt = (
        system_prompt if system_prompt else read_query_prompt(system_prompt_path)
    )
    if resolved_system_prompt is None:
        # read_query_prompt logs and returns None on a missing file. Surfacing that here
        # keeps the Tuple[str, str] contract honest and stops a typo in a prompt path
        # from masquerading as "this retriever has no prompt template" downstream.
        raise FileNotFoundError(f"System prompt template {system_prompt_path!r} could not be read.")

    session = session or SessionPrompt()
    user_prompt = "\n\n".join(filter(None, (session.history, rendered, session.guidance)))
    return user_prompt, resolved_system_prompt


EMPTY_CONTEXT_COMPLETION = "No relevant information was found for this question."

# The only history shape that can ground an answer on its own: rendered QA turns
# from SessionManager.format_entries (cognee/infrastructure/session/session_manager.py).
# Detection is deliberately positive — an unknown channel that starts riding
# conversation_history fails toward the guard (and the honest no-results answer),
# never toward a fabricated completion.
_CONVERSATION_TURN_MARKERS = ("QUESTION:", "ANSWER:")


def _history_grounds_answer(conversation_history: str | None) -> bool:
    """True when the history records real conversational turns.

    Several channels ride ``conversation_history`` without being evidence:
    durable user preferences (``## What this user prefers``), the active session
    guidance block (``## Active session guidance``), and the bare
    ``Previous conversation:`` wrapper with no entries behind it. They tell the
    model *how* to answer, not *what was said*, so none of them may silence the
    empty-context guard; a rendered QA turn can, because a follow-up question
    ("what did you just say?") is answerable from the turns alone even when
    retrieval matched nothing this turn.
    """
    if not isinstance(conversation_history, str):
        return False
    for line in conversation_history.splitlines():
        for marker in _CONVERSATION_TURN_MARKERS:
            if line.startswith(marker) and line[len(marker) :].strip():
                return True
    return False


def _is_empty_retrieval_context(
    context: Any,
    response_model: type,
    conversation_history: str | None = None,
) -> bool:
    """True when this completion has nothing at all to answer from.

    All three gates must hold to short-circuit:

    * ``response_model`` — planning/steering calls (e.g. the agentic retriever's
      ``AgentStep`` steps) legitimately start with an empty context and must keep
      reaching the LLM, so anything but ``str`` never short-circuits.
    * ``conversation_history`` — history containing real QA turns can ground a
      follow-up answer on its own and lifts the guard. Guidance-only channels
      (preferences, session guidance, a blank wrapper) do not; see
      :func:`_history_grounds_answer`.
    * ``context`` — only a string that is blank after stripping counts as empty.
      A non-string payload cannot be judged for emptiness here, and no-match is
      not graph-empty: the guard reports "nothing was found", never *why*.
    """
    if response_model is not str:
        return False
    if _history_grounds_answer(conversation_history):
        return False
    if not isinstance(context, str):
        return False
    return not context.strip()


async def generate_completion(
    query: str,
    context: str,
    user_prompt_path: str,
    system_prompt_path: str,
    system_prompt: str | None = None,
    session: SessionPrompt | None = None,
    response_model: type = str,
) -> Any:
    """Generates a completion using LLM with given context and prompts."""
    if _is_empty_retrieval_context(context, response_model, session.history if session else None):
        # Empty-retrieval guard: an LLM called over an empty context does not
        # say "I found nothing" — it fabricates a confident, normal-looking
        # answer, which callers then surface as an ordinary HTTP-200 success.
        # Return a deterministic marker instead of billing that completion.
        # The marker stays neutral on purpose: no matches does not mean the
        # graph is empty, so it prescribes no recovery (no "add data and
        # cognify") — deciding *why* retrieval came back empty is a caller's
        # job, with evidence this layer does not have. History that records
        # real conversational turns lifts the guard (the answer can be grounded
        # in them); guidance-only channels never do.
        with new_span("cognee.llm.completion") as span:
            span.set_attribute("cognee.llm.empty_context_shortcircuit", True)
            span.set_attribute("cognee.llm.query_length", len(query))
            span.set_attribute(
                COGNEE_RESULT_SUMMARY,
                "Empty retrieval context: deterministic no-information answer (no LLM call)",
            )
            return EMPTY_CONTEXT_COMPLETION

    user_prompt, system_prompt = build_completion_prompts(
        query=query,
        context=context,
        user_prompt_path=user_prompt_path,
        system_prompt_path=system_prompt_path,
        system_prompt=system_prompt,
        session=session,
    )

    with pipeline_stage("query"), new_span("cognee.llm.completion") as span:
        span.set_attribute("cognee.llm.prompt_path", system_prompt_path)
        span.set_attribute("cognee.llm.context_length", len(context))
        span.set_attribute("cognee.llm.query_length", len(query))

        override_config = _get_search_llm_override()
        if override_config:
            result = await _generate_completion_with_override(
                text_input=user_prompt,
                system_prompt=system_prompt,
                response_model=response_model,
                override_config=override_config,
            )
        else:
            result = await LLMGateway.acreate_structured_output(
                text_input=user_prompt,
                system_prompt=system_prompt,
                response_model=response_model,
            )

        if isinstance(result, str):
            span.set_attribute("cognee.llm.response_length", len(result))
        span.set_attribute(COGNEE_RESULT_SUMMARY, "LLM completion generated")
        return result


async def generate_answer(
    query: str,
    context: str,
    user_prompt_path: str,
    system_prompt_path: str,
    system_prompt: str | None = None,
    session: SessionPrompt | None = None,
    response_model: type = str,
) -> Any:
    """The one completion a listening client may watch.

    Identical to :func:`generate_completion` except that a client streaming this
    request receives this call's tokens as they are produced. That is the whole
    difference, and it is why the choice is a function name rather than a flag:
    every other completion in a request — turn analysis, summarisation, subquery
    answers, agentic steps — calls ``generate_completion`` and therefore can
    never take the stream, without any of them knowing streaming exists.

    Callers do not need a sink, a session, or the feature enabled. With none of
    those the call behaves exactly like ``generate_completion``.
    """
    # A structured response_model never reaches the adapters' streaming path, so
    # say so here rather than announcing a stream that emits nothing. This is the
    # natural home for the check: generate_answer is the only place that holds
    # both the response model and the decision to stream.
    async with answer_scope(stage="generating", can_stream=response_model is str):
        return await generate_completion(
            query=query,
            context=context,
            user_prompt_path=user_prompt_path,
            system_prompt_path=system_prompt_path,
            system_prompt=system_prompt,
            session=session,
            response_model=response_model,
        )


async def generate_completion_batch(
    query_batch: list[str],
    context: list[str],
    user_prompt_path: str,
    system_prompt_path: str,
    system_prompt: str | None = None,
    session: SessionPrompt | None = None,
    response_model: type = str,
) -> list[Any]:
    """Generates completions for a batch of queries in parallel."""
    return await asyncio.gather(
        *[
            generate_completion(
                query=q,
                context=c,
                user_prompt_path=user_prompt_path,
                system_prompt_path=system_prompt_path,
                system_prompt=system_prompt,
                session=session,
                response_model=response_model,
            )
            for q, c in zip(query_batch, context)
        ]
    )


async def generate_session_completion_with_optional_summary(
    *,
    query: str,
    context: str,
    session: SessionPrompt | None,
    user_prompt_path: str,
    system_prompt_path: str,
    system_prompt: str | None = None,
    response_model: type = str,
    summarize_context: bool = False,
) -> tuple[Any, str, Any]:
    """
    Run LLM completion (and optionally summarization) for the session-manager flow.
    Returns (completion, context_to_store, feedback_result).
    When summarize_context is True, context_to_store is the summarized context; otherwise "".
    Feedback analysis runs before retrieval/generation in SessionManager.prepare_session_turn.
    """
    if summarize_context:
        context_summary, completion = await asyncio.gather(
            summarize_text(context),
            generate_completion(
                query=query,
                context=context,
                user_prompt_path=user_prompt_path,
                system_prompt_path=system_prompt_path,
                system_prompt=system_prompt,
                session=session,
                response_model=response_model,
            ),
        )
        return (completion, context_summary, None)

    completion = await generate_completion(
        query=query,
        context=context,
        user_prompt_path=user_prompt_path,
        system_prompt_path=system_prompt_path,
        system_prompt=system_prompt,
        session=session,
        response_model=response_model,
    )
    return (completion, "", None)


async def batch_llm_completion(
    user_prompts: list[str],
    system_prompt: str,
    response_model: type = str,
) -> list[Any]:
    """Run a batch of pre-built prompts through the LLM in parallel."""
    return list(
        await asyncio.gather(
            *[
                LLMGateway.acreate_structured_output(
                    text_input=prompt, system_prompt=system_prompt, response_model=response_model
                )
                for prompt in user_prompts
            ]
        )
    )


async def summarize_text(
    text: str,
    system_prompt_path: str = "summarize_search_results.txt",
    system_prompt: str | None = None,
) -> str:
    """Summarizes text using LLM with the specified prompt."""
    system_prompt = system_prompt if system_prompt else read_query_prompt(system_prompt_path)

    with new_span("cognee.llm.summarize") as span:
        span.set_attribute("cognee.llm.input_length", len(text))
        result = await LLMGateway.acreate_structured_output(
            text_input=text,
            system_prompt=system_prompt,
            response_model=str,
        )
        if isinstance(result, str):
            span.set_attribute("cognee.llm.response_length", len(result))
        span.set_attribute(COGNEE_RESULT_SUMMARY, "Text summarized")
        return result
