"""Structured, caller-scoped proposals. No model or commit path."""

import hashlib
import json
import re

from .contracts import JSON, safe_integer, trim
from .drafts import draft_issues, expense_from_draft, normalize_draft
from .entry_defaults import (
    DEFAULT_CURRENCY,
    DEFAULT_SCOPE,
    default_date,
    default_split_members,
    resolve_member,
)
from .errors import SemanticError
from .expense_queries import member_labels
from .mcp_context import add_clarification_candidates
from .normalize import MAX_EXPENSE_AMOUNT, split_shares
from .scheduled_tool import _resolve_category_id
from .supabase import SupabaseAdapter

MAX_SPLIT_MEMBERS = 50


def split_limit_issues(args: JSON) -> list[JSON]:
    return [
        {
            "field": field,
            "code": "invalid",
            "hint": f"此欄位最多可指定 {MAX_SPLIT_MEMBERS} 位成員。",
        }
        for field in ("splitMembers", "shares")
        if isinstance(value := args.get(field), (list, dict))
        and len(value) > MAX_SPLIT_MEMBERS
    ]


async def create_expense_draft(db: SupabaseAdapter, ctx: JSON, args: JSON) -> JSON:
    issues = split_limit_issues(args)
    if issues:
        return {"untrusted": True, "ok": False, "issues": issues}

    def issue(field: str, code: str = "invalid") -> None:
        issues.append({"field": field, "code": code})

    def member(key: str, field: str) -> str:
        found, code = resolve_member(key, ctx, allow_me=True)
        if not found:
            issue(field, code or "unknown_member")
            return ""
        return str(found["email"])

    for field, value in args.items():
        # Include nested member names and share keys in the UTF-8 check.
        try:
            json.dumps(value, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            issue(field)
    if issues:
        return {"untrusted": True, "ok": False, "issues": issues}

    if not trim(args["note"]):
        issue("note")
    if not re.fullmatch(r"[A-Za-z]{3}", args.get("currency", DEFAULT_CURRENCY)):
        issue("currency")
    if not args["idempotencyKey"].strip():
        issue("idempotencyKey")
    if not safe_integer(args["amount"], 1) or args["amount"] > MAX_EXPENSE_AMOUNT:
        issue("amount")
    category, code = _resolve_category_id(args["category"], ctx)
    if code:
        issue("category", code)
    payer = member(args.get("payer", "me"), "payer")
    scope = args.get("scope", DEFAULT_SCOPE)
    shares = {member(k, "shares"): v for k, v in args.get("shares", {}).items()}
    if len(shares) != len(args.get("shares", {})):
        issue("shares")
    members = (
        [member(k, "splitMembers") for k in args["splitMembers"]]
        if "splitMembers" in args
        else list(shares)
    )
    split_omitted = "splitMembers" not in args and "shares" not in args
    if split_omitted:
        members = default_split_members(scope, ctx) or []
    if len(set(members)) != len(members) or (
        scope == "personal" and members != [ctx["currentUserEmail"]]
    ):
        issue("splitMembers")
    if issues:
        add_clarification_candidates(issues, {**ctx, "scope": scope})
        return {"untrusted": True, "ok": False, "issues": issues}

    values = dict(
        note=args["note"],
        amount=args["amount"],
        currency=args.get("currency", DEFAULT_CURRENCY),
        date=args.get("date", default_date(ctx)),
        categoryId=category,
        payerEmail=payer,
        scope=scope,
        splitMemberEmails=members,
    )
    raw: JSON = {
        key: dict(value=value, state="recognized", source="user", confidence=None)
        for key, value in values.items()
    }
    raw["draftId"] = None
    draft = normalize_draft(raw, ctx, client=True)
    # Chat can default invalid/future dates. Structured proposals must fail instead.
    if draft["date"]["defaulted"]:
        issue(
            "date",
            "future_date" if draft["date"]["defaulted"] == "future" else "invalid",
        )
    if "shares" in args:
        custom, code = split_shares({"shares": shares}, args["amount"], members, ctx)
        if code:
            issue("shares", code)
        else:
            draft["shares"] = custom
    for item in draft_issues(draft, ctx, commit=True):
        field = str(item["field"])
        # The draft validator sees [] for both omitted and explicitly empty lists.
        if (
            field == "splitMemberEmails"
            and scope == "household"
            and split_omitted
            and item["code"] == "invalid"
        ):
            issue("splitMembers", "missing")
            continue
        issue(
            {
                "payerEmail": "payer",
                "splitMemberEmails": "splitMembers",
                "categoryId": "category",
            }.get(field, field),
            item["code"],
        )
    if issues:
        add_clarification_candidates(issues, {**ctx, "scope": scope})
        return {"untrusted": True, "ok": False, "issues": issues}
    expense = expense_from_draft(draft, ctx)
    # Only the first execution resolves an omitted date for storage.
    request = {**expense, "ts": expense["ts"] if "date" in args else None}
    canonical = json.dumps(
        request, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    try:
        row = await db.create_expense_draft(
            args["idempotencyKey"], digest, expense, args
        )
    except SemanticError as exc:
        if exc.status not in (409, 429):
            raise
        return {"untrusted": True, "ok": False, "error": exc.code}
    labels = member_labels(ctx)
    return dict(
        untrusted=True,
        ok=True,
        id=row["id"],
        status=row["status"],
        expense={
            **{
                k: row[k]
                for k in ("note", "amount", "currency", "ts", "category_id", "scope")
            },
            "payer": labels.get(row["payer_email"], "未知成員"),
            "shares": {
                labels.get(k, "未知成員"): v for k, v in row["shares_json"].items()
            },
        },
        replayed=row["replayed"],
        possibleDuplicate=row["possible_duplicate"],
    )
