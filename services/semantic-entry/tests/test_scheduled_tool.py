"""Comprehensive mocked tests for scheduled expense tool, loop, adapter, and tracing."""

from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import CONTEXT, RAW, REQUEST, REQUEST_ID, ROW

from semantic_entry.capabilities import CAPABILITIES, CAPABILITIES_VERSION
from semantic_entry.contracts import parse_response_v3
from semantic_entry.conversation_io import messages as io_messages
from semantic_entry.draft_provider import DraftProvider
from semantic_entry.errors import SemanticError
from semantic_entry.graph import Dependencies
from semantic_entry.graph_v3 import invoke_v3
from semantic_entry.history_tool import (
    TOOL_NAME,
    TOOL_SCHEMA,
    HistoryTool,
    bounded_tool_loop,
)
from semantic_entry.prompt import (
    PROMPT_VERSION,
    receipt_system_prompt,
    system_prompt,
)
from semantic_entry.provider import Provider
from semantic_entry.scheduled_tool import (
    SCHEDULED_TOOL_NAME,
    SCHEDULED_TOOL_SCHEMA,
    ScheduledExpenseTool,
    compute_scheduled_date,
    validate_scheduled_args,
)
from semantic_entry.server import create_app
from semantic_entry.supabase import SupabaseAdapter
from semantic_entry.tracing import ENUMS, STEPS, observe, record_result

SCHED_ROW = {
    "id": "22222222-2222-4222-8222-222222222222",
    "owner_email": "a@example.test",
    "payer_email": "a@example.test",
    "note": "訂金",
    "amount": 3000,
    "currency": "TWD",
    "scheduled_for": "2026-10-25T00:00:00+08:00",
    "timezone": "Asia/Taipei",
    "scope": "personal",
    "shares_json": {"a@example.test": 3000},
    "category_id": CONTEXT["categories"][0]["id"],
    "kind": "one_time",
    "recurrence_rule": None,
    "recurrence_weekday": None,
    "recurrence_month_day": None,
    "status": "pending",
    "created_expense_id": None,
    "created_at": ROW["created_at"],
    "updated_at": ROW["updated_at"],
}

VALID_ONE_TIME_ARGS = {
    "kind": "one_time",
    "note": "訂金",
    "amount": 3000,
    "currency": "TWD",
    "date": "2026-10-25",
    "recurrenceRule": None,
    "recurrenceWeekday": None,
    "recurrenceMonthDay": None,
    "payerId": None,
    "scope": "personal",
    "splitMemberIds": None,
    "categoryId": CONTEXT["categories"][0]["id"],
    "shares": None,
    "splitRatio": None,
    "splitDifference": None,
    "amountBasis": None,
    "unitAmount": None,
    "participantCount": None,
}

VALID_RECURRING_ARGS = {
    **VALID_ONE_TIME_ARGS,
    "kind": "recurring",
    "note": "房租",
    "amount": 18000,
    "date": None,
    "recurrenceRule": "monthly",
    "recurrenceMonthDay": 5,
}


def gemini_response(parts: list[dict], *, prompt_tokens: int = 10, out_tokens: int = 5):
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
        ],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": out_tokens,
            "thoughtsTokenCount": 0,
        },
    }


def json_part(payload: dict) -> dict:
    return {"text": json.dumps(payload, ensure_ascii=False)}


def fc_part(name: str, args: dict, thought_sig: str | None = None) -> dict:
    part: dict = {"functionCall": {"name": name, "args": args}}
    if thought_sig is not None:
        part["thoughtSignature"] = thought_sig
    return part


def make_client(bodies: list[dict], responses: list[dict]) -> httpx.AsyncClient:
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode()))
        if not queue:
            raise AssertionError("Unexpected extra model call")
        return httpx.Response(200, json=queue.pop(0))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def make_adapter(
    *,
    scheduled_row: dict | None = None,
    replayed: bool = False,
    history_rows: list[dict] | None = None,
):
    adapter = AsyncMock()
    adapter.authenticate.return_value = {"id": "user-a", "email": "a@example.test"}
    adapter.load_context.return_value = deepcopy(CONTEXT)
    adapter.lookup_completed.return_value = None
    adapter.lookup_completed_v3.return_value = None
    adapter.consume_quota.return_value = True
    adapter.find_recent_household_splits.return_value = history_rows or []
    adapter.persist_expense.return_value = {"expense": ROW, "replayed": False}
    adapter.persist_scheduled_expense.return_value = {
        "scheduledExpense": scheduled_row or deepcopy(SCHED_ROW),
        "replayed": replayed,
    }
    return adapter


# --- 1. Date calculation table tests matching /scheduled getScheduledISO ---


@pytest.mark.parametrize(
    "kind,today,date_str,rule,weekday,month_day,expected",
    [
        # one_time: strictly future
        ("one_time", "2026-10-18", "2026-10-19", None, None, None, "2026-10-19"),
        ("one_time", "2026-12-31", "2027-01-01", None, None, None, "2027-01-01"),
        # recurring daily: base = today unless explicit future start date
        ("recurring", "2026-10-18", None, "daily", None, None, "2026-10-18"),
        ("recurring", "2026-10-18", "2026-10-20", "daily", None, None, "2026-10-20"),
        # recurring weekly: 2026-10-18 is Sunday (JS weekday 0)
        ("recurring", "2026-10-18", None, "weekly", 0, None, "2026-10-18"),
        ("recurring", "2026-10-18", None, "weekly", 1, None, "2026-10-19"),
        ("recurring", "2026-10-18", None, "weekly", 6, None, "2026-10-24"),
        # 2026-10-21 is Wednesday (JS weekday 3); asking for Monday (1) -> next Monday 10-26
        ("recurring", "2026-10-21", None, "weekly", 1, None, "2026-10-26"),
        ("recurring", "2026-10-21", None, "weekly", 3, None, "2026-10-21"),
        ("recurring", "2026-10-18", "2026-10-22", "weekly", 0, None, "2026-10-25"),
        # recurring monthly: same month, next month, month-end clamping, year rollover, leap year
        ("recurring", "2026-10-18", None, "monthly", None, 18, "2026-10-18"),
        ("recurring", "2026-10-18", None, "monthly", None, 25, "2026-10-25"),
        ("recurring", "2026-10-18", None, "monthly", None, 5, "2026-11-05"),
        ("recurring", "2026-12-26", None, "monthly", None, 5, "2027-01-05"),
        ("recurring", "2026-01-31", None, "monthly", None, 31, "2026-01-31"),
        ("recurring", "2026-02-01", None, "monthly", None, 31, "2026-02-28"),
        ("recurring", "2028-02-01", None, "monthly", None, 31, "2028-02-29"),
        ("recurring", "2026-03-31", None, "monthly", None, 30, "2026-04-30"),
        ("recurring", "2026-10-18", "2026-11-01", "monthly", None, 5, "2026-11-05"),
    ],
)
def test_compute_scheduled_date_matches_scheduled_page(
    kind, today, date_str, rule, weekday, month_day, expected
):
    actual = compute_scheduled_date(
        kind,
        today,
        date_str=date_str,
        recurrence_rule=rule,
        recurrence_weekday=weekday,
        recurrence_month_day=month_day,
    )
    assert actual.isoformat() == expected


# --- 2. Server-side validation ---


def test_validate_scheduled_args_rejects_owner_and_extra_keys():
    for bad in (
        {**VALID_ONE_TIME_ARGS, "owner_email": "b@example.test"},
        {**VALID_ONE_TIME_ARGS, "ownerEmail": "b@example.test"},
        {**VALID_ONE_TIME_ARGS, "unknownField": 1},
        "not-a-dict",
    ):
        res = validate_scheduled_args(bad, CONTEXT)
        assert res["status"] == "invalid"
        assert {"field": "extraction", "code": "invalid"} in res["issues"]


