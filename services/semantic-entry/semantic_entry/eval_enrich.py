"""Offline fixture evaluation for text enrichment, normalization, and clarification."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .clarification import clarification_result
from .contracts import JSON, parse_request
from .enrich import enrich_extraction
from .normalize import normalize_extraction
from .prompt import PROMPT_VERSION

REQUIRED_VALID_FIELDS = ("amount", "scope", "ts", "payer_email", "shares_json")


def _validate_options(runs: int, max_calls: int, count: int) -> None:
    if (
        type(runs) is not int
        or runs < 1
        or type(max_calls) is not int
        or not 1 <= max_calls <= 120
        or count * runs > max_calls
    ):
        raise ValueError(
            "Evaluation requires fixture/live mode and at most 120 observations/calls"
        )


def _exact_match(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and set(expected.keys()) == set(actual.keys())
            and all(_exact_match(v, actual[k]) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(_exact_match(e, a) for e, a in zip(expected, actual, strict=True))
        )
    return type(expected) is type(actual) and expected == actual


def _issue_keys(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    return sorted(f"{i['field']}:{i['code']}" for i in items)


def _validate_cases(cases: list[JSON]) -> None:
    if not isinstance(cases, list) or not cases:
        raise ValueError("Enrich evaluation cases must be a non-empty list")
    ids: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("Invalid enrich case entry")
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError("Enrich case missing id")
        if case_id in ids:
            raise ValueError(f"Duplicate enrich case id: {case_id}")
        ids.add(case_id)
        if (
            not isinstance(case.get("text"), str)
            or not case["text"].strip()
            or not isinstance(case.get("context"), dict)
            or "raw" not in case
            or not isinstance(case.get("expected"), dict)
        ):
            raise ValueError(f"Enrich case missing required fields: {case_id}")
        expected = case["expected"]
        status = expected.get("status")
        if status == "valid":
            fields = expected.get("fields")
            if not isinstance(fields, dict) or not all(
                k in fields for k in REQUIRED_VALID_FIELDS
            ):
                raise ValueError(
                    f"Valid enrich case missing required fields: {case_id}"
                )
        elif status == "needs_input":
            issues = expected.get("issues")
            contains = expected.get("questionContains")
            if (
                not isinstance(issues, list)
                or not issues
                or any(
                    not isinstance(i, dict)
                    or not isinstance(i.get("field"), str)
                    or not isinstance(i.get("code"), str)
                    for i in issues
                )
                or not isinstance(contains, list)
                or not contains
                or any(not isinstance(s, str) or not s for s in contains)
            ):
                raise ValueError(
                    f"needs_input enrich case missing issues or questionContains: {case_id}"
                )
        elif status == "rejected":
            issues = expected.get("issues")
            if not isinstance(issues, list) or any(
                not isinstance(i, dict)
                or not isinstance(i.get("field"), str)
                or not isinstance(i.get("code"), str)
                for i in issues
            ):
                raise ValueError(f"rejected enrich case missing issues: {case_id}")
        else:
            raise ValueError(f"Invalid enrich expectation status: {case_id}")


def enrich_result(case: JSON) -> JSON:
    """Run parse_request -> enrich_extraction -> normalize_extraction -> clarification_result."""
    req_payload: JSON = {
        "requestId": "00000000-0000-4000-8000-000000000000",
        "text": case["text"],
        "history": case.get("history", []),
    }
    if case["context"].get("referenceDate"):
        req_payload["referenceDate"] = case["context"]["referenceDate"]
    request = parse_request(req_payload)
    raw = case["raw"]
    enriched = (
        enrich_extraction(raw, request["text"], case["context"], request.get("history"))
        if isinstance(raw, dict)
        else raw
    )
    validation: JSON = normalize_extraction(enriched, case["context"])
    if validation["status"] == "rejected":
        validation = {**validation, "extraction": enriched}
        return clarification_result(validation, request, case["context"])
    return validation


def enrich_matches(expected: JSON, actual: JSON) -> bool:
    if not isinstance(actual, dict) or actual.get("status") != expected["status"]:
        return False
    if expected["status"] == "valid":
        expense = actual.get("expense")
        return isinstance(expense, dict) and all(
            k in expense and _exact_match(v, expense[k])
            for k, v in expected["fields"].items()
        )
    if _issue_keys(expected["issues"]) != _issue_keys(actual.get("issues")):
        return False
    if expected["status"] == "needs_input":
        if "purpose" in expected and actual.get("purpose") != expected["purpose"]:
            return False
        question = actual.get("question")
        if not isinstance(question, str):
            return False
        if not all(part in question for part in expected.get("questionContains", [])):
            return False
        if any(part in question for part in expected.get("questionExcludes", [])):
            return False
    return True


def run_enrich_evaluation(
    cases: list[JSON], runs: int = 1, max_calls: int = 120
) -> JSON:
    _validate_cases(cases)
    _validate_options(runs, max_calls, len(cases))
    observations = []
    for case in cases:
        expected = case["expected"]
        for run in range(1, runs + 1):
            error = None
            try:
                result = enrich_result(case)
                passed = enrich_matches(expected, result)
            except Exception as exc:
                error = repr(exc)
                result = {"status": "error", "error": error}
                passed = False
            obs: JSON = {
                "id": case["id"],
                "group": case.get("group", "enrich"),
                "run": run,
                "result": result,
                "passed": passed,
            }
            if error is not None:
                obs["error"] = error
            observations.append(obs)
    return {
        "observations": observations,
        "paidCalls": 0,
        "summary": {
            "observations": len(observations),
            "passed": sum(o["passed"] for o in observations),
            "failures": sum(not o["passed"] for o in observations),
        },
    }


def load_enrich_cases(root: Path | None = None) -> tuple[Path, bytes, list[JSON]]:
    base = root or Path(__file__).resolve().parent.parent
    path = base / "evals/enrich-cases.json"
    case_bytes = path.read_bytes()
    return path, case_bytes, json.loads(case_bytes)


async def run_enrich_suite(
    mode: str, runs: int, max_calls: int, out: Path | None = None
) -> JSON:
    if mode != "fixture":
        raise ValueError("Enrich suite only supports fixture mode")
    root = (await asyncio.to_thread(Path(__file__).resolve)).parent.parent
    path, case_bytes, cases = load_enrich_cases(root)
    result = run_enrich_evaluation(cases, runs, max_calls)
    now = datetime.now(UTC).isoformat()
    target = out or path.parent / "runs" / now.replace(":", "-")
    manifest = {
        "mode": "fixture",
        "caseSuite": "enrich",
        "caseFile": path.name,
        "caseHash": hashlib.sha256(case_bytes).hexdigest(),
        "runs": runs,
        "maxCalls": max_calls,
        "paidCalls": 0,
        "promptVersion": PROMPT_VERSION,
        "model": "fixture",
        "methodology": "Synthetic text enrichment, normalization, and clarification gate checks only; no model quality measurement or persistence.",
    }
    target.mkdir(parents=True, exist_ok=True)
    for name, data in (
        ("manifest", manifest),
        ("summary", result["summary"]),
        ("observations", result["observations"]),
    ):
        (target / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
    print(
        json.dumps(
            {
                "out": str(target),
                "caseIds": len(cases),
                **result["summary"],
                "paidCalls": 0,
            }
        )
    )
    return result


async def enrich_main(args: argparse.Namespace) -> None:
    result = await run_enrich_suite(
        args.mode,
        getattr(args, "runs", 3),
        getattr(args, "max_calls", 120),
        getattr(args, "out", None),
    )
    if result["summary"]["failures"]:
        raise SystemExit(1)
