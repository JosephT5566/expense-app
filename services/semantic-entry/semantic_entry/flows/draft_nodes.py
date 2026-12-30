from ..clarification import (
    apply_answers,
    clarification_result,
    historical_confirmed,
    log_truncation,
    split_context,
)
from ..contracts import DRAFT_FIELDS, JSON
from ..drafts import (
    draft_issues,
    expense_from_draft,
    normalize_draft,
    parse_raw_extraction,
)
from ..errors import SemanticError
from ..images import download_verified, read_verified_metadata
from ..same_split import history_applies, prepare_history
from ..tracing import (
    capture_categories,
    capture_request,
    correlate,
    record_result,
)
from .runtime import DraftRuntime, DraftState, input_hash_v4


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


async def authenticate(rt: DraftRuntime, state: DraftState) -> JSON:
    user = await rt.adapter.authenticate()
    correlate(user, rt.request["requestId"], rt.request["action"])
    capture_request(rt.request)
    return {"user": user}


async def load_context(rt: DraftRuntime, state: DraftState) -> JSON:
    ctx = await rt.adapter.load_context(state["user"])
    capture_categories(ctx)
    return {
        "context": {
            **ctx,
            "referenceDate": rt.request.get("referenceDate", ctx["today"]),
        }
    }


async def metadata(rt: DraftRuntime, state: DraftState) -> JSON:
    items = []
    if "images" in rt.request:
        if rt.deps.image_store is None:
            raise SemanticError(502, "image_configuration")
        items = await read_verified_metadata(
            rt.deps.image_store, state["user"]["id"], rt.request["images"]
        )
    if (
        rt.request["action"] == "commit"
        and state["context"]["referenceDate"] > state["context"]["today"]
    ):
        raise SemanticError(400, "invalid_request")
    return {
        "images": items,
        "digest": input_hash_v4(
            rt.request,
            [{"path": i.path, "generation": i.generation} for i in items]
            if items
            else None,
        ),
    }


async def lookup(rt: DraftRuntime, state: DraftState) -> JSON:
    saved = await rt.adapter.lookup_completed_v3(
        rt.request["requestId"], state["digest"]
    )
    return (
        {
            "result": {
                "status": "created",
                "requestId": rt.request["requestId"],
                **saved,
                "metadata": rt.metadata(),
            }
        }
        if saved
        else {}
    )


async def quota(rt: DraftRuntime, state: DraftState) -> JSON:
    if state["context"]["referenceDate"] > state["context"]["today"]:
        raise SemanticError(400, "invalid_request")
    if not await rt.adapter.consume_quota():
        raise SemanticError(429, "quota_exceeded")
    return {}


async def extract(rt: DraftRuntime, state: DraftState) -> JSON:
    if rt.deps.extract_drafts is None:
        raise SemanticError(502, "provider_configuration")
    images = []
    if "images" in rt.request:
        assert rt.deps.image_store is not None
        images = [
            {"mimeType": mime, "data": data}
            for mime, data in await download_verified(
                rt.deps.image_store, state["images"]
            )
        ]
    drafts = [
        normalize_draft(d, state["context"], client=True)
        for d in rt.request.get("drafts", [])
    ]
    originals = {d["draftId"]: d for d in drafts}
    # Only client draft fields go back to the model, never trusted status/issues.
    drafts = [
        {k: v for k, v in d.items() if k not in ("status", "issues", "updated")}
        for d in drafts
    ]
    payload = {
        "mode": "revise" if rt.request["action"] == "revise" else "image",
        "text": rt.request.get("text", ""),
        "history": rt.request.get("history", []),
        "images": images,
        "drafts": drafts,
    }
    if rt.history_tool is not None and hasattr(rt.deps.extract_drafts, "with_tool"):
        extraction = await rt.deps.extract_drafts.with_tool(
            payload, state["context"], rt.history_tool
        )
    else:
        extraction = await rt.deps.extract_drafts(payload, state["context"])
    try:
        raw = parse_raw_extraction(extraction["raw"], len(images))
    except (KeyError, TypeError, ValueError):
        raise SemanticError(502, "provider_invalid") from None
    return {"extraction": extraction, "raw": raw, "originals": originals}


