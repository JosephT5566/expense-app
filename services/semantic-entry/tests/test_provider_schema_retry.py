"""Real text Provider with offline Gemini responses."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import CONTEXT, RAW, REQUEST
from test_graph_handler import client_response
from test_router import clairic, clef, graph_run, replies
from test_same_split import raw, row
from test_tool_loop import TEXT, function_response, session

from semantic_entry.errors import SemanticError
from semantic_entry.graph import invoke
from semantic_entry.provider import Provider

ISSUES = [{"field": "extraction", "code": "invalid"}]


def output(item, analysis="private-analysis"):
    return json.dumps({"analysis": analysis, "extraction": item})


def gemini(bodies, *responses):
    def respond(request):
        bodies.append(json.loads(request.content))
        response = responses[len(bodies) - 1]
        if isinstance(response, int):
            return httpx.Response(response)
        if isinstance(response, str):
            response = {
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": response}]}}
                ]
            }
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(200, content=f"data: {json.dumps(response)}\n\n")
        return httpx.Response(200, json=response)

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "item",
    [
        {},
        {k: v for k, v in RAW.items() if k != "amount"},
        *(
            {**RAW, **patch}
            for patch in [
                {"unknown": None},
                {"amount": "851"},
                {"hasSharedIntent": 1},
                {"splitMemberIds": [1]},
                {"scope": "bad"},
                {"date": {}},
                {"date": {"kind": "bad", "value": None}},
                {"date": {"kind": "today", "value": "bad"}},
                {"amountBasis": "bad"},
                {"sharedIntentConfirmed": "bad"},
                {"amountBasisConfirmed": "bad"},
                {"shares": {"a": "bad"}},
                {"splitRatio": {"b": True}},
                {"splitDifference": "bad"},
            ]
        ),
    ],
)
async def test_object_schema_failure_preserves_raw(item, stream):
    callback = AsyncMock()
    async with gemini([], output(item)) as client:
        provider = Provider(client, "synthetic")
        result = (
            await provider.stream("test", CONTEXT, callback)
            if stream
            else await provider("test", CONTEXT)
        )
    if stream:
        callback.assert_awaited_once_with("private-analysis")
    assert result["raw"] == item and result["extractionSchemaInvalid"] is True


@pytest.mark.parametrize("entry", ["call", "stream", "with_tool"])
@pytest.mark.parametrize(
    "invalid",
    [
        *(output(item) for item in [None, [], "bad", 1]),
        *(output({}, analysis) for analysis in [None, 1, " ", "a" * 201, "\ud800"]),
        '{"analysis":"a"}',
        '{"extraction":{}}',
        '{"analysis":"a","extraction":{},"decision":true}',
        "bad",
    ],
)
async def test_invalid_envelope_diagnostics(invalid, entry):
    bodies = []
    async with gemini(bodies, invalid, invalid) as client:
        provider = Provider(client, "synthetic")
        with pytest.raises(SemanticError) as exc:
            if entry == "with_tool":
                await provider.with_tool(TEXT, CONTEXT, session(AsyncMock()))
            elif entry == "stream":
                await provider.stream("test", CONTEXT, AsyncMock())
            else:
                await provider("test", CONTEXT)
    assert len(bodies) == (2 if entry == "with_tool" else 1)
    assert (exc.value.status, exc.value.code) == (502, "provider_invalid")
    expected = {"upstreamVia": "direct"}
    if entry != "with_tool":
        expected.update(
            validationStage="analysis"
            if entry == "stream"
            else "json"
            if invalid == "bad"
            else "envelope",
            exceptionType="JSONDecodeError"
            if entry == "call" and invalid == "bad"
            else "ValueError",
        )
    assert exc.value.diagnostics == expected


@pytest.mark.parametrize("final", [{}, RAW])
async def test_tool_first_invalid_requires_final(final):
    bodies = []
    async with gemini(bodies, output({}), output(final)) as client:
        result = await Provider(client, "synthetic").with_tool(
            TEXT, CONTEXT, session(AsyncMock())
        )
    assert len(bodies) == 2 and "tools" in bodies[0] and "tools" not in bodies[1]
    assert result["raw"] == final
    assert result.get("extractionSchemaInvalid") is (True if not final else None)


def assert_retry(bodies, deps, entry, repeated=False):
    assert "tools" not in bodies[-1]
    feedback = json.loads(bodies[-1]["contents"][0]["parts"][0]["text"])
    assert feedback["validation_feedback"] == {"issues": ISSUES}
    events = [call.args[0] for call in deps.log.call_args_list]
    markers = [e for e in events if e["status"] == "extraction_schema_invalid"]
    assert [e["providerEntry"] for e in markers] == [entry] + (
        ["call"] if repeated else []
    )
    for event in markers:
        assert event == {
            "node": "extract",
            "status": "extraction_schema_invalid",
            "requestId": REQUEST["requestId"],
            "elapsedMs": event["elapsedMs"],
            "issues": ISSUES,
            "providerEntry": event["providerEntry"],
            "upstreamVia": "direct",
            "extractionSchemaInvalid": True,
        }
    assert [
        e["extractionSchemaInvalid"]
        for e in events
        if e["node"] == "retry" and e["status"] == "started"
    ] == [True]
    assert "private-" not in json.dumps(events)


@pytest.mark.parametrize("case", ["success", "invalid", "budget", "error"])
async def test_graph_schema_retry(setup, case):
    deps, adapter = setup
    bodies = []
    if case == "budget":
        deps.http_deadline = 14
    second = 503 if case == "error" else output({} if case == "invalid" else RAW)
    async with gemini(bodies, output({"amount": "private-value"}), second) as client:
        deps.extract_entry = Provider(client, "synthetic")
        result = await invoke({**REQUEST, "text": "private-user 午餐851"}, "t", deps)
    adapter.consume_quota.assert_awaited_once()
    assert "extractionSchemaInvalid" not in json.dumps(result)
    assert len(bodies) == (1 if case == "budget" else 2)
    if case != "budget":
        assert_retry(bodies, deps, "call", case == "invalid")
    if case == "success":
        assert result["status"] == "created"
        adapter.persist_expense.assert_awaited_once()
        assert "extractionSchemaInvalid" not in str(adapter.persist_expense.await_args)
    else:
        assert result["status"] == "rejected" and result["issues"] == ISSUES
        adapter.persist_expense.assert_not_awaited()
    if case == "error":
        assert any(
            c.args[0]["node"] == "retry"
            and c.args[0].get("errorCode") == "provider_error"
            for c in deps.log.call_args_list
        )


@pytest.mark.parametrize("success", [True, False])
async def test_history_schema_retry(setup, success):
    deps, adapter = setup
    adapter.find_recent_household_splits = AsyncMock(return_value=[row()])
    bodies = []
    async with gemini(
        bodies, function_response(), output({}), output(raw() if success else {})
    ) as client:
        deps.extract_entry = Provider(client, "synthetic")
        result = await invoke({**REQUEST, "text": TEXT}, "t", deps)
    assert len(bodies) == 3
    assert_retry(bodies, deps, "with_tool", not success)
    adapter.find_recent_household_splits.assert_awaited_once()
    adapter.consume_quota.assert_awaited_once()
    assert result["status"] == ("created" if success else "rejected")
    assert adapter.persist_expense.await_count == int(success)


async def test_v3_stream_schema_correction(setup):
    deps, adapter = setup
    bodies = []
    async with gemini(bodies, output({}), output(RAW, "corrected")) as client:
        deps.extract_entry = Provider(client, "synthetic")
        deps.stream_entry = deps.extract_entry.stream
        response = await client_response(
            deps,
            json={**REQUEST, "action": "analyze"},
            headers={
                "Authorization": "Bearer t",
                "Accept": "text/event-stream; semantic-version=3",
            },
        )
    assert len(bodies) == 2
    assert_retry(bodies, deps, "stream")
    adapter.consume_quota.assert_awaited_once()
    events = response.text
    assert events.count("event: analysis_correction") == 1
    assert (
        events.index("private-analysis")
        < events.index("event: analysis_correction")
        < events.index("corrected")
        < events.index("event: result")
    )
    assert "event: error" not in events and "extractionSchemaInvalid" not in events
    assert '"status":"created"' in events


@pytest.mark.parametrize("fallback", [True, False])
async def test_router_on_schema_retry(setup, fallback):
    deps, _ = setup
    bodies = []
    async with gemini(bodies, output({}), output(RAW)) as client:
        deps.extract_entry = Provider(client, "synthetic")
        result = await graph_run(
            deps, REQUEST, replies(clairic(), clef(), failure=503 if fallback else None)
        )
    assert result["status"] == "created"
    assert len(bodies) == (2 if fallback else 0)
    if fallback:
        assert_retry(bodies, deps, "call")
