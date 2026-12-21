import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import CONTEXT, RAW
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_draft_provider import fake_client
from test_draft_provider import payload as draft_payload

from semantic_entry.draft_provider import DraftProvider
from semantic_entry.provider import Provider
from semantic_entry.tracing import TraceRequests, create_client, observe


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
            with observe("cancel-test", model="test"):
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
                assert child.name == "cancel-test"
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
