"""Request-local scheduled expense creation tool with server-side validation."""

from __future__ import annotations

import calendar
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any

from .contracts import JSON, safe_integer, trim
from .enrich import apply_amount_basis
from .errors import SemanticError
from .normalize import (
    MAX_EXPENSE_AMOUNT,
    resolve_member,
    split_shares,
    valid_date,
    validate_split_fields,
)
from .tracing import observe

SCHEDULED_TOOL_NAME = "create_scheduled_expense"
_ALLOWED_KEYS = frozenset(
    {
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
)
SCHEDULED_TOOL_SCHEMA: JSON = {
    "name": SCHEDULED_TOOL_NAME,
    "description": (
        "Create a one-time future or recurring scheduled expense. "
        "Parameters are model proposals; the backend validates fields, "
        "computes dates and shares, and decides whether to write."
    ),
    "parametersJsonSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["one_time", "recurring"],
            },
            "note": {"type": "string"},
            "amount": {"type": "number"},
            "currency": {"type": "string"},
            "date": {"type": "string"},
            "recurrenceRule": {
                "type": "string",
                "enum": ["daily", "weekly", "monthly"],
            },
            "recurrenceWeekday": {
                "type": "integer",
                "minimum": 0,
                "maximum": 6,
            },
            "recurrenceMonthDay": {
                "type": "integer",
                "minimum": 1,
                "maximum": 31,
            },
            "payerId": {"type": "string"},
            "scope": {
                "type": "string",
                "enum": ["personal", "household"],
            },
            "splitMemberIds": {
                "type": "array",
                "items": {"type": "string"},
            },
            "categoryId": {"type": "string"},
            "shares": {
                "type": "object",
                "additionalProperties": {"type": "number"},
            },
            "splitRatio": {
                "type": "object",
                "additionalProperties": {"type": "number"},
            },
            "splitDifference": {"type": "number"},
            "amountBasis": {
                "type": "string",
                "enum": ["total", "per_person"],
            },
            "unitAmount": {"type": "number"},
            "participantCount": {"type": "number"},
        },
    },
}

_FORBIDDEN_OWNER_KEYS = frozenset(
    {"owner_email", "ownerEmail", "userId", "user_id", "requestId", "request_id"}
)


def compute_scheduled_date(
    kind: str,
    today_str: str,
    *,
    date_str: str | None = None,
    recurrence_rule: str | None = None,
    recurrence_weekday: int | None = None,
    recurrence_month_day: int | None = None,
) -> date:
    """Compute first scheduled_for date matching /scheduled getScheduledISO."""
    today = date.fromisoformat(today_str)
    if kind == "one_time":
        assert date_str is not None
        return date.fromisoformat(date_str)
    base = date.fromisoformat(date_str) if date_str is not None else today
    if recurrence_rule == "daily":
        return base
    if recurrence_rule == "weekly":
        assert recurrence_weekday is not None
        # JS getDay(): 0=Sunday .. 6=Saturday; Python weekday(): 0=Monday .. 6=Sunday.
        base_js_weekday = (base.weekday() + 1) % 7
        diff = (recurrence_weekday - base_js_weekday + 7) % 7
        return base + timedelta(days=diff)
    if recurrence_rule == "monthly":
        assert recurrence_month_day is not None
        last_day = calendar.monthrange(base.year, base.month)[1]
        target = date(base.year, base.month, min(recurrence_month_day, last_day))
        if target < base:
            next_year, next_month = (
                (base.year + 1, 1) if base.month == 12 else (base.year, base.month + 1)
            )
            next_last = calendar.monthrange(next_year, next_month)[1]
            target = date(next_year, next_month, min(recurrence_month_day, next_last))
        return target
    raise ValueError("Invalid recurrence rule")


def _resolve_category_id(category: Any, ctx: JSON) -> tuple[str | None, str | None]:
    categories = ctx.get("categories") or []
    if not categories:
        return None, "configuration"
    if category is None or (isinstance(category, str) and not trim(category)):
        return None, "missing"
    if not isinstance(category, str):
        return None, "invalid"
    if any(c["id"] == category for c in categories):
        return category, None
    normalized = unicodedata.normalize("NFC", trim(category)).casefold()
    matches = [
        c["id"]
        for c in categories
        if isinstance(c.get("name"), str)
        and unicodedata.normalize("NFC", trim(c["name"])).casefold() == normalized
    ]
    if len(matches) == 1:
        return matches[0], None
    return None, "invalid"


