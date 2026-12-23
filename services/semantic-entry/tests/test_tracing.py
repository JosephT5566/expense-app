import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from conftest import CONTEXT, RAW, REQUEST, REQUEST_ID, ROW
from fakes_v3 import IMAGE_REQUEST, client_draft, make_setup
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_draft_provider import fake_client
from test_draft_provider import payload as draft_payload
from test_resume import ask
from test_resume import routed as routed
from test_router import clairic, clef, graph_run, graph_setup, replies

from semantic_entry import tracing
from semantic_entry.draft_provider import DraftProvider
from semantic_entry.graph import invoke
from semantic_entry.graph_v3 import invoke_v3
from semantic_entry.history_tool import TOOL_NAME, HistoryTool, bounded_tool_loop
from semantic_entry.provider import Provider
from semantic_entry.server import create_app
from semantic_entry.tracing import (
    TraceRequests,
    create_client,
    generation_cost,
    observe,
)


def test_requires_opt_in_and_complete_configuration(monkeypatch):
    monkeypatch.delenv("LANGFUSE_TRACING_ENABLED", raising=False)
    assert create_client() is None
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.delenv("LANGFUSE_BASE_URL", raising=False)
    assert create_client() is None


async def test_private_streams(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-lf-test",
        secret_key="sk-lf-test",
        base_url="http://localhost:1",
        tracer_provider=TracerProvider(),
        span_exporter=exporter,
        sample_rate=1,
    )
    canary = "private-canary"
    payload = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"text": json.dumps({"analysis": canary, "extraction": RAW})}
                    ]
                },
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 13,
            "candidatesTokenCount": 4,
            "thoughtsTokenCount": 2,
            "secret": canary,
        },
    }

    async def send(message):
        pass

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await asyncio.sleep(0)
        if scope["cancel"]:
            with observe("gemini-stream", model="gemini-2.5-flash"):
                raise asyncio.CancelledError(canary)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
        ) as http:
            await Provider(http, canary)(canary, CONTEXT)
        receipt = draft_payload()
        receipt["text"] = canary
        receipt["images"][0]["data"] = canary.encode()
        await DraftProvider(canary, client=fake_client())(receipt, CONTEXT)
        await send(
            {
                "type": "http.response.body",
                "body": b"event: error\ndata: private-canary\n\n",
                "more_body": True,
            }
        )
        await send({"type": "http.response.body", "body": b""})

    scope = {
        "type": "http",
        "path": "/semantic-entry",
        "method": "POST",
        "app": SimpleNamespace(state=SimpleNamespace(tracing=client)),
    }
    middleware = TraceRequests(app)
    try:
        results = await asyncio.gather(
            *(middleware(dict(scope, cancel=c), None, send) for c in (False, True)),
            return_exceptions=True,
        )
        assert results[0] is None, results[0]
        assert isinstance(results[1], asyncio.CancelledError)
        client.flush()
        spans = exporter.get_finished_spans()
        assert len(spans) == 5
        assert all(canary not in span.to_json() for span in spans)
        parents = {s.context.span_id: s for s in spans if s.parent is None}
        assert len(parents) == 2
        for child in (s for s in spans if s.parent):
            root = parents[child.parent.span_id]
            assert root.end_time >= child.end_time
            assert root.context.trace_id == child.context.trace_id
            attrs = str(root.attributes)
            if child.name == "gemini-text":
                assert "error" in attrs
                usage = json.loads(
                    child.attributes["langfuse.observation.usage_details"]
                )
                assert usage == {"input": 13, "output": 4, "reasoning": 2}
            elif child.name == "gemini-draft":
                assert "error" in attrs
                assert "langfuse.observation.usage_details" not in child.attributes
            else:
                assert child.name == "gemini-stream"
                assert "cancelled" in attrs
                assert "langfuse.observation.usage_details" not in child.attributes
    finally:
        client.shutdown()


