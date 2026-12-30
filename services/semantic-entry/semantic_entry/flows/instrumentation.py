from collections.abc import Awaitable, Callable

from langgraph.graph import StateGraph

from ..contracts import JSON
from ..tracing import (
    observe,
    record_node,
)
from .runtime import TextRuntime
from .runtime import TextState as State


def add_async(
    graph: StateGraph[State],
    rt: TextRuntime,
    name: str,
    fn: Callable[[TextRuntime, State], Awaitable[JSON]],
) -> None:
    async def node(state: State) -> JSON:
        with observe(name):
            update = await fn(rt, state)
            record_node(name, update)
            return update

    graph.add_node(name, node)


# Keep synchronous nodes on LangGraph's executor.
def add_sync(
    graph: StateGraph[State],
    rt: TextRuntime,
    name: str,
    fn: Callable[[TextRuntime, State], JSON],
) -> None:
    def node(state: State) -> JSON:
        with observe(name):
            update = fn(rt, state)
            record_node(name, update)
            return update

    graph.add_node(name, node)
