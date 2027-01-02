"""Rule-selected questions rebuilt from caller-scoped context on every turn."""

import json
import logging
import math
import re
import unicodedata
from copy import deepcopy
from fractions import Fraction
from itertools import combinations
from uuid import NAMESPACE_URL, uuid5

from .contracts import JSON, MAX_OPTIONS
from .enrich import (
    _current_member,
    _resolved_payer,
    infer_unit_amount,
)
from .entry_defaults import resolve_member
from .normalize import equal_shares, split_shares
from .same_split import historical_shares

QUESTIONS = {
    "amount": "這筆支出的台幣總金額是多少？請提供 1 到 9,999,999,999 元之間的整數。",
    "note": "這筆支出是買了什麼或支付什麼費用？",
    "date": "這筆支出實際發生在哪一天？請提供今天、昨天，或完整的年月日。",
    "payerId": "這筆支出由誰付款？個人支出只能記錄你自己的付款。",
    "members": "請選擇尚未確認的付款人或分攤成員。",
    "splitMemberIds": "請選擇要一起分攤的成員。",
    "sharedIntent": "這筆支出由別人付款。這是你們一起的支出嗎？",
    "amountBasis": "這筆金額是每人還是總額？",
    "categoryId": "這筆支出屬於哪個既有分類？",
    "currency": "目前只支援台幣支出。你能提供實際支付的台幣金額嗎？不能由我換算匯率。",
    "shares": "請確認每人的整數分攤金額。",
}
ENTITY_FIELDS = ("payerId", "members", "splitMemberIds", "categoryId")
SCHEDULED_QUESTIONS = {
    **QUESTIONS,
    "kind": "這筆排程是單次未來支出，還是週期排程？",
    "recurrenceRule": "這筆週期排程要多久重複一次？",
    "recurrenceWeekday": "這筆每週排程要在星期幾執行？",
    "recurrenceMonthDay": "這筆每月排程要在每月的幾號執行？請輸入 1 到 31 的整數。",
    "date": "這筆排程預定在哪一天執行？請提供未來的完整年月日。",
}
SCHEDULED_KIND_OPTIONS = (
    ("kind:one_time", "單次未來支出"),
    ("kind:recurring", "週期排程"),
)
RECURRENCE_RULE_OPTIONS = (
    ("recurrence:daily", "每天"),
    ("recurrence:weekly", "每週"),
    ("recurrence:monthly", "每月"),
)
RECURRENCE_WEEKDAY_OPTIONS = (
    ("weekday:0", "週日"),
    ("weekday:1", "週一"),
    ("weekday:2", "週二"),
    ("weekday:3", "週三"),
    ("weekday:4", "週四"),
    ("weekday:5", "週五"),
    ("weekday:6", "週六"),
)
SCHEDULED_OPTION_FIELDS = ("kind", "recurrenceRule", "recurrenceWeekday")
SHARED_INTENT_OPTIONS = (
    ("shared:together", "是，兩人分攤（{name}付款）"),
    ("shared:more", "還有其他人一起分攤"),
    ("shared:personal", "不是，這是我的個人支出（個人支出不能記錄別人付款）"),
)


def entity_options(field: str, context: JSON) -> list[JSON]:
    key = "categories" if field == "categoryId" else "members"
    items = context.get(key, [])
    visible = items[:MAX_OPTIONS]
    # Keep complete labels in the 300-character numbered fallback, including hints.
    labels = [
        unicodedata.normalize("NFC", " ".join(item["name"].split()))[:60]
        or item["id"][:60]
        for item in visible
    ]
    used = {label.casefold() for label in labels}
    options = []
    for index, (item, label) in enumerate(zip(visible, labels, strict=True)):
        if sum(other.casefold() == label.casefold() for other in labels) > 1:
            serial = index + 1
            while True:
                hint = f" ({item.get('email', item['id'])[:36]} #{serial})"
                candidate = label[: 60 - len(hint)] + hint
                if candidate.casefold() not in used:
                    label = candidate
                    break
                serial += 1
        used.add(label.casefold())
        options.append({"id": item["id"], "label": label})
    return options


