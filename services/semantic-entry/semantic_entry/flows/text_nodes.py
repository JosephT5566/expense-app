from functools import partial

from ..clarification import (
    log_truncation,
)
from ..contracts import JSON
from ..errors import SemanticError
from ..scheduled_tool import ScheduledExpenseTool
from ..tracing import (
    capture_categories,
    capture_request,
    correlate,
)
from .runtime import TextRuntime, _has_method, conversation_payload
from .runtime import TextState as State
from .system_one_nodes import finish_shadow


async def authenticate(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "authenticate"
    user = await rt.adapter.authenticate()
    correlate(user, rt.request["requestId"], "analyze", rt.deps.router_mode)
    capture_request(rt.request)
    rt.log("authenticate", "ok")
    return {"user": user}


async def load_context(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "load_context"
    context = await rt.adapter.load_context(state["user"])
    capture_categories(context)
    return {
        "context": {
            **context,
            "referenceDate": rt.request.get("referenceDate", context["today"]),
        }
    }


async def lookup(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "lookup"
    if rt.version3 and _has_method(rt.adapter, "lookup_completed_v3"):
        saved = await rt.adapter.lookup_completed_v3(rt.request["requestId"], rt.digest)
        if saved is not None:
            if "scheduledExpense" in saved:
                return {
                    "result": {
                        "status": "scheduled_created",
                        "requestId": rt.request["requestId"],
                        **saved,
                        "metadata": rt.metadata(),
                    }
                }
            return {
                "result": {
                    "status": "created",
                    "requestId": rt.request["requestId"],
                    **saved,
                    "metadata": rt.metadata(),
                }
            }
        return {}
    saved = await rt.adapter.lookup_completed(rt.request["requestId"], rt.digest)
    return (
        {
            "result": {
                "status": "created",
                "requestId": rt.request["requestId"],
                **saved,
                "metadata": rt.metadata(),
            }
        }
        if saved
        else {}
    )


async def quota(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "quota"
    if state["context"]["referenceDate"] > state["context"]["today"]:
        raise SemanticError(400, "invalid_request")
    if not await rt.adapter.consume_quota():
        raise SemanticError(429, "quota_exceeded")
    return {}


async def analysis(rt: TextRuntime, text: str) -> None:
    rt.streamed_analysis += text
    assert rt.on_analysis is not None
    await rt.on_analysis(text)


async def extract(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "extract"
    text = (
        conversation_payload(rt.request)
        if rt.request.get("history")
        else rt.request["text"]
    )
    if rt.scheduled_tool_offered:
        with_tool = getattr(rt.deps.extract_entry, "with_tool", None)
        assert with_tool is not None

        async def persist_schedule(schedule: JSON) -> JSON:
            return await rt.adapter.persist_scheduled_expense(
                rt.request["requestId"], rt.digest, schedule
            )

        async def notify_persisting() -> None:
            if rt.on_persisting is not None:
                await rt.on_persisting(
                    {"status": "persisting", "requestId": rt.request["requestId"]}
                )

        rt.scheduled_tool = ScheduledExpenseTool(
            state["context"],
            persist_schedule,
            on_persisting=notify_persisting,
            request=rt.request,
        )
        return {
            "extraction": await with_tool(
                text,
                state["context"],
                rt.history_tool,
                scheduled_tool=rt.scheduled_tool,
            )
        }
    if rt.history_tool is not None and _has_method(rt.deps.extract_entry, "with_tool"):
        with_tool = getattr(rt.deps.extract_entry, "with_tool", None)
        assert with_tool is not None
        return {"extraction": await with_tool(text, state["context"], rt.history_tool)}
    if (
        rt.history_tool is None
        and rt.on_analysis is not None
        and rt.deps.stream_entry is not None
    ):
        return {
            "extraction": await rt.deps.stream_entry(
                text, state["context"], partial(analysis, rt)
            )
        }
    return {
        "extraction": await rt.deps.extract_entry(
            text,
            state["context"],
        )
    }


async def persist(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "persist"
    finish_shadow(rt, state.get("validation"))
    if state["validation"]["status"] != "valid":
        raise SemanticError(502, "invalid_graph_state")
    if rt.on_persisting:
        await rt.on_persisting(
            {"status": "persisting", "requestId": rt.request["requestId"]}
        )
    try:
        completed = await rt.adapter.persist_expense(
            rt.request["requestId"], rt.digest, state["validation"]["expense"]
        )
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
    return {
        "result": {
            "status": "created",
            "requestId": rt.request["requestId"],
            **completed,
            "metadata": rt.metadata(state["extraction"]),
        }
    }


def emit(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "emit"
    rt.record_result(state["result"]["status"])
    log_truncation(state["result"], state["context"])
    rt.log(
        "emit_result",
        state["result"]["status"],
        {"retried": True} if rt.retried else None,
    )
    reminder = state.get("extraction", {}).get("reply")
    if (
        rt.version3
        and reminder
        and state["result"]["status"]
        in (
            "created",
            "scheduled_created",
            "drafts",
            "needs_input",
        )
        and not (
            rt.scheduled_tool is not None
            and rt.scheduled_tool.calls > 0
            and state["result"]["status"] == "needs_input"
        )
    ):
        return {"result": {**state["result"], "reply": reminder}}
    return {}
