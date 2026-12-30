from collections.abc import Awaitable, Callable

from langsmith import tracing_context

from .contracts import JSON, parse_request
from .errors import error_details, log_failure
from .flows.runtime import Adapter as Adapter
from .flows.runtime import CommonState as CommonState
from .flows.runtime import Dependencies as Dependencies
from .flows.runtime import DraftState as DraftState
from .flows.runtime import RootState as RootState
from .flows.runtime import TextRuntime, TextState, _has_method
from .flows.runtime import conversation_payload as conversation_payload
from .flows.runtime import input_hash as input_hash
from .flows.runtime import input_hash_v4 as input_hash_v4
from .flows.runtime import input_hash_v4_json as input_hash_v4_json
from .flows.system_one_nodes import finish_shadow
from .flows.text_graph import build_text_graph
from .flows.text_validation import RETRYABLE_ISSUES as RETRYABLE_ISSUES
from .flows.text_validation import editable_draft as editable_draft
from .history_tool import HistoryTool, references_history
from .provider_stream import AnalysisCallback
from .tracing import record_result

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
            final = await build_text_graph(rt).ainvoke({}, config={"callbacks": []})
        finish_shadow(rt, final.get("validation"))
        return final["result"]
    except Exception as error:
        rt.log(rt.active_node, "error", error_details(error))
        raise
    finally:
        finish_shadow(rt)
