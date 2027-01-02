"""Public projections of the caller's household for MCP entry."""

from .clarification import QUESTIONS, entity_options
from .contracts import JSON, MAX_OPTIONS
from .entry_defaults import DEFAULT_CURRENCY, DEFAULT_SCOPE, default_date
from .expense_queries import member_labels
from .supabase import SupabaseAdapter


def public_members(ctx: JSON) -> list[JSON]:
    labels = member_labels(ctx)
    return [
        {"name": labels[m["email"]], "is_me": m["email"] == ctx["currentUserEmail"]}
        for m in ctx["members"]
    ]


def public_categories(ctx: JSON) -> list[JSON]:
    return [{"id": c["id"], "name": c["name"]} for c in ctx["categories"]]


async def get_household_context(db: SupabaseAdapter, ctx: JSON, args: JSON) -> JSON:
    return dict(
        untrusted=True,
        current_user=member_labels(ctx)[ctx["currentUserEmail"]],
        members=public_members(ctx),
        categories=public_categories(ctx),
        defaults=dict(
            currency=DEFAULT_CURRENCY,
            scope=DEFAULT_SCOPE,
            payer="me",
            date=default_date(ctx),
            timezone="Asia/Taipei",
            split_method="equal",
            personal_split="current_user",
            household_split="required",
            household_min_members=2,
        ),
    )


def add_clarification_candidates(issues: list[JSON], ctx: JSON) -> None:
    attached: set[str] = set()
    questions = {
        "payer": "payerId",
        "splitMembers": "splitMemberIds",
        "shares": "shares",
    }
    for issue in issues:
        field, code = issue["field"], issue["code"]
        if field == "category" and code == "invalid":
            question = "categoryId"
            key = "categories"
            hint = "同名分類請使用 id。"
        elif field in questions and (
            code in ("unknown_member", "ambiguous_member")
            or (
                field == "splitMembers"
                and ctx["scope"] == "household"
                and code in ("missing", "invalid")
            )
        ):
            question = questions[field]
            key = "members"
            hint = "請詢問使用者，不要自行猜測。"
        else:
            continue
        truncated = len(ctx[key]) > MAX_OPTIONS
        if key not in attached:
            attached.add(key)
            if key == "members":
                labels = member_labels(ctx)
                items = [{"id": m["id"], "name": labels[m["email"]]} for m in ctx[key]]
            else:
                items = public_categories(ctx)
            # Chat labels can be truncated or disambiguated. Return reusable values by ID.
            by_id = {item["id"]: item for item in items}
            selected = [by_id[o["id"]] for o in entity_options(question, {key: items})]
            issue["candidates"] = (
                selected
                if key == "categories"
                else [{"name": m["name"]} for m in selected]
            )
            if truncated:
                issue["candidatesTruncated"] = True
        if truncated:
            hint += "請呼叫 get_household_context 取得完整清單。"
        issue["hint"] = QUESTIONS[question] + hint
