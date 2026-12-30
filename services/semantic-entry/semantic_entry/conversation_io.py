"""Allowlisted conversation projection for opt-in Langfuse export."""

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

from .contracts import JSON

MAX_IO_BYTES = 16 * 1024

_LOCATION = r"https?://\S+|gs://\S+|uploads/\S+|data:image/\S+"
_PRIVATE = re.compile(
    _LOCATION + r"|authorization\s*[:=][^\r\n]*|bearer\s+\S+"
    r"|(?:iVBORw0KGgo|/9j/|R0lGOD|UklGR|JVBERi0)[a-z0-9+/=_-]*"
    r"|(?a:[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]*[a-z0-9-])"
    r"|[a-f0-9]{8}-?[a-f0-9]{4}-?[a-f0-9]{4}-?[a-f0-9]{4}-?[a-f0-9]{12}"
    r"|[a-z0-9+/=_-]{80,}",
    re.I,
)


def _clean_encoded(match: re.Match[str]) -> str:
    token = match.group()
    decoded = unquote(unquote(token))
    if decoded != token and re.search(_LOCATION, decoded, re.I):
        return "[redacted]"
    return token


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bounded(messages: list[JSON]) -> list[JSON]:
    # Budget the SDK's ASCII-escaped JSON, including escaping and array framing.
    marker = "…[truncated]"
    limit = MAX_IO_BYTES
    if len(json.dumps(messages)) <= limit:
        return messages
    while messages:
        first = messages[0]
        content = first["content"]
        first["content"] = marker
        remaining = limit - len(json.dumps(messages))
        if remaining < 0:
            messages.pop(0)
            continue
        low, high = 0, min(len(content), remaining)
        while low < high:
            mid = (low + high + 1) // 2
            if len(json.dumps(content[:mid])) - 2 <= remaining:
                low = mid
            else:
                high = mid - 1
        first["content"] = content[:low] + marker
        break
    return messages


def make_cleaner(request: JSON, result: JSON) -> Callable[[str], str]:
    secrets = [
        *(request.get("images") or ()),
        request.get("resumeToken"),
        result.get("resumeToken"),
    ]

    def clean(value: str) -> str:
        for secret in secrets:
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[redacted]")
        if "%" in value:
            value = re.sub(r"\S+", _clean_encoded, value)
        return _PRIVATE.sub("[redacted]", value)

    return clean


def messages(
    request: JSON, result: JSON, categories: dict[str, str]
) -> tuple[list[JSON], list[JSON]]:
    members: dict[str, str] = {}
    clean = make_cleaner(request, result)

    def member(email: str) -> str:
        return members.setdefault(email.casefold(), f"member_{len(members) + 1}")

    def summary(row: JSON) -> JSON:
        def value(key: str) -> Any:
            field = row.get(key)
            return field.get("value") if isinstance(field, dict) else field

        payer = value("payerEmail") or row.get("payer_email")
        split = (
            value("splitMemberEmails")
            if "splitMemberEmails" in row
            else list(row.get("shares_json", {}))
        )
        category = categories.get(value("categoryId") or row.get("category_id") or "")
        item = {
            k: value(k)
            for k in ("note", "amount", "currency", "date", "ts", "scope")
            if k in row
        }
        return {
            **{
                k: clean(v) if isinstance(v, str) else v
                for k, v in item.items()
                if v is None or isinstance(v, (str, int))
            },
            "category": clean(category) if category else None,
            "payer": member(payer) if payer else None,
            "splitMembers": [member(email) for email in split]
            if split is not None
            else None,
        }

    inputs = []
    for turn in request.get("history", [])[-3:]:
        inputs.extend(
            [
                {"role": "assistant", "content": clean(turn["question"])},
                {"role": "user", "content": clean(turn["answer"])},
            ]
        )
    action = request.get("action", "analyze")
    drafts = [summary(d) for d in request.get("drafts", [])]
    if action == "revise":
        inputs.append({"role": "assistant", "content": _json({"drafts": drafts})})
    if action == "commit":
        text = f"[commit: {len(drafts)} drafts] " + _json(drafts)
    else:
        text = f"[{action}] " + clean(request["text"]) if request.get("text") else ""
        if request.get("images"):
            text = f"{text} [images: {len(request['images'])}]".strip()
    inputs.append({"role": "user", "content": text})

    status = result.get("status", "error")
    data: JSON = {"status": status}
    lines = []
    if result.get("reply"):
        data["reply"] = clean(result["reply"])
        lines.append(data["reply"])
    if status == "needs_input":
        data["question"] = clean(result["question"])
        data["options"] = [clean(o["label"]) for o in result.get("options", [])]
        lines.extend([data["question"], *data["options"]])
        if "purpose" in result:
            data["purpose"] = clean(result["purpose"])
        if "allowFreeText" in result:
            data["allowFreeText"] = result["allowFreeText"]
    if status in ("needs_input", "rejected"):
        issues = [*result.get("issues", [])]
        for draft in result.get("draftIssues", []):
            issues.extend(draft["issues"])
        data["issues"] = [
            {"field": clean(i["field"]), "code": clean(i["code"])} for i in issues
        ]
        lines.extend(i["code"] for i in data["issues"])
    elif status == "drafts":
        data["drafts"] = [summary(d) for d in result["drafts"]]
        for d in data["drafts"]:
            lines.append(
                " ".join(
                    str(d[k])
                    for k in ("note", "amount", "currency", "date", "category")
                    if d.get(k) is not None
                )
            )
    elif status == "created":
        rows = result["expenses"] if "expenses" in result else [result["expense"]]
        data["expenses"] = [summary(row) for row in rows]
        data["replayed"] = result.get("replayed", False)
        lines.append(f"已建立 {len(rows)} 筆")
    elif status == "scheduled_created":
        row = result["scheduledExpense"]
        item = summary(row)
        item["kind"] = row.get("kind")
        item["scheduled_for"] = row.get("scheduled_for")
        if row.get("recurrence_rule") is not None:
            item["recurrence_rule"] = row["recurrence_rule"]
        if row.get("recurrence_weekday") is not None:
            item["recurrence_weekday"] = row["recurrence_weekday"]
        if row.get("recurrence_month_day") is not None:
            item["recurrence_month_day"] = row["recurrence_month_day"]
        data["scheduledExpense"] = item
        data["replayed"] = result.get("replayed", False)
        lines.append("已建立排程")
    elif status == "error":
        data["code"] = clean(result["error"]["code"])
        lines.append(data["code"])
    lines.append(_json(data))
    return _bounded(inputs), _bounded(
        [{"role": "assistant", "content": "\n".join(lines)}]
    )
