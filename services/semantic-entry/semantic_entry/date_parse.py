"""Deterministic Taiwan-date parsing for text-path semantic entry."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

JSON = dict[str, Any]

WEEKDAY_INDEX = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}
WEEKDAY_PATTERN = r"[一二三四五六日天]"
# Full ISO-like or 年月日 first, so later month-day search can skip these spans.
FULL_DATE = re.compile(
    r"(?P<y>\d{4})\s*[年/-]\s*(?P<m>\d{1,2})\s*[月/-]\s*(?P<d>\d{1,2})\s*日?"
)
MONTH_DAY_CN = re.compile(r"(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*[日號]?")
MONTH_DAY_NUM = re.compile(r"(?P<m>\d{1,2})\s*[/-]\s*(?P<d>\d{1,2})")
LAST_WEEKDAY = re.compile(rf"上(?:個)?(?:週|星期|禮拜)(?P<w>{WEEKDAY_PATTERN})")
THIS_WEEKDAY = re.compile(rf"這(?:個)?(?:週|星期|禮拜)(?P<w>{WEEKDAY_PATTERN})")
BARE_WEEKDAY = re.compile(rf"(?:禮拜|星期|週)(?P<w>{WEEKDAY_PATTERN})")
RELATIVE = re.compile(r"前天|昨天|今天")
DATE_UNCERTAIN = re.compile(r"日期不確定|撤回.*日期|日期.*不確定|不確定日期")


def parse_iso_date(value: str) -> date | None:
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if parsed.isoformat() != value or parsed.year < 100:
        return None
    return parsed


def _calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _weekday_in_week(week_monday: date, weekday: int) -> date:
    return week_monday + timedelta(days=weekday)


def _occupied(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(
        start < existing_end and end > existing_start
        for existing_start, existing_end in spans
    )


def _add_span(spans: list[tuple[int, int]], start: int, end: int) -> None:
    spans.append((start, end))


def strip_date_tokens(text: str) -> str:
    """Replace standalone numeric dates with spaces, using the parser's precedence."""
    spans: list[tuple[int, int]] = []
    removable: list[tuple[int, int]] = []
    for pattern in (FULL_DATE, MONTH_DAY_CN, MONTH_DAY_NUM):
        for match in pattern.finditer(text):
            start, end = match.span()
            if _occupied(spans, start, end):
                continue
            spans.append((start, end))
            token = match.group().rstrip()
            end = start + len(token)
            if (
                (start > 0 and text[start - 1] in "0123456789./-−+")
                or re.match(
                    r"[0-9./-]|\s*(?:[人位個份張次杯碗件天晚時分歲%]|點(?!心))",
                    text[end:],
                )
                or (pattern is MONTH_DAY_NUM and "/" not in token)
            ):
                continue
            removable.append((start, end))
    for start, end in sorted(removable, reverse=True):
        text = text[:start] + " " + text[end:]
    return text


