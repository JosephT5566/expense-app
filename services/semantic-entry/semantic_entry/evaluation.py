"""Bounded synthetic/live evaluation; never creates expenses or accesses Supabase."""

import argparse
import asyncio
import hashlib
import importlib.metadata
import inspect
import json
import math
import os
import platform
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from .clarification import clarification_result
from .contracts import JSON, parse_request
from .drafts import expense_from_draft, normalize_draft, parse_raw_extraction
from .enrich import enrich_extraction
from .eval_enrich import enrich_main, run_enrich_suite
from .graph import conversation_payload
from .history_tool import HistoryTool, references_history
from .normalize import normalize_extraction
from .prompt import PROMPT_VERSION, RECEIPT_PROMPT_VERSION
from .provider import DEFAULT_MODEL
from .scheduled_tool import ScheduledExpenseTool

COMMON = ("note", "amount", "currency", "scope", "category_id")
DERIVED = ("ts", "payer_email", "shares_json", "is_settled")


class CallBudgetExceededError(RuntimeError):
    """Raised before a model call when the evaluation call cap would be exceeded."""


def score_case(
    expected: JSON, raw: Any, result: JSON, *, semantic_rejection: bool = False
) -> JSON:
    r = raw if isinstance(raw, dict) else {}
    amount = r.get("amount")
    baseline = (
        isinstance(r.get("note"), str)
        and bool(r["note"].strip())
        and isinstance(amount, (int, float))
        and not isinstance(amount, bool)
        and math.isfinite(amount)
        and amount > 0
    )
    proposal = {**r, "category_id": r.get("categoryId")}
    actual = result["expense"] if result["status"] == "valid" else {}
    fields = expected["fields"] if expected["status"] == "valid" else {}
    note_keywords = expected.get("noteContains", [])
    common = [k for k in COMMON if k in fields or (k == "note" and note_keywords)]
    derived = [k for k in DERIVED if k in fields]

    def issues(items: list[JSON]) -> list[str]:
        return sorted(f"{i['field']}:{i['code']}" for i in items)

    def matches(values: JSON, key: str) -> bool:
        if key == "note" and note_keywords:
            note = values.get("note")
            return isinstance(note, str) and all(word in note for word in note_keywords)
        return key in values and values[key] == fields[key]

    return {
        "expectedEligible": expected["status"] == "valid",
        "baselineEligible": baseline,
        "harnessEligible": result["status"] == "valid",
        "baselineFields": sum(matches(proposal, k) for k in common),
        "harnessFields": sum(matches(actual, k) for k in common),
        "commonFields": len(common),
        "derivedFields": sum(k in actual and actual[k] == fields[k] for k in derived),
        "derivedTotal": len(derived),
        "rejectionCorrect": expected["status"] == "rejected"
        and result["status"] == "rejected"
        and (
            set(issues(expected["issues"])) <= set(issues(result["issues"]))
            if semantic_rejection
            else issues(expected["issues"]) == issues(result["issues"])
        ),
        "inputTokens": None,
        "outputTokens": None,
        "elapsedMs": None,
    }


def metric(n: int, d: int) -> JSON:
    return {"numerator": n, "denominator": d, "value": n / d if d else None}


