"""Issue 119 regression boundaries at the HTTP and graph entrypoints."""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import RAW, REQUEST, REQUEST_ID, ROW
from fakes_v3 import IMAGE_REQUEST, PATH, client_draft, make_setup, raw_draft
from test_multi_text import ANALYZE, ITEMS
from test_resume import ask
from test_resume import routed as routed
from test_same_split import A, B, raw, row
from test_scheduled_tool import SCHED_ROW, VALID_ONE_TIME_ARGS
from test_tool_loop import TEXT, receipt_raw
from test_tracing import capture as capture
from test_tracing import tag, tree

from semantic_entry import graph
from semantic_entry.errors import SemanticError
from semantic_entry.flows import entry
from semantic_entry.graph import input_hash, input_hash_v4, invoke, invoke_v3
from semantic_entry.server import create_app
from semantic_entry.tracing import observe, trace_id

type Payload = dict[str, Any]
DRAFTS = ("receipt", "revise", "commit")
TOOLS = ("text", "scheduled", "multi")
TEXT_VERSION = "semantic-entry-v17-scheduled-clarification"
IMAGE_VERSION = "semantic-receipt-v5-guidance"
CANARY = "private-failure-detail"


def payload(path: str) -> Payload:
    if path == "legacy":
        return dict(REQUEST)
    if path == "receipt":
        return dict(IMAGE_REQUEST)
    if path in ("commit", "revise"):
        body: Payload = {
            "requestId": REQUEST_ID,
            "action": path,
            "drafts": [client_draft()],
        }
        if path == "revise":
            body["text"] = "改成午餐"
        return body
    if path == "multi":
        return dict(ANALYZE)
    return {
        **REQUEST,
        "action": "analyze",
        "text": "明天訂金 3000" if path == "scheduled" else REQUEST["text"],
    }


