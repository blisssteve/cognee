"""transcribe_image builds the correct multimodal request (prompt, image, token cap).

Only litellm.acompletion (the network boundary) is mocked, so the adapter's real request
construction — base64 encoding, MIME detection, message assembly, prompt/cap wiring — is exercised.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.generic_llm_api.adapter import (
    GenericAPIAdapter,
)
from cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.ollama.adapter import (
    OllamaAPIAdapter,
)

IMAGE = Path(__file__).parents[3] / "test_data" / "revenue_table.png"


def _adapter() -> GenericAPIAdapter:
    return GenericAPIAdapter(
        api_key="test-key",
        model="openai/gpt-5-mini",
        max_completion_tokens=1024,
        name="test",
    )


def _fake_response():
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])


def _content_part(kwargs, part_type):
    parts = kwargs["messages"][0]["content"]
    return next(part for part in parts if part["type"] == part_type)


@pytest.mark.asyncio
async def test_transcribe_image_builds_request_with_prompt_and_cap():
    """Caller-supplied prompt, cap, and reasoning effort land in the litellm request."""
    fake = AsyncMock(return_value=_fake_response())

    with patch("litellm.acompletion", fake):
        await _adapter().transcribe_image(
            str(IMAGE),
            prompt="EXTRACT ENTITIES",
            max_completion_tokens=777,
            reasoning_effort="low",
        )

    kwargs = fake.call_args.kwargs
    assert _content_part(kwargs, "text")["text"] == "EXTRACT ENTITIES"
    assert kwargs["max_completion_tokens"] == 777
    assert kwargs["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_transcribe_image_defaults_are_backwards_compatible():
    """With no prompt/cap the request keeps the legacy caption prompt and 300-token cap."""
    fake = AsyncMock(return_value=_fake_response())

    with patch("litellm.acompletion", fake):
        await _adapter().transcribe_image(str(IMAGE))

    kwargs = fake.call_args.kwargs
    assert _content_part(kwargs, "text")["text"] == "What's in this image?"
    assert kwargs["max_completion_tokens"] == 300


@pytest.mark.asyncio
async def test_transcribe_image_uses_separate_vision_route():
    """Image requests use the dedicated vision model, endpoint, and API key."""
    fake = AsyncMock(return_value=_fake_response())
    adapter = GenericAPIAdapter(
        api_key="text-key",
        model="openai/text-model",
        max_completion_tokens=1024,
        name="test",
        endpoint="https://text.example.test/v1",
        vision_model="openai/vision-model",
        vision_endpoint="https://vision.example.test/v1",
        vision_api_key="vision-key",
    )

    with patch("litellm.acompletion", fake):
        await adapter.transcribe_image(str(IMAGE))

    kwargs = fake.call_args.kwargs
    assert kwargs["model"] == "openai/vision-model"
    assert kwargs["api_base"] == "https://vision.example.test/v1"
    assert kwargs["api_key"] == "vision-key"
    assert kwargs["max_retries"] == GenericAPIAdapter.MAX_RETRIES


@pytest.mark.asyncio
async def test_transcribe_image_falls_back_to_image_transcribe_model_before_chat_model():
    """Without vision_model, transcribe_image uses image_transcribe_model before model."""
    fake = AsyncMock(return_value=_fake_response())
    adapter = GenericAPIAdapter(
        api_key="text-key",
        model="openai/chat-model",
        image_transcribe_model="openai/image-transcribe-model",
        max_completion_tokens=1024,
        name="test",
    )

    with patch("litellm.acompletion", fake):
        await adapter.transcribe_image(str(IMAGE))

    kwargs = fake.call_args.kwargs
    assert kwargs["model"] == "openai/image-transcribe-model"
    assert kwargs["max_retries"] == GenericAPIAdapter.MAX_RETRIES


@pytest.mark.asyncio
async def test_transcribe_image_rejects_unknown_mime_type(tmp_path):
    """Non-image / unknown extensions raise ValueError instead of guessing JPEG."""
    bad_file = tmp_path / "payload.unknownext"
    bad_file.write_bytes(b"not-an-image")

    with pytest.raises(ValueError, match="Could not determine MIME type"):
        await _adapter().transcribe_image(str(bad_file))


@pytest.mark.asyncio
async def test_ollama_transcribe_image_uses_separate_vision_route():
    """Ollama text inference can still route image work to an external vision API."""
    fake = AsyncMock(return_value=_fake_response())
    adapter = OllamaAPIAdapter(
        endpoint="http://localhost:11434/v1",
        api_key="ollama-key",
        model="ollama/text-model",
        max_completion_tokens=1024,
        name="ollama",
        vision_model="openai/vision-model",
        vision_endpoint="https://vision.example.test/v1",
        vision_api_key="vision-key",
    )

    with patch("litellm.acompletion", fake):
        result = await adapter.transcribe_image(
            str(IMAGE),
            prompt="EXTRACT ENTITIES",
            max_completion_tokens=777,
            reasoning_effort="low",
        )

    kwargs = fake.call_args.kwargs
    assert result == "ok"
    assert kwargs["model"] == "openai/vision-model"
    assert kwargs["api_base"] == "https://vision.example.test/v1"
    assert kwargs["api_key"] == "vision-key"
    assert _content_part(kwargs, "text")["text"] == "EXTRACT ENTITIES"
    assert kwargs["max_completion_tokens"] == 777
    assert kwargs["reasoning_effort"] == "low"