def validate_scheduled_args(
    raw: Any, ctx: JSON, *, request: JSON | None = None
) -> JSON:
    """Server-side validation of untrusted create_scheduled_expense arguments."""
    if not isinstance(raw, dict):
        return {
            "status": "invalid",
            "issues": [{"field": "extraction", "code": "invalid"}],
        }
    if any(k in _FORBIDDEN_OWNER_KEYS for k in raw) or not set(raw) <= _ALLOWED_KEYS:
        return {
            "status": "invalid",
            "issues": [{"field": "extraction", "code": "invalid"}],
        }
    r: JSON = {key: raw.get(key) for key in _ALLOWED_KEYS}
    try:
        validate_split_fields(r)
        if r["amountBasis"] not in (None, "total", "per_person"):
            raise ValueError("Invalid amountBasis")
        for key in ("unitAmount", "participantCount"):
            if r[key] is not None and type(r[key]) not in (int, float):
                raise ValueError("Invalid amountBasis number")
        if r["amount"] is not None and type(r["amount"]) not in (int, float):
            raise ValueError("Invalid amount")
        if r["splitMemberIds"] is not None and (
            not isinstance(r["splitMemberIds"], list)
            or any(not isinstance(i, str) for i in r["splitMemberIds"])
        ):
            raise ValueError("Invalid splitMemberIds")
        if request is not None:
            from .clarification import apply_answers

            r, trusted, _ = apply_answers(r, request, ctx, scheduled=True)
            if not trusted:
                return {
                    "status": "invalid",
                    "trusted": False,
                    "issues": [{"field": "history", "code": "invalid"}],
                    "values": r,
                    "splitContext": None,
                }
        amount_basis_resolved = apply_amount_basis(r)
    except (ValueError, TypeError):
        return {
            "status": "invalid",
            "issues": [{"field": "extraction", "code": "invalid"}],
        }

    issues: list[JSON] = []

    def issue(field: str, code: str) -> None:
        item = {"field": field, "code": code}
        if item not in issues:
            issues.append(item)

    # Note
    note = r["note"]
    if note is None or (isinstance(note, str) and not trim(note)):
        issue("note", "missing")
    elif not isinstance(note, str) or len(trim(note)) > 500:
        issue("note", "invalid")

    # Amount
    if not amount_basis_resolved:
        issue("amountBasis", "unconfirmed")
    else:
        if r["amount"] is None:
            issue("amount", "missing")
        elif not safe_integer(r["amount"], 1) or r["amount"] > MAX_EXPENSE_AMOUNT:
            issue("amount", "invalid")

    # Currency
    currency = r["currency"]
    if currency is not None and currency != "TWD":
        issue("currency", "unsupported")

    # Category
    category, category_code = _resolve_category_id(r["categoryId"], ctx)
    if category_code:
        issue("categoryId", category_code)
    else:
        r["categoryId"] = category

    # Payer, scope, and shares
    callers = [
        m for m in ctx.get("members", []) if m["email"] == ctx["currentUserEmail"]
    ]
    if len(callers) != 1:
        issue("members", "configuration")
    payer_id = r["payerId"]
    payer: JSON | None = None
    if payer_id is None:
        payer = callers[0] if callers else None
    elif not isinstance(payer_id, str):
        issue("payerId", "invalid")
    else:
        payer, code = resolve_member(payer_id, ctx)
        if code:
            issue("payerId", code)

    raw_scope = r["scope"]
    if raw_scope not in (None, "personal", "household"):
        issue("scope", "invalid")
        scope = "personal"
    elif raw_scope is not None:
        scope = raw_scope
    elif any(
        r.get(k) is not None
        for k in ("splitMemberIds", "shares", "splitRatio", "splitDifference")
    ):
        scope = "household"
    else:
        scope = "personal"
    if any(r.get(k) is not None for k in ("splitRatio", "splitDifference")):
        scope = "household"

    shares: JSON = {}
    split_context: JSON | None = None
    if scope == "personal":
        if payer and payer["email"] != ctx["currentUserEmail"]:
            if r.get("sharedIntentConfirmed") == "personal":
                issue("intent", "unsupported")
            else:
                issue("sharedIntent", "unconfirmed")
        if r["splitMemberIds"] is not None:
            issue("splitMemberIds", "unsupported")
        if r.get("shares") is not None:
            custom, code = split_shares(r, r["amount"], [ctx["currentUserEmail"]], ctx)
            if code:
                issue(
                    "members"
                    if code in ("unknown_member", "ambiguous_member")
                    else "shares",
                    code,
                )
            elif custom is not None:
                shares = custom
        elif safe_integer(r["amount"], 1):
            shares = {ctx["currentUserEmail"]: int(r["amount"])}
    else:
        ids = r["splitMemberIds"]
        if not ids:
            issue("splitMemberIds", "missing")
        elif len(ids) < 2:
            issue("splitMemberIds", "ambiguous_member")
        elif len(set(ids)) != len(ids):
            issue("splitMemberIds", "invalid")
        else:
            resolved_members: list[JSON] = []
            for identifier in ids:
                found, code = resolve_member(identifier, ctx)
                if code:
                    issue("splitMemberIds", code)
                elif found is not None:
                    resolved_members.append(found)
            emails = sorted(m["email"] for m in resolved_members)
            if len(resolved_members) == len(ids) and len(set(emails)) != len(ids):
                issue("splitMemberIds", "invalid")
            elif len(resolved_members) == len(ids) and safe_integer(r["amount"], 1):
                computed, code = split_shares(r, r["amount"], emails, ctx)
                if code:
                    issue(
                        "members"
                        if code in ("unknown_member", "ambiguous_member")
                        else "shares",
                        code,
                    )
                    split_context = {
                        "amount": int(r["amount"]),
                        "emails": emails,
                        "difference": r.get("splitDifference"),
                    }
                elif computed is not None:
                    shares = computed

    # Kind, recurrence, and date (always using server context.today, never referenceDate)
    today_str = ctx.get("today", "")
    if not isinstance(today_str, str) or not valid_date(today_str):
        issue("date", "configuration")

    kind = r["kind"]
    rule = r["recurrenceRule"]
    weekday = r["recurrenceWeekday"]
    month_day = r["recurrenceMonthDay"]
    date_val = r["date"]
    date_str: str | None = None

    if kind is None:
        issue("kind", "missing")
    elif kind not in ("one_time", "recurring"):
        issue("kind", "invalid")
    elif kind == "one_time":
        if rule is not None:
            issue("recurrenceRule", "invalid")
        if weekday is not None:
            issue("recurrenceWeekday", "invalid")
        if month_day is not None:
            issue("recurrenceMonthDay", "invalid")
        if date_val is None or (isinstance(date_val, str) and not trim(date_val)):
            issue("date", "missing")
        elif not isinstance(date_val, str) or not valid_date(date_val):
            issue("date", "invalid")
        elif valid_date(today_str) and date_val <= today_str:
            issue("date", "not_future")
        else:
            date_str = date_val
    else:
        # recurring
        if rule is None:
            issue("recurrenceRule", "missing")
        elif rule not in ("daily", "weekly", "monthly"):
            issue("recurrenceRule", "invalid")
        elif rule == "daily":
            if weekday is not None:
                issue("recurrenceWeekday", "invalid")
            if month_day is not None:
                issue("recurrenceMonthDay", "invalid")
        elif rule == "weekly":
            if weekday is None:
                issue("recurrenceWeekday", "missing")
            elif not safe_integer(weekday, 0) or weekday > 6:
                issue("recurrenceWeekday", "invalid")
            if month_day is not None:
                issue("recurrenceMonthDay", "invalid")
        elif rule == "monthly":
            if month_day is None:
                issue("recurrenceMonthDay", "missing")
            elif not safe_integer(month_day, 1) or month_day > 31:
                issue("recurrenceMonthDay", "invalid")
            if weekday is not None:
                issue("recurrenceWeekday", "invalid")

        if date_val is not None:
            if not isinstance(date_val, str) or not valid_date(date_val):
                issue("date", "invalid")
            elif valid_date(today_str) and date_val < today_str:
                issue("date", "not_future")
            else:
                date_str = date_val

    if issues or not payer or not isinstance(note, str) or r["amount"] is None:
        return {
            "status": "invalid",
            "issues": issues,
            "values": r,
            "splitContext": split_context,
        }

    scheduled_day = compute_scheduled_date(
        kind,
        today_str,
        date_str=date_str,
        recurrence_rule=rule,
        recurrence_weekday=int(weekday) if weekday is not None else None,
        recurrence_month_day=int(month_day) if month_day is not None else None,
    )
    scheduled_for = f"{scheduled_day.isoformat()}T00:00:00+08:00"
    schedule = {
        "note": trim(note),
        "amount": int(r["amount"]),
        "currency": "TWD",
        "scheduled_for": scheduled_for,
        "payer_email": payer["email"],
        "scope": scope,
        "shares_json": shares,
        "category_id": category,
        "kind": kind,
        "recurrence_rule": rule if kind == "recurring" else None,
        "recurrence_weekday": (
            int(weekday) if kind == "recurring" and rule == "weekly" else None
        ),
        "recurrence_month_day": (
            int(month_day) if kind == "recurring" and rule == "monthly" else None
        ),
    }
    return {
        "status": "valid",
        "schedule": schedule,
        "scheduledDate": scheduled_day.isoformat(),
    }


