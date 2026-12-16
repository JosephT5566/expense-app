import asyncio
import json
import logging
from copy import deepcopy
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import CONTEXT, RAW, REQUEST, ROW
from test_graph_handler import client_response

from semantic_entry import router
from semantic_entry.graph import invoke
from semantic_entry.prompt import EXTRACTION_SCHEMA, PROMPT_VERSION
from semantic_entry.server import allow_httpx_log, environment_dependencies

GATEWAY = "https://gateway.ai.cloudflare.com/v1/" + "a" * 32 + "/test/google-ai-studio"
CONFIG = {
    "gateway_url": GATEWAY,
    "gateway_token": "synthetic-gateway-token",
    "workers_token": "synthetic-workers-token",
}
CATEGORY = CONTEXT["categories"][0]["id"]
OTHER_CATEGORY = {"id": "second-category", "name": "交通"}
THIRD_MEMBER = {"id": "c", "email": "c@example.test", "name": "丙"}
EVALS = Path(__file__).resolve().parents[1] / "evals"


def field(value, confidence=0.90, p_null=0.05, *, kind=None):
    return {
        "type": kind or ("number" if isinstance(value, (int, float)) else "text"),
        "value": value,
        "confidence": confidence,
        "p_null": p_null,
        "span": None,
    }


def participants(names, confidences=None):
    return {
        "type": "list",
        "value": names,
        "confidence": 0.90,
        "spans": [None for _ in names or []],
        "confidences": [0.90 for _ in names or []]
        if confidences is None
        else confidences,
    }


def clairic(note="午餐", amount=851):
    return {
        "note": {**field(note), "span": [0, len(note)]},
        "amount": field(amount, 0.95, kind="number"),
        "payer_name": field(None),
        "participant_names": participants([]),
        "participant_count": field(None, kind="number"),
    }


def choice(probabilities):
    selected = max(probabilities, key=probabilities.get)
    return {
        "type": "choice",
        "choice": selected,
        "confidence": probabilities[selected],
        "probabilities": probabilities,
    }


def noul(yes):
    return {"type": "noul", "noul": yes}


def clef(sharing="personal"):
    return {
        "category": choice({CATEGORY: 0.85, OTHER_CATEGORY["id"]: 0.15}),
        "sharing": choice(
            {
                option: 0.90 if option == sharing else 0.05
                for option in ("personal", "equal_split", "other")
            }
        ),
        "multiple": noul(0.10),
        "instruction": noul(0.10),
    }


def replies(fields, questions, *, failure=None, wrapped=False, truncated=False):
    async def respond(request):
        assert request.url.host == "api.cloudflare.com"
        model = request.url.path.rsplit("/", 1)[-1]
        assert model in {"clairic", "clef"}
        body = json.loads(request.content)
        assert body["model"] == model
        assert set(body) == {
            "model",
            "state",
            "fields" if model == "clairic" else "questions",
        }
        if model == "clairic":
            extra_keys = {"text": set(), "number": {"integer"}, "list": {"items"}}
            for spec in body["fields"].values():
                assert set(spec) <= {"type", "instructions"} | extra_keys[spec["type"]]
                assert (
                    isinstance(spec["instructions"], str)
                    and spec["instructions"].strip()
                )
            assert body["fields"]["participant_names"]["items"] == "text"
        else:
            for question in body["questions"].values():
                assert question["type"] in {"noul", "choice", "score"}
                assert "description" not in question
                assert (
                    isinstance(question["instructions"], str)
                    and question["instructions"].strip()
                )
                if question["type"] == "choice":
                    criteria = question["criteria"]
                    assert isinstance(criteria, dict) and 2 <= len(criteria) <= 255
                    assert all(
                        option and isinstance(label, str)
                        for option, label in criteria.items()
                    )
        assert not any(
            member[key]
            in json.dumps(
                {key: value for key, value in body.items() if key != "state"},
                ensure_ascii=False,
            )
            for member in CONTEXT["members"]
            for key in ("name", "email")
        )
        assert request.headers["Authorization"] == "Bearer " + CONFIG["workers_token"]
        assert (
            request.headers["cf-aig-authorization"]
            == "Bearer " + CONFIG["gateway_token"]
        )
        assert request.headers["cf-aig-gateway-id"] == "test"
        assert request.headers["cf-aig-collect-log-payload"] == "false"
        assert request.headers["cf-aig-skip-cache"] == "true"
        assert json.loads(request.headers["cf-aig-metadata"])["path"] == "router"
        if failure == "timeout":
            await asyncio.Event().wait()
        if type(failure) is int:
            return httpx.Response(failure, text="private response body")
        if failure == "malformed":
            return httpx.Response(200, text="private response body")
        if model == "clef" and "category" not in body["questions"]:
            answers = {
                key: value for key, value in questions.items() if key != "category"
            }
        else:
            answers = fields if model == "clairic" else questions
        payload = {
            "model": model,
            "answers": answers,
            "usage": {
                "input_tokens": 11 if model == "clairic" else 17,
                "output_tokens": 2,
            },
        }
        if model == "clairic":
            payload["truncated"] = truncated
        # UNVERIFIED: Tolerate the REST result/success wrapper.
        return httpx.Response(
            200, json={"result": payload, "success": True} if wrapped else payload
        )

    return AsyncMock(side_effect=respond)