def test_observation_failure_does_not_replace_application_result():
    class Broken:
        def start_observation(self, **kwargs):
            raise RuntimeError()

    with observe("request", client=Broken()) as root:
        assert root.span is None
        with pytest.raises(ValueError, match="original"), observe("nested"):
            raise ValueError("original")


@pytest.fixture
def capture(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("SEMANTIC_TRACE_KEY", "private-canary-key")
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-lf-" + uuid4().hex,
        secret_key="sk-lf-test",
        base_url="http://localhost:1",
        tracer_provider=TracerProvider(),
        span_exporter=exporter,
        sample_rate=1,
    )

    def collect():
        client.flush()
        spans = exporter.get_finished_spans()
        exporter.clear()
        return sorted(spans, key=lambda s: s.start_time)

    try:
        yield client, collect
    finally:
        client.shutdown()


def tag(span, key):
    return json.loads(span.attributes["langfuse.observation.metadata." + key])


def tree(spans, expected):
    root, *nodes = spans
    assert root.parent is None or root.parent.trace_id == root.context.trace_id
    assert [n.name for n in nodes] == expected.split()
    for n in nodes:
        assert n.context.trace_id == root.context.trace_id
        assert n.parent.span_id == root.context.span_id
        assert root.start_time <= n.start_time <= n.end_time <= root.end_time
        assert n.attributes["langfuse.observation.status_message"] == "ok"
    return root


async def test_http_graph_traces(capture):
    client, collect = capture
    deps, adapter, _ = make_setup()
    deps.allowed_origins = ("https://synthetic.test",)
    app = create_app(deps)
    app.state.tracing = client
    conversation = str(uuid4())
    headers = {
        "Authorization": "Bearer private-canary",
        "X-Semantic-Conversation": conversation,
        "Accept": "application/json; semantic-version=3",
        "Origin": deps.allowed_origins[0],
    }
    path = "/semantic-entry"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as http:
        opts = await http.options(path)
        assert opts.status_code == 204
        for name in ("X-Semantic-Conversation", "X-Semantic-Source"):
            assert name in opts.headers["Access-Control-Allow-Headers"]
        assert (
            await http.options(path, headers={"Origin": "https://other.test"})
        ).status_code == 403
        assert collect() == []
        payload = {**REQUEST, "action": "analyze"}
        assert (await http.post(path, json=payload)).status_code == 200
        text = collect()
        first = tree(
            text,
            "authenticate load_context lookup quota extract validate retry_validation persist emit_result",
        )
        assert tag(first, "mode") == "off"
        assert tag(first, "result") == "created"
        assert (
            await http.post(
                path,
                json=IMAGE_REQUEST,
                headers={"Accept": "text/event-stream; semantic-version=3"},
            )
        ).status_code == 200
        images = collect()
        tree(
            images,
            "authenticate load_context metadata lookup quota extract validate persist emit",
        )
        revise_id = str(uuid4())
        commit_id = str(uuid4())
        drafts = [client_draft()]
        revision = {
            "requestId": revise_id,
            "action": "revise",
            "text": "private-canary",
            "drafts": drafts,
        }
        assert (await http.post(path, json=revision)).status_code == 200
        revised = collect()
        source = tree(
            revised,
            "authenticate load_context metadata lookup quota extract validate emit",
        )
        assert tag(source, "result") == "drafts"
        commit = {"requestId": commit_id, "action": "commit", "drafts": drafts}
        http.headers["X-Semantic-Source"] = revise_id
        assert (await http.post(path, json=commit)).status_code == 200
        committed = collect()
        root = tree(
            committed, "authenticate load_context metadata lookup validate persist emit"
        )
        assert tag(root, "sourceRequestKey") == tag(source, "requestKey")
        assert tag(root, "requestKey") != tag(source, "requestKey")
        adapter.lookup_completed_v3.return_value = {"expenses": [ROW], "replayed": True}
        assert (await http.post(path, json=commit)).status_code == 200
        replay = collect()
        retry = tree(replay, "authenticate load_context metadata lookup emit")
        assert tag(retry, "branch") == "replay"
        assert (await http.get(path + "/" + commit_id)).status_code == 200
        status = collect()
        lookup = tree(status, "authenticate load_context lookup")
        assert lookup.name == "semantic-status"
        assert (
            tag(lookup, "requestKey")
            == tag(retry, "requestKey")
            == tag(root, "requestKey")
        )
        assert (
            lookup.context.trace_id != retry.context.trace_id == root.context.trace_id
        )
        spans = text + images + revised + committed + replay + status
        session = first.attributes["session.id"]
        assert all(s.attributes["session.id"] == session for s in spans)
        exported = "".join(s.to_json() for s in spans)
        for value in (
            conversation,
            REQUEST_ID,
            revise_id,
            commit_id,
            "private-canary",
            "a@example.test",
            IMAGE_REQUEST["images"][0],
            ROW["note"],
            ROW["category_id"],
        ):
            assert value not in exported
        adapter.authenticate.return_value = {"id": "other-private-canary"}
        await http.get(path + "/" + commit_id)
        other = collect()[0]
        assert other.attributes["session.id"] != session
        assert tag(other, "requestKey") != tag(root, "requestKey")
        for invalid in ("", "invalid"):
            assert (
                await http.get(
                    path + "/" + commit_id, headers={"X-Semantic-Conversation": invalid}
                )
            ).status_code == 200
            assert all("session.id" not in s.attributes for s in collect())
        assert (
            await http.post(path, json=payload, headers={"Authorization": ""})
        ).status_code == 401
        failed = collect()
        assert len(failed) == 1 and "session.id" not in failed[0].attributes


