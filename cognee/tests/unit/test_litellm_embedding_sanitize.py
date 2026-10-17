from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine import (
    LiteLLMEmbeddingEngine,
)


@pytest.mark.asyncio
async def test_embed_text_filters_invalid_inputs(monkeypatch):
    # Use monkeypatch so env is restored automatically
    monkeypatch.setenv("MOCK_EMBEDDING", "false")

    engine = LiteLLMEmbeddingEngine(dimensions=4)

    # Stub litellm call to return distinct vectors for each valid input
    UNIQUE_A = [1.0, 1.0, 1.0, 1.0]
    UNIQUE_B = [2.0, 2.0, 2.0, 2.0]
    UNIQUE_C = [2.0, 2.0, 2.0, 2.0]

    class _Resp:
        def __init__(self, data):
            self.data = data

    async def fake_aembedding(**kwargs):
        # Empty and whitespace-only inputs are filtered before the provider call.
        assert kwargs["input"] == ["(", "valid", "ok!"]
        return _Resp(
            [
                {"embedding": UNIQUE_A},
                {"embedding": UNIQUE_B},
                {"embedding": UNIQUE_C},
            ]
        )

    # Patch the litellm call used in the engine module
    import cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine as mod

    monkeypatch.setattr(mod.litellm, "aembedding", fake_aembedding)

    inputs = ["", "(", "valid", "   ", "ok!"]
    result = await engine.embed_text(inputs)

    # Output length must match input length
    assert len(result) == len(inputs)

    # Empty entries should be zero vectors.
    assert result[0] == [0.0] * 4
    assert result[3] == [0.0] * 4

    # Provider vectors must map back to the original non-empty positions.
    assert result[1] == UNIQUE_A
    assert result[2] == UNIQUE_B
    assert result[4] == UNIQUE_C


@pytest.mark.asyncio
async def test_embed_text_enforces_configured_batch_size(monkeypatch):
    monkeypatch.setenv("MOCK_EMBEDDING", "false")
    engine = LiteLLMEmbeddingEngine(dimensions=3, batch_size=2)

    calls = []

    class _Resp:
        def __init__(self, data):
            self.data = data

    async def fake_aembedding(**kwargs):
        inputs = list(kwargs["input"])
        calls.append(inputs)
        assert len(inputs) <= 2
        return _Resp([{"embedding": [float(len(value))] * 3} for value in inputs])

    import cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine as mod

    monkeypatch.setattr(mod.litellm, "aembedding", fake_aembedding)

    inputs = ["a", "bb", "ccc", "dddd", "eeeee"]
    result = await engine.embed_text(inputs)

    assert [len(call) for call in calls] == [2, 2, 1]
    assert result == [[1.0] * 3, [2.0] * 3, [3.0] * 3, [4.0] * 3, [5.0] * 3]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model", "endpoint", "expected_encoding_format", "expected_dimensions"),
    [
        # Documented OpenRouter config (issue #3660): "openrouter/" model prefix.
        (
            "custom",
            "openrouter/openai/text-embedding-3-small",
            "https://example.invalid/v1",
            "float",
            True,
        ),
        # Explicit provider name.
        (
            "openrouter",
            "text-embedding-3-small",
            "https://example.invalid/v1",
            "float",
            True,
        ),
        # Prefix detection is case-insensitive.
        (
            "custom",
            "OpenRouter/openai/text-embedding-3-small",
            "https://example.invalid/v1",
            "float",
            True,
        ),
        # Custom endpoint aimed at openrouter.ai with an unprefixed model: litellm
        # drives this through its OpenAI handler (the branch that injected the null),
        # so the guard must still fire based on the endpoint host.
        (
            "custom",
            "openai/text-embedding-3-small",
            "https://openrouter.ai/api/v1",
            "float",
            True,
        ),
        # Non-OpenRouter custom endpoints must omit both provider-specific kwargs.
        (
            "gemini",
            "gemini/text-embedding-004",
            "https://example.invalid/v1",
            None,
            False,
        ),
    ],
)
async def test_embed_text_sets_encoding_format_only_for_openrouter(
    monkeypatch, provider, model, endpoint, expected_encoding_format, expected_dimensions
):
    monkeypatch.setenv("MOCK_EMBEDDING", "false")

    with patch.object(LiteLLMEmbeddingEngine, "get_tokenizer", return_value=Mock()):
        engine = LiteLLMEmbeddingEngine(
            provider=provider,
            model=model,
            dimensions=2,
            api_key="test-key",
            endpoint=endpoint,
        )

    response = SimpleNamespace(data=[{"embedding": [0.1, 0.2]}])
    mock_aembedding = AsyncMock(return_value=response)

    import cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine as mod

    monkeypatch.setattr(mod.litellm, "aembedding", mock_aembedding)

    result = await engine.embed_text(["hello"])

    expected_kwargs = {
        "model": model,
        "input": ["hello"],
        "api_key": "test-key",
        "api_base": endpoint,
        "api_version": None,
    }
    if expected_encoding_format is not None:
        expected_kwargs["encoding_format"] = expected_encoding_format
    if expected_dimensions:
        expected_kwargs["dimensions"] = 2

    mock_aembedding.assert_awaited_once_with(**expected_kwargs)
    assert result == [[0.1, 0.2]]
