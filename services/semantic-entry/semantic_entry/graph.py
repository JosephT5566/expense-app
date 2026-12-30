import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from . import resume_token
from .clarification import (
    apply_answers,
    clarification_result,
    historical_confirmed,
    log_truncation,
)
from .contracts import DRAFT_FIELDS, JSON, MAX_DRAFTS, parse_request
from .date_parse import conversation_date_text, parse_expense_date
from .enrich import enrich_extraction
from .errors import SemanticError, error_details, log_failure
from .flows.runtime import Adapter as Adapter
from .flows.runtime import CommonState as CommonState
from .flows.runtime import Dependencies as Dependencies
from .flows.runtime import DraftState as DraftState
from .flows.runtime import RootState as RootState
from .flows.runtime import TextState as State
from .flows.runtime import conversation_payload as conversation_payload
from .flows.runtime import input_hash as input_hash
from .flows.runtime import input_hash_v4 as input_hash_v4
from .flows.runtime import input_hash_v4_json as input_hash_v4_json
from .history_tool import HistoryTool, references_history
from .normalize import normalize_extraction, parse_extraction
from .prompt import PROMPT_VERSION
from .provider_stream import AnalysisCallback
from .router import ROUTER_MODEL, ROUTER_PROMPT_VERSION
from .same_split import history_applies, prepare_history
from .scheduled_tool import ScheduledExpenseTool
from .tracing import (
    capture_categories,
    capture_request,
    correlate,
    observe,
    record_node,
    record_result,
)

# Unknown or mixed issue sets fail closed; date/invalid additionally needs parser absence.
RETRYABLE_ISSUES = {
    ("extraction", "invalid"),
    ("categoryId", "invalid"),
    ("payerId", "unknown_member"),
    ("splitMemberIds", "unknown_member"),
    ("amount", "invalid"),
    ("amountBasis", "unconfirmed"),
}


def editable_draft(expense: JSON, context: JSON) -> JSON:
    values = {
        "note": expense["note"],
        "amount": expense["amount"],
        "currency": expense["currency"],
        "date": context.get("referenceDate", context["today"]),
        "scope": expense["scope"],
        "payerEmail": expense["payer_email"],
        "categoryId": expense["category_id"],
        "splitMemberEmails": list(expense["shares_json"]),
    }
    # Convert the expense's UTC timestamp back to its Taiwan calendar day.
    from datetime import datetime, timedelta, timezone

    values["date"] = (
        datetime.fromisoformat(expense["ts"].replace("Z", "+00:00"))
        .astimezone(timezone(timedelta(hours=8)))
        .date()
        .isoformat()
    )
    return _editable_fields(values, expense["shares_json"], context)


def _editable_fields(values: JSON, shares: JSON | None, context: JSON) -> JSON:
    from uuid import uuid4

    from .drafts import normalize_draft

    raw = {
        "draftId": str(uuid4()),
        "originalAmountText": None,
        "shares": shares,
        **{
            key: {
                "value": value,
                "state": "recognized",
                "confidence": None,
                "source": "user",
            }
            for key, value in values.items()
        },
    }
    return normalize_draft(raw, context)


def _text_draft(item: JSON, context: JSON) -> JSON:
    from .drafts import draft_issues
    from .normalize import valid_date

    # Re-scanning the whole sentence would leak dates and unit prices across items.
    raw = enrich_extraction(item, "", context)
    validation = normalize_extraction(raw, context, for_draft=True)

    def provenance(draft: JSON) -> JSON:
        defaults = {
            "currency": item["currency"] is None,
            "date": item["date"]["kind"] == "missing",
            "scope": item["scope"] is None and not item["hasSharedIntent"],
            "payerEmail": item["payerId"] is None,
            "splitMemberEmails": item["splitMemberIds"] is None,
        }
        for key in DRAFT_FIELDS:
            draft[key]["source"] = "default" if defaults.get(key) else "text"
        return draft

    if validation["status"] == "valid":
        return provenance(editable_draft(validation["expense"], context))

    values = validation["values"]
    fields = {issue["field"] for issue in validation["issues"]}
    # v3 has no intent field. Require a corrected positive amount before commit.
    if fields & {"intent", "amountBasis", "amount"}:
        values["amount"] = None
    if fields & {"shares", "members", "splitMemberIds", "sharedIntent"}:
        values["scope"] = "household"
        values["splitMemberEmails"] = None
    shares = (
        validation["shares"]
        if values["amount"] and values["splitMemberEmails"]
        else None
    )
    draft = _editable_fields(values, shares, context)
    # Receipt defaults must not silently make an invalid text date committable.
    if "date" in fields:
        day = values["date"]
        if day and valid_date(day) and day > context["today"]:
            draft["date"].update(value=day, defaulted=None, state="recognized")
        else:
            draft["date"].update(value=None, defaulted=None, state="unrecognized")
    specific = []
    if "intent" in fields:
        specific.append({"field": "amount", "code": "invalid"})
    for issue in validation["issues"]:
        if issue["code"] in ("unknown_member", "ambiguous_member"):
            field = "payerEmail" if issue["field"] == "payerId" else "splitMemberEmails"
            detail = {"field": field, "code": issue["code"]}
            if detail not in specific:
                specific.append(detail)
    draft["issues"] = specific + [
        issue
        for issue in draft_issues(draft, context)
        if not any(detail["field"] == issue["field"] for detail in specific)
    ]
    draft["status"] = "incomplete" if draft["issues"] else "complete"
    return provenance(draft)