async def run_router(
    mock, *, request=REQUEST, context=CONTEXT, config=CONFIG, has_tool=False
):
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        return await router.route_expense(
            request, context, has_tool, client=client, **config
        )


@pytest.mark.parametrize(
    "mode,expected",
    [
        (None, "off"),
        ("", "off"),
        ("unknown", "off"),
        ("off", "off"),
        ("shadow", "shadow"),
        ("on", "on"),
    ],
)
def test_mode(mode, expected):
    assert router.parse_mode(mode) == expected


@pytest.mark.parametrize(
    "text",
    [
        "午餐",
        "午餐兩百元",
        "午餐100晚餐200",
        "午餐1.50",
        "午餐.50",
        "午餐２００",
        "午餐退款200",
        "午餐撤回200",
        "午餐更正200",
        "午餐USD200",
        "午餐200JPY",
        "午餐200日圓",
        "午餐NT$200",
        "一個人200",
        "每人200",
        "一位200",
        "一張200",
        "午餐200比較貴",
        "午餐200多付",
        "午餐200少付",
        "午餐200比例",
        "午餐200各付",
        "午餐200各出",
        "午餐200我出",
        "午餐200他出",
        "日期不確定午餐200",
        "餐" * 80 + "1",
        "午餐負200",
        "午餐1,00",
        "3人平分晚餐",
        "晚餐300比較便宜",
        "每個人300晚餐",
        "午餐200加兩百晚餐",
        "晚餐300 份",
        "第 3 道晚餐",
        "加油200多出",
        "加油200少出",
        "晚餐200差10塊",
    ],
)
async def test_gate_ineligible_text(text):
    mock = replies(clairic(), clef())
    assert await run_router(mock, request={**REQUEST, "text": text}) == (
        "ineligible",
        None,
        {},
    )
    mock.assert_not_awaited()


@pytest.mark.parametrize(
    "text,amount",
    [
        ("12/12 買牛奶 167", 167),
        ("12/12 點心買了湯圓，花費 130", 130),
        ("12月12日 買牛奶 167", 167),
        ("2026/12/12 午餐 120", 120),
        ("2026-12-12 午餐 120", 120),
        ("買牛奶167 12/12", 167),
        ("(12/12) 買牛奶 167", 167),
        ("12/12 兩人平分 200", 200),
    ],
)
def test_gate_ignores_date_numbers(text, amount):
    context = {**CONTEXT, "today": "2026-12-14"}
    assert router.gate({**REQUEST, "text": text}, context, False) == (
        amount,
        {"kind": "absolute", "value": "2026-12-12"},
    )


@pytest.mark.parametrize(
    "text",
    [
        "12/12 2人平分 200",
        "12/12 兩人平分",
        "100-50 午餐",
        "2/30 買牛奶 167",
        "12/15 買牛奶 167",
        "12/12 午餐 120 晚餐 200",
        "１２/１２ 買牛奶 167",
        "3/4 杯 120",
        "12/12/120 牛奶",
        "12/12167 買牛奶",
        "牛奶 3.12/12 120",
        "3-4 牛奶 120",
        "日期不確定 12/12 買牛奶 167",
    ],
)
def test_gate_rejects_ambiguous_amounts_and_dates(text):
    context = {**CONTEXT, "today": "2026-12-14"}
    assert router.gate({**REQUEST, "text": text}, context, False) is None


@pytest.mark.parametrize(
    "text,amount",
    [
        ("中午買當勞200", 200),
        ("昨天晚上居酒屋2000我付錢兩人平分", 2000),
        ("加油200", 200),
    ],
)
def test_gate_accepts_supported_expenses(text, amount):
    assert router.gate({**REQUEST, "text": text}, CONTEXT, False)[0] == amount