async def test_question_resume_traces(capture, routed):
    client, collect = capture
    deps, _ = routed
    with observe("semantic-entry", client=client):
        _, request = await ask(deps)
    question = collect()
    assert tag(question[0], "branch") == "question"
    assert [s.name for s in question] == [
        "semantic-entry",
        "authenticate",
        "load_context",
        "lookup",
        "resume",
        "quota",
        "route",
        "system-one-routing",
        "emit_result",
    ]
    with observe("semantic-entry", client=client):
        await invoke_v3(request, "auth", deps)
    resumed = collect()
    assert (
        tag(
            tree(
                resumed, "authenticate load_context lookup resume persist emit_result"
            ),
            "branch",
        )
        == "resume"
    )
    assert all(request["resumeToken"] not in s.to_json() for s in question + resumed)


async def test_private_history_and_costs(capture, monkeypatch):
    client, collect = capture
    model = "gemini-2.5-flash"
    monkeypatch.setenv(
        "SEMANTIC_TRACE_RATES",
        json.dumps({model: {"input": 1, "output": 2, "reasoning": 3}}),
    )
    with observe("semantic-entry", client=client):
        with observe("extract"):
            await HistoryTool(
                AsyncMock(return_value=[{"note": "private-canary"}])
            ).execute()
            for _ in range(2):
                with observe("gemini-stream", model=model) as gen:
                    gen.tokens({"promptTokenCount": 8})
                    gen.tokens(
                        {
                            "promptTokenCount": 10,
                            "candidatesTokenCount": 20,
                            "thoughtsTokenCount": 5,
                        }
                    )
            with observe("gemini-final", model=model) as gen:
                gen.tokens({"promptTokenCount": 1})
    root, extract, history, *generations = collect()
    assert (
        history.name == "expense-history" and "private-canary" not in history.to_json()
    )
    assert all(
        s.parent.span_id == extract.context.span_id for s in [history, *generations]
    )
    cost = "langfuse.observation.cost_details"
    assert all(
        cost not in s.attributes for s in (root, extract, history, generations[-1])
    )
    assert sum(
        sum(json.loads(s.attributes[cost]).values()) for s in generations[:2]
    ) == pytest.approx(0.00013)
    assert generation_cost("clef", {"input": 3}) is None


