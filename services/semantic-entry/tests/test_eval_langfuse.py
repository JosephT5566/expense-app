from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from conftest import CONTEXT, RAW
from langfuse.api.commons.errors.not_found_error import NotFoundError
from langfuse.api.commons.types.dataset_status import DatasetStatus
from langfuse.experiment import ExperimentItemResult, ExperimentResult

from semantic_entry.eval_langfuse import (
    COMMENT_MARKER,
    DEFAULT_DATASET_NAME,
    _dataset_case,
    compare_with_baseline,
    deterministic_item_id,
    extract_metrics,
    find_latest_master_baseline,
    format_pr_comment,
    load_model_cases,
    main,
    make_item_evaluator,
    make_run_evaluator,
    parse_pricing_from_env,
    run_langfuse_experiment,
    sync_dataset,
    upsert_pr_comment,
)
from semantic_entry.evaluation import estimate_cost, score_case, summarize


@dataclass
class FakeDatasetItem:
    id: str
    dataset_id: str
    dataset_name: str
    input: Any
    expected_output: Any
    metadata: Any
    status: DatasetStatus = DatasetStatus.ACTIVE


@dataclass
class FakeScore:
    name: str
    value: float


@dataclass
class FakeExperiment:
    id: str
    name: str
    start_time: datetime
    item_count: int = 2
    dataset_id: str = "ds-1"
    metadata: Any = None
    scores: list[FakeScore] | None = None


@dataclass
class FakeExperimentsMeta:
    cursor: str | None = None


@dataclass
class FakeExperimentsResponse:
    data: list[FakeExperiment]
    meta: FakeExperimentsMeta = field(default_factory=FakeExperimentsMeta)


class FakeExperimentsAPI:
    def __init__(self, pages: list[FakeExperimentsResponse] | None = None) -> None:
        self.pages = pages or [FakeExperimentsResponse(data=[])]
        self.calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> FakeExperimentsResponse:
        self.calls.append(kwargs)
        cursor = kwargs.get("cursor")
        if cursor is None:
            return self.pages[0]
        idx = int(cursor.removeprefix("page-"))
        return self.pages[idx]


class FakeAPI:
    def __init__(self, pages: list[FakeExperimentsResponse] | None = None) -> None:
        self.experiments = FakeExperimentsAPI(pages)


class FakeDatasetClient:
    def __init__(
        self,
        *,
        dataset_id: str,
        name: str,
        items: list[FakeDatasetItem],
        experiment_url: str = "https://langfuse.example.test/project/p1/experiments/results?baseline=exp-1",
        experiment_id: str = "exp-1",
    ) -> None:
        self.id = dataset_id
        self.name = name
        self.items = list(items)
        self.experiment_url = experiment_url
        self.experiment_id = experiment_id
        self.last_run_kwargs: dict[str, Any] | None = None

    def run_experiment(
        self,
        *,
        name: str,
        run_name: str | None = None,
        description: str | None = None,
        task: Any,
        evaluators: list[Any] | None = None,
        run_evaluators: list[Any] | None = None,
        max_concurrency: int = 50,
        metadata: dict[str, Any] | None = None,
        experiment_id: str | None = None,
    ) -> ExperimentResult:
        self.last_run_kwargs = {
            "name": name,
            "run_name": run_name,
            "description": description,
            "items": list(self.items),
            "metadata": metadata,
            "max_concurrency": max_concurrency,
        }
        item_results: list[ExperimentItemResult] = []
        for item in self.items:
            output = task(item=item)
            evals = []
            for ev in evaluators or []:
                res = ev(
                    input=item.input,
                    output=output,
                    expected_output=item.expected_output,
                    metadata=item.metadata,
                )
                evals.extend(res if isinstance(res, list) else [res])
            item_results.append(
                ExperimentItemResult(
                    item=item,
                    output=output,
                    evaluations=evals,
                    trace_id=f"trace-{item.id}",
                    experiment_id=experiment_id or self.experiment_id,
                )
            )
        run_evals = []
        for rev in run_evaluators or []:
            res = rev(item_results=item_results)
            run_evals.extend(res if isinstance(res, list) else [res])
        return ExperimentResult(
            name=name,
            run_name=run_name or name,
            description=description,
            item_results=item_results,
            run_evaluations=run_evals,
            experiment_id=experiment_id or self.experiment_id,
            experiment_url=self.experiment_url,
        )


class FakeLangfuseClient:
    def __init__(
        self,
        *,
        exists: bool = False,
        initial_items: list[FakeDatasetItem] | None = None,
        experiment_pages: list[FakeExperimentsResponse] | None = None,
        fail_archive_ids: set[str] | None = None,
    ) -> None:
        self.datasets: dict[str, dict[str, FakeDatasetItem]] = {}
        if exists:
            self.datasets[DEFAULT_DATASET_NAME] = {
                item.id: item for item in (initial_items or [])
            }
        self.created_datasets: list[dict[str, Any]] = []
        self.upsert_calls: list[dict[str, Any]] = []
        self.flushed = 0
        self.api = FakeAPI(experiment_pages)
        self.fail_archive_ids = fail_archive_ids or set()
        self.last_dataset_client: FakeDatasetClient | None = None

    def get_dataset(self, name: str, **kwargs: Any) -> FakeDatasetClient:
        if name not in self.datasets:
            raise NotFoundError(body={"message": "not found"})
        client = FakeDatasetClient(
            dataset_id=f"ds-{name}",
            name=name,
            items=list(self.datasets[name].values()),
        )
        self.last_dataset_client = client
        return client

    def create_dataset(self, *, name: str, **kwargs: Any) -> dict[str, Any]:
        self.created_datasets.append({"name": name, **kwargs})
        self.datasets.setdefault(name, {})
        return {"id": f"ds-{name}", "name": name}

    def create_dataset_item(
        self,
        *,
        dataset_name: str,
        id: str | None = None,
        input: Any = None,
        expected_output: Any = None,
        metadata: Any = None,
        status: DatasetStatus | None = None,
    ) -> FakeDatasetItem:
        if status == DatasetStatus.ARCHIVED and id in self.fail_archive_ids:
            raise RuntimeError("archive failed")
        self.upsert_calls.append(
            {
                "dataset_name": dataset_name,
                "id": id,
                "input": input,
                "expected_output": expected_output,
                "metadata": metadata,
                "status": status,
            }
        )
        assert id is not None
        item = FakeDatasetItem(
            id=id,
            dataset_id=f"ds-{dataset_name}",
            dataset_name=dataset_name,
            input=input,
            expected_output=expected_output,
            metadata=metadata,
            status=status or DatasetStatus.ACTIVE,
        )
        self.datasets.setdefault(dataset_name, {})[id] = item
        return item

    def flush(self) -> None:
        self.flushed += 1


