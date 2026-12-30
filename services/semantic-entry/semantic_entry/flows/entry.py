import time
from collections.abc import Awaitable, Callable

from langsmith import tracing_context

from ..contracts import JSON, parse_request, parse_request_v3
from ..errors import error_details, log_failure
from ..history_tool import HistoryTool, references_history
from ..provider_stream import AnalysisCallback
from ..tracing import record_result
from .draft_graphs import (
    build_commit_subgraph,
    build_receipt_subgraph,
    build_revise_subgraph,
)
from .main_graph import build_main_graph
from .runtime import Adapter as Adapter
from .runtime import CommonState as CommonState
from .runtime import Dependencies as Dependencies
from .runtime import DraftRuntime, TextRuntime, _has_method
from .runtime import DraftState as DraftState
from .runtime import RootState as RootState
from .runtime import TextState as TextState
from .runtime import conversation_payload as conversation_payload
from .runtime import input_hash as input_hash
from .runtime import input_hash_v4 as input_hash_v4
from .runtime import input_hash_v4_json as input_hash_v4_json
from .system_one_nodes import finish_shadow
from .text_graph import build_text_graph
from .text_validation import RETRYABLE_ISSUES as RETRYABLE_ISSUES
from .text_validation import editable_draft as editable_draft

State = TextState


async def invoke(
    request: JSON,
    token: str,
    deps: Dependencies,
    on_persisting: Callable[[JSON], Awaitable[None]] | None = None,
    on_analysis: AnalysisCallback | None = None,
    on_correction: AnalysisCallback | None = None,
    *,
    version3: bool = False,
) -> JSON:
    request = parse_request(request)
    start = deps.clock()
    try:
        adapter = deps.create_adapter(token)
    except Exception as error:
        log_failure(
            deps.log,
            "initialize",
            error,
            request["requestId"],
            int((deps.clock() - start) * 1000),
        )
        raise
    history_tool = (
        HistoryTool(adapter.find_recent_household_splits)
        if references_history(request)
        else None
    )
    rt = TextRuntime(
        request=request,
        adapter=adapter,
        deps=deps,
        start=start,
        version3=version3,
        history_tool=history_tool,
        scheduled_tool_offered=version3
        and _has_method(deps.extract_entry, "with_tool"),
        digest=input_hash(request),
        on_persisting=on_persisting,
        on_analysis=on_analysis,
        on_correction=on_correction,
        record_result=record_result,
    )
    # No checkpointer, persistent state or externally enabled payload tracing.
    try:
        with tracing_context(enabled=False):
            flow = "v3_text_flow" if version3 else "legacy_text_flow"
            graph = build_main_graph({flow: build_text_graph(rt)})
            final = await graph.ainvoke({"flow": flow}, config={"callbacks": []})
        finish_shadow(rt, final.get("validation"))
        return final["result"]
    except Exception as error:
        rt.log(rt.active_node, "error", error_details(error))
        raise
    finally:
        finish_shadow(rt)


async def invoke_v3(
    request: JSON,
    token: str,
    deps: Dependencies,
    on_persisting: Callable[[JSON], Awaitable[None]] | None = None,
    on_analysis: AnalysisCallback | None = None,
    on_correction: AnalysisCallback | None = None,
) -> JSON:
    request = parse_request_v3(request)
    if request["action"] == "analyze" and "images" not in request:
        result = await invoke(
            {
                k: v
                for k, v in request.items()
                if k not in ("action", "conversationStartedAt")
            },
            token,
            deps,
            on_persisting,
            on_analysis,
            on_correction,
            version3=True,
        )
        if result["status"] == "created" and "expense" in result:
            result = {k: v for k, v in result.items() if k != "expense"} | {
                "expenses": [result["expense"]]
            }
        return result

    started = time.monotonic()
    action = request["action"]
    identifier = request["requestId"]
    try:
        adapter = deps.create_adapter(token)
    except Exception as error:
        log_failure(
            deps.log,
            "initialize",
            error,
            identifier,
            int((time.monotonic() - started) * 1000),
        )
        raise

    history_tool = (
        HistoryTool(adapter.find_recent_household_splits)
        if action != "commit" and references_history(request)
        else None
    )

    rt = DraftRuntime(request, adapter, deps, started, history_tool, on_persisting)
    if action == "commit":
        flow = "commit_flow"
        build = build_commit_subgraph
    elif action == "revise":
        flow = "revise_flow"
        build = build_revise_subgraph
    else:
        flow = "receipt_flow"
        build = build_receipt_subgraph
    try:
        with tracing_context(enabled=False):
            graph = build_main_graph({flow: build(rt)})
            final = await graph.ainvoke({"flow": flow}, config={"callbacks": []})
        return dict(final["result"])
    except Exception as error:
        log_failure(deps.log, rt.active_node, error, identifier, rt.elapsed())
        raise
