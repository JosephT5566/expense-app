"""Shared defaults for structured and conversational expense entry."""

from .contracts import JSON

DEFAULT_CURRENCY = "TWD"
DEFAULT_SCOPE = "personal"


def default_scope(scope: str | None, *, shared_intent: bool = False) -> str:
    if scope is not None:
        return scope
    return "household" if shared_intent else DEFAULT_SCOPE


def default_payer_email(ctx: JSON) -> str:
    return ctx["currentUserEmail"]


def default_split_members(scope: str, ctx: JSON) -> list[str] | None:
    return [ctx["currentUserEmail"]] if scope == "personal" else None


def default_date(ctx: JSON) -> str:
    return ctx["today"]


def resolve_member(
    identifier: object, ctx: JSON, *, allow_me: bool = False
) -> tuple[JSON | None, str | None]:
    """Resolve only exact trusted identifiers; never infer relationships or fuzzy names."""
    if allow_me and identifier == "me":
        identifier = "我"
    if not isinstance(identifier, str):
        return None, "unknown_member"
    if identifier == "__ambiguous__":
        return None, "ambiguous_member"
    query = identifier.casefold()
    if identifier == "我":
        query = ctx["currentUserEmail"].casefold()
    found = [
        m
        for m in ctx["members"]
        if query in {m[k].casefold() for k in ("id", "email", "name")}
    ]
    if len(found) != 1:
        return None, "ambiguous_member" if found else "unknown_member"
    if (
        sum(
            m["email"].casefold() == found[0]["email"].casefold()
            for m in ctx["members"]
        )
        != 1
    ):
        return None, "ambiguous_member"
    return found[0], None