SAMPLE_CASES = [
    {
        "id": "case-valid",
        "suite": "model",
        "group": "personal",
        "text": "今天午餐851元",
        "context": CONTEXT,
        "expected": {
            "status": "valid",
            "fields": {
                "amount": 851,
                "currency": "TWD",
                "scope": "personal",
                "category_id": CONTEXT["categories"][0]["id"],
                "payer_email": "a@example.test",
                "shares_json": {"a@example.test": 851},
                "ts": "2026-10-17T16:00:00.000Z",
                "is_settled": True,
            },
            "noteContains": ["午餐"],
        },
    },
    {
        "id": "case-reject",
        "suite": "model",
        "group": "currency",
        "text": "今天午餐10美元",
        "context": CONTEXT,
        "expected": {
            "status": "rejected",
            "issues": [{"field": "currency", "code": "unsupported"}],
        },
    },
]


def test_sync_dataset_create_idempotent_archive_and_reactivate() -> None:
    client = FakeLangfuseClient(exists=False)
    report1 = sync_dataset(client, SAMPLE_CASES, "hash-v1")
    assert report1["datasetCreated"] is True
    assert report1["upserted"] == 2
    assert report1["archivedIds"] == []
    assert report1["reactivatedIds"] == []
    assert report1["caseHash"] == "hash-v1"
    assert client.flushed == 1

    id_valid = deterministic_item_id(DEFAULT_DATASET_NAME, "case-valid")
    id_reject = deterministic_item_id(DEFAULT_DATASET_NAME, "case-reject")
    assert set(client.datasets[DEFAULT_DATASET_NAME].keys()) == {id_valid, id_reject}
    assert (
        client.datasets[DEFAULT_DATASET_NAME][id_valid].metadata["caseHash"]
        == "hash-v1"
    )

    # Re-running sync is idempotent and does not recreate dataset
    report2 = sync_dataset(client, SAMPLE_CASES, "hash-v1")
    assert report2["datasetCreated"] is False
    assert report2["upserted"] == 2
    assert report2["archivedIds"] == []
    assert len(client.created_datasets) == 1

    # Removing case-reject archives it instead of deleting
    report3 = sync_dataset(client, [SAMPLE_CASES[0]], "hash-v2")
    assert report3["archivedIds"] == [id_reject]
    assert (
        client.datasets[DEFAULT_DATASET_NAME][id_reject].status
        == DatasetStatus.ARCHIVED
    )

    # Subsequent sync keeps already-archived item untouched
    upsert_count_before = len(client.upsert_calls)
    report4 = sync_dataset(client, [SAMPLE_CASES[0]], "hash-v2")
    assert report4["archivedIds"] == []
    assert report4["alreadyArchivedIds"] == [id_reject]
    assert len(client.upsert_calls) == upsert_count_before + 1

    # Re-adding case-reject reactivates it to ACTIVE
    report5 = sync_dataset(client, SAMPLE_CASES, "hash-v3")
    assert report5["reactivatedIds"] == [id_reject]
    assert (
        client.datasets[DEFAULT_DATASET_NAME][id_reject].status == DatasetStatus.ACTIVE
    )


def test_sync_dataset_records_stale_unarchived_on_archive_error() -> None:
    stale_id = deterministic_item_id(DEFAULT_DATASET_NAME, "removed-case")
    client = FakeLangfuseClient(
        exists=True,
        initial_items=[
            FakeDatasetItem(
                id=stale_id,
                dataset_id="ds-1",
                dataset_name=DEFAULT_DATASET_NAME,
                input={"id": "removed-case"},
                expected_output={},
                metadata={"caseId": "removed-case"},
                status=DatasetStatus.ACTIVE,
            )
        ],
        fail_archive_ids={stale_id},
    )
    report = sync_dataset(client, SAMPLE_CASES, "hash-v1")
    assert report["archivedIds"] == []
    assert report["staleUnarchivedIds"] == [stale_id]


def test_evaluators_match_summarize_and_omit_none_metrics() -> None:
    s_valid = {
        **score_case(
            SAMPLE_CASES[0]["expected"],
            RAW,
            {
                "status": "valid",
                "expense": {
                    "note": "午餐",
                    "amount": 851,
                    "currency": "TWD",
                    "scope": "personal",
                    "category_id": CONTEXT["categories"][0]["id"],
                    "payer_email": "a@example.test",
                    "shares_json": {"a@example.test": 851},
                    "ts": "2026-10-17T16:00:00.000Z",
                    "is_settled": True,
                },
            },
            semantic_rejection=True,
        ),
        "inputTokens": 100,
        "outputTokens": 50,
        "elapsedMs": 120.0,
    }
    s_reject = {
        **score_case(
            SAMPLE_CASES[1]["expected"],
            {**RAW, "currency": "USD"},
            {
                "status": "rejected",
                "issues": [{"field": "currency", "code": "unsupported"}],
            },
            semantic_rejection=True,
        ),
        "inputTokens": 80,
        "outputTokens": 40,
        "elapsedMs": 200.0,
    }

    item_eval = make_item_evaluator()
    valid_evals = {
        e.name: e.value
        for e in item_eval(
            input=SAMPLE_CASES[0],
            output={
                "observations": [{"score": s_valid}],
                "summary": summarize([s_valid]),
            },
        )
    }
    assert valid_evals["fieldAccuracy"] == 1.0
    assert valid_evals["derivedFieldAccuracy"] == 1.0
    assert "rejectionCorrect" not in valid_evals
    assert "replyCorrect" not in valid_evals

    pricing = {
        "inputUsdPerMillion": 1.0,
        "outputUsdPerMillion": 4.0,
        "source": "unit-test",
        "asOf": "2026-12-26",
    }
    run_eval = make_run_evaluator(pricing)
    item_results = [
        ExperimentItemResult(
            item={"input": SAMPLE_CASES[0]},
            output={"observations": [{"score": s_valid}]},
            evaluations=[],
            trace_id="t1",
        ),
        ExperimentItemResult(
            item={"input": SAMPLE_CASES[1]},
            output={"observations": [{"score": s_reject}]},
            evaluations=[],
            trace_id="t2",
        ),
    ]
    run_evals = {e.name: e.value for e in run_eval(item_results=item_results)}
    expected_summary = summarize([s_valid, s_reject])
    expected_cost = estimate_cost(expected_summary["usage"], pricing)
    expected_metrics = extract_metrics(expected_summary, expected_cost)

    assert run_evals["fieldAccuracy"] == expected_metrics["fieldAccuracy"]
    assert run_evals["derivedFieldAccuracy"] == expected_metrics["derivedFieldAccuracy"]
    assert run_evals["rejectionCorrect"] == expected_metrics["rejectionCorrect"]
    assert (
        run_evals["invalidPayloadBlocked"] == expected_metrics["invalidPayloadBlocked"]
    )
    assert run_evals["qualityObservations"] == 2
    assert run_evals["failures"] == 0
    assert run_evals["p50Ms"] == expected_metrics["p50Ms"]
    assert run_evals["p95Ms"] == expected_metrics["p95Ms"]
    assert run_evals["inputTokens"] == 180
    assert run_evals["outputTokens"] == 90
    assert run_evals["estimatedCostUsd"] == pytest.approx(expected_cost)