def summarize(scores: list[JSON]) -> JSON:
    quality = [s for s in scores if not s.get("error")]
    eligible = sum(s["expectedEligible"] for s in quality)

    def evaluate(key: str, field: str) -> JSON:
        predicted = [s for s in quality if s[key]]
        tp = sum(s["expectedEligible"] for s in predicted)
        return {
            "precision": metric(tp, len(predicted)),
            "recall": metric(tp, eligible),
            "fieldAccuracy": metric(
                sum(s[field] for s in quality), sum(s["commonFields"] for s in quality)
            ),
        }

    replies = [s for s in quality if "replyCorrect" in s]
    scheduled = [s for s in quality if "scheduledCorrect" in s]
    rejected = [
        s
        for s in quality
        if not s["expectedEligible"]
        and "replyCorrect" not in s
        and "scheduledCorrect" not in s
    ]
    invalid = [s for s in rejected if s["baselineEligible"]]

    def usage(key: str) -> int | None:
        return (
            sum(s[key] for s in scores)
            if all(s[key] is not None for s in scores)
            else None
        )

    times = sorted(s["elapsedMs"] for s in scores if s["elapsedMs"] is not None)

    def percentile(p: float) -> float | None:
        return times[max(0, math.ceil(p * len(times)) - 1)] if times else None

    return {
        "observations": len(scores),
        "qualityObservations": len(quality),
        "failures": len(scores) - len(quality),
        "baseline": evaluate("baselineEligible", "baselineFields"),
        "harness": evaluate("harnessEligible", "harnessFields"),
        "derivedFieldAccuracy": metric(
            sum(s["derivedFields"] for s in quality),
            sum(s["derivedTotal"] for s in quality),
        ),
        **(
            {
                "replyCorrect": metric(
                    sum(s["replyCorrect"] for s in replies), len(replies)
                )
            }
            if replies
            else {}
        ),
        **(
            {
                "scheduledCorrect": metric(
                    sum(s["scheduledCorrect"] for s in scheduled), len(scheduled)
                )
            }
            if scheduled
            else {}
        ),
        "rejectionCorrect": metric(
            sum(s["rejectionCorrect"] for s in rejected), len(rejected)
        ),
        "invalidPayloadBlocked": metric(
            sum(not s["harnessEligible"] for s in invalid), len(invalid)
        ),
        "usage": {
            "inputTokens": usage("inputTokens"),
            "outputTokens": usage("outputTokens"),
            "knownInputObservations": sum(s["inputTokens"] is not None for s in scores),
            "knownOutputObservations": sum(
                s["outputTokens"] is not None for s in scores
            ),
        },
        "latency": {
            "samples": len(times),
            "p50Ms": percentile(0.5),
            "p95Ms": percentile(0.95),
        },
    }


def estimate_cost(usage: JSON, pricing: JSON) -> float | None:
    for key in ("inputUsdPerMillion", "outputUsdPerMillion"):
        value = pricing[key]
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("Invalid pricing")
    if any(
        v is None
        for v in (
            usage["inputTokens"],
            usage["outputTokens"],
            pricing["inputUsdPerMillion"],
            pricing["outputUsdPerMillion"],
        )
    ):
        return None
    return (
        usage["inputTokens"] * pricing["inputUsdPerMillion"]
        + usage["outputTokens"] * pricing["outputUsdPerMillion"]
    ) / 1_000_000


def validate_options(
    mode: str,
    runs: int,
    max_calls: int,
    count: int,
    cases: list[JSON] | None = None,
) -> None:
    total_cases = len(cases) if cases is not None else count
    if (
        mode not in ("fixture", "live")
        or type(runs) is not int
        or runs < 1
        or type(max_calls) is not int
        or not 1 <= max_calls <= 120
        or total_cases * runs > max_calls
    ):
        raise ValueError(
            "Evaluation requires fixture/live mode and at most 120 observations/calls"
        )


def load_cases(mode: str) -> tuple[Path, list[JSON]]:
    if mode not in ("fixture", "live"):
        raise ValueError("Unknown evaluation mode")
    filename = "model-cases.json" if mode == "live" else "cases.json"
    path = Path(__file__).resolve().parent.parent / "evals" / filename
    return path, json.loads(path.read_text())


