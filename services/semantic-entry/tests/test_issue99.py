from copy import deepcopy

import pytest
from conftest import CONTEXT, RAW, REQUEST, REQUEST_ID

from semantic_entry.clarification import make_question
from semantic_entry.enrich import enrich_extraction, is_explicit_personal
from semantic_entry.graph import invoke
from semantic_entry.normalize import normalize_extraction

PAIDA = {**CONTEXT, "today": "2026-11-26", "referenceDate": "2026-11-26"}
PAIDA["members"] = [
    {"id": "a", "email": "a@example.test", "name": "阿喬"},
    {"id": "b", "email": "b@example.test", "name": "派大"},
]
CONCERT = deepcopy(PAIDA)
CONCERT["today"] = "2026-11-27"
CONCERT["referenceDate"] = "2026-11-27"
THREE = deepcopy(CONCERT)
THREE["members"] = [
    *PAIDA["members"],
    {"id": "c", "email": "c@example.test", "name": "小明"},
]


def personal_other_payer(**patch):
    return {
        **RAW,
        "note": "唱一晚奇妙的歌演唱會",
        "amount": 2480,
        "date": {"kind": "absolute", "value": None},
        "payerId": "b",
        "scope": "personal",
        "hasSharedIntent": False,
        "splitMemberIds": None,
        **patch,
    }


async def run(deps, adapter, raw, text, context, history=None, reference=None):
    async def persist(_request_id, _digest, expense):
        return {"expense": expense, "replayed": False}

    adapter.persist_expense.side_effect = persist
    adapter.load_context.return_value = deepcopy(context)
    deps.extract_entry.return_value = {
        "raw": deepcopy(raw),
        "model": "synthetic",
        "inputTokens": None,
        "outputTokens": None,
    }
    request = {"requestId": REQUEST_ID, "text": text}
    if reference:
        request["referenceDate"] = reference
    if history:
        request["history"] = history
    return await invoke(request, "t", deps), adapter


def test_explicit_personal_does_not_match_unit_price():
    assert is_explicit_personal("乙付我的個人午餐851") is True
    assert is_explicit_personal("一個人2480，派大付錢") is False
    assert is_explicit_personal("兩個人都有參加，一個人2480") is False
    assert is_explicit_personal("只有我一個人2480") is True


@pytest.mark.parametrize("unit,count", [(2480, 2), (2480.0, 2.0)])
def test_schema_amount_basis_computes_total(unit, count):
    raw = {
        **RAW,
        "amount": 2480,
        "amountBasis": "per_person",
        "unitAmount": unit,
        "participantCount": count,
        "scope": "household",
        "hasSharedIntent": True,
        "splitMemberIds": ["a", "b"],
        "payerId": "b",
    }
    result = normalize_extraction(raw, CONTEXT)
    assert result["status"] == "valid"
    assert result["expense"]["amount"] == 4960
    assert result["expense"]["shares_json"] == {
        "a@example.test": 2480,
        "b@example.test": 2480,
    }
    assert result["expense"]["payer_email"] == "b@example.test"
    assert result["expense"]["scope"] == "household"


def test_two_person_default_enriches_personal_misread():
    raw = personal_other_payer()
    enriched = enrich_extraction(
        raw, "前天禮拜三，唱一晚奇妙的歌演唱會，一個人2480，派大付錢", CONCERT
    )
    result = normalize_extraction(enriched, CONCERT)
    assert result["status"] == "valid"
    assert result["expense"]["amount"] == 4960
    assert result["expense"]["scope"] == "household"
    assert result["expense"]["payer_email"] == "b@example.test"
    assert result["expense"]["shares_json"] == {
        "a@example.test": 2480,
        "b@example.test": 2480,
    }
    assert result["expense"]["ts"] == "2026-11-24T16:00:00.000Z"


@pytest.mark.asyncio
async def test_two_member_unit_price_creates_household_split(setup):
    deps, adapter = setup
    result, adapter = await run(
        deps,
        adapter,
        personal_other_payer(),
        "前天禮拜三，唱一晚奇妙的歌演唱會，一個人2480，派大付錢",
        CONCERT,
        reference="2026-11-27",
    )
    assert result["status"] == "created"
    expense = adapter.persist_expense.call_args.args[2]
    assert expense["amount"] == 4960
    assert expense["scope"] == "household"
    assert expense["payer_email"] == "b@example.test"
    assert expense["shares_json"] == {
        "a@example.test": 2480,
        "b@example.test": 2480,
    }
    assert "個人支出只能記錄你自己的付款" not in result.get("question", "")


