import importlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognee.api.v1.remember.routers.get_remember_router import get_remember_router
from cognee.modules.users.methods import get_authenticated_user

pytestmark = pytest.mark.usefixtures("stub_dataset_context")

MOCK_USER = SimpleNamespace(id=uuid4(), email="test@example.com", is_active=True, tenant_id=uuid4())


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(get_remember_router(), prefix="/remember")

    async def override_user():
        return MOCK_USER

    app.dependency_overrides[get_authenticated_user] = override_user
    return TestClient(app)


def test_remember_entry_forwards_dataset_id_to_remember(client, monkeypatch):
    remember_pkg = importlib.import_module("cognee.api.v1.remember")

    dataset_id = uuid4()
    calls = []

    class FakeRememberResult:
        def to_dict(self):
            return {
                "status": "session_stored",
                "dataset_name": "main_dataset",
                "dataset_id": str(dataset_id),
                "session_ids": ["session-1"],
            }

    async def fake_remember(entry, **kwargs):
        calls.append({"entry": entry, **kwargs})
        return FakeRememberResult()

    monkeypatch.setattr(remember_pkg, "remember", fake_remember)

    response = client.post(
        "/remember/entry",
        json={
            "entry": {
                "type": "qa",
                "question": "Q",
                "context": "C",
                "answer": "A",
            },
            "dataset_id": str(dataset_id),
            "dataset_name": "duplicate-name-should-not-win",
            "session_id": "session-1",
        },
    )

    assert response.status_code == 200
    assert calls[0]["dataset_id"] == dataset_id
    assert calls[0]["dataset_name"] == "duplicate-name-should-not-win"
    assert calls[0]["session_id"] == "session-1"
    assert calls[0]["user"] is MOCK_USER


def test_remember_entry_ignores_camel_case_dataset_id(client, monkeypatch):
    remember_pkg = importlib.import_module("cognee.api.v1.remember")

    dataset_id = uuid4()
    calls = []

    class FakeRememberResult:
        def to_dict(self):
            return {"status": "session_stored", "dataset_id": None}

    async def fake_remember(entry, **kwargs):
        calls.append(kwargs)
        return FakeRememberResult()

    monkeypatch.setattr(remember_pkg, "remember", fake_remember)

    response = client.post(
        "/remember/entry",
        json={
            "entry": {"type": "qa", "question": "Q", "context": "C", "answer": "A"},
            "datasetId": str(dataset_id),
            "session_id": "session-1",
        },
    )

    assert response.status_code == 200
    assert calls[0]["dataset_id"] is None


@pytest.mark.asyncio
async def test_dispatch_session_entry_uses_dataset_id_for_session_record(monkeypatch):
    remember_mod = importlib.import_module("cognee.api.v1.remember.remember")
    session_manager_mod = importlib.import_module(
        "cognee.infrastructure.session.get_session_manager"
    )
    get_dataset_mod = importlib.import_module("cognee.modules.data.methods")
    get_dataset_by_name_mod = importlib.import_module(
        "cognee.modules.data.methods.get_authorized_dataset_by_name"
    )
    setup_mod = importlib.import_module("cognee.modules.engine.operations.setup")
    metrics_mod = importlib.import_module("cognee.modules.session_lifecycle.metrics")
    from cognee.memory import QAEntry

    dataset_id = uuid4()
    user = SimpleNamespace(id=uuid4())
    captured = {}

    async def fake_setup():
        return None

    async def fake_get_authorized_dataset(received_user, received_dataset_id, permission):
        captured["authorized"] = (received_user, received_dataset_id, permission)
        return SimpleNamespace(id=received_dataset_id, name="canonical")

    async def fail_get_by_name(*args, **kwargs):  # pragma: no cover - should not be called
        raise AssertionError("dataset-name lookup should not run when dataset_id is provided")

    async def fake_ensure_and_touch_session(**kwargs):
        captured["session"] = kwargs

    async def fake_get_session_row(**kwargs):
        # Upstream re-reads the row after the atomic upsert to catch a
        # concurrent first-binding race; report the row as bound to the
        # dataset this entry targets.
        return SimpleNamespace(dataset_id=kwargs.get("dataset_id") or dataset_id)

    class FakeSessionManager:
        is_available = True

        async def add_qa(self, **kwargs):
            captured["qa"] = kwargs
            return "qa-1"

    monkeypatch.setattr(setup_mod, "setup", fake_setup)
    monkeypatch.setattr(get_dataset_mod, "get_authorized_dataset", fake_get_authorized_dataset)
    monkeypatch.setattr(get_dataset_by_name_mod, "get_authorized_dataset_by_name", fail_get_by_name)
    monkeypatch.setattr(metrics_mod, "ensure_and_touch_session", fake_ensure_and_touch_session)
    monkeypatch.setattr(metrics_mod, "get_session_row", fake_get_session_row)
    monkeypatch.setattr(session_manager_mod, "get_session_manager", lambda: FakeSessionManager())

    result = await remember_mod._dispatch_session_entry(
        QAEntry(type="qa", question="Q", context="C", answer="A"),
        dataset_name="main_dataset",
        dataset_id=dataset_id,
        session_id="session-1",
        user=user,
    )

    assert result.status == "session_stored"
    assert result.dataset_id == str(dataset_id)
    assert captured["authorized"] == (user, dataset_id, "write")
    assert captured["session"]["dataset_id"] == dataset_id
    assert captured["qa"]["session_id"] == "session-1"
