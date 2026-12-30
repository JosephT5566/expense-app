from collections.abc import Mapping

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from .runtime import DraftState, RootState, TextState


def build_main_graph(
    subgraphs: Mapping[
        str, CompiledStateGraph[TextState] | CompiledStateGraph[DraftState]
    ],
) -> CompiledStateGraph[RootState]:
    """Register the selected request flow or all five flows for topology inspection."""
    graph = StateGraph(RootState)
    for name, compiled in subgraphs.items():
        graph.add_node(name, compiled)
        graph.add_edge(name, END)
    graph.add_conditional_edges(
        START, lambda state: state["flow"], path_map=list(subgraphs)
    )
    return graph.compile()
