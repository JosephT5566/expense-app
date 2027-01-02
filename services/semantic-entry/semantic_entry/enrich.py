"""Post-extraction, pre-normalize rules for text-path semantic entry."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from .date_parse import conversation_date_text, parse_expense_date
from .entry_defaults import resolve_member
from .normalize import MAX_EXPENSE_AMOUNT, safe_integer

JSON = dict[str, Any]

# 「一個人2480」contains the substring 個人; do not treat that as personal scope.
EXPLICIT_PERSONAL = re.compile(
    r"我的個人|個人支出|只有我一個人|(?<![一二兩三四五六七八九十0-9])個人(?!\s*\d)"
)
UNIT_PRICE = re.compile(r"(?:一個人|每人|一位|一張)\s*([0-9]{1,10})")


def is_explicit_personal(text: str) -> bool:
    return bool(text and EXPLICIT_PERSONAL.search(text))


def infer_unit_amount(text: str) -> int | None:
    amounts = [int(match.group(1)) for match in UNIT_PRICE.finditer(text or "")]
    if len(amounts) == 1 and 1 <= amounts[0] <= MAX_EXPENSE_AMOUNT:
        return amounts[0]
    return None


def _current_member(context: JSON) -> JSON | None:
    matches = [
        m
        for m in context.get("members", [])
        if m.get("email") == context.get("currentUserEmail")
    ]
    return matches[0] if len(matches) == 1 else None


def _resolved_payer(raw: JSON, context: JSON) -> JSON | None:
    identifier = raw.get("payerId")
    caller = _current_member(context)
    if identifier is None or identifier == "":
        return caller
    member, _ = resolve_member(identifier, context)
    return member


def apply_amount_basis(raw: JSON) -> bool:
    """Return whether the amount can be treated as a total."""
    basis = raw.get("amountBasis")
    unit = raw.get("unitAmount")
    if basis == "per_person":
        if unit is None:
            unit = raw.get("amount") if safe_integer(raw.get("amount"), 1) else None
        if unit is not None and safe_integer(unit, 1):
            raw["unitAmount"] = int(unit)
        count = raw.get("participantCount")
        if not safe_integer(count, 1):
            ids = raw.get("splitMemberIds")
            if isinstance(ids, list) and len(ids) >= 2:
                count = len(ids)
                raw["participantCount"] = count
        if (
            unit is not None
            and count is not None
            and safe_integer(unit, 1)
            and safe_integer(count, 1)
        ):
            total = int(unit) * int(count)
            if total <= MAX_EXPENSE_AMOUNT:
                raw["amount"] = total
                return True
        raw["amount"] = None
        return False
    if basis != "total" and unit is not None:
        raw["amount"] = None
        return False
    if basis == "total" and safe_integer(raw.get("amount"), 1):
        raw["amount"] = int(raw["amount"])
    return True


def apply_two_person_default(raw: JSON, text: str, context: JSON) -> None:
    members = context.get("members") or []
    if (
        len(members) != 2
        or is_explicit_personal(text)
        or raw.get("sharedIntentConfirmed") == "personal"
    ):
        return
    ids = raw.get("splitMemberIds")
    # Only default when participants were left unspecified. A partial list
    # (one known member) must still be repaired by clarification.
    if isinstance(ids, list) and len([i for i in ids if i]) >= 1:
        return
    payer = _resolved_payer(raw, context)
    caller = _current_member(context)
    if (
        payer is None
        or caller is None
        or payer.get("email") == context.get("currentUserEmail")
    ):
        return
    raw["scope"] = "household"
    raw["hasSharedIntent"] = True
    raw["splitMemberIds"] = [caller["id"], payer["id"]]
    if raw.get("participantCount") is None:
        raw["participantCount"] = 2


def apply_unconfirmed_shared_intent(raw: JSON, text: str, context: JSON) -> None:
    """When a non-self payer is named but participants cannot be defaulted."""
    payer = _resolved_payer(raw, context)
    if payer is None or payer.get("email") == context.get("currentUserEmail"):
        return
    if is_explicit_personal(text) and raw.get("sharedIntentConfirmed") not in (
        "together",
        "more",
    ):
        raw["payerId"] = payer["id"]
        raw["scope"] = "personal"
        raw["hasSharedIntent"] = False
        raw["splitMemberIds"] = None
        return
    if (
        raw.get("scope") == "household"
        and isinstance(raw.get("splitMemberIds"), list)
        and len(raw["splitMemberIds"]) >= 2
    ):
        return
    raw["payerId"] = payer["id"]
    if is_explicit_personal(text) or (raw.get("sharedIntentConfirmed") == "personal"):
        return
    # More than two members, or two-person default did not apply: mark shared
    # so normalize asks for participants rather than personal+other-payer.
    if raw.get("sharedIntentConfirmed") in ("together", "more"):
        return
    members = context.get("members") or []
    if len(members) == 2:
        return
    raw["scope"] = "household"
    raw["hasSharedIntent"] = True
    if not raw.get("splitMemberIds"):
        raw["splitMemberIds"] = None


def apply_date_from_text(
    raw: JSON, text: str, history: list[JSON] | None, context: JSON
) -> None:
    source = conversation_date_text(text, history)
    parsed = parse_expense_date(
        source,
        context["today"],
        context.get("referenceDate"),
    )
    current = raw.get("date") or {}
    if parsed["status"] == "resolved":
        raw["date"] = {"kind": parsed["kind"], "value": parsed["value"]}
        return
    if parsed["status"] == "needs_clarification":
        raw["date"] = {"kind": "absolute", "value": None}
        return
    # Parser found no date. If the model left a usable relative/absolute date
    # keep it, but do not let kind=missing or a null absolute stand when the
    # conversation actually mentioned a date that failed to parse above
    # (already handled). kind=missing stays only when the phrase is absent.
    if current.get("kind") in {None, "missing"}:
        return


def enrich_extraction(
    raw: JSON, text: str, context: JSON, history: list[JSON] | None = None
) -> JSON:
    result = deepcopy(raw)
    apply_date_from_text(result, text, history, context)
    spoken = "\n".join(
        [text or "", *[str(turn.get("answer") or "") for turn in (history or [])]]
    )
    unit = infer_unit_amount(spoken)
    # User-confirmed total wins; otherwise unit-price language overrides a
    # model amountBasis=total misread so we do not write the unit as the total.
    if unit is not None and result.get("amountBasisConfirmed") != "total":
        result["amountBasis"] = "per_person"
        if not safe_integer(result.get("unitAmount"), 1):
            result["unitAmount"] = unit
    if result.get("sharedIntentConfirmed") == "together":
        result["scope"] = "household"
        result["hasSharedIntent"] = True
    elif result.get("sharedIntentConfirmed") == "personal":
        result["scope"] = "personal"
        result["hasSharedIntent"] = False
        result["splitMemberIds"] = None
    apply_two_person_default(result, text, context)
    apply_unconfirmed_shared_intent(result, text, context)
    apply_amount_basis(result)
    return result
