from collections.abc import Awaitable, Callable

from langgraph.graph import StateGraph

from ..contracts import JSON
from ..tracing import (
    observe,
    record_node,
)
from .runtime import DraftRuntime, DraftState, TextRuntime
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


def add_draft(
    graph: StateGraph[DraftState],
    rt: DraftRuntime,
    name: str,
    fn: Callable[[DraftRuntime, DraftState], Awaitable[JSON]],
) -> None:
    async def node(state: DraftState) -> JSON:
        rt.active_node = name
        with observe(name):
            update = await fn(rt, state)
            record_node(name, update)
        if rt.deps.log:
            try:
                rt.deps.log(
                    {
                        "requestId": rt.request["requestId"],
                        "node": name,
                        "status": "ok",
                        "elapsedMs": rt.elapsed(),
                    }
                )
            except Exception:
                pass
        return dict(update)

    graph.add_node(name, node)
