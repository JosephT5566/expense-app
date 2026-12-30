from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

from ..contracts import JSON
from ..errors import SemanticError
from ..history_tool import HistoryTool, references_history
from ..tracing import capture_categories, capture_request, correlate
from .runtime import Adapter, CommonState, DraftRuntime, TextRuntime

Runtime = TextRuntime | DraftRuntime
CommonNode = Callable[[Runtime, CommonState], Awaitable[JSON]]


def authenticate(
    *,
    action: str,
    include_router_mode: bool = False,
    log_success: Callable[[], None] | None = None,
) -> CommonNode:
    async def node(rt: Runtime, state: CommonState) -> JSON:
        rt.active_node = "authenticate"
        user = await rt.adapter.authenticate()
        if include_router_mode:
            correlate(user, rt.request["requestId"], action, rt.deps.router_mode)
        else:
            correlate(user, rt.request["requestId"], action)
        capture_request(rt.request)
        if log_success:
            log_success()
        return {"user": user}

    return node


def load_context() -> CommonNode:
    async def node(rt: Runtime, state: CommonState) -> JSON:
        rt.active_node = "load_context"
        context = await rt.adapter.load_context(state["user"])
        capture_categories(context)
        return {
            "context": {
                **context,
                "referenceDate": rt.request.get("referenceDate", context["today"]),
            }
        }

    return node


def quota() -> CommonNode:
    async def node(rt: Runtime, state: CommonState) -> JSON:
        rt.active_node = "quota"
        if state["context"]["referenceDate"] > state["context"]["today"]:
            raise SemanticError(400, "invalid_request")
        if not await rt.adapter.consume_quota():
            raise SemanticError(429, "quota_exceeded")
        return {}

    return node


def build_history_tool(adapter: Adapter, request: JSON) -> HistoryTool | None:
    if request.get("action") == "commit" or not references_history(request):
        return None
    return HistoryTool(adapter.find_recent_household_splits)


@contextmanager
def persist_uncertain() -> Iterator[None]:
    try:
        yield
    except SemanticError as e:
        if not e.uncertain:
            raise
        raise SemanticError(
            504, "persist_uncertain", True, diagnostics=e.diagnostics
        ) from None
    except Exception as e:
        raise SemanticError(
            504,
            "persist_uncertain",
            True,
            diagnostics={"exceptionType": type(e).__name__},
        ) from None