@pytest.mark.parametrize(
    "extra,has_tool",
    [
        ({"history": [{"question": "金額？", "answer": "200"}]}, False),
        ({"images": ["image"]}, False),
        ({}, True),
    ],
)
def test_gate_ineligible_context(extra, has_tool):
    assert router.gate({**REQUEST, **extra}, CONTEXT, has_tool) is None


def test_gate_accepts_length_and_thousands_boundaries():
    assert router.gate({"text": "餐" * 75 + "2,000"}, CONTEXT, False) == (
        2000,
        {"kind": "missing", "value": None},
    )


@pytest.mark.parametrize("wrapped", [False, True])
async def test_thresholds_at_boundary(wrapped):
    context = {**CONTEXT, "categories": [*CONTEXT["categories"], OTHER_CATEGORY]}
    fields = clairic()
    fields.update(
        payer_name=field("我"),
        participant_names=participants(["乙"]),
        participant_count=field(2),
    )
    decisions = clef("equal_split")
    mock = replies(fields, decisions, wrapped=wrapped)
    reason, extraction, diagnostics = await run_router(
        mock, request={**REQUEST, "text": "午餐851我跟乙平分"}, context=context
    )
    assert (reason, diagnostics) == ("success", {})
    assert set(extraction["raw"]) == set(EXTRACTION_SCHEMA["required"])
    assert extraction["raw"]["splitMemberIds"] == ["a", "b"]
    assert extraction["inputTokens"] == 28 and extraction["outputTokens"] == 0
    assert mock.await_count == 2
    assert json.loads(mock.await_args.args[0].content)["questions"]["category"][
        "criteria"
    ] == {c["id"]: c["name"] for c in context["categories"]}


@pytest.mark.parametrize(
    "section,key,value,calls",
    [
        ("fields", "amount", field(851, 0.949), 1),
        ("fields", "amount", field(851, 0.95, 0.051), 1),
        ("fields", "note", field("午餐", 0.899), 1),
        ("fields", "payer_name", field("我", 0.899), 1),
        ("fields", "participant_names", participants(["乙"], [0.899]), 1),
        ("fields", "participant_count", field(2, 0.899), 1),
        (
            "questions",
            "category",
            choice({CATEGORY: 0.849, OTHER_CATEGORY["id"]: 0.151}),
            2,
        ),
        (
            "questions",
            "sharing",
            choice({"personal": 0.899, "equal_split": 0.05, "other": 0.051}),
            2,
        ),
        ("questions", "multiple", noul(0.101), 2),
        ("questions", "instruction", noul(0.101), 2),
    ],
)
async def test_below_threshold(section, key, value, calls):
    fields, questions = clairic(), clef()
    (fields if section == "fields" else questions)[key] = value
    mock = replies(fields, questions)
    context = {**CONTEXT, "categories": [*CONTEXT["categories"], OTHER_CATEGORY]}
    result = await run_router(
        mock, context=context, request={**REQUEST, "text": "午餐851我跟乙平分"}
    )
    if key == "category":
        assert result[0] == "category_only" and result[1]["raw"]["categoryId"] is None
    else:
        assert result[0] == "low_confidence"
    assert mock.await_count == calls


@pytest.mark.parametrize(
    "key,value,checks",
    [
        ("amount", field(850, 0.95), ["amountMismatch"]),
        ("note", field(" "), ["noteLength"]),
        ("note", field("午餐851"), ["noteContainsAmount"]),
        ("note", field("午餐\x00"), ["noteNotInText", "noteControlCharacter"]),
        ("note", field("餐" * 41), ["noteLength", "noteNotInText"]),
        ("note", field("晚餐"), ["noteNotInText"]),
        ("payer_name", field("丁"), ["payerNotInText", "payerUnresolved"]),
        ("payer_name", field("乙"), ["payerNotInText"]),
        ("participant_names", participants(["乙"]), ["participantNotInText"]),
        ("payer_name", field("__ambiguous__"), ["payerNotInText", "payerUnresolved"]),
        (
            "participant_names",
            participants(["乙", "乙"]),
            ["participantNotInText", "participantNotInText", "duplicateParticipant"],
        ),
        ("note", field(None), ["noteMissing"]),
    ],
)
async def test_clairic_mismatch(key, value, checks):
    mock = replies({**clairic(), key: value}, clef())
    assert await run_router(mock) == (
        "mismatch",
        None,
        {"failedChecks": [{"check": name} for name in checks]},
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    "amount,reason",
    [
        (0, "mismatch"),
        (1, "success"),
        (9_999_999_999, "success"),
        (10_000_000_000, "mismatch"),
    ],
)
async def test_amount_bounds(amount, reason):
    mock = replies(clairic(amount=amount), clef())
    assert (await run_router(mock, request={**REQUEST, "text": f"午餐{amount:,}"}))[
        0
    ] == reason