_FIELD_LABELS = {
    "kind": "排程類型（單次或週期）",
    "date": "預定日期",
    "recurrenceRule": "重複週期（每天、每週或每月）",
    "recurrenceWeekday": "每週的星期幾",
    "recurrenceMonthDay": "每月的幾號",
    "note": "支出內容",
    "amount": "金額",
    "currency": "幣別（目前僅支援新臺幣）",
    "categoryId": "分類",
    "payerId": "付款人",
    "splitMemberIds": "分攤成員",
    "shares": "分攤金額",
    "members": "成員",
    "sharedIntent": "是否為共同分攤",
    "amountBasis": "總額或單價",
}


def fallback_scheduled_question(issues: list[JSON]) -> str:
    """Generate a concise Traditional Chinese follow-up when model reply is unusable."""
    if any(i["field"] == "date" and i["code"] == "not_future" for i in issues):
        return "單次排程需要未來的日期，請提供明天以後的日期，或改記為一般已發生支出。"
    if any(i["field"] == "currency" and i["code"] == "unsupported" for i in issues):
        return "目前排程僅支援新臺幣（TWD），請提供新臺幣金額。"
    labels = []
    for item in issues:
        label = _FIELD_LABELS.get(item["field"])
        if label and label not in labels:
            labels.append(label)
    if labels:
        return f"請補充或確認這筆排程的{'、'.join(labels[:3])}。"
    return "請補充這筆排程的必要資訊（日期、金額、內容與分類）。"