def test_validate_scheduled_args_uses_server_today_not_reference_date():
    ctx = {**CONTEXT, "today": "2026-10-20", "referenceDate": "2026-10-18"}
    # 2026-10-19 is after referenceDate (10-18) but before server today (10-20) -> not_future!
    res = validate_scheduled_args({**VALID_ONE_TIME_ARGS, "date": "2026-10-19"}, ctx)
    assert res["status"] == "invalid"
    assert {"field": "date", "code": "not_future"} in res["issues"]
    # 2026-10-20 == today -> not_future for one_time
    res_today = validate_scheduled_args(
        {**VALID_ONE_TIME_ARGS, "date": "2026-10-20"}, ctx
    )
    assert res_today["status"] == "invalid"
    assert {"field": "date", "code": "not_future"} in res_today["issues"]
    # 2026-10-21 > today -> valid
    res_tomorrow = validate_scheduled_args(
        {**VALID_ONE_TIME_ARGS, "date": "2026-10-21"}, ctx
    )
    assert res_tomorrow["status"] == "valid"
    assert res_tomorrow["schedule"]["scheduled_for"] == "2026-10-21T00:00:00+08:00"


@pytest.mark.parametrize(
    "patch,expected_issue",
    [
        ({"note": None}, {"field": "note", "code": "missing"}),
        ({"note": "   "}, {"field": "note", "code": "missing"}),
        ({"amount": None}, {"field": "amount", "code": "missing"}),
        ({"amount": 0}, {"field": "amount", "code": "invalid"}),
        ({"amount": 10.5}, {"field": "amount", "code": "invalid"}),
        ({"amount": 10_000_000_000}, {"field": "amount", "code": "invalid"}),
        ({"currency": "USD"}, {"field": "currency", "code": "unsupported"}),
        ({"categoryId": None}, {"field": "categoryId", "code": "missing"}),
        ({"categoryId": "unknown-cat"}, {"field": "categoryId", "code": "invalid"}),
        ({"kind": None}, {"field": "kind", "code": "missing"}),
        ({"kind": "weekly"}, {"field": "kind", "code": "invalid"}),
        ({"date": None}, {"field": "date", "code": "missing"}),
        ({"date": "2026-02-30"}, {"field": "date", "code": "invalid"}),
        ({"date": "2026-03-01"}, {"field": "date", "code": "not_future"}),
        ({"date": "2026-02-28"}, {"field": "date", "code": "not_future"}),
        ({"recurrenceRule": "daily"}, {"field": "recurrenceRule", "code": "invalid"}),
        (
            {"kind": "recurring", "date": None, "recurrenceRule": None},
            {"field": "recurrenceRule", "code": "missing"},
        ),
        (
            {"kind": "recurring", "date": None, "recurrenceRule": "weekly"},
            {"field": "recurrenceWeekday", "code": "missing"},
        ),
        (
            {
                "kind": "recurring",
                "date": None,
                "recurrenceRule": "weekly",
                "recurrenceWeekday": 7,
            },
            {"field": "recurrenceWeekday", "code": "invalid"},
        ),
        (
            {"kind": "recurring", "date": None, "recurrenceRule": "monthly"},
            {"field": "recurrenceMonthDay", "code": "missing"},
        ),
        (
            {
                "kind": "recurring",
                "date": None,
                "recurrenceRule": "monthly",
                "recurrenceMonthDay": 32,
            },
            {"field": "recurrenceMonthDay", "code": "invalid"},
        ),
        (
            {
                "kind": "recurring",
                "date": "2026-02-28",
                "recurrenceRule": "daily",
            },
            {"field": "date", "code": "not_future"},
        ),
        ({"payerId": "nobody"}, {"field": "payerId", "code": "unknown_member"}),
        (
            {"scope": "household", "splitMemberIds": None},
            {"field": "splitMemberIds", "code": "missing"},
        ),
    ],
)
def test_validate_scheduled_args_field_errors(patch, expected_issue):
    res = validate_scheduled_args({**VALID_ONE_TIME_ARGS, **patch}, CONTEXT)
    assert res["status"] == "invalid"
    assert expected_issue in res["issues"]