async def test_category_must_exist():
    mock = replies(clairic(), {**clef(), "category": choice({"unknown": 1.0})})
    context = {**CONTEXT, "categories": [*CONTEXT["categories"], OTHER_CATEGORY]}
    assert (await run_router(mock, context=context))[0] == "router_error"


async def test_duplicate_member_name():
    context = {
        **CONTEXT,
        "members": [*CONTEXT["members"], {**THIRD_MEMBER, "name": "乙"}],
    }
    mock = replies({**clairic(), "payer_name": field("乙")}, clef("equal_split"))
    assert (
        await run_router(
            mock, context=context, request={**REQUEST, "text": "午餐851乙付錢"}
        )
    )[0] == "mismatch"
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    "names,count,text,expected",
    [
        (["乙", "丙"], 2, "午餐851乙和丙平分", ["b", "c"]),
        (["乙"], None, "午餐851與乙平分", ["a", "b"]),
        (["乙"], None, "午餐851乙平分", None),
        (["我"], None, "午餐851跟我平分", None),
        ([], None, "午餐851大家平分", ["a", "b", "c"]),
        ([], 2, "午餐851兩人平分", None),
        ([], None, "午餐851乙平分", None),
        ([], None, "午餐851 C@EXAMPLE.TEST 平分", None),
        ([], None, "午餐851幫小明平分", None),
        ([], None, "午餐851跟我一起平分", ["a", "b", "c"]),
    ],
)
async def test_equal_split_mapping(names, count, text, expected):
    fields = {
        **clairic(),
        "participant_names": participants(names),
        "participant_count": field(count, kind="number"),
    }
    mock = replies(fields, clef("equal_split"))
    context = {**CONTEXT, "members": [*CONTEXT["members"], THIRD_MEMBER]}
    reason, extraction, _ = await run_router(
        mock, request={**REQUEST, "text": text}, context=context
    )
    if expected is None:
        assert reason == "mismatch"
    else:
        assert reason == "success"
        assert extraction["raw"]["splitMemberIds"] == expected


@pytest.mark.parametrize("status", [401, 429, 500])
async def test_http_failure(status):
    mock = replies(clairic(), clef(), failure=status)
    assert await run_router(mock) == (
        "router_error",
        None,
        {"upstreamHttpStatus": status},
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    "key,value",
    [
        ("gateway_url", ""),
        ("gateway_url", "https://invalid.test"),
        ("gateway_token", ""),
        ("workers_token", ""),
        ("workers_token", "invalid token"),
    ],
)
async def test_incomplete_configuration(key, value):
    mock = replies(clairic(), clef())
    assert await run_router(mock, config={**CONFIG, key: value}) == (
        "configuration",
        None,
        {},
    )
    mock.assert_not_awaited()


async def test_missing_answer_is_router_error():
    fields = clairic()
    del fields["payer_name"]
    assert await run_router(replies(fields, clef())) == (
        "router_error",
        None,
        {"exceptionType": "KeyError"},
    )