def test_archived_and_stale_items_are_excluded_from_experiment() -> None:
    archived_item = FakeDatasetItem(
        id=deterministic_item_id(DEFAULT_DATASET_NAME, "archived-old"),
        dataset_id="ds-semantic-entry-model-cases",
        dataset_name=DEFAULT_DATASET_NAME,
        input={
            "id": "archived-old",
            "text": "old",
            "context": CONTEXT,
            "group": "g",
            "suite": "model",
        },
        expected_output={"status": "rejected", "issues": []},
        metadata={"caseId": "archived-old"},
        status=DatasetStatus.ARCHIVED,
    )
    client = FakeLangfuseClient(exists=True, initial_items=[archived_item])

    async def fake_provider(payload: Any, context: Any) -> dict[str, Any]:
        if "美元" in str(payload):
            return {
                "raw": {**RAW, "currency": "USD"},
                "inputTokens": 50,
                "outputTokens": 20,
            }
        return {"raw": RAW, "inputTokens": 60, "outputTokens": 30}

    provider = AsyncMock(side_effect=fake_provider)
    report = run_langfuse_experiment(
        client,
        SAMPLE_CASES,
        "hash-abc",
        runs=2,
        max_calls=120,
        ref_type="master",
        git_sha="1111111111111111111111111111111111111111",
        provider=provider,
        now=datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC),
    )
    # Only the 2 active repo cases * 2 runs = 4 calls; archived item never ran.
    assert provider.await_count == 4
    assert report["paidCalls"] == 4
    assert report["metrics"]["qualityObservations"] == 4
    assert client.last_dataset_client is not None
    ran_ids = [i.id for i in client.last_dataset_client.last_run_kwargs["items"]]
    assert archived_item.id not in ran_ids
    assert len(ran_ids) == 2


def test_find_latest_master_baseline_pagination_skips_incomplete_and_pr() -> None:
    page0 = FakeExperimentsResponse(
        data=[
            # PR run: skip
            FakeExperiment(
                id="exp-pr",
                name="pr-10",
                start_time=datetime(2026, 12, 25, tzinfo=UTC),
                metadata={
                    "refType": "pr",
                    "gitSha": "aaaa",
                    "summaryJson": json.dumps({"qualityObservations": 10}),
                },
            ),
            # Incomplete master run (all failed): skip
            FakeExperiment(
                id="exp-master-failed",
                name="master-fail",
                start_time=datetime(2026, 12, 24, tzinfo=UTC),
                metadata={
                    "refType": "master",
                    "gitSha": "bbbb",
                    "completed": False,
                    "summaryJson": json.dumps(
                        {"qualityObservations": 0, "failures": 10}
                    ),
                },
            ),
        ],
        meta=FakeExperimentsMeta(cursor="page-1"),
    )
    page1 = FakeExperimentsResponse(
        data=[
            # Master run with JSON-string metadata (serialized by SDK/API)
            FakeExperiment(
                id="exp-master-ok",
                name="master-ok",
                start_time=datetime(2026, 12, 23, tzinfo=UTC),
                metadata=json.dumps(
                    {
                        "refType": "master",
                        "gitSha": "cccc1234",
                        "caseHash": "hash-base",
                        "model": "gemini-3.5-flash-lite",
                        "promptVersion": "v1",
                        "runs": 3,
                        "completed": True,
                        "summaryJson": json.dumps(
                            {
                                "fieldAccuracy": 0.9,
                                "derivedFieldAccuracy": 0.85,
                                "rejectionCorrect": 0.8,
                                "invalidPayloadBlocked": 1.0,
                                "replyCorrect": 1.0,
                                "qualityObservations": 87,
                                "failures": 0,
                                "p50Ms": 500.0,
                                "p95Ms": 900.0,
                                "inputTokens": 10000,
                                "outputTokens": 2000,
                                "estimatedCostUsd": 0.02,
                            }
                        ),
                    }
                ),
            ),
        ],
        meta=FakeExperimentsMeta(cursor=None),
    )

    client = FakeLangfuseClient(experiment_pages=[page0, page1])
    baseline = find_latest_master_baseline(client, "ds-1")
    assert baseline is not None
    assert baseline["experimentId"] == "exp-master-ok"
    assert baseline["gitSha"] == "cccc1234"
    assert baseline["metrics"]["fieldAccuracy"] == 0.9
    assert len(client.api.experiments.calls) == 2
    assert all(
        call["fields"] == "core,metadata,scores"
        for call in client.api.experiments.calls
    )


def test_find_latest_master_baseline_falls_back_to_scores() -> None:
    page0 = FakeExperimentsResponse(
        data=[
            FakeExperiment(
                id="exp-scores-only",
                name="master-scores",
                start_time=datetime(2026, 12, 23, tzinfo=UTC),
                metadata={
                    "refType": "master",
                    "completed": True,
                    "gitSha": "dddd",
                    "caseHash": "h1",
                    "model": "m1",
                },
                scores=[
                    FakeScore(name="fieldAccuracy", value=0.95),
                    FakeScore(name="qualityObservations", value=29),
                    FakeScore(name="boolScore", value=True),
                ],
            )
        ]
    )
    client = FakeLangfuseClient(experiment_pages=[page0])
    baseline = find_latest_master_baseline(client, "ds-1")
    assert baseline is not None
    assert baseline["metrics"]["fieldAccuracy"] == 0.95
    assert "boolScore" not in baseline["metrics"]


def test_find_latest_master_baseline_decodes_json_encoded_metadata() -> None:
    double_summary = json.dumps(
        json.dumps(
            {
                "fieldAccuracy": 0.91,
                "observations": 87,
                "qualityObservations": 86,
                "failures": 1,
            }
        )
    )
    page0 = FakeExperimentsResponse(
        data=[
            # JSON-encoded "false" must be rejected
            FakeExperiment(
                id="exp-encoded-false",
                name="master-false",
                start_time=datetime(2026, 12, 25, tzinfo=UTC),
                item_count=29,
                metadata={
                    "refType": '"master"',
                    "completed": '"false"',
                    "gitSha": '"99999999"',
                    "summaryJson": double_summary,
                },
            ),
            # JSON-encoded scalar/nested values with numeric-looking gitSha
            FakeExperiment(
                id="exp-encoded-ok",
                name="master-encoded",
                start_time=datetime(2026, 12, 24, tzinfo=UTC),
                item_count=29,
                metadata={
                    "refType": '"master"',
                    "completed": '"true"',
                    "gitSha": '"1234567890"',
                    "caseHash": '"hash-encoded"',
                    "model": '"gemini-3.5-flash-lite"',
                    "promptVersion": '"v2"',
                    "runs": '"3"',
                    "itemCount": '"29"',
                    "observations": '"87"',
                    "prNumber": '"null"',
                    "summaryJson": double_summary,
                },
            ),
        ]
    )
    client = FakeLangfuseClient(experiment_pages=[page0])
    baseline = find_latest_master_baseline(client, "ds-1")
    assert baseline is not None
    assert baseline["experimentId"] == "exp-encoded-ok"
    assert baseline["gitSha"] == "1234567890"
    assert baseline["caseHash"] == "hash-encoded"
    assert baseline["model"] == "gemini-3.5-flash-lite"
    assert baseline["promptVersion"] == "v2"
    assert baseline["runs"] == 3
    assert baseline["itemCount"] == 29
    assert baseline["observations"] == 87
    assert baseline["metrics"]["fieldAccuracy"] == 0.91
    assert baseline["metrics"]["failures"] == 1