def test_tool_schemas_use_parameters_json_schema_without_parameters_or_nullable():
    def assert_clean_schema(node):
        if isinstance(node, dict):
            assert "parameters" not in node, f"legacy parameters key found: {node}"
            assert "nullable" not in node, f"OpenAPI nullable key found: {node}"
            if "type" in node:
                assert isinstance(node["type"], str), f"type array found: {node}"
            if "enum" in node:
                assert all(isinstance(v, str) for v in node["enum"]), (
                    f"non-string enum found: {node}"
                )
            for value in node.values():
                assert_clean_schema(value)
        elif isinstance(node, list):
            for item in node:
                assert_clean_schema(item)

    for schema in (TOOL_SCHEMA, SCHEDULED_TOOL_SCHEMA):
        assert "parametersJsonSchema" in schema
        assert_clean_schema(schema)

    assert TOOL_SCHEMA["parametersJsonSchema"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    params = SCHEDULED_TOOL_SCHEMA["parametersJsonSchema"]
    assert params["type"] == "object"
    assert params["additionalProperties"] is False
    assert "required" not in params
    expected_properties = {
        "kind",
        "note",
        "amount",
        "currency",
        "date",
        "recurrenceRule",
        "recurrenceWeekday",
        "recurrenceMonthDay",
        "payerId",
        "scope",
        "splitMemberIds",
        "categoryId",
        "shares",
        "splitRatio",
        "splitDifference",
        "amountBasis",
        "unitAmount",
        "participantCount",
    }
    assert set(params["properties"]) == expected_properties
    assert len(params["properties"]) == 18


def test_validate_scheduled_args_personal_with_split_ratio_or_difference_promotes_to_household():
    # Without splitMemberIds, promoting to household surfaces splitMemberIds/missing
    # rather than silently dropping splitRatio or splitDifference.
    ratio_missing_members = validate_scheduled_args(
        {
            **VALID_ONE_TIME_ARGS,
            "scope": "personal",
            "splitRatio": {"a": 1, "b": 2},
        },
        CONTEXT,
    )
    assert ratio_missing_members["status"] == "invalid"
    assert {"field": "splitMemberIds", "code": "missing"} in ratio_missing_members[
        "issues"
    ]

    diff_missing_members = validate_scheduled_args(
        {
            **VALID_ONE_TIME_ARGS,
            "scope": "personal",
            "splitDifference": 200,
        },
        CONTEXT,
    )
    assert diff_missing_members["status"] == "invalid"
    assert {"field": "splitMemberIds", "code": "missing"} in diff_missing_members[
        "issues"
    ]

    # With splitMemberIds, promoting to household applies the split ratio.
    ratio_valid = validate_scheduled_args(
        {
            **VALID_ONE_TIME_ARGS,
            "scope": "personal",
            "splitMemberIds": ["a", "b"],
            "splitRatio": {"a": 1, "b": 2},
        },
        CONTEXT,
    )
    assert ratio_valid["status"] == "valid"
    assert ratio_valid["schedule"]["scope"] == "household"
    assert ratio_valid["schedule"]["shares_json"] == {
        "a@example.test": 1000,
        "b@example.test": 2000,
    }


def test_validate_scheduled_args_household_equal_and_custom_shares():
    res = validate_scheduled_args(
        {
            **VALID_RECURRING_ARGS,
            "amount": 101,
            "scope": "household",
            "splitMemberIds": ["a", "b"],
        },
        CONTEXT,
    )
    assert res["status"] == "valid"
    assert res["schedule"]["shares_json"] == {
        "a@example.test": 51,
        "b@example.test": 50,
    }


async def test_validate_scheduled_args_and_execute_omitted_keys_match_explicit_none():
    omitted_one_time = {k: v for k, v in VALID_ONE_TIME_ARGS.items() if v is not None}
    res_one_time = validate_scheduled_args(omitted_one_time, CONTEXT)
    assert res_one_time == validate_scheduled_args(VALID_ONE_TIME_ARGS, CONTEXT)
    assert res_one_time["status"] == "valid"

    omitted_recurring = {k: v for k, v in VALID_RECURRING_ARGS.items() if v is not None}
    res_recurring = validate_scheduled_args(omitted_recurring, CONTEXT)
    assert res_recurring == validate_scheduled_args(VALID_RECURRING_ARGS, CONTEXT)
    assert res_recurring["status"] == "valid"

    omitted_missing = {
        k: v for k, v in omitted_one_time.items() if k not in ("amount", "note")
    }
    explicit_none_missing = {**VALID_ONE_TIME_ARGS, "amount": None, "note": None}
    res_missing = validate_scheduled_args(omitted_missing, CONTEXT)
    assert res_missing == validate_scheduled_args(explicit_none_missing, CONTEXT)
    assert res_missing["status"] == "invalid"
    assert {"field": "amount", "code": "missing"} in res_missing["issues"]
    assert {"field": "note", "code": "missing"} in res_missing["issues"]

    persist = AsyncMock(return_value={"scheduledExpense": SCHED_ROW, "replayed": False})
    tool = ScheduledExpenseTool(CONTEXT, persist)
    exec_result = await tool.execute(**omitted_one_time)
    assert exec_result["ok"] is True
    persist.assert_awaited_once()


def test_scheduled_tool_schema_has_no_owner_fields():
    props = SCHEDULED_TOOL_SCHEMA["parametersJsonSchema"]["properties"]
    assert (
        SCHEDULED_TOOL_SCHEMA["parametersJsonSchema"]["additionalProperties"] is False
    )
    for forbidden in (
        "owner_email",
        "ownerEmail",
        "userId",
        "user_id",
        "requestId",
        "request_id",
    ):
        assert forbidden not in props


# --- 3. Bounded loop and graph_v3 integration ---


async def test_v3_text_analyze_direct_json_behaves_as_today():
    bodies: list[dict] = []
    adapter = make_adapter()
    direct = {
        "analysis": "今日午餐",
        "intent": "expense",
        "reply": None,
        "extraction": RAW,
        "items": None,
    }
    async with make_client(bodies, [gemini_response([json_part(direct)])]) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3({**REQUEST, "action": "analyze"}, "tok", deps)
    assert result["status"] == "created"
    assert result["expenses"] == [ROW]
    assert len(bodies) == 1
    declarations = bodies[0]["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in declarations] == [SCHEDULED_TOOL_NAME]
    for decl in declarations:
        assert (
            decl["parametersJsonSchema"]
            == SCHEDULED_TOOL_SCHEMA["parametersJsonSchema"]
        )
        assert "parameters" not in decl
    adapter.persist_scheduled_expense.assert_not_awaited()
    adapter.persist_expense.assert_awaited_once()


async def test_v3_text_analyze_creates_scheduled_expense_and_preserves_thought_sig():
    bodies: list[dict] = []
    adapter = make_adapter()
    persisting_events: list[dict] = []

    async def on_persisting(payload):
        persisting_events.append(payload)

    final_reply = {
        "analysis": "已建立單次排程",
        "intent": "reply",
        "reply": "已建立 10/25 訂金排程。",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        bodies,
        [
            gemini_response(
                [fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS, "sig-123")]
            ),
            gemini_response([json_part(final_reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 要付訂金 3000"},
            "tok",
            deps,
            on_persisting=on_persisting,
        )
    assert result["status"] == "scheduled_created"
    assert result["scheduledExpense"] == SCHED_ROW
    assert result["replayed"] is False
    assert len(persisting_events) == 1
    assert len(bodies) == 2
    assert "tools" not in bodies[1]
    assert "responseFormat" in bodies[1]["generationConfig"]
    # Verify thoughtSignature was preserved in exchange
    model_turn = bodies[1]["contents"][1]
    assert model_turn["parts"][0]["thoughtSignature"] == "sig-123"
    # Verify tool response does not contain emails or raw DB errors
    tool_resp = bodies[1]["contents"][2]["parts"][0]["functionResponse"]["response"]
    assert tool_resp["ok"] is True
    assert "a@example.test" not in json.dumps(tool_resp)


async def test_history_then_scheduled_tool_uses_3_model_calls_and_2_tool_execs():
    bodies: list[dict] = []
    adapter = make_adapter(
        history_rows=[
            {
                "ts": "2026-10-10T00:00:00+08:00",
                "amount": 100,
                "scope": "household",
                "shares_json": {"a@example.test": 60, "b@example.test": 40},
            }
        ]
    )
    final_reply = {
        "analysis": "已建立排程",
        "intent": "reply",
        "reply": "已建立排程。",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        bodies,
        [
            gemini_response([fc_part(TOOL_NAME, {})]),
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS)]),
            gemini_response([json_part(final_reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 3000 跟上次一樣分",
            },
            "tok",
            deps,
        )
    assert result["status"] == "scheduled_created"
    assert len(bodies) == 3
    assert [d["name"] for d in bodies[0]["tools"][0]["functionDeclarations"]] == [
        TOOL_NAME,
        SCHEDULED_TOOL_NAME,
    ]
    assert [d["name"] for d in bodies[1]["tools"][0]["functionDeclarations"]] == [
        SCHEDULED_TOOL_NAME
    ]
    expected_schemas = {
        TOOL_NAME: TOOL_SCHEMA["parametersJsonSchema"],
        SCHEDULED_TOOL_NAME: SCHEDULED_TOOL_SCHEMA["parametersJsonSchema"],
    }
    for body in bodies[:2]:
        for decl in body["tools"][0]["functionDeclarations"]:
            assert decl["parametersJsonSchema"] == expected_schemas[decl["name"]]
            assert "parameters" not in decl
    assert "tools" not in bodies[2]
    adapter.find_recent_household_splits.assert_awaited_once()
    adapter.persist_scheduled_expense.assert_awaited_once()


async def test_validation_failure_converts_reply_to_needs_input_and_respects_history_cap():
    bodies: list[dict] = []
    adapter = make_adapter()
    bad_args = {**VALID_ONE_TIME_ARGS, "date": "2026-03-01"}
    followup = {
        "analysis": "日期不是未來",
        "intent": "reply",
        "reply": "請問要改哪一天？或改記為今天的已發生支出？",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        bodies,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([json_part(followup)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "今天排程訂金 3000"},
            "tok",
            deps,
        )
    assert result["status"] == "needs_input"
    assert "questionId" in result
    assert result["purpose"] == "date"
    assert CONTEXT["today"] in result["question"]
    assert "晚於今天" in result["question"]
    assert "昨天" not in result["question"]
    assert result["issues"] == [{"field": "date", "code": "not_future"}]
    assert result["options"] == []
    assert result["allowFreeText"] is True
    assert parse_response_v3(result) == result
    adapter.persist_scheduled_expense.assert_not_awaited()

    # When history already has 3 turns, return rejected instead of needs_input
    bodies2: list[dict] = []
    async with make_client(
        bodies2,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([json_part(followup)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "今天排程訂金 3000",
                "history": [{"question": "q", "answer": "a"}] * 3,
                "conversationStartedAt": "2026-12-26T03:00:00Z",
            },
            "tok",
            deps,
        )
    assert result2["status"] == "rejected"
    assert result2["issues"] == [{"field": "date", "code": "not_future"}]


async def test_validation_failure_with_unusable_model_reply_uses_fallback_question():
    bodies: list[dict] = []
    adapter = make_adapter()
    bad_args = {**VALID_ONE_TIME_ARGS, "date": None}
    async with make_client(
        bodies,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([{"text": "not json"}]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "下個月訂金 3000"},
            "tok",
            deps,
        )
    assert result["status"] == "needs_input"
    assert "questionId" in result
    assert result["purpose"] == "date"
    assert CONTEXT["today"] in result["question"]
    assert "昨天" not in result["question"]
    assert "已建立" not in result["question"]
    assert result["options"] == []
    assert result["allowFreeText"] is True
    assert parse_response_v3(result) == result


async def test_already_written_still_returns_scheduled_created_if_final_call_violates_bound():
    bodies: list[dict] = []
    adapter = make_adapter()
    async with make_client(
        bodies,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS)]),
            # Model illegally tries to call a tool again on the final call
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
            "tok",
            deps,
        )
    assert result["status"] == "scheduled_created"
    assert result["scheduledExpense"] == SCHED_ROW
    adapter.persist_scheduled_expense.assert_awaited_once()


async def test_model_claiming_creation_without_tool_call_never_returns_scheduled_created():
    bodies: list[dict] = []
    adapter = make_adapter()
    fake_claim = {
        "analysis": "宣稱建立",
        "intent": "reply",
        "reply": "已幫您建立排程！",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        bodies, [gemini_response([json_part(fake_claim)])]
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
            "tok",
            deps,
        )
    assert result["status"] != "scheduled_created"
    adapter.persist_scheduled_expense.assert_not_awaited()


@pytest.mark.parametrize(
    "parts",
    [
        # Two parallel function calls
        [
            fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS),
            fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS),
        ],
        # Unknown tool name
        [fc_part("invented_tool", {})],
        # Non-object args
        [{"functionCall": {"name": SCHEDULED_TOOL_NAME, "args": ["bad"]}}],
    ],
)
async def test_invalid_function_calls_execute_nothing_and_do_not_write(parts):
    persist = AsyncMock()
    scheduled_tool = ScheduledExpenseTool(CONTEXT, persist)

    async def call(final, exchange, declarations=None):
        return {"content": {"parts": parts}}

    res = await bounded_tool_loop(
        call, lambda c: c, None, scheduled_tool=scheduled_tool
    )
    assert res is None
    assert scheduled_tool.calls == 0
    persist.assert_not_awaited()


async def test_per_request_guard_blocks_second_execute_without_calling_rpc():
    persist = AsyncMock(return_value={"scheduledExpense": SCHED_ROW, "replayed": False})
    tool = ScheduledExpenseTool(CONTEXT, persist)
    first = await tool.execute(**VALID_ONE_TIME_ARGS)
    assert first["ok"] is True
    second = await tool.execute(**VALID_ONE_TIME_ARGS)
    assert second == {"ok": False, "written": True}
    persist.assert_awaited_once()

    # Also when first call failed validation
    persist2 = AsyncMock()
    tool2 = ScheduledExpenseTool(CONTEXT, persist2)
    bad = await tool2.execute(**{**VALID_ONE_TIME_ARGS, "amount": None})
    assert bad["ok"] is False and bad["written"] is False
    second2 = await tool2.execute(**VALID_ONE_TIME_ARGS)
    assert second2 == {"ok": False, "written": False}
    persist2.assert_not_awaited()


async def test_image_and_revise_paths_do_not_declare_scheduled_tool():
    # DraftProvider only declares TOOL_SCHEMA (history), never SCHEDULED_TOOL_SCHEMA.
    captured_configs = []

    class FakeModels:
        async def generate_content(self, *, model, contents, config):
            captured_configs.append(config)

            class FakeResp:
                def model_dump(self, **_kwargs):
                    return gemini_response(
                        [
                            json_part(
                                {
                                    "intent": "reply",
                                    "reply": "ok",
                                    "drafts": [],
                                    "nonReceiptImages": [],
                                }
                            )
                        ]
                    )

            return FakeResp()

    class FakeClient:
        aio = type("Aio", (), {"models": FakeModels()})()

    dp = DraftProvider("synthetic", client=FakeClient())
    history_tool = HistoryTool(AsyncMock(return_value=[]))
    await dp.with_tool(
        {
            "mode": "image",
            "text": "跟上次一樣分",
            "history": [],
            "images": [],
            "drafts": [],
        },
        CONTEXT,
        history_tool,
    )
    assert len(captured_configs) == 1
    declarations = captured_configs[0].tools[0].function_declarations
    decls = [d.name for d in declarations]
    assert decls == [TOOL_NAME]
    assert SCHEDULED_TOOL_NAME not in decls
    dumped = declarations[0].model_dump(mode="json", by_alias=True, exclude_none=True)
    assert dumped["parametersJsonSchema"] == TOOL_SCHEMA["parametersJsonSchema"]
    assert "parameters" not in dumped


# --- 4. SupabaseAdapter RPC, lookup, and status GET ---


async def test_adapter_persist_scheduled_expense_and_error_cases():
    responses = [
        httpx.Response(200, json={"scheduledExpense": SCHED_ROW, "replayed": False}),
        httpx.Response(200, json={"scheduledExpense": SCHED_ROW, "replayed": True}),
        httpx.Response(409, json={"code": "PT409", "message": "conflict"}),
        httpx.Response(422, json={"code": "PT422", "message": "invalid"}),
        httpx.Response(404, json={"code": "PGRST202", "message": "not found"}),
        httpx.Response(500, json={"message": "boom"}),
    ]
    requests_seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests_seen.append(req)
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = SupabaseAdapter(
            client, "https://example.supabase.co", "anon-key", {}, "jwt-tok"
        )
        schedule_body = validate_scheduled_args(VALID_ONE_TIME_ARGS, CONTEXT)[
            "schedule"
        ]
        res = await adapter.persist_scheduled_expense(
            REQUEST_ID, "a" * 64, schedule_body
        )
        assert res == {"scheduledExpense": SCHED_ROW, "replayed": False}
        assert (
            requests_seen[0].url.path
            == "/rest/v1/rpc/create_semantic_scheduled_expense"
        )
        assert requests_seen[0].headers["authorization"] == "Bearer jwt-tok"

        replayed = await adapter.persist_scheduled_expense(
            REQUEST_ID, "a" * 64, schedule_body
        )
        assert replayed["replayed"] is True

        with pytest.raises(SemanticError) as conflict:
            await adapter.persist_scheduled_expense(REQUEST_ID, "b" * 64, schedule_body)
        assert conflict.value.status == 409 and conflict.value.code == "conflict"

        with pytest.raises(SemanticError) as rejected:
            await adapter.persist_scheduled_expense(REQUEST_ID, "a" * 64, schedule_body)
        assert rejected.value.status == 422 and rejected.value.code == "rpc_rejected"

        # Missing RPC surfaces 502 database_error (never fallback insert, not uncertain)
        with pytest.raises(SemanticError) as missing_rpc:
            await adapter.persist_scheduled_expense(REQUEST_ID, "a" * 64, schedule_body)
        assert (
            missing_rpc.value.status == 502
            and missing_rpc.value.code == "database_error"
            and missing_rpc.value.uncertain is False
        )

        # 500 during RPC is uncertain
        with pytest.raises(SemanticError) as uncertain:
            await adapter.persist_scheduled_expense(REQUEST_ID, "a" * 64, schedule_body)
        assert (
            uncertain.value.status == 504
            and uncertain.value.code == "persist_uncertain"
            and uncertain.value.uncertain is True
        )


async def test_lookup_completed_and_status_get_for_scheduled_snapshot():
    snapshot = {"scheduled": True, "scheduledExpense": SCHED_ROW}

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"input_hash": "a" * 64, "result": snapshot}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = SupabaseAdapter(
            client, "https://example.supabase.co", "anon-key", {}, "jwt-tok"
        )
        adapter.verified = {"id": "user-a", "email": "a@example.test"}

        # v3 lookup returns scheduledExpense
        v3 = await adapter.lookup_completed_v3(REQUEST_ID, "a" * 64)
        assert v3 == {"scheduledExpense": SCHED_ROW, "replayed": True}

        # legacy single lookup raises 409 unsupported_version
        with pytest.raises(SemanticError) as exc:
            await adapter.lookup_completed(REQUEST_ID, "a" * 64)
        assert exc.value.status == 409 and exc.value.code == "unsupported_version"

    # HTTP GET /semantic-entry/:requestId with v3 Accept returns scheduledExpense
    fake = make_adapter()
    fake.lookup_completed_v3.return_value = {
        "scheduledExpense": SCHED_ROW,
        "replayed": True,
    }
    deps = Dependencies(Mock(return_value=fake), AsyncMock())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(deps)), base_url="http://localhost"
    ) as client:
        resp = await client.get(
            f"/semantic-entry/{REQUEST_ID}",
            headers={
                "Authorization": "Bearer tok",
                "Accept": "application/json; semantic-version=3",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "completed",
        "requestId": REQUEST_ID,
        "scheduledExpense": SCHED_ROW,
        "replayed": True,
    }


# --- 5. Prompt, capabilities, tracing, and conversation_io ---


def test_prompt_and_capabilities_rules():
    assert CAPABILITIES_VERSION == 2
    assert "單次未來與週期排程" in CAPABILITIES
    assert "不支援退款或外幣自動換算" in CAPABILITIES
    assert PROMPT_VERSION == "semantic-entry-v17-scheduled-clarification"
    prompt = system_prompt(CONTEXT)
    assert "create_scheduled_expense" in prompt
    assert (
        "工具參數只填使用者原文與 history 中明確提供的資訊，缺少或不確定的欄位直接省略，不填 null、不猜測。"
        in prompt
    )
    assert "缺少的必要資訊填 null" not in prompt
    assert "只能使用後端提供的 find_recent_household_splits 唯讀查詢" not in prompt
    assert "【排程支出】" in prompt
    for mode in ("image", "revise"):
        receipt_prompt = receipt_system_prompt(CONTEXT, mode)
        assert "【排程支出】" not in receipt_prompt
        assert "create_scheduled_expense" not in receipt_prompt


def test_tracing_and_conversation_io_for_scheduled_created():
    assert "create-scheduled-expense" in STEPS
    assert "scheduled_created" in ENUMS["result"]
    assert observe("create-scheduled-expense", kind="tool") is not None
    record_result("scheduled_created")

    inputs, outputs = io_messages(
        {"action": "analyze", "text": "10/25 訂金 3000"},
        {
            "status": "scheduled_created",
            "requestId": REQUEST_ID,
            "scheduledExpense": SCHED_ROW,
            "replayed": False,
        },
        {CONTEXT["categories"][0]["id"]: "餐飲"},
    )
    rendered = json.dumps({"inputs": inputs, "outputs": outputs}, ensure_ascii=False)
    assert "已建立排程" in rendered
    assert "a@example.test" not in rendered
    assert SCHED_ROW["id"] not in rendered
    assert "member_1" in rendered


# --- 6. Review-fix regressions: H3 duplicate functionResponse, H4 3-call bound, M4 router ---


async def test_history_then_malformed_json_then_final_has_single_function_response():
    bodies: list[dict] = []
    responses = [
        gemini_response([fc_part(TOOL_NAME, {})]),
        gemini_response([{"text": "not valid json"}]),
        gemini_response(
            [
                json_part(
                    {
                        "analysis": "done",
                        "intent": "reply",
                        "reply": "完成",
                        "extraction": None,
                    }
                )
            ]
        ),
    ]
    adapter = make_adapter(
        history_rows=[
            {
                "ts": "2026-03-01T00:00:00Z",
                "amount": 100,
                "scope": "household",
                "shares_json": {"a@example.test": 50, "b@example.test": 50},
            }
        ]
    )
    async with make_client(bodies, responses) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {"requestId": REQUEST_ID, "action": "analyze", "text": "跟上次一樣分"},
            "tok",
            deps,
        )
    assert result["status"] == "reply"
    assert len(bodies) == 3
    fr_parts = [
        p
        for turn in bodies[2]["contents"]
        for p in turn.get("parts", [])
        if "functionResponse" in p
    ]
    assert len(fr_parts) == 1
    assert fr_parts[0]["functionResponse"]["name"] == TOOL_NAME


