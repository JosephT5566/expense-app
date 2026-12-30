"""V3 draft graph with shared bounded text/image clarification."""

import time
from collections.abc import Awaitable, Callable

from langsmith import tracing_context

from .contracts import JSON, parse_request_v3
from .errors import log_failure
from .flows.draft_graphs import (
    build_commit_subgraph,
    build_receipt_subgraph,
    build_revise_subgraph,
)
from .flows.runtime import Dependencies, DraftRuntime
from .graph import invoke
from .history_tool import HistoryTool, references_history
from .provider_stream import AnalysisCallback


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
        build = build_commit_subgraph
    elif action == "revise":
        build = build_revise_subgraph
    else:
        build = build_receipt_subgraph
    try:
        with tracing_context(enabled=False):
            final = await build(rt).ainvoke({}, config={"callbacks": []})
        return dict(final["result"])
    except Exception as error:
        log_failure(deps.log, rt.active_node, error, identifier, rt.elapsed())
        raise
