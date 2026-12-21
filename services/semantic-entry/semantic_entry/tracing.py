"""Opt-in, metadata-only tracing. Never give the SDK request objects or exceptions."""

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send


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


@dataclass
class Observation:
    span: Any = None
    outcome: str = "ok"
    usage: dict[str, int] | None = None

    def tokens(self, data: object) -> None:
        if not isinstance(data, dict):
            return
        counts = {}
        for key, field in (
            ("input", "promptTokenCount"),
            ("output", "candidatesTokenCount"),
            ("reasoning", "thoughtsTokenCount"),
        ):
            value = data.get(field)
            if type(value) is int and 0 <= value < 2**53:
                counts[key] = value
        if counts:
            self.usage = counts


_current = ContextVar[Observation | None]("semantic_observation", default=None)


@contextmanager
def observe(
    name: str, *, model: str | None = None, kind: str = "span", client: Any = None
) -> Iterator[Observation]:
    parent = _current.get()
    source = client if client is not None else parent.span if parent else None
    item = Observation()
    if source is not None:
        with suppress(Exception):
            item.span = source.start_observation(
                name=name, as_type="generation" if model else kind, model=model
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
        if item.span is not None:
            with suppress(Exception):
                item.span.update(
                    level="DEFAULT" if item.outcome == "ok" else "ERROR",
                    status_message=item.outcome,
                    **({"usage_details": item.usage} if item.usage else {}),
                )
            with suppress(Exception):
                item.span.end()


class TraceRequests:
    """Wrap ASGI response delivery so a streaming response keeps its parent alive."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != "/semantic-entry"
        ):
            return await self.app(scope, receive, send)
        client = getattr(scope["app"].state, "tracing", None)
        if client is None:
            return await self.app(scope, receive, send)
        with observe("semantic-entry", client=client) as root:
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
            if not complete:
                root.outcome = "cancelled"