async def test_scheduled_tool_failure_at_history_cap_does_not_retry_validation():
    bodies: list[dict] = []
    # Retryable issue (categoryId/invalid) at 3-turn history cap must NOT trigger retry_validation.
    bad_args = {**VALID_ONE_TIME_ARGS, "categoryId": "bad-cat"}
    responses = [
        gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
        gemini_response(
            [
                json_part(
                    {
                        "analysis": "ask",
                        "intent": "reply",
                        "reply": "請問分類？",
                        "extraction": None,
                    }
                )
            ]
        ),
    ]
    adapter = make_adapter()
    history = [
        {
            "questionId": f"00000000-0000-4000-8000-00000000000{i}",
            "question": "q",
            "answer": "a",
        }
        for i in range(3)
    ]
    async with make_client(bodies, responses) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {
                "requestId": REQUEST_ID,
                "action": "analyze",
                "text": "10/25 訂金 3000",
                "history": history,
                "conversationStartedAt": "2026-03-01T00:00:00Z",
            },
            "tok",
            deps,
        )
    assert result["status"] == "rejected"
    assert len(bodies) == 2
    adapter.persist_scheduled_expense.assert_not_awaited()


async def test_v3_router_on_skips_system_one_fast_path_but_shadow_stays_unchanged():
    # router_mode="on" with scheduled tool offered skips route_expense and reaches model.
    bodies_on: list[dict] = []
    responses_on = [
        gemini_response([fc_part(SCHEDULED_TOOL_NAME, VALID_ONE_TIME_ARGS)]),
        gemini_response(
            [
                json_part(
                    {
                        "analysis": "ok",
                        "intent": "reply",
                        "reply": "已建立",
                        "extraction": None,
                    }
                )
            ]
        ),
    ]
    adapter_on = make_adapter()
    route_on = AsyncMock(return_value=("matched", {"raw": RAW, "model": "router"}, {}))
    async with make_client(bodies_on, responses_on) as client:
        deps_on = Dependencies(
            Mock(return_value=adapter_on),
            Provider(client, "synthetic"),
            router_mode="on",
            route_expense=route_on,
        )
        result_on = await invoke_v3(
            {"requestId": REQUEST_ID, "action": "analyze", "text": "明天訂金 3000"},
            "tok",
            deps_on,
        )
    assert result_on["status"] == "scheduled_created"
    route_on.assert_not_awaited()
    adapter_on.persist_expense.assert_not_awaited()
    adapter_on.persist_scheduled_expense.assert_awaited_once()

    # router_mode="shadow" remains observation-only and still invokes route_expense.
    bodies_shadow: list[dict] = []
    responses_shadow = [
        gemini_response([json_part({"analysis": "ok", "extraction": RAW})])
    ]
    adapter_shadow = make_adapter()
    route_shadow = AsyncMock(return_value=("no_match", None, {}))
    async with make_client(bodies_shadow, responses_shadow) as client:
        deps_shadow = Dependencies(
            Mock(return_value=adapter_shadow),
            Provider(client, "synthetic"),
            router_mode="shadow",
            route_expense=route_shadow,
        )
        result_shadow = await invoke_v3(
            {"requestId": REQUEST_ID, "action": "analyze", "text": "午餐 851"},
            "tok",
            deps_shadow,
        )
    assert result_shadow["status"] == "created"
    route_shadow.assert_awaited_once()