@pytest.mark.parametrize(
    "key", ["payer_name", "participant_names", "participant_count"]
)
@pytest.mark.parametrize(
    "flags",
    [{"valid": False}, {"complete": False}, {"valid": False, "complete": False}],
)
async def test_invalid_or_incomplete_clairic_answer_skips_clef(key, flags):
    fields = clairic()
    fields[key].update(value=None, **flags)
    mock = replies(fields, clef())
    assert await run_router(mock) == (
        "router_error",
        None,
        {"exceptionType": "ValueError"},
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize("wrapped", [False, True])
async def test_truncated_clairic_response_skips_clef(wrapped):
    mock = replies(clairic(), clef(), truncated=True, wrapped=wrapped)
    assert await run_router(mock) == (
        "router_error",
        None,
        {"exceptionType": "ValueError"},
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("fields", "participant_names", None),
        ("fields", "participant_names", participants("乙")),
        ("fields", "participant_names", participants([42])),
        ("fields", "participant_names", participants(["乙"], [])),
        ("fields", "participant_names", participants(["乙"], ["0.90"])),
        ("fields", "participant_names", {"confidence": 0.90, "p_null": 0.05}),
        ("questions", "sharing", choice({"equal_split": 1.0})),
        (
            "questions",
            "sharing",
            choice({"personal": 0.90, "equal_split": 0.05, "other": 0.05, "extra": 0}),
        ),
        (
            "questions",
            "sharing",
            choice({"personal": 0.90, "equal_split": 0, "other": 1.01}),
        ),
        (
            "questions",
            "sharing",
            choice({"personal": 0.90, "equal_split": 0.10, "other": 0.10}),
        ),
        ("questions", "sharing", {**clef()["sharing"], "choice": "equal_split"}),
        ("questions", "sharing", {**clef()["sharing"], "choice": "unknown"}),
        ("questions", "multiple", noul(None)),
        ("questions", "instruction", noul(-0.01)),
    ],
)
async def test_malformed_answers(section, key, value):
    fields, questions = clairic(), clef()
    answers = fields if section == "fields" else questions
    if value is None:
        del answers[key]
    else:
        answers[key] = value
    reason, candidate, _ = await run_router(replies(fields, questions))
    assert (reason, candidate) == ("router_error", None)


async def test_explicit_null_participants_are_empty():
    fields = {**clairic(), "participant_names": participants(None)}
    assert (await run_router(replies(fields, clef())))[0] == "success"


async def test_amount_guess_without_source_is_rejected(monkeypatch):
    monkeypatch.setattr(router, "gate", lambda *_: (2000, {}))
    mock = replies(clairic("居酒屋", 2000), clef("equal_split"))
    assert await run_router(
        mock, request={**REQUEST, "text": "昨天晚上居酒屋兩人平分"}
    ) == ("mismatch", None, {"failedChecks": [{"check": "amountNotInText"}]})
    mock.assert_awaited_once()


def router_events(deps):
    return [
        call.args[0]
        for call in deps.log.call_args_list
        if call.args[0]["node"] == "route"
    ]


def graph_setup(setup):
    deps, adapter = setup
    deps.clock = lambda: 0
    adapter.persist_expense.side_effect = lambda _id, _hash, expense: {
        "expense": {**ROW, **expense},
        "replayed": False,
    }
    return deps, adapter


async def graph_run(deps, request, mock, *, mode="on", config=CONFIG, **callbacks):
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        deps.router_mode = mode
        deps.route_expense = partial(router.route_expense, client=client, **config)
        return await invoke(request, "synthetic-auth", deps, **callbacks)


