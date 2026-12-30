"""Langfuse Dataset sync, Experiment runner, and advisory PR comment CLI.

Reuses the bounded live text evaluation logic from ``semantic_entry.evaluation``
without touching Supabase, LangGraph, or fixture CI paths.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeGuard

from langfuse import Evaluation, Langfuse
from langfuse.api.commons.errors.not_found_error import NotFoundError
from langfuse.api.commons.types.dataset_status import DatasetStatus
from langfuse.api.core.api_error import ApiError

from .contracts import JSON, UUID, date_only, parse_request
from .evaluation import (
    COMMON,
    DERIVED,
    estimate_cost,
    load_cases,
    run_evaluation,
    summarize,
    validate_options,
)
from .prompt import PROMPT_VERSION
from .provider import DEFAULT_MODEL

DEFAULT_DATASET_NAME = "semantic-entry-model-cases"
COMMENT_MARKER = "<!-- semantic-entry-live-eval -->"
DEFAULT_BASELINE_LOOKBACK_DAYS = 180
MAX_BASELINE_PAGES = 20

RATIO_METRICS = (
    ("fieldAccuracy", "Field Accuracy (harness)"),
    ("derivedFieldAccuracy", "Derived Field Accuracy"),
    ("rejectionCorrect", "Rejection Correct"),
    ("invalidPayloadBlocked", "Invalid Payload Blocked"),
    ("replyCorrect", "Reply Correct"),
    ("scheduledCorrect", "Scheduled Correct"),
)

LATENCY_METRICS = (
    ("p50Ms", "Latency p50 (ms)"),
    ("p95Ms", "Latency p95 (ms)"),
)

USAGE_METRICS = (
    ("inputTokens", "Input Tokens"),
    ("outputTokens", "Output Tokens"),
    ("estimatedCostUsd", "Estimated Cost (USD)"),
)

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConfigError(ValueError):
    """Raised when required runtime configuration is missing or invalid."""


def deterministic_item_id(dataset_name: str, case_id: str) -> str:
    return f"{dataset_name}-{case_id}"


def load_model_cases() -> tuple[Path, list[JSON], str]:
    path, cases = load_cases("live")
    case_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, cases, case_hash


def parse_pricing_from_env(env: Mapping[str, str]) -> JSON:
    def price(name: str) -> float | None:
        raw = env.get(name, "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid numeric pricing value for {name}") from exc

    pricing: JSON = {
        "inputUsdPerMillion": price("SEMANTIC_INPUT_USD_PER_MILLION"),
        "outputUsdPerMillion": price("SEMANTIC_OUTPUT_USD_PER_MILLION"),
        "source": env.get("SEMANTIC_PRICING_SOURCE", "").strip() or None,
        "asOf": env.get("SEMANTIC_PRICING_AS_OF", "").strip() or None,
    }
    if (
        pricing["inputUsdPerMillion"] is not None
        or pricing["outputUsdPerMillion"] is not None
    ) and (not pricing["source"] or not pricing["asOf"]):
        raise ValueError("Record pricing source and date")
    estimate_cost({"inputTokens": None, "outputTokens": None}, pricing)
    return pricing


def require_env_config(
    env: Mapping[str, str], *, require_gemini: bool = False
) -> dict[str, str]:
    required = ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"]
    if require_gemini:
        required.insert(0, "GEMINI_API_KEY")
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise ConfigError(
            f"Missing required environment variables: {', '.join(missing)}"
        )
    config = {name: env[name].strip() for name in required}
    base_url = env.get("LANGFUSE_BASE_URL", "").strip()
    if base_url:
        config["LANGFUSE_BASE_URL"] = base_url
    return config


def build_langfuse_client(
    env: Mapping[str, str], *, require_gemini: bool = False
) -> Langfuse:
    config = require_env_config(env, require_gemini=require_gemini)
    kwargs: dict[str, Any] = {
        "public_key": config["LANGFUSE_PUBLIC_KEY"],
        "secret_key": config["LANGFUSE_SECRET_KEY"],
    }
    if "LANGFUSE_BASE_URL" in config:
        kwargs["base_url"] = config["LANGFUSE_BASE_URL"]
    return Langfuse(**kwargs)


def _case_to_dataset_input(case: JSON) -> JSON:
    payload: JSON = {
        "id": case["id"],
        "text": case["text"],
        "context": case["context"],
        "group": case["group"],
        "suite": case["suite"],
    }
    if "history" in case:
        payload["history"] = case["history"]
    return payload


def _status_str(status: Any) -> str:
    if isinstance(status, DatasetStatus):
        return status.value
    return str(status or "")


def _is_not_found(exc: Exception) -> bool:
    if isinstance(exc, NotFoundError):
        return True
    return isinstance(exc, ApiError) and getattr(exc, "status_code", None) == 404


def sync_dataset(
    client: Any,
    cases: list[JSON],
    case_hash: str,
    *,
    dataset_name: str = DEFAULT_DATASET_NAME,
    archive_missing: bool = True,
) -> JSON:
    """One-way sync repo cases into a Langfuse Dataset using deterministic IDs."""
    existing_items: list[Any] = []
    dataset_created = False
    try:
        dataset = client.get_dataset(dataset_name)
        existing_items = list(getattr(dataset, "items", []) or [])
    except Exception as exc:
        if not _is_not_found(exc):
            raise
        client.create_dataset(
            name=dataset_name,
            description="Synthetic live text evaluation cases synced one-way from services/semantic-entry/evals/model-cases.json",
            metadata={
                "source": "services/semantic-entry/evals/model-cases.json",
                "caseHash": case_hash,
            },
        )
        dataset_created = True

    existing_by_id = {
        str(getattr(item, "id", "")): item
        for item in existing_items
        if getattr(item, "id", None)
    }

    repo_item_ids: set[str] = set()
    reactivated_ids: list[str] = []
    for case in cases:
        item_id = deterministic_item_id(dataset_name, case["id"])
        repo_item_ids.add(item_id)
        existing = existing_by_id.get(item_id)
        if existing is not None and _status_str(getattr(existing, "status", "")) == (
            DatasetStatus.ARCHIVED.value
        ):
            reactivated_ids.append(item_id)
        client.create_dataset_item(
            dataset_name=dataset_name,
            id=item_id,
            input=_case_to_dataset_input(case),
            expected_output=case["expected"],
            metadata={
                "caseId": case["id"],
                "suite": case["suite"],
                "group": case["group"],
                "caseHash": case_hash,
            },
            status=DatasetStatus.ACTIVE,
        )

    archived_ids: list[str] = []
    already_archived_ids: list[str] = []
    stale_unarchived_ids: list[str] = []
    if archive_missing:
        for item in existing_items:
            item_id = str(getattr(item, "id", ""))
            if not item_id or item_id in repo_item_ids:
                continue
            if _status_str(getattr(item, "status", "")) == DatasetStatus.ARCHIVED.value:
                already_archived_ids.append(item_id)
                continue
            try:
                client.create_dataset_item(
                    dataset_name=dataset_name,
                    id=item_id,
                    input=getattr(item, "input", None),
                    expected_output=getattr(item, "expected_output", None),
                    metadata=getattr(item, "metadata", None),
                    status=DatasetStatus.ARCHIVED,
                )
                archived_ids.append(item_id)
            except Exception:
                stale_unarchived_ids.append(item_id)

    flush = getattr(client, "flush", None)
    if callable(flush):
        flush()

    return {
        "datasetName": dataset_name,
        "datasetCreated": dataset_created,
        "caseHash": case_hash,
        "upserted": len(cases),
        "reactivatedIds": sorted(reactivated_ids),
        "archivedIds": sorted(archived_ids),
        "alreadyArchivedIds": sorted(already_archived_ids),
        "staleUnarchivedIds": sorted(stale_unarchived_ids),
    }


def extract_metrics(summary: JSON, estimated_cost_usd: float | None = None) -> JSON:
    return {
        "fieldAccuracy": summary["harness"]["fieldAccuracy"]["value"],
        "derivedFieldAccuracy": summary["derivedFieldAccuracy"]["value"],
        "rejectionCorrect": summary["rejectionCorrect"]["value"],
        "invalidPayloadBlocked": summary["invalidPayloadBlocked"]["value"],
        "replyCorrect": summary["replyCorrect"]["value"]
        if "replyCorrect" in summary
        else None,
        "scheduledCorrect": summary["scheduledCorrect"]["value"]
        if "scheduledCorrect" in summary
        else None,
        "observations": summary["observations"],
        "qualityObservations": summary["qualityObservations"],
        "failures": summary["failures"],
        "p50Ms": summary["latency"]["p50Ms"],
        "p95Ms": summary["latency"]["p95Ms"],
        "inputTokens": summary["usage"]["inputTokens"],
        "outputTokens": summary["usage"]["outputTokens"],
        "estimatedCostUsd": estimated_cost_usd,
    }


def _ratio_comment(metric_obj: JSON | None) -> str | None:
    if not isinstance(metric_obj, dict):
        return None
    n = metric_obj.get("numerator")
    d = metric_obj.get("denominator")
    if n is None or d is None:
        return None
    return f"{n}/{d}"


def _summary_to_evaluations(
    summary: JSON, estimated_cost_usd: float | None = None
) -> list[Evaluation]:
    metrics = extract_metrics(summary, estimated_cost_usd)
    evaluations: list[Evaluation] = []

    ratio_sources: dict[str, JSON | None] = {
        "fieldAccuracy": summary["harness"]["fieldAccuracy"],
        "derivedFieldAccuracy": summary["derivedFieldAccuracy"],
        "rejectionCorrect": summary["rejectionCorrect"],
        "invalidPayloadBlocked": summary["invalidPayloadBlocked"],
        "replyCorrect": summary.get("replyCorrect"),
        "scheduledCorrect": summary.get("scheduledCorrect"),
    }
    for key, _label in RATIO_METRICS:
        value = metrics[key]
        if value is not None:
            evaluations.append(
                Evaluation(
                    name=key,
                    value=float(value),
                    comment=_ratio_comment(ratio_sources[key]),
                    data_type="NUMERIC",
                )
            )

    evaluations.append(
        Evaluation(
            name="qualityObservations",
            value=int(metrics["qualityObservations"]),
            comment=f"{metrics['qualityObservations']}/{metrics['observations']}",
            data_type="NUMERIC",
        )
    )
    evaluations.append(
        Evaluation(
            name="failures",
            value=int(metrics["failures"]),
            comment=f"{metrics['failures']}/{metrics['observations']}",
            data_type="NUMERIC",
        )
    )

    for key in (
        "p50Ms",
        "p95Ms",
        "inputTokens",
        "outputTokens",
        "estimatedCostUsd",
    ):
        value = metrics[key]
        if value is not None:
            evaluations.append(
                Evaluation(
                    name=key,
                    value=float(value) if isinstance(value, float) else int(value),
                    data_type="NUMERIC",
                )
            )

    return evaluations


def make_item_evaluator() -> Callable[..., list[Evaluation]]:
    """Build deterministic item-level evaluator from per-case evaluation output."""

    def item_evaluator(
        *,
        input: Any,
        output: Any,
        expected_output: Any = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> list[Evaluation]:
        if not isinstance(output, dict):
            return []
        summary = output.get("summary")
        if not isinstance(summary, dict):
            observations = output.get("observations")
            if not isinstance(observations, list):
                return []
            summary = summarize([o["score"] for o in observations])
        return _summary_to_evaluations(summary, estimated_cost_usd=None)

    return item_evaluator


def make_run_evaluator(pricing: JSON) -> Callable[..., list[Evaluation]]:
    """Build deterministic run-level evaluator aggregating all item observations."""

    def run_evaluator(
        *,
        item_results: list[Any],
        **kwargs: Any,
    ) -> list[Evaluation]:
        all_scores: list[JSON] = []
        for item_result in item_results:
            output = getattr(item_result, "output", None)
            if isinstance(output, dict) and isinstance(
                output.get("observations"), list
            ):
                for obs in output["observations"]:
                    if isinstance(obs, dict) and isinstance(obs.get("score"), dict):
                        all_scores.append(obs["score"])
        summary = summarize(all_scores)
        cost = estimate_cost(summary["usage"], pricing)
        return _summary_to_evaluations(summary, estimated_cost_usd=cost)

    return run_evaluator


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _decode_metadata_value(value: Any) -> Any:
    """Decode JSON-encoded metadata strings up to 2 levels without mutating plain IDs."""
    cur = value
    for _ in range(2):
        if not isinstance(cur, str):
            break
        stripped = cur.strip()
        if not (
            stripped in ("true", "false", "null")
            or stripped.startswith(('"', "{", "["))
        ):
            break
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            break
        cur = decoded
    return cur


_NORMALIZED_META_KEYS = (
    "refType",
    "completed",
    "gitSha",
    "caseHash",
    "model",
    "promptVersion",
    "runs",
    "prNumber",
    "summaryJson",
    "summary",
    "observations",
    "itemCount",
)

_INT_META_KEYS = ("runs", "prNumber", "observations", "itemCount")


def _parse_json_object(raw: Any) -> JSON:
    decoded = _decode_metadata_value(raw)
    if isinstance(decoded, dict):
        return dict(decoded)
    return {}


def _normalize_metadata(raw: Any) -> JSON:
    meta = _parse_json_object(raw)
    for key in _NORMALIZED_META_KEYS:
        if key in meta:
            meta[key] = _decode_metadata_value(meta[key])
    for key in _INT_META_KEYS:
        if key in meta:
            parsed_int = _as_int(meta[key])
            if parsed_int is not None:
                meta[key] = parsed_int
    return meta


def _parse_start_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _metrics_from_experiment(exp: Any, meta: JSON) -> JSON | None:
    summary_raw = meta.get("summaryJson") or meta.get("summary")
    parsed_summary = _parse_json_object(summary_raw)
    if parsed_summary:
        return parsed_summary

    scores = getattr(exp, "scores", None)
    if not scores:
        return None
    from_scores: JSON = {}
    for score in scores:
        name = getattr(score, "name", None)
        value = getattr(score, "value", None)
        if isinstance(name, str) and _is_number(value):
            from_scores[name] = value
    return from_scores or None


def _is_completed_master_baseline(exp: Any, meta: JSON) -> tuple[bool, JSON | None]:
    if meta.get("refType") != "master":
        return False, None
    if meta.get("completed") is not True:
        return False, None
    item_count = getattr(exp, "item_count", None)
    if item_count is not None:
        if not _is_number(item_count) or item_count <= 0:
            return False, None
        expected_item_count = _as_int(meta.get("itemCount"))
        if expected_item_count is not None and item_count != expected_item_count:
            return False, None
    metrics = _metrics_from_experiment(exp, meta)
    if not metrics:
        return False, None
    quality_obs = metrics.get("qualityObservations")
    if not _is_number(quality_obs) or quality_obs <= 0:
        return False, None
    expected_obs = _as_int(meta.get("observations"))
    if expected_obs is not None and expected_obs > 0:
        actual_obs = metrics.get("observations")
        if _is_number(actual_obs):
            if actual_obs != expected_obs:
                return False, None
        else:
            failures = metrics.get("failures")
            if _is_number(failures) and quality_obs + failures != expected_obs:
                return False, None
    return True, metrics


def find_latest_master_baseline(
    client: Any,
    dataset_id: str,
    *,
    exclude_experiment_id: str | None = None,
    lookback_days: int = DEFAULT_BASELINE_LOOKBACK_DAYS,
    now: datetime | None = None,
) -> JSON | None:
    """Find the most recent completed master baseline experiment on this dataset."""
    from_start_time = (now or datetime.now(UTC)) - timedelta(days=lookback_days)
    cursor: str | None = None
    seen_cursors: set[str] = set()
    candidates: list[tuple[int, datetime | None, JSON]] = []
    order_idx = 0

    for _ in range(MAX_BASELINE_PAGES):
        response = client.api.experiments.list(
            from_start_time=from_start_time,
            fields="core,metadata,scores",
            dataset_id=dataset_id,
            limit=50,
            cursor=cursor,
        )
        experiments = getattr(response, "data", None) or []
        for exp in experiments:
            exp_id = getattr(exp, "id", None)
            if exclude_experiment_id and exp_id == exclude_experiment_id:
                continue
            meta = _normalize_metadata(getattr(exp, "metadata", None))
            ok, metrics = _is_completed_master_baseline(exp, meta)
            if not ok or metrics is None:
                continue
            start_time = getattr(exp, "start_time", None)
            parsed_start = _parse_start_time(start_time)
            candidates.append(
                (
                    order_idx,
                    parsed_start,
                    {
                        "experimentId": exp_id,
                        "name": getattr(exp, "name", None),
                        "startTime": start_time.isoformat()
                        if isinstance(start_time, datetime)
                        else str(start_time)
                        if start_time is not None
                        else None,
                        "gitSha": meta.get("gitSha"),
                        "caseHash": meta.get("caseHash"),
                        "model": meta.get("model"),
                        "promptVersion": meta.get("promptVersion"),
                        "runs": meta.get("runs"),
                        "observations": meta.get("observations"),
                        "itemCount": meta.get("itemCount"),
                        "metrics": metrics,
                    },
                )
            )
            order_idx += 1

        meta_obj = getattr(response, "meta", None)
        next_cursor = (
            getattr(meta_obj, "cursor", None) if meta_obj is not None else None
        )
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    if not candidates:
        return None

    best = max(
        candidates,
        key=lambda item: (
            item[1] is not None,
            item[1] or datetime.min.replace(tzinfo=UTC),
            -item[0],
        ),
    )
    return best[2]


def compare_with_baseline(
    current_metrics: JSON, current_meta: JSON, baseline: JSON | None
) -> JSON:
    if baseline is None:
        return {
            "baseline": None,
            "deltas": {},
            "warnings": ["尚無 master baseline 可比對"],
        }

    baseline_metrics = baseline.get("metrics") or {}
    metric_keys = [
        *(k for k, _ in RATIO_METRICS),
        "qualityObservations",
        "failures",
        *(k for k, _ in LATENCY_METRICS),
        *(k for k, _ in USAGE_METRICS),
    ]
    deltas: JSON = {}
    for key in metric_keys:
        cur = current_metrics.get(key)
        base = baseline_metrics.get(key)
        if _is_number(cur) and _is_number(base):
            deltas[key] = cur - base
        else:
            deltas[key] = None

    warnings: list[str] = []
    base_hash = baseline.get("caseHash")
    cur_hash = current_meta.get("caseHash")
    if base_hash and cur_hash and base_hash != cur_hash:
        warnings.append(
            f"caseHash 與 master baseline 不一致（PR: `{cur_hash[:12]}`, baseline: `{str(base_hash)[:12]}`），指標差異僅供參考。"
        )
    base_model = baseline.get("model")
    cur_model = current_meta.get("model")
    if base_model and cur_model and base_model != cur_model:
        warnings.append(
            f"model 與 master baseline 不一致（PR: `{cur_model}`, baseline: `{base_model}`），指標差異僅供參考。"
        )
    base_runs = _as_int(baseline.get("runs"))
    cur_runs = _as_int(current_meta.get("runs"))
    if base_runs is not None and cur_runs is not None and base_runs != cur_runs:
        warnings.append(
            f"runs 與 master baseline 不一致（PR: `{cur_runs}`, baseline: `{base_runs}`），token 與費用差異僅供參考。"
        )

    return {
        "baseline": baseline,
        "deltas": deltas,
        "warnings": warnings,
    }


EMAIL = re.compile(r"""@([^\s@"'{}\[\](),:;<>]+)""")
IDN_DOTS = str.maketrans("。．｡", "...")


def _privacy_violation(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _privacy_violation(k) or _privacy_violation(v) for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_privacy_violation(v) for v in value)
    if not isinstance(value, str):
        return False
    while "%" in value:
        decoded = urllib.parse.unquote(value)
        if decoded == value:
            break
        value = decoded
    text = value.lower().translate(IDN_DOTS)
    return "uploads/" in text or any(
        domain.rstrip(".!?，、；：！？）】」』") != "example.test"
        for domain in EMAIL.findall(text)
    )


def _request(text: Any, history: Any) -> JSON:
    return parse_request(
        {
            "requestId": "00000000-0000-4000-8000-000000000000",
            "text": text,
            "history": history,
        }
    )


SCHEDULED_FIELDS = (
    *COMMON,
    "kind",
    "scheduled_for",
    "recurrence_rule",
    "recurrence_weekday",
    "recurrence_month_day",
)


def _finite_number(value: Any) -> bool:
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def _valid_field(key: str, value: Any) -> bool:
    if key == "amount":
        return _finite_number(value)
    if value is None:
        return True
    if key == "is_settled":
        return isinstance(value, bool)
    if key in ("recurrence_weekday", "recurrence_month_day"):
        return type(value) is int
    if key == "shares_json":
        return isinstance(value, dict) and all(
            isinstance(k, str) and _finite_number(v) for k, v in value.items()
        )
    return isinstance(value, str)


def _scorable(expected: Any) -> bool:
    if not isinstance(expected, dict) or expected.keys() - {
        "status",
        "fields",
        "noteContains",
        "issues",
        "replyContainsAnyPerGroup",
    }:
        return False
    status = expected.get("status")
    notes = expected.get("noteContains", [])
    if not isinstance(notes, list) or not all(
        isinstance(n, str) and n.strip() for n in notes
    ):
        return False
    if status in ("valid", "scheduled_created"):
        fields = expected.get("fields", {} if status == "scheduled_created" else None)
        if not isinstance(fields, dict) or (
            status == "valid" and not fields and not notes
        ):
            return False
        allowed = (
            SCHEDULED_FIELDS if status == "scheduled_created" else COMMON + DERIVED
        )
        return all(k in allowed and _valid_field(k, v) for k, v in fields.items())
    if status in ("rejected", "needs_input"):
        issues = expected.get("issues", [])
        return (
            isinstance(issues, list)
            and (status == "needs_input" or bool(issues))
            and all(
                isinstance(i, dict)
                and isinstance(i.get("field"), str)
                and isinstance(i.get("code"), str)
                for i in issues
            )
        )
    if status == "reply":
        groups = expected.get("replyContainsAnyPerGroup")
        return (
            isinstance(groups, list)
            and bool(groups)
            and all(
                isinstance(g, list)
                and g
                and all(isinstance(t, str) and t.strip() for t in g)
                for g in groups
            )
        )
    return False


def _valid_context(context: Any) -> bool:
    if not isinstance(context, dict):
        return False
    current_email = context.get("currentUserEmail")
    if not isinstance(current_email, str) or not current_email.strip():
        return False
    members = context.get("members")
    if not isinstance(members, list) or not members:
        return False
    if not all(
        isinstance(m, dict)
        and all(
            isinstance(m.get(k), str) and m[k].strip() for k in ("id", "email", "name")
        )
        for m in members
    ):
        return False
    if current_email not in {m["email"] for m in members} or any(
        not re.fullmatch(r"[^@\s]+@example\.test", m["email"], re.I) for m in members
    ):
        return False
    categories = context.get("categories")
    if not isinstance(categories, list):
        return False
    return all(
        isinstance(c, dict)
        and UUID.fullmatch(c.get("id") or "")
        and all(isinstance(c.get(k), str) and c[k].strip() for k in ("id", "name"))
        for c in categories
    )


def _item_field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _trace_input(messages: list[Any]) -> JSON:
    if (
        not messages
        or any(
            not isinstance(m, dict)
            or not isinstance(m.get("content"), str)
            or "…[truncated]" in m["content"]
            or "[images:" in m["content"]
            or m["content"].startswith("[commit:")
            for m in messages
        )
        or messages[-1].get("role") != "user"
    ):
        raise ValueError
    text = messages[-1]["content"]
    if re.match(r"^\[[^\]]+\]", text) and not text.startswith(
        ("[analyze]", "[revise]")
    ):
        raise ValueError
    turns = messages[:-1]
    if text.startswith("[revise]"):
        if not turns or turns[-1].get("role") != "assistant":
            raise ValueError
        drafts = _parse_json_object(turns.pop()["content"])
        if not isinstance(drafts.get("drafts"), list):
            raise ValueError
    if len(turns) % 2:
        raise ValueError
    history = []
    for i in range(0, len(turns), 2):
        question, answer = turns[i : i + 2]
        if question.get("role") != "assistant" or answer.get("role") != "user":
            raise ValueError
        history.append({"question": question["content"], "answer": answer["content"]})
    return {"text": re.sub(r"^\[(analyze|revise)\]\s*", "", text), "history": history}


def _synthetic_context() -> JSON:
    return {
        "currentUserEmail": "a@example.test",
        "members": [
            {"id": key, "email": f"{key}@example.test", "name": name}
            for key, name in zip("abc", ("小安", "小美", "小明"), strict=True)
        ],
        "categories": [
            {"id": f"{i:08d}-1111-4111-8111-111111111111", "name": name}
            for i, name in enumerate(("餐飲", "交通", "生活用品", "其他"), 1)
        ],
    }


class _InvalidItem(ValueError):
    """Only fixed, content-free reasons may be displayed."""


def _dataset_case(item: Any, item_id: str) -> JSON:
    data = _decode_metadata_value(_item_field(item, "input"))
    expected = _decode_metadata_value(_item_field(item, "expected_output"))
    metadata = _decode_metadata_value(_item_field(item, "metadata"))
    if isinstance(metadata, dict):
        prefix = "evalContext."
        dotted = [k for k in metadata if isinstance(k, str) and k.startswith(prefix)]
        if dotted:
            metadata = metadata.copy()
            if "evalContext" in metadata:
                for key in dotted:
                    del metadata[key]
            else:
                metadata["evalContext"] = {
                    key.removeprefix(prefix): _decode_metadata_value(metadata[key])
                    for key in dotted
                }
    if _privacy_violation([data, expected, metadata]):
        raise _InvalidItem("privacy violation")
    if not _scorable(expected):
        raise _InvalidItem("invalid expected_output")
    if isinstance(data, list):
        data = _trace_input(data)
    if not isinstance(data, dict):
        raise _InvalidItem("invalid input")
    request = _request(data.get("text"), data.get("history", []))
    group = data.get("group")
    if not request["text"] or (group is not None and not isinstance(group, str)):
        raise _InvalidItem("invalid text or group")
    has_meta_context = (
        "evalContext" in metadata
        if isinstance(metadata, dict)
        else hasattr(metadata, "evalContext")
    )
    meta_context = None
    if has_meta_context:
        meta_context = _decode_metadata_value(_item_field(metadata, "evalContext"))
        if _privacy_violation(meta_context):
            raise _InvalidItem("privacy violation")
        if not _valid_context(meta_context):
            raise _InvalidItem("invalid evalContext")
    if "context" in data:
        context = data["context"]
    elif has_meta_context:
        context = meta_context
    else:
        context = _synthetic_context()
    if not _valid_context(context):
        raise _InvalidItem("invalid context")
    try:
        # Validate every supplied date, even one that loses precedence.
        for src in (context, data):
            for key in ("today", "referenceDate"):
                if key in src:
                    date_only(src[key])
        meta_reference = _item_field(metadata, "referenceDate")
        if meta_reference is not None:
            date_only(meta_reference)

        input_sources = (data["context"], data) if "context" in data else (data,)

        def pick(key: str) -> Any:
            for src in input_sources:
                if key in src:
                    return src[key]
            return None

        input_today, input_reference = pick("today"), pick("referenceDate")
        # Input dates win over metadata; metadata only fills items without input dates.
        if input_today is None and input_reference is None:
            if meta_reference is None:
                raise ValueError
            has_meta_today = (
                "today" in metadata
                if isinstance(metadata, dict)
                else hasattr(metadata, "today")
            )
            if has_meta_context and has_meta_today:
                meta_today = _decode_metadata_value(_item_field(metadata, "today"))
                input_today = date_only(meta_today)
                input_reference = meta_reference
            else:
                input_today = input_reference = meta_reference
        today = date_only(input_today if input_today is not None else input_reference)
        reference = date_only(
            input_reference if input_reference is not None else input_today
        )
    except ValueError:
        raise _InvalidItem("missing or invalid referenceDate/today") from None
    return {
        "id": item_id,
        "suite": "model",
        "group": (group or "").strip() or "private",
        "text": request["text"],
        "history": request.get("history", []),
        "context": {**context, "today": today, "referenceDate": reference},
        "expected": expected,
    }


def _read_dataset(dataset: Any) -> tuple[list[JSON], list[Any], JSON]:
    items = []
    cases = []
    invalid = []
    seen: set[str] = set()
    for item in dataset.items:
        status = _item_field(item, "status")
        if getattr(status, "value", status) != DatasetStatus.ACTIVE.value:
            continue
        item_id = _item_field(item, "id")
        if not isinstance(item_id, str) or not item_id.strip() or item_id in seen:
            invalid.append(
                {
                    "id": item_id if isinstance(item_id, str) else "",
                    "reason": "missing or duplicate id",
                }
            )
            continue
        try:
            case = _dataset_case(item, item_id)
        except _InvalidItem as exc:
            invalid.append({"id": item_id, "reason": str(exc)})
        except (ValueError, TypeError, RecursionError):
            invalid.append({"id": item_id, "reason": "invalid input or history"})
        else:
            seen.add(item_id)
            items.append(item)
            cases.append(case)
    return (
        cases,
        items,
        {
            "validCount": len(cases),
            "invalidCount": len(invalid),
            "invalid": invalid,
        },
    )


def _select_active_items(
    dataset_items: list[Any], cases: list[JSON], dataset_name: str
) -> tuple[list[Any], list[JSON]]:
    """Filter dataset items to ACTIVE items present in repo cases, in repo order."""
    active_by_id: dict[str, Any] = {}
    for item in dataset_items:
        if _status_str(getattr(item, "status", "")) != DatasetStatus.ACTIVE.value:
            continue
        item_id = str(getattr(item, "id", ""))
        if item_id:
            active_by_id[item_id] = item

    selected_items: list[Any] = []
    selected_cases: list[JSON] = []
    for case in cases:
        item_id = deterministic_item_id(dataset_name, case["id"])
        item = active_by_id.get(item_id)
        if item is not None:
            selected_items.append(item)
            selected_cases.append(case)
    return selected_items, selected_cases


def _git_head_sha(cwd: Path) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=cwd, text=True
    ).strip()


