import hashlib

from cognee.modules.users.api_key import hash_api_key as hash_module


def test_prepare_api_key_candidates_accepts_pbkdf2_and_legacy_sha256(monkeypatch):
    monkeypatch.setattr(hash_module, "HASH_API_KEY", True)
    raw_key = "existing-key"

    candidates = hash_module.prepare_api_key_candidates(raw_key)

    assert candidates[0] == hash_module.prepare_api_key(raw_key)
    assert candidates[0].startswith("pbkdf2_sha256$")
    assert candidates[1] == hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def test_prepare_api_key_candidates_returns_raw_key_when_hashing_is_disabled(monkeypatch):
    monkeypatch.setattr(hash_module, "HASH_API_KEY", False)

    assert hash_module.prepare_api_key_candidates("raw-key") == ("raw-key",)
