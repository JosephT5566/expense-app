"""Real text Provider with offline Gemini responses."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import CONTEXT, RAW, REQUEST, ROW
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
        if isinstance(response, bytes):
            return httpx.Response(200, content=response)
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


# Boundary cases that stay provider_invalid (or provider_refusal): expected status,
# code and exact diagnostics per entry, recorded identically on master 670efab.
def stop_body(text):
    return {
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]
    }


BOUNDARIES = {
    "duplicate_keys": (
        '{"analysis":"a","analysis":"b","extraction":{}}',
        ("json", "ValueError"),
        ("analysis", "ValueError"),
    ),
    "duplicate_extraction_keys": (
        '{"analysis":"a","extraction":{"amount":1,"amount":2}}',
        ("json", "ValueError"),
        ("json", "ValueError"),
    ),
    "nan": (
        '{"analysis":"a","extraction":{"amount":NaN}}',
        ("json", "ValueError"),
        ("json", "ValueError"),
    ),
    "infinity": (
        '{"analysis":"a","extraction":{"amount":Infinity}}',
        ("json", "ValueError"),
        ("json", "ValueError"),
    ),
    "root_list": ("[]", ("json", "ValueError"), ("analysis", "ValueError")),
    "root_string": ('"x"', ("json", "ValueError"), ("analysis", "ValueError")),
    "http_not_json": (
        ("raw", "not json"),
        ("response", "JSONDecodeError"),
        ("sse", "ValueError"),
    ),
    "no_candidates": (
        ("json", {}),
        ("candidate", "ValueError"),
        ("candidate", "ValueError"),
    ),
    "bad_parts": (
        ("json", {"candidates": [{"finishReason": "STOP", "content": {"parts": "x"}}]}),
        ("content", "ValueError"),
        ("content", "ValueError"),
    ),
    "max_tokens": (
        (
            "json",
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": '{"analysis":"a"}'}]},
                    }
                ]
            },
        ),
        "max_tokens",
        "max_tokens",
    ),
    "safety": (
        (
            "json",
            {
                "candidates": [
                    {
                        "finishReason": "SAFETY",
                        "content": {"parts": [{"text": '{"analysis":"a"}'}]},
                    }
                ]
            },
        ),
        "refusal",
        "refusal",
    ),
    "no_finish": (
        (
            "json",
            {"candidates": [{"content": {"parts": [{"text": output({})}]}}]},
        ),
        ("candidate", "ValueError"),
        ("completion", "ValueError"),
    ),
    "other_finish": (
        (
            "json",
            {
                "candidates": [
                    {
                        "finishReason": "OTHER",
                        "content": {"parts": [{"text": output({})}]},
                    }
                ]
            },
        ),
        ("candidate", "ValueError"),
        ("candidate", "ValueError"),
    ),
    "stream_bad_frame": (
        ("streamraw", "data: not json\n\n"),
        ("response", "JSONDecodeError"),
        ("response", "JSONDecodeError"),
    ),
    "stream_incomplete": (
        (
            "streamraw",
            "data: "
            + json.dumps(
                {"candidates": [{"content": {"parts": [{"text": output({})}]}}]}
            )
            + "\n\n",
        ),
        ("response", "JSONDecodeError"),
        ("completion", "ValueError"),
    ),
}


def boundary_client(bodies, case):
    def respond(request):
        bodies.append(json.loads(request.content) if request.content else None)
        streaming = request.url.path.endswith(":streamGenerateContent")
        if isinstance(case, tuple):
            kind, body = case
            if kind in ("raw", "streamraw"):
                return httpx.Response(200, content=body)
            if streaming:
                return httpx.Response(200, content=f"data: {json.dumps(body)}\n\n")
            return httpx.Response(200, json=body)
        if streaming:
            return httpx.Response(
                200, content=f"data: {json.dumps(stop_body(case))}\n\n"
            )
        return httpx.Response(200, json=stop_body(case))

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("entry", ["call", "stream", "with_tool"])
@pytest.mark.parametrize("name", list(BOUNDARIES))
async def test_boundary_diagnostics_unchanged(name, entry):
    case, call_expected, stream_expected = BOUNDARIES[name]
    bodies = []
    async with boundary_client(bodies, case) as client:
        provider = Provider(client, "synthetic")
        with pytest.raises(SemanticError) as exc:
            if entry == "with_tool":
                await provider.with_tool(TEXT, CONTEXT, session(AsyncMock()))
            elif entry == "stream":
                await provider.stream("test", CONTEXT, AsyncMock())
            else:
                await provider("test", CONTEXT)
    expected_kind = stream_expected if entry == "stream" else call_expected
    if expected_kind == "refusal":
        assert (exc.value.status, exc.value.code) == (502, "provider_refusal")
        assert exc.value.diagnostics == {"upstreamVia": "direct"}
        return
    assert (exc.value.status, exc.value.code) == (502, "provider_invalid")
    if expected_kind == "max_tokens":
        assert exc.value.diagnostics == {
            "validationStage": "candidate",
            "finishReason": "MAX_TOKENS",
            "upstreamVia": "direct",
        }
    elif entry == "with_tool":
        assert exc.value.diagnostics == {"upstreamVia": "direct"}
    else:
        stage, exception = expected_kind
        assert exc.value.diagnostics == {
            "upstreamVia": "direct",
            "validationStage": stage,
            "exceptionType": exception,
        }


MARKERS = ("extractionSchemaInvalid", "providerEntry", "upstreamVia")


def keys_in(value):
    if isinstance(value, dict):
        return set(value).union(*(keys_in(v) for v in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(keys_in(v) for v in value))
    return set()


def assert_no_markers(*values):
    for value in values:
        assert not set(MARKERS) & keys_in(value), keys_in(value)


def sse_data(text):
    return [
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.parametrize(
    "gateway",
    ["", "https://gateway.ai.cloudflare.com/v1/" + "a" * 32 + "/test/google-ai-studio"],
)
@pytest.mark.parametrize("case", ["success", "invalid", "budget"])
async def test_markers_do_not_leak(setup, case, gateway):
    deps, adapter = setup
    ledger = {}

    async def persist(request_id, digest, expense):
        stored = {**ROW, **expense}
        ledger[(request_id, digest)] = stored
        return {"expense": stored, "replayed": False}

    async def lookup(request_id, digest):
        stored = ledger.get((request_id, digest))
        return {"expense": stored, "replayed": True} if stored else None

    adapter.persist_expense = AsyncMock(side_effect=persist)
    adapter.lookup_completed = AsyncMock(side_effect=lookup)
    if case == "budget":
        deps.http_deadline = 14
    bodies = []
    second = output({} if case == "invalid" else RAW)
    async with gemini(bodies, output({"amount": "private-value"}), second) as client:
        deps.extract_entry = Provider(
            client,
            "synthetic",
            gateway_url=gateway,
            gateway_token="synthetic-gateway" if gateway else "",
        )
        result = await invoke(REQUEST, "t", deps)
    assert result["status"] == ("created" if case == "success" else "rejected")
    assert len(bodies) == (1 if case == "budget" else 2)
    markers = [
        c.args[0]
        for c in deps.log.call_args_list
        if c.args[0].get("status") == "extraction_schema_invalid"
    ]
    assert markers and all(
        m["providerEntry"] == "call"
        and m["upstreamVia"] == ("ai_gateway" if gateway else "direct")
        for m in markers
    )
    assert_no_markers(result, adapter.persist_expense.await_args_list)
    if case == "success":
        assert adapter.persist_expense.await_count == 1
        replay = await invoke(REQUEST, "t", deps)
        assert replay["replayed"] is True
        assert replay["expense"] == result["expense"]
        assert adapter.consume_quota.await_count == 1
        assert_no_markers(replay)
    # A failing logger must not change the outcome or leak anything.
    ledger.clear()
    deps.log.side_effect = RuntimeError("log down")
    again_bodies = []
    async with gemini(
        again_bodies, output({"amount": "private-value"}), second
    ) as client:
        deps.extract_entry = Provider(
            client,
            "synthetic",
            gateway_url=gateway,
            gateway_token="synthetic-gateway" if gateway else "",
        )
        again = await invoke(REQUEST, "t", deps)
    assert len(again_bodies) == (1 if case == "budget" else 2)
    assert again["status"] == result["status"]
    assert again.get("replayed") is (False if case == "success" else None)
    assert_no_markers(again, adapter.persist_expense.await_args_list)


@pytest.mark.parametrize(
    "gateway",
    ["", "https://gateway.ai.cloudflare.com/v1/" + "a" * 32 + "/test/google-ai-studio"],
)
@pytest.mark.parametrize("case", ["success", "invalid"])
async def test_stream_markers_do_not_leak(setup, case, gateway):
    deps, adapter = setup
    second = output(RAW, "corrected") if case == "success" else output({}, "corrected")
    async with gemini([], output({}), second) as client:
        deps.extract_entry = Provider(
            client,
            "synthetic",
            gateway_url=gateway,
            gateway_token="synthetic-gateway" if gateway else "",
        )
        deps.stream_entry = deps.extract_entry.stream
        response = await client_response(
            deps,
            json={**REQUEST, "action": "analyze"},
            headers={
                "Authorization": "Bearer t",
                "Accept": "text/event-stream; semantic-version=3",
            },
        )
    expected_status = "created" if case == "success" else "rejected"
    assert f'"status":"{expected_status}"' in response.text
    markers = [
        c.args[0]
        for c in deps.log.call_args_list
        if c.args[0].get("status") == "extraction_schema_invalid"
    ]
    assert markers and markers[0]["providerEntry"] == "stream"
    assert all(
        m["upstreamVia"] == ("ai_gateway" if gateway else "direct") for m in markers
    )
    assert_no_markers(sse_data(response.text), adapter.persist_expense.await_args_list)
