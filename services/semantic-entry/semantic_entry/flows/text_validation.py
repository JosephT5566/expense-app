import json

from ..clarification import (
    apply_answers,
    clarification_result,
    historical_confirmed,
)
from ..contracts import DRAFT_FIELDS, JSON, MAX_DRAFTS
from ..date_parse import conversation_date_text, parse_expense_date
from ..enrich import enrich_extraction
from ..errors import SemanticError
from ..normalize import normalize_extraction, parse_extraction
from ..same_split import history_applies, prepare_history
from .runtime import TextRuntime, conversation_payload
from .runtime import TextState as State

# Unknown or mixed issue sets fail closed; date/invalid additionally needs parser absence.
RETRYABLE_ISSUES = {
    ("extraction", "invalid"),
    ("categoryId", "invalid"),
    ("payerId", "unknown_member"),
    ("splitMemberIds", "unknown_member"),
    ("amount", "invalid"),
    ("amountBasis", "unconfirmed"),
}


def editable_draft(expense: JSON, context: JSON) -> JSON:
    values = {
        "note": expense["note"],
        "amount": expense["amount"],
        "currency": expense["currency"],
        "date": context.get("referenceDate", context["today"]),
        "scope": expense["scope"],
        "payerEmail": expense["payer_email"],
        "categoryId": expense["category_id"],
        "splitMemberEmails": list(expense["shares_json"]),
    }
    # Convert the expense's UTC timestamp back to its Taiwan calendar day.
    from datetime import datetime, timedelta, timezone

    values["date"] = (
        datetime.fromisoformat(expense["ts"].replace("Z", "+00:00"))
        .astimezone(timezone(timedelta(hours=8)))
        .date()
        .isoformat()
    )
    return _editable_fields(values, expense["shares_json"], context)


def _editable_fields(values: JSON, shares: JSON | None, context: JSON) -> JSON:
    from uuid import uuid4

    from ..drafts import normalize_draft

    raw = {
        "draftId": str(uuid4()),
        "originalAmountText": None,
        "shares": shares,
        **{
            key: {
                "value": value,
                "state": "recognized",
                "confidence": None,
                "source": "user",
            }
            for key, value in values.items()
        },
    }
    return normalize_draft(raw, context)


def _text_draft(item: JSON, context: JSON) -> JSON:
    from ..drafts import draft_issues
    from ..normalize import valid_date

    # Re-scanning the whole sentence would leak dates and unit prices across items.
    raw = enrich_extraction(item, "", context)
    validation = normalize_extraction(raw, context, for_draft=True)

    def provenance(draft: JSON) -> JSON:
        defaults = {
            "currency": item["currency"] is None,
            "date": item["date"]["kind"] == "missing",
            "scope": item["scope"] is None and not item["hasSharedIntent"],
            "payerEmail": item["payerId"] is None,
            "splitMemberEmails": item["splitMemberIds"] is None,
        }
        for key in DRAFT_FIELDS:
            draft[key]["source"] = "default" if defaults.get(key) else "text"
        return draft

    if validation["status"] == "valid":
        return provenance(editable_draft(validation["expense"], context))

    values = validation["values"]
    fields = {issue["field"] for issue in validation["issues"]}
    # v3 has no intent field. Require a corrected positive amount before commit.
    if fields & {"intent", "amountBasis", "amount"}:
        values["amount"] = None
    if fields & {"shares", "members", "splitMemberIds", "sharedIntent"}:
        values["scope"] = "household"
        values["splitMemberEmails"] = None
    shares = (
        validation["shares"]
        if values["amount"] and values["splitMemberEmails"]
        else None
    )
    draft = _editable_fields(values, shares, context)
    # Receipt defaults must not silently make an invalid text date committable.
    if "date" in fields:
        day = values["date"]
        if day and valid_date(day) and day > context["today"]:
            draft["date"].update(value=day, defaulted=None, state="recognized")
        else:
            draft["date"].update(value=None, defaulted=None, state="unrecognized")
    specific = []
    if "intent" in fields:
        specific.append({"field": "amount", "code": "invalid"})
    for issue in validation["issues"]:
        if issue["code"] in ("unknown_member", "ambiguous_member"):
            field = "payerEmail" if issue["field"] == "payerId" else "splitMemberEmails"
            detail = {"field": field, "code": issue["code"]}
            if detail not in specific:
                specific.append(detail)
    draft["issues"] = specific + [
        issue
        for issue in draft_issues(draft, context)
        if not any(detail["field"] == issue["field"] for detail in specific)
    ]
    draft["status"] = "incomplete" if draft["issues"] else "complete"
    return provenance(draft)