@pytest.mark.parametrize(
    "case",
    [
        *json.loads((EVALS / "router-cases.json").read_text()),
        {
            "id": "explicit-date",
            "text": "12/12 買牛奶 167",
            "note": "牛奶",
            "amount": 167,
            "reason": "success",
            "ts": "2026-12-11T16:00:00.000Z",
        },
    ],
    ids=lambda case: case["id"],
)
async def test_router_fixture(setup, case, monkeypatch):
    paid_calls = 0

    async def reject_network(*_args, **_kwargs):
        nonlocal paid_calls
        paid_calls += 1
        raise AssertionError("Expected a mocked HTTP transport")

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", reject_network
    )
    deps, adapter = graph_setup(setup)
    request = {**REQUEST, "text": case["text"], "referenceDate": "2026-02-28"}
    if "ts" in case:
        request["referenceDate"] = "2026-12-14"
        adapter.load_context.return_value["today"] = "2026-12-14"
    if case.get("duplicateCaller"):
        adapter.load_context.return_value["members"].append(
            {**THIRD_MEMBER, "email": CONTEXT["currentUserEmail"]}
        )
    if case.get("thirdMember"):
        adapter.load_context.return_value["members"].append(THIRD_MEMBER)
    amount = case["amount"]
    deps.extract_entry.return_value["raw"] = {
        **RAW,
        "note": case["note"],
        "amount": amount,
    }
    fields = clairic(case["note"], case.get("guess", amount))
    fields["amount"]["confidence"] = case.get("confidence", 0.95)
    if case.get("shared"):
        fields["payer_name"] = field(case.get("payer", "我"))
        fields["participant_count"] = field(2)
    questions = clef(
        case.get("sharing", "equal_split" if case.get("shared") else "personal")
    )
    failure = case.get("failure")
    mock = replies(fields, questions, failure=500 if failure == "http" else failure)
    config = {**CONFIG, "gateway_url": ""} if failure == "configuration" else CONFIG
    if failure == "timeout":
        monkeypatch.setattr(router, "ROUTER_TIMEOUT", 0.001)
    analysis, correction, persisting = AsyncMock(), AsyncMock(), AsyncMock()
    expected = None
    if case["reason"] != "success":
        expected = await graph_run(deps, request, mock, mode="off")
        mock.assert_not_awaited()
        for method in (
            deps.extract_entry,
            adapter.persist_expense,
            adapter.consume_quota,
        ):
            method.reset_mock()
    result = await graph_run(
        deps,
        request,
        mock,
        config=config,
        on_analysis=analysis,
        on_correction=correction,
        on_persisting=persisting,
    )
    assert paid_calls == 0
    (event,) = router_events(deps)
    assert event["reason"] == case["reason"]
    assert ("failedChecks" in event) == (
        case["reason"] in {"low_confidence", "mismatch"}
    )
    adapter.consume_quota.assert_awaited_once()
    if expected is not None:
        assert result == expected
        deps.extract_entry.assert_awaited_once()
        if amount is None:
            assert result["status"] == "needs_input"
            assert result["purpose"] == "amount"
            assert {"field": "amount", "code": "missing"} in result["issues"]
            adapter.persist_expense.assert_not_awaited()
        if case["reason"] in {"ineligible", "configuration"}:
            mock.assert_not_awaited()
        return

    assert mock.await_count == 2
    assert event["status"] == "system_one"
    assert result["status"] == "created"
    assert result["metadata"] == {
        "model": router.ROUTER_MODEL,
        "promptVersion": router.ROUTER_PROMPT_VERSION,
        "inputTokens": 28,
        "outputTokens": 0,
        "elapsedMs": 0,
    }
    expense = result["expense"]
    assert (expense["note"], expense["amount"], expense["category_id"]) == (
        case["note"],
        amount,
        CATEGORY,
    )
    assert expense["payer_email"] == "a@example.test"
    if case.get("shared"):
        assert expense["scope"] == "household"
        assert expense["shares_json"] == {
            "a@example.test": 1000,
            "b@example.test": 1000,
        }
        assert expense["ts"] == "2026-02-26T16:00:00.000Z"
    else:
        assert expense["scope"] == "personal"
        assert expense["shares_json"] == {"a@example.test": amount}
        assert expense["ts"] == case.get("ts", "2026-02-27T16:00:00.000Z")
    deps.extract_entry.assert_not_awaited()
    adapter.persist_expense.assert_awaited_once()
    persisting.assert_awaited_once()
    analysis.assert_not_awaited()
    correction.assert_not_awaited()


@pytest.mark.parametrize(
    "case", json.loads((EVALS / "cases.json").read_text()), ids=lambda case: case["id"]
)
async def test_failing_router_is_equivalent_to_off(setup, case):
    deps, adapter = graph_setup(setup)
    adapter.load_context.return_value = deepcopy(case["context"])
    deps.extract_entry.return_value["raw"] = deepcopy(case["raw"])
    request = {
        **REQUEST,
        "text": case["text"],
        **{key: case[key] for key in ("history", "referenceDate") if key in case},
    }
    mock = AsyncMock(return_value=httpx.Response(500))
    expected = await graph_run(deps, request, mock, mode="off")
    mock.assert_not_awaited()
    assert await graph_run(deps, request, mock) == expected
    assert mock.await_count <= 1


@pytest.mark.parametrize("slow_router", [False, True])
async def test_shadow_uses_llm_and_logs_only_matches(setup, slow_router):
    deps, adapter = graph_setup(setup)
    request = {**REQUEST, "text": "午餐851"}
    mock = replies(clairic(), clef(), failure="timeout" if slow_router else None)
    expected = await graph_run(deps, request, mock, mode="off")
    cancelled = asyncio.Event()
    started = asyncio.Event()
    if slow_router:
        original = mock.side_effect

        async def cancellable(request):
            started.set()
            try:
                return await original(request)
            finally:
                cancelled.set()

        mock.side_effect = cancellable

        async def llm(*args):
            await started.wait()
            return deps.extract_entry.return_value

        deps.extract_entry.side_effect = llm

    adapter.persist_expense.reset_mock()
    assert await graph_run(deps, request, mock, mode="shadow") == expected
    adapter.persist_expense.assert_awaited_once()
    assert expected["metadata"]["promptVersion"] == PROMPT_VERSION
    (event,) = router_events(deps)
    assert event["status"] == "llm"
    if slow_router:
        assert event["reason"] == "shadow_timeout"
        await asyncio.wait_for(cancelled.wait(), 1)
        mock.assert_awaited_once()
    else:
        assert event["reason"] == "success"
        assert event["matches"] and all(event["matches"].values())
    assert all(
        secret not in str(event)
        for secret in (
            "午餐851",
            "851",
            "午餐",
            "甲",
            "乙",
            "a@example",
            "其他",
            CATEGORY,
            CONFIG["gateway_token"],
            CONFIG["workers_token"],
            "a" * 32,
        )
    )


