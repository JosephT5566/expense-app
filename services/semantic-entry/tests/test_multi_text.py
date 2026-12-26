import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from conftest import CONTEXT, RAW, REQUEST, ROW
from fakes_v3 import make_setup
from test_graph_handler import client_response
from test_graph_v3 import run
from test_provider_schema_retry import assert_retry, gemini
from test_provider_stream import frame
from test_same_split import raw, row
from test_tool_loop import TEXT, function_response

from semantic_entry.contracts import parse_provider_envelope
from semantic_entry.errors import SemanticError
from semantic_entry.graph import input_hash_v4, invoke
from semantic_entry.prompt import system_prompt
from semantic_entry.provider import Provider

ANALYZE = {**REQUEST, "action": "analyze", "text": "早餐60 午餐120"}
ITEMS = [{**RAW, "note": "早餐", "amount": 60}, {**RAW, "amount": 120}]


def envelope(items, extraction=None):
    return json.dumps(
        {"analysis": "two meals", "extraction": extraction, "items": items}
    )


def commit(drafts):
    return {"requestId": str(uuid4()), "action": "commit", "drafts": drafts}


def test_prompt_and_single_envelope():
    prompt = system_prompt(CONTEXT)
    assert "退款、多筆" not in prompt and "items按原文順序" in prompt
    assert parse_provider_envelope(json.loads(envelope(None, RAW)))["extraction"] == RAW


async def test_two_meals_commit():
    deps, adapter, _ = make_setup()
    bodies = []
    async with gemini(bodies, envelope(ITEMS)) as client:
        deps.extract_entry = Provider(client, "synthetic")
        result = await run(ANALYZE, deps)
    assert len(bodies) == 1
    assert result["status"] == "drafts" and result["reason"] == "multiple"
    drafts = result["drafts"]
    assert [d["note"]["value"] for d in drafts] == ["早餐", "午餐"]
    assert all(d["status"] == "complete" for d in drafts)
    for d in drafts:
        for key in ("note", "amount", "categoryId"):
            assert d[key]["source"] == "text"
        for key in ("date", "scope", "currency", "payerEmail", "splitMemberEmails"):
            assert d[key]["source"] == "default"
    adapter.persist_expense.assert_not_awaited()
    adapter.persist_expenses.assert_not_awaited()
    adapter.persist_expenses.return_value["expenses"] = [ROW] * 2
    request = commit(drafts)
    assert (await run(request, deps))["status"] == "created"
    adapter.lookup_completed_v3.return_value = {"expenses": [ROW] * 2, "replayed": True}
    assert (await run(request, deps))["replayed"]
    adapter.persist_expenses.assert_awaited_once_with(
        request["requestId"],
        input_hash_v4(request),
        [
            {
                "amount": amount,
                "note": note,
                "currency": "TWD",
                "ts": "2026-02-28T16:00:00.000Z",
                "payer_email": "a@example.test",
                "shares_json": {"a@example.test": amount},
                "scope": "personal",
                "category_id": RAW["categoryId"],
                "is_settled": True,
            }
            for amount, note in [(60, "早餐"), (120, "午餐")]
        ],
    )
    adapter.consume_quota.assert_awaited_once()


async def test_shared_and_item_specific_fields():
    deps, adapter, _ = make_setup()
    shared = {
        **raw(),
        "shares": None,
        "payerId": "b",
        "date": {"kind": "yesterday", "value": None},
    }
    deps.extract_entry.return_value = {
        "raw": [shared, {**shared, "categoryId": None}, RAW]
    }
    deps.router_mode = "on"
    result = await run({**ANALYZE, "referenceDate": "2026-02-27"}, deps)
    deps.extract_entry.assert_awaited_once()
    assert result["status"] == "drafts" and "resumeToken" not in result
    first, second, last = result["drafts"]
    for d in (first, second):
        assert d["date"]["value"] == "2026-02-26"
        assert d["payerEmail"]["value"] == "b@example.test"
        assert d["shares"] == {"a@example.test": 50, "b@example.test": 50}
    assert first["status"] == "complete"
    assert any(i["field"] == "categoryId" for i in second["issues"])
    assert (
        last["date"]["value"] == "2026-02-27" and last["scope"]["value"] == "personal"
    )
    adapter.persist_expense.assert_not_awaited()