def reject(rt: DraftRuntime, code: str, field: str = "drafts") -> JSON:
    return {
        "result": {
            "status": "rejected",
            "requestId": rt.request["requestId"],
            "issues": [{"field": field, "code": code}],
        }
    }


async def validate(rt: DraftRuntime, state: DraftState) -> JSON:
    ctx = state["context"]
    if rt.request["action"] == "commit":
        failures = [
            {"draftId": d["draftId"], "issues": issues}
            for d in rt.request["drafts"]
            if (issues := draft_issues(d, ctx, commit=True))
        ]
        if failures:
            result = reject(rt, "invalid")
            result["result"]["draftIssues"] = failures
            return result
        return {"expenses": [expense_from_draft(d, ctx) for d in rt.request["drafts"]]}
    raw = state["raw"]
    if raw.get("intent") == "reply":
        if not (rt.request.get("text") or rt.request.get("history")):
            return reject(rt, "not_a_receipt", "images")
        return {
            "result": {
                "status": "reply",
                "requestId": rt.request["requestId"],
                "reply": raw["reply"],
                "metadata": rt.metadata(state["extraction"]),
            }
        }
    if not raw["drafts"]:
        return (
            reject(rt, "not_a_receipt", "images")
            if state["images"]
            and set(raw["nonReceiptImages"]) == set(range(len(state["images"])))
            else reject(rt, "missing")
        )
    if len(raw["drafts"]) > 20:
        return reject(rt, "too_many_drafts")
    historical = None
    using_history = rt.history_tool is not None and history_applies(
        [text_extraction(r) for r in raw["drafts"]],
        rt.request,
        rt.history_tool.queries,
    )
    if using_history:
        assert rt.history_tool is not None
        selected = [selected_receipt(r, rt.request, ctx)[0] for r in raw["drafts"]]
        items, historical = prepare_history(
            [text_extraction(r) for r in selected],
            rt.history_tool.rows,
            ctx,
            rt.request,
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
        if rt.request["action"] == "analyze" or using_history:
            r, trusted, custom = selected_receipt(r, rt.request, ctx, historical)
            if not trusted:
                return reject(rt, "invalid", "history")
            force_drafts = force_drafts or custom
        selected_raw.append(r)
        if (
            rt.request["action"] == "revise"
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
        if rt.request["action"] == "revise":
            original = originals.get(d["draftId"])
            if original and "mergedFrom" in original:
                d["mergedFrom"] = original["mergedFrom"]
            if original is None or any(
                d.get(k) != original.get(k) for k in (*DRAFT_FIELDS, "originalAmount")
            ):
                d["updated"] = True
        drafts.append(d)
    if historical is not None and not historical_confirmed(rt.request, ctx, historical):
        return {
            "result": clarification_result(
                {
                    "issues": [{"field": "shares", "code": "custom_required"}],
                    "splitContext": historical,
                },
                rt.request,
                ctx,
            )
        }
    if (rt.request["action"] == "analyze" or using_history) and not force_drafts:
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
            return {"result": clarification_result(validation, rt.request, ctx)}
    if (
        rt.request["action"] == "analyze"
        and not force_drafts
        and len(drafts) == 1
        and drafts[0]["status"] == "complete"
    ):
        return {"expenses": [expense_from_draft(drafts[0], ctx)]}
    return {
        "result": {
            "status": "drafts",
            "requestId": rt.request["requestId"],
            "drafts": drafts,
            "reason": "multiple" if len(drafts) > 1 else "incomplete",
            "metadata": rt.metadata(state["extraction"]),
        }
    }


async def persist(rt: DraftRuntime, state: DraftState) -> JSON:
    if rt.on_persisting:
        await rt.on_persisting(
            {"status": "persisting", "requestId": rt.request["requestId"]}
        )
    try:
        if rt.request["action"] == "commit":
            saved = await rt.adapter.persist_expenses(
                rt.request["requestId"], state["digest"], state["expenses"]
            )
        else:
            single = await rt.adapter.persist_expense(
                rt.request["requestId"], state["digest"], state["expenses"][0]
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
            "requestId": rt.request["requestId"],
            **saved,
            "metadata": rt.metadata(state.get("extraction")),
        }
    }


async def emit(rt: DraftRuntime, state: DraftState) -> JSON:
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