async def run_evaluation(
    mode: str, runs: int, max_calls: int, cases: list[JSON], provider: Any = None
) -> JSON:
    validate_options(mode, runs, max_calls, len(cases), cases=cases)
    if len({c["id"] for c in cases}) != len(cases) or any(
        not c.get("id")
        or not c.get("text")
        or not c.get("context")
        or c.get("expected", {}).get("status")
        not in ("valid", "rejected", "reply", "scheduled_created", "needs_input")
        for c in cases
    ):
        raise ValueError("Invalid evaluation cases")
    if mode == "live" and provider is None:
        raise ValueError("Live provider required")
    if mode == "live" and any(c.get("suite") != "model" for c in cases):
        raise ValueError("Live evaluation requires the model suite")
    if mode == "fixture" and any("raw" not in c for c in cases):
        raise ValueError("Fixture evaluation requires synthetic raw extractions")
    requests_by_case = []
    payloads = []
    for case in cases:
        request = parse_request(
            {
                "requestId": "00000000-0000-4000-8000-000000000000",
                "text": case["text"],
                "history": case.get("history", []),
            }
        )
        requests_by_case.append(request)
        payloads.append(
            conversation_payload(request) if request.get("history") else request["text"]
        )
    observations = []
    paid_calls = 0

    def consume_model_call() -> None:
        nonlocal paid_calls
        if paid_calls >= max_calls:
            raise CallBudgetExceededError(
                f"Evaluation model call budget exhausted ({paid_calls}/{max_calls} calls)"
            )
        paid_calls += 1

    has_with_tool = (
        provider is not None
        and not isinstance(provider, Mock)
        and callable(getattr(provider, "with_tool", None))
    )
    with_tool_accepts_hook = (
        has_with_tool
        and "on_model_call" in inspect.signature(provider.with_tool).parameters
    )

    for case, request, payload in zip(cases, requests_by_case, payloads, strict=True):
        for run in range(1, runs + 1):
            start = time.monotonic()
            raw = case.get("raw")
            extracted: JSON = {}
            error = None
            try:
                if mode == "live":
                    if has_with_tool:
                        owner_email = case["context"]["currentUserEmail"]

                        async def mock_persist(
                            schedule: JSON, _owner: str = owner_email
                        ) -> JSON:
                            return {
                                "scheduledExpense": {
                                    "id": "00000000-0000-4000-8000-000000000001",
                                    "owner_email": _owner,
                                    **schedule,
                                    "timezone": "Asia/Taipei",
                                    "status": "pending",
                                    "created_expense_id": None,
                                    "created_at": "2026-10-18T00:00:00Z",
                                    "updated_at": "2026-10-18T00:00:00Z",
                                },
                                "replayed": False,
                            }

                        async def mock_history() -> list[JSON]:
                            return []

                        history_tool = (
                            HistoryTool(mock_history)
                            if references_history(request)
                            else None
                        )
                        tool = ScheduledExpenseTool(
                            case["context"], mock_persist, request=request
                        )
                        if with_tool_accepts_hook:
                            candidate = await provider.with_tool(
                                payload,
                                case["context"],
                                history_tool,
                                scheduled_tool=tool,
                                on_model_call=consume_model_call,
                            )
                        else:
                            consume_model_call()
                            candidate = await provider.with_tool(
                                payload,
                                case["context"],
                                history_tool,
                                scheduled_tool=tool,
                            )
                            reported_calls = candidate.get("modelCalls")
                            extra_calls = (
                                reported_calls - 1
                                if type(reported_calls) is int and reported_calls > 1
                                else (1 if tool.calls > 0 else 0)
                            )
                            for _ in range(extra_calls):
                                consume_model_call()
                        extracted = candidate
                        if tool.written and tool.created is not None:
                            result = {
                                "status": "scheduled_created",
                                "scheduledExpense": tool.created["scheduledExpense"],
                            }
                            raw = (
                                tool.created["scheduledExpense"]
                                if case["expected"]["status"]
                                in ("scheduled_created", "needs_input")
                                else None
                            )
                        elif tool.calls > 0:
                            if not tool.trusted:
                                result = {
                                    "status": "rejected",
                                    "requestId": request["requestId"],
                                    "issues": [{"field": "history", "code": "invalid"}],
                                }
                            else:
                                validation = {
                                    "status": "rejected",
                                    "issues": tool.issues
                                    or [{"field": "extraction", "code": "invalid"}],
                                    "splitContext": tool.split_context,
                                    "extraction": tool.values,
                                }
                                result = clarification_result(
                                    validation, request, case["context"], scheduled=True
                                )
                            raw = None
                        else:
                            if candidate.get("extractionSchemaInvalid"):
                                raise ValueError("Invalid extraction")
                            raw = extracted["raw"]
                            enriched = (
                                enrich_extraction(
                                    raw,
                                    case["text"],
                                    case["context"],
                                    case.get("history"),
                                )
                                if isinstance(raw, dict)
                                else raw
                            )
                            result = (
                                {"status": "reply"}
                                if extracted.get("intent") == "reply"
                                else normalize_extraction(enriched, case["context"])
                            )
                    else:
                        consume_model_call()
                        candidate = await provider(payload, case["context"])
                        if candidate.get("extractionSchemaInvalid"):
                            raise ValueError("Invalid extraction")
                        extracted = candidate
                        raw = extracted["raw"]
                        enriched = (
                            enrich_extraction(
                                raw, case["text"], case["context"], case.get("history")
                            )
                            if isinstance(raw, dict)
                            else raw
                        )
                        result = (
                            {"status": "reply"}
                            if extracted.get("intent") == "reply"
                            else normalize_extraction(enriched, case["context"])
                        )
                else:
                    enriched = (
                        enrich_extraction(
                            raw, case["text"], case["context"], case.get("history")
                        )
                        if isinstance(raw, dict)
                        else raw
                    )
                    result = (
                        {"status": "reply"}
                        if extracted.get("intent") == "reply"
                        else normalize_extraction(enriched, case["context"])
                    )
            except CallBudgetExceededError:
                raise
            except Exception:
                error = "provider_error"
                raw = None
                result = {"status": "rejected", "issues": []}
            if case["expected"]["status"] in ("scheduled_created", "needs_input"):
                expected = case["expected"]
                if expected["status"] == "scheduled_created":
                    row = result.get("scheduledExpense") or {}
                    expected_fields = expected.get("fields", {})
                    note_words = expected.get("noteContains", [])
                    matched = (
                        result["status"] == "scheduled_created"
                        and all(row.get(k) == v for k, v in expected_fields.items())
                        and (
                            not note_words
                            or (
                                isinstance(row.get("note"), str)
                                and all(w in row["note"] for w in note_words)
                            )
                        )
                    )
                else:
                    actual_issues = {
                        f"{i['field']}:{i['code']}" for i in result.get("issues", [])
                    }
                    expected_issues = {
                        f"{i['field']}:{i['code']}" for i in expected.get("issues", [])
                    }
                    matched = (
                        result["status"] == "needs_input"
                        and expected_issues <= actual_issues
                    )
                score = {
                    "expectedEligible": False,
                    "baselineEligible": False,
                    "harnessEligible": False,
                    "baselineFields": 0,
                    "harnessFields": 0,
                    "commonFields": 0,
                    "derivedFields": 0,
                    "derivedTotal": 0,
                    "rejectionCorrect": False,
                    "scheduledCorrect": matched,
                    "inputTokens": extracted.get("inputTokens"),
                    "outputTokens": extracted.get("outputTokens"),
                    "elapsedMs": (time.monotonic() - start) * 1000,
                }
            else:
                score = {
                    **score_case(
                        case["expected"], raw, result, semantic_rejection=mode == "live"
                    ),
                    "inputTokens": extracted.get("inputTokens"),
                    "outputTokens": extracted.get("outputTokens"),
                    "elapsedMs": (time.monotonic() - start) * 1000,
                }
            if case["expected"]["status"] == "reply":
                score["replyCorrect"] = result["status"] == "reply" and all(
                    any(term in extracted["reply"] for term in group)
                    for group in case["expected"]["replyContainsAnyPerGroup"]
                )
            if error:
                score["error"] = error
            observations.append(
                {
                    "id": case["id"],
                    "group": case["group"],
                    "run": run,
                    "raw": raw,
                    "result": result,
                    "score": score,
                }
            )
    return {
        "observations": observations,
        "paidCalls": paid_calls,
        "summary": summarize([o["score"] for o in observations]),
    }


