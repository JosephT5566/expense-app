import asyncio
import hashlib
import json

from .. import resume_token
from ..clarification import (
    apply_answers,
)
from ..contracts import JSON
from ..normalize import normalize_extraction
from ..router import ROUTER_MODEL
from ..tracing import (
    observe,
)
from .runtime import (
    TextRuntime,
)
from .runtime import TextState as State
from .text_validation import validate_extraction


def identity(rt: TextRuntime, state: State) -> JSON:
    binding = resume_token.binding(
        state["user"]["id"], rt.request, state["context"]["referenceDate"]
    )

    members = [(m["id"], m["email"]) for m in state["context"]["members"]]
    binding["mh"] = hashlib.sha256(json.dumps(members).encode()).hexdigest()
    return binding


def resume(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "resume"

    def fallback(reason: str) -> JSON:
        rt.log("resume", "fallback", {"reason": reason})
        return {}

    if not rt.deps.resume_key:
        return fallback("no_key")
    if not rt.request.get("resumeToken"):
        return fallback("no_token")
    payload = resume_token.verify(rt.deps.resume_key, rt.request["resumeToken"])
    if payload is None:
        return fallback("invalid_token")
    if any(payload.get(k) != v for k, v in identity(rt, state).items()):
        return fallback("mismatch")
    history = rt.request["history"]
    if len(history) != 1 or not history[0].get("optionId"):
        return fallback("invalid_answer")
    if history[0]["questionId"] != payload.get("qid"):
        return fallback("mismatch")
    context = state["context"]
    answered, trusted, _ = apply_answers(payload["x"], rt.request, context)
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


async def trial_route(rt: TextRuntime, state: State) -> tuple[JSON, JSON]:
    reason = "configuration"
    extraction = None
    diagnostics: JSON = {}
    candidate: JSON = {}
    try:
        if rt.deps.route_expense is not None:
            with observe("system-one-routing"):
                reason, extraction, diagnostics = await rt.deps.route_expense(
                    rt.request, state["context"], rt.history_tool is not None
                )
        if reason == "category_only":
            if (
                rt.deps.router_mode == "on"
                and rt.deps.resume_key
                and not rt.request.get("history")
                and extraction is not None
            ):
                validated = validate_extraction(rt, {**state, "extraction": extraction})
                validation = validated["validation"]
                if validation["status"] == "rejected" and validation["issues"] == [
                    {"field": "categoryId", "code": "missing"}
                ]:
                    question = validated["result"]
                    question["resumeToken"] = resume_token.sign(
                        rt.deps.resume_key,
                        identity(rt, state),
                        question["questionId"],
                        validation["extraction"],
                    )
                    candidate = {"result": question}
        elif extraction is not None:
            validated = validate_extraction(rt, {**state, "extraction": extraction})
            if validated["validation"]["status"] == "valid":
                candidate = {"extraction": extraction, **validated}
            else:
                reason = "validation_failed"
    except Exception as error:
        reason = "validation_failed" if extraction is not None else "router_error"
        diagnostics = {"exceptionType": type(error).__name__}
    return candidate, {
        "mode": rt.deps.router_mode,
        "reason": reason,
        "routerMs": int((rt.deps.clock() - rt.route_started) * 1000),
        **diagnostics,
    }


async def route(rt: TextRuntime, state: State) -> JSON:
    rt.active_node = "route"
    rt.route_started = rt.deps.clock()
    if rt.deps.router_mode == "shadow":
        rt.shadow = asyncio.create_task(trial_route(rt, state))
        return {}
    if rt.scheduled_tool_offered:
        rt.log(
            "route", "llm", {"mode": rt.deps.router_mode, "reason": "scheduled_tool"}
        )
        return {}
    candidate, details = await trial_route(rt, state)
    rt.log("route", "system_one" if candidate else "llm", details)
    return candidate


def finish_shadow(rt: TextRuntime, validation: JSON | None = None) -> None:
    task, rt.shadow = rt.shadow, None
    if task is None:
        return
    if not task.done():
        task.cancel()
        rt.log(
            "route",
            "llm",
            {
                "mode": "shadow",
                "reason": "shadow_timeout",
                "routerMs": int((rt.deps.clock() - rt.route_started) * 1000),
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
        rt.log("route", "llm", details)
    except Exception as error:
        rt.log(
            "route",
            "llm",
            {"reason": "router_error", "exceptionType": type(error).__name__},
        )