async def test_invalid_items_block_commit():
    deps, adapter, _ = make_setup()
    patches = [
        {"currency": "USD"},
        {"date": {"kind": "absolute", "value": "2026-03-02"}},
        {"unsupportedReason": "refund"},
        {"amount": None},
        {"payerId": "unknown"},
        {"scope": "household", "splitMemberIds": ["a", "unknown"]},
    ]
    deps.extract_entry.return_value = {"raw": [{**RAW, **p} for p in patches]}
    drafts = (await run(ANALYZE, deps))["drafts"]
    deps.extract_entry.assert_awaited_once()
    for d, field in zip(
        drafts,
        ["currency", "date", "amount", "amount", "payerEmail", "splitMemberEmails"],
        strict=True,
    ):
        assert any(i["field"] == field for i in d["issues"])
    assert {"field": "date", "code": "future_date"} in drafts[1]["issues"]
    result = await run(commit(drafts), deps)
    assert result["status"] == "rejected" and len(result["draftIssues"]) == len(patches)
    adapter.persist_expenses.assert_not_awaited()
    adapter.consume_quota.assert_awaited_once()


@pytest.mark.parametrize("count", [1, 20, 21])
async def test_limits(count):
    deps, adapter, _ = make_setup()
    deps.extract_entry.return_value = {"raw": [RAW] * count}
    result = await run(ANALYZE, deps)
    assert deps.extract_entry.await_count == (2 if count == 1 else 1)
    if count == 1:
        assert result["status"] == "rejected"
        assert result["issues"] == [{"field": "extraction", "code": "invalid"}]
    elif count == 20:
        assert len(result["drafts"]) == 20
    else:
        assert result["issues"] == [{"field": "drafts", "code": "too_many_drafts"}]
    adapter.persist_expense.assert_not_awaited()
    adapter.persist_expenses.assert_not_awaited()


async def test_legacy(setup):
    deps, adapter = setup
    deps.extract_entry.return_value = {"raw": ITEMS}
    result = await invoke(REQUEST, "t", deps)
    deps.extract_entry.assert_awaited_once()
    assert result["issues"] == [{"field": "intent", "code": "unsupported"}]
    adapter.persist_expense.assert_not_awaited()


@pytest.mark.parametrize(
    "items,single",
    [
        (None, None),
        ([], None),
        ({}, None),
        ([RAW], None),
        ([1, RAW], None),
        ([RAW, {}], None),
        (ITEMS, RAW),
    ],
)
async def test_malformed_retry(setup, items, single):
    deps, adapter = setup
    bodies = []
    async with gemini(bodies, envelope(items, single), envelope(ITEMS)) as client:
        deps.extract_entry = Provider(client, "synthetic")
        assert (await run(ANALYZE, deps))["status"] == "drafts"
    assert len(bodies) == 2
    assert "tools" in bodies[0]
    assert "responseFormat" in bodies[1]["generationConfig"]
    adapter.consume_quota.assert_awaited_once()


async def test_history_ignored(setup):
    deps, adapter = setup
    adapter.find_recent_household_splits = AsyncMock(
        return_value=[row(shares={"a@example.test": 70, "b@example.test": 30})]
    )
    async with gemini(
        [], function_response(), envelope([{**raw(), "shares": None}] * 2)
    ) as client:
        deps.extract_entry = Provider(client, "synthetic")
        result = await run({**ANALYZE, "text": TEXT}, deps)
    adapter.find_recent_household_splits.assert_awaited_once()
    assert all(
        d["shares"] == {"a@example.test": 50, "b@example.test": 50}
        for d in result["drafts"]
    )


async def test_stream(setup):
    deps, _ = setup
    bodies = []
    text = envelope(ITEMS)
    cut = text.index("meals")
    async with gemini(bodies, frame(text[:cut]) + frame(text[cut:], "STOP")) as client:
        deltas = []

        async def on_delta(chunk):
            deltas.append(chunk)

        result = await Provider(client, "synthetic").stream(
            ANALYZE["text"], CONTEXT, on_delta
        )
    assert len(bodies) == 1
    assert deltas == ["two ", "meals"]
    assert len(result["raw"]) == 2
    # V3 text analyze offers create_scheduled_expense via with_tool (no analysis_delta).
    bodies_v3 = []
    async with gemini(bodies_v3, envelope(ITEMS)) as client:
        deps.extract_entry = Provider(client, "synthetic")
        deps.stream_entry = deps.extract_entry.stream
        response = await client_response(
            deps,
            json=ANALYZE,
            headers={
                "Authorization": "Bearer t",
                "Accept": "text/event-stream; semantic-version=3",
            },
        )
    assert len(bodies_v3) == 1
    assert "event: analysis_delta" not in response.text
    assert '"status":"drafts"' in response.text


