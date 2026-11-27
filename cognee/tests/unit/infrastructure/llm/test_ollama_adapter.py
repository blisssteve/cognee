"""OllamaAPIAdapter uses a native async client — it must not block the event loop.

The adapter wraps an async ``AsyncOpenAI`` client (``instructor.from_openai``), so its
``async def`` methods ``await`` the client directly. (The previous implementation wrapped a
*synchronous* client and offloaded the blocking call via ``asyncio.to_thread``; with the
async client that offload is gone and the call must be awaited natively.)
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import BaseModel

from cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.ollama.adapter import (
    OllamaAPIAdapter,
)

_MODULE = (
    "cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.ollama.adapter"
)


class _Resp(BaseModel):
    value: str


@asynccontextmanager
async def _null_rate_limiter():
    yield


@pytest.mark.parametrize(
    ("configured_model", "expected_model"),
    [
        ("llama3.1:8b", "llama3.1:8b"),
        ("ollama/llama3.1:8b", "llama3.1:8b"),
    ],
)
def test_adapter_uses_bare_ollama_model_name(configured_model, expected_model):
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model=configured_model,
        name="ollama",
        max_completion_tokens=128,
    )

    assert adapter.model == expected_model


@pytest.mark.asyncio
async def test_acreate_structured_output_awaits_async_client():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
    )

    sentinel = _Resp(value="ok")
    # Structured output goes through the instructor-wrapped async ``aclient`` and
    # is awaited natively, so the mock must be awaitable.
    adapter.aclient = Mock()
    adapter.aclient.chat.completions.create = AsyncMock(return_value=sentinel)

    with (
        patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter),
        patch(f"{_MODULE}.asyncio.to_thread", wraps=asyncio.to_thread) as to_thread_spy,
    ):
        result = await adapter.acreate_structured_output("hello", "system prompt", _Resp)

    # The async client is awaited directly...
    adapter.aclient.chat.completions.create.assert_awaited_once()
    # ...not offloaded to a worker thread, and its result is returned unchanged.
    assert not to_thread_spy.called, "structured call must be awaited natively, not offloaded"
    assert result is sentinel


@pytest.mark.asyncio
async def test_acreate_structured_output_injects_ollama_num_ctx():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        ollama_num_ctx=4096,
    )

    sentinel = _Resp(value="ok")
    adapter.aclient = Mock()
    adapter.aclient.chat.completions.create = AsyncMock(return_value=sentinel)

    with patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter):
        result = await adapter.acreate_structured_output("hello", "system prompt", _Resp)

    adapter.aclient.chat.completions.create.assert_awaited_once()
    _, kwargs = adapter.aclient.chat.completions.create.call_args
    assert "extra_body" in kwargs
    assert kwargs["extra_body"] == {"num_ctx": 4096}
    assert result is sentinel


@pytest.mark.asyncio
async def test_acreate_structured_output_str_response_injects_ollama_num_ctx():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        ollama_num_ctx=4096,
    )

    sentinel = Mock()
    sentinel.choices = [Mock()]
    sentinel.choices[0].message = Mock()
    sentinel.choices[0].message.content = "plain string response"
    adapter.client = Mock()
    adapter.client.chat.completions.create = AsyncMock(return_value=sentinel)

    with patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter):
        result = await adapter.acreate_structured_output("hello", "system prompt", str)

    adapter.client.chat.completions.create.assert_awaited_once()
    _, kwargs = adapter.client.chat.completions.create.call_args
    assert "extra_body" in kwargs
    assert kwargs["extra_body"] == {"num_ctx": 4096}
    assert result == "plain string response"


class _DummyFile:
    def read(self):
        return b"fake-data"


@asynccontextmanager
async def _mock_open_data_file(*args, **kwargs):
    yield _DummyFile()


@pytest.mark.asyncio
async def test_create_transcript_awaits_async_client():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        transcription_model="custom-whisper",
    )

    sentinel_transcript = Mock()
    sentinel_transcript.text = "transcribed audio text"
    adapter.client = Mock()
    adapter.client.audio = Mock()
    adapter.client.audio.transcriptions = Mock()
    adapter.client.audio.transcriptions.create = AsyncMock(return_value=sentinel_transcript)

    with patch(f"{_MODULE}.open_data_file", _mock_open_data_file):
        result = await adapter.create_transcript("audio.mp3")

    adapter.client.audio.transcriptions.create.assert_awaited_once()
    _, kwargs = adapter.client.audio.transcriptions.create.call_args
    assert kwargs["model"] == "custom-whisper"
    assert kwargs["language"] == "en"
    assert result.text == "transcribed audio text"


@pytest.mark.asyncio
async def test_transcribe_image_routes_to_dedicated_vision_when_configured():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        vision_model="custom-vision-model",
        vision_endpoint="https://vision.example.com",
        vision_api_key="secret-vision-key",
    )

    assert adapter.has_dedicated_vision is True

    fake_response = Mock()
    fake_response.choices = [Mock()]
    fake_response.choices[0].message = Mock()
    fake_response.choices[0].message.content = "image description via litellm"

    mock_acompletion = AsyncMock(return_value=fake_response)
    adapter.client = Mock()
    adapter.client.chat = Mock()
    adapter.client.chat.completions = Mock()
    adapter.client.chat.completions.create = AsyncMock()

    with (
        patch(f"{_MODULE}.open_data_file", _mock_open_data_file),
        patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter),
        patch(f"{_MODULE}.litellm.acompletion", mock_acompletion),
    ):
        result = await adapter.transcribe_image("test.jpg")

    mock_acompletion.assert_awaited_once()
    _, kwargs = mock_acompletion.call_args
    assert kwargs["model"] == "custom-vision-model"
    assert kwargs["api_base"] == "https://vision.example.com"
    assert kwargs["api_key"] == "secret-vision-key"
    assert result == "image description via litellm"
    adapter.client.chat.completions.create.assert_not_called()


@pytest.mark.asyncio
async def test_transcribe_image_uses_standard_image_transcribe_model_by_default():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        image_transcribe_model="ollama/llava:7b",
    )

    assert adapter.has_dedicated_vision is False
    assert adapter.image_transcribe_model == "llava:7b"

    fake_response = Mock()
    fake_response.choices = [Mock()]
    fake_response.choices[0].message = Mock()
    fake_response.choices[0].message.content = "image description via standard client"

    adapter.client = Mock()
    adapter.client.chat = Mock()
    adapter.client.chat.completions = Mock()
    adapter.client.chat.completions.create = AsyncMock(return_value=fake_response)

    mock_acompletion = AsyncMock()

    with (
        patch(f"{_MODULE}.open_data_file", _mock_open_data_file),
        patch(f"{_MODULE}.litellm.acompletion", mock_acompletion),
    ):
        result = await adapter.transcribe_image("test.jpg")

    adapter.client.chat.completions.create.assert_awaited_once()
    _, kwargs = adapter.client.chat.completions.create.call_args
    assert kwargs["model"] == "llava:7b"
    assert result == "image description via standard client"
    mock_acompletion.assert_not_called()


@pytest.mark.asyncio
async def test_acreate_structured_output_forwards_max_completion_tokens_without_duplicate_kwarg():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        llm_args={"max_completion_tokens": 256},
    )

    captured_structured = {}
    captured_plain = {}
    sentinel = _Resp(value="ok")

    async def strict_structured_create(*, model, messages, max_completion_tokens=None, **rest):
        captured_structured["max_completion_tokens"] = max_completion_tokens
        captured_structured.update(rest)
        return sentinel

    async def strict_plain_create(*, model, messages, max_completion_tokens=None, **rest):
        captured_plain["max_completion_tokens"] = max_completion_tokens
        msg = Mock()
        msg.content = "plain text"
        resp = Mock()
        resp.choices = [Mock(message=msg)]
        return resp

    adapter.aclient = Mock()
    adapter.aclient.chat.completions.create = strict_structured_create
    adapter.client = Mock()
    adapter.client.chat.completions.create = strict_plain_create

    with patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter):
        structured_res = await adapter.acreate_structured_output(
            "hello", "system prompt", _Resp, max_completion_tokens=512
        )
        plain_res = await adapter.acreate_structured_output(
            "hello", "system prompt", str, max_completion_tokens=512
        )

    assert structured_res is sentinel
    assert captured_structured["max_completion_tokens"] == 512
    assert plain_res == "plain text"
    assert captured_plain["max_completion_tokens"] == 512


@pytest.mark.asyncio
async def test_acreate_structured_output_str_coerces_none_content_to_empty_string():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
    )

    sentinel = Mock()
    sentinel.choices = [Mock()]
    sentinel.choices[0].message = Mock()
    sentinel.choices[0].message.content = None
    adapter.client = Mock()
    adapter.client.chat.completions.create = AsyncMock(return_value=sentinel)

    with patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter):
        result = await adapter.acreate_structured_output("hello", "system prompt", str)

    assert result == ""


@pytest.mark.asyncio
async def test_transcribe_image_guards_colliding_kwargs():
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama",
        model="llama3",
        name="ollama",
        max_completion_tokens=128,
        vision_model="custom-vision-model",
        vision_endpoint="https://vision.example.com",
        vision_api_key="secret-vision-key",
    )

    fake_response = Mock()
    fake_response.choices = [Mock()]
    fake_response.choices[0].message = Mock()
    fake_response.choices[0].message.content = "guarded vision output"
    mock_acompletion = AsyncMock(return_value=fake_response)

    with (
        patch(f"{_MODULE}.open_data_file", _mock_open_data_file),
        patch(f"{_MODULE}.llm_rate_limiter_context_manager", _null_rate_limiter),
        patch(f"{_MODULE}.litellm.acompletion", mock_acompletion),
    ):
        result = await adapter.transcribe_image(
            "test.jpg",
            max_completion_tokens=512,
            drop_params=False,
        )

    assert result == "guarded vision output"
    _, kwargs = mock_acompletion.call_args
    assert kwargs["max_completion_tokens"] == 512
    assert kwargs["drop_params"] is False