def test_find_latest_master_baseline_picks_latest_start_time_and_checks_completion() -> (
    None
):
    page0 = FakeExperimentsResponse(
        data=[
            # Missing completed flag -> rejected
            FakeExperiment(
                id="exp-missing-completed",
                name="master-no-completed",
                start_time=datetime(2026, 12, 26, tzinfo=UTC),
                item_count=2,
                metadata={
                    "refType": "master",
                    "gitSha": "no-comp",
                    "summaryJson": json.dumps(
                        {"observations": 6, "qualityObservations": 6, "failures": 0}
                    ),
                },
            ),
            # item_count mismatch -> rejected
            FakeExperiment(
                id="exp-item-mismatch",
                name="master-partial-items",
                start_time=datetime(2026, 12, 26, tzinfo=UTC),
                item_count=1,
                metadata={
                    "refType": "master",
                    "completed": True,
                    "itemCount": 2,
                    "observations": 6,
                    "summaryJson": json.dumps(
                        {"observations": 6, "qualityObservations": 6, "failures": 0}
                    ),
                },
            ),
            # observations mismatch -> rejected
            FakeExperiment(
                id="exp-obs-mismatch",
                name="master-partial-obs",
                start_time=datetime(2026, 12, 26, tzinfo=UTC),
                item_count=2,
                metadata={
                    "refType": "master",
                    "completed": True,
                    "itemCount": 2,
                    "observations": 6,
                    "summaryJson": json.dumps(
                        {"observations": 4, "qualityObservations": 4, "failures": 0}
                    ),
                },
            ),
            # Older eligible baseline on page 0 (e.g. had recent annotation activity)
            FakeExperiment(
                id="exp-older",
                name="master-older",
                start_time=datetime(2026, 12, 22, tzinfo=UTC),
                item_count=2,
                metadata={
                    "refType": "master",
                    "completed": True,
                    "gitSha": "older-sha",
                    "runs": 3,
                    "itemCount": 2,
                    "observations": 6,
                    "summaryJson": json.dumps(
                        {"observations": 6, "qualityObservations": 6, "failures": 0}
                    ),
                },
            ),
        ],
        meta=FakeExperimentsMeta(cursor="page-1"),
    )
    page1 = FakeExperimentsResponse(
        data=[
            # Newer eligible baseline on page 1 (with partial provider failure)
            FakeExperiment(
                id="exp-newer",
                name="master-newer",
                start_time=datetime(2026, 12, 25, tzinfo=UTC),
                item_count=2,
                metadata={
                    "refType": "master",
                    "completed": True,
                    "gitSha": "newer-sha",
                    "runs": 3,
                    "itemCount": 2,
                    "observations": 6,
                    "summaryJson": json.dumps(
                        {"observations": 6, "qualityObservations": 5, "failures": 1}
                    ),
                },
            ),
        ],
        meta=FakeExperimentsMeta(cursor=None),
    )

    client = FakeLangfuseClient(experiment_pages=[page0, page1])
    baseline = find_latest_master_baseline(client, "ds-1")
    assert baseline is not None
    assert baseline["experimentId"] == "exp-newer"
    assert baseline["gitSha"] == "newer-sha"
    assert baseline["metrics"]["failures"] == 1

    # Excluding exp-newer falls back to exp-older
    baseline_excl = find_latest_master_baseline(
        client, "ds-1", exclude_experiment_id="exp-newer"
    )
    assert baseline_excl is not None
    assert baseline_excl["experimentId"] == "exp-older"


def test_pr_run_upserts_without_archiving_missing_master_items() -> None:
    master_only_item = FakeDatasetItem(
        id=deterministic_item_id(DEFAULT_DATASET_NAME, "master-only-case"),
        dataset_id="ds-semantic-entry-model-cases",
        dataset_name=DEFAULT_DATASET_NAME,
        input={
            "id": "master-only-case",
            "text": "master only",
            "context": CONTEXT,
            "group": "personal",
            "suite": "model",
        },
        expected_output={"status": "rejected", "issues": []},
        metadata={"caseId": "master-only-case"},
        status=DatasetStatus.ACTIVE,
    )
    client = FakeLangfuseClient(exists=True, initial_items=[master_only_item])

    async def fake_provider(payload: Any, context: Any) -> dict[str, Any]:
        return {"raw": RAW, "inputTokens": 60, "outputTokens": 30}

    provider = AsyncMock(side_effect=fake_provider)
    report = run_langfuse_experiment(
        client,
        [SAMPLE_CASES[0]],
        "hash-pr-subset",
        runs=1,
        max_calls=120,
        ref_type="pr",
        pr_number=77,
        git_sha="abcd1234abcd1234abcd1234abcd1234abcd1234",
        provider=provider,
        now=datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC),
    )
    assert report["sync"]["archivedIds"] == []
    assert (
        client.datasets[DEFAULT_DATASET_NAME][master_only_item.id].status
        == DatasetStatus.ACTIVE
    )
    assert provider.await_count == 1
    assert report["metadata"]["itemCount"] == 1
    assert report["metadata"]["observations"] == 1
    assert report["metadata"]["completed"] is True
    assert client.last_dataset_client is not None
    ran_ids = [i.id for i in client.last_dataset_client.last_run_kwargs["items"]]
    assert ran_ids == [deterministic_item_id(DEFAULT_DATASET_NAME, "case-valid")]