async def test_persist_expense_scheduled_snapshot_collision_is_certain_409():
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "expense": {"scheduled": True, "scheduledExpense": SCHED_ROW},
                "replayed": True,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = SupabaseAdapter(
            client, "https://db.example.test", "pub-key", {}, "tok"
        )
        with pytest.raises(SemanticError) as exc:
            await adapter.persist_expense(REQUEST_ID, "a" * 64, {"note": "午餐"})
    assert exc.value.status == 409
    assert exc.value.code == "conflict"
    assert exc.value.uncertain is False


# --- 7. Issue #141: Structured scheduled clarification & deterministic answer application ---


def _multi_category_context() -> dict:
    ctx = deepcopy(CONTEXT)
    ctx["categories"] = [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "餐飲"},
        {"id": "22222222-2222-4222-8222-222222222222", "name": "交通"},
    ]
    return ctx


def _option_reply(needs_input: dict, option_index: int = 0) -> dict:
    chosen = needs_input["options"][option_index]
    return {
        "question": needs_input["question"],
        "answer": chosen["label"],
        "questionId": needs_input["questionId"],
        "optionId": chosen["id"],
    }


def _make_scheduled_adapter(context: dict | None = None):
    adapter = make_adapter()
    if context is not None:
        adapter.load_context.return_value = deepcopy(context)
    return adapter


