"""Eval-ready root trace output and de-identified context for Langfuse datasets."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from .contracts import JSON, UUID, date_only, parse_request, trim
from .conversation_io import MAX_IO_BYTES, make_cleaner
from .drafts import expense_from_draft

TAIPEI = ZoneInfo("Asia/Taipei")

_STANDARD_CATEGORIES = {
    "餐飲": "00000001-1111-4111-8111-111111111111",
    "交通": "00000002-1111-4111-8111-111111111111",
    "生活用品": "00000003-1111-4111-8111-111111111111",
    "其他": "00000004-1111-4111-8111-111111111111",
}

_MEMBER_NAMES = ("小安", "小美", "小明")

_EMAIL = re.compile(r"""@([^\s@"'{}\[\](),:;<>]+)""")
_IDN_DOTS = str.maketrans("。．｡", "...")
_SYNTHETIC_EMAIL = re.compile(r"[^@\s]+@example\.test", re.I)


def _privacy_violation(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _privacy_violation(k) or _privacy_violation(v) for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_privacy_violation(v) for v in value)
    if not isinstance(value, str):
        return False
    while "%" in value:
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    text = value.lower().translate(_IDN_DOTS)
    return "uploads/" in text or any(
        domain.rstrip(".!?，、；：！？）】」』") != "example.test"
        for domain in _EMAIL.findall(text)
    )


def _valid_eval_context(context: Any) -> bool:
    if not isinstance(context, dict):
        return False
    current_email = context.get("currentUserEmail")
    if not isinstance(current_email, str) or not current_email.strip():
        return False
    members = context.get("members")
    if not isinstance(members, list) or not members:
        return False
    if not all(
        isinstance(m, dict)
        and all(
            isinstance(m.get(k), str) and m[k].strip() for k in ("id", "email", "name")
        )
        for m in members
    ):
        return False
    if current_email not in {m["email"] for m in members} or any(
        not _SYNTHETIC_EMAIL.fullmatch(m["email"]) for m in members
    ):
        return False
    categories = context.get("categories")
    if not isinstance(categories, list):
        return False
    return all(
        isinstance(c, dict)
        and UUID.fullmatch(c.get("id") or "")
        and all(isinstance(c.get(k), str) and c[k].strip() for k in ("id", "name"))
        for c in categories
    )


def _eligible_inputs(inputs: Any) -> bool:
    if (
        not isinstance(inputs, list)
        or not inputs
        or any(
            not isinstance(m, dict)
            or not isinstance(m.get("content"), str)
            or "…[truncated]" in m["content"]
            or "[images:" in m["content"]
            or m["content"].startswith("[commit:")
            for m in inputs
        )
        or inputs[-1].get("role") != "user"
    ):
        return False
    text = inputs[-1]["content"]
    if re.match(r"^\[[^\]]+\]", text) and not text.startswith(
        ("[analyze]", "[revise]")
    ):
        return False
    turns = list(inputs[:-1])
    if text.startswith("[revise]"):
        if not turns or turns[-1].get("role") != "assistant":
            return False
        try:
            drafts = json.loads(turns.pop()["content"])
        except json.JSONDecodeError:
            return False
        if not isinstance(drafts, dict) or not isinstance(drafts.get("drafts"), list):
            return False
    if len(turns) % 2:
        return False
    history = []
    for i in range(0, len(turns), 2):
        question, answer = turns[i : i + 2]
        if question.get("role") != "assistant" or answer.get("role") != "user":
            return False
        history.append({"question": question["content"], "answer": answer["content"]})
    stripped = re.sub(r"^\[(analyze|revise)\]\s*", "", text)
    if not trim(stripped):
        return False
    try:
        parsed = parse_request(
            {
                "requestId": "00000000-0000-4000-8000-000000000000",
                "text": stripped,
                "history": history,
            }
        )
    except (ValueError, TypeError):
        return False
    return bool(parsed.get("text"))


def _synthetic_member(index: int) -> JSON:
    member_id = chr(ord("a") + index) if index < 26 else f"member{index + 1}"
    name = _MEMBER_NAMES[index] if index < len(_MEMBER_NAMES) else f"成員{index + 1}"
    return {
        "id": member_id,
        "email": f"{member_id}@example.test",
        "name": name,
    }


def _build_context(
    context: JSON, clean: Callable[[str], str]
) -> tuple[JSON, dict[str, str], dict[str, str]] | None:
    current_raw = context.get("currentUserEmail")
    members_raw = context.get("members")
    categories_raw = context.get("categories")
    if (
        not isinstance(current_raw, str)
        or not current_raw.strip()
        or not isinstance(members_raw, list)
        or not members_raw
        or not isinstance(categories_raw, list)
    ):
        return None

    current_key = current_raw.strip().casefold()
    raw_member_keys: list[str] = []
    for member in members_raw:
        if not isinstance(member, dict):
            return None
        email = member.get("email")
        if not isinstance(email, str) or not email.strip():
            return None
        raw_member_keys.append(email.strip().casefold())
    if current_key not in raw_member_keys:
        return None

    member_map: dict[str, str] = {}
    synthetic_members: list[JSON] = []

    def register_member(key: str) -> None:
        if key in member_map:
            return
        entry = _synthetic_member(len(synthetic_members))
        member_map[key] = entry["email"]
        synthetic_members.append(entry)

    register_member(current_key)
    for key in raw_member_keys:
        register_member(key)

    cleaned_categories: list[tuple[str, str]] = []
    seen_category_ids: set[str] = set()
    for category in categories_raw:
        if not isinstance(category, dict):
            return None
        raw_id = category.get("id")
        raw_name = category.get("name")
        if (
            not isinstance(raw_id, str)
            or not raw_id.strip()
            or raw_id in seen_category_ids
            or not isinstance(raw_name, str)
        ):
            return None
        cleaned_name = clean(raw_name)
        if not cleaned_name.strip():
            return None
        seen_category_ids.add(raw_id)
        cleaned_categories.append((raw_id, cleaned_name))

    name_counts = Counter(name for _, name in cleaned_categories)
    category_map: dict[str, str] = {}
    synthetic_categories: list[JSON] = []
    next_seq = 5
    for raw_id, cleaned_name in cleaned_categories:
        if cleaned_name in _STANDARD_CATEGORIES and name_counts[cleaned_name] == 1:
            synth_id = _STANDARD_CATEGORIES[cleaned_name]
        else:
            synth_id = f"{next_seq:08d}-1111-4111-8111-111111111111"
            next_seq += 1
        category_map[raw_id] = synth_id
        synthetic_categories.append({"id": synth_id, "name": cleaned_name})

    eval_context: JSON = {
        "currentUserEmail": member_map[current_key],
        "members": synthetic_members,
        "categories": synthetic_categories,
    }
    if not _valid_eval_context(eval_context):
        return None
    return eval_context, member_map, category_map


def _normalize_number(value: Any, *, allow_zero: bool) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if allow_zero:
        if value < 0:
            return None
    elif value <= 0:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00").replace("z", "+00:00")
        )
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _normalize_ts(value: Any) -> str | None:
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    return (
        parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _normalize_scheduled_for(value: Any) -> str | None:
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    return f"{parsed.astimezone(TAIPEI).date().isoformat()}T00:00:00+08:00"


def _map_member(value: Any, member_map: dict[str, str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return member_map.get(value.strip().casefold())


def _map_shares(
    raw_shares: Any, amount: int | float, member_map: dict[str, str]
) -> dict[str, int | float] | None:
    if not isinstance(raw_shares, dict) or not raw_shares:
        return None
    shares: dict[str, int | float] = {}
    for raw_email, raw_amount in raw_shares.items():
        mapped_email = _map_member(raw_email, member_map)
        mapped_amount = _normalize_number(raw_amount, allow_zero=True)
        if mapped_email is None or mapped_amount is None or mapped_email in shares:
            return None
        shares[mapped_email] = mapped_amount
    if sum(shares.values()) != amount:
        return None
    return shares


def _map_category(row: JSON, category_map: dict[str, str]) -> tuple[bool, str | None]:
    if "category_id" not in row:
        return False, None
    raw_category = row["category_id"]
    if raw_category is None:
        return True, None
    if not isinstance(raw_category, str):
        return False, None
    mapped = category_map.get(raw_category)
    if mapped is None:
        return False, None
    return True, mapped


def _convert_expense(
    row: Any,
    member_map: dict[str, str],
    category_map: dict[str, str],
    clean: Callable[[str], str],
) -> JSON | None:
    if not isinstance(row, dict):
        return None
    amount = _normalize_number(row.get("amount"), allow_zero=False)
    currency = row.get("currency")
    scope = row.get("scope")
    ts = _normalize_ts(row.get("ts"))
    payer_email = _map_member(row.get("payer_email"), member_map)
    is_settled = row.get("is_settled")
    cat_ok, category_id = _map_category(row, category_map)
    if (
        amount is None
        or not isinstance(currency, str)
        or not trim(currency)
        or scope not in ("personal", "household")
        or not cat_ok
        or ts is None
        or payer_email is None
        or type(is_settled) is not bool
    ):
        return None
    shares = _map_shares(row.get("shares_json"), amount, member_map)
    if shares is None:
        return None

    output: JSON = {
        "status": "valid",
        "fields": {
            "amount": amount,
            "currency": currency,
            "scope": scope,
            "category_id": category_id,
            "ts": ts,
            "payer_email": payer_email,
            "shares_json": shares,
            "is_settled": is_settled,
        },
    }
    if "note" in row and row["note"] is not None:
        if not isinstance(row["note"], str):
            return None
        cleaned_note = clean(row["note"])
        if cleaned_note.strip():
            output["noteContains"] = [cleaned_note]
    return output


def _convert_scheduled(
    row: Any,
    member_map: dict[str, str],
    category_map: dict[str, str],
    clean: Callable[[str], str],
) -> JSON | None:
    if not isinstance(row, dict):
        return None
    amount = _normalize_number(row.get("amount"), allow_zero=False)
    currency = row.get("currency")
    scope = row.get("scope")
    kind = row.get("kind")
    scheduled_for = _normalize_scheduled_for(row.get("scheduled_for"))
    cat_ok, category_id = _map_category(row, category_map)
    if (
        amount is None
        or not isinstance(currency, str)
        or not trim(currency)
        or scope not in ("personal", "household")
        or not isinstance(kind, str)
        or not trim(kind)
        or scheduled_for is None
        or not cat_ok
    ):
        return None
    if "payer_email" in row and _map_member(row["payer_email"], member_map) is None:
        return None
    if (
        "shares_json" in row
        and _map_shares(row["shares_json"], amount, member_map) is None
    ):
        return None

    fields: JSON = {
        "amount": amount,
        "currency": currency,
        "scope": scope,
        "category_id": category_id,
        "kind": kind,
        "scheduled_for": scheduled_for,
    }
    if row.get("recurrence_rule") is not None:
        if not isinstance(row["recurrence_rule"], str):
            return None
        fields["recurrence_rule"] = row["recurrence_rule"]
    for int_key in ("recurrence_weekday", "recurrence_month_day"):
        if row.get(int_key) is not None:
            if type(row[int_key]) is not int:
                return None
            fields[int_key] = row[int_key]

    output: JSON = {"status": "scheduled_created", "fields": fields}
    if "note" in row and row["note"] is not None:
        if not isinstance(row["note"], str):
            return None
        cleaned_note = clean(row["note"])
        if cleaned_note.strip():
            output["noteContains"] = [cleaned_note]
    return output


def _convert_rejected(result: JSON, clean: Callable[[str], str]) -> JSON | None:
    raw_issues: list[Any] = []
    if "issues" in result:
        if not isinstance(result["issues"], list):
            return None
        raw_issues.extend(result["issues"])
    if "draftIssues" in result:
        if not isinstance(result["draftIssues"], list):
            return None
        for draft in result["draftIssues"]:
            if not isinstance(draft, dict) or not isinstance(draft.get("issues"), list):
                return None
            raw_issues.extend(draft["issues"])
    issues: list[JSON] = []
    for item in raw_issues:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("field"), str)
            or not isinstance(item.get("code"), str)
        ):
            return None
        issues.append({"field": clean(item["field"]), "code": clean(item["code"])})
    if not issues:
        return None
    return {"status": "rejected", "issues": issues}


def _convert_output(
    result: JSON,
    context: JSON,
    member_map: dict[str, str],
    category_map: dict[str, str],
    clean: Callable[[str], str],
) -> JSON | None:
    status = result.get("status")
    if status == "created":
        if "expenses" in result:
            rows = result["expenses"]
            if not isinstance(rows, list) or len(rows) != 1:
                return None
            row = rows[0]
        elif "expense" in result:
            row = result["expense"]
        else:
            return None
        return _convert_expense(row, member_map, category_map, clean)
    if status == "drafts":
        drafts = result.get("drafts")
        if (
            not isinstance(drafts, list)
            or len(drafts) != 1
            or not isinstance(drafts[0], dict)
            or drafts[0].get("status") != "complete"
        ):
            return None
        try:
            expense = expense_from_draft(drafts[0], context)
        except Exception:
            return None
        return _convert_expense(expense, member_map, category_map, clean)
    if status == "scheduled_created":
        return _convert_scheduled(
            result.get("scheduledExpense"), member_map, category_map, clean
        )
    if status == "needs_input":
        return {"status": "needs_input"}
    if status == "rejected":
        return _convert_rejected(result, clean)
    if status == "reply":
        reply = result.get("reply")
        if not isinstance(reply, str):
            return None
        cleaned = clean(reply)
        if not cleaned.strip():
            return None
        return {"status": "reply", "replyContainsAnyPerGroup": [[cleaned]]}
    return None


def build_dataset_trace(
    request: JSON,
    result: JSON,
    context: JSON | None,
    inputs: list[JSON],
) -> tuple[JSON, JSON] | None:
    """Build eval-ready root output and metadata, or None to fall back to summary."""
    if not isinstance(request, dict) or not isinstance(result, dict):
        return None
    if context is None or not isinstance(context, dict):
        return None
    action = request.get("action", "analyze")
    if action not in ("analyze", "revise") or request.get("images"):
        return None
    if not _eligible_inputs(inputs):
        return None
    try:
        today = date_only(context.get("today"))
        reference_date = date_only(context.get("referenceDate"))
    except ValueError:
        return None
    if reference_date > today:
        return None

    clean = make_cleaner(request, result)
    built_context = _build_context(context, clean)
    if built_context is None:
        return None
    eval_context, member_map, category_map = built_context

    output = _convert_output(result, context, member_map, category_map, clean)
    if output is None:
        return None

    metadata: JSON = {
        "referenceDate": reference_date,
        "evalContext": eval_context,
    }
    if today != reference_date:
        metadata["today"] = today

    if _privacy_violation([inputs, output, metadata]):
        return None
    try:
        if (
            len(json.dumps(inputs)) > MAX_IO_BYTES
            or len(json.dumps(output)) > MAX_IO_BYTES
            or len(json.dumps(metadata)) > MAX_IO_BYTES
        ):
            return None
    except (TypeError, ValueError):
        return None
    return output, metadata