class ScheduledExpenseTool:
    """Single-write-budget tool for creating one scheduled expense per request."""

    def __init__(
        self,
        context: JSON,
        persist: Callable[[JSON], Awaitable[JSON]],
        on_persisting: Callable[[], Awaitable[None]] | None = None,
        request: JSON | None = None,
    ):
        self.context = context
        self.persist = persist
        self.on_persisting = on_persisting
        self.request = request
        self.calls = 0
        self.written = False
        self.created: JSON | None = None
        self.issues: list[JSON] = []
        self.values: JSON | None = None
        self.split_context: JSON | None = None
        self.trusted = True

    async def execute(self, **kwargs: Any) -> JSON:
        if self.calls >= 1:
            return {"ok": False, "written": self.written}
        self.calls += 1
        with observe("create-scheduled-expense", kind="tool") as span:
            validation = validate_scheduled_args(
                kwargs, self.context, request=self.request
            )
            if validation["status"] != "valid":
                self.issues = validation["issues"]
                self.values = validation.get("values")
                self.split_context = validation.get("splitContext")
                self.trusted = validation.get("trusted", True)
                span.set_tool_metadata(
                    outcome="validation_failed",
                    kind=kwargs.get("kind")
                    if kwargs.get("kind") in ("one_time", "recurring")
                    else None,
                    issues=self.issues,
                )
                return {
                    "ok": False,
                    "issues": self.issues,
                    "written": False,
                }
            schedule = validation["schedule"]
            try:
                if self.on_persisting is not None:
                    await self.on_persisting()
                saved = await self.persist(schedule)
            except SemanticError as error:
                span.set_tool_metadata(outcome="error", kind=schedule["kind"])
                if error.uncertain:
                    raise SemanticError(
                        504, "persist_uncertain", True, diagnostics=error.diagnostics
                    ) from None
                raise
            except Exception as error:
                span.set_tool_metadata(outcome="error", kind=schedule["kind"])
                raise SemanticError(
                    504,
                    "persist_uncertain",
                    True,
                    diagnostics={"exceptionType": type(error).__name__},
                ) from None
            self.written = True
            self.created = saved
            span.set_tool_metadata(
                outcome="replayed" if saved.get("replayed") else "created",
                kind=schedule["kind"],
            )
            return {
                "ok": True,
                "scheduled": {
                    "kind": schedule["kind"],
                    "scheduledDate": validation["scheduledDate"],
                    "recurrenceRule": schedule["recurrence_rule"],
                    "recurrenceWeekday": schedule["recurrence_weekday"],
                    "recurrenceMonthDay": schedule["recurrence_month_day"],
                    "amount": schedule["amount"],
                    "scope": schedule["scope"],
                },
            }
