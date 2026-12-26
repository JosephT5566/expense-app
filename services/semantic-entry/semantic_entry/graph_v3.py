"""V3 draft graph with shared bounded text/image clarification."""

import time
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from .clarification import (
    apply_answers,
    clarification_result,
    historical_confirmed,
    log_truncation,
    split_context,
)
from .contracts import DRAFT_FIELDS, JSON, parse_request_v3
from .drafts import (
    RECEIPT_PROMPT_VERSION,
    draft_issues,
    expense_from_draft,
    normalize_draft,
    parse_raw_extraction,
)
from .errors import SemanticError, log_failure
from .graph import Dependencies, input_hash_v4, invoke
from .history_tool import HistoryTool, references_history
from .images import ImageMetadata, download_verified, read_verified_metadata
from .provider_stream import AnalysisCallback
from .same_split import history_applies, prepare_history
from .tracing import (
    capture_categories,
    capture_request,
    correlate,
    observe,
    record_node,
    record_result,
)


def text_extraction(raw: JSON) -> JSON:
    """Common receipt fields use the same trusted selection rules as text."""
    return {
        "payerId": raw["payerEmail"]["value"],
        "splitMemberIds": raw["splitMemberEmails"]["value"],
        "categoryId": raw["categoryId"]["value"],
        "amount": raw["amount"]["value"],
        "scope": raw["scope"]["value"],
        **{k: raw[k] for k in ("shares", "splitDifference", "splitRatio") if k in raw},
    }


def selected_receipt(
    raw: JSON, request: JSON, ctx: JSON, historical: JSON | None = None
) -> tuple[JSON, bool, bool]:
    from copy import deepcopy

    adjusted, trusted, custom = apply_answers(
        text_extraction(raw), request, ctx, historical=historical
    )
    d = deepcopy(raw)
    for field, target in (
        ("payerId", "payerEmail"),
        ("splitMemberIds", "splitMemberEmails"),
        ("categoryId", "categoryId"),
        ("scope", "scope"),
    ):
        if adjusted.get(field) != text_extraction(raw).get(field):
            d[target].update(
                value=adjusted[field],
                state="recognized",
                source="user",
                confidence=None,
            )
    for field in ("shares", "splitDifference", "splitRatio"):
        if field in adjusted:
            d[field] = adjusted[field]
    return d, trusted, custom


