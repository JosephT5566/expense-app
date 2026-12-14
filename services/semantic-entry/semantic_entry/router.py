"""Conservative System One routing for first-turn text expenses."""

import asyncio
import re
import unicodedata
from math import fsum
from typing import Literal

import httpx

from .contracts import JSON, safe_integer
from .date_parse import DATE_UNCERTAIN, parse_expense_date, strip_date_tokens
from .enrich import UNIT_PRICE
from .errors import SemanticError
from .gateway import resolve_gateway
from .normalize import MAX_EXPENSE_AMOUNT, resolve_member

Mode = Literal["off", "shadow", "on"]
Reason = Literal[
    "ineligible",
    "configuration",
    "router_timeout",
    "router_error",
    "low_confidence",
    "mismatch",
    "validation_failed",
    "success",
    "shadow_timeout",
]
RouteResult = tuple[Reason, JSON | None, JSON]
ROUTER_MODEL = "workers-ai:clairic+clef"
ROUTER_PROMPT_VERSION = "system-one-router-v1"
ROUTER_TIMEOUT = 3.0
AMOUNT_CONFIDENCE = 0.95
AMOUNT_NULL_LIMIT = 0.05
FIELD_CONFIDENCE = 0.90
CATEGORY_CONFIDENCE = 0.85
SHARING_CONFIDENCE = 0.90
YES_LIMIT = 0.10

AMOUNT = re.compile(r"[0-9]{1,3}(?:[,，][0-9]{3})+|[0-9]+")
UNSUPPORTED = re.compile(
    r"[０-９]|退款|退費|退貨|撤回|取消|撤銷|刪除|更正|修正|改成|改為|改一下|"
    r"(?<![a-z])(?:USD|JPY|EUR|CNY|RMB|HKD|KRW|GBP|AUD|CAD|SGD|THB|refund|undo|correct)(?![a-z])|"
    r"外幣|美金|美元|日圓|日元|日幣|歐元|人民幣|港幣|韓元|英鎊|泰銖|澳幣|[$＄€¥￥£₩]|"
    r"貴|便宜|比較多|比較少|多付|少付|多出|少出|比例|各付|各出|我出|他出|她出|"
    r"差|百分之|單價|每位|每張|每個人|每個|%|％",
    re.IGNORECASE | re.ASCII,
)
UNSUPPORTED_NUMBER = re.compile(
    r"[零〇一二兩三四五六七八九十百千萬億]+\s*(?:元|塊|圓|百|千|萬)|"
    r"(?:[-−＋+]|負)\s*[0-9]|[.．][0-9]|[0-9][eE][+-]?[0-9]|"
    r"第\s*[0-9]|[0-9]\s*[人位個份張次杯碗件天晚月日號點時分歲%]|"
    r"(?:每人|一個人|一位|一張)\s*[零〇一二兩三四五六七八九十百千萬億]"
)


def parse_mode(value: str | None) -> Mode:
    if value == "on":
        return "on"
    if value == "shadow":
        return "shadow"
    return "off"


def gate(
    request: JSON, context: JSON, has_history_tool: bool
) -> tuple[int, JSON] | None:
    text = request["text"]
    if (
        has_history_tool
        or request.get("history")
        or request.get("images")
        or len(text) > 80
        or UNSUPPORTED.search(text)
        or DATE_UNCERTAIN.search(text)
        or UNIT_PRICE.search(text)
    ):
        return None
    date = parse_expense_date(text, context["today"], context.get("referenceDate"))
    if date["status"] not in ("absent", "resolved"):
        return None
    amount_text = strip_date_tokens(text)
    if UNSUPPORTED_NUMBER.search(amount_text):
        return None
    matches = AMOUNT.findall(amount_text)
    if len(matches) != 1:
        return None
    digits = matches[0].replace(",", "").replace("，", "")
    return int(digits), {"kind": date["kind"] or "missing", "value": date["value"]}