def _has_method(obj: object, name: str) -> bool:
    return hasattr(type(obj), name) or name in getattr(obj, "__dict__", {})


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
    retried = False
    streamed_analysis = ""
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
    scheduled_tool: ScheduledExpenseTool | None = None
    scheduled_tool_offered = version3 and _has_method(deps.extract_entry, "with_tool")
    digest = input_hash(request)
    active_node = "authenticate"
    shadow: asyncio.Task[tuple[JSON, JSON]] | None = None
    route_started = 0.0

    def elapsed() -> int:
        return int((deps.clock() - start) * 1000)

    def log(node: str, status: str, details: JSON | None = None) -> None:
        try:
            if deps.log:
                deps.log(
                    {
                        "requestId": request["requestId"],
                        "node": node,
                        "status": status,
                        "elapsedMs": elapsed(),
                        **(details or {}),
                    }
                )
        except Exception:
            pass  # Logging must not change accepted writes.

    def metadata(extraction: JSON | None = None) -> JSON:
        e = extraction or {}
        return {
            "model": e.get("model", "replay"),
            "promptVersion": (
                ROUTER_PROMPT_VERSION
                if e.get("model") == ROUTER_MODEL
                else PROMPT_VERSION
            ),
            "inputTokens": e.get("inputTokens"),
            "outputTokens": e.get("outputTokens"),
            "elapsedMs": elapsed(),
        }

    async def authenticate(state: State) -> JSON:
        nonlocal active_node
        active_node = "authenticate"
        user = await adapter.authenticate()
        correlate(user, request["requestId"], "analyze", deps.router_mode)
        capture_request(request)
        log("authenticate", "ok")
        return {"user": user}

    async def load_context(state: State) -> JSON:
        nonlocal active_node
        active_node = "load_context"
        context = await adapter.load_context(state["user"])
        capture_categories(context)
        return {
            "context": {
                **context,
                "referenceDate": request.get("referenceDate", context["today"]),
            }
        }

    async def lookup(state: State) -> JSON:
        nonlocal active_node
        active_node = "lookup"
        if version3 and _has_method(adapter, "lookup_completed_v3"):
            saved = await adapter.lookup_completed_v3(request["requestId"], digest)
            if saved is not None:
                if "scheduledExpense" in saved:
                    return {
                        "result": {
                            "status": "scheduled_created",
                            "requestId": request["requestId"],
                            **saved,
                            "metadata": metadata(),
                        }
                    }
                return {
                    "result": {
                        "status": "created",
                        "requestId": request["requestId"],
                        **saved,
                        "metadata": metadata(),
                    }
                }
            return {}
        saved = await adapter.lookup_completed(request["requestId"], digest)
        return (
            {
                "result": {
                    "status": "created",
                    "requestId": request["requestId"],
                    **saved,
                    "metadata": metadata(),
                }
            }
            if saved
            else {}
        )

    async def quota(state: State) -> JSON:
        nonlocal active_node
        active_node = "quota"
        if state["context"]["referenceDate"] > state["context"]["today"]:
            raise SemanticError(400, "invalid_request")
        if not await adapter.consume_quota():
            raise SemanticError(429, "quota_exceeded")
        return {}

    async def analysis(text: str) -> None:
        nonlocal streamed_analysis
        streamed_analysis += text
        assert on_analysis is not None
        await on_analysis(text)

    async def extract(state: State) -> JSON:
        nonlocal active_node, scheduled_tool
        active_node = "extract"
        text = (
            conversation_payload(request) if request.get("history") else request["text"]
        )
        if scheduled_tool_offered:
            with_tool = getattr(deps.extract_entry, "with_tool", None)
            assert with_tool is not None

            async def persist_schedule(schedule: JSON) -> JSON:
                return await adapter.persist_scheduled_expense(
                    request["requestId"], digest, schedule
                )

            async def notify_persisting() -> None:
                if on_persisting is not None:
                    await on_persisting(
                        {"status": "persisting", "requestId": request["requestId"]}
                    )

            scheduled_tool = ScheduledExpenseTool(
                state["context"],
                persist_schedule,
                on_persisting=notify_persisting,
                request=request,
            )
            return {
                "extraction": await with_tool(
                    text,
                    state["context"],
                    history_tool,
                    scheduled_tool=scheduled_tool,
                )
            }
        if history_tool is not None and _has_method(deps.extract_entry, "with_tool"):
            with_tool = getattr(deps.extract_entry, "with_tool", None)
            assert with_tool is not None
            return {"extraction": await with_tool(text, state["context"], history_tool)}
        if (
            history_tool is None
            and on_analysis is not None
            and deps.stream_entry is not None
        ):
            return {
                "extraction": await deps.stream_entry(text, state["context"], analysis)
            }
        return {
            "extraction": await deps.extract_entry(
                text,
                state["context"],
            )
        }

    def validate_extraction(state: State) -> JSON:
        extraction = state["extraction"]
        if scheduled_tool is not None and scheduled_tool.written:
            assert scheduled_tool.created is not None
            return {
                "validation": {"status": "scheduled_created"},
                "result": {
                    "status": "scheduled_created",
                    "requestId": request["requestId"],
                    **scheduled_tool.created,
                    "metadata": metadata(extraction),
                },
            }
        if scheduled_tool is not None and scheduled_tool.calls > 0:
            if not scheduled_tool.trusted:
                rejected = {
                    "status": "rejected",
                    "issues": [{"field": "history", "code": "invalid"}],
                }
                return {
                    "validation": rejected,
                    "result": {**rejected, "requestId": request["requestId"]},
                }
            tool_issues = scheduled_tool.issues or [
                {"field": "extraction", "code": "invalid"}
            ]
            scheduled_validation = {
                "status": "rejected",
                "issues": tool_issues,
                "splitContext": scheduled_tool.split_context,
                "extraction": scheduled_tool.values,
            }
            clarified = clarification_result(
                scheduled_validation, request, state["context"], scheduled=True
            )
            return {
                "validation": {
                    "status": (
                        "scheduled_needs_input"
                        if clarified["status"] == "needs_input"
                        else "rejected"
                    ),
                    "issues": tool_issues,
                },
                "result": clarified,
            }
        try:
            if extraction.get("intent") == "reply":
                if not version3:
                    rejected = {
                        "status": "rejected",
                        "issues": [{"field": "intent", "code": "unsupported"}],
                    }
                    return {
                        "validation": rejected,
                        "result": {**rejected, "requestId": request["requestId"]},
                    }
                return {
                    "validation": {"status": "reply"},
                    "result": {
                        "status": "reply",
                        "requestId": request["requestId"],
                        "reply": extraction["reply"],
                        "metadata": metadata(extraction),
                    },
                }
            output = extraction["raw"]
            items = (
                [parse_extraction(item) for item in output]
                if isinstance(output, list)
                else [parse_extraction(output)]
            )
            if isinstance(output, list) and len(items) < 2:
                raise ValueError("Expected multiple items")
            raw = items[0]
        except (ValueError, TypeError):
            extraction = state["extraction"]
            if extraction.get("extractionSchemaInvalid"):
                log(
                    "extract",
                    "extraction_schema_invalid",
                    {
                        "extractionSchemaInvalid": True,
                        "issues": [{"field": "extraction", "code": "invalid"}],
                        "providerEntry": extraction["providerEntry"],
                        "upstreamVia": extraction["upstreamVia"],
                    },
                )
            return {
                "validation": {
                    "status": "rejected",
                    "issues": [{"field": "extraction", "code": "invalid"}],
                },
                "result": {
                    "status": "rejected",
                    "requestId": request["requestId"],
                    "issues": [{"field": "extraction", "code": "invalid"}],
                },
            }
        if len(items) > 1:
            if not version3 or len(items) > MAX_DRAFTS:
                issue = (
                    {"field": "drafts", "code": "too_many_drafts"}
                    if version3
                    else {"field": "intent", "code": "unsupported"}
                )
                rejected = {"status": "rejected", "issues": [issue]}
                return {
                    "validation": rejected,
                    "result": {**rejected, "requestId": request["requestId"]},
                }
            return {
                "validation": {"status": "drafts"},
                "result": {
                    "status": "drafts",
                    "requestId": request["requestId"],
                    "drafts": [_text_draft(item, state["context"]) for item in items],
                    "reason": "multiple",
                    "metadata": metadata(state["extraction"]),
                },
            }
        historical = None
        using_history = history_tool is not None and history_applies(
            [raw], request, history_tool.queries
        )
        if using_history:
            assert history_tool is not None
            # Entity answers are applied before selecting the exact historical member set.
            adjusted, _, _ = apply_answers(raw, request, state["context"])
            items, historical = prepare_history(
                [adjusted], history_tool.rows, state["context"], request
            )
            raw = items[0]
        raw, trusted, custom = apply_answers(
            raw, request, state["context"], historical=historical
        )
        raw = enrich_extraction(
            raw, request["text"], state["context"], request.get("history")
        )
        validation: JSON = (
            normalize_extraction(raw, state["context"])
            if trusted
            else {
                "status": "rejected",
                "issues": [{"field": "history", "code": "invalid"}],
            }
        )
        if isinstance(validation, dict):
            validation["extraction"] = raw
        if using_history and trusted:
            for issue in validation.get("issues", []):
                if issue["field"] == "shares" and issue["code"] == "invalid":
                    issue["code"] = "custom_required"
            if historical is not None and not historical_confirmed(
                request, state["context"], historical
            ):
                validation = {
                    "status": "rejected",
                    "issues": [
                        *validation.get("issues", []),
                        {"field": "shares", "code": "custom_required"},
                    ],
                    "splitContext": historical,
                }
        result = {"validation": validation}
        if custom and validation["status"] == "valid":
            result["validation"] = {"status": "drafts"}
            result["result"] = {
                "status": "drafts",
                "requestId": request["requestId"],
                "drafts": [editable_draft(validation["expense"], state["context"])],
                "reason": "incomplete",
                "metadata": metadata(state["extraction"]),
            }
        elif validation["status"] == "rejected":
            result["result"] = clarification_result(
                validation, request, state["context"]
            )
        return result

    def validate(state: State) -> JSON:
        nonlocal active_node
        active_node = "validate"
        return validate_extraction(state)

    def identity(state: State) -> JSON:
        binding = resume_token.binding(
            state["user"]["id"], request, state["context"]["referenceDate"]
        )

        members = [(m["id"], m["email"]) for m in state["context"]["members"]]
        binding["mh"] = hashlib.sha256(json.dumps(members).encode()).hexdigest()
        return binding

    def resume(state: State) -> JSON:
        nonlocal active_node
        active_node = "resume"

        def fallback(reason: str) -> JSON:
            log("resume", "fallback", {"reason": reason})
            return {}

        if not deps.resume_key:
            return fallback("no_key")
        if not request.get("resumeToken"):
            return fallback("no_token")
        payload = resume_token.verify(deps.resume_key, request["resumeToken"])
        if payload is None:
            return fallback("invalid_token")
        if any(payload.get(k) != v for k, v in identity(state).items()):
            return fallback("mismatch")
        history = request["history"]
        if len(history) != 1 or not history[0].get("optionId"):
            return fallback("invalid_answer")
        if history[0]["questionId"] != payload.get("qid"):
            return fallback("mismatch")
        context = state["context"]
        answered, trusted, _ = apply_answers(payload["x"], request, context)
        if not trusted or answered.get("categoryId") != history[0]["optionId"]:
            return fallback("invalid_answer")
        # The signed fields are already enriched. A category label is not expense text.
        raw = {**payload["x"], "categoryId": answered["categoryId"]}
        validation = normalize_extraction(raw, context)
        if validation["status"] != "valid":
            return fallback("invalid_extraction")
        return {
            "extraction": {"raw": raw, "model": ROUTER_MODEL},
            "validation": validation,
        }

    async def trial_route(state: State) -> tuple[JSON, JSON]:
        reason = "configuration"
        extraction = None
        diagnostics: JSON = {}
        candidate: JSON = {}
        try:
            if deps.route_expense is not None:
                with observe("system-one-routing"):
                    reason, extraction, diagnostics = await deps.route_expense(
                        request, state["context"], history_tool is not None
                    )
            if reason == "category_only":
                if (
                    deps.router_mode == "on"
                    and deps.resume_key
                    and not request.get("history")
                    and extraction is not None
                ):
                    validated = validate_extraction({**state, "extraction": extraction})
                    validation = validated["validation"]
                    if validation["status"] == "rejected" and validation["issues"] == [
                        {"field": "categoryId", "code": "missing"}
                    ]:
                        question = validated["result"]
                        question["resumeToken"] = resume_token.sign(
                            deps.resume_key,
                            identity(state),
                            question["questionId"],
                            validation["extraction"],
                        )
                        candidate = {"result": question}
            elif extraction is not None:
                validated = validate_extraction({**state, "extraction": extraction})
                if validated["validation"]["status"] == "valid":
                    candidate = {"extraction": extraction, **validated}
                else:
                    reason = "validation_failed"
        except Exception as error:
            reason = "validation_failed" if extraction is not None else "router_error"
            diagnostics = {"exceptionType": type(error).__name__}
        return candidate, {
            "mode": deps.router_mode,
            "reason": reason,
            "routerMs": int((deps.clock() - route_started) * 1000),
            **diagnostics,
        }

    async def route(state: State) -> JSON:
        nonlocal active_node, shadow, route_started
        active_node = "route"
        route_started = deps.clock()
        if deps.router_mode == "shadow":
            shadow = asyncio.create_task(trial_route(state))
            return {}
        if scheduled_tool_offered:
            log("route", "llm", {"mode": deps.router_mode, "reason": "scheduled_tool"})
            return {}
        candidate, details = await trial_route(state)
        log("route", "system_one" if candidate else "llm", details)
        return candidate

    def finish_shadow(validation: JSON | None = None) -> None:
        nonlocal shadow
        task, shadow = shadow, None
        if task is None:
            return
        if not task.done():
            task.cancel()
            log(
                "route",
                "llm",
                {
                    "mode": "shadow",
                    "reason": "shadow_timeout",
                    "routerMs": int((deps.clock() - route_started) * 1000),
                },
            )
            return
        if task.cancelled():
            return
        try:
            candidate, details = task.result()
            if candidate:
                fast = candidate["validation"]["expense"]
                llm = (validation or {}).get("expense", {})
                details["matches"] = {
                    key: key in llm and fast[key] == llm[key]
                    for key in (
                        "note",
                        "amount",
                        "currency",
                        "ts",
                        "payer_email",
                        "scope",
                        "shares_json",
                        "category_id",
                    )
                }
            log("route", "llm", details)
        except Exception as error:
            log(
                "route",
                "llm",
                {"reason": "router_error", "exceptionType": type(error).__name__},
            )

    async def retry_validation(state: State) -> JSON:
        nonlocal active_node, retried
        issues = state["validation"].get("issues", [])
        if (
            state["validation"]["status"] != "rejected"
            or not issues
            or state["extraction"].get("historyBlocked")
            or (scheduled_tool is not None and scheduled_tool.calls > 0)
            or (
                scheduled_tool is not None
                and state["extraction"].get("modelCalls", 0) >= 3
            )
        ):
            return {}
        context = state["context"]
        parsed_date = parse_expense_date(
            conversation_date_text(request["text"], request.get("history")),
            context["today"],
            context.get("referenceDate"),
        )
        if parsed_date["status"] == "needs_clarification":
            return {}
        if not all(
            (i["field"], i["code"]) in RETRYABLE_ISSUES
            or (
                i == {"field": "date", "code": "invalid"}
                and parsed_date["status"] == "absent"
            )
            for i in issues
        ):
            return {}
        provider_deadline = getattr(deps.extract_entry, "deadline", 15)
        if type(provider_deadline) not in (int, float):
            provider_deadline = 15
        if deps.clock() - start + provider_deadline > deps.http_deadline:
            return {}
        active_node = "retry"
        retried = True
        details = {"retried": True}
        if state["extraction"].get("extractionSchemaInvalid"):
            details["extractionSchemaInvalid"] = True
        log("retry", "started", details)
        text = (
            conversation_payload(request) if request.get("history") else request["text"]
        )
        payload = json.dumps(
            {
                "input": text,
                "validation_feedback": {
                    "issues": [{"field": i["field"], "code": i["code"]} for i in issues]
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            extracted = await deps.extract_entry(payload, context)
        except SemanticError as error:
            if not error.code.startswith("provider_"):
                raise
            log("retry", "error", {"retried": True, "errorCode": error.code})
            return {}
        for key in ("inputTokens", "outputTokens"):
            first, second = state["extraction"].get(key), extracted.get(key)
            extracted[key] = (
                first + second if first is not None and second is not None else None
            )
        validated = validate({**state, "extraction": extracted})
        correction = extracted.get("analysis")
        if (
            on_correction is not None
            and streamed_analysis
            and isinstance(correction, str)
            and correction.strip()
            and correction != streamed_analysis
        ):
            await on_correction(correction[:200])
        return {"extraction": extracted, **validated}

    async def persist(state: State) -> JSON:
        nonlocal active_node
        active_node = "persist"
        finish_shadow(state.get("validation"))
        if state["validation"]["status"] != "valid":
            raise SemanticError(502, "invalid_graph_state")
        if on_persisting:
            await on_persisting(
                {"status": "persisting", "requestId": request["requestId"]}
            )
        try:
            completed = await adapter.persist_expense(
                request["requestId"], digest, state["validation"]["expense"]
            )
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
                "requestId": request["requestId"],
                **completed,
                "metadata": metadata(state["extraction"]),
            }
        }

    def emit(state: State) -> JSON:
        nonlocal active_node
        active_node = "emit"
        record_result(state["result"]["status"])
        log_truncation(state["result"], state["context"])
        log(
            "emit_result",
            state["result"]["status"],
            {"retried": True} if retried else None,
        )
        reminder = state.get("extraction", {}).get("reply")
        if (
            version3
            and reminder
            and state["result"]["status"]
            in (
                "created",
                "scheduled_created",
                "drafts",
                "needs_input",
            )
            and not (
                scheduled_tool is not None
                and scheduled_tool.calls > 0
                and state["result"]["status"] == "needs_input"
            )
        ):
            return {"result": {**state["result"], "reply": reminder}}
        return {}

    graph = StateGraph(State)

    def add(name: str, fn: Callable[[State], Awaitable[JSON]]) -> None:
        async def node(state: State) -> JSON:
            with observe(name):
                update = await fn(state)
                record_node(name, update)
                return update

        graph.add_node(name, node)

    # Keep synchronous nodes on LangGraph's executor.
    def add_sync(name: str, fn: Callable[[State], JSON]) -> None:
        def node(state: State) -> JSON:
            with observe(name):
                update = fn(state)
                record_node(name, update)
                return update

        graph.add_node(name, node)

    add("authenticate", authenticate)
    add("load_context", load_context)
    add("lookup", lookup)
    add("quota", quota)
    add("extract", extract)
    add_sync("validate", validate)
    add("retry_validation", retry_validation)
    add("persist", persist)
    add_sync("emit_result", emit)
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
    if deps.router_mode == "off":
        graph.add_edge("quota", "extract")
    else:
        add("route", route)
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
        )
    if deps.router_mode == "on":
        add_sync("resume", resume)
        graph.add_conditional_edges(
            "resume", lambda state: "persist" if state.get("validation") else "quota"
        )
    graph.add_conditional_edges(
        "lookup",
        lambda state: (
            "emit_result"
            if state.get("result")
            else "resume"
            if deps.router_mode == "on"
            else "quota"
        ),
    )
    graph.add_conditional_edges(
        "retry_validation",
        lambda state: (
            "persist" if state["validation"]["status"] == "valid" else "emit_result"
        ),
    )
    # No checkpointer, persistent state or externally enabled payload tracing.
    try:
        with tracing_context(enabled=False):
            final = await graph.compile().ainvoke({}, config={"callbacks": []})
        finish_shadow(final.get("validation"))
        return final["result"]
    except Exception as error:
        log(active_node, "error", error_details(error))
        raise
    finally:
        finish_shadow()