class DraftState(TypedDict, total=False):
    user: JSON
    context: JSON
    images: list[ImageMetadata]
    digest: str
    extraction: JSON
    originals: dict[str, JSON]
    raw: JSON
    expenses: list[JSON]
    result: JSON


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
    active_node = "initialize"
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

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    def metadata(extraction: JSON | None = None) -> JSON | None:
        if action == "commit":
            return None
        e = extraction or {}
        return {
            "model": e.get("model", "replay"),
            "promptVersion": RECEIPT_PROMPT_VERSION,
            "inputTokens": e.get("inputTokens"),
            "outputTokens": e.get("outputTokens"),
            "elapsedMs": elapsed(),
        }

    async def authenticate(state: DraftState) -> JSON:
        user = await adapter.authenticate()
        correlate(user, identifier, action)
        capture_request(request)
        return {"user": user}

    async def load_context(state: DraftState) -> JSON:
        ctx = await adapter.load_context(state["user"])
        capture_categories(ctx)
        return {
            "context": {
                **ctx,
                "referenceDate": request.get("referenceDate", ctx["today"]),
            }
        }

    async def resolve(state: DraftState) -> JSON:
        items = []
        if "images" in request:
            if deps.image_store is None:
                raise SemanticError(502, "image_configuration")
            items = await read_verified_metadata(
                deps.image_store, state["user"]["id"], request["images"]
            )
        if (
            action == "commit"
            and state["context"]["referenceDate"] > state["context"]["today"]
        ):
            raise SemanticError(400, "invalid_request")
        return {
            "images": items,
            "digest": input_hash_v4(
                request,
                [{"path": i.path, "generation": i.generation} for i in items]
                if items
                else None,
            ),
        }

    async def lookup(state: DraftState) -> JSON:
        saved = await adapter.lookup_completed_v3(identifier, state["digest"])
        return (
            {
                "result": {
                    "status": "created",
                    "requestId": identifier,
                    **saved,
                    "metadata": metadata(),
                }
            }
            if saved
            else {}
        )

    async def quota(state: DraftState) -> JSON:
        if state["context"]["referenceDate"] > state["context"]["today"]:
            raise SemanticError(400, "invalid_request")
        if not await adapter.consume_quota():
            raise SemanticError(429, "quota_exceeded")
        return {}

    async def extract(state: DraftState) -> JSON:
        if deps.extract_drafts is None:
            raise SemanticError(502, "provider_configuration")
        images = []
        if "images" in request:
            assert deps.image_store is not None
            images = [
                {"mimeType": mime, "data": data}
                for mime, data in await download_verified(
                    deps.image_store, state["images"]
                )
            ]
        drafts = [
            normalize_draft(d, state["context"], client=True)
            for d in request.get("drafts", [])
        ]
        originals = {d["draftId"]: d for d in drafts}
        # Only client draft fields go back to the model, never trusted status/issues.
        drafts = [
            {k: v for k, v in d.items() if k not in ("status", "issues", "updated")}
            for d in drafts
        ]
        payload = {
            "mode": "revise" if action == "revise" else "image",
            "text": request.get("text", ""),
            "history": request.get("history", []),
            "images": images,
            "drafts": drafts,
        }
        if history_tool is not None and hasattr(deps.extract_drafts, "with_tool"):
            extraction = await deps.extract_drafts.with_tool(
                payload, state["context"], history_tool
            )
        else:
            extraction = await deps.extract_drafts(payload, state["context"])
        try:
            raw = parse_raw_extraction(extraction["raw"], len(images))
        except (KeyError, TypeError, ValueError):
            raise SemanticError(502, "provider_invalid") from None
        return {"extraction": extraction, "raw": raw, "originals": originals}

    def reject(code: str, field: str = "drafts") -> JSON:
        return {
            "result": {
                "status": "rejected",
                "requestId": identifier,
                "issues": [{"field": field, "code": code}],
            }
        }

    def validate(state: DraftState) -> JSON:
        ctx = state["context"]
        if action == "commit":
            failures = [
                {"draftId": d["draftId"], "issues": issues}
                for d in request["drafts"]
                if (issues := draft_issues(d, ctx, commit=True))
            ]
            if failures:
                result = reject("invalid")
                result["result"]["draftIssues"] = failures
                return result
            return {"expenses": [expense_from_draft(d, ctx) for d in request["drafts"]]}
        raw = state["raw"]
        if raw.get("intent") == "reply":
            if not (request.get("text") or request.get("history")):
                return reject("not_a_receipt", "images")
            return {
                "result": {
                    "status": "reply",
                    "requestId": identifier,
                    "reply": raw["reply"],
                    "metadata": metadata(state["extraction"]),
                }
            }
        if not raw["drafts"]:
            return (
                reject("not_a_receipt", "images")
                if state["images"]
                and set(raw["nonReceiptImages"]) == set(range(len(state["images"])))
                else reject("missing")
            )
        if len(raw["drafts"]) > 20:
            return reject("too_many_drafts")
        historical = None
        using_history = history_tool is not None and history_applies(
            [text_extraction(r) for r in raw["drafts"]],
            request,
            history_tool.queries,
        )
        if using_history:
            assert history_tool is not None
            selected = [selected_receipt(r, request, ctx)[0] for r in raw["drafts"]]
            items, historical = prepare_history(
                [text_extraction(r) for r in selected], history_tool.rows, ctx, request
            )
            for r, item in zip(selected, items, strict=True):
                r["scope"].update(
                    value="household",
                    state="recognized",
                    source="text",
                    confidence=None,
                )
                if item["splitMemberIds"] != r["splitMemberEmails"]["value"]:
                    r["splitMemberEmails"].update(
                        value=item["splitMemberIds"], state="missing"
                    )
                for key in ("shares", "splitDifference", "splitRatio"):
                    r[key] = item[key]
            raw = {**raw, "drafts": selected}
        originals = state["originals"]
        drafts = []
        force_drafts = False
        seen: set[str] = set()
        selected_raw = []
        for original_raw in raw["drafts"]:
            r = original_raw
            if action == "analyze" or using_history:
                r, trusted, custom = selected_receipt(r, request, ctx, historical)
                if not trusted:
                    return reject("invalid", "history")
                force_drafts = force_drafts or custom
            selected_raw.append(r)
            if (
                action == "revise"
                and r["draftId"] is not None
                and r["draftId"] not in originals
            ):
                raise SemanticError(502, "provider_invalid")
            d = normalize_draft(r, ctx, previous=originals.get(r["draftId"]))
            if using_history:
                for issue in d["issues"]:
                    if issue["field"] == "shares" and issue["code"] == "invalid":
                        issue["code"] = "custom_required"
            if d["draftId"] in seen:
                raise SemanticError(502, "provider_invalid")
            seen.add(d["draftId"])
            if action == "revise":
                original = originals.get(d["draftId"])
                if original and "mergedFrom" in original:
                    d["mergedFrom"] = original["mergedFrom"]
                if original is None or any(
                    d.get(k) != original.get(k)
                    for k in (*DRAFT_FIELDS, "originalAmount")
                ):
                    d["updated"] = True
            drafts.append(d)
        if historical is not None and not historical_confirmed(
            request, ctx, historical
        ):
            return {
                "result": clarification_result(
                    {
                        "issues": [{"field": "shares", "code": "custom_required"}],
                        "splitContext": historical,
                    },
                    request,
                    ctx,
                )
            }
        if (action == "analyze" or using_history) and not force_drafts:
            # Payer/members apply to the request; item amount/note/date stay editable.
            common_issues = []
            mapping = {
                "payerEmail": "payerId",
                "splitMemberEmails": "splitMemberIds",
                "categoryId": "categoryId",
                "shares": "shares",
            }
            for field, target in mapping.items():
                if field == "categoryId" and not all(
                    r[field]["source"] == "text" for r in selected_raw
                ):
                    continue
                failures = [
                    next((i for i in d["issues"] if i["field"] == field), {})
                    for d in drafts
                ]
                same_values = all(
                    (r.get(field) if field == "shares" else r[field]["value"])
                    == (
                        selected_raw[0].get(field)
                        if field == "shares"
                        else selected_raw[0][field]["value"]
                    )
                    for r in selected_raw
                )
                if (
                    field == "shares"
                    and split_context(text_extraction(selected_raw[0]), ctx) is None
                ):
                    continue
                if all(failures) and same_values:
                    codes = {
                        i["code"]
                        for d in drafts
                        for i in d["issues"]
                        if i["field"] == field
                    }
                    code = next(
                        (
                            c
                            for c in (
                                "ambiguous_member",
                                "unknown_member",
                                "custom_required",
                                "invalid",
                                "missing",
                            )
                            if c in codes
                        ),
                        "invalid",
                    )
                    common_issues.append({"field": target, "code": code})
            if common_issues:
                validation: JSON = {"issues": common_issues}
                split = split_context(text_extraction(selected_raw[0]), ctx)
                if split is not None:
                    validation["splitContext"] = split
                return {"result": clarification_result(validation, request, ctx)}
        if (
            action == "analyze"
            and not force_drafts
            and len(drafts) == 1
            and drafts[0]["status"] == "complete"
        ):
            return {"expenses": [expense_from_draft(drafts[0], ctx)]}
        return {
            "result": {
                "status": "drafts",
                "requestId": identifier,
                "drafts": drafts,
                "reason": "multiple" if len(drafts) > 1 else "incomplete",
                "metadata": metadata(state["extraction"]),
            }
        }

    async def persist(state: DraftState) -> JSON:
        if on_persisting:
            await on_persisting({"status": "persisting", "requestId": identifier})
        try:
            if action == "commit":
                saved = await adapter.persist_expenses(
                    identifier, state["digest"], state["expenses"]
                )
            else:
                single = await adapter.persist_expense(
                    identifier, state["digest"], state["expenses"][0]
                )
                saved = {
                    "expenses": [single["expense"]],
                    "replayed": single["replayed"],
                }
        except SemanticError as e:
            if not e.uncertain:
                raise
            raise SemanticError(
                504, "persist_uncertain", True, diagnostics=e.diagnostics
            ) from None
        except Exception as e:
            raise SemanticError(
                504,
                "persist_uncertain",
                True,
                diagnostics={"exceptionType": type(e).__name__},
            ) from None
        return {
            "result": {
                "status": "created",
                "requestId": identifier,
                **saved,
                "metadata": metadata(state.get("extraction")),
            }
        }

    def emit(state: DraftState) -> JSON:
        record_result(state["result"]["status"])
        log_truncation(state["result"], state["context"])
        reminder = state.get("raw", {}).get("reply")
        if reminder and state["result"]["status"] in (
            "created",
            "drafts",
            "needs_input",
        ):
            return {"result": {**state["result"], "reply": reminder}}
        return {}

    graph = StateGraph(DraftState)
    for name, fn in (
        ("authenticate", authenticate),
        ("load_context", load_context),
        ("metadata", resolve),
        ("lookup", lookup),
        ("quota", quota),
        ("extract", extract),
        ("validate", validate),
        ("persist", persist),
        ("emit", emit),
    ):

        async def node(state: DraftState, fn: Any = fn, name: str = name) -> JSON:
            nonlocal active_node
            active_node = name
            with observe(name):
                update = fn(state)
                if hasattr(update, "__await__"):
                    update = await update
                record_node(name, update)
            if deps.log:
                try:
                    deps.log(
                        {
                            "requestId": identifier,
                            "node": name,
                            "status": "ok",
                            "elapsedMs": elapsed(),
                        }
                    )
                except Exception:
                    pass
            return dict(update)

        graph.add_node(name, node)
    for source, target in (
        (START, "authenticate"),
        ("authenticate", "load_context"),
        ("load_context", "metadata"),
        ("metadata", "lookup"),
        ("quota", "extract"),
        ("extract", "validate"),
        ("persist", "emit"),
        ("emit", END),
    ):
        graph.add_edge(source, target)
    graph.add_conditional_edges(
        "lookup",
        lambda s: (
            "emit" if s.get("result") else "validate" if action == "commit" else "quota"
        ),
    )
    graph.add_conditional_edges(
        "validate", lambda s: "emit" if s.get("result") else "persist"
    )
    try:
        with tracing_context(enabled=False):
            final = await graph.compile().ainvoke({}, config={"callbacks": []})
        return dict(final["result"])
    except Exception as error:
        log_failure(deps.log, active_node, error, identifier, elapsed())
        raise