def parse_expense_date(
    text: str, today: str, reference_date: str | None = None
) -> JSON:
    """Parse a user date phrase against the conversation baseline.

    status is one of: resolved, needs_clarification, absent.
    A resolved result includes kind/value suitable for extraction.date.
    """
    baseline = parse_iso_date(reference_date or today)
    today_date = parse_iso_date(today)
    if baseline is None or today_date is None:
        return {"status": "needs_clarification", "kind": "absolute", "value": None}
    if not text or not text.strip():
        return {"status": "absent", "kind": None, "value": None}
    if DATE_UNCERTAIN.search(text):
        # Remove withdrawn date clauses before looking for a replacement.
        text = re.sub(r"撤回[^，,。；;\n]*?(?=改成|改為|[，,。；;\n]|$)", "", text)
        if (
            not FULL_DATE.search(text)
            and not MONTH_DAY_CN.search(text)
            and not MONTH_DAY_NUM.search(text)
        ):
            return {"status": "needs_clarification", "kind": "absolute", "value": None}

    candidates: list[JSON] = []
    spans: list[tuple[int, int]] = []

    for match in FULL_DATE.finditer(text):
        year, month, day = int(match["y"]), int(match["m"]), int(match["d"])
        resolved = _calendar_date(year, month, day)
        _add_span(spans, match.start(), match.end())
        if resolved is None:
            candidates.append({"status": "needs_clarification", "source": "full"})
        elif resolved > today_date:
            candidates.append({"status": "needs_clarification", "source": "future"})
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "start": match.start(),
                    "end": match.end(),
                }
            )

    relative_kind = {
        "今天": "today",
        "昨天": "yesterday",
        "前天": "day_before_yesterday",
    }
    relative_offset = {"today": 0, "yesterday": 1, "day_before_yesterday": 2}
    for match in RELATIVE.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        kind = relative_kind[match.group()]
        resolved = baseline - timedelta(days=relative_offset[kind])
        _add_span(spans, match.start(), match.end())
        candidates.append(
            {
                "status": "resolved",
                "kind": kind,
                "value": None,
                "day": resolved,
                "start": match.start(),
                "end": match.end(),
            }
        )

    def weekday_value(token: str) -> int:
        return WEEKDAY_INDEX[token]

    for match in LAST_WEEKDAY.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        resolved = _weekday_in_week(
            _monday(baseline) - timedelta(days=7), weekday_value(match["w"])
        )
        _add_span(spans, match.start(), match.end())
        if resolved > today_date:
            candidates.append({"status": "needs_clarification", "source": "future"})
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "weekday": weekday_value(match["w"]),
                    "start": match.start(),
                    "end": match.end(),
                }
            )

    for match in THIS_WEEKDAY.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        resolved = _weekday_in_week(_monday(baseline), weekday_value(match["w"]))
        _add_span(spans, match.start(), match.end())
        if resolved > today_date:
            candidates.append({"status": "needs_clarification", "source": "future"})
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "weekday": weekday_value(match["w"]),
                    "start": match.start(),
                    "end": match.end(),
                }
            )

    for match in MONTH_DAY_CN.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        month, day = int(match["m"]), int(match["d"])
        resolved = _calendar_date(baseline.year, month, day)
        _add_span(spans, match.start(), match.end())
        if resolved is None:
            candidates.append({"status": "needs_clarification", "source": "invalid"})
        elif resolved > today_date:
            candidates.append({"status": "needs_clarification", "source": "future"})
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "start": match.start(),
                    "end": match.end(),
                }
            )

    for match in MONTH_DAY_NUM.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        month, day = int(match["m"]), int(match["d"])
        resolved = _calendar_date(baseline.year, month, day)
        _add_span(spans, match.start(), match.end())
        if resolved is None:
            candidates.append({"status": "needs_clarification", "source": "invalid"})
        elif resolved > today_date:
            candidates.append({"status": "needs_clarification", "source": "future"})
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "start": match.start(),
                    "end": match.end(),
                }
            )

    # Bare weekdays after the more specific phrases have been consumed.
    for match in BARE_WEEKDAY.finditer(text):
        if _occupied(spans, match.start(), match.end()):
            continue
        weekday = weekday_value(match["w"])
        resolved = _weekday_in_week(_monday(baseline), weekday)
        _add_span(spans, match.start(), match.end())
        if resolved > today_date:
            candidates.append(
                {
                    "status": "needs_clarification",
                    "source": "future",
                    "weekday": weekday,
                    "start": match.start(),
                    "end": match.end(),
                }
            )
        else:
            candidates.append(
                {
                    "status": "resolved",
                    "kind": "absolute",
                    "value": resolved.isoformat(),
                    "day": resolved,
                    "weekday": weekday,
                    "start": match.start(),
                    "end": match.end(),
                    "bare_weekday": True,
                }
            )

    # Attach a nearby leftover weekday as a constraint (e.g. 前天禮拜三).
    weekday_only = [
        c for c in candidates if c.get("weekday") is not None and c.get("bare_weekday")
    ]
    dated = [
        c for c in candidates if c.get("day") is not None and not c.get("bare_weekday")
    ]
    if dated and weekday_only:
        kept = []
        used_weekdays: set[int] = set()
        for item in candidates:
            if item.get("bare_weekday"):
                near = any(
                    abs(item["start"] - other["start"]) <= 12
                    or abs(item["end"] - other["end"]) <= 12
                    for other in dated
                )
                if near:
                    used_weekdays.add(item["weekday"])
                    continue
            kept.append(item)
        candidates = kept
        for item in dated:
            if item.get("day") is not None and used_weekdays:
                if any(w != item["day"].weekday() for w in used_weekdays):
                    return {
                        "status": "needs_clarification",
                        "kind": "absolute",
                        "value": None,
                    }

    if any(c["status"] == "needs_clarification" for c in candidates):
        return {"status": "needs_clarification", "kind": "absolute", "value": None}

    resolved_candidates = [
        c for c in candidates if c["status"] == "resolved" and c.get("day") is not None
    ]
    if not resolved_candidates:
        return {"status": "absent", "kind": None, "value": None}
    days = {c["day"] for c in resolved_candidates}
    if len(days) > 1:
        return {"status": "needs_clarification", "kind": "absolute", "value": None}
    chosen = resolved_candidates[0]
    return {"status": "resolved", "kind": chosen["kind"], "value": chosen["value"]}


def conversation_date_text(text: str, history: list[JSON] | None) -> str:
    """Prefer the latest history answer that looks like a date, else all answers + text."""
    parts = [text or ""]
    for turn in history or []:
        answer = turn.get("answer")
        if isinstance(answer, str) and answer.strip():
            parts.append(answer)
    # If the latest answer parses as a date phrase, use it alone so a correction
    # replaces an earlier date in the original text.
    for turn in reversed(history or []):
        answer = turn.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            continue
        if (
            FULL_DATE.search(answer)
            or MONTH_DAY_CN.search(answer)
            or MONTH_DAY_NUM.search(answer)
            or RELATIVE.search(answer)
            or LAST_WEEKDAY.search(answer)
            or THIS_WEEKDAY.search(answer)
            or BARE_WEEKDAY.search(answer)
        ):
            return answer
        if DATE_UNCERTAIN.search(answer):
            return answer
    return "\n".join(parts)