async def test_mask_failure_does_not_prevent_write(capture, monkeypatch, setup):
    client, collect = capture
    deps, adapter = setup

    def broken(*args):
        raise ValueError("private-canary")

    monkeypatch.setattr(tracing, "mask_metadata", broken)
    with observe("semantic-entry", client=client):
        assert (await invoke(REQUEST, "auth", deps))["status"] == "created"
    adapter.persist_expense.assert_awaited_once()
    assert all("private-canary" not in s.to_json() for s in collect())


def test_mask_unknown_fields():
    private = "private-canary"
    assert tracing.mask_metadata(
        {
            "input": [{"phone": private}],
            "output": private,
            "result": private,
            "action": "commit",
            "requestKey": private,
            "branch": {"secret": private},
        }
    ) == {"action": "commit"}


@pytest.mark.parametrize(
    "mode, failure, branch",
    [("on", None, "fast"), ("on", 500, "fallback"), ("shadow", None, "shadow")],
)
async def test_router_generations(capture, setup, mode, failure, branch):
    client, collect = capture
    deps, _ = graph_setup(setup)
    mock = replies(clairic("當勞", 200), clef("personal"), failure=failure)
    with observe("semantic-entry", client=client):
        await graph_run(
            deps,
            {**REQUEST, "text": "中午買當勞200", "referenceDate": "2026-02-28"},
            mock,
            mode=mode,
        )
    spans = collect()
    assert tag(spans[0], "mode") == mode and tag(spans[0], "branch") == branch
    route = next(s for s in spans if s.name == "route")
    router = next(s for s in spans if s.name == "system-one-routing")
    assert router.parent.span_id == route.context.span_id
    models = [s for s in spans if s.name == "system-one-model"]
    assert len(models) == mock.await_count
    assert all(s.parent.span_id == router.context.span_id for s in models)
    if branch == "fast":
        assert len(models) == 2
        assert json.loads(
            models[0].attributes["langfuse.observation.usage_details"]
        ) == {"input": 11, "output": 2}
        assert not any(s.name == "extract" for s in spans)
    if failure:
        assert models[0].attributes["langfuse.observation.status_message"] == "error"
        assert any(s.name == "extract" for s in spans)
    assert all("private response body" not in s.to_json() for s in spans)


async def test_nested_history_graph(capture):
    client, collect = capture

    async def call(final, exchange):
        with observe(
            "gemini-final" if final else "gemini-text", model="gemini-2.5-flash"
        ):
            part = (
                {"text": "private-canary"}
                if final
                else {"functionCall": {"name": TOOL_NAME, "args": {}}}
            )
            return {"content": {"parts": [part]}}

    tool = HistoryTool(AsyncMock(return_value=[]))
    with observe("semantic-entry", client=client), observe("extract"):
        await bounded_tool_loop(call, lambda _: {"note": "private-canary"}, tool)
    spans = collect()
    assert tool.queries == 1
    assert [s.name for s in spans] == [
        "semantic-entry",
        "extract",
        "model",
        "gemini-text",
        "tools",
        "expense-history",
        "final",
        "gemini-final",
    ]
    for parent, child in zip(spans[2::2], spans[3::2], strict=True):
        assert parent.parent.span_id == spans[1].context.span_id
        assert child.parent.span_id == parent.context.span_id
    assert all("private-canary" not in s.to_json() for s in spans)


