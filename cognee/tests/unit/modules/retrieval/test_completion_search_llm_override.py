import logging

from cognee.modules.retrieval.utils.completion import _get_search_llm_override


def test_search_llm_override_forces_non_streaming(monkeypatch):
    monkeypatch.setenv("SEARCH_LLM_MODEL", "mid")
    monkeypatch.setenv("SEARCH_LLM_ENDPOINT", "http://router.example/v1")
    monkeypatch.setenv("SEARCH_LLM_API_KEY", "secret")
    monkeypatch.delenv("SEARCH_LLM_ARGS", raising=False)

    override = _get_search_llm_override()

    assert override == {
        "model": "mid",
        "endpoint": "http://router.example/v1",
        "api_key": "secret",
        "options": {
            "model": "mid",
            "base_url": "http://router.example/v1",
            "api_key": "secret",
            "stream": False,
        },
    }


def test_search_llm_override_merges_json_args(monkeypatch):
    monkeypatch.setenv("SEARCH_LLM_MODEL", "mid")
    monkeypatch.setenv("SEARCH_LLM_ENDPOINT", "http://router.example/v1")
    monkeypatch.setenv("SEARCH_LLM_API_KEY", "secret")
    monkeypatch.setenv(
        "SEARCH_LLM_ARGS",
        '{"response_format":{"type":"json_object"},"temperature":0}',
    )

    override = _get_search_llm_override()

    assert override["options"]["stream"] is False
    assert override["options"]["temperature"] == 0
    assert override["options"]["response_format"] == {"type": "json_object"}


def test_search_llm_override_ignores_invalid_json_args(monkeypatch, caplog):
    monkeypatch.setenv("SEARCH_LLM_MODEL", "mid")
    monkeypatch.setenv("SEARCH_LLM_ENDPOINT", "http://router.example/v1")
    monkeypatch.setenv("SEARCH_LLM_API_KEY", "secret")
    monkeypatch.setenv("SEARCH_LLM_ARGS", "not-json")

    with caplog.at_level(logging.WARNING):
        override = _get_search_llm_override()

    assert override["options"]["stream"] is False
    assert "Ignoring invalid SEARCH_LLM_ARGS JSON" in caplog.text
    assert "secret" not in caplog.text