@pytest.mark.asyncio
async def test_three_members_asks_shared_intent_not_personal_payer(setup):
    deps, adapter = setup
    result, _ = await run(
        deps,
        adapter,
        personal_other_payer(date={"kind": "missing", "value": None}),
        "演唱會一個人2480，派大付錢",
        THREE,
        reference="2026-11-27",
    )
    assert result["status"] == "needs_input"
    assert result["issues"][0]["field"] == "sharedIntent"
    assert "派大付了這筆錢。這是你和派大一起的支出嗎？" in result["question"]
    assert "是，兩人分攤（派大付款）" in result["question"]
    assert "還有其他人一起分攤" in result["question"]
    assert "不是，這是我的個人支出（個人支出不能記錄別人付款）" in result["question"]
    assert "個人支出只能記錄你自己的付款" not in result["question"]
    adapter.persist_expense.assert_not_awaited()


@pytest.mark.asyncio
async def test_named_two_participants_in_three_member_house(setup):
    deps, adapter = setup
    raw = personal_other_payer(
        date={"kind": "day_before_yesterday", "value": None},
        scope="household",
        hasSharedIntent=True,
        splitMemberIds=["a", "b"],
        amountBasis="per_person",
        unitAmount=2480,
        participantCount=2,
        amount=4960,
    )
    result, adapter = await run(
        deps,
        adapter,
        raw,
        "前天禮拜三，唱一晚奇妙的歌演唱會，兩個人都有參加，一個人2480，派大付錢",
        THREE,
        reference="2026-11-27",
    )
    assert result["status"] == "created"
    expense = adapter.persist_expense.call_args.args[2]
    assert expense["amount"] == 4960
    assert expense["payer_email"] == "b@example.test"
    assert set(expense["shares_json"]) == {"a@example.test", "b@example.test"}
    assert "c@example.test" not in expense["shares_json"]
    assert expense["ts"] == "2026-11-24T16:00:00.000Z"


@pytest.mark.asyncio
async def test_shared_intent_answer_changes_scope(setup):
    deps, adapter = setup
    first, _ = await run(
        deps,
        adapter,
        personal_other_payer(),
        "演唱會2480，派大付錢",
        THREE,
        reference="2026-11-27",
    )
    assert first["status"] == "needs_input"
    option = next(o for o in first["options"] if o["id"] == "shared:together")
    history = [
        {
            "question": first["question"],
            "answer": option["label"],
            "questionId": first["questionId"],
            "optionId": option["id"],
        }
    ]
    # After confirming two-person split, unit vs total may still be unknown
    # because the text has no 「一個人」. Either created with 2480 total, or
    # amount-basis question — not the old payer loop, and not rejected yet.
    second, adapter = await run(
        deps,
        adapter,
        personal_other_payer(),
        "演唱會2480，派大付錢",
        THREE,
        history=history,
        reference="2026-11-27",
    )
    if second["status"] == "created":
        expense = adapter.persist_expense.call_args.args[2]
        assert expense["scope"] == "household"
        assert expense["payer_email"] == "b@example.test"
    else:
        assert second["status"] == "needs_input"
        assert second["issues"][0]["field"] != "payerId"
        assert "個人支出只能記錄你自己的付款" not in second["question"]


@pytest.mark.asyncio
async def test_members3_explicit_personal_not_written(setup):
    deps, adapter = setup
    first, _ = await run(
        deps,
        adapter,
        {**RAW, "payerId": "b", "note": "午餐"},
        "乙付我的個人午餐851",
        CONTEXT,
    )
    assert first["status"] == "needs_input"
    assert first["issues"][0]["field"] == "sharedIntent"
    adapter.persist_expense.assert_not_awaited()
    option = next(o for o in first["options"] if o["id"] == "shared:personal")
    history = [
        {
            "question": first["question"],
            "answer": option["label"],
            "questionId": first["questionId"],
            "optionId": option["id"],
        }
    ]
    second, adapter = await run(
        deps,
        adapter,
        {**RAW, "payerId": "b", "note": "午餐"},
        "乙付我的個人午餐851",
        CONTEXT,
        history=history,
    )
    assert second["status"] == "rejected"
    adapter.persist_expense.assert_not_awaited()
    assert any(
        i["field"] == "intent" and i["code"] == "unsupported"
        for i in second.get("issues", [])
    )