async def test_parallel_sessions_and_missing_key(capture, monkeypatch):
    client, collect = capture
    deps, _, _ = make_setup()
    app = create_app(deps)
    app.state.tracing = client
    path = "/semantic-entry/" + REQUEST_ID
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer synthetic"},
    ) as http:
        results = await asyncio.gather(
            *(
                http.get(path, headers={"X-Semantic-Conversation": str(uuid4())})
                for _ in range(2)
            )
        )
        assert all(r.status_code == 200 for r in results)
        spans = collect()
        roots = {
            s.context.trace_id: s.attributes["session.id"]
            for s in spans
            if s.parent is None
        }
        assert len(roots) == len(set(roots.values())) == 2
        assert all(
            roots[s.context.trace_id] == s.attributes["session.id"] for s in spans
        )
        monkeypatch.delenv("SEMANTIC_TRACE_KEY")
        assert (
            await http.get(path, headers={"X-Semantic-Conversation": str(uuid4())})
        ).status_code == 200
        assert all("session.id" not in s.attributes for s in collect())


def test_strict_export_schema(capture):
    client, collect = capture
    secret = "private-canary"
    with observe("semantic-entry", client=client) as root:
        root.trace.tags.update(
            {
                "input": [secret],
                "output": {"email": secret},
                "requestKey": secret,
                "error": secret,
            }
        )
        with observe(secret, model=secret):
            pass
        with observe("gemini-stream", model="gemini-2.5-flash") as generation:
            generation.tokens({"promptTokenCount": 4, "thoughtsTokenCount": False})
            generation.tokens(
                {"candidatesTokenCount": 3, "promptTokenCount": -1, "private": secret}
            )
        with observe("gemini-draft", model=secret) as invalid:
            invalid.outcome = secret
    spans = collect()
    assert [s.name for s in spans] == [
        "semantic-entry",
        "gemini-stream",
        "gemini-draft",
    ]
    assert all(secret not in s.to_json() for s in spans)
    assert json.loads(spans[1].attributes["langfuse.observation.usage_details"]) == {
        "input": 4,
        "output": 3,
    }


async def test_post_identity_without_conversation(capture, monkeypatch):
    client, collect = capture
    deps, adapter, _ = make_setup()
    app = create_app(deps)
    app.state.tracing = client
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer synthetic"},
    ) as http:

        async def post(identifier):
            response = await http.post(
                "/semantic-entry",
                json={**REQUEST, "requestId": identifier},
                headers={"Accept": "text/event-stream"},
            )
            assert "event: result" in response.text
            root, *children = collect()
            assert children[0].name == "authenticate"
            assert all(
                s.context.trace_id == root.context.trace_id
                and s.end_time <= root.end_time
                for s in children
            )
            return format(root.context.trace_id, "032x")

        first = await post(REQUEST_ID)
        assert first == tracing.trace_id("private-canary-key", "a", REQUEST_ID)
        assert first == await post(REQUEST_ID.upper())
        assert first != await post(str(uuid4()))
        adapter.authenticate.return_value = {"id": "another", "email": "a@example.test"}
        assert first != await post(REQUEST_ID)
        monkeypatch.setenv("SEMANTIC_TRACE_KEY", " ")
        assert await post(REQUEST_ID) != await post(REQUEST_ID)
        monkeypatch.delenv("SEMANTIC_TRACE_KEY")
        assert await post(REQUEST_ID) != await post(REQUEST_ID)
        assert adapter.authenticate.await_count == 8


async def test_private_reply_preserves_pending_category(capture, routed):
    client, collect = capture
    deps, adapter = routed
    question, pending = await ask(deps)
    deps.extract_entry.return_value.update(intent="reply", reply="private-reply")
    turn = {"question": question["question"], "answer": "private-question"}
    with observe("semantic-entry", client=client):
        result = await invoke_v3({**pending, "history": [turn]}, "auth", deps)
    assert result["status"] == "reply"
    adapter.persist_expense.assert_not_awaited()
    spans = collect()
    assert tag(spans[0], "result") == "reply"
    for private in ("private-question", "private-reply", pending["resumeToken"]):
        assert all(private not in span.to_json() for span in spans)
    assert (await invoke_v3(pending, "auth", deps))["status"] == "created"
    assert adapter.consume_quota.await_count == 2
    deps.extract_entry.assert_awaited_once()
