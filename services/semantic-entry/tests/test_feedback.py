import hmac
import json
import logging
import threading
from datetime import UTC, datetime
from unittest.mock import Mock, call

import httpx
import pytest
from conftest import REQUEST_ID
from fakes_v3 import make_setup
from langfuse import Langfuse
from langfuse._task_manager.score_consumer import ScoreConsumer

from semantic_entry import feedback
from semantic_entry.errors import SemanticError
from semantic_entry.server import create_app

PATH = f"/semantic-entry/{REQUEST_ID}/feedback"
DRAFT = {"draftIndex": 0, "edited": True, "editedFields": ["note", "amount"]}
ORIGIN = "https://synthetic.test"


@pytest.fixture
async def setup(monkeypatch):
    monkeypatch.setenv("SEMANTIC_TRACE_KEY", "secret")
    deps, adapter, _ = make_setup()
    deps.allowed_origins = (ORIGIN,)
    app = create_app(deps)
    client = app.state.tracing = Mock()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer token", "Origin": ORIGIN},
    ) as http:
        yield http, client, adapter, deps.log


async def test_routes(setup):
    http, client, adapter, _ = setup
    response = await http.options(PATH)
    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert "POST" in response.headers["Access-Control-Allow-Methods"]
    assert (await http.get(PATH)).status_code == 405
    assert (await http.post(PATH.replace(REQUEST_ID, "bad"))).status_code == 400
    assert (await http.post(PATH, headers={"Authorization": ""})).status_code == 401
    adapter.authenticate.assert_not_awaited()
    adapter.load_context.side_effect = SemanticError(403, "forbidden")
    assert (await http.post(PATH, json={"rating": "up"})).status_code == 403
    adapter.load_context.assert_awaited_once_with(adapter.authenticate.return_value)
    adapter.lookup_completed.assert_not_awaited()
    client.create_score.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"rating": "none"},
        {"rating": True},
        {"rating": "down", "comment": "secret"},
        {"rating": "up", "drafts": [DRAFT]},
        {"rating": "up", "path": "other"},
        {"rating": "up", "input": []},
        *[{"rating": "up", "draftCount": v} for v in (True, -1, 21, 1.0, "1")],
        {"drafts": []},
        {"drafts": [DRAFT, DRAFT]},
        {"drafts": [DRAFT] * 21},
        {"drafts": [{}]},
        *[
            {"drafts": [DRAFT | change]}
            for change in (
                {"amount": 42},
                {"note": "secret"},
                {"payerEmail": "a@example.test"},
                {"editedFields": ["structure"]},
                {"editedFields": ["note", "note"]},
                {"editedFields": [{"note": "private"}]},
                {"editedFields": "note"},
                {"editedFields": []},
                {"edited": False},
                {"edited": 1},
                {"draftIndex": True},
                {"draftIndex": -1},
                {"draftIndex": 20},
            )
        ],
    ],
)
async def test_invalid(setup, body):
    http, client, _, _ = setup
    response = await http.post(PATH, content=json.dumps(body))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    client.create_score.assert_not_called()


async def test_body(setup):
    http, client, _, _ = setup
    for body in (b" " * 8193, b'{"rating":"up","rating":"down"}', b"\xff"):
        assert (await http.post(PATH, content=body)).status_code == 400
    client.create_score.assert_not_called()


def expected(name, value, *parts, **kwargs):
    def key(domain, *suffix):
        return hmac.digest(
            b"secret", json.dumps([domain, "a", REQUEST_ID, *suffix]).encode(), "sha256"
        ).hex()

    return call(
        trace_id=Langfuse.create_trace_id(seed=key("trace")),
        name=name,
        value=value,
        data_type="BOOLEAN" if isinstance(value, int) else "CATEGORICAL",
        score_id=key("score", name, *parts),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        **kwargs,
    )