def _make_run_name(
    ref_type: str, git_sha: str, pr_number: int | None, now: datetime
) -> str:
    short_sha = git_sha[:8] if git_sha else "unknown"
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    if ref_type == "pr" and pr_number is not None:
        return f"pr-{pr_number}-{short_sha}-{ts}"
    return f"{ref_type}-{short_sha}-{ts}"


def run_langfuse_experiment(
    client: Any,
    cases: list[JSON],
    case_hash: str,
    *,
    dataset_name: str = DEFAULT_DATASET_NAME,
    runs: int = 3,
    max_calls: int = 120,
    ref_type: str = "master",
    pr_number: int | None = None,
    git_sha: str = "",
    model: str = DEFAULT_MODEL,
    pricing: JSON | None = None,
    provider: Any = None,
    source_dataset: tuple[Any, list[Any]] | None = None,
    provider_factory: Callable[[], Any] | None = None,
    now: datetime | None = None,
) -> JSON:
    """Use a validated source dataset or sync public cases before live evaluation."""
    if ref_type not in ("master", "pr"):
        raise ValueError("ref_type must be 'master' or 'pr'")
    validate_options("live", runs, max_calls, len(cases), cases=cases)
    effective_pricing = pricing or {
        "inputUsdPerMillion": None,
        "outputUsdPerMillion": None,
        "source": None,
        "asOf": None,
    }
    estimate_cost({"inputTokens": None, "outputTokens": None}, effective_pricing)

    if source_dataset is not None:
        dataset, active_items = source_dataset
        active_cases = cases
        sync_report = None
    else:
        sync_report = sync_dataset(
            client,
            cases,
            case_hash,
            dataset_name=dataset_name,
            archive_missing=(ref_type == "master"),
        )
        dataset = client.get_dataset(dataset_name)
        active_items, active_cases = _select_active_items(
            list(getattr(dataset, "items", []) or []), cases, dataset_name
        )
        if not active_items:
            raise ValueError(
                f"No active dataset items matched repo cases in dataset '{dataset_name}'"
            )

    validate_options("live", runs, max_calls, len(active_cases), cases=active_cases)

    async def _execute_live() -> JSON:
        if provider is not None:
            return await run_evaluation("live", runs, max_calls, active_cases, provider)
        if provider_factory is not None:
            async with provider_factory() as live_provider:
                return await run_evaluation(
                    "live", runs, max_calls, active_cases, live_provider
                )
        raise ValueError("Live provider or provider_factory is required")

    eval_result = asyncio.run(_execute_live())
    summary = eval_result["summary"]
    estimated_cost_usd = estimate_cost(summary["usage"], effective_pricing)
    metrics = extract_metrics(summary, estimated_cost_usd)

    obs_by_case_id: dict[str, list[JSON]] = {c["id"]: [] for c in active_cases}
    for obs in eval_result["observations"]:
        obs_by_case_id[obs["id"]].append(obs)

    per_case_outputs: dict[str, JSON] = {}
    for case in active_cases:
        case_obs = obs_by_case_id[case["id"]]
        per_case_outputs[case["id"]] = {
            "observations": case_obs,
            "summary": summarize([o["score"] for o in case_obs]),
        }

    run_time = now or datetime.now(UTC)
    run_name = _make_run_name(ref_type, git_sha, pr_number, run_time)
    expected_item_count = len(active_cases)
    expected_observations = expected_item_count * runs
    completed = (
        summary["observations"] == expected_observations
        and summary["qualityObservations"] > 0
    )

    experiment_metadata: dict[str, Any] = {
        "gitSha": git_sha,
        "refType": ref_type,
        "caseHash": case_hash,
        "model": model,
        "promptVersion": PROMPT_VERSION,
        "runs": runs,
        "itemCount": expected_item_count,
        "observations": expected_observations,
        "completed": completed,
        "summaryJson": json.dumps(metrics, separators=(",", ":"), sort_keys=True),
    }
    if pr_number is not None:
        experiment_metadata["prNumber"] = pr_number

    def task(*, item: Any, **kwargs: Any) -> JSON:
        if source_dataset is not None:
            return per_case_outputs[_item_field(item, "id")]
        item_input = (
            item.get("input") if isinstance(item, dict) else getattr(item, "input", {})
        )
        case_id = item_input.get("id") if isinstance(item_input, dict) else None
        if not case_id or case_id not in per_case_outputs:
            raise ValueError(f"Unknown dataset item case id: {case_id}")
        return per_case_outputs[case_id]

    dataset.items = active_items
    exp_result = dataset.run_experiment(
        name=f"semantic-entry-live-eval-{ref_type}",
        run_name=run_name,
        description=f"Bounded live text evaluation ({ref_type}, runs={runs})",
        task=task,
        evaluators=[make_item_evaluator()],
        run_evaluators=[make_run_evaluator(effective_pricing)],
        max_concurrency=10,
        metadata=experiment_metadata,
    )

    comparison: JSON | None = None
    if ref_type == "pr":
        dataset_id = getattr(dataset, "id", None)
        baseline = (
            find_latest_master_baseline(
                client,
                dataset_id,
                exclude_experiment_id=getattr(exp_result, "experiment_id", None),
                now=run_time,
            )
            if dataset_id
            else None
        )
        comparison = compare_with_baseline(metrics, experiment_metadata, baseline)

    report: JSON = {
        "datasetName": dataset_name,
        "datasetId": getattr(dataset, "id", None),
        "sync": sync_report,
        "experiment": {
            "id": getattr(exp_result, "experiment_id", None),
            "runName": run_name,
            "url": getattr(exp_result, "experiment_url", None),
        },
        "metadata": {
            "gitSha": git_sha,
            "refType": ref_type,
            "prNumber": pr_number,
            "caseHash": case_hash,
            "model": model,
            "promptVersion": PROMPT_VERSION,
            "runs": runs,
            "itemCount": expected_item_count,
            "observations": expected_observations,
            "completed": completed,
            "timestamp": run_time.isoformat(),
        },
        "paidCalls": eval_result["paidCalls"],
        "summary": summary,
        "metrics": metrics,
        "pricing": effective_pricing,
        "comparison": comparison,
    }
    return report