def test_compare_with_baseline_no_baseline_and_mismatch_warnings() -> None:
    current = {
        "fieldAccuracy": 0.8,
        "derivedFieldAccuracy": 0.75,
        "rejectionCorrect": 0.9,
        "invalidPayloadBlocked": 1.0,
        "replyCorrect": 1.0,
        "qualityObservations": 87,
        "failures": 0,
        "p50Ms": 550.0,
        "p95Ms": 1000.0,
        "inputTokens": 11000,
        "outputTokens": 2500,
        "estimatedCostUsd": 0.025,
    }
    meta = {
        "caseHash": "hash-pr-1234567890",
        "model": "gemini-3.6-flash",
        "runs": 3,
    }

    no_base = compare_with_baseline(current, meta, None)
    assert no_base["baseline"] is None
    assert any("尚無 master baseline 可比對" in w for w in no_base["warnings"])

    baseline = {
        "gitSha": "base1234",
        "caseHash": "hash-master-abcdef",
        "model": "gemini-3.5-flash-lite",
        "runs": 1,
        "metrics": {
            "fieldAccuracy": 0.9,
            "derivedFieldAccuracy": 0.85,
            "rejectionCorrect": 0.8,
            "invalidPayloadBlocked": 1.0,
            "replyCorrect": 1.0,
            "observations": 29,
            "qualityObservations": 28,
            "failures": 1,
            "p50Ms": 500.0,
            "p95Ms": 900.0,
            "inputTokens": 10000,
            "outputTokens": 2000,
            "estimatedCostUsd": 0.02,
        },
    }
    compared = compare_with_baseline(current, meta, baseline)
    assert compared["deltas"]["fieldAccuracy"] == pytest.approx(-0.1)
    assert compared["deltas"]["rejectionCorrect"] == pytest.approx(0.1)
    assert compared["deltas"]["p50Ms"] == pytest.approx(50.0)
    assert any("caseHash" in w for w in compared["warnings"])
    assert any("model" in w for w in compared["warnings"])
    assert any("runs" in w for w in compared["warnings"])

    md = format_pr_comment(
        {
            "experiment": {"id": "exp-2", "url": "https://lf.example/exp/2"},
            "metadata": {
                "gitSha": "pr123456",
                "caseHash": meta["caseHash"],
                "model": meta["model"],
                "promptVersion": "v1",
                "runs": 3,
            },
            "metrics": {**current, "observations": 87},
            "comparison": compared,
        }
    )
    assert "**Baseline Runs**: `1`（有效觀察數：`28/29`，Provider 失敗數：`1`）" in md
    assert "| Quality Observations | 87 | 28 | +59 |" in md
    assert "| Provider Failures | 0 | 1 | -1 |" in md
    assert "runs 與 master baseline 不一致" in md


def test_bool_values_excluded_from_numeric_deltas_and_formatting() -> None:
    compared = compare_with_baseline(
        {"fieldAccuracy": True, "inputTokens": False, "estimatedCostUsd": True},
        {"runs": True},
        {
            "gitSha": "base",
            "runs": False,
            "metrics": {
                "fieldAccuracy": 0.9,
                "inputTokens": 100,
                "estimatedCostUsd": 0.01,
            },
        },
    )
    assert compared["deltas"]["fieldAccuracy"] is None
    assert compared["deltas"]["inputTokens"] is None
    assert compared["deltas"]["estimatedCostUsd"] is None
    assert not any("runs" in w for w in compared["warnings"])

    md = format_pr_comment(
        {
            "experiment": {"id": "exp-bool", "url": None},
            "metadata": {
                "gitSha": "abc",
                "caseHash": "h",
                "model": "m",
                "promptVersion": "v1",
                "runs": 1,
            },
            "metrics": {
                "fieldAccuracy": True,
                "p50Ms": False,
                "inputTokens": True,
                "estimatedCostUsd": True,
                "observations": 1,
                "qualityObservations": 1,
                "failures": 0,
            },
            "comparison": compared,
        }
    )
    assert "| Field Accuracy (harness) | N/A | 90.0% | — |" in md
    assert "| Input Tokens | N/A | 100 | — |" in md
    assert "| Estimated Cost (USD) | unknown | $0.010000 | — |" in md


def test_parse_pricing_strips_whitespace_source_and_as_of() -> None:
    with pytest.raises(ValueError, match="Record pricing source and date"):
        parse_pricing_from_env(
            {
                "SEMANTIC_INPUT_USD_PER_MILLION": "0.10",
                "SEMANTIC_OUTPUT_USD_PER_MILLION": "0.40",
                "SEMANTIC_PRICING_SOURCE": "   ",
                "SEMANTIC_PRICING_AS_OF": "2026-12-26",
            }
        )


@pytest.mark.parametrize("runs,max_calls", [(5, 120), (0, 120), (1, 121)])
def test_call_cap_violation_rejected_before_provider_calls(
    runs: int, max_calls: int, capsys: pytest.CaptureFixture[str]
) -> None:
    provider = AsyncMock(side_effect=AssertionError("provider must not be called"))
    client = FakeLangfuseClient(exists=True)
    _, cases, _ = load_model_cases()
    assert len(cases) == 37

    code = main(
        ["run", "--runs", str(runs), "--max-calls", str(max_calls)],
        env={},
        client=client,
        provider=provider,
    )
    assert code == 2
    provider.assert_not_awaited()
    assert "Error:" in capsys.readouterr().err


def test_missing_config_exits_nonzero_without_leaking_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_val = "super-secret-value-never-print"
    code = main(
        ["run", "--runs", "1"],
        env={"LANGFUSE_SECRET_KEY": secret_val},
    )
    assert code == 2
    stderr = capsys.readouterr().err
    assert "GEMINI_API_KEY" in stderr
    assert "LANGFUSE_PUBLIC_KEY" in stderr
    assert secret_val not in stderr