def split_options(split: JSON, context: JSON) -> list[JSON]:
    emails = split["emails"]
    amount = split["amount"]
    names = {
        m["email"]: unicodedata.normalize("NFC", " ".join(m["name"].split()))
        for m in context["members"]
    }

    def label(shares: JSON, budget: int = 80) -> str:
        budget = min(budget, 48 if len(shares) == 2 else 80)
        part_budget = (budget - len(shares) + 1) // len(shares)
        return "、".join(
            f"{names[e][: max(1, part_budget - len(str(v)) - 3)]} {v} 元"
            for e, v in shares.items()
        )

    equal = equal_shares(amount, emails)
    options = [
        {
            "id": "equal",
            "label": "平均分攤：" + label(equal, 43 if len(emails) == 2 else 75),
        }
    ]
    difference = split.get("difference")
    if (
        len(emails) == 2
        and isinstance(difference, (int, float))
        and not isinstance(difference, bool)
        and math.isfinite(difference)
    ):
        caller = context["currentUserEmail"]
        if caller in emails:
            other = next(e for e in emails if e != caller)
            target = (Fraction(amount) + Fraction(str(difference))) / 2
            for own in (math.ceil(target), math.floor(target)):
                if 0 <= own <= amount:
                    identifier = f"split:{own}:{amount - own}"
                    if not any(o["id"] == identifier for o in options):
                        options.append(
                            {
                                "id": identifier,
                                "label": label({caller: own, other: amount - own}),
                            }
                        )
    historical = split.get("historicalShares")
    if historical is not None:
        binding = json.dumps([historical, split["historicalRelation"]], sort_keys=True)
        options.insert(
            1,
            {
                "id": "history:" + str(uuid5(NAMESPACE_URL, binding)),
                "label": "沿用上次分攤：" + label(historical, 70),
            },
        )
    options.append({"id": "custom", "label": "我來指定每人金額"})
    return [{**o, "label": o["label"][:80]} for o in options[:4]]


def _payer_display_name(context: JSON, extraction: JSON | None = None) -> str:
    raw = extraction or {}
    payer = _resolved_payer(raw, context) if raw else None
    if payer and payer.get("email") != context.get("currentUserEmail"):
        return payer.get("name") or payer.get("email") or "對方"
    return "對方"


def shared_intent_options(context: JSON, extraction: JSON | None = None) -> list[JSON]:
    name = _payer_display_name(context, extraction)
    return [
        {"id": option_id, "label": label.format(name=name)}
        for option_id, label in SHARED_INTENT_OPTIONS
    ]


def amount_basis_options(amount: int) -> list[JSON]:
    return [
        {"id": "amount-basis:per_person", "label": f"每人 {amount} 元"},
        {"id": "amount-basis:total", "label": f"總額 {amount} 元"},
    ]


def scheduled_options(field: str) -> list[JSON]:
    pairs = (
        SCHEDULED_KIND_OPTIONS
        if field == "kind"
        else RECURRENCE_RULE_OPTIONS
        if field == "recurrenceRule"
        else RECURRENCE_WEEKDAY_OPTIONS
        if field == "recurrenceWeekday"
        else ()
    )
    return [{"id": option_id, "label": label} for option_id, label in pairs]


def contextual_question(
    field: str,
    context: JSON,
    split: JSON | None = None,
    extraction: JSON | None = None,
    *,
    scheduled: bool = False,
    issue_code: str | None = None,
) -> str:
    question = (SCHEDULED_QUESTIONS if scheduled else QUESTIONS)[field]
    if field == "sharedIntent":
        name = _payer_display_name(context, extraction)
        question = f"{name}付了這筆錢。這是你和{name}一起的支出嗎？"
    if field == "amountBasis":
        raw = extraction or {}
        amount = raw.get("unitAmount") or raw.get("amount")
        if not isinstance(amount, (int, float)) or amount != int(amount):
            amount = infer_unit_amount("")
        amount = int(amount) if amount else 0
        question = f"{amount} 元是每人還是總額？"
    if field == "date":
        if scheduled:
            today = context.get("today")
            if issue_code == "not_future":
                if (extraction or {}).get("kind") == "recurring":
                    question = (
                        f"排程開始日期不能早於今天（{today}，台灣日期），請提供今天或未來的完整年月日。"
                        if today
                        else "排程開始日期不能早於今天，請提供今天或未來的完整年月日。"
                    )
                else:
                    question = (
                        f"排程日期必須晚於今天（{today}，台灣日期），請提供未來的完整年月日。"
                        if today
                        else "排程日期必須晚於今天，請提供未來的完整年月日。"
                    )
            elif today:
                question = f"這筆排程預定在哪一天執行？請提供晚於今天（{today}，台灣日期）的完整年月日。"
        else:
            baseline = context.get("referenceDate", context.get("today"))
            if baseline:
                question = f"這筆支出實際發生在哪一天？本次「今天」固定為 {baseline}（台灣日期）；也可提供完整年月日。"
    if field == "shares" and split is not None:
        difference = split.get("difference")
        question = f"總額 {int(split['amount'])} 元"
        if (
            isinstance(difference, (int, float))
            and not isinstance(difference, bool)
            and math.isfinite(difference)
        ):
            difference_text = (
                str(int(difference))
                if difference == int(difference)
                else repr(difference)
            )
            question += f"；你的金額比另一位多 {difference_text} 元"
        question += "。請確認每人的整數分攤金額。"
    return question


