"""OAuth claim checks only after Supabase validates the same bearer token."""

import base64
import json
from dataclasses import dataclass
from enum import StrEnum

from .contracts import JSON
from .errors import SemanticError
from .supabase import SupabaseAdapter


class Permission(StrEnum):
    EXPENSES_READ = "expenses:read"
    # #155 must define a separate grant before introducing drafts:write.


def granted_permissions(claims: JSON) -> frozenset[Permission]:
    client = claims.get("client_id")
    if isinstance(client, str) and client.strip():
        return frozenset({Permission.EXPENSES_READ})
    return frozenset()


@dataclass(frozen=True)
class Caller:
    db: SupabaseAdapter
    user: JSON
    permissions: frozenset[Permission]


async def authenticate(db: SupabaseAdapter, token: str) -> Caller:
    user = await db.authenticate()
    try:
        header, payload, signature = token.split(".")
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        if not header or not signature or not isinstance(claims, dict):
            raise ValueError
        client = claims.get("client_id")
        if (
            not isinstance(client, str)
            or not client.strip()
            or claims.get("aud") != "authenticated"
        ):
            raise ValueError
    except (ValueError, RecursionError):
        raise SemanticError(401, "unauthorized") from None
    return Caller(db, user, granted_permissions(claims))
