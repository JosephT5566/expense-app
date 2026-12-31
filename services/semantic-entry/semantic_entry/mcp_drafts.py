"""Structured, caller-scoped proposals. No model or commit path."""

import hashlib
import json

from .contracts import JSON, safe_integer
from .drafts import draft_issues, expense_from_draft, normalize_draft
from .errors import SemanticError
from .normalize import resolve_member, split_shares
from .scheduled_tool import _resolve_category_id
from .supabase import SupabaseAdapter


async def create_expense_draft(db: SupabaseAdapter, ctx: JSON, args: JSON) -> JSON:
    issues: list[JSON] = []

    def issue(field: str, code: str = "invalid") -> None:
        issues.append({"field": field, "code": code})

    def member(key: str, field: str) -> str:
        found, code = resolve_member("我" if key == "me" else key, ctx)
        if not found:
            issue(field, code or "unknown_member")
            return ""
        return str(found["email"])

    if not args["idempotencyKey"].strip():
        issue("idempotencyKey")
    if not safe_integer(args["amount"], 1):
        issue("amount")
    category, code = _resolve_category_id(args["category"], ctx)
    if code:
        issue("category", code)
    payer = member(args.get("payer", "me"), "payer")
    scope = args.get("scope", "personal")
    shares = {member(k, "shares"): v for k, v in args.get("shares", {}).items()}
    if len(shares) != len(args.get("shares", {})):
        issue("shares")
    members = (
        [member(k, "splitMembers") for k in args["splitMembers"]]
        if "splitMembers" in args
        else list(shares)
    )
    if scope == "personal" and "splitMembers" not in args and "shares" not in args:
        members = [ctx["currentUserEmail"]]
    if len(set(members)) != len(members) or (
        scope == "personal" and members != [ctx["currentUserEmail"]]
    ):
        issue("splitMembers")
    if issues:
        return {"untrusted": True, "ok": False, "issues": issues}

    values = dict(
        note=args["note"],
        amount=args["amount"],
        currency=args.get("currency", "TWD"),
        date=args.get("date", ctx["today"]),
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
        issue(
            {
                "payerEmail": "payer",
                "splitMemberEmails": "splitMembers",
                "categoryId": "category",
            }.get(field, field),
            item["code"],
        )
    if issues:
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
    return dict(
        untrusted=True,
        ok=True,
        id=row["id"],
        status=row["status"],
        expense={k: row[k] for k in expense if k != "is_settled"},
        replayed=row["replayed"],
        possibleDuplicate=row["possible_duplicate"],
    )