def receipt_result(case: JSON) -> JSON:
    """Exercise the receipt normalizer/gate without any provider or persistence."""
    raw = parse_raw_extraction(case["raw"], case["imageCount"])
    items = raw["drafts"]
    if not items or len(items) > 20:
        field, code = (
            ("drafts", "too_many_drafts")
            if len(items) > 20
            else ("images", "not_a_receipt")
            if case["imageCount"]
            and set(raw["nonReceiptImages"]) == set(range(case["imageCount"]))
            else ("drafts", "missing")
        )
        return {"status": "rejected", "issues": [{"field": field, "code": code}]}
    drafts = [normalize_draft(d, case["context"]) for d in items]
    return {
        "status": "created"
        if len(drafts) == 1 and drafts[0]["status"] == "complete"
        else "drafts",
        "drafts": [
            {
                "status": d["status"],
                "issues": d["issues"],
                "values": {
                    k: d[k]["value"]
                    for k in (
                        "note",
                        "amount",
                        "currency",
                        "date",
                        "categoryId",
                        "scope",
                        "payerEmail",
                        "splitMemberEmails",
                    )
                },
                "dateDefaulted": d["date"]["defaulted"],
                "originalAmount": d.get("originalAmount"),
                "expense": expense_from_draft(d, case["context"])
                if d["status"] == "complete"
                else None,
            }
            for d in drafts
        ],
    }


