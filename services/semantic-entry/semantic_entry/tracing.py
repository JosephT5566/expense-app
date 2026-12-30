"""Opt-in, tracing, metadata-only by default. Never give the SDK request objects or exceptions."""

import asyncio
import hmac
import json
import math
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .conversation_io import messages
from .dataset_trace import build_dataset_trace


def create_client() -> Any:
    if os.getenv("LANGFUSE_TRACING_ENABLED") != "true" or not all(
        os.getenv(key, "").strip()
        for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
    ):
        return None
    with suppress(Exception):
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider

        # Isolate the exporter from unrelated auto-instrumentation.
        return Langfuse(tracer_provider=TracerProvider())
    return None


# Closed schema: arbitrary nested values, free text, events and errors never
# cross this boundary. Names come from code, never from a graph payload.
NODES = frozenset(
    "authenticate load_context lookup quota resume route extract validate retry_validation persist emit_result metadata emit".split()
)
STEPS = NODES | {
    "semantic-entry",
    "semantic-status",
    "system-one-routing",
    "system-one-model",
    "expense-history",
    "create-scheduled-expense",
    "model",
    "tools",
    "final",
    "gemini-draft",
    "gemini-draft-final",
    "gemini-text",
    "gemini-stream",
    "gemini-final",
}
ENUMS = {
    "action": {"analyze", "revise", "commit", "status"},
    "mode": {"on", "off", "shadow"},
    "result": {
        "created",
        "scheduled_created",
        "drafts",
        "needs_input",
        "reply",
        "rejected",
        "completed",
        "not_found",
    },
    "branch": {"replay", "fast", "fallback", "resume", "shadow", "question"},
    "pricing": {"configured"},
}


def mask_metadata(values: dict[str, Any]) -> dict[str, str]:
    return {
        k: v
        for k, v in values.items()
        if type(v) is str
        and (
            (k in ENUMS and v in ENUMS[k])
            or (
                k in ("requestKey", "sourceRequestKey")
                and re.fullmatch("[0-9a-f]{64}", v)
            )
        )
    }


@dataclass
class Trace:
    start_root: Callable[[str | None], Any] | None = None
    conversation: str | None = None
    source: str | None = None
    session: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    io_request: dict[str, Any] | None = None
    io_result: dict[str, Any] | None = None
    categories: dict[str, str] = field(default_factory=dict)
    io_context: dict[str, Any] | None = None


def capture_request(request: dict[str, Any]) -> None:
    # Both POST graphs call this only after authentication and correlation.
    with suppress(Exception):
        item = _current.get()
        if (
            item
            and item.trace
            and os.getenv("LANGFUSE_TRACING_ENABLED") == "true"
            and os.getenv("LANGFUSE_LOG_IO") == "true"
        ):
            item.trace.io_request = request


def capture_categories(context: dict[str, Any]) -> None:
    with suppress(Exception):
        item = _current.get()
        if item and item.trace and item.trace.io_request is not None:
            item.trace.categories = {c["id"]: c["name"] for c in context["categories"]}


def capture_context(context: dict[str, Any], reference_date: Any) -> None:
    with suppress(Exception):
        item = _current.get()
        if (
            item
            and item.trace
            and item.trace.io_request is not None
            and os.getenv("LANGFUSE_TRACING_ENABLED") == "true"
            and os.getenv("LANGFUSE_LOG_IO") == "true"
        ):
            members = context.get("members")
            categories = context.get("categories")
            item.trace.io_context = {
                "today": context.get("today"),
                "referenceDate": reference_date,
                "currentUserEmail": context.get("currentUserEmail"),
                "members": (
                    [dict(m) if isinstance(m, dict) else m for m in members]
                    if isinstance(members, list)
                    else members
                ),
                "categories": (
                    [dict(c) if isinstance(c, dict) else c for c in categories]
                    if isinstance(categories, list)
                    else categories
                ),
            }


def capture_result(result: dict[str, Any]) -> None:
    with suppress(Exception):
        item = _current.get()
        if item and item.trace and item.trace.io_request is not None:
            item.trace.io_result = result


def _export_io(root: "Observation") -> None:
    trace = root.trace
    if (
        not trace
        or trace.io_request is None
        or trace.io_result is None
        or root.span is None
    ):
        return
    inputs, outputs = messages(trace.io_request, trace.io_result, trace.categories)
    root_output: Any = outputs
    root_metadata: dict[str, Any] | None = None
    with suppress(Exception):
        converted = build_dataset_trace(
            trace.io_request,
            trace.io_result,
            trace.io_context,
            inputs,
        )
        if converted is not None:
            root_output, root_metadata = converted
    with suppress(Exception):
        if root_metadata is not None:
            root.span.update(input=inputs, output=root_output, metadata=root_metadata)
        else:
            root.span.update(input=inputs, output=root_output)
    generation = root.span.start_observation(
        name="conversation-io", as_type="generation"
    )
    try:
        if trace.session:
            generation._otel_span.set_attribute("session.id", trace.session)
        generation.update(input=inputs, output=outputs)
    finally:
        generation.end()