def resolve_workers_ai(
    gateway_url: str, gateway_token: str, workers_token: str
) -> tuple[str, dict[str, str]] | None:
    if (
        not all(
            token
            and token.isascii()
            and token.isprintable()
            and not any(ch.isspace() for ch in token)
            for token in (gateway_token, workers_token)
        )
        or not gateway_url
    ):
        return None
    try:
        gateway, headers = resolve_gateway(gateway_url, gateway_token, "", "router")
    except SemanticError:
        return None
    account, gateway_id, _ = gateway.rsplit("/", 3)[1:]
    headers.pop("x-goog-api-key")
    headers.update(
        {
            "Authorization": f"Bearer {workers_token}",
            "cf-aig-gateway-id": gateway_id,
        }
    )
    # UNVERIFIED: Gateway docs show this header on chat completions, not /ai/run.
    return (
        f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/cloudflare",
        headers,
    )


CLAIRIC_FIELDS: dict[str, JSON] = {
    # UNVERIFIED: Effect of instructions on note quality.
    "note": {
        "type": "text",
        "instructions": "支出品項或消費名稱的原文片段，不含金額與動作",
    },
    "amount": {"type": "number", "integer": True, "instructions": "台幣支出總金額"},
    "payer_name": {"type": "text", "instructions": "明示付款人的原文名稱，沒提到則空"},
    "participant_names": {
        "type": "list",
        "items": "text",
        "instructions": "明示分攤對象的原文名稱，沒點名則空",
    },
    "participant_count": {
        "type": "number",
        "integer": True,
        "instructions": "明示的分攤人數，未指定則空",
    },
}


def probability(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value <= 1
    ):
        raise ValueError("Invalid probability")
    return float(value)


def parse_workers_response(
    payload: JSON, definitions: dict[str, JSON], *, section: str
) -> tuple[JSON, int]:
    # UNVERIFIED: Whether REST /ai/run wraps answers in a result object.
    result = payload.get("result", payload)
    if section == "fields" and (
        payload.get("truncated") is True or result.get("truncated") is True
    ):
        raise ValueError("Truncated Clairic result")
    answers = result["answers"]
    tokens = result.get("usage", payload.get("usage", {})).get("input_tokens", 0)
    if type(tokens) is not int or tokens < 0 or payload.get("success") is False:
        raise ValueError("Invalid Workers AI result")
    parsed: JSON = {}
    for key, definition in definitions.items():
        answer = answers[key]
        if section == "fields":
            if answer.get("valid") is False or answer.get("complete") is False:
                raise ValueError("Invalid or incomplete Clairic answer")
            value = answer["value"]
            if definition["type"] == "list":
                if value is None:
                    parsed[key] = []
                    continue
                confidences = answer.get("confidences")
                if (
                    not isinstance(value, list)
                    or not all(isinstance(name, str) for name in value)
                    or not isinstance(confidences, list)
                    or len(value) != len(confidences)
                ):
                    raise ValueError("Invalid participant names or confidences")
                parsed[key] = [
                    (name, probability(confidence))
                    for name, confidence in zip(value, confidences, strict=True)
                ]
            else:
                parsed[key] = (
                    value,
                    probability(answer["confidence"]),
                    probability(answer["p_null"]),
                )
        elif definition["type"] == "choice":
            options = answer["probabilities"]
            if (
                not isinstance(options, dict)
                or options.keys() != definition["criteria"].keys()
            ):
                raise ValueError("Unexpected choice options")
            scores = {
                option: probability(options[option])
                for option in definition["criteria"]
            }
            choice = answer.get("choice")
            if (
                not 0.99 <= fsum(scores.values()) <= 1.01
                or not isinstance(choice, str)
                or choice not in scores
                or scores[choice] != max(scores.values())
            ):
                raise ValueError("Invalid choice probabilities or selection")
            parsed[key] = (choice, scores[choice])
        else:
            parsed[key] = probability(answer["noul"])
    return parsed, tokens


