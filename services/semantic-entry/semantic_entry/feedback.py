"""Closed, value-free feedback for a verified user's source request."""

import asyncio
import os
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from starlette.requests import Request

from .contracts import JSON, MAX_DRAFTS, exact_keys, load_provider_json, object_
from .errors import SemanticError
from .tracing import correlation_key, trace_id

FIELDS = frozenset(
    "note amount currency date categoryId scope payerEmail splitMemberEmails shares".split()
)
# Langfuse deduplicates within a UTC date. This is not the interaction time.
SCORE_TIMESTAMP = datetime(2026, 1, 1, tzinfo=UTC)
FLUSH_TIMEOUT = 2.0
_flush_lock = Lock()


def _flush(client: Any) -> bool:
    # A timed-out await cannot cancel a running SDK queue join.
    try:
        client.flush()
        return True
    except Exception:
        # Never leave a raw exception on a future after the caller times out.
        return False
    finally:
        _flush_lock.release()


async def parse_feedback(request: Request) -> JSON:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 8192:
            raise SemanticError(400, "body_too_large")
    try:
        payload = load_provider_json(body.decode())
        if "drafts" in payload:
            exact_keys(payload, ["drafts"])
            drafts = payload["drafts"]
            if not isinstance(drafts, list) or not 1 <= len(drafts) <= MAX_DRAFTS:
                raise ValueError
            seen = set()
            for draft in drafts:
                exact_keys(object_(draft), ["draftIndex", "edited", "editedFields"])
                index, fields = draft["draftIndex"], draft["editedFields"]
                if (
                    type(index) is not int
                    or not 0 <= index < MAX_DRAFTS
                    or index in seen
                    or not isinstance(fields, list)
                    or len(fields) > len(FIELDS)
                    or any(not isinstance(f, str) or f not in FIELDS for f in fields)
                    or len(set(fields)) != len(fields)
                    or draft["edited"] is not bool(fields)
                ):
                    raise ValueError
                seen.add(index)
        else:
            exact_keys(payload, ["rating"], ["path", "input", "draftCount"])
            count = payload.get("draftCount", 0)
            if (
                payload["rating"] not in ("up", "down")
                or payload.get("path", "direct") not in ("direct", "draft")
                or payload.get("input", "text") not in ("text", "image")
                or type(count) is not int
                or not 0 <= count <= MAX_DRAFTS
            ):
                raise ValueError
        return payload
    except (ValueError, TypeError, RecursionError):
        raise SemanticError(400, "invalid_request") from None


async def send_feedback(
    client: Any,
    uid: str,
    identifier: str,
    payload: JSON,
    log: Callable[[JSON], None] | None,
) -> None:
    secret = os.getenv("SEMANTIC_TRACE_KEY", "")
    outcome = "disabled"
    if client is not None and secret.strip():
        try:
            target = trace_id(secret, uid, identifier)

            def score(
                name: str, value: str | int, *parts: str | int, **kwargs: Any
            ) -> None:
                client.create_score(
                    trace_id=target,
                    score_id=correlation_key(
                        secret, "score", uid, identifier, name, *parts
                    ),
                    timestamp=SCORE_TIMESTAMP,
                    name=name,
                    value=value,
                    data_type="CATEGORICAL" if isinstance(value, str) else "BOOLEAN",
                    **kwargs,
                )

            if "rating" in payload:
                metadata = {
                    k: payload[k]
                    for k in ("path", "input", "draftCount")
                    if k in payload
                }
                score(
                    "user_feedback", int(payload["rating"] == "up"), metadata=metadata
                )
            else:
                for draft in payload["drafts"]:
                    index = draft["draftIndex"]
                    score("draft_edited", int(draft["edited"]), index)
                    for field in draft["editedFields"]:
                        score("edited_fields", field, index, field)
            if _flush_lock.acquire(blocking=False):
                try:
                    worker = asyncio.get_running_loop().run_in_executor(
                        None, _flush, client
                    )
                except Exception:
                    _flush_lock.release()
                    raise
                async with asyncio.timeout(FLUSH_TIMEOUT):
                    if await asyncio.shield(worker):
                        return
                outcome = "export_failed"
            else:
                outcome = "flush_busy"
        except Exception:
            outcome = "export_failed"
    if log:
        with suppress(Exception):
            log({"node": "feedback", "status": outcome})