def receipt_matches(expected: object, actual: object) -> bool:
    """Listed fields are exact; lists (including issues) must match in full."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and receipt_matches(v, actual[k]) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(
                receipt_matches(e, a) for e, a in zip(expected, actual, strict=True)
            )
        )
    return type(expected) is type(actual) and expected == actual


def run_receipt_evaluation(
    cases: list[JSON], runs: int = 1, max_calls: int = 120
) -> JSON:
    validate_options("fixture", runs, max_calls, len(cases))
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Invalid receipt cases")
    observations = []
    for case in cases:
        expected = case["expected"]
        if expected.get("status") not in ("created", "drafts", "rejected"):
            raise ValueError("Invalid receipt expectation")
        if expected["status"] != "rejected" and (
            not expected.get("drafts")
            or any(
                d.get("status") not in ("complete", "incomplete") or "issues" not in d
                for d in expected["drafts"]
            )
        ):
            raise ValueError("Missing draft expectations")
        for run in range(1, runs + 1):
            result = receipt_result(case)
            observations.append(
                {
                    "id": case["id"],
                    "run": run,
                    "result": result,
                    "passed": receipt_matches(expected, result),
                }
            )
    return {
        "observations": observations,
        "paidCalls": 0,
        "summary": {
            "observations": len(observations),
            "passed": sum(o["passed"] for o in observations),
            "failures": sum(not o["passed"] for o in observations),
        },
    }


async def receipt_main(args: argparse.Namespace) -> None:
    if args.mode != "fixture":
        raise ValueError("Receipt suite only supports fixture mode")
    root = (await asyncio.to_thread(Path(__file__).resolve)).parent.parent
    path = root / "evals/receipt-cases.json"
    case_bytes = path.read_bytes()
    cases = json.loads(case_bytes)
    result = run_receipt_evaluation(cases, args.runs, args.max_calls)
    now = datetime.now(UTC).isoformat()
    out = args.out or path.parent / "runs" / now.replace(":", "-")
    manifest = {
        "mode": "fixture",
        "caseSuite": "receipt",
        "caseFile": path.name,
        "caseHash": hashlib.sha256(case_bytes).hexdigest(),
        "runs": args.runs,
        "maxCalls": args.max_calls,
        "paidCalls": 0,
        "promptVersion": RECEIPT_PROMPT_VERSION,
        "model": "fixture",
        "methodology": "Synthetic raw receipt normalization and gate checks only; no model quality measurement or persistence.",
    }
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (
        ("manifest", manifest),
        ("summary", result["summary"]),
        ("observations", result["observations"]),
    ):
        (out / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
    print(
        json.dumps(
            {
                "out": str(out),
                "caseIds": len(cases),
                **result["summary"],
                "paidCalls": 0,
            }
        )
    )
    if result["summary"]["failures"]:
        raise SystemExit(1)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fixture", "live"), default="fixture")
    parser.add_argument("--suite", choices=("receipt", "enrich"))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--max-calls", type=int, default=120)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.suite == "receipt":
        await receipt_main(args)
        return
    if args.suite == "enrich":
        await enrich_main(args)
        return
    root = (await asyncio.to_thread(Path(__file__).resolve)).parent.parent
    case_path, cases = load_cases(args.mode)
    case_text = case_path.read_text()
    validate_options(args.mode, args.runs, args.max_calls, len(cases), cases=cases)

    def price(name: str) -> float | None:
        return float(os.environ[name]) if os.environ.get(name) else None

    pricing = {
        "inputUsdPerMillion": price("SEMANTIC_INPUT_USD_PER_MILLION"),
        "outputUsdPerMillion": price("SEMANTIC_OUTPUT_USD_PER_MILLION"),
        "source": os.environ.get("SEMANTIC_PRICING_SOURCE"),
        "asOf": os.environ.get("SEMANTIC_PRICING_AS_OF"),
    }
    if (
        pricing["inputUsdPerMillion"] is not None
        or pricing["outputUsdPerMillion"] is not None
    ) and (not pricing["source"] or not pricing["asOf"]):
        raise ValueError("Record pricing source and date")
    estimate_cost({"inputTokens": None, "outputTokens": None}, pricing)
    if args.mode == "fixture":
        result = await run_evaluation(args.mode, args.runs, args.max_calls, cases)
    else:
        import httpx

        from .provider import Provider

        if not os.environ.get("GEMINI_API_KEY"):
            raise ValueError("Live evaluation requires GEMINI_API_KEY")
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(retries=0)
        ) as client:
            provider = Provider(
                client,
                os.environ["GEMINI_API_KEY"],
                os.environ.get("SEMANTIC_MODEL", DEFAULT_MODEL),
                gateway_url=os.environ.get("SEMANTIC_AI_GATEWAY_URL", ""),
                gateway_token=os.environ.get("CF_AIG_TOKEN", ""),
            )
            result = await run_evaluation(
                args.mode, args.runs, args.max_calls, cases, provider
            )
    now = datetime.now(UTC).isoformat()
    manifest = {
        "mode": args.mode,
        "runs": args.runs,
        "maxCalls": args.max_calls,
        "gitSha": (
            await asyncio.to_thread(
                subprocess.check_output,
                ["git", "rev-parse", "HEAD"],
                cwd=root,
                text=True,
            )
        ).strip(),
        "caseSuite": "model" if args.mode == "live" else "normalizer",
        "caseFile": case_path.name,
        "caseHashMethod": "SHA-256 of the selected UTF-8 JSON file bytes",
        "rejectionScoring": "required issue subset"
        if args.mode == "live"
        else "exact issues",
        "caseHash": hashlib.sha256(case_text.encode()).hexdigest(),
        "date": now,
        "python": platform.python_version(),
        "versions": {
            p: importlib.metadata.version(p)
            for p in ("httpx", "langgraph", "starlette", "uvicorn")
        },
        "promptVersion": PROMPT_VERSION,
        "model": os.environ.get("SEMANTIC_MODEL", DEFAULT_MODEL)
        if args.mode == "live"
        else "fixture",
        "paidCalls": result["paidCalls"],
        "pricing": pricing,
        "estimatedCostUsd": estimate_cost(result["summary"]["usage"], pricing),
        "costNote": "Recorded pricing assumptions only; unknown usage or price stays null. Estimates are not bills.",
        "methodology": "Both projections share the same raw output and five common fields. Baseline requires nonempty note and positive finite amount. Derived fields are harness-only. Provider failures excluded from quality denominators. Fixture runs only test synthetic normalizer outputs and do not measure model quality. Live runs use separate natural-language model cases, runtime-bounded conversation payloads, and required semantic issue subsets for rejected cases; additional missing fields are allowed. Valid cases require the listed exact normalized fields, except notes use all listed noteContains substrings to allow harmless wording differences; reply cases require reply intent and one substring from each expected group. Substring checks do not establish semantic quality.",
    }
    out = args.out or root / "evals/runs" / now.replace(":", "-")
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (
        ("manifest", manifest),
        ("summary", result["summary"]),
        ("observations", result["observations"]),
    ):
        (out / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
    print(
        json.dumps(
            {
                "out": str(out),
                "caseIds": len(cases),
                "observations": len(result["observations"]),
                "paidCalls": result["paidCalls"],
                "failures": result["summary"]["failures"],
            }
        )
    )
    enrich_failures = 0
    if args.mode == "fixture":
        enrich_result = await run_enrich_suite(
            args.mode, args.runs, args.max_calls, out / "enrich"
        )
        enrich_failures = enrich_result["summary"]["failures"]
    if result["summary"]["failures"] or enrich_failures:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