@pytest.mark.asyncio
async def test_1124_bento_does_not_ask_date(setup):
    deps, adapter = setup
    raw = {
        **RAW,
        "note": "中午便當",
        "amount": 110,
        "date": {"kind": "absolute", "value": None},
    }
    result, adapter = await run(
        deps, adapter, raw, "11/24 中午便當110", PAIDA, reference="2026-11-26"
    )
    assert result["status"] == "created"
    expense = adapter.persist_expense.call_args.args[2]
    assert expense["amount"] == 110
    assert expense["ts"] == "2026-11-23T16:00:00.000Z"
    assert "實際發生在哪一天" not in result.get("question", "")


@pytest.mark.asyncio
async def test_future_month_day_asks(setup):
    deps, adapter = setup
    raw = {**RAW, "date": {"kind": "absolute", "value": None}}
    for text, today in (("12/20 午餐", "2026-01-05"), ("11/27 午餐", "2026-11-26")):
        context = {**CONTEXT, "today": today, "referenceDate": today}
        result, _ = await run(deps, adapter, raw, text, context, reference=today)
        assert result["status"] == "needs_input", text
        assert any(i["field"] == "date" for i in result["issues"]), text
        adapter.persist_expense.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_and_full_future_dates_ask(setup):
    deps, adapter = setup
    context = {**CONTEXT, "today": "2026-11-26", "referenceDate": "2026-11-26"}
    for text in ("11/31 午餐851", "2026-02-30午餐851", "2026-11-27 午餐851"):
        result, _ = await run(
            deps,
            adapter,
            {**RAW, "date": {"kind": "missing", "value": None}},
            text,
            context,
            reference="2026-11-26",
        )
        assert result["status"] == "needs_input", text
        assert any(i["field"] == "date" for i in result["issues"]), text


@pytest.mark.asyncio
async def test_date_followup_parsed_by_backend(setup):
    deps, adapter = setup
    context = {**CONTEXT, "today": "2026-11-26", "referenceDate": "2026-11-26"}
    first, _ = await run(
        deps,
        adapter,
        {**RAW, "date": {"kind": "absolute", "value": None}},
        "午餐851",
        context,
        reference="2026-11-26",
    )
    assert first["status"] == "needs_input"
    history = [{"question": first["question"], "answer": "11/24"}]
    second, adapter = await run(
        deps,
        adapter,
        {**RAW, "date": {"kind": "missing", "value": None}},
        "午餐851",
        context,
        history=history,
        reference="2026-11-26",
    )
    assert second["status"] == "created"
    expense = adapter.persist_expense.call_args.args[2]
    assert expense["ts"] == "2026-11-23T16:00:00.000Z"


@pytest.mark.asyncio
async def test_three_members_together_writes_unit_price_total(setup):
    deps, adapter = setup
    first, _ = await run(
        deps,
        adapter,
        personal_other_payer(date={"kind": "missing", "value": None}),
        "演唱會一個人2480，派大付錢",
        THREE,
        reference="2026-11-27",
    )
    assert first["status"] == "needs_input"
    option = next(o for o in first["options"] if o["id"] == "shared:together")
    history = [
        {
            "question": first["question"],
            "answer": option["label"],
            "questionId": first["questionId"],
            "optionId": option["id"],
        }
    ]
    second, adapter = await run(
        deps,
        adapter,
        personal_other_payer(date={"kind": "missing", "value": None}),
        "演唱會一個人2480，派大付錢",
        THREE,
        history=history,
        reference="2026-11-27",
    )
    assert second["status"] == "created"
    expense = adapter.persist_expense.call_args.args[2]
    assert expense["amount"] == 4960
    assert expense["scope"] == "household"
    assert expense["payer_email"] == "b@example.test"
    assert expense["shares_json"] == {
        "a@example.test": 2480,
        "b@example.test": 2480,
    }