def test_exit_codes_advisory_regression_and_partial_vs_all_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "semantic_entry.eval_langfuse.load_model_cases",
        lambda: (Path("model-cases.json"), SAMPLE_CASES, "hash-pr"),
    )

    # 1. Regression + partial failure => exit 0 (advisory)
    baseline_page = FakeExperimentsResponse(
        data=[
            FakeExperiment(
                id="exp-master",
                name="master",
                start_time=datetime(2026, 12, 24, tzinfo=UTC),
                metadata={
                    "refType": "master",
                    "gitSha": "aaaa1111",
                    "caseHash": "hash-master",
                    "model": "gemini-3.5-flash-lite",
                    "completed": True,
                    "summaryJson": json.dumps(
                        {
                            "fieldAccuracy": 1.0,
                            "derivedFieldAccuracy": 1.0,
                            "rejectionCorrect": 1.0,
                            "invalidPayloadBlocked": 1.0,
                            "qualityObservations": 2,
                            "failures": 0,
                            "p50Ms": 100.0,
                            "p95Ms": 150.0,
                            "inputTokens": 100,
                            "outputTokens": 50,
                            "estimatedCostUsd": None,
                        }
                    ),
                },
            )
        ]
    )
    client = FakeLangfuseClient(exists=False, experiment_pages=[baseline_page])
    calls = {"n": 0}

    async def partial_fail_provider(payload: Any, context: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("transient provider failure")
        # Return wrong amount to simulate a score regression
        return {"raw": {**RAW, "amount": 999}, "inputTokens": 50, "outputTokens": 20}

    report_out = tmp_path / "report.json"
    comment_out = tmp_path / "comment.md"
    code = main(
        [
            "run",
            "--runs",
            "1",
            "--ref-type",
            "pr",
            "--pr-number",
            "42",
            "--git-sha",
            "bbbb2222",
            "--report-out",
            str(report_out),
            "--comment-out",
            str(comment_out),
        ],
        env={},
        client=client,
        provider=partial_fail_provider,
    )
    assert code == 0
    report = json.loads(report_out.read_text())
    assert report["metrics"]["failures"] == 1
    assert report["metrics"]["qualityObservations"] == 1
    comment = comment_out.read_text()
    assert COMMENT_MARKER in comment
    assert "Advisory" in comment
    assert "bbbb2222" in comment
    assert "aaaa1111" in comment
    assert "hash-pr" in comment
    assert "caseHash" in comment
    assert "unknown" in comment
    assert (
        "https://langfuse.example.test/project/p1/experiments/results?baseline=exp-1"
        in comment
    )

    # 2. All provider calls fail => exit 1
    all_fail_client = FakeLangfuseClient(exists=False)
    all_fail_provider = AsyncMock(side_effect=RuntimeError("down"))
    code_fail = main(
        [
            "run",
            "--runs",
            "1",
            "--ref-type",
            "master",
            "--git-sha",
            "cccc3333",
            "--report-out",
            str(tmp_path / "fail-report.json"),
        ],
        env={},
        client=all_fail_client,
        provider=all_fail_provider,
    )
    assert code_fail == 1


def test_format_pr_comment_without_baseline_includes_all_required_fields() -> None:
    report = {
        "experiment": {"id": "exp-9", "url": "https://lf.example/exp/9"},
        "metadata": {
            "gitSha": "deadbeef1234",
            "refType": "pr",
            "prNumber": 7,
            "caseHash": "abc123def456",
            "model": "gemini-3.5-flash-lite",
            "promptVersion": "v2",
            "runs": 3,
        },
        "metrics": {
            "fieldAccuracy": 0.92,
            "derivedFieldAccuracy": 0.88,
            "rejectionCorrect": 0.9,
            "invalidPayloadBlocked": 1.0,
            "replyCorrect": 0.5,
            "observations": 87,
            "qualityObservations": 86,
            "failures": 1,
            "p50Ms": 420.0,
            "p95Ms": 980.0,
            "inputTokens": 5000,
            "outputTokens": 1200,
            "estimatedCostUsd": None,
        },
        "comparison": {
            "baseline": None,
            "deltas": {},
            "warnings": ["尚無 master baseline 可比對"],
        },
    }
    md = format_pr_comment(report)
    assert md.startswith(COMMENT_MARKER)
    for expected in (
        "deadbeef1234",
        "尚無 master baseline 可比對",
        "abc123def456",
        "86/87",
        "Provider 失敗數：`1`",
        "92.0%",
        "420 ms",
        "980 ms",
        "unknown",
        "https://lf.example/exp/9",
        "不會阻擋合併",
    ):
        assert expected in md


def test_upsert_pr_comment_creates_and_updates_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests_log: list[tuple[str, str, dict[str, Any] | None]] = []

    def make_resp(obj: Any) -> Any:
        raw = json.dumps(obj).encode("utf-8")

        class _Resp(io.BytesIO):
            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: Any) -> None:
                self.close()

        return _Resp(raw)

    # Scenario 1: no existing marker comment -> POST
    def fake_urlopen_create(req: Any, timeout: int = 30) -> Any:
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        requests_log.append((req.get_method(), req.full_url, payload))
        if req.get_method() == "GET":
            return make_resp([{"id": 10, "body": "unrelated human comment"}])
        return make_resp(
            {"id": 99, "html_url": "https://github.com/o/r/pull/5#issuecomment-99"}
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_create)
    res_create = upsert_pr_comment(
        "owner/repo", 5, f"{COMMENT_MARKER}\nhello", "tok-secret"
    )
    assert res_create["action"] == "created"
    assert res_create["commentId"] == 99
    assert requests_log[-1][0] == "POST"
    assert requests_log[-1][1].endswith("/repos/owner/repo/issues/5/comments")

    # Scenario 2: existing bot marker comment on page 2 -> PATCH
    requests_log.clear()
    page1_comments = [
        {"id": i, "user": {"login": "octocat", "type": "User"}, "body": f"other {i}"}
        for i in range(1, 101)
    ]
    page2_comments = [
        {
            "id": 205,
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "body": f"\n  {COMMENT_MARKER}\nold body",
        }
    ]

    def fake_urlopen_update(req: Any, timeout: int = 30) -> Any:
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        requests_log.append((req.get_method(), req.full_url, payload))
        if req.get_method() == "GET" and "&page=1" in req.full_url:
            return make_resp(page1_comments)
        if req.get_method() == "GET" and "&page=2" in req.full_url:
            return make_resp(page2_comments)
        return make_resp(
            {"id": 205, "html_url": "https://github.com/o/r/pull/5#issuecomment-205"}
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_update)
    res_update = upsert_pr_comment("owner/repo", 5, "updated body", "tok-secret")
    assert res_update["action"] == "updated"
    assert res_update["commentId"] == 205
    assert requests_log[-1][0] == "PATCH"
    assert requests_log[-1][1].endswith("/repos/owner/repo/issues/comments/205")
    assert requests_log[-1][2] == {"body": f"{COMMENT_MARKER}\nupdated body"}