def clairic_values(
    fields: JSON, text: str, expected_amount: int, context: JSON
) -> tuple[Reason, JSON | None]:
    amount, confidence, p_null = fields["amount"]
    note, note_confidence, _ = fields["note"]
    payer, payer_confidence, _ = fields["payer_name"]
    participants = fields["participant_names"]
    count, count_confidence, _ = fields["participant_count"]
    if (
        (amount is not None and type(amount) not in (int, float))
        or (note is not None and not isinstance(note, str))
        or (payer is not None and not isinstance(payer, str))
        or (count is not None and type(count) not in (int, float))
    ):
        raise ValueError("Invalid Clairic value")
    source = text.casefold()
    if payer is not None and (not payer or payer.casefold() not in source):
        return "mismatch", None
    if (
        confidence < AMOUNT_CONFIDENCE
        or p_null > AMOUNT_NULL_LIMIT
        or note_confidence < FIELD_CONFIDENCE
        or (payer is not None and payer_confidence < FIELD_CONFIDENCE)
        or (count is not None and count_confidence < FIELD_CONFIDENCE)
    ):
        return "low_confidence", None
    # UNVERIFIED: Clairic spans on Traditional Chinese. Check source text directly.
    if (
        not safe_integer(amount, 1)
        or amount != expected_amount
        or amount > MAX_EXPENSE_AMOUNT
        or not any(
            int(digits.replace(",", "").replace("，", "")) == expected_amount
            for digits in AMOUNT.findall(text)
        )
        or not note
        or not 1 <= len(note.strip()) <= 40
        or note.strip() not in text
        or any(unicodedata.category(char) in {"Cc", "Cf"} for char in note)
        or AMOUNT.search(note)
        or (count is not None and not safe_integer(count, 1))
    ):
        return "mismatch", None
    payer_member = None
    if payer is not None:
        payer_member, error = resolve_member(payer, context)
        if error:
            return "mismatch", None
    names = []
    ids: list[str] = []
    for name, name_confidence in participants:
        if not name or name.casefold() not in source:
            return "mismatch", None
        if name_confidence < FIELD_CONFIDENCE:
            return "low_confidence", None
        member, error = resolve_member(name, context)
        if error or member is None or member["id"] in ids:
            return "mismatch", None
        names.append(name)
        ids.append(member["id"])
    return "success", {
        "amount": int(amount),
        "note": note.strip(),
        "payer": payer_member,
        "payer_name": payer,
        "names": names,
        "ids": ids,
        "count": count,
    }


def map_extraction(
    fields: JSON,
    decisions: JSON,
    categories: dict[str, str],
    request: JSON,
    context: JSON,
    date: JSON,
) -> tuple[Reason, JSON | None]:
    category, category_confidence = (
        (next(iter(categories)), 1.0) if len(categories) == 1 else decisions["category"]
    )
    sharing, sharing_confidence = decisions["sharing"]
    if (
        category_confidence < CATEGORY_CONFIDENCE
        or sharing_confidence < SHARING_CONFIDENCE
        or decisions["multiple"] > YES_LIMIT
        or decisions["instruction"] > YES_LIMIT
    ):
        return "low_confidence", None
    if category not in categories or sharing not in ("personal", "equal_split"):
        return "mismatch", None
    payer = fields["payer"]
    ids = fields["ids"]
    count = fields["count"]
    shared = sharing == "equal_split"
    if not shared:
        if (
            ids
            or (count is not None and count != 1)
            or (payer is not None and payer["email"] != context["currentUserEmail"])
        ):
            return "mismatch", None
    else:
        if len(ids) == 1:
            caller, _ = resolve_member("我", context)
            if (
                caller is None
                or caller["id"] in ids
                or not re.search(
                    r"[與跟和]\s*" + re.escape(fields["names"][0]),
                    request["text"],
                    re.IGNORECASE,
                )
            ):
                return "mismatch", None
            ids = [caller["id"], *ids]
        elif not ids:
            text = request["text"].casefold()
            payer_name = (fields["payer_name"] or "").casefold()
            if re.search(r"[與跟和幫替]\s*[^\W我]", text) or any(
                identifier in text and identifier not in {"", "我", payer_name}
                for member in context["members"]
                if member["email"].casefold() != context["currentUserEmail"].casefold()
                for identifier in (
                    member["name"].casefold(),
                    member["email"].casefold(),
                )
            ):
                return "mismatch", None
            ids = [member["id"] for member in context["members"]]
        if (
            len(set(ids)) < 2
            or len(set(ids)) != len(ids)
            or (count is not None and count != len(ids))
        ):
            return "mismatch", None
    return "success", {
        "note": fields["note"],
        "amount": fields["amount"],
        "currency": None,
        "date": date,
        "payerId": payer["id"] if shared and payer is not None else None,
        "scope": "household" if shared else "personal",
        "hasSharedIntent": shared,
        "splitMemberIds": ids if shared else None,
        "categoryId": category,
        "unsupportedReason": None,
        "shares": None,
        "splitDifference": None,
        "splitRatio": None,
        "amountBasis": "total",
        "unitAmount": None,
        "participantCount": count if shared else None,
    }