def test_unit_price_language_overrides_model_total_basis():
    raw = personal_other_payer(
        amountBasis="total",
        amount=2480,
        date={"kind": "missing", "value": None},
    )
    enriched = enrich_extraction(raw, "一個人2480，派大付錢", CONCERT)
    result = normalize_extraction(enriched, CONCERT)
    assert result["status"] == "valid"
    assert result["expense"]["amount"] == 4960
    assert result["expense"]["scope"] == "household"


def test_approved_copy_template():
    question = make_question(
        "sharedIntent",
        REQUEST,
        PAIDA,
        extraction={"payerId": "b"},
    )
    assert question["question"].startswith("派大付了這筆錢。這是你和派大一起的支出嗎？")
    labels = [o["label"] for o in question["options"]]
    assert labels == [
        "是，兩人分攤（派大付款）",
        "還有其他人一起分攤",
        "不是，這是我的個人支出（個人支出不能記錄別人付款）",
    ]
    basis = make_question(
        "amountBasis",
        REQUEST,
        PAIDA,
        extraction={"unitAmount": 2480},
    )
    assert basis["question"].startswith("2480 元是每人還是總額？")
    assert [o["label"] for o in basis["options"]] == ["每人 2480 元", "總額 2480 元"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch,text",
    [
        (
            {
                "amount": 6000000000,
                "unitAmount": 6000000000,
                "participantCount": 2,
                "scope": "household",
                "hasSharedIntent": True,
                "splitMemberIds": ["a", "b"],
                "payerId": "b",
            },
            "每人6000000000，乙付錢",
        ),
        ({"amount": 2480, "unitAmount": 2480}, "一張2480"),
        ({"amount": 2480, "unitAmount": 2.5, "participantCount": 2}, "票價不確定"),
        ({"amount": None, "unitAmount": None, "participantCount": 2}, "票價不確定"),
        ({"amount": 2480, "unitAmount": 2480, "amountBasis": None}, "票價2480"),
    ],
)
async def test_unresolved_unit_total_asks_amount_basis_without_write(
    setup, patch, text
):
    deps, adapter = setup
    raw = {**RAW, "amountBasis": "per_person", **patch}
    enriched = enrich_extraction(raw, text, CONTEXT)
    assert enriched["amount"] is None
    validation = normalize_extraction(enriched, CONTEXT)
    assert validation["status"] == "rejected"
    assert {"field": "amountBasis", "code": "unconfirmed"} in validation["issues"]
    result, adapter = await run(deps, adapter, raw, text, CONTEXT)
    assert result["status"] == "needs_input"
    assert result["issues"][0] == {"field": "amountBasis", "code": "unconfirmed"}
    assert [o["id"] for o in result["options"]] == [
        "amount-basis:per_person",
        "amount-basis:total",
    ]
    adapter.persist_expense.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_household_members_do_not_override_explicit_personal(setup):
    deps, adapter = setup
    raw = {
        **RAW,
        "scope": "household",
        "hasSharedIntent": True,
        "splitMemberIds": ["a", "b"],
        "payerId": "b",
    }
    first, adapter = await run(deps, adapter, raw, "乙付我的個人午餐851", CONTEXT)
    assert first["status"] == "needs_input"
    assert first["issues"][0] == {"field": "sharedIntent", "code": "unconfirmed"}
    adapter.persist_expense.assert_not_awaited()
    option = next(o for o in first["options"] if o["id"] == "shared:personal")
    history = [
        {
            "question": first["question"],
            "answer": option["label"],
            "questionId": first["questionId"],
            "optionId": option["id"],
        }
    ]
    second, adapter = await run(
        deps, adapter, raw, "乙付我的個人午餐851", CONTEXT, history=history
    )
    assert second["status"] == "rejected"
    adapter.persist_expense.assert_not_awaited()


def test_confirmed_shared_intent_can_override_personal_text():
    raw = {
        **RAW,
        "scope": "household",
        "hasSharedIntent": True,
        "splitMemberIds": ["a", "b"],
        "payerId": "b",
        "sharedIntentConfirmed": "together",
    }
    result = normalize_extraction(
        enrich_extraction(raw, "乙付我的個人午餐851", CONTEXT), CONTEXT
    )
    assert result["status"] == "valid"
    assert result["expense"]["scope"] == "household"
