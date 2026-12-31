"""Caller-scoped expense reads for MCP and chat. Inputs validated by query_tools."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .contracts import JSON
from .supabase import SupabaseAdapter

TAIPEI = ZoneInfo("Asia/Taipei")
DAY = timedelta(days=1)
CAP = 1000


def bounds(args: JSON, today: date | None = None) -> tuple[date | None, date | None]:
    if "month" in args:
        start = date.fromisoformat(args["month"] + "-01")
        return start, (start.replace(day=28) + 4 * DAY).replace(day=1)
    if "from" in args or "to" in args:
        first = date.fromisoformat(args["from"]) if "from" in args else None
        end = date.fromisoformat(args["to"]) + DAY if "to" in args else None
        if first and end and first >= end:
            raise ValueError
        return first, end
    if today is not None:
        period = args.get("period", "30d")
        month = today.replace(day=1)
        if period == "last_month":
            return (month - DAY).replace(day=1), month
        return (
            month if period == "this_month" else today - (int(period[:-1]) - 1) * DAY
        ), today + DAY
    return None, None


def local(ts: str) -> datetime:
    value = datetime.fromisoformat(ts)
    if not value.tzinfo:
        raise ValueError
    return value.astimezone(TAIPEI)


def money(value: object) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01")))


def summarize(rows: list[JSON], args: JSON) -> JSON:
    group = args.get("group_by", "none")
    basis = args.get("basis", "amount")
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        if group == "member_share":
            parts = row["shares"]
        else:
            parts = {row[group] if group != "none" else "total": row[basis]}
        for key, value in parts.items():
            totals[row["currency"]][key] += Decimal(str(value))
    return {
        currency: {k: money(v) for k, v in groups.items()}
        for currency, groups in totals.items()
    }


def literal(value: str) -> str:
    # PostgREST logical expressions reserve punctuation, including commas.
    if any(c in value for c in ',():"\\'):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def project(
    item: JSON,
    ts: datetime,
    me: str,
    members: dict[str, str],
    categories: dict[str, str],
) -> JSON:
    """Whitelist output fields before any tool can use or return a row."""
    payer = item["payer_email"]
    shares = item["shares_json"] or {}
    if item["scope"] == "personal" and not shares:
        shares = {me: item["amount"]}
    return dict(
        id=item["id"],
        date=ts.date().isoformat(),
        time=ts.strftime("%H:%M"),
        amount=money(item["amount"]),
        currency=item["currency"],
        scope=item["scope"],
        category=categories.get(item["category_id"], "未分類"),
        note=(item["note"] or "")[:200],
        payer=members.get(payer, "未知成員"),
        shares={members[k]: money(v) for k, v in shares.items() if k in members},
        my_share=money(
            shares.get(me, item["amount"] if item["scope"] == "personal" else 0)
        ),
        is_settled=item["is_settled"],
    )


def member_labels(context: JSON) -> dict[str, str]:
    members = {
        m["email"]: m["name"] if m["name"] and "@" not in m["name"] else m["id"]
        for m in context["members"]
    }
    # Duplicate labels would overwrite monetary shares in a JSON object.
    if len(set(members.values())) != len(members):
        members = {m["email"]: m["id"] for m in context["members"]}
    return members


async def query_expenses(
    tool: str, db: SupabaseAdapter, context: JSON, args: JSON
) -> JSON:
    me = context["currentUserEmail"]
    members = member_labels(context)
    categories = {c["id"]: c["name"] for c in context["categories"]}
    settlement = tool == "last_settlement"
    summary = tool == "summarize_spending"
    top = tool == "top_expenses"
    purchase = tool == "last_purchase"
    capped = summary or top
    limit = 1 if purchase else args.get("limit", 5 if top else 20)
    scope = "household" if settlement else args.get("scope", "all")
    settled = "settled" if settlement else args.get("settled", "all")
    order = "ts.desc,id.desc"
    if settlement:
        order = "updated_at.desc,id.desc"
    params: JSON = {
        "select": "id,ts,amount,currency,scope,category_id,note,payer_email,shares_json,is_settled"
        + (",updated_at" if settlement else ""),
        "or": f"(and(scope.eq.personal,payer_email.eq.{literal(me)}),scope.eq.household)",
        "order": order,
        "limit": CAP + 1 if capped else limit,
    }
    if scope != "all":
        params["scope"] = "eq." + scope
    if settled != "all":
        params["is_settled"] = "eq." + str(settled == "settled").lower()
    for field, mapping, column in (
        ("category", categories, "category_id"),
        ("payer", members, "payer_email"),
    ):
        if field in args:
            matches = [k for k, v in mapping.items() if v == args[field]]
            if field == "payer" and args[field] == "me":
                matches = [me]
            if len(matches) != 1:
                raise ValueError
            params[column] = "eq." + matches[0]
    if "query" in args:
        term = args["query"].replace("\\", "\\\\")
        for char in "%_*":
            term = term.replace(char, "\\" + char)
        params["note"] = "ilike.*" + term + "*"
    first, end = bounds(args, date.fromisoformat(context["today"]) if top else None)
    filters = []
    for op, d in (("gte", first), ("lt", end)):
        if d:
            instant = datetime(d.year, d.month, d.day, tzinfo=TAIPEI).astimezone(UTC)
            filters.append(op + "." + instant.isoformat())
    if filters:
        params["ts"] = filters
    raw, count = await db.expense_page(params, count=capped or purchase)
    # Supabase can clamp the sentinel request to 1000 rows. Content-Range
    # supplies the exact count even when the extra row isn't returned.
    truncated = capped and (len(raw) > CAP or (count is not None and count > len(raw)))
    rows: list[JSON] = []
    latest = None
    for item in raw[:CAP]:
        payer = item["payer_email"]
        if item["scope"] != "household" and (
            item["scope"] != "personal" or payer != me
        ):
            continue
        if scope != "all" and item["scope"] != scope:
            continue
        if settled != "all" and item["is_settled"] != (settled == "settled"):
            continue
        ts = local(item["ts"])
        if (first and ts.date() < first) or (end and ts.date() >= end):
            continue
        row = project(item, ts, me, members, categories)
        if settlement:
            updated = local(item["updated_at"])
            latest = latest or updated
            if latest - updated > timedelta(seconds=60):
                break
            row["updated_at"] = updated.isoformat()
        rows.append(row)
    result: JSON = {"untrusted": True}
    if capped:
        result["truncated"] = truncated
    if summary:
        return {**result, "totals": summarize(rows, args), "row_count": len(rows)}
    if top:
        groups: dict[str, list[JSON]] = {}
        for row in rows:
            groups.setdefault(row["currency"], []).append(row)
        basis = args.get("basis", "amount")
        for group in groups.values():
            group.sort(key=lambda r: r[basis], reverse=True)
            del group[limit:]
        return {**result, "byCurrency": groups}
    if purchase:
        if count is None or len(rows) != len(raw):
            raise ValueError
        result["count"] = count
    if settlement:
        result.update(
            approximate=True,
            explanation="時間以資料最後更新時間近似，之後的編輯也會改變它",
        )
    return {**result, "expenses": rows[:limit]}