def correlation_key(
    secret: str, domain: str, user_id: str, identifier: str, *parts: str | int
) -> str:
    if (
        not user_id
        or len(identifier) != 36
        or str(UUID(identifier)) != identifier.lower()
    ):
        raise ValueError
    data = json.dumps([domain, user_id, identifier.lower(), *parts]).encode()
    return hmac.digest(secret.encode(), data, "sha256").hex()


def trace_id(secret: str, user_id: str, identifier: str) -> str:
    from langfuse import Langfuse

    return Langfuse.create_trace_id(
        seed=correlation_key(secret, "trace", user_id, identifier)
    )


def correlate(
    user: dict[str, Any], identifier: str, action: str, mode: str | None = None
) -> None:
    active = _current.get()
    if active is None or active.trace is None:
        return
    trace = active.trace
    with suppress(Exception):
        trace.tags.update(mask_metadata({"action": action, "mode": mode}))
        secret = os.environ.get("SEMANTIC_TRACE_KEY")
        if not secret or not secret.strip() or not isinstance(user.get("id"), str):
            return
        uid = user["id"]
        if trace.start_root:
            root = trace.start_root(trace_id(secret, uid, identifier))
            active.span = root.start_observation(name="authenticate", as_type="span")
        if not trace.conversation:
            return
        session = correlation_key(secret, "session", uid, trace.conversation)
        tags = {"requestKey": correlation_key(secret, "request", uid, identifier)}
        if trace.source is not None:
            tags["sourceRequestKey"] = correlation_key(
                secret, "request", uid, trace.source
            )
        trace.session = session
        trace.tags.update(tags)


def generation_cost(model: str, counts: dict[str, int]) -> dict[str, float] | None:
    """Operator-supplied USD per million tokens, keyed by exact model."""
    with suppress(Exception):
        rates = json.loads(os.environ["SEMANTIC_TRACE_RATES"])[model]
        required = {"input"} if model in {"clairic", "clef"} else {"input", "output"}
        if not required.issubset(counts):
            return None
        costs = {}
        for key, count in counts.items():
            rate = rates[key]
            if type(rate) not in (int, float) or rate < 0 or not math.isfinite(rate):
                return None
            amount = count * rate / 1_000_000
            if not math.isfinite(amount):
                return None
            costs[key] = amount
        return costs
    return None