async def post(
    deps: Any, path: str, client: Any = None, stream: bool = False
) -> httpx.Response:
    app = create_app(deps)
    app.state.tracing = client
    media = "text/event-stream" if stream else "application/json"
    version = 2 if path == "legacy" else 3
    headers = {
        "X-Semantic-Conversation": REQUEST_ID,
        "Authorization": "Bearer synthetic",
        "Accept": f"{media}; semantic-version={version}",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as http:
        return await http.post("/semantic-entry", json=payload(path), headers=headers)


def configure(path: str, mode: str) -> tuple[Any, Any]:
    deps, adapter, _ = make_setup()
    deps.router_mode = mode
    deps.route_expense = AsyncMock(return_value=("ineligible", None, {}))
    adapter.persist_scheduled_expense = AsyncMock(
        return_value={"scheduledExpense": SCHED_ROW, "replayed": False}
    )
    output = deps.extract_entry.return_value
    if path == "multi":
        output["raw"] = ITEMS

    async def stream(text: str, context: Payload, analysis: Any) -> Payload:
        await analysis("辨識支出")
        return output

    async def with_tool(
        text: str, context: Payload, history: Any, *, scheduled_tool: Any
    ) -> Payload:
        assert history is None
        if path == "scheduled":
            await scheduled_tool.execute(**VALID_ONE_TIME_ARGS)
        return output

    deps.stream_entry = AsyncMock(side_effect=stream)
    if path in TOOLS:
        deps.extract_entry.with_tool = AsyncMock(side_effect=with_tool)
    return deps, adapter


def nodes(path: str, mode: str) -> list[str]:
    if path in DRAFTS:
        return {
            "receipt": "authenticate load_context metadata lookup quota extract validate persist emit",
            "revise": "authenticate load_context metadata lookup quota extract validate emit",
            "commit": "authenticate load_context metadata lookup validate persist emit",
        }[path].split()
    steps = "authenticate load_context lookup".split()
    if mode == "on":
        steps.append("resume")
    steps.append("quota")
    if mode != "off":
        steps.append("route")
    steps.extend(["extract", "validate", "retry_validation"])
    if path not in ("multi", "scheduled"):
        steps.append("persist")
    return [*steps, "emit_result"]


def check_trace(
    spans: list[Any], path: str, mode: str, status: str, routed_call: bool
) -> None:
    expected = nodes(path, mode)
    children = {}
    if routed_call:
        children["system-one-routing"] = "route"
    if path == "scheduled":
        children["create-scheduled-expense"] = "extract"
    for child, parent in children.items():
        expected.insert(expected.index(parent) + 1, child)
    assert [s.name for s in spans] == ["semantic-entry", *expected]
    root = tree(
        [s for s in spans if s.name not in children], " ".join(nodes(path, mode))
    )
    by_name = {s.name: s for s in spans}
    for child, parent in children.items():
        assert by_name[child].parent.span_id == by_name[parent].context.span_id
        assert by_name[child].context.trace_id == root.context.trace_id
    assert tag(root, "result") == status
    assert tag(root, "requestKey")
    assert f"{root.context.trace_id:032x}" == trace_id(
        "private-canary-key", "a", REQUEST_ID
    )
    assert tag(root, "action") == (path if path in ("commit", "revise") else "analyze")
    assert all(
        s.attributes["session.id"] == root.attributes["session.id"] for s in spans
    )
    if path in DRAFTS:
        assert "langfuse.observation.metadata.mode" not in root.attributes
    else:
        assert tag(root, "mode") == mode
    if path in DRAFTS or mode == "off":
        assert "langfuse.observation.metadata.branch" not in root.attributes
    else:
        assert tag(root, "branch") == ("shadow" if mode == "shadow" else "fallback")


@pytest.mark.parametrize("path", ["legacy", *TOOLS, *DRAFTS])
@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_entrypoints(capture: Any, path: str, mode: str, stream: bool) -> None:
    client, collect = capture
    deps, adapter = configure(path, mode)
    response = await post(deps, path, client, stream)
    assert response.status_code == 200
    writes = path not in ("multi", "revise")
    if stream:
        events = [
            line[7:]
            for line in response.text.splitlines()
            if line.startswith("event: ")
        ]
        expected = ["analysis_delta"] if path == "legacy" else []
        if writes:
            expected.append("persisting")
        assert events == [*expected, "result"]
        result = json.loads(
            [
                line[6:]
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ][-1]
        )
    else:
        result = response.json()
    status = (
        "scheduled_created"
        if path == "scheduled"
        else "created"
        if writes
        else "drafts"
    )
    assert result["status"] == status and result["requestId"] == REQUEST_ID
    if path == "commit":
        assert result["metadata"] is None
    else:
        assert result["metadata"]["promptVersion"] == (
            IMAGE_VERSION if path in DRAFTS else TEXT_VERSION
        )
    if writes:
        assert result["replayed"] is False
    if path == "legacy":
        assert result["expense"] == ROW and "expenses" not in result
    elif path == "scheduled":
        assert result["scheduledExpense"] == SCHED_ROW
    elif path == "multi":
        assert result["reason"] == "multiple"
        assert [d["amount"]["value"] for d in result["drafts"]] == [60, 120]
    elif path == "revise":
        assert (
            len(result["drafts"]) == 1
            and result["drafts"][0]["note"]["value"] == "午餐"
        )
    else:
        assert result["expenses"] == [ROW] and "expense" not in result
    assert adapter.consume_quota.await_count == int(path != "commit")
    assert adapter.persist_expense.await_count == int(
        path in ("legacy", "text", "receipt")
    )
    assert adapter.persist_expenses.await_count == int(path == "commit")
    assert adapter.persist_scheduled_expense.await_count == int(path == "scheduled")
    assert deps.extract_entry.await_count == int(path == "legacy" and not stream)
    assert deps.stream_entry.await_count == int(path == "legacy" and stream)
    assert deps.extract_drafts.await_count == int(path in ("receipt", "revise"))
    if path in TOOLS:
        deps.extract_entry.with_tool.assert_awaited_once()
    routed_call = path not in DRAFTS and (
        mode == "shadow" or (mode == "on" and path == "legacy")
    )
    assert deps.route_expense.await_count == int(routed_call)
    check_trace(collect(), path, mode, status, routed_call)
    if path in DRAFTS:
        logs = [
            c.args[0] for c in deps.log.call_args_list if c.args[0]["status"] == "ok"
        ]
        assert [log["node"] for log in logs] == nodes(path, mode)
        for log in logs:
            assert log["requestId"] == REQUEST_ID and isinstance(log["elapsedMs"], int)
            assert set(log) == {"node", "status", "elapsedMs", "requestId"}


def check_error(deps: Any, node: str, code: str) -> None:
    logs = [c.args[0] for c in deps.log.call_args_list]
    errors = [event for event in logs if event["status"] == "error"]
    assert len(errors) == 1
    event = errors[0]
    assert event["requestId"] == REQUEST_ID and event["node"] == node
    assert event["severity"] == "ERROR" and event["errorCode"] == code
    assert isinstance(event["elapsedMs"], int) and event["errorMessage"]
    for private in (CANARY, PATH, REQUEST["text"], ROW["note"], A):
        assert private not in str(logs)


@pytest.mark.parametrize("path", ["legacy", "text", "scheduled", "receipt", "commit"])
@pytest.mark.parametrize("transport", [True, False])
async def test_uncertain_write(path: str, transport: bool) -> None:
    deps, adapter = configure(path, "off")
    write = {
        "commit": adapter.persist_expenses,
        "scheduled": adapter.persist_scheduled_expense,
    }.get(path, adapter.persist_expense)
    write.side_effect = (
        RuntimeError(CANARY)
        if transport
        else SemanticError(502, "database_error", True)
    )
    response = await post(deps, path)
    assert response.status_code == 504
    assert response.json()["error"] == {"code": "persist_uncertain", "uncertain": True}
    write.assert_awaited_once()
    check_error(
        deps, "extract" if path == "scheduled" else "persist", "persist_uncertain"
    )


@pytest.mark.parametrize(
    ("path", "node"),
    [
        ("receipt", "metadata"),
        ("receipt", "extract"),
        ("revise", "extract"),
        ("legacy", "retry"),
        ("legacy", "emit"),
    ],
)
async def test_failure_logs(
    path: str, node: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps, adapter, store = make_setup()
    failure = RuntimeError(CANARY)
    if node == "metadata":
        store.metadata = AsyncMock(side_effect=failure)
    elif node == "extract":
        deps.extract_drafts.side_effect = failure
    elif node == "retry":
        deps.extract_entry.side_effect = [{"raw": {}, "model": "synthetic"}, failure]
    else:

        def fail(status: str) -> None:
            raise failure

        monkeypatch.setattr("semantic_entry.flows.text_nodes.record_result", fail)
    response = await post(deps, path)
    assert response.status_code == 502 and CANARY not in response.text
    check_error(deps, node, "service_error")
    assert adapter.persist_expense.await_count == int(node == "emit")


@pytest.mark.parametrize("path", ["legacy", "text", *DRAFTS])
async def test_auth_failure(capture: Any, path: str) -> None:
    client, collect = capture
    deps, adapter = configure(path, "on")
    adapter.authenticate.side_effect = SemanticError(401, "unauthorized")
    response = await post(deps, path, client)
    assert (
        response.status_code == 401
        and response.json()["error"]["code"] == "unauthorized"
    )
    adapter.load_context.assert_not_awaited()
    adapter.consume_quota.assert_not_awaited()
    assert not deps.image_store.calls
    root, auth = collect()
    assert auth.name == "authenticate" and auth.parent.span_id == root.context.span_id
    assert auth.attributes["langfuse.observation.status_message"] == "error"
    assert (
        root.name == "semantic-entry"
        and root.attributes["langfuse.observation.status_message"] == "error"
    )
    assert "session.id" not in root.attributes
    assert "langfuse.observation.metadata.requestKey" not in root.attributes


# Golden digests from the original graphs. A re-computed expected value would
# silently accept a change that invalidates already completed requests.
TEXT_HASH = "a485515d276dc3bb66403bef1950057ada09df1df2ae2e9b02e4c0ef4688fd78"
IMAGE_HASH = "1651d71d10a79d768a61eb5209a31233d69a9a6ff0dd2a0e8ec5ad21a06142ea"
COMMIT_HASH = "369f94b3c8091ccefcb86abda8ce5e7c5ba2c18b35a4d4617eda234c7d3c7528"


@pytest.mark.parametrize("path", ["legacy", "text", "scheduled", "receipt", "commit"])
async def test_completed_request(capture: Any, path: str) -> None:
    client, collect = capture
    deps, adapter = configure(path, "on")
    body = payload(path)
    if path == "receipt":
        digest = IMAGE_HASH
        assert input_hash_v4(body, [{"path": PATH, "generation": "17"}]) == digest
    elif path == "commit":
        digest = COMMIT_HASH
        assert input_hash_v4(body) == digest
    else:
        digest = (
            "ff519cdce926824d22396f969a454f4a21db488e2ccb378b73890d105c6ddbc4"
            if path == "scheduled"
            else TEXT_HASH
        )
        assert input_hash(body) == digest
    lookup = (
        adapter.lookup_completed if path == "legacy" else adapter.lookup_completed_v3
    )
    saved = {"expense": ROW} if path == "legacy" else {"expenses": [ROW]}
    if path == "scheduled":
        saved = {"scheduledExpense": SCHED_ROW}
    lookup.return_value = {**saved, "replayed": True}
    response = await post(deps, path, client)
    lookup.assert_awaited_once_with(REQUEST_ID, digest)
    assert response.status_code == 200
    result = response.json()
    assert result["replayed"] is True and result["status"] == (
        "scheduled_created" if path == "scheduled" else "created"
    )
    assert all(result[key] == value for key, value in saved.items())
    for call in (
        adapter.consume_quota,
        deps.route_expense,
        deps.extract_entry,
        deps.extract_drafts,
        adapter.persist_expense,
        adapter.persist_expenses,
        adapter.persist_scheduled_expense,
    ):
        call.assert_not_awaited()
    if path in TOOLS:
        deps.extract_entry.with_tool.assert_not_awaited()
    expected = (
        "authenticate load_context metadata lookup emit"
        if path in DRAFTS
        else "authenticate load_context lookup emit_result"
    )
    assert tag(tree(collect(), expected), "branch") == "replay"


@pytest.mark.parametrize("valid", [True, False])
async def test_clarification(capture: Any, routed: Any, valid: bool) -> None:
    client, collect = capture
    deps, adapter = routed
    with observe("semantic-entry", client=client):
        question, request = await ask(deps)
    first = collect()
    assert tag(first[0], "branch") == "question"
    assert (
        [s.name for s in first[1:]]
        == "authenticate load_context lookup resume quota route system-one-routing emit_result".split()
    )
    assert first[-2].parent.span_id == first[-3].context.span_id
    if not valid:
        request["resumeToken"] += "x"
    with observe("semantic-entry", client=client):
        result = await invoke_v3(request, "auth", deps)
    spans = collect()
    assert result["status"] == "created"
    assert (
        adapter.consume_quota.await_count
        == deps.route_expense.await_count
        == (1 if valid else 2)
    )
    assert deps.extract_entry.await_count == int(not valid)
    adapter.persist_expense.assert_awaited_once()
    if valid:
        tree(spans, "authenticate load_context lookup resume persist emit_result")
        assert (
            adapter.persist_expense.await_args.args[2]["category_id"]
            == question["options"][5]["id"]
        )
    assert tag(spans[0], "branch") == ("resume" if valid else "fallback")
    assert result["metadata"]["promptVersion"] == (
        "system-one-router-v1" if valid else TEXT_VERSION
    )
    assert question["resumeToken"] not in str(deps.log.call_args_list) + str(
        deps.extract_entry.await_args
    )


async def test_fast_path(capture: Any) -> None:
    client, collect = capture
    deps, adapter = configure("legacy", "on")
    deps.route_expense.return_value = (
        "matched",
        {"raw": RAW, "model": "workers-ai:clairic+clef"},
        {},
    )
    result = (await post(deps, "legacy", client)).json()
    assert result["metadata"]["promptVersion"] == "system-one-router-v1"
    assert tag(collect()[0], "branch") == "fast"
    deps.extract_entry.assert_not_awaited()
    adapter.persist_expense.assert_awaited_once()


async def test_history_split() -> None:
    deps, adapter, _ = make_setup()
    adapter.find_recent_household_splits = AsyncMock(return_value=[row()])

    async def extract(text: str, context: Payload, history: Any) -> Payload:
        await history.execute()
        return {"raw": raw(101), "model": "synthetic"}

    deps.extract_entry.with_tool = AsyncMock(side_effect=extract)
    result = await invoke({**REQUEST, "text": TEXT}, "auth", deps)
    assert result["status"] == "created"
    adapter.find_recent_household_splits.assert_awaited_once_with()
    adapter.consume_quota.assert_awaited_once()
    assert adapter.persist_expense.await_args.args[2]["shares_json"] == {A: 51, B: 50}


@pytest.mark.parametrize("outcome", ["success", "exception", "cancel"])
async def test_shadow_cleanup(outcome: str) -> None:
    deps, adapter = configure("legacy", "shadow")
    started = asyncio.Event()
    stopped = asyncio.Event()
    extracting = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    async def route(*args: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.append(task)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def extract(*args: Any) -> Payload:
        await started.wait()
        extracting.set()
        if outcome == "cancel":
            await asyncio.Event().wait()
        if outcome == "exception":
            raise RuntimeError(CANARY)
        return {"raw": RAW, "model": "synthetic"}

    deps.route_expense = route
    deps.extract_entry = extract
    async with asyncio.timeout(3):
        request = asyncio.create_task(invoke(REQUEST, "auth", deps))
        if outcome == "cancel":
            await extracting.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        elif outcome == "exception":
            with pytest.raises(RuntimeError, match=CANARY):
                await request
        else:
            assert (await request)["status"] == "created"
        await stopped.wait()
    assert len(tasks) == 1 and tasks[0].cancelled()
    assert adapter.persist_expense.await_count == int(outcome == "success")


async def test_graph_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    assert graph.__name__ == "semantic_entry.graph"
    patched = AsyncMock()
    monkeypatch.setattr(graph, "invoke", patched)
    deps, _, _ = make_setup()
    result = await graph.invoke_v3(payload("text"), "auth", deps)
    assert result["expenses"] == [ROW]
    patched.assert_not_called()


async def test_shadow_multiple_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    deps, adapter, _ = make_setup()
    deps.router_mode = "shadow"
    completed = asyncio.Event()
    finish = Mock(wraps=entry.finish_shadow)
    monkeypatch.setattr(entry, "finish_shadow", finish)

    async def route(*args: Any) -> tuple[str, Payload, Payload]:
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: completed.set())
        return "matched", {"raw": RAW, "model": "workers-ai:clairic+clef"}, {}

    async def extract(*args: Any) -> Payload:
        await completed.wait()
        return {"raw": ITEMS, "model": "synthetic"}

    deps.route_expense = route
    deps.extract_entry = extract
    async with asyncio.timeout(3):
        result = await invoke_v3(ANALYZE, "auth", deps)
    assert result["status"] == "drafts" and result["reason"] == "multiple"
    adapter.persist_expense.assert_not_awaited()
    adapter.persist_expenses.assert_not_awaited()
    assert finish.call_args_list[0].args[1] == {"status": "drafts"}
    [log] = [c.args[0] for c in deps.log.call_args_list if c.args[0]["node"] == "route"]
    assert log["mode"] == "shadow" and log["reason"] == "matched"
    assert log["matches"] == dict.fromkeys(
        "note amount currency ts payer_email scope shares_json category_id".split(),
        False,
    )


async def test_concurrent_requests_share_dependencies_only() -> None:
    deps, first, _ = make_setup()
    _, second, _ = make_setup()
    other = {"requestId": "77777777-7777-4777-8777-777777777777", "text": "晚餐120"}
    second.persist_expense.return_value["expense"].update(note="晚餐", amount=120)
    second.load_context.return_value["today"] = "2026-03-02"
    adapters = {"first": first, "second": second}
    bodies: dict[str, Payload] = {
        "first": REQUEST,
        "second": {**other, "action": "analyze"},
    }
    for i, path in enumerate(DRAFTS, start=4):
        adapters[path] = make_setup()[1]
        bodies[path] = {
            **payload(path),
            "requestId": f"{i}0000000-0000-4000-8000-000000000000",
        }
    bodies["commit"]["drafts"][0]["note"]["value"] = "車票"
    adapters["commit"].persist_expenses.return_value["expenses"][0]["note"] = "車票"
    adapters["receipt"].persist_expense.return_value["expense"]["note"] = "咖啡"
    deps.create_adapter.side_effect = adapters.__getitem__
    barrier = asyncio.Barrier(len(adapters))
    text_barrier = asyncio.Barrier(2)

    async def authenticate() -> Payload:
        await barrier.wait()
        return {"id": "a", "email": "a@example.test"}

    for adapter in adapters.values():
        adapter.authenticate.side_effect = authenticate

    async def drafts(body: Payload, context: Payload) -> Payload:
        draft = raw_draft()
        draft["note"]["value"] = "咖啡" if body["mode"] == "image" else "便當"
        return {
            "raw": {"drafts": [draft], "nonReceiptImages": []},
            "model": body["mode"],
        }

    async def extract(text: str, context: Payload) -> Payload:
        await text_barrier.wait()
        if text == REQUEST["text"]:
            assert context["referenceDate"] == "2026-03-01"
            return {"raw": RAW, "model": "first"}
        assert text == other["text"] and context["referenceDate"] == "2026-03-02"
        return {"raw": {**RAW, "note": "晚餐", "amount": 120}, "model": "second"}

    deps.extract_drafts.side_effect = drafts
    deps.extract_entry = AsyncMock(side_effect=extract)
    callbacks = {token: AsyncMock() for token in bodies}
    async with asyncio.timeout(3):
        results = await asyncio.gather(
            *(
                (invoke if token == "first" else invoke_v3)(
                    body, token, deps, callbacks[token]
                )
                for token, body in bodies.items()
            )
        )
    assert deps.extract_entry.await_count == deps.extract_drafts.await_count == 2
    assert results[0]["expense"] == ROW and results[1]["expenses"][0]["amount"] == 120
    assert results[2]["expenses"][0]["note"] == "咖啡"
    assert results[3]["drafts"][0]["note"]["value"] == "便當"
    assert results[4]["expenses"][0]["note"] == "車票"
    assert results[4]["metadata"] is None
    logs = [c.args[0] for c in deps.log.call_args_list]
    assert {log["requestId"] for log in logs} == {
        body["requestId"] for body in bodies.values()
    }
    for token, result in zip(bodies, results, strict=True):
        adapter = adapters[token]
        rid = bodies[token]["requestId"]
        assert result["requestId"] == rid
        assert result["status"] == ("drafts" if token == "revise" else "created")
        if token != "commit":
            assert result["metadata"]["model"] == (
                "image" if token == "receipt" else token
            )
        assert adapter.consume_quota.await_count == int(token != "commit")
        assert adapter.persist_expenses.await_count == int(token == "commit")
        assert adapter.persist_expense.await_count == int(
            token not in ("revise", "commit")
        )
        events = [log["node"] for log in logs if log["requestId"] == rid]
        assert events == (
            nodes(token, "off") if token in DRAFTS else ["authenticate", "emit_result"]
        )
        if token == "revise":
            callbacks[token].assert_not_awaited()
            continue
        callbacks[token].assert_awaited_once_with(
            {"requestId": rid, "status": "persisting"}
        )
        write = (
            adapter.persist_expenses if token == "commit" else adapter.persist_expense
        )
        identifier, digest, data = write.await_args.args
        assert identifier == rid
        if token not in DRAFTS:
            assert digest == input_hash(REQUEST if token == "first" else other)
        expense = data[0] if token == "commit" else data
        saved = result["expense"] if token == "first" else result["expenses"][0]
        assert expense["note"] == saved["note"]


async def test_receipt_history_split() -> None:
    deps, adapter, _ = make_setup()
    adapter.find_recent_household_splits = AsyncMock(return_value=[row()])

    async def extract(body: Payload, context: Payload, history: Any) -> Payload:
        await history.execute()
        return {"raw": receipt_raw((100,)), "model": "synthetic"}

    deps.extract_drafts.with_tool = AsyncMock(side_effect=extract)
    result = await invoke_v3({**IMAGE_REQUEST, "text": TEXT}, "auth", deps)
    assert result["status"] == "created"
    adapter.find_recent_household_splits.assert_awaited_once_with()
    assert adapter.persist_expense.await_args.args[2]["shares_json"] == {A: 50, B: 50}