async def test_scores(setup):
    http, client, _, _ = setup
    threads = []
    client.flush.side_effect = lambda: threads.append(threading.get_ident())
    drafts = [DRAFT, {"draftIndex": 1, "edited": False, "editedFields": []}]
    for i in range(2):
        response = await http.post(
            PATH.replace(REQUEST_ID, REQUEST_ID.upper()), json={"drafts": drafts}
        )
        assert response.status_code == 204 and not response.content
        assert len(threads) == i + 1 and threads[-1] != threading.get_ident()
    metadata = {"input": "image", "path": "draft", "draftCount": 2}
    for rating in ("up", "down"):
        assert (
            await http.post(PATH, json={"rating": rating, **metadata})
        ).status_code == 204
    assert client.create_score.call_args_list == [
        expected("draft_edited", 1, 0),
        expected("edited_fields", "note", 0, "note"),
        expected("edited_fields", "amount", 0, "amount"),
        expected("draft_edited", 0, 1),
    ] * 2 + [expected("user_feedback", v, metadata=metadata) for v in (1, 0)]
    assert client.flush.call_count == 4
    client.start_observation.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["disabled", "blank", "missing", "create_score", "flush", "timeout"]
)
async def test_fail_open(setup, monkeypatch, failure):
    http, client, _, log = setup
    release = threading.Event()
    if failure == "disabled":
        http._transport.app.state.tracing = None
    elif failure == "blank":
        monkeypatch.setenv("SEMANTIC_TRACE_KEY", " ")
    elif failure == "missing":
        monkeypatch.delenv("SEMANTIC_TRACE_KEY")
    elif failure == "timeout":
        monkeypatch.setattr(feedback, "FLUSH_TIMEOUT", 0.02)
        client.flush.side_effect = lambda: release.wait(2)
    else:
        getattr(client, failure).side_effect = RuntimeError("private")
    try:
        assert (await http.post(PATH, json={"rating": "up"})).status_code == 204
    finally:
        release.set()
    disabled = failure in ("disabled", "blank", "missing")
    if disabled:
        client.create_score.assert_not_called()
    log.assert_called_once_with(
        {"node": "feedback", "status": "disabled" if disabled else "export_failed"}
    )


@pytest.mark.parametrize("stage", ["create", "upload"])
async def test_sdk_failure_is_sanitized(setup, monkeypatch, caplog, stage):
    http, client, _, _ = setup
    monkeypatch.setattr("semantic_entry.server.create_client", lambda: client)
    error = RuntimeError("private-canary")
    if stage == "create":
        client._tracing_enabled = True
        client._environment = None
        client._resources.add_score_task.side_effect = error
        client.create_score.side_effect = lambda **kw: Langfuse.create_score(
            client, **kw
        )
    else:
        consumer = Mock()
        consumer._next.return_value = [{}]
        consumer._upload_batch.side_effect = error
        client.flush.side_effect = lambda: ScoreConsumer.upload(consumer)
    app = http._transport.app
    logger = logging.getLogger("langfuse")
    monkeypatch.setattr(logger, "filters", [])
    async with app.router.lifespan_context(app):
        assert (await http.post(PATH, json={"rating": "up"})).status_code == 204
    assert "private-canary" not in caplog.text
    assert '{"node":"feedback","status":"export_failed"}' in caplog.messages
    assert all(
        not r.exc_info and not r.args for r in caplog.records if r.name == "langfuse"
    )


async def test_stalled_flush_does_not_accumulate_workers(setup, monkeypatch):
    http, client, _, log = setup
    monkeypatch.setattr(feedback, "FLUSH_TIMEOUT", 0.02)
    release = threading.Event()
    client.flush.side_effect = lambda: release.wait(2)
    try:
        for _ in range(4):
            assert (await http.post(PATH, json={"rating": "up"})).status_code == 204
        assert client.flush.call_count == 1
        assert client.create_score.call_count == 4
        assert (
            log.call_args_list
            == [call({"node": "feedback", "status": "export_failed"})]
            + [call({"node": "feedback", "status": "flush_busy"})] * 3
        )
    finally:
        release.set()
