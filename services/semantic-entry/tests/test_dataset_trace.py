"""Tests for Issue #149 eval-ready root trace conversion and runner evalContext."""

from __future__ import annotations

import asyncio
import json
import math
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from conftest import RAW, REQUEST, REQUEST_ID, ROW
from fakes_v3 import IMAGE_REQUEST, client_draft, make_setup
from langfuse.api.commons.types.dataset_status import DatasetStatus
from test_eval_langfuse import FakeDatasetItem, FakeLangfuseClient
from test_tracing import capture as capture

from semantic_entry import tracing
from semantic_entry.conversation_io import messages
from semantic_entry.dataset_trace import build_dataset_trace
from semantic_entry.eval_langfuse import (
    _dataset_case,
    _InvalidItem,
    _read_dataset,
    main,
)
from semantic_entry.evaluation import COMMON, DERIVED, score_case
from semantic_entry.normalize import normalize_extraction
from semantic_entry.server import create_app

POST = "/semantic-entry"
INPUT_ATTR = "langfuse.observation.input"
OUTPUT_ATTR = "langfuse.observation.output"
META_PREFIX = "langfuse.observation.metadata."

REAL_CAT_FOOD = "aaaaaaaa-1111-4111-8111-111111111111"
REAL_CAT_DINNER = "bbbbbbbb-2222-4222-8222-222222222222"
REAL_CAT_OTHER = "cccccccc-3333-4333-8333-333333333333"
REAL_EXPENSE_ID = "dddddddd-4444-4444-8444-444444444444"


def _real_context(
    *,
    today: str = "2026-03-02",
    reference_date: str = "2026-03-02",
    current: str = "alice@real-household.org",
    members: list[dict[str, str]] | None = None,
    categories: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "today": today,
        "referenceDate": reference_date,
        "currentUserEmail": current,
        "members": members
        if members is not None
        else [
            {
                "id": "member-0",
                "email": "bob@real-household.org",
                "name": "bob@real-household.org",
            },
            {
                "id": "member-1",
                "email": "alice@real-household.org",
                "name": "王真實姓名",
            },
        ],
        "categories": categories
        if categories is not None
        else [
            {"id": REAL_CAT_FOOD, "name": "餐飲"},
            {"id": REAL_CAT_DINNER, "name": "晚餐"},
        ],
    }


def _real_row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": REAL_EXPENSE_ID,
        "note": "午餐",
        "amount": 385,
        "currency": "TWD",
        "ts": "2026-03-01T16:00:00+00:00",
        "payer_email": "alice@real-household.org",
        "scope": "personal",
        "shares_json": {"alice@real-household.org": 385},
        "category_id": REAL_CAT_FOOD,
        "is_settled": True,
        "meta": "",
        "created_at": "2026-03-02T00:00:00Z",
        "updated_at": "2026-03-02T00:00:00Z",
    }
    base.update(overrides)
    return base


def _inputs_for(
    request: dict[str, Any], result: dict[str, Any], context: dict[str, Any]
) -> list[dict[str, Any]]:
    cats = {c["id"]: c["name"] for c in context.get("categories", [])}
    inputs, _ = messages(request, result, cats)
    return inputs


