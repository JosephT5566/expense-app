import json
from copy import deepcopy

import pytest
from conftest import CONTEXT, REQUEST, REQUEST_ID
from fakes_v3 import IMAGE_REQUEST, client_draft, make_setup

from semantic_entry.capabilities import (
    CAPABILITIES,
    CAPABILITIES_VERSION,
)
from semantic_entry.capabilities import (
    GUIDANCE as CAPABILITY_GUIDANCE,
)
from semantic_entry.clarification import make_question
from semantic_entry.contracts import (
    MAX_DRAFTS,
    MAX_IMAGES,
    MAX_REPLY,
    parse_provider_envelope,
    parse_response_v3,
)
from semantic_entry.graph_v3 import invoke_v3
from semantic_entry.prompt import (
    PROVIDER_SCHEMA,
    RECEIPT_SCHEMA,
    receipt_system_prompt,
    system_prompt,
)
from semantic_entry.provider_stream import AnalysisDecoder
from semantic_entry.tracing import mask_metadata

QUESTION = "草稿能再修改嗎？"
ANSWER = "可以繼續對話修訂草稿。"
GUIDANCE = {"intent": "reply", "reply": ANSWER}


def test_capability_limits_and_version():
    assert (CAPABILITIES_VERSION, MAX_IMAGES, MAX_DRAFTS, MAX_REPLY) == (2, 4, 20, 500)
    for fact in ("4 張", "20 筆", "不重讀原圖", "退款", "排程", "外幣自動換算"):
        assert fact in CAPABILITIES
    for prompt in (
        system_prompt(CONTEXT),
        receipt_system_prompt(CONTEXT, "image"),
        receipt_system_prompt(CONTEXT, "revise"),
    ):
        assert CAPABILITIES in prompt
        assert CAPABILITY_GUIDANCE in prompt
    # New guidance text stays generic; pre-existing extraction examples are untouched.
    for marker in ("例如", "例："):
        assert marker not in CAPABILITY_GUIDANCE
    for schema in (PROVIDER_SCHEMA, RECEIPT_SCHEMA):
        assert schema["properties"]["reply"]["maxLength"] == MAX_REPLY
        assert schema["properties"]["intent"]["enum"] == ["expense", "reply"]


def test_stream_only_emits_analysis_and_traces_only_status():
    value = {**GUIDANCE, "analysis": "功能提問", "extraction": None, "items": None}
    decoder = AnalysisDecoder()
    assert "".join(decoder.feed(c) for c in json.dumps(value)) == value["analysis"]
    decoder.finish(parse_provider_envelope(value)["analysis"])
    assert mask_metadata({"result": "reply", "reply": ANSWER, "text": QUESTION}) == {
        "result": "reply"
    }
    for invalid in (None, "", "字" * 501):
        with pytest.raises(ValueError):
            parse_provider_envelope({**value, "reply": invalid})


@pytest.mark.parametrize("turns", [0, 1, 3])
async def test_reply_precedes_validation_even_on_last_turn(turns):
    deps, adapter, _ = make_setup()
    request = {**REQUEST, "action": "analyze", "text": QUESTION}
    if turns:
        request.update(
            text="午餐",
            history=[{"question": "金額？", "answer": QUESTION}] * turns,
            conversationStartedAt="2026-11-26T03:00:00Z",
            resumeToken="v1.test.A_-0.sig",
        )
    original = deepcopy(request)
    deps.extract_entry.return_value.update(GUIDANCE)
    result = parse_response_v3(await invoke_v3(request, "t", deps))
    assert result["status"] == "reply" and result["reply"] == ANSWER
    assert request == original
    deps.extract_entry.assert_awaited_once()
    adapter.consume_quota.assert_awaited_once()
    adapter.persist_expense.assert_not_awaited()


@pytest.mark.parametrize(
    "request_body",
    [
        {**IMAGE_REQUEST, "text": QUESTION},
        {
            "action": "revise",
            "requestId": REQUEST_ID,
            "text": QUESTION,
            "drafts": [client_draft()],
        },
    ],
)
async def test_reply_ignores_even_malformed_drafts(request_body):
    deps, adapter, _ = make_setup()
    deps.extract_drafts.return_value["raw"].update(**GUIDANCE, drafts=[{"bad": True}])
    result = parse_response_v3(await invoke_v3(request_body, "t", deps))
    assert result["status"] == "reply" and result["reply"] == ANSWER
    adapter.consume_quota.assert_awaited_once()
    adapter.persist_expense.assert_not_awaited()
    adapter.persist_expenses.assert_not_awaited()