async def test_shadow_task_error_preserves_response(setup):
    deps, _ = graph_setup(setup)
    expected = await invoke(REQUEST, "synthetic-auth", deps)
    shadow_task = None

    async def route(*_args):
        nonlocal shadow_task
        shadow_task = asyncio.current_task()
        return "mismatch", None, {}

    def clock():
        if asyncio.current_task() is shadow_task:
            raise RuntimeError("private exception message")
        return 0

    deps.clock = clock
    deps.route_expense = route
    deps.router_mode = "shadow"
    assert await invoke(REQUEST, "synthetic-auth", deps) == expected
    (event,) = router_events(deps)
    assert {
        key: value
        for key, value in event.items()
        if key not in {"requestId", "node", "elapsedMs"}
    } == {"status": "llm", "reason": "router_error", "exceptionType": "RuntimeError"}


async def test_fast_path_sse(setup):
    deps, _ = graph_setup(setup)
    deps.router_mode = "on"
    deps.stream_entry = AsyncMock()
    mock = replies(clairic(), clef())
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        deps.route_expense = partial(router.route_expense, client=client, **CONFIG)
        response = await client_response(
            deps,
            json=REQUEST,
            headers={
                "Authorization": "Bearer synthetic",
                "Accept": "text/event-stream; semantic-version=2",
            },
        )
    events = [line for line in response.text.splitlines() if line.startswith("event:")]
    assert events == ["event: persisting", "event: result"]
    deps.extract_entry.assert_not_awaited()
    deps.stream_entry.assert_not_awaited()