def validate_extraction(rt: TextRuntime, state: State) -> JSON:
    extraction = state["extraction"]
    if rt.scheduled_tool is not None and rt.scheduled_tool.written:
        assert rt.scheduled_tool.created is not None
        return {
            "validation": {"status": "scheduled_created"},
            "result": {
                "status": "scheduled_created",
                "requestId": rt.request["requestId"],
                **rt.scheduled_tool.created,
                "metadata": rt.metadata(extraction),
            },
        }
    if rt.scheduled_tool is not None and rt.scheduled_tool.calls > 0:
        if not rt.scheduled_tool.trusted:
            rejected = {
                "status": "rejected",
                "issues": [{"field": "history", "code": "invalid"}],
            }
            return {
                "validation": rejected,
                "result": {**rejected, "requestId": rt.request["requestId"]},
            }
        tool_issues = rt.scheduled_tool.issues or [
            {"field": "extraction", "code": "invalid"}
        ]
        scheduled_validation = {
            "status": "rejected",
            "issues": tool_issues,
            "splitContext": rt.scheduled_tool.split_context,
            "extraction": rt.scheduled_tool.values,
        }
        clarified = clarification_result(
            scheduled_validation, rt.request, state["context"], scheduled=True
        )
        return {
            "validation": {
                "status": (
                    "scheduled_needs_input"
                    if clarified["status"] == "needs_input"
                    else "rejected"
                ),
                "issues": tool_issues,
            },
            "result": clarified,
        }
    try:
        if extraction.get("intent") == "reply":
            if not rt.version3:
                rejected = {
                    "status": "rejected",
                    "issues": [{"field": "intent", "code": "unsupported"}],
                }
                return {
                    "validation": rejected,
                    "result": {**rejected, "requestId": rt.request["requestId"]},
                }
            return {
                "validation": {"status": "reply"},
                "result": {
                    "status": "reply",
                    "requestId": rt.request["requestId"],
                    "reply": extraction["reply"],
                    "metadata": rt.metadata(extraction),
                },
            }
        output = extraction["raw"]
        items = (
            [parse_extraction(item) for item in output]
            if isinstance(output, list)
            else [parse_extraction(output)]
        )
        if isinstance(output, list) and len(items) < 2:
            raise ValueError("Expected multiple items")
        raw = items[0]
    except (ValueError, TypeError):
        extraction = state["extraction"]
        if extraction.get("extractionSchemaInvalid"):
            rt.log(
                "extract",
                "extraction_schema_invalid",
                {
                    "extractionSchemaInvalid": True,
                    "issues": [{"field": "extraction", "code": "invalid"}],
                    "providerEntry": extraction["providerEntry"],
                    "upstreamVia": extraction["upstreamVia"],
                },
            )
        return {
            "validation": {
                "status": "rejected",
                "issues": [{"field": "extraction", "code": "invalid"}],
            },
            "result": {
                "status": "rejected",
                "requestId": rt.request["requestId"],
                "issues": [{"field": "extraction", "code": "invalid"}],
            },
        }
    if len(items) > 1:
        if not rt.version3 or len(items) > MAX_DRAFTS:
            issue = (
                {"field": "drafts", "code": "too_many_drafts"}
                if rt.version3
                else {"field": "intent", "code": "unsupported"}
            )
            rejected = {"status": "rejected", "issues": [issue]}
            return {
                "validation": rejected,
                "result": {**rejected, "requestId": rt.request["requestId"]},
            }
        return {
            "validation": {"status": "drafts"},
            "result": {
                "status": "drafts",
                "requestId": rt.request["requestId"],
                "drafts": [_text_draft(item, state["context"]) for item in items],
                "reason": "multiple",
                "metadata": rt.metadata(state["extraction"]),
            },
        }
    historical = None
    using_history = rt.history_tool is not None and history_applies(
        [raw], rt.request, rt.history_tool.queries
    )
    if using_history:
        assert rt.history_tool is not None
        # Entity answers are applied before selecting the exact historical member set.
        adjusted, _, _ = apply_answers(raw, rt.request, state["context"])
        items, historical = prepare_history(
            [adjusted], rt.history_tool.rows, state["context"], rt.request
        )
        raw = items[0]
    raw, trusted, custom = apply_answers(
        raw, rt.request, state["context"], historical=historical
    )
    raw = enrich_extraction(
        raw, rt.request["text"], state["context"], rt.request.get("history")
    )
    validation: JSON = (
        normalize_extraction(raw, state["context"])
        if trusted
        else {
            "status": "rejected",
            "issues": [{"field": "history", "code": "invalid"}],
        }
    )
    if isinstance(validation, dict):
        validation["extraction"] = raw
    if using_history and trusted:
        for issue in validation.get("issues", []):
            if issue["field"] == "shares" and issue["code"] == "invalid":
                issue["code"] = "custom_required"
        if historical is not None and not historical_confirmed(
            rt.request, state["context"], historical
        ):
            validation = {
                "status": "rejected",
                "issues": [
                    *validation.get("issues", []),
                    {"field": "shares", "code": "custom_required"},
                ],
                "splitContext": historical,
            }
    result = {"validation": validation}
    if custom and validation["status"] == "valid":
        result["validation"] = {"status": "drafts"}
        result["result"] = {
            "status": "drafts",
            "requestId": rt.request["requestId"],
            "drafts": [editable_draft(validation["expense"], state["context"])],
            "reason": "incomplete",
            "metadata": rt.metadata(state["extraction"]),
        }
    elif validation["status"] == "rejected":
        result["result"] = clarification_result(
            validation, rt.request, state["context"]
        )
    return result


