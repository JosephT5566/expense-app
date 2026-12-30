from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from . import shared_nodes, system_one_nodes, text_nodes, text_validation
from .instrumentation import add_async, add_sync
from .runtime import TextRuntime
from .runtime import TextState as State


def build_text_graph(rt: TextRuntime) -> CompiledStateGraph[State]:
    graph = StateGraph(State)

    add_async(
        graph,
        rt,
        "authenticate",
        shared_nodes.authenticate(
            action="analyze",
            include_router_mode=True,
            log_success=lambda: rt.log("authenticate", "ok"),
        ),
    )
    add_async(graph, rt, "load_context", shared_nodes.load_context())
    add_async(graph, rt, "lookup", text_nodes.lookup)
    add_async(graph, rt, "quota", shared_nodes.quota())
    add_async(graph, rt, "extract", text_nodes.extract)
    add_sync(graph, rt, "validate", text_validation.validate)
    add_async(graph, rt, "retry_validation", text_validation.retry_validation)
    add_async(graph, rt, "persist", text_nodes.persist)
    add_sync(graph, rt, "emit_result", text_nodes.emit)
    for source, target in [
        (START, "authenticate"),
        ("authenticate", "load_context"),
        ("load_context", "lookup"),
        ("extract", "validate"),
        ("validate", "retry_validation"),
        ("persist", "emit_result"),
        ("emit_result", END),
    ]:
        graph.add_edge(source, target)
    if rt.deps.router_mode == "off":
        graph.add_edge("quota", "extract")
    else:
        add_async(graph, rt, "route", system_one_nodes.route)
        graph.add_edge("quota", "route")
        graph.add_conditional_edges(
            "route",
            lambda state: (
                "emit_result"
                if state.get("result")
                else "persist"
                if state.get("validation")
                else "extract"
            ),
            path_map=["emit_result", "persist", "extract"],
        )
    if rt.deps.router_mode == "on":
        add_sync(graph, rt, "resume", system_one_nodes.resume)
        graph.add_conditional_edges(
            "resume",
            lambda state: "persist" if state.get("validation") else "quota",
            path_map=["persist", "quota"],
        )
    graph.add_conditional_edges(
        "lookup",
        lambda state: (
            "emit_result"
            if state.get("result")
            else "resume"
            if rt.deps.router_mode == "on"
            else "quota"
        ),
        path_map=["emit_result", "resume" if rt.deps.router_mode == "on" else "quota"],
    )
    graph.add_conditional_edges(
        "retry_validation",
        lambda state: (
            "persist" if state["validation"]["status"] == "valid" else "emit_result"
        ),
        path_map=["persist", "emit_result"],
    )
    return graph.compile()