def _sanitize_url(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url.strip().replace(")", "%29").replace("(", "%28")


def _fmt_ratio(value: Any) -> str:
    if not _is_number(value):
        return "N/A"
    return f"{value * 100:.1f}%"


def _fmt_ratio_delta(delta: Any) -> str:
    if not _is_number(delta):
        return "—"
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta * 100:.1f} pp"


def _fmt_ms(value: Any) -> str:
    if not _is_number(value):
        return "N/A"
    return f"{value:.0f} ms"


def _fmt_ms_delta(delta: Any) -> str:
    if not _is_number(delta):
        return "—"
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.0f} ms"


def _fmt_int(value: Any) -> str:
    if not _is_number(value):
        return "N/A"
    return f"{int(value):,}"


def _fmt_int_delta(delta: Any) -> str:
    if not _is_number(delta):
        return "—"
    sign = "+" if delta > 0 else ""
    return f"{sign}{int(delta):,}"


def _fmt_cost(value: Any) -> str:
    if not _is_number(value):
        return "unknown"
    return f"${value:.6f}"


def _fmt_cost_delta(delta: Any) -> str:
    if not _is_number(delta):
        return "—"
    sign = "+" if delta > 0 else ""
    return f"{sign}${delta:.6f}"


def format_pr_comment(report: JSON) -> str:
    """Format the advisory PR Markdown comment from a run report."""
    meta = report["metadata"]
    metrics = report["metrics"]
    comparison = report.get("comparison") or {}
    baseline = comparison.get("baseline")
    baseline_metrics = (baseline or {}).get("metrics") or {}
    deltas = comparison.get("deltas") or {}
    warnings = comparison.get("warnings") or []

    pr_sha = str(meta.get("gitSha") or "unknown")
    base_sha = (
        str(baseline.get("gitSha") or "unknown")
        if baseline
        else "尚無 master baseline 可比對"
    )
    case_hash = str(meta.get("caseHash") or "unknown")
    exp_url = _sanitize_url((report.get("experiment") or {}).get("url"))
    exp_link = f"[查看 Langfuse Experiment]({exp_url})" if exp_url else "N/A"

    lines = [
        COMMENT_MARKER,
        "### Semantic Entry Live Eval（Advisory）",
        "",
        "> **Advisory**：此評估結果僅供參考，分數變化不會阻擋合併。",
        "",
        f"- **PR SHA**: `{pr_sha}`",
        f"- **Baseline SHA**: `{base_sha}`"
        if baseline
        else f"- **Baseline**: {base_sha}",
        f"- **caseHash**: `{case_hash}`",
        f"- **Model / Prompt**: `{meta.get('model')}` / `{meta.get('promptVersion')}`",
        f"- **Runs**: `{meta.get('runs')}`（有效觀察數：`{metrics.get('qualityObservations')}/{metrics.get('observations')}`，Provider 失敗數：`{metrics.get('failures')}`）",
    ]
    if baseline:
        base_runs = baseline.get("runs")
        base_q = baseline_metrics.get("qualityObservations")
        base_obs = baseline_metrics.get("observations")
        if base_obs is None:
            base_obs = baseline.get("observations")
        base_fail = baseline_metrics.get("failures")
        base_obs_text = (
            f"{_fmt_int(base_q)}/{_fmt_int(base_obs)}"
            if _is_number(base_obs)
            else _fmt_int(base_q)
        )
        lines.append(
            f"- **Baseline Runs**: `{base_runs if base_runs is not None else 'N/A'}`"
            f"（有效觀察數：`{base_obs_text}`，Provider 失敗數：`{_fmt_int(base_fail)}`）"
        )
    lines.append(f"- **Langfuse Experiment**: {exp_link}")

    if warnings:
        lines.append("")
        for warning in warnings:
            lines.append(f"> ⚠️ {warning}")

    lines.extend(
        [
            "",
            "| 指標 | PR | Master Baseline | Delta |",
            "| --- | ---: | ---: | ---: |",
        ]
    )

    for key, label in RATIO_METRICS:
        if (
            key == "scheduledCorrect"
            and metrics.get(key) is None
            and baseline_metrics.get(key) is None
        ):
            continue
        lines.append(
            f"| {label} | {_fmt_ratio(metrics.get(key))} | "
            f"{_fmt_ratio(baseline_metrics.get(key)) if baseline else '—'} | "
            f"{_fmt_ratio_delta(deltas.get(key)) if baseline else '—'} |"
        )
    for key, label in (
        ("qualityObservations", "Quality Observations"),
        ("failures", "Provider Failures"),
    ):
        lines.append(
            f"| {label} | {_fmt_int(metrics.get(key))} | "
            f"{_fmt_int(baseline_metrics.get(key)) if baseline else '—'} | "
            f"{_fmt_int_delta(deltas.get(key)) if baseline else '—'} |"
        )
    for key, label in LATENCY_METRICS:
        lines.append(
            f"| {label} | {_fmt_ms(metrics.get(key))} | "
            f"{_fmt_ms(baseline_metrics.get(key)) if baseline else '—'} | "
            f"{_fmt_ms_delta(deltas.get(key)) if baseline else '—'} |"
        )
    for key, label in USAGE_METRICS:
        if key == "estimatedCostUsd":
            pr_val = _fmt_cost(metrics.get(key))
            base_val = _fmt_cost(baseline_metrics.get(key)) if baseline else "—"
            delta_val = _fmt_cost_delta(deltas.get(key)) if baseline else "—"
        else:
            pr_val = _fmt_int(metrics.get(key))
            base_val = _fmt_int(baseline_metrics.get(key)) if baseline else "—"
            delta_val = _fmt_int_delta(deltas.get(key)) if baseline else "—"
        lines.append(f"| {label} | {pr_val} | {base_val} | {delta_val} |")

    return "\n".join(lines) + "\n"