async def test_revise_text_drafts_without_images():
    from fakes_v3 import raw_draft

    deps, adapter, store = make_setup()
    deps.extract_entry.return_value = {"raw": ITEMS}
    drafts = (await run(ANALYZE, deps))["drafts"]
    deps.extract_entry.assert_awaited_once()
    revised = []
    for draft in drafts:
        item = raw_draft()
        item["draftId"] = draft["draftId"]
        item["note"]["value"] = draft["note"]["value"]
        item["amount"]["value"] = draft["amount"]["value"]
        revised.append(item)
    revised[0]["amount"]["value"] = 65
    deps.extract_drafts.return_value["raw"]["drafts"] = revised
    result = await run({**commit(drafts), "action": "revise", "text": "早餐改65"}, deps)
    assert [d["amount"]["value"] for d in result["drafts"]] == [65, 120]
    assert adapter.consume_quota.await_count == 2
    adapter.persist_expenses.assert_not_awaited()
    assert store.calls == []


@pytest.mark.parametrize("with_history", [False, True])
async def test_malformed_items_reach_graph(with_history, setup):
    deps, adapter = setup
    adapter.find_recent_household_splits = AsyncMock(return_value=[row()])
    bodies = []
    responses = [function_response()] if with_history else []
    # Tool loop: without history, 2 loop calls + 1 validation retry = 3 calls;
    # with history, 3 loop calls (history -> malformed -> final) hit the 3-call bound
    # so validation retry is skipped.
    extra = (
        [envelope([RAW]), envelope([RAW])] if with_history else [envelope([RAW])] * 3
    )
    async with gemini(bodies, *responses, *extra) as client:
        deps.extract_entry = Provider(client, "synthetic")
        deps.stream_entry = deps.extract_entry.stream
        request = {**ANALYZE, "text": TEXT} if with_history else ANALYZE
        result = await run(request, deps, on_analysis=AsyncMock())
    adapter.persist_expense.assert_not_awaited()
    assert result["issues"] == [{"field": "extraction", "code": "invalid"}]
    assert len(bodies) == 3
    if not with_history:
        assert_retry(bodies, deps, "with_tool", repeated=True)


@pytest.mark.parametrize("mode", ["call", "whole", "fragmented"])
@pytest.mark.parametrize(
    "text,retryable",
    [
        (envelope(12), True),
        (envelope(12.34), True),
        (envelope([], 12), True),
        (envelope([RAW]), True),
        (envelope([{}, {}]), True),
        ('{"analysis":"ok","extraction":12}', False),
        ('{"analysis":"ok","extraction":null}', False),
        ('{"analysis":"","extraction":null,"items":12}', False),
        ('{"analysis":"ok","extraction":null,"items":12,"extra":1}', False),
    ],
)
async def test_malformed_parity(mode, text, retryable):
    bodies = []
    response = text
    if mode == "fragmented":
        response = b"".join(frame(c) for c in text[:-1]) + frame(text[-1], "STOP")
    async with gemini(bodies, response) as client:
        provider = Provider(client, "synthetic")
        call = (
            provider("test", CONTEXT)
            if mode == "call"
            else provider.stream("test", CONTEXT, AsyncMock())
        )
        if retryable:
            assert (await call)["extractionSchemaInvalid"] is True
        else:
            with pytest.raises(SemanticError) as exc:
                await call
            assert (exc.value.status, exc.value.code) == (502, "provider_invalid")
    assert len(bodies) == 1


@pytest.mark.parametrize(
    "patch,field,code",
    [
        ({"unsupportedReason": "refund"}, "amount", "invalid"),
        *[
            (patch, field, code)
            for sentinel, code in [
                ("__unknown__", "unknown_member"),
                ("__ambiguous__", "ambiguous_member"),
            ]
            for patch, field in [
                ({"payerId": sentinel}, "payerEmail"),
                (
                    {"scope": "household", "splitMemberIds": ["a", sentinel]},
                    "splitMemberEmails",
                ),
            ]
        ],
    ],
)
async def test_specific_issue_blocks_commit(patch, field, code):
    deps, adapter, _ = make_setup()
    deps.extract_entry.return_value = {"raw": [RAW, {**RAW, **patch}]}
    drafts = (await run(ANALYZE, deps))["drafts"]
    deps.extract_entry.assert_awaited_once()
    draft = drafts[1]
    assert draft[field]["value"] is None
    assert draft[field]["source"] == "text"
    assert {"field": field, "code": code} in draft["issues"]
    assert (await run(commit(drafts), deps))["status"] == "rejected"
    adapter.persist_expenses.assert_not_awaited()
