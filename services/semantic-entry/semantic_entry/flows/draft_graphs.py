from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from . import draft_nodes, shared_nodes
from .instrumentation import add_draft
from .runtime import DraftRuntime, DraftState


def _draft_graph(rt: DraftRuntime) -> StateGraph[DraftState]:
    graph = StateGraph(DraftState)
    add_draft(
        graph,
        rt,
        "authenticate",
        shared_nodes.authenticate(action=rt.request["action"]),
    )
    add_draft(graph, rt, "load_context", shared_nodes.load_context())
    add_draft(graph, rt, "metadata", draft_nodes.metadata)
    add_draft(graph, rt, "lookup", draft_nodes.lookup)
    add_draft(graph, rt, "validate", draft_nodes.validate)
    add_draft(graph, rt, "emit", draft_nodes.emit)
    graph.add_edge(START, "authenticate")
    graph.add_edge("authenticate", "load_context")
    graph.add_edge("load_context", "metadata")
    graph.add_edge("metadata", "lookup")
    graph.add_edge("emit", END)
    return graph


def _extraction_graph(rt: DraftRuntime) -> StateGraph[DraftState]:
    graph = _draft_graph(rt)
    add_draft(graph, rt, "quota", shared_nodes.quota())
    add_draft(graph, rt, "extract", draft_nodes.extract)
    graph.add_conditional_edges(
        "lookup",
        lambda s: "emit" if s.get("result") else "quota",
        path_map=["emit", "quota"],
    )
    graph.add_edge("quota", "extract")
    graph.add_edge("extract", "validate")
    return graph


def build_receipt_subgraph(rt: DraftRuntime) -> CompiledStateGraph[DraftState]:
    graph = _extraction_graph(rt)
    add_draft(graph, rt, "persist", draft_nodes.persist)
    graph.add_conditional_edges(
        "validate",
        lambda s: "emit" if s.get("result") else "persist",
        path_map=["emit", "persist"],
    )
    graph.add_edge("persist", "emit")
    return graph.compile()


def build_revise_subgraph(rt: DraftRuntime) -> CompiledStateGraph[DraftState]:
    graph = _extraction_graph(rt)
    graph.add_edge("validate", "emit")
    return graph.compile()


def build_commit_subgraph(rt: DraftRuntime) -> CompiledStateGraph[DraftState]:
    graph = _draft_graph(rt)
    add_draft(graph, rt, "persist", draft_nodes.persist)
    graph.add_conditional_edges(
        "lookup",
        lambda s: "emit" if s.get("result") else "validate",
        path_map=["emit", "validate"],
    )
    graph.add_conditional_edges(
        "validate",
        lambda s: "emit" if s.get("result") else "persist",
        path_map=["emit", "persist"],
    )
    graph.add_edge("persist", "emit")
    return graph.compile()