def validate(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "validate"
    return validate_extraction(rt, state)


async def retry_validation(rt: TextRuntime, state: State) -> JSON:
    issues = state["validation"].get("issues", [])
    if (
        state["validation"]["status"] != "rejected"
        or not issues
        or state["extraction"].get("historyBlocked")
        or (rt.scheduled_tool is not None and rt.scheduled_tool.calls > 0)
        or (
            rt.scheduled_tool is not None
            and state["extraction"].get("modelCalls", 0) >= 3
        )
    ):
        return {}
    context = state["context"]
    parsed_date = parse_expense_date(
        conversation_date_text(rt.request["text"], rt.request.get("history")),
        context["today"],
        context.get("referenceDate"),
    )
    if parsed_date["status"] == "needs_clarification":
        return {}
    if not all(
        (i["field"], i["code"]) in RETRYABLE_ISSUES
        or (
            i == {"field": "date", "code": "invalid"}
            and parsed_date["status"] == "absent"
        )
        for i in issues
    ):
        return {}
    provider_deadline = getattr(rt.deps.extract_entry, "deadline", 15)
    if type(provider_deadline) not in (int, float):
        provider_deadline = 15
    if rt.deps.clock() - rt.start + provider_deadline > rt.deps.http_deadline:
        return {}
    rt.active_node = "retry"
    rt.retried = True
    details = {"retried": True}
    if state["extraction"].get("extractionSchemaInvalid"):
        details["extractionSchemaInvalid"] = True
    rt.log("retry", "started", details)
    text = (
        conversation_payload(rt.request)
        if rt.request.get("history")
        else rt.request["text"]
    )
    payload = json.dumps(
        {
            "input": text,
            "validation_feedback": {
                "issues": [{"field": i["field"], "code": i["code"]} for i in issues]
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        extracted = await rt.deps.extract_entry(payload, context)
    except SemanticError as error:
        if not error.code.startswith("provider_"):
            raise
        rt.log("retry", "error", {"retried": True, "errorCode": error.code})
        return {}
    for key in ("inputTokens", "outputTokens"):
        first, second = state["extraction"].get(key), extracted.get(key)
        extracted[key] = (
            first + second if first is not None and second is not None else None
        )
    validated = validate(rt, {**state, "extraction": extracted})
    correction = extracted.get("analysis")
    if (
        rt.on_correction is not None
        and rt.streamed_analysis
        and isinstance(correction, str)
        and correction.strip()
        and correction != rt.streamed_analysis
    ):
        await rt.on_correction(correction[:200])
    return {"extraction": extracted, **validated}