async def test_image_alone_cannot_initiate_conversation():
    deps, _, _ = make_setup()
    deps.extract_drafts.return_value["raw"].update(
        **GUIDANCE, drafts=[], nonReceiptImages=[0]
    )
    result = await invoke_v3(IMAGE_REQUEST, "t", deps)
    assert result["issues"] == [{"field": "images", "code": "not_a_receipt"}]


@pytest.mark.parametrize("expected", ["created", "needs_input", "drafts"])
async def test_optional_reminders(expected):
    deps, _, _ = make_setup()
    request = {**REQUEST, "action": "analyze"}
    if expected == "drafts":
        request.update(action="revise", drafts=[client_draft()])
        deps.extract_drafts.return_value["raw"].update(intent="expense", reply=ANSWER)
    else:
        deps.extract_entry.return_value.update(reply=ANSWER)
        if expected == "needs_input":
            deps.extract_entry.return_value["raw"]["amount"] = None
    result = parse_response_v3(await invoke_v3(request, "t", deps))
    assert result["status"] == expected and result["reply"] == ANSWER


async def test_model_cases_score_replies_separately_from_refusals():
    from unittest.mock import AsyncMock

    from semantic_entry.evaluation import load_cases, run_evaluation

    _, cases = load_cases("live")
    questions = [case for case in cases if case["expected"]["status"] == "reply"]
    provider = AsyncMock(
        side_effect=[
            {"raw": None, **GUIDANCE},
            {"raw": None, "intent": "reply", "reply": "可以自動換算。"},
            {"raw": None, "intent": "reply", "reply": "可以支援每月固定排程支出。"},
        ]
    )
    result = await run_evaluation("live", 1, len(questions), questions, provider)
    assert result["summary"]["replyCorrect"] == {
        "numerator": 2,
        "denominator": 3,
        "value": 2 / 3,
    }
    assert result["summary"]["rejectionCorrect"]["denominator"] == 0


async def test_legacy_text_client_receives_only_legacy_shapes():
    from semantic_entry.graph import invoke

    deps, adapter, _ = make_setup()
    deps.extract_entry.return_value.update(GUIDANCE)
    result = await invoke(REQUEST, "t", deps)
    assert result["status"] == "rejected" and "reply" not in result
    adapter.persist_expense.assert_not_awaited()
    deps.extract_entry.return_value.pop("intent")
    result = await invoke(REQUEST, "t", deps)
    assert result["status"] == "created" and "reply" not in result


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("reply", [False, True])
async def test_option_only_question_cannot_write(image, reply):
    deps, adapter, _ = make_setup()
    question = make_question("categoryId", REQUEST, CONTEXT)
    request = {
        **(IMAGE_REQUEST if image else REQUEST),
        "action": "analyze",
        "conversationStartedAt": "2026-11-26T03:00:00Z",
        "history": [
            {
                "question": question["question"],
                "questionId": question["questionId"],
                "answer": QUESTION,
            }
        ],
    }
    if reply:
        if image:
            deps.extract_drafts.return_value["raw"].update(GUIDANCE)
        else:
            deps.extract_entry.return_value.update(GUIDANCE)
    result = parse_response_v3(await invoke_v3(request, "t", deps))
    assert result["status"] == ("reply" if reply else "rejected")
    adapter.persist_expense.assert_not_awaited()
    adapter.persist_expenses.assert_not_awaited()


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize(
    ("field", "count", "answer", "status"),
    [
        ("categoryId", 1, "1", "created"),
        ("categoryId", 1, "其他", "created"),
        ("categoryId", 5, QUESTION, "rejected"),
        # The follow-up extraction has a different amount from the original prompt.
        ("amountBasis", 1, QUESTION, "rejected"),
        ("categoryId", 101, QUESTION, "created"),
        ("note", 1, "午餐", "created"),
    ],
)
async def test_free_text_option_boundaries(image, field, count, answer, status):
    deps, adapter, _ = make_setup()
    ctx = adapter.load_context.return_value
    ctx["categories"].extend(
        {"id": str(i), "name": f"分類{i}"} for i in range(1, count)
    )
    question = make_question(field, REQUEST, ctx, extraction={"amount": 120})
    request = {
        **(IMAGE_REQUEST if image else REQUEST),
        "action": "analyze",
        "conversationStartedAt": "2026-11-26T03:00:00Z",
        "history": [
            {
                "question": question["question"],
                "questionId": question["questionId"],
                "answer": answer,
            }
        ],
    }
    result = parse_response_v3(await invoke_v3(request, "t", deps))
    assert result["status"] == status
    if status == "rejected":
        assert result["issues"] == [{"field": "history", "code": "invalid"}]
        adapter.persist_expense.assert_not_awaited()
        adapter.persist_expenses.assert_not_awaited()
