from unittest.mock import AsyncMock

import pytest
from conftest import RAW, REQUEST
from test_options import reply

from semantic_entry import resume_token
from semantic_entry.errors import SemanticError
from semantic_entry.graph import input_hash
from semantic_entry.graph_v3 import invoke_v3
from semantic_entry.normalize import normalize_extraction

KEY = (b"test-only-resume", "test")
FIRST = {**REQUEST, "action": "analyze", "referenceDate": "2026-03-01"}


@pytest.fixture
def routed(setup):
    deps, adapter = setup
    deps.router_mode = "on"
    deps.resume_key = KEY
    adapter.load_context.return_value["categories"].extend(
        {"id": f"00000000-0000-4000-8000-{i:012}", "name": f"分類{i}"} for i in range(5)
    )
    raw = {
        **RAW,
        "categoryId": None,
        "scope": "household",
        "hasSharedIntent": True,
        "splitMemberIds": ["a", "b"],
    }
    deps.route_expense = AsyncMock(
        side_effect=[("category_only", {"raw": raw}, {}), ("ineligible", None, {})]
    )
    return deps, adapter


async def ask(deps):
    question = await invoke_v3(FIRST, "auth", deps)
    assert question["status"] == "needs_input"
    assert question["question"] == "這筆支出屬於哪個既有分類？"
    assert len(question["options"]) == 6
    deps.extract_entry.assert_not_awaited()
    return question, {
        **FIRST,
        "history": [reply(question, 5)],
        "resumeToken": question["resumeToken"],
        "conversationStartedAt": "2026-03-01T00:00:00Z",
    }


async def test_resume_and_conflict(routed):
    deps, adapter = routed
    question, request = await ask(deps)
    result = await invoke_v3(request, "auth", deps)
    assert result["status"] == "created"
    adapter.consume_quota.assert_awaited_once()
    deps.route_expense.assert_awaited_once()
    deps.extract_entry.assert_not_awaited()
    _, digest, expense = adapter.persist_expense.await_args.args
    assert expense["category_id"] == question["options"][5]["id"]
    assert request["resumeToken"] not in str(deps.log.call_args_list)
    retry = {k: v for k, v in request.items() if k != "resumeToken"}
    assert input_hash(retry) == digest

    async def lookup(rid, actual):
        if actual != digest:
            raise SemanticError(409, "conflict")
        return {"expense": expense, "replayed": True}

    adapter.lookup_completed.side_effect = lookup
    assert (await invoke_v3(retry, "auth", deps))["replayed"]
    with pytest.raises(SemanticError) as error:
        await invoke_v3({**request, "history": [reply(question, 1)]}, "auth", deps)
    assert error.value.status == 409
    adapter.persist_expense.assert_awaited_once()
    adapter.consume_quota.assert_awaited_once()


