import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypedDict

from ..contracts import JSON
from ..drafts import RECEIPT_PROMPT_VERSION
from ..history_tool import HistoryTool
from ..images import ImageMetadata, ImageStore
from ..prompt import PROMPT_VERSION
from ..provider_stream import AnalysisCallback
from ..router import ROUTER_MODEL, ROUTER_PROMPT_VERSION, Mode, RouteResult
from ..scheduled_tool import ScheduledExpenseTool


class Adapter(Protocol):
    async def authenticate(self) -> JSON: ...
    async def load_context(self, user: JSON) -> JSON: ...
    async def lookup_completed(
        self, request_id: str, input_hash: str | None = None
    ) -> JSON | None: ...
    async def lookup_completed_v3(
        self, request_id: str, input_hash: str | None = None
    ) -> JSON | None: ...
    async def persist_expenses(
        self, request_id: str, input_hash: str, expenses: list[JSON]
    ) -> JSON: ...
    async def find_recent_household_splits(self) -> list[JSON]: ...
    async def consume_quota(self) -> bool: ...
    async def persist_expense(
        self, request_id: str, input_hash: str, expense: JSON
    ) -> JSON: ...
    async def persist_scheduled_expense(
        self, request_id: str, input_hash: str, schedule: JSON
    ) -> JSON: ...


@dataclass
class Dependencies:
    create_adapter: Callable[[str], Adapter]
    extract_entry: Callable[[str, JSON], Awaitable[JSON]]
    log: Callable[[JSON], None] | None = None
    allowed_origins: tuple[str, ...] = ()
    http_deadline: float = 30
    stream_entry: Callable[[str, JSON, AnalysisCallback], Awaitable[JSON]] | None = None
    image_store: ImageStore | None = None
    image_deadline: float = 85
    extract_drafts: Callable[[JSON, JSON], Awaitable[JSON]] | None = None
    clock: Callable[[], float] = time.monotonic
    router_mode: Mode = "off"
    resume_key: tuple[bytes, str] | None = None
    route_expense: Callable[[JSON, JSON, bool], Awaitable[RouteResult]] | None = None


class RootState(TypedDict, total=False):
    flow: str
    result: JSON
    validation: JSON


class CommonState(TypedDict, total=False):
    user: JSON
    context: JSON


class TextState(CommonState, total=False):
    extraction: JSON
    validation: JSON
    result: JSON


class DraftState(CommonState, total=False):
    images: list[ImageMetadata]
    digest: str
    extraction: JSON
    originals: dict[str, JSON]
    raw: JSON
    expenses: list[JSON]
    result: JSON


def conversation_payload(request: JSON) -> str:
    return json.dumps(
        {"text": request["text"], "history": request.get("history", [])},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def input_hash(request: JSON | str) -> str:
    # Preserve legacy completed requests and snapshots; history hashes cover every correction.
    if isinstance(request, str):
        content = f"v1\n{request}"
    elif "referenceDate" in request:
        payload = {
            "text": request["text"],
            "history": request.get("history", []),
            "referenceDate": request["referenceDate"],
        }
        content = "v3\n" + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        )
    elif not request.get("history"):
        content = f"v1\n{request['text']}"
    else:
        content = f"v2\n{conversation_payload(request)}"
    return hashlib.sha256(content.encode()).hexdigest()