@dataclass
class Observation:
    trace: Trace | None = None
    span: Any = None
    outcome: str = "ok"
    usage: dict[str, int] | None = None
    tool_metadata: dict[str, Any] | None = None

    def set_tool_metadata(
        self,
        *,
        outcome: str,
        kind: str | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> None:
        if outcome not in ("created", "replayed", "validation_failed", "error"):
            return
        meta: dict[str, Any] = {"toolOutcome": outcome}
        if kind in ("one_time", "recurring"):
            meta["scheduleKind"] = kind
        if issues:
            meta["issues"] = [
                {"field": str(i["field"]), "code": str(i["code"])}
                for i in issues
                if isinstance(i, dict)
                and isinstance(i.get("field"), str)
                and isinstance(i.get("code"), str)
            ]
        self.tool_metadata = meta

    def tokens(self, data: object) -> None:
        if not isinstance(data, dict):
            return
        counts = {}
        for key, token_field in (
            ("input", "promptTokenCount"),
            ("output", "candidatesTokenCount"),
            ("reasoning", "thoughtsTokenCount"),
        ):
            value = data.get(token_field)
            if type(value) is int and 0 <= value < 2**53:
                counts[key] = value
        if counts:
            # Streaming usage snapshots are cumulative and can omit earlier fields.
            self.usage = (self.usage or {}) | counts


_current = ContextVar[Observation | None]("semantic_observation", default=None)


@contextmanager
def observe(
    name: str,
    *,
    model: str | None = None,
    kind: str = "span",
    client: Any = None,
    defer_root: bool = False,
) -> Iterator[Observation]:
    parent = _current.get()
    source = client if client is not None else parent.span if parent else None
    item = Observation(
        trace=Trace() if client is not None else parent.trace if parent else None
    )
    # Only the HTTP POST root waits for verified identity. The shared trace
    # survives task context copies in StreamingResponse and the graph.
    if defer_root and os.getenv("SEMANTIC_TRACE_KEY", "").strip() and item.trace:
        trace = item.trace

        def start_root(identifier: str | None) -> Any:
            trace.start_root = None
            item.span = client.start_observation(
                name=name,
                as_type="span",
                **({"trace_context": {"trace_id": identifier}} if identifier else {}),
            )
            return item.span

        trace.start_root = start_root
    elif source is not None and name in STEPS:
        with suppress(Exception):
            if model is not None:
                from .provider import MODEL

                if model not in ("clairic", "clef") and not MODEL.fullmatch(model):
                    model = None
            item.span = source.start_observation(
                name=name,
                as_type="generation"
                if model
                else "retriever"
                if kind == "retriever"
                else "tool"
                if kind == "tool"
                else "span",
                model=model,
            )
    token = _current.set(item)
    try:
        yield item
    except BaseException as exc:
        item.outcome = (
            "cancelled"
            if isinstance(exc, (asyncio.CancelledError, GeneratorExit))
            else "error"
        )
        raise
    finally:
        _current.reset(token)
        # Rejected requests have no verified identity. Keep random error traces.
        if item.trace and item.trace.start_root:
            with suppress(Exception):
                root = item.trace.start_root(None)
                if name == "authenticate":
                    item.span = root.start_observation(name=name, as_type="span")
        if item.span is not None:
            with suppress(Exception):
                tags: dict[str, Any] = (
                    mask_metadata(item.trace.tags) if item.trace else {}
                )
                if item.tool_metadata:
                    tags.update(item.tool_metadata)
                if item.trace and item.trace.session:
                    # Langfuse 5.3 explicit (non-current) spans predate authentication.
                    # Set the OTel session attribute on each before it ends.
                    item.span._otel_span.set_attribute("session.id", item.trace.session)
                costs = (
                    generation_cost(model, item.usage) if model and item.usage else None
                )
                if costs:
                    tags["pricing"] = "configured"
                item.span.update(
                    metadata=tags or None,
                    **({"cost_details": costs} if costs else {}),
                    level="DEFAULT" if item.outcome == "ok" else "ERROR",
                    status_message=item.outcome
                    if item.outcome in ("ok", "cancelled", "error")
                    else "error",
                    **({"usage_details": item.usage} if item.usage else {}),
                )
            with suppress(Exception):
                item.span.end()


def record_result(status: str) -> None:
    item = _current.get()
    if item and item.trace:
        with suppress(Exception):
            item.trace.tags.update(mask_metadata({"result": status}))


def record_node(name: str, update: dict[str, Any]) -> None:
    item = _current.get()
    if not item or not item.trace:
        return
    tags = item.trace.tags
    if name == "lookup" and update.get("result"):
        tags["branch"] = "replay"
    if name == "resume" and update.get("validation"):
        tags["branch"] = "resume"
    if name == "route":
        if tags.get("mode") == "shadow":
            tags["branch"] = "shadow"
        elif update.get("result"):
            tags["branch"] = "question"
        elif update.get("validation"):
            tags["branch"] = "fast"
        else:
            tags["branch"] = "fallback"


class TraceRequests:
    """Wrap ASGI response delivery so a streaming response keeps its parent alive."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        status = scope["method"] == "GET" and re.fullmatch(
            r"/semantic-entry/[^/]+", scope["path"]
        )
        if not status and (
            scope["method"] != "POST" or scope["path"] != "/semantic-entry"
        ):
            return await self.app(scope, receive, send)
        client = getattr(scope["app"].state, "tracing", None)
        if client is None:
            return await self.app(scope, receive, send)
        with observe(
            "semantic-status" if status else "semantic-entry",
            client=client,
            defer_root=not status,
        ) as root:
            if root.trace:
                headers = Headers(raw=scope.get("headers", []))
                root.trace.conversation = headers.get("x-semantic-conversation")
                root.trace.source = headers.get("x-semantic-source")
            complete = False

            async def forward(message: Message) -> None:
                nonlocal complete
                if (
                    message["type"] == "http.response.start"
                    and message["status"] >= 400
                ):
                    root.outcome = "error"
                if message["type"] == "http.response.body":
                    if message.get("body", b"").startswith(b"event: error\n"):
                        root.outcome = "error"
                    complete = not message.get("more_body", False)
                await send(message)

            await self.app(scope, receive, forward)
            if complete and not status:
                with suppress(Exception):
                    _export_io(root)
            if not complete:
                root.outcome = "cancelled"