def _root_metadata(span: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    for key, value in span.attributes.items():
        if key.startswith(META_PREFIX):
            short = key[len(META_PREFIX) :]
            meta[short] = json.loads(value) if isinstance(value, str) else value
    return meta


# --- 1. Table-driven unit tests for build_dataset_trace ---


@pytest.mark.parametrize(
    ("name", "result_factory", "expected_status"),
    [
        (
            "created_legacy",
            lambda: {"status": "created", "expense": _real_row(), "replayed": False},
            "valid",
        ),
        (
            "created_v3_single",
            lambda: {
                "status": "created",
                "expenses": [_real_row()],
                "replayed": False,
            },
            "valid",
        ),
        (
            "created_replay",
            lambda: {
                "status": "created",
                "expenses": [_real_row()],
                "replayed": True,
            },
            "valid",
        ),
        (
            "scheduled_one_time",
            lambda: {
                "status": "scheduled_created",
                "scheduledExpense": {
                    "id": REAL_EXPENSE_ID,
                    "owner_email": "alice@real-household.org",
                    "note": "訂金",
                    "amount": 3000.0,
                    "currency": "TWD",
                    "scope": "personal",
                    "category_id": REAL_CAT_DINNER,
                    "payer_email": "alice@real-household.org",
                    "shares_json": {"alice@real-household.org": 3000.0},
                    "kind": "one_time",
                    "scheduled_for": "2026-03-04T16:00:00+00:00",
                    "recurrence_rule": None,
                    "recurrence_weekday": None,
                    "recurrence_month_day": None,
                },
                "replayed": False,
            },
            "scheduled_created",
        ),
        (
            "scheduled_recurring_weekly",
            lambda: {
                "status": "scheduled_created",
                "scheduledExpense": {
                    "id": REAL_EXPENSE_ID,
                    "owner_email": "alice@real-household.org",
                    "note": "公車",
                    "amount": 60,
                    "currency": "TWD",
                    "scope": "personal",
                    "category_id": None,
                    "payer_email": "alice@real-household.org",
                    "shares_json": {"alice@real-household.org": 60},
                    "kind": "recurring",
                    "scheduled_for": "2026-03-05T00:00:00+08:00",
                    "recurrence_rule": "weekly",
                    "recurrence_weekday": 3,
                    "recurrence_month_day": None,
                },
            },
            "scheduled_created",
        ),
        (
            "scheduled_recurring_monthly",
            lambda: {
                "status": "scheduled_created",
                "scheduledExpense": {
                    "id": REAL_EXPENSE_ID,
                    "owner_email": "alice@real-household.org",
                    "note": "房租",
                    "amount": 15000,
                    "currency": "TWD",
                    "scope": "household",
                    "category_id": REAL_CAT_FOOD,
                    "payer_email": "alice@real-household.org",
                    "shares_json": {
                        "alice@real-household.org": 7500,
                        "bob@real-household.org": 7500,
                    },
                    "kind": "recurring",
                    "scheduled_for": "2026-03-15T00:00:00+08:00",
                    "recurrence_rule": "monthly",
                    "recurrence_weekday": None,
                    "recurrence_month_day": 15,
                },
            },
            "scheduled_created",
        ),
        (
            "needs_input",
            lambda: {
                "status": "needs_input",
                "question": "哪一天？",
                "options": [{"id": "opt1", "label": "今天"}],
                "issues": [{"field": "date", "code": "missing"}],
            },
            "needs_input",
        ),
        (
            "rejected_merged_issues",
            lambda: {
                "status": "rejected",
                "issues": [{"field": "date", "code": "future_date"}],
                "draftIssues": [
                    {
                        "draftId": "d1",
                        "issues": [{"field": "amount", "code": "invalid"}],
                    }
                ],
            },
            "rejected",
        ),
        (
            "reply_non_empty",
            lambda: {"status": "reply", "reply": "請輸入金額與項目"},
            "reply",
        ),
    ],
)
def test_supported_statuses(
    name: str, result_factory: Any, expected_status: str
) -> None:
    ctx = _real_context()
    req = {"requestId": REQUEST_ID, "action": "analyze", "text": "測試100"}
    res = result_factory()
    req_copy, res_copy, ctx_copy = deepcopy(req), deepcopy(res), deepcopy(ctx)
    inputs = _inputs_for(req, res, ctx)

    converted = build_dataset_trace(req, res, ctx, inputs)
    assert converted is not None, name
    output, meta = converted
    assert output["status"] == expected_status
    assert set(output) <= {
        "status",
        "fields",
        "noteContains",
        "issues",
        "replyContainsAnyPerGroup",
    }
    assert meta["referenceDate"] == "2026-03-02"
    assert "today" not in meta
    assert meta["evalContext"]["currentUserEmail"] == "a@example.test"
    assert [m["email"] for m in meta["evalContext"]["members"]] == [
        "a@example.test",
        "b@example.test",
    ]
    if expected_status == "valid":
        assert set(output["fields"]) <= set(COMMON + DERIVED)
        assert output["fields"]["ts"] == "2026-03-01T16:00:00.000Z"
        assert output["fields"]["category_id"] == "00000001-1111-4111-8111-111111111111"
        assert output["noteContains"] == ["午餐"]
    elif expected_status == "scheduled_created":
        assert "id" not in output["fields"]
        assert "owner_email" not in output["fields"]
        assert "payer_email" not in output["fields"]
        assert "shares_json" not in output["fields"]
        if name == "scheduled_one_time":
            assert output["fields"]["amount"] == 3000
            assert type(output["fields"]["amount"]) is int
            assert output["fields"]["scheduled_for"] == "2026-03-05T00:00:00+08:00"
            assert (
                output["fields"]["category_id"]
                == "00000005-1111-4111-8111-111111111111"
            )
            assert "recurrence_rule" not in output["fields"]
        elif name == "scheduled_recurring_weekly":
            assert output["fields"]["category_id"] is None
            assert output["fields"]["recurrence_rule"] == "weekly"
            assert output["fields"]["recurrence_weekday"] == 3
        else:
            assert output["fields"]["recurrence_rule"] == "monthly"
            assert output["fields"]["recurrence_month_day"] == 15
    elif expected_status == "needs_input":
        assert output == {"status": "needs_input"}
    elif expected_status == "rejected":
        assert output == {
            "status": "rejected",
            "issues": [
                {"field": "date", "code": "future_date"},
                {"field": "amount", "code": "invalid"},
            ],
        }
    elif expected_status == "reply":
        assert output == {
            "status": "reply",
            "replyContainsAnyPerGroup": [["請輸入金額與項目"]],
        }
    # Inputs never mutated
    assert req == req_copy and res == res_copy and ctx == ctx_copy

    # Verify runner (_read_dataset -> _dataset_case -> _scorable) accepts every supported status
    item = FakeDatasetItem(f"item-{name}", "ds-1", "bank", inputs, output, meta)
    fake_client = FakeLangfuseClient()
    fake_client.datasets["bank"] = {item.id: item}
    cases, _, summary = _read_dataset(fake_client.get_dataset("bank"))
    assert summary == {"validCount": 1, "invalidCount": 0, "invalid": []}, name
    assert len(cases) == 1 and cases[0]["expected"]["status"] == expected_status


def test_complete_draft_converts_to_valid() -> None:
    ctx = _real_context()
    draft = {
        "draftId": "33333333-3333-4333-8333-333333333333",
        "status": "complete",
        "issues": [],
        "note": {
            "value": "晚餐",
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "amount": {
            "value": 300,
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "currency": {
            "value": "TWD",
            "state": "recognized",
            "confidence": None,
            "source": "default",
        },
        "date": {
            "value": "2026-03-02",
            "state": "recognized",
            "confidence": None,
            "source": "default",
            "defaulted": None,
        },
        "categoryId": {
            "value": REAL_CAT_DINNER,
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "scope": {
            "value": "household",
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "payerEmail": {
            "value": "bob@real-household.org",
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "splitMemberEmails": {
            "value": ["bob@real-household.org", "alice@real-household.org"],
            "state": "recognized",
            "confidence": 0.9,
            "source": "text",
        },
        "shares": {"bob@real-household.org": 200, "alice@real-household.org": 100},
    }
    req = {
        "requestId": REQUEST_ID,
        "action": "revise",
        "text": "改成300",
        "drafts": [draft],
    }
    res = {"status": "drafts", "drafts": [draft]}
    inputs = _inputs_for(req, res, ctx)
    converted = build_dataset_trace(req, res, ctx, inputs)
    assert converted is not None
    output, meta = converted
    assert output == {
        "status": "valid",
        "fields": {
            "amount": 300,
            "currency": "TWD",
            "scope": "household",
            "category_id": "00000005-1111-4111-8111-111111111111",
            "ts": "2026-03-01T16:00:00.000Z",
            "payer_email": "b@example.test",
            "shares_json": {"b@example.test": 200, "a@example.test": 100},
            "is_settled": False,
        },
        "noteContains": ["晚餐"],
    }
    item = FakeDatasetItem("item-draft", "ds-1", "bank", inputs, output, meta)
    fake_client = FakeLangfuseClient()
    fake_client.datasets["bank"] = {item.id: item}
    cases, _, summary = _read_dataset(fake_client.get_dataset("bank"))
    assert summary == {"validCount": 1, "invalidCount": 0, "invalid": []}
    assert len(cases) == 1 and cases[0]["expected"]["status"] == "valid"


@pytest.mark.parametrize(
    "bad_result",
    [
        {"status": "created", "expenses": [_real_row(), _real_row()]},
        {"status": "created", "expenses": []},
        {"status": "drafts", "drafts": [{"status": "incomplete"}]},
        {
            "status": "drafts",
            "drafts": [{"status": "complete"}, {"status": "complete"}],
        },
        {"status": "rejected", "issues": []},
        {"status": "rejected"},
        {"status": "reply", "reply": "   "},
        {"status": "reply"},
        {"status": "error", "error": {"code": "service_error"}},
    ],
)
def test_unsupported_results_fallback(bad_result: dict[str, Any]) -> None:
    ctx = _real_context()
    req = {"requestId": REQUEST_ID, "action": "analyze", "text": "午餐100"}
    inputs = [{"role": "user", "content": "[analyze] 午餐100"}]
    assert build_dataset_trace(req, bad_result, ctx, inputs) is None


@pytest.mark.parametrize(
    ("amount", "shares", "expected_amount", "expected_shares"),
    [
        (385, {"alice@real-household.org": 385}, 385, {"a@example.test": 385}),
        (385.0, {"alice@real-household.org": 385.0}, 385, {"a@example.test": 385}),
        (
            385,
            {"alice@real-household.org": 385, "bob@real-household.org": 0},
            385,
            {"a@example.test": 385, "b@example.test": 0},
        ),
        (True, {"alice@real-household.org": 1}, None, None),
        (1, {"alice@real-household.org": True}, None, None),
        (math.nan, {"alice@real-household.org": 1}, None, None),
        (math.inf, {"alice@real-household.org": 1}, None, None),
        (100, {"alice@real-household.org": math.inf}, None, None),
        ("385", {"alice@real-household.org": 385}, None, None),
        (
            385,
            {"alice@real-household.org": 200, "bob@real-household.org": 100},
            None,
            None,
        ),
    ],
)
def test_amounts_and_shares(
    amount: Any,
    shares: dict[str, Any],
    expected_amount: int | None,
    expected_shares: dict[str, int] | None,
) -> None:
    ctx = _real_context()
    req = {"requestId": REQUEST_ID, "text": "午餐385"}
    row = _real_row(amount=amount, shares_json=shares)
    res = {"status": "created", "expense": row}
    inputs = [{"role": "user", "content": "[analyze] 午餐385"}]
    converted = build_dataset_trace(req, res, ctx, inputs)
    if expected_amount is None:
        assert converted is None
    else:
        assert converted is not None
        output, _ = converted
        assert output["fields"]["amount"] == expected_amount
        assert type(output["fields"]["amount"]) is int
        assert output["fields"]["shares_json"] == expected_shares
        assert all(type(v) is int for v in output["fields"]["shares_json"].values())


def test_members_ordering_dedup_and_large_household() -> None:
    members = [
        {"id": f"m{i}", "email": f"user{i}@real.org", "name": f"Real {i}"}
        for i in range(1, 28)
    ]
    # Add duplicate with different case and put current user in the middle
    members.append({"id": "dup", "email": "USER1@REAL.ORG", "name": "Dup"})
    ctx = _real_context(
        current="user10@real.org",
        members=members,
    )
    row = _real_row(
        payer_email="user1@real.org",
        scope="household",
        is_settled=False,
        amount=100,
        shares_json={"user1@real.org": 60, "user27@real.org": 40},
    )
    req = {"requestId": REQUEST_ID, "text": "聚餐100"}
    res = {"status": "created", "expense": row}
    converted = build_dataset_trace(
        req, res, ctx, [{"role": "user", "content": "[analyze] 聚餐100"}]
    )
    assert converted is not None
    output, meta = converted
    synth_members = meta["evalContext"]["members"]
    assert len(synth_members) == 27
    # Current user is always a@example.test (小安)
    assert synth_members[0] == {"id": "a", "email": "a@example.test", "name": "小安"}
    assert synth_members[1] == {"id": "b", "email": "b@example.test", "name": "小美"}
    assert synth_members[2] == {"id": "c", "email": "c@example.test", "name": "小明"}
    assert synth_members[3] == {"id": "d", "email": "d@example.test", "name": "成員4"}
    assert synth_members[25] == {"id": "z", "email": "z@example.test", "name": "成員26"}
    assert synth_members[26] == {
        "id": "member27",
        "email": "member27@example.test",
        "name": "成員27",
    }
    assert output["fields"]["payer_email"] == "b@example.test"
    assert output["fields"]["shares_json"] == {
        "b@example.test": 60,
        "member27@example.test": 40,
    }


def test_categories_standard_custom_and_duplicate_names() -> None:
    id1 = "11111111-1111-4111-8111-111111111111"
    id2 = "22222222-2222-4222-8222-222222222222"
    id3 = "33333333-3333-4333-8333-333333333333"
    id4 = "44444444-4444-4444-8444-444444444444"
    id5 = "55555555-5555-4555-8555-555555555555"
    ctx = _real_context(
        categories=[
            {"id": id1, "name": "交通"},  # unique standard -> 00000002
            {"id": id2, "name": "餐飲"},  # duplicate standard -> 00000005
            {"id": id3, "name": "餐飲"},  # duplicate standard -> 00000006
            {"id": id4, "name": "晚餐"},  # custom -> 00000007
            {"id": id5, "name": "晚餐"},  # duplicate custom -> 00000008
        ]
    )
    row = _real_row(category_id=id3)
    converted = build_dataset_trace(
        {"requestId": REQUEST_ID, "text": "餐費385"},
        {"status": "created", "expense": row},
        ctx,
        [{"role": "user", "content": "[analyze] 餐費385"}],
    )
    assert converted is not None
    output, meta = converted
    cats = meta["evalContext"]["categories"]
    assert cats == [
        {"id": "00000002-1111-4111-8111-111111111111", "name": "交通"},
        {"id": "00000005-1111-4111-8111-111111111111", "name": "餐飲"},
        {"id": "00000006-1111-4111-8111-111111111111", "name": "餐飲"},
        {"id": "00000007-1111-4111-8111-111111111111", "name": "晚餐"},
        {"id": "00000008-1111-4111-8111-111111111111", "name": "晚餐"},
    ]
    assert output["fields"]["category_id"] == "00000006-1111-4111-8111-111111111111"


def test_unknown_member_or_category_and_empty_category_fallback() -> None:
    ctx = _real_context()
    req = {"requestId": REQUEST_ID, "text": "午餐385"}
    inputs = [{"role": "user", "content": "[analyze] 午餐385"}]
    assert (
        build_dataset_trace(
            req,
            {
                "status": "created",
                "expense": _real_row(payer_email="stranger@real.org"),
            },
            ctx,
            inputs,
        )
        is None
    )
    assert (
        build_dataset_trace(
            req,
            {
                "status": "created",
                "expense": _real_row(
                    category_id="99999999-9999-4999-8999-999999999999"
                ),
            },
            ctx,
            inputs,
        )
        is None
    )
    # Null category_id is allowed and preserved
    res = build_dataset_trace(
        req, {"status": "created", "expense": _real_row(category_id=None)}, ctx, inputs
    )
    assert res is not None and res[0]["fields"]["category_id"] is None
    # Empty category name -> fallback
    bad_ctx = _real_context(categories=[{"id": REAL_CAT_FOOD, "name": "   "}])
    assert (
        build_dataset_trace(
            req, {"status": "created", "expense": _real_row()}, bad_ctx, inputs
        )
        is None
    )


def test_size_and_truncation_rules() -> None:
    ctx = _real_context()
    req = {"requestId": REQUEST_ID, "text": "午餐385"}
    res = {"status": "created", "expense": _real_row()}
    # Truncated input -> fallback
    assert (
        build_dataset_trace(
            req, res, ctx, [{"role": "user", "content": "[analyze] 午餐…[truncated]"}]
        )
        is None
    )
    # Last message without usable text -> fallback
    assert (
        build_dataset_trace(
            req, res, ctx, [{"role": "user", "content": "[analyze]   "}]
        )
        is None
    )
    # Oversized output (>16 KiB) -> fallback
    huge_reply = {"status": "reply", "reply": "回覆" * 6000}
    assert (
        build_dataset_trace(
            req, huge_reply, ctx, [{"role": "user", "content": "[analyze] 問問題"}]
        )
        is None
    )
    # Oversized metadata (>16 KiB) -> fallback
    many_cats = [
        {"id": f"{i:08x}-1111-4111-8111-111111111111", "name": f"分類{i}"}
        for i in range(1, 400)
    ]
    huge_ctx = _real_context(categories=many_cats)
    assert (
        build_dataset_trace(
            req,
            {"status": "needs_input", "question": "q", "options": []},
            huge_ctx,
            [{"role": "user", "content": "[analyze] 午餐"}],
        )
        is None
    )
    # Old summary truncated (e.g. huge question/options) while new needs_input output fits -> succeeds!
    huge_needs_input = {
        "status": "needs_input",
        "question": "問題" * 4000,
        "options": [{"id": "1", "label": "選項" * 2000}],
    }
    inputs, old_outputs = messages(req, huge_needs_input, {})
    assert old_outputs[-1]["content"].endswith("…[truncated]")
    converted = build_dataset_trace(req, huge_needs_input, ctx, inputs)
    assert converted is not None
    assert converted[0] == {"status": "needs_input"}


def test_future_reference_date_falls_back() -> None:
    req = {"requestId": REQUEST_ID, "action": "analyze", "text": "午餐385"}
    res = {"status": "created", "expense": _real_row()}
    inputs = [{"role": "user", "content": "[analyze] 午餐385"}]
    future_ctx = _real_context(today="2026-03-02", reference_date="2026-03-03")
    assert build_dataset_trace(req, res, future_ctx, inputs) is None
    past_ctx = _real_context(today="2026-03-02", reference_date="2026-03-01")
    converted = build_dataset_trace(req, res, past_ctx, inputs)
    assert converted is not None and converted[1]["today"] == "2026-03-02"


@pytest.mark.parametrize(
    ("text", "note", "category_name"),
    [
        ("午餐 @家裡 385", "午餐", "餐飲"),
        ("午餐385", "午餐 @家裡", "餐飲"),
        ("午餐385", "午餐", "餐飲@家裡"),
    ],
)
def test_privacy_check_fallback_on_unredacted_at_token(
    text: str, note: str, category_name: str
) -> None:
    ctx = _real_context(categories=[{"id": REAL_CAT_FOOD, "name": category_name}])
    req = {"requestId": REQUEST_ID, "action": "analyze", "text": text}
    res = {"status": "created", "expense": _real_row(note=note)}
    inputs = _inputs_for(req, res, ctx)
    assert build_dataset_trace(req, res, ctx, inputs) is None


def test_capture_context_preserves_non_dict_entries_and_avoids_aliasing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_LOG_IO", "true")
    # Non-dict member or category must not be silently dropped -> build_dataset_trace fails closed
    for field in ("members", "categories"):
        bad_ctx = _real_context()
        bad_ctx[field].append("not-a-dict")
        with tracing.observe("semantic-entry", client=Mock()) as root:
            tracing.capture_request({"requestId": REQUEST_ID, "text": "午餐385"})
            tracing.capture_context(bad_ctx, "2026-03-02")
            assert root.trace is not None and root.trace.io_context is not None
            assert "not-a-dict" in root.trace.io_context[field]
            assert (
                build_dataset_trace(
                    {"requestId": REQUEST_ID, "action": "analyze", "text": "午餐385"},
                    {"status": "created", "expense": _real_row()},
                    root.trace.io_context,
                    [{"role": "user", "content": "[analyze] 午餐385"}],
                )
                is None
            )

    # Mutating caller context after capture_context must not mutate stored io_context
    src = _real_context()
    with tracing.observe("semantic-entry", client=Mock()) as root:
        tracing.capture_request({"requestId": REQUEST_ID, "text": "午餐385"})
        tracing.capture_context(src, "2026-03-02")
        src["members"][0]["email"] = "mutated@real.org"
        src["members"].append({"id": "x", "email": "x@real.org", "name": "X"})
        src["categories"][0]["name"] = "已修改"
        assert root.trace is not None and root.trace.io_context is not None
        assert len(root.trace.io_context["members"]) == 2
        assert root.trace.io_context["members"][0]["email"] == "bob@real-household.org"
        assert root.trace.io_context["categories"][0]["name"] == "餐飲"


# --- 2 & 4 & 5. End-to-end tracing, streaming, cross-midnight, privacy, SDK -> _read_dataset -> score_case ---


async def _make_client(
    capture: Any,
    monkeypatch: pytest.MonkeyPatch,
    context: dict[str, Any] | None = None,
    raw_override: dict[str, Any] | None = None,
):
    monkeypatch.setenv("LANGFUSE_LOG_IO", "true")
    client, collect = capture
    deps, adapter, store = make_setup()
    if context is not None:
        adapter.load_context = AsyncMock(return_value=deepcopy(context))
        adapter.authenticate = AsyncMock(
            return_value={"id": "real-uid-1", "email": context["currentUserEmail"]}
        )
    if raw_override is not None:
        deps.extract_entry = AsyncMock(
            return_value={
                "raw": raw_override,
                "model": "synthetic",
                "inputTokens": None,
                "outputTokens": None,
            }
        )
    app = create_app(deps)
    app.state.tracing = client
    return app, collect, adapter, deps, store


@pytest.mark.parametrize("stream", [False, True])
async def test_e2e_normal_streaming_and_score_case(
    capture: Any, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    real_ctx = _real_context(today="2026-03-02", reference_date="2026-03-02")
    raw_val = {**RAW, "amount": 385, "categoryId": REAL_CAT_FOOD}
    app, collect, adapter, _, _ = await _make_client(
        capture, monkeypatch, real_ctx, raw_override=raw_val
    )
    row = _real_row(amount=385.0, shares_json={"alice@real-household.org": 385.0})
    adapter.persist_expense = AsyncMock(
        return_value={"expense": row, "replayed": False}
    )
    adapter.persist_expenses = AsyncMock(
        return_value={"expenses": [row], "replayed": False}
    )

    headers = {
        "Authorization": "Bearer auth-secret-canary",
        "Accept": (
            "text/event-stream; semantic-version=3"
            if stream
            else "application/json; semantic-version=3"
        ),
        "X-Semantic-Conversation": str(uuid4()),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as http:
        resp = await http.post(
            POST,
            json={
                "requestId": REQUEST_ID,
                "action": "analyze",
                "text": "今天午餐385",
            },
        )
        assert resp.status_code == 200
        if stream:
            assert "event: result" in resp.text

    spans = collect()
    root = spans[0]
    meta = _root_metadata(root)
    # Existing metadata coexists with new eval metadata after root ends
    assert meta["action"] == "analyze"
    assert meta["result"] == "created"
    assert "requestKey" in meta
    assert meta["referenceDate"] == "2026-03-02"
    assert "today" not in meta
    assert meta["evalContext"]["currentUserEmail"] == "a@example.test"

    # Privacy check across ALL exported spans (including member name that was an email!)
    for span in spans:
        dumped = span.to_json()
        for leak in (
            "alice@real-household.org",
            "bob@real-household.org",
            "王真實姓名",
            REAL_CAT_FOOD,
            REAL_CAT_DINNER,
            REAL_EXPENSE_ID,
            "auth-secret-canary",
        ):
            assert leak not in dumped
        if span is root:
            data = json.loads(dumped)
            attrs = data.get("attributes", {})
            attrs.pop(OUTPUT_ATTR, None)
            attrs.pop(f"{META_PREFIX}evalContext", None)
            assert "@example.test" not in json.dumps(data)
        else:
            assert "@example.test" not in dumped

    # Feed real SDK-exported root directly as an ACTIVE dataset item into _read_dataset + score_case
    item = FakeDatasetItem(
        "item-sdk-1",
        "ds-1",
        "private",
        json.loads(root.attributes[INPUT_ATTR]),
        json.loads(root.attributes[OUTPUT_ATTR]),
        meta,
        status=DatasetStatus.ACTIVE,
    )
    fake_client = FakeLangfuseClient()
    fake_client.datasets["private"] = {item.id: item}
    cases, items, summary = _read_dataset(fake_client.get_dataset("private"))
    assert summary == {"validCount": 1, "invalidCount": 0, "invalid": []}
    assert len(cases) == 1 and len(items) == 1

    # Verify check CLI passes with mock Langfuse client
    assert main(["check", "--dataset-name", "private"], client=fake_client, env={}) == 0

    # Verify score_case gets full marks on the normalized expense using the case's context
    case = cases[0]
    raw_extraction = {
        **RAW,
        "note": "午餐",
        "amount": 385,
        "categoryId": "00000001-1111-4111-8111-111111111111",
    }
    normalized = normalize_extraction(raw_extraction, case["context"])
    scored = score_case(case["expected"], raw_extraction, normalized)
    assert scored["harnessEligible"] is True
    assert scored["harnessFields"] == scored["commonFields"]
    assert scored["derivedFields"] == scored["derivedTotal"]
    assert scored["commonFields"] > 0 and scored["derivedTotal"] > 0


async def test_e2e_cross_midnight_and_runner_restores_both_dates(
    capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_ctx = _real_context(today="2026-03-02", reference_date="2026-03-01")
    raw_val = {**RAW, "amount": 385, "categoryId": REAL_CAT_FOOD}
    app, collect, adapter, _, _ = await _make_client(
        capture, monkeypatch, real_ctx, raw_override=raw_val
    )
    row = _real_row(ts="2026-02-28T16:00:00+00:00")
    adapter.persist_expense = AsyncMock(
        return_value={"expense": row, "replayed": False}
    )
    adapter.persist_expenses = AsyncMock(
        return_value={"expenses": [row], "replayed": False}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={
            "Authorization": "Bearer auth-secret",
            "Accept": "application/json; semantic-version=3",
            "X-Semantic-Conversation": str(uuid4()),
        },
    ) as http:
        resp = await http.post(
            POST,
            json={
                "requestId": REQUEST_ID,
                "action": "analyze",
                "text": "今天午餐385",
                "referenceDate": "2026-03-01",
            },
        )
        assert resp.status_code == 200

    root = collect()[0]
    meta = _root_metadata(root)
    assert meta["referenceDate"] == "2026-03-01"
    assert meta["today"] == "2026-03-02"

    item = FakeDatasetItem(
        "item-midnight",
        "ds-1",
        "private",
        json.loads(root.attributes[INPUT_ATTR]),
        json.loads(root.attributes[OUTPUT_ATTR]),
        meta,
    )
    fake_client = FakeLangfuseClient()
    fake_client.datasets["private"] = {item.id: item}
    cases, _, summary = _read_dataset(fake_client.get_dataset("private"))
    assert summary["validCount"] == 1
    assert cases[0]["context"]["referenceDate"] == "2026-03-01"
    assert cases[0]["context"]["today"] == "2026-03-02"


async def test_e2e_conversion_error_preserves_conversation_io_and_response(
    capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, collect, _, _, _ = await _make_client(capture, monkeypatch)
    monkeypatch.setattr(
        tracing,
        "build_dataset_trace",
        Mock(side_effect=RuntimeError("conversion boom")),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={
            "Authorization": "Bearer auth-secret",
            "Accept": "application/json; semantic-version=3",
            "X-Semantic-Conversation": str(uuid4()),
        },
    ) as http:
        resp = await http.post(POST, json={**REQUEST, "action": "analyze"})
        assert resp.status_code == 200 and resp.json()["status"] == "created"

    spans = collect()
    root = spans[0]
    (gen,) = [s for s in spans if s.name == "conversation-io"]
    assert root.attributes[OUTPUT_ATTR] == gen.attributes[OUTPUT_ATTR]
    assert "referenceDate" not in _root_metadata(root)
    assert all("conversion boom" not in s.to_json() for s in spans)


async def test_e2e_root_span_update_error_preserves_conversation_io_and_response(
    capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from langfuse import LangfuseSpan

    app, collect, _, _, _ = await _make_client(capture, monkeypatch)
    orig_update = LangfuseSpan.update
    io_updates = 0

    def failing_update(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal io_updates
        if "input" in kwargs or "output" in kwargs:
            io_updates += 1
            raise RuntimeError("root update boom")
        return orig_update(self, *args, **kwargs)

    monkeypatch.setattr(LangfuseSpan, "update", failing_update)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={
            "Authorization": "Bearer auth-secret",
            "Accept": "application/json; semantic-version=3",
            "X-Semantic-Conversation": str(uuid4()),
        },
    ) as http:
        resp = await http.post(POST, json={**REQUEST, "action": "analyze"})
        assert resp.status_code == 200 and resp.json()["status"] == "created"

    assert io_updates == 1
    spans = collect()
    root = spans[0]
    (gen,) = [s for s in spans if s.name == "conversation-io"]
    assert INPUT_ATTR not in root.attributes and OUTPUT_ATTR not in root.attributes
    assert INPUT_ATTR in gen.attributes and OUTPUT_ATTR in gen.attributes
    (gen_output,) = json.loads(gen.attributes[OUTPUT_ATTR])
    assert gen_output["role"] == "assistant"
    assert json.loads(gen_output["content"].splitlines()[-1])["status"] == "created"
    assert all("root update boom" not in s.to_json() for s in spans)


async def test_e2e_image_commit_and_cancelled_stream(
    capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, collect, _, _, _ = await _make_client(capture, monkeypatch)
    headers = {
        "Authorization": "Bearer auth-secret",
        "Accept": "application/json; semantic-version=3",
        "X-Semantic-Conversation": str(uuid4()),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as http:
        # Image request -> fallback to old root summary, no eval metadata
        img_resp = await http.post(
            POST,
            json=IMAGE_REQUEST,
            headers={"Accept": "text/event-stream; semantic-version=3"},
        )
        assert "event: result" in img_resp.text
        img_spans = collect()
        img_root = img_spans[0]
        (img_gen,) = [s for s in img_spans if s.name == "conversation-io"]
        assert img_root.attributes[OUTPUT_ATTR] == img_gen.attributes[OUTPUT_ATTR]
        assert "evalContext" not in _root_metadata(img_root)

        # Commit request -> fallback to old root summary, no eval metadata
        commit_resp = await http.post(
            POST,
            json={
                "requestId": REQUEST_ID,
                "action": "commit",
                "drafts": [client_draft()],
            },
        )
        assert commit_resp.status_code == 200
        commit_spans = collect()
        commit_root = commit_spans[0]
        (commit_gen,) = [s for s in commit_spans if s.name == "conversation-io"]
        assert commit_root.attributes[OUTPUT_ATTR] == commit_gen.attributes[OUTPUT_ATTR]
        assert "evalContext" not in _root_metadata(commit_root)

    # Cancelled stream (incomplete response) -> no IO exported
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": POST,
        "raw_path": POST.encode(),
        "query_string": b"",
        "headers": [],
        "app": app,
    }

    async def recv():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.body":
            raise asyncio.CancelledError

    async def partial_app(s, r, send_fn):
        await send_fn({"type": "http.response.start", "status": 200})
        await send_fn(
            {"type": "http.response.body", "body": b"part", "more_body": True}
        )

    wrapped = tracing.TraceRequests(partial_app)
    with pytest.raises(asyncio.CancelledError):
        await wrapped(scope, recv, send)
    cancelled_spans = collect()
    assert all(
        s.name != "conversation-io" and OUTPUT_ATTR not in s.attributes
        for s in cancelled_spans
    )


@pytest.mark.parametrize(
    ("tracing_enabled", "log_io"),
    [("false", "true"), ("true", "false"), ("true", None)],
)
def test_metadata_only_mode_does_not_store_io_context(
    monkeypatch: pytest.MonkeyPatch, tracing_enabled: str, log_io: str | None
) -> None:
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", tracing_enabled)
    if log_io is None:
        monkeypatch.delenv("LANGFUSE_LOG_IO", raising=False)
    else:
        monkeypatch.setenv("LANGFUSE_LOG_IO", log_io)
    with tracing.observe("semantic-entry", client=Mock()) as root:
        tracing.capture_request({"requestId": REQUEST_ID, "text": "午餐100"})
        tracing.capture_context(_real_context(), "2026-03-02")
        assert root.trace is not None
        assert root.trace.io_request is None
        assert root.trace.io_context is None


async def test_e2e_concurrency_isolation(
    capture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGFUSE_LOG_IO", "true")
    client, collect = capture

    ctx_a = _real_context(
        today="2026-03-01",
        reference_date="2026-03-01",
        current="one@alpha.org",
        members=[
            {"id": "m1", "email": "one@alpha.org", "name": "A1"},
            {"id": "m2", "email": "two@alpha.org", "name": "A2"},
        ],
        categories=[{"id": REAL_CAT_FOOD, "name": "早餐"}],
    )
    ctx_b = _real_context(
        today="2026-03-05",
        reference_date="2026-03-04",
        current="first@beta.org",
        members=[
            {"id": "m1", "email": "first@beta.org", "name": "B1"},
            {"id": "m2", "email": "second@beta.org", "name": "B2"},
            {"id": "m3", "email": "third@beta.org", "name": "B3"},
        ],
        categories=[{"id": REAL_CAT_DINNER, "name": "宵夜"}],
    )
    req_id_a = str(uuid4())
    req_id_b = str(uuid4())

    def make_adapter(token: str) -> Mock:
        ctx = ctx_a if token == "tok-a" else ctx_b
        cat_id = ctx["categories"][0]["id"]
        email = ctx["currentUserEmail"]
        amount = 111 if token == "tok-a" else 222
        row = {
            **ROW,
            "amount": amount,
            "payer_email": email,
            "shares_json": {email: amount},
            "category_id": cat_id,
        }
        adapter = Mock()
        adapter.authenticate = AsyncMock(return_value={"id": token, "email": email})

        async def slow_load_context(_user: Any) -> dict[str, Any]:
            await asyncio.sleep(0.02 if token == "tok-a" else 0.01)
            return deepcopy(ctx)

        adapter.load_context = AsyncMock(side_effect=slow_load_context)
        adapter.lookup_completed_v3 = AsyncMock(return_value=None)
        adapter.consume_quota = AsyncMock(return_value=True)
        adapter.persist_expense = AsyncMock(
            return_value={"expense": row, "replayed": False}
        )
        adapter.persist_expenses = AsyncMock(
            return_value={"expenses": [row], "replayed": False}
        )
        return adapter

    async def extract(payload: Any, ctx: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {
            "raw": {
                **RAW,
                "amount": 111 if ctx["currentUserEmail"] == "one@alpha.org" else 222,
                "categoryId": ctx["categories"][0]["id"],
            },
            "model": "synthetic",
            "inputTokens": None,
            "outputTokens": None,
        }

    from semantic_entry.graph import Dependencies

    deps = Dependencies(make_adapter, extract, Mock())
    app = create_app(deps)
    app.state.tracing = client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Accept": "application/json; semantic-version=3"},
    ) as http:
        resp_a, resp_b = await asyncio.gather(
            http.post(
                POST,
                json={"requestId": req_id_a, "action": "analyze", "text": "早餐111"},
                headers={"Authorization": "Bearer tok-a"},
            ),
            http.post(
                POST,
                json={
                    "requestId": req_id_b,
                    "action": "analyze",
                    "text": "宵夜222",
                    "referenceDate": "2026-03-04",
                },
                headers={"Authorization": "Bearer tok-b"},
            ),
        )
        assert resp_a.status_code == 200 and resp_b.status_code == 200

    roots = [s for s in collect() if s.name == "semantic-entry"]
    assert len(roots) == 2
    by_amount = {
        json.loads(r.attributes[OUTPUT_ATTR])["fields"]["amount"]: _root_metadata(r)
        for r in roots
    }
    assert set(by_amount) == {111, 222}
    meta_a = by_amount[111]
    assert meta_a["referenceDate"] == "2026-03-01"
    assert "today" not in meta_a
    assert len(meta_a["evalContext"]["members"]) == 2
    assert meta_a["evalContext"]["categories"][0]["name"] == "早餐"

    meta_b = by_amount[222]
    assert meta_b["referenceDate"] == "2026-03-04"
    assert meta_b["today"] == "2026-03-05"
    assert len(meta_b["evalContext"]["members"]) == 3
    assert meta_b["evalContext"]["categories"][0]["name"] == "宵夜"


# --- 4. Runner _dataset_case / _read_dataset tests for evalContext & metadata.today ---


def _eval_context_two() -> dict[str, Any]:
    return {
        "currentUserEmail": "a@example.test",
        "members": [
            {"id": "a", "email": "a@example.test", "name": "小安"},
            {"id": "b", "email": "b@example.test", "name": "小美"},
        ],
        "categories": [{"id": "00000005-1111-4111-8111-111111111111", "name": "晚餐"}],
    }


def _make_item(
    item_id: str,
    input_val: Any,
    metadata: Any,
    expected: Any = None,
) -> FakeDatasetItem:
    return FakeDatasetItem(
        item_id,
        "ds-1",
        "bank",
        input_val,
        expected
        if expected is not None
        else {"status": "valid", "fields": {"amount": 100}},
        metadata,
    )


def test_runner_eval_context_precedence_json_string_and_dates() -> None:
    meta_ctx = _eval_context_two()
    input_ctx = {
        "currentUserEmail": "a@example.test",
        "members": [{"id": "a", "email": "a@example.test", "name": "小安"}],
        "categories": [{"id": "00000006-1111-4111-8111-111111111111", "name": "咖啡"}],
        "referenceDate": "2026-04-01",
    }
    client = FakeLangfuseClient()
    client.datasets["bank"] = {
        item.id: item
        for item in [
            # 1. Existing item without evalContext -> fixed 3-member synthetic context; metadata.today ignored
            _make_item(
                "legacy",
                [{"role": "user", "content": "[analyze] 午餐100"}],
                {
                    "referenceDate": "2026-03-01",
                    "today": "not-used-without-evalContext",
                },
            ),
            # 2. New item with dict evalContext and cross-midnight today
            _make_item(
                "meta-dict",
                [{"role": "user", "content": "[analyze] 晚餐100"}],
                {
                    "referenceDate": "2026-03-01",
                    "today": "2026-03-02",
                    "evalContext": meta_ctx,
                },
            ),
            # 3. New item with JSON-string evalContext
            _make_item(
                "meta-json-str",
                [{"role": "user", "content": "[analyze] 晚餐100"}],
                {
                    "referenceDate": "2026-03-01",
                    "evalContext": json.dumps(meta_ctx, ensure_ascii=False),
                },
            ),
            # 4. input.context overrides valid metadata.evalContext; input dates win over metadata dates
            _make_item(
                "input-wins",
                {"text": "咖啡100", "context": input_ctx},
                {
                    "referenceDate": "2026-03-01",
                    "today": "2026-03-02",
                    "evalContext": meta_ctx,
                },
            ),
        ]
    }
    cases, _, summary = _read_dataset(client.get_dataset("bank"))
    assert summary == {"validCount": 4, "invalidCount": 0, "invalid": []}
    by_id = {c["id"]: c for c in cases}

    assert len(by_id["legacy"]["context"]["members"]) == 3
    assert by_id["legacy"]["context"]["today"] == "2026-03-01"
    assert by_id["legacy"]["context"]["referenceDate"] == "2026-03-01"

    assert len(by_id["meta-dict"]["context"]["members"]) == 2
    assert by_id["meta-dict"]["context"]["categories"][0]["name"] == "晚餐"
    assert by_id["meta-dict"]["context"]["referenceDate"] == "2026-03-01"
    assert by_id["meta-dict"]["context"]["today"] == "2026-03-02"

    assert len(by_id["meta-json-str"]["context"]["members"]) == 2
    assert by_id["meta-json-str"]["context"]["today"] == "2026-03-01"

    assert len(by_id["input-wins"]["context"]["members"]) == 1
    assert by_id["input-wins"]["context"]["categories"][0]["name"] == "咖啡"
    assert by_id["input-wins"]["context"]["referenceDate"] == "2026-04-01"
    assert by_id["input-wins"]["context"]["today"] == "2026-04-01"


def test_runner_rejects_invalid_eval_context_privacy_and_today() -> None:
    valid_input_ctx = _eval_context_two()
    # JSON string containing escaped real email (\u0040) to test post-decode privacy check
    escaped_email_ctx = json.dumps(
        {
            "currentUserEmail": "a@example.test",
            "members": [
                {"id": "a", "email": "a@example.test", "name": "小安"},
                {"id": "b", "email": "b@example.test", "name": "leak@gmail.com"},
            ],
            "categories": [],
        }
    ).replace("@gmail.com", "\\u0040gmail.com")

    client = FakeLangfuseClient()
    client.datasets["bank"] = {
        item.id: item
        for item in [
            # Null evalContext must fail, never fall back to fixed context
            _make_item(
                "null-ctx",
                [{"role": "user", "content": "[analyze] 午餐100"}],
                {"referenceDate": "2026-03-01", "evalContext": None},
            ),
            # Invalid evalContext even when overridden by valid input.context
            _make_item(
                "bad-meta-with-input-ctx",
                {"text": "午餐100", "context": valid_input_ctx},
                {"referenceDate": "2026-03-01", "evalContext": {"members": []}},
            ),
            # Non-example.test email inside evalContext
            _make_item(
                "real-email-ctx",
                [{"role": "user", "content": "[analyze] 午餐100"}],
                {
                    "referenceDate": "2026-03-01",
                    "evalContext": {
                        "currentUserEmail": "user@real.org",
                        "members": [
                            {"id": "a", "email": "user@real.org", "name": "小安"}
                        ],
                        "categories": [],
                    },
                },
            ),
            # Escaped non-example.test email inside JSON-string evalContext
            _make_item(
                "escaped-email-ctx",
                [{"role": "user", "content": "[analyze] 午餐100"}],
                {"referenceDate": "2026-03-01", "evalContext": escaped_email_ctx},
            ),
            # Invalid metadata.today with valid evalContext
            _make_item(
                "bad-meta-today",
                [{"role": "user", "content": "[analyze] 午餐100"}],
                {
                    "referenceDate": "2026-03-01",
                    "today": "2026-99-99",
                    "evalContext": valid_input_ctx,
                },
            ),
        ]
    }
    cases, _, summary = _read_dataset(client.get_dataset("bank"))
    assert cases == []
    assert summary["validCount"] == 0
    assert summary["invalidCount"] == 5
    reasons = {entry["id"]: entry["reason"] for entry in summary["invalid"]}
    assert reasons["null-ctx"] == "invalid evalContext"
    assert reasons["bad-meta-with-input-ctx"] == "invalid evalContext"
    assert reasons["real-email-ctx"] == "privacy violation"
    assert reasons["escaped-email-ctx"] == "privacy violation"
    assert reasons["bad-meta-today"] == "missing or invalid referenceDate/today"
    # Ensure no private content leaks in reasons
    for reason in reasons.values():
        assert "real.org" not in reason
        assert "gmail.com" not in reason
        assert "2026-99-99" not in reason
    assert main(["check", "--dataset-name", "bank"], client=client, env={}) != 0


@pytest.mark.parametrize("encoded", [False, True])
def test_runner_flattened_context_scores_dinner(encoded: bool) -> None:
    context = _eval_context_two()
    context["categories"] = [
        {"id": f"{i:08d}-1111-4111-8111-111111111111", "name": name}
        for i, name in enumerate(("早餐", "午餐", "晚餐"), 5)
    ]
    dinner = context["categories"][2]["id"]
    metadata = {
        "referenceDate": "2026-12-30",
        "scope.version": "5.3.0",
        "resourceAttributes.service.name": "unknown_service:python",
        **{
            f"evalContext.{k}": json.dumps(v) if encoded else v
            for k, v in context.items()
        },
    }
    expected = {
        "status": "valid",
        "fields": {
            "amount": 385,
            "currency": "TWD",
            "scope": "personal",
            "category_id": dinner,
            "ts": "2026-12-29T16:00:00.000Z",
            "payer_email": "a@example.test",
            "shares_json": {"a@example.test": 385},
            "is_settled": True,
        },
        "noteContains": ["鹹酥雞"],
    }
    item = _make_item(
        "flat", [{"role": "user", "content": "[analyze] 鹹酥雞385"}], metadata, expected
    )
    before = json.dumps(metadata)
    case = _dataset_case(item, "flat")
    assert json.dumps(metadata) == before
    assert case["context"] == {
        **context,
        "today": "2026-12-30",
        "referenceDate": "2026-12-30",
    }
    raw = {**RAW, "note": "鹹酥雞", "amount": 385, "categoryId": dinner}
    scored = score_case(
        case["expected"], raw, normalize_extraction(raw, case["context"])
    )
    assert scored["harnessEligible"]
    assert scored["harnessFields"] == scored["commonFields"] > 0
    assert scored["derivedFields"] == scored["derivedTotal"] > 0


@pytest.mark.parametrize("override", [False, True])
def test_runner_flattened_context_validation(override: bool) -> None:
    data: dict[str, Any] = {"text": "晚餐100"}
    if override:
        data["context"] = _eval_context_two()
    metadata: dict[str, Any] = {"referenceDate": "2026-12-30"}
    for key, value in _eval_context_two().items():
        metadata[f"evalContext.{key}"] = value
    for patch, reason in [
        ({"evalContext.members": None}, "invalid evalContext"),
        (
            {"evalContext.categories": [{"id": 1, "name": "晚餐"}]},
            "invalid evalContext",
        ),
        ({"evalContext.categories": "[broken"}, "invalid evalContext"),
        ({"evalContext.extra": "private@example.org"}, "privacy violation"),
        (
            {"evalContext.extra.deep": r'"private\u0040example.org"'},
            "privacy violation",
        ),
    ]:
        with pytest.raises(_InvalidItem) as exc:
            _dataset_case(_make_item("bad", data, {**metadata, **patch}), "bad")
        assert str(exc.value) == reason
    del metadata["evalContext.categories"]
    with pytest.raises(_InvalidItem, match="^invalid evalContext$"):
        _dataset_case(_make_item("partial", data, metadata), "partial")


def test_runner_flattened_context_precedence_and_dates() -> None:
    data: dict[str, Any] = {"text": "晚餐100"}
    metadata: dict[str, Any] = {
        "referenceDate": "2026-12-30",
        "scope.name": "langfuse-sdk",
        "today": "2026-12-31",
    }

    def context() -> dict[str, Any]:
        return _dataset_case(_make_item("dates", data, metadata), "dates")["context"]

    assert len(context()["members"]) == 3
    assert context()["today"] == "2026-12-30"
    metadata.update({f"evalContext.{k}": v for k, v in _eval_context_two().items()})
    metadata["evalContext.extra.deep"] = "kept"
    assert context()["extra.deep"] == "kept"
    assert context()["today"] == "2026-12-31"
    metadata["evalContext.today"] = "bad"
    with pytest.raises(_InvalidItem, match="missing or invalid referenceDate/today"):
        context()
    del metadata["evalContext.today"]
    data["context"] = {**_eval_context_two(), "categories": []}
    assert context()["categories"] == []
    del data["context"]
    for invalid in (None, {}):
        metadata["evalContext"] = invalid
        with pytest.raises(_InvalidItem, match="^invalid evalContext$"):
            context()
    metadata["evalContext"] = {**_eval_context_two(), "categories": []}
    assert context()["categories"] == []
    assert "extra.deep" not in context()
    metadata["evalContext.extra.deep"] = "ignored@example.org"
    with pytest.raises(_InvalidItem, match="^privacy violation$"):
        context()