def make_question(
    field: str,
    request: JSON,
    context: JSON,
    *,
    turn: int | None = None,
    split: JSON | None = None,
    extraction: JSON | None = None,
    scheduled: bool = False,
    issue_code: str | None = None,
) -> JSON:
    index = len(request.get("history", [])) if turn is None else turn
    if field == "amountBasis":
        raw = extraction or {}
        basis_amount = raw.get("unitAmount") or raw.get("amount")
        basis_amount = (
            int(basis_amount)
            if isinstance(basis_amount, (int, float))
            and basis_amount == int(basis_amount)
            else 0
        )
    else:
        basis_amount = 0
    options = (
        entity_options(field, context)
        if field in ENTITY_FIELDS
        else split_options(split, context)
        if field == "shares" and split
        else shared_intent_options(context, extraction)
        if field == "sharedIntent"
        else amount_basis_options(basis_amount)
        if field == "amountBasis"
        else scheduled_options(field)
        if scheduled and field in SCHEDULED_OPTION_FIELDS
        else []
    )
    question = contextual_question(
        field,
        context,
        split,
        extraction,
        scheduled=scheduled,
        issue_code=issue_code,
    )
    if 0 < len(options) <= 4:
        # Four labels of at most 80 characters must also fit the legacy 300-character question.
        budget = max(1, (300 - len(question) - 20) // len(options))
        question += "\n" + "\n".join(
            f"{i + 1}. {o['label'][:budget]}" for i, o in enumerate(options)
        )
    binding = json.dumps(
        [
            request["requestId"],
            request.get("referenceDate"),
            index,
            field,
            question,
            options,
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    key = "categories" if field == "categoryId" else "members"
    truncated = field in ENTITY_FIELDS and len(context.get(key, [])) > MAX_OPTIONS
    return {
        "questionId": str(uuid5(NAMESPACE_URL, binding)),
        "question": question,
        "options": options,
        "allowFreeText": not options or truncated,
        "purpose": "category"
        if field == "categoryId"
        else "payer"
        if field == "payerId"
        else "split"
        if field == "shares"
        else "member"
        if field in ENTITY_FIELDS
        else field,
    }


def first_issue(issues: list[JSON]) -> JSON:
    # Identity must be settled before offering monetary split interpretations.
    return next(
        (
            i
            for i in issues
            if i["field"] in ("sharedIntent", "payerId", "members", "splitMemberIds")
        ),
        issues[0],
    )


def log_truncation(result: JSON, context: JSON) -> None:
    if (
        result["status"] != "needs_input"
        or not result["allowFreeText"]
        or not result["options"]
    ):
        return
    field = first_issue(result["issues"])["field"]
    key = "categories" if field == "categoryId" else "members"
    logging.getLogger(__name__).warning(
        json.dumps({"field": field, "count": len(context[key])})
    )


def clarification_result(
    validation: JSON,
    request: JSON,
    context: JSON | None = None,
    *,
    scheduled: bool = False,
) -> JSON:
    issues = validation["issues"]
    allowed_questions = SCHEDULED_QUESTIONS if scheduled else QUESTIONS
    repairable = bool(issues) and all(
        i["field"] in allowed_questions and i["code"] != "configuration" for i in issues
    )
    if repairable and len(request.get("history", [])) < 3:
        first = first_issue(issues)
        if (
            first["field"] in ("payerId", "members", "splitMemberIds")
            and len((context or {}).get("members", [])) == 1
        ):
            return {
                "status": "rejected",
                "requestId": request["requestId"],
                "issues": issues,
            }
        field = first["field"]
        extraction = validation.get("extraction")
        if scheduled and isinstance(extraction, dict):
            kind = extraction.get("kind")
            rule = extraction.get("recurrenceRule")
            if kind == "one_time" and field in (
                "recurrenceRule",
                "recurrenceWeekday",
                "recurrenceMonthDay",
            ):
                field = "kind"
            elif kind == "recurring" and (
                (field == "recurrenceWeekday" and rule != "weekly")
                or (field == "recurrenceMonthDay" and rule != "monthly")
            ):
                field = "recurrenceRule"
        return {
            "status": "needs_input",
            "requestId": request["requestId"],
            "issues": issues,
            **make_question(
                field,
                request,
                context or {},
                split=validation.get("splitContext"),
                extraction=extraction,
                scheduled=scheduled,
                issue_code=first["code"] if field == first["field"] else None,
            ),
        }
    return {"status": "rejected", "requestId": request["requestId"], "issues": issues}


def split_context(raw: JSON, context: JSON, question: str = "") -> JSON | None:
    ids = raw.get("splitMemberIds") or []
    emails = []
    for identifier in ids:
        member, _ = resolve_member(identifier, context)
        if member is not None and member["email"] not in emails:
            emails.append(member["email"])
    amount = raw.get("amount")
    if (
        not isinstance(amount, (int, float))
        or isinstance(amount, bool)
        or not math.isfinite(amount)
        or amount <= 0
        or int(amount) != amount
        or len(emails) < 2
    ):
        return None
    difference = raw.get("splitDifference")
    if difference is None:
        match = re.search(
            r"你的金額比另一位多 (-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) 元", question
        )
        if match:
            difference = float(match[1])
    return {"amount": int(amount), "emails": sorted(emails), "difference": difference}


def apply_answers(
    raw: JSON,
    request: JSON,
    context: JSON,
    *,
    historical: JSON | None = None,
    scheduled: bool = False,
) -> tuple[JSON, bool, bool]:
    """Validate option IDs against fresh options; apply trusted IDs without model guessing.

    UUIDs bind a question to its request, turn and current option list, without a
    checkpointer. They are correlation IDs; authorization comes from fresh context.
    """
    result = deepcopy(raw)
    custom = False
    history = request.get("history", [])
    for index, turn in enumerate(history):
        structured = "optionId" in turn
        matched = False
        # make_question embeds numbered options only for small, complete lists.
        # Keep those protected even if a new extraction changes the payer,
        # amount or split and we can no longer reproduce the original labels.
        option_only = "\n1. " in turn["question"]
        candidates: list[tuple[str, JSON | None, JSON | None]] = [
            (field, None, None)
            for field in (
                *ENTITY_FIELDS,
                "sharedIntent",
                "amountBasis",
                *(SCHEDULED_OPTION_FIELDS if scheduled else ()),
            )
        ]
        if scheduled:
            caller_email = context.get("currentUserEmail")
            for member in context.get("members", []):
                if member.get("email") != caller_email and member.get("id"):
                    candidates.append(("sharedIntent", None, {"payerId": member["id"]}))
            basis_match = re.match(r"^(\d+) 元是每人還是總額？", turn["question"])
            if basis_match:
                basis_amount = int(basis_match[1])
                if basis_amount > 0:
                    candidates.append(
                        ("amountBasis", None, {"unitAmount": basis_amount})
                    )
        original_split = split_context(result, context, turn["question"])
        if historical is not None:
            candidates.append(("shares", historical, None))
        if original_split is not None:
            candidates.append(("shares", original_split, None))
        # Monetary data can be restated by a client, but participants must come
        # from fresh context. Rebuild prior split questions independently of the
        # model's latest interpretation, which may already include the answer.
        total = re.match(r"總額 (\d+) 元", turn["question"])
        difference_match = re.search(
            r"你的金額比另一位多 (-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) 元",
            turn["question"],
        )
        if total:
            emails = sorted({m["email"] for m in context["members"][:4]})
            for count in range(2, len(emails) + 1):
                for participants in combinations(emails, count):
                    candidates.append(
                        (
                            "shares",
                            {
                                "amount": int(total[1]),
                                "emails": list(participants),
                                "difference": float(difference_match[1])
                                if difference_match
                                else None,
                            },
                            None,
                        )
                    )
        for field, split, candidate_extraction in candidates:
            expected = make_question(
                field,
                request,
                context,
                turn=index,
                split=split,
                extraction=candidate_extraction
                if candidate_extraction is not None
                else result,
                scheduled=scheduled,
            )
            if expected["question"] != turn["question"]:
                continue
            option_only = bool(expected["options"]) and not expected["allowFreeText"]
            if structured:
                if expected["questionId"] != turn.get("questionId"):
                    continue
                chosen = next(
                    (o for o in expected["options"] if o["id"] == turn["optionId"]),
                    None,
                )
                if chosen is None or chosen["label"] != turn["answer"]:
                    return result, False, False
            else:
                chosen = next(
                    (
                        o
                        for number, o in enumerate(expected["options"], 1)
                        if not o["id"].startswith("history:")
                        and turn["answer"] in (str(number), o["label"])
                    ),
                    None,
                )
                if chosen is None:
                    continue
            matched = True
            if field == "sharedIntent":
                if candidate_extraction is not None and candidate_extraction.get(
                    "payerId"
                ):
                    result["payerId"] = candidate_extraction["payerId"]
                if chosen["id"] == "shared:together":
                    result["sharedIntentConfirmed"] = "together"
                    result["scope"] = "household"
                    result["hasSharedIntent"] = True
                    caller = _current_member(context)
                    payer = _resolved_payer(result, context)
                    if caller and payer:
                        result["splitMemberIds"] = [caller["id"], payer["id"]]
                        result["participantCount"] = 2
                elif chosen["id"] == "shared:more":
                    result["sharedIntentConfirmed"] = "more"
                    result["scope"] = "household"
                    result["hasSharedIntent"] = True
                    payer = _resolved_payer(result, context)
                    if payer and not result.get("splitMemberIds"):
                        result["splitMemberIds"] = [payer["id"]]
                elif chosen["id"] == "shared:personal":
                    result["sharedIntentConfirmed"] = "personal"
                    result["scope"] = "personal"
                    result["hasSharedIntent"] = False
                    result["splitMemberIds"] = None
            elif field == "amountBasis":
                matched_basis_amount = (
                    candidate_extraction.get("unitAmount")
                    if candidate_extraction is not None
                    else None
                )
                amount = (
                    matched_basis_amount
                    if matched_basis_amount is not None
                    else (result.get("unitAmount") or result.get("amount"))
                )
                if chosen["id"] == "amount-basis:per_person":
                    result["amountBasis"] = "per_person"
                    result["amountBasisConfirmed"] = "per_person"
                    if (
                        isinstance(amount, (int, float))
                        and amount == int(amount)
                        and amount > 0
                    ):
                        result["unitAmount"] = int(amount)
                    if (
                        scheduled
                        and not result.get("participantCount")
                        and not result.get("splitMemberIds")
                    ):
                        result["scope"] = "household"
                else:
                    result["amountBasis"] = "total"
                    result["amountBasisConfirmed"] = "total"
                    if (
                        isinstance(amount, (int, float))
                        and amount == int(amount)
                        and amount > 0
                    ):
                        result["amount"] = int(amount)
                    if scheduled and matched_basis_amount is not None:
                        result["unitAmount"] = None
            elif field == "categoryId":
                result["categoryId"] = chosen["id"]
            elif field == "payerId":
                previous_payer = result.get("payerId")
                result["payerId"] = chosen["id"]
                # A failed explicitly named payer may also appear in the split.
                ids = result.get("splitMemberIds")
                if (
                    ids
                    and previous_payer
                    and resolve_member(previous_payer, context)[0] is None
                ):
                    result["splitMemberIds"] = [
                        chosen["id"] if i == previous_payer else i for i in ids
                    ]
            elif field in ("members", "splitMemberIds"):
                ids = result.get("splitMemberIds") or []
                unresolved = next(
                    (i for i in ids if resolve_member(i, context)[0] is None), None
                )
                for key in ("shares", "splitRatio"):
                    values = result.get(key)
                    if not isinstance(values, dict):
                        continue
                    candidate = unresolved or next(
                        (i for i in values if resolve_member(i, context)[0] is None),
                        None,
                    )
                    if candidate in values:
                        # Preserve the exact amount/weight; only the trusted
                        # identity changes. Collisions remain invalid to normalize.
                        if chosen["id"] in values and candidate != chosen["id"]:
                            return result, False, False
                        result[key] = {
                            chosen["id"] if i == candidate else i: value
                            for i, value in values.items()
                        }
                        unresolved = candidate
                resolved = []
                replaced = False
                for identifier in ids:
                    member, _ = resolve_member(identifier, context)
                    if member:
                        resolved.append(member["id"])
                    elif not replaced:
                        resolved.append(chosen["id"])
                        replaced = True
                    else:
                        resolved.append(identifier)
                if not resolved:
                    caller, _ = resolve_member(context["currentUserEmail"], context)
                    resolved = (
                        [caller["id"], chosen["id"]] if caller else [chosen["id"]]
                    )
                elif not replaced and chosen["id"] not in resolved:
                    resolved.append(chosen["id"])
                result["splitMemberIds"] = list(dict.fromkeys(resolved))
                if scheduled:
                    result["scope"] = "household"
            elif field == "kind":
                if chosen["id"] == "kind:one_time":
                    result["kind"] = "one_time"
                    result["recurrenceRule"] = None
                    result["recurrenceWeekday"] = None
                    result["recurrenceMonthDay"] = None
                elif chosen["id"] == "kind:recurring":
                    result["kind"] = "recurring"
            elif field == "recurrenceRule":
                rule = chosen["id"].split(":", 1)[1]
                result["recurrenceRule"] = rule
                result["kind"] = "recurring"
                if rule == "daily":
                    result["recurrenceWeekday"] = None
                    result["recurrenceMonthDay"] = None
                elif rule == "weekly":
                    result["recurrenceMonthDay"] = None
                elif rule == "monthly":
                    result["recurrenceWeekday"] = None
            elif field == "recurrenceWeekday":
                result["recurrenceWeekday"] = int(chosen["id"].split(":", 1)[1])
                result["kind"] = "recurring"
                result["recurrenceRule"] = "weekly"
                result["recurrenceMonthDay"] = None
            else:
                assert split is not None
                emails = split["emails"]
                amount = result.get("amount")
                identifier = chosen["id"]
                result.update(
                    splitMemberIds=emails,
                    scope="household",
                    hasSharedIntent=True,
                    splitDifference=None,
                    splitRatio=None,
                )
                if not (scheduled and identifier == "custom"):
                    result["shares"] = None
                if identifier.startswith("history:"):
                    assert historical is not None
                    shares, code = historical_shares(
                        historical["historicalRelation"], amount, emails, context
                    )
                    result["shares"] = shares if not code else {}
                elif identifier == "custom":
                    if not scheduled and (
                        isinstance(amount, (int, float))
                        and math.isfinite(amount)
                        and amount > 0
                        and int(amount) == amount
                    ):
                        result["shares"] = equal_shares(int(amount), emails)
                    custom = True
                elif identifier == "equal":
                    if (
                        isinstance(amount, (int, float))
                        and math.isfinite(amount)
                        and amount > 0
                        and int(amount) == amount
                    ):
                        result["shares"] = equal_shares(int(amount), emails)
                else:
                    _, own, other = identifier.split(":")
                    # Apply the confirmed relation to every receipt item, without
                    # rounding an item whose total has different parity.
                    result["splitDifference"] = int(own) - int(other)
                    shares, code = split_shares(result, amount, emails, context)
                    if not code:
                        result.update(shares=shares, splitDifference=None)
                if result.get("unsupportedReason") in (
                    "unequal_split",
                    "custom_split",
                    "non_equal_split",
                ):
                    result["unsupportedReason"] = None
            break
        if not matched and (structured or (index == len(history) - 1 and option_only)):
            return result, False, False
    # A sole category is unambiguous. An explicit unresolved payer must never
    # silently become the caller, even when that is the only allowed member.
    options = context.get("categories", [])
    if (
        not scheduled
        and len(options) == 1
        and not any(c["id"] == result.get("categoryId") for c in context["categories"])
    ):
        result["categoryId"] = options[0]["id"]
    return result, True, custom


def historical_confirmed(request: JSON, context: JSON, split: JSON) -> bool:
    """Only an answer to the freshly rebuilt monetary question confirms a relation."""
    for index, turn in enumerate(request.get("history", [])):
        expected = make_question("shares", request, context, turn=index, split=split)
        if turn["question"] != expected["question"]:
            continue
        for number, option in enumerate(expected["options"], 1):
            if "optionId" in turn:
                if (
                    turn.get("questionId") == expected["questionId"]
                    and turn["optionId"] == option["id"]
                    and turn["answer"] == option["label"]
                ):
                    return True
            elif not option["id"].startswith("history:") and turn["answer"] in (
                str(number),
                option["label"],
            ):
                return True
    return False