async def route_expense(
    request: JSON,
    context: JSON,
    has_history_tool: bool,
    *,
    client: httpx.AsyncClient,
    gateway_url: str,
    gateway_token: str,
    workers_token: str,
) -> RouteResult:
    config = resolve_workers_ai(gateway_url, gateway_token, workers_token)
    if config is None:
        return "configuration", None, {}
    base, headers = config

    async def call(model: str, **body: JSON) -> JSON:
        response = await client.post(
            f"{base}/{model}",
            headers=headers,
            json={"model": model, "state": request["text"], **body},
            follow_redirects=False,
        )
        response.raise_for_status()
        payload: JSON = response.json()
        return payload

    try:
        eligible = gate(request, context, has_history_tool)
        if eligible is None:
            return "ineligible", None, {}
        expected_amount, date = eligible
        categories = {cat["id"]: cat["name"] for cat in context["categories"]}
        if not categories:
            return "mismatch", None, {}
        async with asyncio.timeout(ROUTER_TIMEOUT):
            payload = await call("clairic", fields=CLAIRIC_FIELDS)
            answers, clairic_tokens = parse_workers_response(
                payload, CLAIRIC_FIELDS, section="fields"
            )
            reason, fields = clairic_values(
                answers, request["text"], expected_amount, context
            )
            if fields is None:
                return reason, None, {}
            # UNVERIFIED: Clef behavior with Traditional Chinese instructions.
            questions: dict[str, JSON] = {
                "sharing": {
                    "type": "choice",
                    "instructions": "判斷這筆支出的分攤方式。",
                    "criteria": {
                        "personal": "個人支出",
                        "equal_split": "明確平分或一起分攤",
                        "other": "自訂金額、比例、差額、單價或不確定",
                    },
                },
                "multiple": {"type": "noul", "instructions": "是否包含多筆支出？"},
                "instruction": {
                    "type": "noul",
                    "instructions": "是否為退款、撤回、更正或指令？",
                },
            }
            if len(categories) != 1:
                questions["category"] = {
                    "type": "choice",
                    "instructions": "選出最符合這筆支出的分類。",
                    "criteria": categories,
                }
            payload = await call("clef", questions=questions)
            decisions, clef_tokens = parse_workers_response(
                payload,
                questions,
                section="questions",
            )
            reason, raw = map_extraction(
                fields, decisions, categories, request, context, date
            )
            if raw is None:
                return reason, None, {}
            return (
                "success",
                {
                    "raw": raw,
                    "analysis": "",
                    "model": ROUTER_MODEL,
                    "inputTokens": clairic_tokens + clef_tokens,
                    "outputTokens": 0,
                },
                {},
            )
    except (TimeoutError, httpx.TimeoutException):
        return "router_timeout", None, {}
    except httpx.HTTPStatusError as error:
        return "router_error", None, {"upstreamHttpStatus": error.response.status_code}
    except Exception as error:
        return "router_error", None, {"exceptionType": type(error).__name__}
