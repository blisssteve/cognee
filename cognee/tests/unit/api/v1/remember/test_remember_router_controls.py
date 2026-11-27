import importlib
import inspect
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic_core import PydanticUndefined


@pytest.mark.asyncio
async def test_remember_router_forwards_self_improvement_without_plural_session_ids(monkeypatch):
    """The HTTP form contract preserves public remember controls without legacy session_ids."""
    router_module = importlib.import_module("cognee.api.v1.remember.routers.get_remember_router")
    remember_package = importlib.import_module("cognee.api.v1.remember")
    captured = {}

    async def fake_remember(data, dataset_name=None, **kwargs):
        captured["data"] = data
        captured["dataset_name"] = dataset_name
        captured.update(kwargs)
        return SimpleNamespace(status="completed", to_dict=lambda: {"status": "completed"})

    monkeypatch.setattr(router_module, "send_telemetry", lambda *args, **kwargs: None)
    monkeypatch.setattr(remember_package, "remember", fake_remember)

    router = router_module.get_remember_router()
    endpoint = next(
        route.endpoint
        for route in router.routes
        if route.name == "remember" and "POST" in route.methods
    )
    signature = inspect.signature(endpoint)
    assert "session_ids" not in signature.parameters

    call_kwargs = {}
    for name, parameter in signature.parameters.items():
        default = parameter.default
        if hasattr(default, "default"):
            default = default.default
        call_kwargs[name] = None if default is PydanticUndefined else default

    call_kwargs.update(
        data=None,
        raw_data=["remote data"],
        datasetName="main_dataset",
        user=SimpleNamespace(id="user-1"),
        session_id="current-session",
        self_improvement=False,
        run_in_background=True,
    )

    result = await endpoint(**call_kwargs)

    assert result == {"status": "completed"}
    assert captured["dataset_name"] == "main_dataset"
    assert captured["session_id"] == "current-session"
    assert "session_ids" not in captured
    assert captured["self_improvement"] is False
    assert captured["run_in_background"] is True


@pytest.mark.asyncio
async def test_remember_route_parses_session_id_and_explicit_false(monkeypatch):
    """Exercise FastAPI's real multipart parser and verify retired session_ids is ignored."""
    router_module = importlib.import_module("cognee.api.v1.remember.routers.get_remember_router")
    remember_package = importlib.import_module("cognee.api.v1.remember")
    captured = {}

    async def fake_remember(data, dataset_name=None, **kwargs):
        captured["dataset_name"] = dataset_name
        captured.update(kwargs)
        return SimpleNamespace(status="completed", to_dict=lambda: {"status": "completed"})

    monkeypatch.setattr(router_module, "send_telemetry", lambda *args, **kwargs: None)
    monkeypatch.setattr(remember_package, "remember", fake_remember)
    app = FastAPI()
    app.include_router(router_module.get_remember_router(), prefix="/api/v1/remember")
    app.dependency_overrides[router_module.get_authenticated_user] = lambda: SimpleNamespace(
        id="user-1"
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/remember",
            data={
                "datasetName": "main_dataset",
                "session_id": "current-session",
                "session_ids": ["session-a", "session-b"],
                "self_improvement": "false",
                "run_in_background": "true",
            },
            files={"data": ("data.txt", b"remote data", "text/plain")},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "completed"}
    assert captured["dataset_name"] == "main_dataset"
    assert captured["session_id"] == "current-session"
    assert "session_ids" not in captured
    assert captured["self_improvement"] is False
    assert captured["run_in_background"] is True
