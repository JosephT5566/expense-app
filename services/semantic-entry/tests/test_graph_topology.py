"""Refresh reviewed topology changes with UPDATE_GRAPH_SNAPSHOTS=1."""

import ast
import os
import time
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_graph_unified import configure, payload
from test_tool_loop import TEXT

from semantic_entry import flows
from semantic_entry.errors import SemanticError
from semantic_entry.flows import shared_nodes
from semantic_entry.flows.draft_graphs import (
    build_commit_subgraph,
    build_receipt_subgraph,
    build_revise_subgraph,
)
from semantic_entry.flows.main_graph import build_main_graph
from semantic_entry.flows.runtime import DraftRuntime, TextRuntime
from semantic_entry.flows.text_graph import build_text_graph
from semantic_entry.graph import input_hash

BUILDERS = {
    "legacy_text_flow": ("legacy", build_text_graph),
    "v3_text_flow": ("text", build_text_graph),
    "receipt_flow": ("receipt", build_receipt_subgraph),
    "revise_flow": ("revise", build_revise_subgraph),
    "commit_flow": ("commit", build_commit_subgraph),
}


def runtime(path, mode="off"):
    deps, adapter = configure(path, mode)
    request = payload(path)
    if path in ("legacy", "text"):
        return TextRuntime(
            request=request,
            adapter=adapter,
            deps=deps,
            start=deps.clock(),
            version3=path == "text",
            scheduled_tool_offered=path == "text",
            digest=input_hash(request),
            history_tool=None,
            on_persisting=None,
            on_analysis=None,
            on_correction=None,
        )
    return DraftRuntime(request, adapter, deps, time.monotonic(), None, None)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_graph_topology(mode):
    compiled = build_main_graph(
        {name: build(runtime(path, mode)) for name, (path, build) in BUILDERS.items()}
    )
    actual = compiled.get_graph(xray=True).draw_mermaid().encode()
    snapshot = Path(__file__).parent / "snapshots" / f"graph_topology_{mode}.mmd"
    if os.environ.get("UPDATE_GRAPH_SNAPSHOTS") == "1":
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_bytes(actual)
    assert snapshot.is_file(), f"Missing topology snapshot: {snapshot}"
    assert actual == snapshot.read_bytes(), f"Topology changed: {snapshot}"


def test_flows_do_not_import_graph():
    root = Path(flows.__file__).parent
    for path in root.rglob("*.py"):
        package = ".".join((flows.__name__, *path.parent.relative_to(root).parts))
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            else:
                continue
            assert "semantic_entry.graph" not in names, f"{path}:{node.lineno}"


@pytest.mark.parametrize("path,build", BUILDERS.values())
async def test_direct_subgraph(path, build):
    rt = runtime(path)
    state = await build(rt).ainvoke({})
    assert state["result"]["status"] == ("drafts" if path == "revise" else "created")
    rt.adapter.authenticate.assert_awaited_once_with()


@pytest.mark.parametrize("path", ["legacy", "commit"])
async def test_persisting_callback_error_is_not_a_write_failure(path):
    rt = runtime(path)
    error = RuntimeError("callback failed")
    rt.on_persisting = AsyncMock(side_effect=error)
    build = build_text_graph if path == "legacy" else build_commit_subgraph
    with pytest.raises(RuntimeError) as caught:
        await build(rt).ainvoke({})
    assert caught.value is error
    rt.adapter.persist_expense.assert_not_awaited()
    rt.adapter.persist_expenses.assert_not_awaited()


@pytest.mark.parametrize("include_mode", [False, True])
@pytest.mark.parametrize("log_success", [False, True])
async def test_authenticate(monkeypatch, include_mode, log_success):
    rt = runtime("receipt", "shadow")
    correlate = Mock()
    success = Mock()
    capture = Mock()
    monkeypatch.setattr(shared_nodes, "capture_request", capture)
    monkeypatch.setattr(shared_nodes, "correlate", correlate)
    node = shared_nodes.authenticate(
        action="analyze",
        include_router_mode=include_mode,
        log_success=success if log_success else None,
    )
    user = rt.adapter.authenticate.return_value
    assert await node(rt, {}) == {"user": user}
    assert rt.active_node == "authenticate"
    extra = ("shadow",) if include_mode else ()
    correlate.assert_called_once_with(user, rt.request["requestId"], "analyze", *extra)
    capture.assert_called_once_with(rt.request)
    if log_success:
        success.assert_called_once_with()
    else:
        success.assert_not_called()


@pytest.mark.parametrize("reference", [None, "2020-01-01"])
async def test_load_context(reference):
    rt = runtime("receipt")
    if reference:
        rt.request["referenceDate"] = reference
    user = rt.adapter.authenticate.return_value
    context = rt.adapter.load_context.return_value.copy()
    state = await shared_nodes.load_context()(rt, {"user": user})
    rt.adapter.load_context.assert_awaited_once_with(user)
    assert state["context"] == {
        **context,
        "referenceDate": reference or context["today"],
    }
    assert rt.adapter.load_context.return_value == context


@pytest.mark.parametrize(
    "future,allowed,error",
    [
        (False, True, None),
        (False, False, (429, "quota_exceeded")),
        (True, True, (400, "invalid_request")),
    ],
)
async def test_quota(future, allowed, error):
    rt = runtime("receipt")
    rt.adapter.consume_quota.return_value = allowed
    today = "2026-01-01"
    state = {
        "context": {"today": today, "referenceDate": "2026-01-02" if future else today}
    }
    node = shared_nodes.quota()
    if error:
        with pytest.raises(SemanticError) as caught:
            await node(rt, state)
        assert (caught.value.status, caught.value.code) == error
    else:
        assert await node(rt, state) == {}
    assert rt.adapter.consume_quota.await_count == int(not future)


async def test_history_tool():
    adapter = runtime("legacy").adapter
    adapter.find_recent_household_splits = AsyncMock(return_value=[])
    assert shared_nodes.build_history_tool(adapter, {"text": "午餐"}) is None
    assert (
        shared_nodes.build_history_tool(adapter, {"action": "commit", "text": TEXT})
        is None
    )
    tool = shared_nodes.build_history_tool(adapter, {"text": TEXT})
    await tool.execute()
    adapter.find_recent_household_splits.assert_awaited_once_with()


@pytest.mark.parametrize(
    "error,diagnostics",
    [
        (
            SemanticError(503, "database_error", True, diagnostics={"attempt": 1}),
            {"attempt": 1},
        ),
        (TimeoutError("private"), {"exceptionType": "TimeoutError"}),
    ],
)
def test_persist_uncertain(error, diagnostics):
    with pytest.raises(SemanticError) as caught, shared_nodes.persist_uncertain():
        raise error
    failure = caught.value
    assert (failure.status, failure.code, failure.uncertain) == (
        504,
        "persist_uncertain",
        True,
    )
    assert failure.diagnostics == diagnostics


def test_definite_persistence_error_is_preserved():
    error = SemanticError(409, "conflict")
    with pytest.raises(SemanticError) as caught, shared_nodes.persist_uncertain():
        raise error
    assert caught.value is error