def _github_request(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: JSON | None = None,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "jopie-semantic-entry-eval",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub API {method} failed with HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise RuntimeError(f"GitHub API {method} network error") from None


def _is_actions_bot_marker_comment(comment: Any) -> bool:
    if not isinstance(comment, dict):
        return False
    user = comment.get("user")
    if not isinstance(user, dict):
        return False
    if user.get("login") != "github-actions[bot]":
        return False
    user_type = user.get("type")
    if user_type is not None and user_type != "Bot":
        return False
    body = str(comment.get("body") or "")
    return body.lstrip().startswith(COMMENT_MARKER)


def upsert_pr_comment(
    repo: str,
    pr_number: int,
    body: str,
    token: str,
    *,
    api_base: str = "https://api.github.com",
) -> JSON:
    """Create or update a single marker-identified PR comment."""
    if not _REPO_PATTERN.fullmatch(repo):
        raise ConfigError("Invalid GITHUB_REPOSITORY format")
    if type(pr_number) is not int or pr_number < 1:
        raise ValueError("pr_number must be a positive integer")
    if not token.strip():
        raise ConfigError("Missing required environment variables: GITHUB_TOKEN")

    final_body = (
        body if body.startswith(COMMENT_MARKER) else f"{COMMENT_MARKER}\n{body}"
    )
    base = api_base.rstrip("/")

    existing_comment_id: int | None = None
    for page in range(1, 51):
        list_url = (
            f"{base}/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}"
        )
        comments = _github_request(list_url, token, method="GET")
        if not isinstance(comments, list) or not comments:
            break
        for comment in comments:
            if _is_actions_bot_marker_comment(comment):
                existing_comment_id = int(comment["id"])
                break
        if existing_comment_id is not None or len(comments) < 100:
            break

    if existing_comment_id is not None:
        updated = _github_request(
            f"{base}/repos/{repo}/issues/comments/{existing_comment_id}",
            token,
            method="PATCH",
            payload={"body": final_body},
        )
        return {
            "action": "updated",
            "commentId": updated.get("id", existing_comment_id),
            "htmlUrl": updated.get("html_url"),
        }

    created = _github_request(
        f"{base}/repos/{repo}/issues/{pr_number}/comments",
        token,
        method="POST",
        payload={"body": final_body},
    )
    return {
        "action": "created",
        "commentId": created.get("id"),
        "htmlUrl": created.get("html_url"),
    }


class _LiveProviderContext:
    def __init__(self, env: Mapping[str, str], model: str) -> None:
        self._env = env
        self._model = model
        self._http: Any = None

    async def __aenter__(self) -> Any:
        import httpx

        from .provider import Provider

        self._http = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=0))
        await self._http.__aenter__()
        return Provider(
            self._http,
            self._env["GEMINI_API_KEY"].strip(),
            self._model,
            gateway_url=self._env.get("SEMANTIC_AI_GATEWAY_URL", "").strip(),
            gateway_token=self._env.get("CF_AIG_TOKEN", "").strip(),
        )

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._http is not None:
            await self._http.__aexit__(exc_type, exc, tb)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m semantic_entry.eval_langfuse",
        description=__doc__,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync",
        help="One-way sync evals/model-cases.json to a Langfuse Dataset",
    )
    sync_parser.add_argument(
        "--dataset-name",
        default=None,
        help=f"Langfuse dataset name (default: env LANGFUSE_EVAL_DATASET or '{DEFAULT_DATASET_NAME}')",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="Sync dataset, run bounded live evaluation, and record a Langfuse Experiment",
    )
    run_parser.add_argument(
        "--dataset-name",
        default=None,
        help=f"Langfuse dataset name (default: env LANGFUSE_EVAL_DATASET or '{DEFAULT_DATASET_NAME}')",
    )
    check_parser = subparsers.add_parser(
        "check", help="Validate ACTIVE dataset items without Gemini"
    )
    check_parser.add_argument("--dataset-name", required=True)
    run_parser.add_argument(
        "--from-dataset",
        action="store_true",
        help="Read ACTIVE items without syncing (requires --dataset-name)",
    )
    run_parser.add_argument("--runs", type=int, default=3)
    run_parser.add_argument("--max-calls", type=int, default=120)
    run_parser.add_argument("--ref-type", choices=("master", "pr"), default="master")
    run_parser.add_argument("--pr-number", type=int, default=None)
    run_parser.add_argument("--git-sha", default=None)
    run_parser.add_argument("--report-out", type=Path, default=None)
    run_parser.add_argument("--comment-out", type=Path, default=None)

    comment_parser = subparsers.add_parser(
        "comment",
        help="Create or update the single advisory evaluation comment on a GitHub PR",
    )
    comment_parser.add_argument("--pr-number", type=int, required=True)
    comment_parser.add_argument("--comment-file", type=Path, required=True)

    return parser


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: Any = None,
    provider: Any = None,
) -> int:
    effective_env = os.environ if env is None else env
    parser = build_parser()
    args = parser.parse_args(argv)
    from_dataset = args.command == "check" or getattr(args, "from_dataset", False)
    source_dataset = None
    if from_dataset and not (args.dataset_name or "").strip():
        parser.error("--dataset-name is required for check and run --from-dataset")

    if from_dataset:
        # SDK exceptions may include serialized dataset items.
        sdk_logger = logging.getLogger("langfuse")
        was_disabled = sdk_logger.disabled
        sdk_logger.disabled = True
    try:
        if args.command == "sync":
            dataset_name = (
                args.dataset_name
                or effective_env.get("LANGFUSE_EVAL_DATASET", "").strip()
                or DEFAULT_DATASET_NAME
            )
            _, cases, case_hash = load_model_cases()
            lf_client = client or build_langfuse_client(
                effective_env, require_gemini=False
            )
            sync_report = sync_dataset(
                lf_client, cases, case_hash, dataset_name=dataset_name
            )
            print(json.dumps(sync_report, ensure_ascii=False, indent=2))
            return 0

        if from_dataset:
            client = client or build_langfuse_client(
                effective_env, require_gemini=False
            )
            dataset = client.get_dataset(args.dataset_name)
            cases, items, validation = _read_dataset(dataset)
            source_dataset = (dataset, items)
            print(json.dumps(validation, ensure_ascii=False))
            if not cases:
                print("No valid ACTIVE dataset items.", file=sys.stderr)
                return 2
            if args.command == "check":
                return 1 if validation["invalidCount"] else 0

        if args.command == "run":
            dataset_name = (
                args.dataset_name
                or effective_env.get("LANGFUSE_EVAL_DATASET", "").strip()
                or DEFAULT_DATASET_NAME
            )
            if from_dataset:
                case_path = Path(__file__).resolve()
                case_hash = hashlib.sha256(
                    json.dumps(
                        sorted(cases, key=lambda c: c["id"]), sort_keys=True
                    ).encode()
                ).hexdigest()
            else:
                case_path, cases, case_hash = load_model_cases()
            validate_options("live", args.runs, args.max_calls, len(cases), cases=cases)
            pricing = parse_pricing_from_env(effective_env)
            if client is None or provider is None:
                require_env_config(effective_env, require_gemini=(provider is None))
            lf_client = client or build_langfuse_client(
                effective_env, require_gemini=(provider is None)
            )
            model = effective_env.get("SEMANTIC_MODEL", "").strip() or DEFAULT_MODEL
            git_sha = (args.git_sha or "").strip() or _git_head_sha(
                case_path.parent.parent
            )
            report = run_langfuse_experiment(
                lf_client,
                cases,
                case_hash,
                dataset_name=dataset_name,
                source_dataset=source_dataset,
                runs=args.runs,
                max_calls=args.max_calls,
                ref_type=args.ref_type,
                pr_number=args.pr_number,
                git_sha=git_sha,
                model=model,
                pricing=pricing,
                provider=provider,
                provider_factory=None
                if provider is not None
                else lambda: _LiveProviderContext(effective_env, model),
            )
            if from_dataset:
                report["validation"] = validation
            if args.report_out is not None:
                args.report_out.parent.mkdir(parents=True, exist_ok=True)
                args.report_out.write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n"
                )
            if args.comment_out is not None and args.ref_type == "pr":
                args.comment_out.parent.mkdir(parents=True, exist_ok=True)
                args.comment_out.write_text(format_pr_comment(report))

            print(
                json.dumps(
                    {
                        "datasetName": report["datasetName"],
                        "experimentId": report["experiment"]["id"],
                        "experimentUrl": report["experiment"]["url"],
                        "paidCalls": report["paidCalls"],
                        "qualityObservations": report["metrics"]["qualityObservations"],
                        "failures": report["metrics"]["failures"],
                    },
                    ensure_ascii=False,
                )
            )
            if report["metrics"]["qualityObservations"] == 0:
                print(
                    "All provider calls failed; no quality observations recorded.",
                    file=sys.stderr,
                )
                return 1
            return 0

        if args.command == "comment":
            token = effective_env.get("GITHUB_TOKEN", "").strip()
            repo = effective_env.get("GITHUB_REPOSITORY", "").strip()
            if not token or not repo:
                missing = [
                    k
                    for k, v in (
                        ("GITHUB_TOKEN", token),
                        ("GITHUB_REPOSITORY", repo),
                    )
                    if not v
                ]
                raise ConfigError(
                    f"Missing required environment variables: {', '.join(missing)}"
                )
            body = args.comment_file.read_text(encoding="utf-8")
            result = upsert_pr_comment(repo, args.pr_number, body, token)
            print(json.dumps(result, ensure_ascii=False))
            return 0

        raise ValueError(f"Unknown command: {args.command}")
    except (ConfigError, ValueError) as exc:
        print(
            "Dataset validation or configuration error."
            if from_dataset
            else f"Error: {exc}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(
            "Dataset operation failed."
            if from_dataset
            else f"Execution error: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    finally:
        if from_dataset:
            sdk_logger.disabled = was_disabled


if __name__ == "__main__":
    raise SystemExit(main())