@pytest.mark.parametrize(
    "case",
    [
        "user",
        "requestId",
        "text",
        "referenceDate",
        "questionId",
        "deleted",
        "members",
        "free",
        "missing",
        "signature",
        "expired",
        "label",
        "question",
        "optionId",
        "extra",
        "rotated",
        "no_key",
        "off",
        "shadow",
    ],
)
async def test_fallback(routed, case, monkeypatch):
    deps, adapter = routed
    question, request = await ask(deps)
    deps.log.reset_mock()
    turn = request["history"][0]
    context = adapter.load_context.return_value
    if case == "user":
        adapter.authenticate.return_value["id"] = "other"
    elif case in ("requestId", "questionId"):
        (request if case == "requestId" else turn)[case] = (
            "99999999-9999-4999-8999-999999999999"
        )
    elif case == "text":
        request["text"] += "!"
    elif case == "referenceDate":
        request["referenceDate"] = "2026-02-28"
    elif case == "deleted":
        context["categories"].pop()
    elif case == "members":
        context["members"].pop()
    elif case == "free":
        del turn["optionId"]
    elif case == "missing":
        del request["resumeToken"]
    elif case == "expired":
        monkeypatch.setattr("semantic_entry.resume_token.time.time", lambda: 9999999999)
    elif case == "signature":
        request["resumeToken"] += "x"
    elif case == "extra":
        request["history"].append(turn)
    elif case == "rotated":
        deps.resume_key = (KEY[0], "2")
    elif case == "no_key":
        deps.resume_key = None
    elif case in ("off", "shadow"):
        deps.router_mode = case
    else:
        turn["answer" if case == "label" else case] = "wrong"
    await invoke_v3(request, "auth", deps)
    assert adapter.consume_quota.await_count == 2
    deps.extract_entry.assert_awaited_once()
    assert question["resumeToken"] not in str(deps.extract_entry.await_args)
    events = [call.args[0] for call in deps.log.call_args_list]
    assert question["resumeToken"] not in str(events)
    resumes = [e for e in events if e["node"] == "resume"]
    if case in ("off", "shadow"):
        assert not resumes
    else:
        assert len(resumes) == 1 and resumes[0]["status"] == "fallback"
        assert resumes[0]["reason"] in {
            "no_key",
            "no_token",
            "invalid_token",
            "mismatch",
            "invalid_answer",
            "invalid_extraction",
        }


@pytest.mark.parametrize("mode", ["off", "shadow", "no_key", "too_long", "other_issue"])
async def test_normal_first_round(routed, mode):
    deps, adapter = routed
    if mode in ("off", "shadow"):
        deps.router_mode = mode
    elif mode == "other_issue":
        deps.route_expense.side_effect = [
            ("category_only", {"raw": {**RAW, "amount": None, "categoryId": None}}, {})
        ]
    else:
        deps.resume_key = None if mode == "no_key" else (KEY[0], "a" * 4096)
    result = await invoke_v3(FIRST, "auth", deps)
    assert result["status"] == "created" and "resumeToken" not in result
    deps.extract_entry.assert_awaited_once()
    adapter.consume_quota.assert_awaited_once()
    if mode == "off":
        deps.route_expense.assert_not_awaited()


@pytest.mark.parametrize(
    "order", ["ac", "acb", "ba"], ids=["replacement", "insertion", "reordering"]
)
async def test_member_identity_drift(routed, order):
    deps, adapter = routed
    context = adapter.load_context.return_value

    def members(names):
        return [
            {"id": f"member-{i}", "email": f"{name}@example.test", "name": name}
            for i, name in enumerate(names)
        ]

    context["members"] = members("ab")
    raw = {
        **RAW,
        "categoryId": None,
        "scope": "household",
        "hasSharedIntent": True,
        "payerId": "member-1",
        "splitMemberIds": ["member-0", "member-1"],
    }
    deps.route_expense.side_effect = [
        ("category_only", {"raw": raw}, {}),
        ("ineligible", None, {}),
    ]
    _, request = await ask(deps)
    context["members"] = members(order)
    deps.extract_entry.return_value["raw"]["unsupportedReason"] = "multiple"
    await invoke_v3(request, "auth", deps)
    assert adapter.consume_quota.await_count == 2
    deps.extract_entry.assert_awaited_once()
    adapter.persist_expense.assert_not_awaited()
    assert any(c.args[0].get("reason") == "mismatch" for c in deps.log.call_args_list)


@pytest.mark.parametrize("label", ["昨天", "每人100元"])
async def test_resume_preserves_signed_fields_across_midnight(routed, label):
    deps, adapter = routed
    context = adapter.load_context.return_value
    context["categories"][-1]["name"] = label
    question, request = await ask(deps)
    signed = resume_token.verify(KEY, request["resumeToken"])["x"]
    expected = normalize_extraction(
        {**signed, "categoryId": question["options"][-1]["id"]}, context
    )["expense"]
    context["today"] = "2026-03-02"
    await invoke_v3(request, "auth", deps)
    deps.extract_entry.assert_not_awaited()
    assert adapter.persist_expense.await_args.args[2] == expected