async def test_server_env_wiring_redacts_httpx_account(monkeypatch, caplog):
    monkeypatch.setenv("SEMANTIC_SYSTEM_ONE_MODE", "on")
    monkeypatch.setenv("SEMANTIC_AI_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("CF_AIG_TOKEN", CONFIG["gateway_token"])
    monkeypatch.setenv("CF_WORKERS_AI_TOKEN", CONFIG["workers_token"])
    monkeypatch.delenv("SEMANTIC_UPLOAD_BUCKET", raising=False)
    mock = replies(clairic(), clef())
    try:
        with caplog.at_level(logging.INFO, logger="httpx"):
            async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
                deps = environment_dependencies(client)
                assert deps.router_mode == "on"
                reason, _, _ = await deps.route_expense(REQUEST, CONTEXT, False)
                assert reason == "success"
        assert mock.await_count == 2
        assert "a" * 32 not in caplog.text
    finally:
        logging.getLogger("httpx").removeFilter(allow_httpx_log)


async def test_no_categories():
    mock = replies(clairic(), clef())
    assert await run_router(mock, context={**CONTEXT, "categories": []}) == (
        "mismatch",
        None,
        {"failedChecks": [{"check": "noCategories"}]},
    )
    mock.assert_not_awaited()


@pytest.mark.parametrize(
    "overrides,reason,checks",
    [
        (
            {"participant_names": participants(["甲", "乙"], [0.5, 0.6])},
            "low_confidence",
            [
                {"check": "participant", "score": 0.5, "threshold": 0.9},
                {"check": "participant", "score": 0.6, "threshold": 0.9},
            ],
        ),
        (
            {
                "note": field("午餐", 0.7),
                "participant_names": participants(["乙"], [0.6]),
            },
            "low_confidence",
            [
                {"check": "note", "score": 0.7, "threshold": 0.9},
                {"check": "participant", "score": 0.6, "threshold": 0.9},
            ],
        ),
        (
            {"payer_name": field("丙", 0.5), "amount": field(850, 0.95)},
            "mismatch",
            [
                {"check": "payerNotInText"},
                {"check": "payer", "score": 0.5, "threshold": 0.9},
                {"check": "amountMismatch"},
                {"check": "payerUnresolved"},
            ],
        ),
        (
            {"note": field(None, 0.7)},
            "low_confidence",
            [
                {"check": "note", "score": 0.7, "threshold": 0.9},
                {"check": "noteMissing"},
            ],
        ),
    ],
)
async def test_clairic_collects_across_checks(overrides, reason, checks):
    mock = replies({**clairic(), **overrides}, clef())
    assert await run_router(mock, request={**REQUEST, "text": "甲乙午餐851"}) == (
        reason,
        None,
        {"failedChecks": checks},
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize("confidence", [0.5, 0.9])
async def test_clairic_missing_email_preserves_first_failure(confidence):
    context = CONTEXT.copy()
    del context["currentUserEmail"]
    fields = clairic()
    fields["participant_names"] = participants(["我", "乙"], [confidence, 0.6])
    mock = replies(fields, clef())
    result = await run_router(
        mock, request={**REQUEST, "text": "我乙午餐851"}, context=context
    )
    if confidence == 0.9:
        assert result == ("router_error", None, {"exceptionType": "KeyError"})
    else:
        assert result == (
            "low_confidence",
            None,
            {
                "failedChecks": [
                    {"check": "participant", "score": score, "threshold": 0.9}
                    for score in (0.5, 0.6)
                ]
            },
        )
    mock.assert_awaited_once()


async def test_clairic_failed_checks_in_order():
    fields = clairic()
    fields.update(
        amount=field(851, 0.94, 0.06),
        note=field("午餐", 0.82),
        payer_name=field("我", 0.8),
        participant_count=field(2, 0.7),
    )
    mock = replies(fields, clef())
    assert await run_router(mock, request={**REQUEST, "text": "我午餐851"}) == (
        "low_confidence",
        None,
        {
            "failedChecks": [
                {"check": "amount", "score": 0.94, "threshold": 0.95},
                {"check": "amountNull", "score": 0.06, "threshold": 0.05},
                {"check": "note", "score": 0.82, "threshold": 0.9},
                {"check": "payer", "score": 0.8, "threshold": 0.9},
                {"check": "participantCount", "score": 0.7, "threshold": 0.9},
            ]
        },
    )
    mock.assert_awaited_once()


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("case", ["category", "note", "sharingOther", "multiple"])
async def test_failed_checks_log(setup, mode, case):
    deps, adapter = graph_setup(setup)
    adapter.load_context.return_value["categories"].append(OTHER_CATEGORY)
    fields, questions = clairic(), clef()
    reason = "category_only" if case == "category" else "low_confidence"
    if case == "note":
        fields["note"] = field("午餐", 0.81234)
        checks = [{"check": "note", "score": 0.81234, "threshold": 0.9}]
    elif case == "sharingOther":
        questions = clef("other")
        reason = "mismatch"
        checks = [{"check": "sharingOther"}]
    else:
        questions["category"] = choice({CATEGORY: 0.8, OTHER_CATEGORY["id"]: 0.2})
        checks = [{"check": "category", "score": 0.8, "threshold": 0.85}]
        if case == "multiple":
            questions.update(
                sharing=choice({"personal": 0.7, "equal_split": 0.2, "other": 0.1}),
                multiple=noul(0.3),
                instruction=noul(0.4),
            )
            checks.extend(
                [
                    {"check": "sharing", "score": 0.7, "threshold": 0.9},
                    {"check": "multiple", "score": 0.3, "threshold": 0.1},
                    {"check": "instruction", "score": 0.4, "threshold": 0.1},
                ]
            )
    mock = replies(fields, questions)
    expected = await graph_run(deps, REQUEST, mock, mode="off")
    deps.extract_entry.reset_mock()
    assert await graph_run(deps, REQUEST, mock, mode=mode) == expected
    deps.extract_entry.assert_awaited_once()
    assert mock.await_count == (1 if case == "note" else 2)
    (event,) = router_events(deps)
    assert event == {
        "requestId": REQUEST["requestId"],
        "node": "route",
        "status": "llm",
        "elapsedMs": 0,
        "mode": mode,
        "reason": reason,
        "routerMs": 0,
        "failedChecks": checks,
    }
    assert all(
        secret not in str(event)
        for secret in (REQUEST["text"], "午餐", "甲", "乙", "其他", "交通", CATEGORY)
    )