@pytest.mark.parametrize(
    "patch,expected_purpose,expected_option_ids,expected_free_text",
    [
        (
            {"categoryId": None},
            "category",
            [
                "11111111-1111-4111-8111-111111111111",
                "22222222-2222-4222-8222-222222222222",
            ],
            False,
        ),
        ({"payerId": "nobody"}, "payer", ["a", "b"], False),
        (
            {"scope": "household", "splitMemberIds": None},
            "member",
            ["a", "b"],
            False,
        ),
        (
            {"kind": None},
            "kind",
            ["kind:one_time", "kind:recurring"],
            False,
        ),
        (
            {"kind": "recurring", "date": None, "recurrenceRule": None},
            "recurrenceRule",
            ["recurrence:daily", "recurrence:weekly", "recurrence:monthly"],
            False,
        ),
        (
            {
                "kind": "recurring",
                "date": None,
                "recurrenceRule": "weekly",
                "recurrenceWeekday": None,
            },
            "recurrenceWeekday",
            [f"weekday:{i}" for i in range(7)],
            False,
        ),
        (
            {
                "kind": "recurring",
                "date": None,
                "recurrenceRule": "monthly",
                "recurrenceMonthDay": None,
            },
            "recurrenceMonthDay",
            [],
            True,
        ),
        ({"date": None}, "date", [], True),
        ({"date": "2026-03-01"}, "date", [], True),
    ],
)
async def test_scheduled_clarification_questions_and_options(
    patch, expected_purpose, expected_option_ids, expected_free_text
):
    bodies: list[dict] = []
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    bad_args = {**VALID_ONE_TIME_ARGS, **patch}
    reply = {
        "analysis": "資訊不完整",
        "intent": "reply",
        "reply": "需要補充資訊。",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        bodies,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        result = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "排程支出"},
            "tok",
            deps,
        )
    assert result["status"] == "needs_input"
    assert "questionId" in result
    assert result["purpose"] == expected_purpose
    assert [o["id"] for o in result["options"]] == expected_option_ids
    assert result["allowFreeText"] is expected_free_text
    if expected_purpose == "date":
        assert "昨天" not in result["question"]
        assert ctx["today"] in result["question"]
    if expected_purpose == "recurrenceWeekday":
        assert [o["label"] for o in result["options"]] == [
            "週日",
            "週一",
            "週二",
            "週三",
            "週四",
            "週五",
            "週六",
        ]
    assert parse_response_v3(result) == result
    adapter.persist_scheduled_expense.assert_not_awaited()


async def test_scheduled_one_question_per_turn_and_multiturn_resolution():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    incomplete_args = {
        **VALID_ONE_TIME_ARGS,
        "categoryId": None,
        "scope": "household",
        "splitMemberIds": None,
    }
    reply = {
        "analysis": "等待補充",
        "intent": "reply",
        "reply": "請補充。",
        "extraction": None,
        "items": None,
    }

    # Turn 1: missing categoryId + splitMemberIds -> asks identity (splitMemberIds) first.
    bodies1: list[dict] = []
    async with make_client(
        bodies1,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, incomplete_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        turn1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000 平分"},
            "tok",
            deps,
        )
    assert turn1["status"] == "needs_input"
    assert turn1["purpose"] == "member"
    assert [o["id"] for o in turn1["options"]] == ["a", "b"]
    adapter.persist_scheduled_expense.assert_not_awaited()

    # Turn 2: answer splitMemberIds with option "b" -> now asks categoryId buttons.
    history1 = [_option_reply(turn1, 1)]
    bodies2: list[dict] = []
    async with make_client(
        bodies2,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, incomplete_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        turn2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 3000 平分",
                "history": history1,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            deps,
        )
    assert turn2["status"] == "needs_input"
    assert turn2["purpose"] == "category"
    assert [o["id"] for o in turn2["options"]] == [
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    ]
    adapter.persist_scheduled_expense.assert_not_awaited()

    # Turn 3: answer categoryId with option 1 ("交通") -> even if model omits/missets fields,
    # trusted answers override and persist once with chosen category and members.
    history2 = [*history1, _option_reply(turn2, 1)]
    wrong_model_args = {
        **incomplete_args,
        "categoryId": "11111111-1111-4111-8111-111111111111",
        "scope": "personal",
    }
    bodies3: list[dict] = []
    async with make_client(
        bodies3,
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, wrong_model_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        deps = Dependencies(Mock(return_value=adapter), Provider(client, "synthetic"))
        turn3 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 3000 平分",
                "history": history2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            deps,
        )
    assert turn3["status"] == "scheduled_created"
    adapter.persist_scheduled_expense.assert_awaited_once()
    persisted = adapter.persist_scheduled_expense.call_args.args[2]
    assert persisted["category_id"] == "22222222-2222-4222-8222-222222222222"
    assert persisted["scope"] == "household"
    assert persisted["shares_json"] == {
        "a@example.test": 1500,
        "b@example.test": 1500,
    }