def test_upsert_pr_comment_ignores_third_party_and_quoted_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests_log: list[tuple[str, str, dict[str, Any] | None]] = []

    def make_resp(obj: Any) -> Any:
        raw = json.dumps(obj).encode("utf-8")

        class _Resp(io.BytesIO):
            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: Any) -> None:
                self.close()

        return _Resp(raw)

    existing_comments = [
        # Third-party user spoofing marker at start -> must be ignored
        {
            "id": 301,
            "user": {"login": "external-user", "type": "User"},
            "body": f"{COMMENT_MARKER}\nspoofed",
        },
        # Another bot with marker at start -> must be ignored
        {
            "id": 302,
            "user": {"login": "other-bot[bot]", "type": "Bot"},
            "body": f"{COMMENT_MARKER}\nfrom another bot",
        },
        # github-actions[bot] quoting marker later in body -> must be ignored
        {
            "id": 303,
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "body": f"Quoted output:\n> {COMMENT_MARKER}\nnot at start",
        },
    ]

    def fake_urlopen(req: Any, timeout: int = 30) -> Any:
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        requests_log.append((req.get_method(), req.full_url, payload))
        if req.get_method() == "GET":
            return make_resp(existing_comments)
        return make_resp(
            {"id": 400, "html_url": "https://github.com/o/r/pull/5#issuecomment-400"}
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = upsert_pr_comment("owner/repo", 5, "fresh report", "tok-secret")
    assert res["action"] == "created"
    assert res["commentId"] == 400
    assert requests_log[-1][0] == "POST"
    assert requests_log[-1][1].endswith("/repos/owner/repo/issues/5/comments")


def test_scheduled_correct_exported_to_langfuse_and_pr_comment() -> None:
    base_summary = summarize(
        [
            {
                **score_case(
                    {"status": "valid", "fields": {"amount": 851}},
                    RAW,
                    {"status": "valid", "expense": {"amount": 851}},
                ),
                "inputTokens": 10,
                "outputTokens": 5,
                "elapsedMs": 100.0,
            }
        ]
    )
    assert extract_metrics(base_summary)["scheduledCorrect"] is None
    comment_without = format_pr_comment(
        {
            "metadata": {
                "gitSha": "abc1234",
                "caseHash": "hash",
                "model": "m",
                "promptVersion": "v",
                "runs": 1,
            },
            "metrics": extract_metrics(base_summary),
            "experiment": {"url": None},
            "comparison": {"baseline": None, "deltas": {}, "warnings": []},
        }
    )
    assert "Scheduled Correct" not in comment_without

    sched_summary = summarize(
        [
            {
                "expectedEligible": False,
                "baselineEligible": False,
                "harnessEligible": False,
                "baselineFields": 0,
                "harnessFields": 0,
                "commonFields": 0,
                "derivedFields": 0,
                "derivedTotal": 0,
                "rejectionCorrect": False,
                "scheduledCorrect": True,
                "inputTokens": 20,
                "outputTokens": 10,
                "elapsedMs": 120.0,
            },
            {
                "expectedEligible": False,
                "baselineEligible": False,
                "harnessEligible": False,
                "baselineFields": 0,
                "harnessFields": 0,
                "commonFields": 0,
                "derivedFields": 0,
                "derivedTotal": 0,
                "rejectionCorrect": False,
                "scheduledCorrect": False,
                "inputTokens": 20,
                "outputTokens": 10,
                "elapsedMs": 150.0,
            },
        ]
    )
    metrics = extract_metrics(sched_summary)
    assert metrics["scheduledCorrect"] == 0.5
    run_evals = make_run_evaluator(
        {
            "inputUsdPerMillion": None,
            "outputUsdPerMillion": None,
            "source": None,
            "asOf": None,
        }
    )(
        item_results=[
            ExperimentItemResult(
                item=FakeDatasetItem("1", "ds", "n", {}, {}, {}),
                output={
                    "observations": [
                        {
                            "score": {
                                "expectedEligible": False,
                                "baselineEligible": False,
                                "harnessEligible": False,
                                "baselineFields": 0,
                                "harnessFields": 0,
                                "commonFields": 0,
                                "derivedFields": 0,
                                "derivedTotal": 0,
                                "rejectionCorrect": False,
                                "scheduledCorrect": True,
                                "inputTokens": 20,
                                "outputTokens": 10,
                                "elapsedMs": 120.0,
                            }
                        }
                    ]
                },
                evaluations=[],
                trace_id="t1",
            )
        ]
    )
    sched_scores = [e for e in run_evals if e.name == "scheduledCorrect"]
    assert len(sched_scores) == 1
    assert sched_scores[0].value == 1.0
    assert sched_scores[0].comment == "1/1"

    comment_with = format_pr_comment(
        {
            "metadata": {
                "gitSha": "abc1234",
                "caseHash": "hash",
                "model": "m",
                "promptVersion": "v",
                "runs": 1,
            },
            "metrics": metrics,
            "experiment": {"url": None},
            "comparison": {"baseline": None, "deltas": {}, "warnings": []},
        }
    )
    assert "| Scheduled Correct | 50.0% | — | — |" in comment_with


def test_run_langfuse_experiment_rejects_over_cap_before_dataset_sync() -> None:
    _, cases, case_hash = load_model_cases()

    class GuardClient:
        def get_dataset(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("dataset sync must not run when cap is exceeded")

        def create_dataset(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("dataset sync must not run when cap is exceeded")

    with pytest.raises(ValueError, match="120"):
        run_langfuse_experiment(
            GuardClient(),
            cases,
            case_hash,
            runs=4,
            max_calls=120,
            provider=AsyncMock(),
        )


def test_default_sync_still_uses_public_cases() -> None:
    client = FakeLangfuseClient()
    assert main(["sync"], env={}, client=client) == 0
    _, cases, digest = load_model_cases()
    assert len(client.datasets[DEFAULT_DATASET_NAME]) == len(cases)
    assert client.upsert_calls[0]["metadata"]["caseHash"] == digest


def _private_item(key: str, data: Any) -> FakeDatasetItem:
    return FakeDatasetItem(
        key,
        "ds-bank",
        "bank",
        data,
        json.dumps({"status": "valid", "fields": {"amount": 851}}),
        {"referenceDate": "2026-02-01"},
    )


CHECK = ["check", "--dataset-name", "bank"]
RUN = ["run", "--from-dataset", "--dataset-name", "bank", "--git-sha", "abc"]


def test_dataset_experiment(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client = FakeLangfuseClient()
    history = [
        {"question": "哪天？", "answer": "昨天"},
        {"question": "多少？", "answer": "851"},
    ]
    trace = [
        {"role": role, "content": turn[field]}
        for turn in history
        for role, field in (("assistant", "question"), ("user", "answer"))
    ] + [
        {"role": "assistant", "content": '{"drafts":[]}'},
        {"role": "user", "content": "[revise] 私有午餐"},
    ]
    case = _private_item(
        "one", {"text": "測試午餐", "context": CONTEXT, "id": "wrong", "group": " "}
    )
    archived = _private_item("old", {"text": "archived"})
    archived.status = DatasetStatus.ARCHIVED
    missing = _private_item("missing", {"text": "secret"})
    missing.metadata = {}
    bad = _private_item("bad", {"text": "secret"})
    bad.expected_output = {"status": "valid", "fields": []}
    client.datasets["bank"] = {
        i.id: i
        for i in [case, _private_item("two", json.dumps(trace)), archived, missing, bad]
    }
    provider = AsyncMock(
        return_value={"raw": RAW, "inputTokens": 50, "outputTokens": 20}
    )
    report = tmp_path / "report.json"
    comment = tmp_path / "comment.md"
    with patch("semantic_entry.eval_langfuse.sync_dataset") as sync:
        assert (
            main(
                [*RUN, "--runs", "2", "--max-calls", "3"],
                client=client,
                provider=provider,
                env={},
            )
            != 0
        )
        provider.assert_not_awaited()
        assert (
            main(
                [
                    *RUN,
                    "--runs",
                    "2",
                    "--max-calls",
                    "4",
                    "--report-out",
                    str(report),
                    "--ref-type",
                    "pr",
                    "--comment-out",
                    str(comment),
                ],
                client=client,
                provider=provider,
                env={},
            )
            == 0
        )
        sync.assert_not_called()
    assert not client.created_datasets and not client.upsert_calls
    assert client.api.experiments.calls[0]["dataset_id"] == "ds-bank"
    assert provider.await_count == 4
    for call in provider.await_args_list:
        payload, context = call.args
        if payload == "測試午餐":
            # Input context.today wins over metadata referenceDate.
            assert context["today"] == context["referenceDate"] == CONTEXT["today"]
        else:
            assert json.loads(payload) == {"text": "私有午餐", "history": history}
            assert context["today"] == context["referenceDate"] == "2026-02-01"
            assert context["currentUserEmail"] == "a@example.test"
            assert [c["name"] for c in context["categories"]] == [
                "餐飲",
                "交通",
                "生活用品",
                "其他",
            ]
    assert client.last_dataset_client
    assert [item.id for item in client.last_dataset_client.items] == ["one", "two"]
    result = json.loads(report.read_text())
    assert result["paidCalls"] == 4
    assert [i["id"] for i in result["validation"]["invalid"]] == ["missing", "bad"]
    captured = capsys.readouterr()
    output = captured.out + captured.err + report.read_text() + comment.read_text()
    assert all(
        word not in output for word in ("secret", "私有午餐", "測試午餐", "哪天？")
    )


def test_dataset_input_dates() -> None:
    item = _private_item(
        "one", {"text": "member_1 a@EXAMPLE.TEST。", "today": "2026-01-01"}
    )
    item.metadata = {}
    context = _dataset_case(item, "one")["context"]
    assert context["today"] == context["referenceDate"] == "2026-01-01"
    item.metadata = {"referenceDate": "2026-01-03"}
    context = _dataset_case(item, "one")["context"]
    assert context["today"] == context["referenceDate"] == "2026-01-01"
    item.input["referenceDate"] = "2026-01-02"
    context = _dataset_case(item, "one")["context"]
    assert context["today"] == "2026-01-01"
    assert context["referenceDate"] == "2026-01-02"
    item.input["context"] = {**CONTEXT, "referenceDate": "2026-01-04"}
    context = _dataset_case(item, "one")["context"]
    assert context["today"] == CONTEXT["today"]
    assert context["referenceDate"] == "2026-01-04"


@pytest.mark.parametrize(
    "change, reason",
    [
        *[
            ({"input": {"text": text}}, "privacy violation")
            for text in (
                '"alice"@private.org',
                "a@例子.公司",
                "a@example.test。org",
                "a@example.test．org",
                "a@example.test｡org",
                "a@local",
                "%22alice%22%2540private.org",
                "a%40%E4%BE%8B%E5%AD%90.公司",
                "a@example.test%25E3%2580%2582org",
            )
        ],
        (
            {
                "metadata": {
                    "referenceDate": "2026-01-01",
                    "nested": [{"a@例子.公司": 1}],
                }
            },
            "privacy violation",
        ),
        (
            {
                "expected_output": {
                    "status": "valid",
                    "fields": {"shares_json": {'"alice"@private.org': 1}},
                }
            },
            "privacy violation",
        ),
        *[
            ({"expected_output": expected}, "invalid expected_output")
            for expected in (
                {"status": "valid", "fields": {"amunt": 1}},
                {"status": "valid", "fields": {"amount": []}},
                {"status": "valid", "fields": {"amount": True}},
                {
                    "status": "valid",
                    "fields": {"shares_json": {"member_1": float("inf")}},
                },
                {"status": "valid", "fields": {}},
                {"status": "needs_input", "unknown": 1},
                {"status": "scheduled_created", "fields": {"recurrence_weekday": True}},
                {"status": "reply", "replyContainsAnyPerGroup": []},
                {"status": "reply", "replyContainsAnyPerGroup": [[]]},
                {"status": "reply", "replyContainsAnyPerGroup": [[""]]},
                {"status": "rejected", "issues": []},
            )
        ],
        (
            {
                "input": {
                    "text": "x",
                    "today": "bad",
                    "referenceDate": "2026-01-01",
                    "context": CONTEXT,
                }
            },
            "missing or invalid referenceDate/today",
        ),
    ],
)
def test_invalid_private_run(
    change: dict[str, Any], reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Mock()
    provider = AsyncMock()
    client.get_dataset.return_value.items = [
        {**vars(_private_item("bad", {"text": "x"})), **change, "status": "ACTIVE"}
    ]
    assert main(RUN, client=client, provider=provider, env={}) != 0
    assert json.loads(capsys.readouterr().out)["invalid"] == [
        {"id": "bad", "reason": reason}
    ]
    provider.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"input": {"text": "x%2540example.org"}},
        {"expected_output": {"status": "needs_input", "extra": "x@example.org"}},
        *[
            {"metadata": {"referenceDate": "2026-01-01", "path": path}}
            for path in ("uploads/", "UPLOADS/", "uploads%2F", "uploads%252F")
        ],
        {"expected_output": None},
        {"expected_output": {"status": "reply", "replyContainsAnyPerGroup": [1]}},
        {"expected_output": {"status": "rejected", "issues": [{}]}},
        {"metadata": {"referenceDate": "2026-02-30"}},
        {"input": {"text": "x", "context": {}}},
        {"input": {"text": "x", "history": [{"question": "a", "answer": "b"}] * 4}},
        {"input": [{"role": "user", "content": "[unknown] x"}]},
        {"input": [{"role": "user", "content": "x…[truncated]"}]},
        {
            "input": [
                {"role": "assistant", "content": "x…[truncated]"},
                {"role": "user", "content": "y"},
                {"role": "user", "content": "z"},
            ]
        },
        {"input": [{"role": "assistant", "content": "x"}]},
        {"input": [{"role": "user", "content": "[commit: 1 drafts] []"}]},
        {"input": [{"role": "user", "content": "[analyze] x [images: 1]"}]},
        {
            "input": [
                {"role": "assistant", "content": "x"},
                {"role": "user", "content": "[analyze] y"},
            ]
        },
    ],
)
def test_dataset_validation(
    change: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    client = Mock()
    item = {
        **vars(_private_item("test", [{"role": "user", "content": "[analyze] 午餐"}])),
        "status": "ACTIVE",
    }
    dataset = client.get_dataset.return_value
    with (
        patch("semantic_entry.eval_langfuse._LiveProviderContext") as factory,
        patch(
            "semantic_entry.eval_langfuse.build_langfuse_client", return_value=client
        ) as build,
    ):
        dataset.items = [item]
        assert main(CHECK, env={}) == 0
        build.assert_called_once_with({}, require_gemini=False)
        dataset.items = [item, {**item, **change, "id": "bad"}]
        assert main(CHECK, env={}) != 0
        assert len(dataset.items) == 2
        dataset.items = [{**item, **change}]
        assert main(RUN, client=client, env={}) != 0
        factory.assert_not_called()
    dataset.run_experiment.assert_not_called()
    assert all(c[0] == "get_dataset" for c in client.mock_calls)
    captured = capsys.readouterr()
    good, mixed, empty = map(json.loads, captured.out.splitlines())
    assert good == {"validCount": 1, "invalidCount": 0, "invalid": []}
    assert mixed["validCount"] == mixed["invalidCount"] == 1
    assert empty["invalidCount"] == 1 and empty["validCount"] == 0
    assert set(empty["invalid"][0]) == {"id", "reason"}
    assert "No valid ACTIVE" in captured.err


def test_dataset_options_and_redaction(capsys: pytest.CaptureFixture[str]) -> None:
    client = Mock()
    for args in (["run", "--from-dataset"], ["sync", "--from-dataset"], ["check"]):
        with pytest.raises(SystemExit):
            main(args, env={"LANGFUSE_EVAL_DATASET": "public"}, client=client)
    client.get_dataset.assert_not_called()
    client.get_dataset.side_effect = ValueError("secret conversation")
    assert main(CHECK, env={}, client=client) != 0
    assert "secret conversation" not in capsys.readouterr().err
