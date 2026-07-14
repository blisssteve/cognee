"""CloudClient parity tests for the native SDK remote path (Hermes hybrid Task 5).

The Hermes plugin ships its own httpx client that already forwards
``datasetId``, ``node_set``, ``ontology_key`` (incl. keys nested in
``config``), explicit ``run_in_background``, JWT-vs-opaque auth, etc. The
core ``CloudClient`` — what ``cognee.serve(url=...)`` activates via
``get_remote_client()`` — must reach the same contract so the native SDK
remote path preserves Steve's routing.

These tests pin that parity. They drive the HTTP payloads the client builds,
not the server, by injecting a fake ``aiohttp.ClientSession``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

from cognee.api.v1.serve.cloud_client import CloudClient


# ----- Minimal aiohttp.ClientSession stand-ins -----


class _FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return {"status": "completed"}

    async def text(self):
        return ""


class _FakeFormSession:
    """Captures the multipart ``data=`` (aiohttp.FormData) of a POST."""

    def __init__(self):
        self.last_form = None
        self.closed = False

    def post(self, _url, data=None, **kwargs):
        self.last_form = data
        return _FakeResponse()

    async def close(self):
        self.closed = True


class _FakeJsonSession:
    """Captures the ``json=`` body of a POST."""

    def __init__(self):
        self.last_json: Any = None
        self.closed = False

    def post(self, _url, json=None, **kwargs):
        self.last_json = json
        return _FakeResponse()

    async def close(self):
        self.closed = True


def _form_fields(form):
    """Return list of (name, value_str) for every part of an aiohttp.FormData.

    Repeated ``add_field`` calls with the same name produce multiple entries,
    which is exactly how the server reads list-valued Form fields.
    """
    out = []
    for type_options, _headers, value in form._fields:
        name = type_options.get("name")
        if hasattr(value, "read"):
            body = value.read()
            body = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
        elif isinstance(value, (bytes, bytearray)):
            body = bytes(value).decode("utf-8")
        else:
            body = str(value)
        out.append((name, body))
    return out


def _field_values(form, name):
    return [v for n, v in _form_fields(form) if n == name]


def _run(coro):
    return asyncio.run(coro)


# ===== Auth header parity: JWT vs opaque vs empty =====


def test_auth_jwt_like_token_uses_bearer():
    # A signed JWT: header.payload.signature — three dot-separated segments.
    jwt = "eyJhbGci.eyJzdWIi.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    client = CloudClient(service_url="https://example.test", api_key=jwt)
    assert client._auth_headers() == {"Authorization": f"Bearer {jwt}"}


def test_auth_opaque_key_uses_x_api_key():
    client = CloudClient(service_url="https://example.test", api_key="ck_live_abc123xyz")
    assert client._auth_headers() == {"X-Api-Key": "ck_live_abc123xyz"}


def test_auth_empty_key_sends_no_auth_header():
    client = CloudClient(service_url="https://example.test", api_key="")
    assert client._auth_headers() == {}


def test_auth_none_key_sends_no_auth_header():
    # CloudClient.__init__ types api_key as str, but push()/serve() fall back
    # to env vars that may yield None — must not raise.
    client = CloudClient(service_url="https://example.test", api_key=None)  # type: ignore[arg-type]
    assert client._auth_headers() == {}


def test_session_is_built_with_resolved_auth_headers():
    # The cached session must carry the resolved auth header (Bearer for JWT),
    # proving _get_session wires _auth_headers() into every request.
    jwt = "aa.bb.cc"
    client = CloudClient(service_url="https://example.test", api_key=jwt)

    async def run():
        session = await client._get_session()
        try:
            assert session._default_headers.get("Authorization") == f"Bearer {jwt}"
        finally:
            await session.close()

    _run(run())


# ===== remember(): dataset_id preference =====


def test_remember_prefers_dataset_id_over_name():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()
    dataset_id = uuid4()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="main_dataset",
                dataset_id=dataset_id,
            )

    _run(run())

    names = [n for n, _v in _form_fields(fake.last_form) if n in ("datasetId", "datasetName")]
    assert names == ["datasetId"], names
    assert _field_values(fake.last_form, "datasetId") == [str(dataset_id)]


def test_remember_falls_back_to_dataset_name_without_id():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember("hello", dataset_name="my_project")

    _run(run())

    assert _field_values(fake.last_form, "datasetName") == ["my_project"]
    assert _field_values(fake.last_form, "datasetId") == []


def test_remember_entry_forwards_typed_payload_and_uuid():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()
    dataset_id = uuid4()

    class FakeEntry:
        def model_dump(self, mode="python"):
            assert mode == "json"
            return {"type": "qa", "question": "q", "answer": "a"}

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember_entry(
                FakeEntry(),
                dataset_name="main_dataset",
                dataset_id=dataset_id,
                session_id="session-1",
            )

    _run(run())
    assert fake.last_json == {
        "entry": {"type": "qa", "question": "q", "answer": "a"},
        "dataset_name": "main_dataset",
        "dataset_id": str(dataset_id),
        "session_id": "session-1",
        "skill_improvement": None,
    }


# ===== remember(): repeated node_set + ontology_key fields =====


def test_remember_repeats_node_set_fields():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="ds",
                node_set=["user_context", "project_docs"],
            )

    _run(run())

    assert _field_values(fake.last_form, "node_set") == ["user_context", "project_docs"]


def test_remember_repeats_ontology_key_fields():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="ds",
                ontology_key=["ont-a1b2", "ont-c3d4"],
            )

    _run(run())

    assert _field_values(fake.last_form, "ontology_key") == ["ont-a1b2", "ont-c3d4"]


def test_remember_ontology_keys_pulled_from_config():
    # The plugin registers ontologies via the API and passes the resulting
    # keys through config["ontology_config"]["ontology_keys"] when the caller
    # didn't pass ontology_key directly.
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="ds",
                config={"ontology_config": {"ontology_keys": ["ont-from-config"]}},
            )

    _run(run())

    assert _field_values(fake.last_form, "ontology_key") == ["ont-from-config"]


def test_remember_explicit_ontology_key_beats_config():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="ds",
                ontology_key=["explicit-key"],
                config={"ontology_config": {"ontology_keys": ["config-key"]}},
            )

    _run(run())

    assert _field_values(fake.last_form, "ontology_key") == ["explicit-key"]


# ===== remember(): graph_model JSON =====


def test_remember_forwards_graph_model_as_json_string():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()
    schema = {"title": "CompanyGraph", "type": "object", "properties": {"name": {"type": "string"}}}

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember("hello", dataset_name="ds", graph_model=schema)

    _run(run())

    import json

    raw = _field_values(fake.last_form, "graph_model")
    assert len(raw) == 1
    assert json.loads(raw[0]) == schema  # round-trips to the same dict


# ===== remember(): explicit boolean background =====


def test_remember_explicit_background_true_sent_as_true():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember("hello", dataset_name="ds", run_in_background=True)

    _run(run())

    assert _field_values(fake.last_form, "run_in_background") == ["true"]


def test_remember_explicit_background_false_sent_explicitly():
    # False must be forwarded (not omitted), so the server uses the caller's
    # explicit choice rather than its own default.
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember("hello", dataset_name="ds", run_in_background=False)

    _run(run())

    assert _field_values(fake.last_form, "run_in_background") == ["false"]


def test_remember_forwards_self_improvement_and_plural_session_ids_as_form_fields():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeFormSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.remember(
                "hello",
                dataset_name="ds",
                self_improvement=False,
                session_ids=["session-a", "session-b"],
            )

    _run(run())

    assert _field_values(fake.last_form, "self_improvement") == ["false"]
    assert _field_values(fake.last_form, "session_ids") == ["session-a", "session-b"]


# ===== improve(): UUID / UUID-string dataset identity =====


def test_improve_uuid_dataset_forwarded_as_dataset_id():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()
    dataset_id = uuid4()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve(dataset_id)

    _run(run())

    assert fake.last_json["dataset_id"] == str(dataset_id)
    assert "dataset_name" not in fake.last_json


def test_improve_uuid_string_forwarded_as_dataset_id():
    # A UUID passed as a string (the common case from the SDK / env vars) must
    # be treated as an id, not a name.
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()
    dataset_id = uuid4()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve(str(dataset_id))

    _run(run())

    assert fake.last_json["dataset_id"] == str(dataset_id)
    assert "dataset_name" not in fake.last_json


def test_improve_plain_name_forwarded_as_dataset_name():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve("main_dataset")

    _run(run())

    assert fake.last_json["dataset_name"] == "main_dataset"
    assert "dataset_id" not in fake.last_json


# ===== improve(): session_ids / node_name / background =====


def test_improve_forwards_session_ids():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve("ds", session_ids=["sess-1", "sess-2"])

    _run(run())

    assert fake.last_json["session_ids"] == ["sess-1", "sess-2"]


def test_improve_forwards_node_name():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve("ds", node_name=["user_context"])

    _run(run())

    assert fake.last_json["node_name"] == ["user_context"]


def test_improve_explicit_background_forwarded_as_bool():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve("ds", run_in_background=True)

    _run(run())

    assert fake.last_json["run_in_background"] is True


def test_improve_forwards_context_and_truth_build_flags():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve(
                "ds",
                build_global_context_index=True,
                build_truth_subspace=True,
            )

    _run(run())

    assert fake.last_json["build_global_context_index"] is True
    assert fake.last_json["build_truth_subspace"] is True


def test_improve_forwards_dto_task_fields_and_data():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve(
                "ds",
                extraction_tasks=["extract_entities"],
                enrichment_tasks=["embed_triplets"],
                data="custom source text",
            )

    _run(run())

    assert fake.last_json["extraction_tasks"] == ["extract_entities"]
    assert fake.last_json["enrichment_tasks"] == ["embed_triplets"]
    assert fake.last_json["data"] == "custom source text"


def test_improve_preserves_explicit_empty_dto_values():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.improve(
                "ds",
                extraction_tasks=[],
                enrichment_tasks=[],
                data="",
                session_ids=[],
                node_name=[],
                run_in_background=False,
                build_global_context_index=False,
                build_truth_subspace=False,
            )

    _run(run())

    assert fake.last_json["extraction_tasks"] == []
    assert fake.last_json["enrichment_tasks"] == []
    assert fake.last_json["data"] == ""
    assert fake.last_json["session_ids"] == []
    assert fake.last_json["node_name"] == []
    assert fake.last_json["run_in_background"] is False
    assert fake.last_json["build_global_context_index"] is False
    assert fake.last_json["build_truth_subspace"] is False


def test_forget_forwards_canonical_dataset_uuid():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()
    dataset_id = uuid4()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.forget(dataset_id=dataset_id, everything=False)

    _run(run())

    assert fake.last_json == {"dataset_id": str(dataset_id)}


# ===== recall(): explicit only_context false/true =====


def test_recall_forwards_only_context_true():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.recall("query", only_context=True)

    _run(run())

    assert fake.last_json["only_context"] is True


def test_recall_forwards_only_context_false_explicitly():
    # False must round-trip — not be dropped — so the caller's explicit
    # narrowing/ widening is honoured server-side.
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.recall("query", only_context=False)

    _run(run())

    assert fake.last_json["only_context"] is False


def test_recall_forwards_dataset_ids_as_strings():
    client = CloudClient(service_url="https://example.test", api_key="k")
    fake = _FakeJsonSession()
    dataset_id = uuid4()

    async def run():
        with patch.object(client, "_get_session", return_value=fake):
            await client.recall("query", dataset_ids=[dataset_id])

    _run(run())

    assert fake.last_json["dataset_ids"] == [str(dataset_id)]


if __name__ == "__main__":
    # Tiny self-check entrypoint so the parity contract is runnable directly.
    for fn in list(globals().values()):
        if callable(fn) and getattr(fn, "__name__", "").startswith("test_"):
            import tempfile

            if (
                "tmp_path"
                in getattr(fn, "__code__", type("c", (), {"co_varnames": ()})).co_varnames
            ):
                with tempfile.TemporaryDirectory() as tmp:
                    fn(__import__("pathlib").Path(tmp))
            else:
                fn()
    print("OK")