def input_hash_v4_json(value: object) -> str:
    """Compact JSON with ECMAScript number spelling (notably 1.0 and exponents)."""
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                json.dumps(k, ensure_ascii=False) + ":" + input_hash_v4_json(v)
                for k, v in value.items()
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(input_hash_v4_json(v) for v in value) + "]"
    if isinstance(value, float):
        if not (-float("inf") < value < float("inf")):
            raise ValueError("Invalid hash number")
        if value == 0:
            return "0"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        text = repr(value)
        if "e" in text:
            coefficient, exponent = text.split("e")
            power = int(exponent)
            if -6 <= power < 21:
                from decimal import Decimal

                return format(Decimal(text), "f")
            return (
                coefficient.removesuffix(".0")
                + "e"
                + ("+" if power >= 0 else "-")
                + str(abs(power))
            )
        return text
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def input_hash_v4(request: JSON, images: list[JSON] | None = None) -> str:
    """V3 parsed input plus service-read generations; never wire-supplied generations.

    No graph routing changes: callers must explicitly opt in after reading metadata.
    Draft identity/merge provenance and all editable field metadata participate.
    Service-derived status/issues/updated do not participate.
    """
    from ..contracts import exact_keys, parse_request_v3, string

    parsed = parse_request_v3(request)
    if "images" not in parsed and "drafts" not in parsed:
        if images:
            raise ValueError("Unexpected image metadata")
        return input_hash(parsed)
    resolved = []
    if "images" in parsed:
        if images is None or len(images) != len(parsed["images"]):
            raise ValueError("Missing image metadata")
        for path, image in zip(parsed["images"], images, strict=True):
            exact_keys(image, ["path", "generation"])
            if image["path"] != path:
                raise ValueError("Image path mismatch")
            resolved.append({"path": path, "generation": string(image["generation"])})
    elif images:
        raise ValueError("Unexpected image metadata")
    payload = {
        "action": parsed["action"],
        "text": parsed.get("text", ""),
        "history": parsed.get("history", []),
        "referenceDate": parsed.get("referenceDate"),
        "images": resolved,
        "drafts": parsed.get("drafts", []),
    }
    content = "v4\n" + input_hash_v4_json(payload)
    return hashlib.sha256(content.encode()).hexdigest()


def _has_method(obj: object, name: str) -> bool:
    return hasattr(type(obj), name) or name in getattr(obj, "__dict__", {})


@dataclass
class TextRuntime:
    request: JSON
    adapter: Adapter
    deps: Dependencies
    start: float
    version3: bool
    history_tool: HistoryTool | None
    scheduled_tool_offered: bool
    digest: str
    on_persisting: Callable[[JSON], Awaitable[None]] | None
    on_analysis: AnalysisCallback | None
    on_correction: AnalysisCallback | None
    record_result: Callable[[str], None]
    retried: bool = False
    streamed_analysis: str = ""
    scheduled_tool: ScheduledExpenseTool | None = None
    active_node: str = "authenticate"
    shadow: asyncio.Task[tuple[JSON, JSON]] | None = None
    route_started: float = 0.0

    def elapsed(self) -> int:
        return int((self.deps.clock() - self.start) * 1000)

    def log(self, node: str, status: str, details: JSON | None = None) -> None:
        try:
            if self.deps.log:
                self.deps.log(
                    {
                        "requestId": self.request["requestId"],
                        "node": node,
                        "status": status,
                        "elapsedMs": self.elapsed(),
                        **(details or {}),
                    }
                )
        except Exception:
            pass  # Logging must not change accepted writes.

    def metadata(self, extraction: JSON | None = None) -> JSON:
        e = extraction or {}
        return {
            "model": e.get("model", "replay"),
            "promptVersion": (
                ROUTER_PROMPT_VERSION
                if e.get("model") == ROUTER_MODEL
                else PROMPT_VERSION
            ),
            "inputTokens": e.get("inputTokens"),
            "outputTokens": e.get("outputTokens"),
            "elapsedMs": self.elapsed(),
        }


@dataclass
class DraftRuntime:
    request: JSON
    adapter: Adapter
    deps: Dependencies
    started: float
    history_tool: HistoryTool | None
    on_persisting: Callable[[JSON], Awaitable[None]] | None
    active_node: str = "initialize"

    def elapsed(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def metadata(self, extraction: JSON | None = None) -> JSON | None:
        if self.request["action"] == "commit":
            return None
        e = extraction or {}
        return {
            "model": e.get("model", "replay"),
            "promptVersion": RECEIPT_PROMPT_VERSION,
            "inputTokens": e.get("inputTokens"),
            "outputTokens": e.get("outputTokens"),
            "elapsedMs": self.elapsed(),
        }
