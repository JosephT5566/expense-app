import hashlib
import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from conftest import CONTEXT, RAW, ROW
from fakes_v3 import raw_draft

from semantic_entry import entry_defaults, normalize
from semantic_entry.drafts import expense_from_draft, normalize_draft
from semantic_entry.mcp_drafts import create_expense_draft

ARGS = dict(note="午餐", amount=851, category=RAW["categoryId"], idempotencyKey="test")
EXPECTED = {
    k: v for k, v in ROW.items() if k not in ("id", "meta", "created_at", "updated_at")
}


def test_shared_defaults():
    assert normalize.resolve_member is entry_defaults.resolve_member
    assert entry_defaults.default_scope(None, shared_intent=True) == "household"
    assert entry_defaults.default_scope("", shared_intent=True) == ""
    assert entry_defaults.default_split_members("household", CONTEXT) is None
    assert entry_defaults.default_split_members(
        "personal", CONTEXT
    ) is not entry_defaults.default_split_members("personal", CONTEXT)


async def test_omitted_defaults_and_hash():
    assert normalize.normalize_extraction(RAW, CONTEXT)["expense"] == EXPECTED
    raw = raw_draft()
    raw["currency"].update(value=None, state="missing")
    draft = normalize_draft(raw, CONTEXT)
    for key in ("currency", "scope", "payerEmail", "splitMemberEmails"):
        assert draft[key]["source"] == "default"
        assert draft[key]["state"] == "recognized"
        assert draft[key]["confidence"] is None
    assert expense_from_draft(draft, CONTEXT) == EXPECTED
    db = AsyncMock()
    db.create_expense_draft.return_value = dict(
        EXPECTED, id="test", status="pending", replayed=False, possible_duplicate=False
    )
    result = await create_expense_draft(db, CONTEXT, ARGS)
    assert result["ok"]
    canonical = json.dumps(
        dict(EXPECTED, ts=None),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    db.create_expense_draft.assert_awaited_once_with(
        "test", hashlib.sha256(canonical.encode()).hexdigest(), EXPECTED, ARGS
    )


async def test_household_omission():
    text = normalize.normalize_extraction(dict(RAW, hasSharedIntent=True), CONTEXT)
    assert {"field": "splitMemberIds", "code": "ambiguous_member"} in text["issues"]
    raw = raw_draft()
    raw["scope"].update(value="household", state="recognized")
    draft = normalize_draft(raw, CONTEXT)
    assert {"field": "splitMemberEmails", "code": "missing"} in draft["issues"]
    db = AsyncMock()
    result = await create_expense_draft(db, CONTEXT, dict(ARGS, scope="household"))
    assert [(i["field"], i["code"]) for i in result["issues"]] == [
        ("splitMembers", "missing")
    ]
    db.create_expense_draft.assert_not_awaited()


@pytest.mark.parametrize(
    "identifier,error",
    [
        ("我", None),
        ("me", "unknown_member"),
        ("ME", "unknown_member"),
        ("aLiCe", None),
        ("A@EXAMPLE.TEST", None),
        ("unknown", "unknown_member"),
        ("Twin", "ambiguous_member"),
    ],
)
async def test_entry_member_resolution(identifier, error):
    ctx = deepcopy(CONTEXT)
    ctx["members"][0]["name"] = "Alice"
    if identifier == "Twin":
        for member in ctx["members"]:
            member["name"] = "Twin"
    text = normalize.normalize_extraction(dict(RAW, payerId=identifier), ctx)
    raw = raw_draft()
    raw["payerEmail"].update(value=identifier, state="recognized")
    draft = normalize_draft(raw, ctx)
    if error:
        assert {"field": "payerId", "code": error} in text["issues"]
        assert {"field": "payerEmail", "code": error} in draft["issues"]
    else:
        assert text["expense"] == expense_from_draft(draft, ctx) == EXPECTED
    db = AsyncMock()
    db.create_expense_draft.return_value = dict(
        EXPECTED, id="test", status="pending", replayed=False, possible_duplicate=False
    )
    result = await create_expense_draft(db, ctx, dict(ARGS, payer=identifier))
    if error and identifier != "me":
        assert result["issues"][0]["code"] == error
        db.create_expense_draft.assert_not_awaited()
    else:
        assert result["ok"]
        assert db.create_expense_draft.await_args.args[2] == EXPECTED