async def test_scheduled_multiturn_recurrence_options_apply_deterministically():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    base_args = {
        **VALID_ONE_TIME_ARGS,
        "kind": None,
        "date": None,
        "recurrenceRule": None,
        "recurrenceWeekday": None,
    }
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Turn 1: missing kind -> kind buttons
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, base_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn1["status"] == "needs_input" and turn1["purpose"] == "kind"

    # Turn 2: pick recurring -> recurrenceRule buttons
    h1 = [_option_reply(turn1, 1)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, base_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "訂金 3000",
                "history": h1,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn2["status"] == "needs_input" and turn2["purpose"] == "recurrenceRule"

    # Turn 3: pick weekly -> recurrenceWeekday buttons
    h2 = [*h1, _option_reply(turn2, 1)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, base_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn3 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "訂金 3000",
                "history": h2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn3["status"] == "needs_input" and turn3["purpose"] == "recurrenceWeekday"

    # Turn 4: pick Wednesday (index 3 -> weekday:3) -> scheduled_created
    h3 = [*h2, _option_reply(turn3, 3)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, base_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn4 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "訂金 3000",
                "history": h3,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn4["status"] == "scheduled_created"
    adapter.persist_scheduled_expense.assert_awaited_once()
    persisted = adapter.persist_scheduled_expense.call_args.args[2]
    assert persisted["kind"] == "recurring"
    assert persisted["recurrence_rule"] == "weekly"
    assert persisted["recurrence_weekday"] == 3


@pytest.mark.parametrize("tamper", ["optionId", "questionId", "label"])
async def test_scheduled_forged_option_rejected_without_persisting(tamper):
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    bad_args = {**VALID_ONE_TIME_ARGS, "categoryId": None}
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        first = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert first["status"] == "needs_input" and first["purpose"] == "category"
    turn = _option_reply(first, 0)
    if tamper == "optionId":
        turn["optionId"] = "99999999-9999-4999-8999-999999999999"
    elif tamper == "questionId":
        turn["questionId"] = "00000000-0000-4000-8000-000000000000"
    elif tamper == "label":
        turn["answer"] = "偽造標籤"

    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, bad_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        result = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 3000",
                "history": [turn],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert result["status"] == "rejected"
    assert result["issues"] == [{"field": "history", "code": "invalid"}]
    adapter.persist_scheduled_expense.assert_not_awaited()


async def test_scheduled_category_name_resolution_and_ambiguity():
    # Unique exact match (trim + casefold + NFC) resolves to category id.
    ctx = deepcopy(CONTEXT)
    ctx["categories"] = [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "Caf\u00e9"},
        {"id": "22222222-2222-4222-8222-222222222222", "name": "交通"},
    ]
    res = validate_scheduled_args(
        {**VALID_ONE_TIME_ARGS, "categoryId": "  cafe\u0301  "}, ctx
    )
    assert res["status"] == "valid"
    assert res["schedule"]["category_id"] == "11111111-1111-4111-8111-111111111111"

    # Ambiguous duplicate category names -> invalid -> category buttons.
    dup_ctx = deepcopy(CONTEXT)
    dup_ctx["categories"] = [
        {"id": "11111111-1111-4111-8111-111111111111", "name": "餐飲"},
        {"id": "22222222-2222-4222-8222-222222222222", "name": "餐飲"},
    ]
    adapter = _make_scheduled_adapter(dup_ctx)
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }
    for cat_input in ("餐飲", "不存在分類"):
        async with make_client(
            [],
            [
                gemini_response(
                    [
                        fc_part(
                            SCHEDULED_TOOL_NAME,
                            {**VALID_ONE_TIME_ARGS, "categoryId": cat_input},
                        )
                    ]
                ),
                gemini_response([json_part(reply)]),
            ],
        ) as client:
            result = await invoke_v3(
                {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
                "tok",
                Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
            )
        assert result["status"] == "needs_input"
        assert result["purpose"] == "category"
        assert len(result["options"]) == 2
        assert result["issues"] == [{"field": "categoryId", "code": "invalid"}]
        assert parse_response_v3(result) == result
    adapter.persist_scheduled_expense.assert_not_awaited()


async def test_scheduled_shares_difference_options_and_apply():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    args = {
        **VALID_ONE_TIME_ARGS,
        "amount": 341,
        "scope": "household",
        "splitMemberIds": ["a", "b"],
        "splitDifference": 28,
    }
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        first = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 341 我多 28"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert first["status"] == "needs_input"
    assert first["purpose"] == "split"
    assert [o["id"] for o in first["options"]] == [
        "equal",
        "split:185:156",
        "split:184:157",
        "custom",
    ]
    assert parse_response_v3(first) == first

    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        second = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 341 我多 28",
                "history": [_option_reply(first, 1)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert second["status"] == "scheduled_created"
    adapter.persist_scheduled_expense.assert_awaited_once()
    assert adapter.persist_scheduled_expense.call_args.args[2]["shares_json"] == {
        "a@example.test": 185,
        "b@example.test": 156,
    }


async def test_scheduled_shared_intent_and_single_member_rejection():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }
    other_payer_args = {**VALID_ONE_TIME_ARGS, "payerId": "b", "scope": "personal"}
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, other_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        first = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 乙付訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert first["status"] == "needs_input"
    assert first["purpose"] == "sharedIntent"
    assert [o["id"] for o in first["options"]] == [
        "shared:together",
        "shared:more",
        "shared:personal",
    ]
    assert parse_response_v3(first) == first

    # Choosing shared:personal for another payer rejects cleanly instead of looping.
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, other_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        rejected = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 乙付訂金 3000",
                "history": [_option_reply(first, 2)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert rejected["status"] == "rejected"
    adapter.persist_scheduled_expense.assert_not_awaited()

    # Single-member household context rejects payer/member clarification.
    solo_ctx = _multi_category_context()
    solo_ctx["members"] = [solo_ctx["members"][0]]
    solo_adapter = _make_scheduled_adapter(solo_ctx)
    async with make_client(
        [],
        [
            gemini_response(
                [
                    fc_part(
                        SCHEDULED_TOOL_NAME,
                        {**VALID_ONE_TIME_ARGS, "payerId": "nobody"},
                    )
                ]
            ),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        solo = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
            "tok",
            Dependencies(
                Mock(return_value=solo_adapter), Provider(client, "synthetic")
            ),
        )
    assert solo["status"] == "rejected"
    solo_adapter.persist_scheduled_expense.assert_not_awaited()


async def test_scheduled_custom_shares_option_asks_free_text_then_persists_custom():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    args = {
        **VALID_ONE_TIME_ARGS,
        "amount": 341,
        "scope": "household",
        "splitMemberIds": ["a", "b"],
        "splitDifference": 28,
    }
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Turn 1: shares options include custom
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 341 我多 28"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn1["status"] == "needs_input"
    assert turn1["purpose"] == "split"
    custom_index = [o["id"] for o in turn1["options"]].index("custom")

    # Turn 2: clicking custom asks free-text shares question without persisting equal split
    h1 = [_option_reply(turn1, custom_index)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 341 我多 28",
                "history": h1,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn2["status"] == "needs_input"
    assert turn2["purpose"] == "split"
    assert turn2["options"] == []
    assert turn2["allowFreeText"] is True
    assert {"field": "shares", "code": "custom_required"} in turn2["issues"]
    assert parse_response_v3(turn2) == turn2
    adapter.persist_scheduled_expense.assert_not_awaited()

    # Turn 3: free-text per-person amounts -> persists exact custom shares
    h2 = [
        *h1,
        {
            "question": turn2["question"],
            "answer": "我 200，乙 141",
            "questionId": turn2["questionId"],
        },
    ]
    custom_args = {
        **args,
        "shares": {"a": 200, "b": 141},
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, custom_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn3 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 341 我多 28",
                "history": h2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn3["status"] == "scheduled_created"
    adapter.persist_scheduled_expense.assert_awaited_once()
    assert adapter.persist_scheduled_expense.call_args.args[2]["shares_json"] == {
        "a@example.test": 200,
        "b@example.test": 141,
    }


async def test_scheduled_shared_intent_together_and_more_when_model_omits_payer():
    ctx = _multi_category_context()
    ctx["members"].append(
        {"id": "c", "email": "c@example.test", "name": "丙"},
    )
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }
    other_payer_args = {**VALID_ONE_TIME_ARGS, "payerId": "b", "scope": "personal"}
    omitted_payer_args = {**VALID_ONE_TIME_ARGS, "payerId": None, "scope": "personal"}

    # Turn 1: asks sharedIntent naming 乙
    adapter1 = _make_scheduled_adapter(ctx)
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, other_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        first = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 乙付訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert first["status"] == "needs_input"
    assert first["purpose"] == "sharedIntent"
    assert "乙" in first["question"]

    # Turn 2a: shared:together while model omits payerId -> restores payer b and persists
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, omitted_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        together = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 乙付訂金 3000",
                "history": [_option_reply(first, 0)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert together["status"] == "scheduled_created"
    adapter1.persist_scheduled_expense.assert_awaited_once()
    persisted = adapter1.persist_scheduled_expense.call_args.args[2]
    assert persisted["payer_email"] == "b@example.test"
    assert persisted["scope"] == "household"
    assert persisted["shares_json"] == {
        "a@example.test": 1500,
        "b@example.test": 1500,
    }

    # Turn 2b: shared:more while model omits payerId -> restores payer b and asks split members
    adapter2 = _make_scheduled_adapter(ctx)
    h_more = [_option_reply(first, 1)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, omitted_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        more = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 乙付訂金 3000",
                "history": h_more,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert more["status"] == "needs_input"
    assert more["purpose"] == "member"
    adapter2.persist_scheduled_expense.assert_not_awaited()

    # Turn 3b: pick member c -> persists with payer b and split [b, c]
    h_more2 = [*h_more, _option_reply(more, 2)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, omitted_payer_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        more_done = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 乙付訂金 3000",
                "history": h_more2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert more_done["status"] == "scheduled_created"
    adapter2.persist_scheduled_expense.assert_awaited_once()
    persisted_more = adapter2.persist_scheduled_expense.call_args.args[2]
    assert persisted_more["payer_email"] == "b@example.test"
    assert persisted_more["shares_json"] == {
        "b@example.test": 1500,
        "c@example.test": 1500,
    }


async def test_scheduled_amount_basis_options_changed_amount_and_per_person_without_participants():
    ctx = _multi_category_context()
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Case 1: household with 2 participants, model changes amount to 1000 & omits unitAmount on Turn 2
    adapter1 = _make_scheduled_adapter(ctx)
    turn1_args = {
        **VALID_ONE_TIME_ARGS,
        "amount": None,
        "unitAmount": 500,
        "amountBasis": None,
        "scope": "household",
        "splitMemberIds": ["a", "b"],
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, turn1_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        first = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金每人 500 跟乙"},
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert first["status"] == "needs_input"
    assert first["purpose"] == "amountBasis"
    assert [o["id"] for o in first["options"]] == [
        "amount-basis:per_person",
        "amount-basis:total",
    ]
    assert parse_response_v3(first) == first

    changed_args = {
        **VALID_ONE_TIME_ARGS,
        "amount": 1000,
        "unitAmount": None,
        "amountBasis": None,
        "scope": "household",
        "splitMemberIds": ["a", "b"],
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, changed_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        second = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金每人 500 跟乙",
                "history": [_option_reply(first, 0)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert second["status"] == "scheduled_created"
    adapter1.persist_scheduled_expense.assert_awaited_once()
    assert adapter1.persist_scheduled_expense.call_args.args[2]["amount"] == 1000

    # Case 2: per_person with scope=personal & no participants -> switches to household and asks splitMemberIds
    adapter2 = _make_scheduled_adapter(ctx)
    personal_unit_args = {
        **VALID_ONE_TIME_ARGS,
        "amount": None,
        "unitAmount": 500,
        "amountBasis": None,
        "scope": "personal",
        "splitMemberIds": None,
        "participantCount": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, personal_unit_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        p1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 500"},
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert p1["status"] == "needs_input" and p1["purpose"] == "amountBasis"

    h1 = [_option_reply(p1, 0)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, personal_unit_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        p2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 500",
                "history": h1,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert p2["status"] == "needs_input"
    assert p2["purpose"] == "member"
    adapter2.persist_scheduled_expense.assert_not_awaited()

    h2 = [*h1, _option_reply(p2, 1)]
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, personal_unit_args)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        p3 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 500",
                "history": h2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert p3["status"] == "scheduled_created"
    adapter2.persist_scheduled_expense.assert_awaited_once()
    persisted2 = adapter2.persist_scheduled_expense.call_args.args[2]
    assert persisted2["amount"] == 1000
    assert persisted2["scope"] == "household"
    assert persisted2["shares_json"] == {
        "a@example.test": 500,
        "b@example.test": 500,
    }


async def test_scheduled_recurrence_answers_override_wrong_non_null_model_values():
    ctx = _multi_category_context()
    adapter = _make_scheduled_adapter(ctx)
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Turn 1: missing recurrenceRule -> asks recurrenceRule
    missing_rule = {
        **VALID_ONE_TIME_ARGS,
        "kind": "recurring",
        "date": None,
        "recurrenceRule": None,
        "recurrenceWeekday": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, missing_rule)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "定期訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn1["status"] == "needs_input" and turn1["purpose"] == "recurrenceRule"

    # Turn 2: pick weekly while model wrongly sends kind="one_time" -> overrides to recurring + asks weekday
    h1 = [_option_reply(turn1, 1)]
    wrong_kind = {
        **VALID_ONE_TIME_ARGS,
        "kind": "one_time",
        "date": None,
        "recurrenceRule": None,
        "recurrenceWeekday": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, wrong_kind)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "定期訂金 3000",
                "history": h1,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn2["status"] == "needs_input" and turn2["purpose"] == "recurrenceWeekday"

    # Turn 3: pick Wednesday (weekday:3) while model wrongly sends kind="one_time" & recurrenceRule="daily"
    h2 = [*h1, _option_reply(turn2, 3)]
    wrong_both = {
        **VALID_ONE_TIME_ARGS,
        "kind": "one_time",
        "date": None,
        "recurrenceRule": "daily",
        "recurrenceWeekday": None,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, wrong_both)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        turn3 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "定期訂金 3000",
                "history": h2,
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter), Provider(client, "synthetic")),
        )
    assert turn3["status"] == "scheduled_created"
    adapter.persist_scheduled_expense.assert_awaited_once()
    persisted = adapter.persist_scheduled_expense.call_args.args[2]
    assert persisted["kind"] == "recurring"
    assert persisted["recurrence_rule"] == "weekly"
    assert persisted["recurrence_weekday"] == 3


async def test_scheduled_conflicting_recurrence_fields_remap_and_resolve():
    ctx = _multi_category_context()
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Case 1: kind="one_time" + recurrenceRule="daily" -> asks "kind"; picking one_time clears rule and persists
    adapter1 = _make_scheduled_adapter(ctx)
    conflict_one_time = {**VALID_ONE_TIME_ARGS, "recurrenceRule": "daily"}
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, conflict_one_time)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        q1 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "10/25 訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert q1["status"] == "needs_input"
    assert q1["purpose"] == "kind"
    assert [o["id"] for o in q1["options"]] == ["kind:one_time", "kind:recurring"]
    assert {"field": "recurrenceRule", "code": "invalid"} in q1["issues"]

    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, conflict_one_time)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        r1 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "10/25 訂金 3000",
                "history": [_option_reply(q1, 0)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter1), Provider(client, "synthetic")),
        )
    assert r1["status"] == "scheduled_created"
    adapter1.persist_scheduled_expense.assert_awaited_once()
    assert adapter1.persist_scheduled_expense.call_args.args[2]["kind"] == "one_time"
    assert (
        adapter1.persist_scheduled_expense.call_args.args[2]["recurrence_rule"] is None
    )

    # Case 2: kind="recurring", rule="weekly", weekday=1, monthDay=5 -> asks "recurrenceRule"; picking weekly clears monthDay
    adapter2 = _make_scheduled_adapter(ctx)
    conflict_weekly = {
        **VALID_ONE_TIME_ARGS,
        "kind": "recurring",
        "date": None,
        "recurrenceRule": "weekly",
        "recurrenceWeekday": 1,
        "recurrenceMonthDay": 5,
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, conflict_weekly)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        q2 = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "定期訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert q2["status"] == "needs_input"
    assert q2["purpose"] == "recurrenceRule"
    assert {"field": "recurrenceMonthDay", "code": "invalid"} in q2["issues"]

    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, conflict_weekly)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        r2 = await invoke_v3(
            {
                **REQUEST,
                "action": "analyze",
                "text": "定期訂金 3000",
                "history": [_option_reply(q2, 1)],
                "conversationStartedAt": "2026-03-01T03:00:00Z",
            },
            "tok",
            Dependencies(Mock(return_value=adapter2), Provider(client, "synthetic")),
        )
    assert r2["status"] == "scheduled_created"
    adapter2.persist_scheduled_expense.assert_awaited_once()
    persisted2 = adapter2.persist_scheduled_expense.call_args.args[2]
    assert persisted2["recurrence_rule"] == "weekly"
    assert persisted2["recurrence_weekday"] == 1
    assert persisted2["recurrence_month_day"] is None


async def test_scheduled_recurring_vs_one_time_not_future_wording():
    ctx = _multi_category_context()
    reply = {
        "analysis": "ok",
        "intent": "reply",
        "reply": "ok",
        "extraction": None,
        "items": None,
    }

    # Recurring with past start date -> allows today ("不能早於今天", "今天或未來")
    adapter_rec = _make_scheduled_adapter(ctx)
    past_recurring = {
        **VALID_ONE_TIME_ARGS,
        "kind": "recurring",
        "recurrenceRule": "daily",
        "date": "2026-02-28",
    }
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, past_recurring)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        rec_res = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "從 2/28 開始每天訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter_rec), Provider(client, "synthetic")),
        )
    assert rec_res["status"] == "needs_input"
    assert rec_res["purpose"] == "date"
    assert "不能早於今天" in rec_res["question"]
    assert "今天或未來" in rec_res["question"]
    assert ctx["today"] in rec_res["question"]

    # One-time with today's date -> requires strictly after today ("晚於今天")
    adapter_one = _make_scheduled_adapter(ctx)
    today_one_time = {**VALID_ONE_TIME_ARGS, "date": "2026-03-01"}
    async with make_client(
        [],
        [
            gemini_response([fc_part(SCHEDULED_TOOL_NAME, today_one_time)]),
            gemini_response([json_part(reply)]),
        ],
    ) as client:
        one_res = await invoke_v3(
            {**REQUEST, "action": "analyze", "text": "今天訂金 3000"},
            "tok",
            Dependencies(Mock(return_value=adapter_one), Provider(client, "synthetic")),
        )
    assert one_res["status"] == "needs_input"
    assert one_res["purpose"] == "date"
    assert "晚於今天" in one_res["question"]
    assert ctx["today"] in one_res["question"]
