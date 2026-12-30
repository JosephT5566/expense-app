import asyncio
import json
import subprocess
import sys
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from semantic_entry import eval_enrich
from semantic_entry.eval_enrich import (
    enrich_main,
    enrich_result,
    run_enrich_evaluation,
)
from semantic_entry.graph import Dependencies, invoke

CASES_PATH = Path(__file__).parents[1] / "evals/enrich-cases.json"
CASES = json.loads(CASES_PATH.read_text())
REQUEST_ID = "12345678-1234-4123-8123-123456789abc"


def test_all_enrich_fixtures_pass_without_network_or_keys(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("SEMANTIC_AI_GATEWAY_URL", raising=False)
    assert len(CASES) == 27
    assert len({c["id"] for c in CASES}) == 27
    result = run_enrich_evaluation(CASES, runs=3, max_calls=120)
    assert result["paidCalls"] == 0
    assert result["summary"] == {
        "observations": len(CASES) * 3,
        "passed": len(CASES) * 3,
        "failures": 0,
    }
    assert all(o["passed"] for o in result["observations"])


def test_expectation_mismatch_fails_suite_and_cli(tmp_path):
    broken = deepcopy(CASES[:1])
    broken[0]["expected"]["fields"]["amount"] = 9999
    assert run_enrich_evaluation(broken)["summary"]["failures"] == 1

    with patch(
        "semantic_entry.eval_enrich.Path.read_bytes",
        return_value=json.dumps(broken).encode(),
    ):
        with pytest.raises(SystemExit) as exc:
            asyncio.run(
                enrich_main(
                    Namespace(mode="fixture", out=tmp_path, runs=1, max_calls=120)
                )
            )
    assert exc.value.code == 1


@pytest.mark.parametrize(
    "bad_cases",
    [
        [],
        [CASES[0], CASES[0]],
        [{k: v for k, v in CASES[0].items() if k != "raw"}],
        [
            {
                **CASES[0],
                "expected": {
                    "status": "valid",
                    "fields": {"note": "missing required"},
                },
            }
        ],
    ],
)
def test_invalid_cases_raise_value_error(bad_cases):
    with pytest.raises(ValueError):
        run_enrich_evaluation(bad_cases)


def test_disabling_enrich_fails_unit_price_and_date_cases(monkeypatch):
    monkeypatch.setattr(
        eval_enrich,
        "enrich_extraction",
        lambda raw, text, context, history=None: deepcopy(raw),
    )
    result = run_enrich_evaluation(CASES, runs=1, max_calls=120)
    failed_groups = {o["group"] for o in result["observations"] if not o["passed"]}
    assert result["summary"]["failures"] > 0
    assert "unit_price_and_split" in failed_groups
    assert "date_parse" in failed_groups
    assert "multi_weekday" in failed_groups


async def test_enrich_suite_rejects_live_before_provider_or_env(tmp_path):
    with pytest.raises(ValueError, match="only supports fixture"):
        await enrich_main(Namespace(mode="live", out=tmp_path, runs=1, max_calls=120))
    assert list(tmp_path.iterdir()) == []


def test_enrich_cli_writes_artifacts_and_exits_zero(tmp_path):
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "semantic_entry.evaluation",
            "--mode",
            "fixture",
            "--suite",
            "enrich",
            "--out",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    payload = json.loads(process.stdout)
    assert payload["caseIds"] == 27
    assert payload["observations"] == 81
    assert payload["failures"] == 0
    assert payload["paidCalls"] == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["caseSuite"] == "enrich"
    assert manifest["caseFile"] == "enrich-cases.json"
    assert manifest["paidCalls"] == 0
    assert len(manifest["caseHash"]) == 64
    assert len(json.loads((tmp_path / "observations.json").read_text())) == 81


def test_enrich_cli_rejects_live_mode(tmp_path):
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "semantic_entry.evaluation",
            "--mode",
            "live",
            "--suite",
            "enrich",
            "--out",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode != 0
    assert "only supports fixture" in process.stderr
    assert list(tmp_path.iterdir()) == []


async def test_default_fixture_main_runs_normalizer_and_enrich_suite(
    tmp_path, monkeypatch
):
    from semantic_entry import evaluation

    monkeypatch.setattr(
        sys, "argv", ["evaluation", "--mode", "fixture", "--out", str(tmp_path)]
    )
    with patch(
        "semantic_entry.evaluation.subprocess.check_output", return_value="deadbeef\n"
    ):
        await evaluation.main()

    assert (tmp_path / "manifest.json").exists()
    assert (tmp_path / "summary.json").exists()
    assert (tmp_path / "observations.json").exists()
    assert json.loads((tmp_path / "manifest.json").read_text())["caseSuite"] == (
        "normalizer"
    )
    assert len(json.loads((tmp_path / "observations.json").read_text())) == 120

    enrich_dir = tmp_path / "enrich"
    assert json.loads((enrich_dir / "manifest.json").read_text())["caseSuite"] == (
        "enrich"
    )
    assert json.loads((enrich_dir / "summary.json").read_text()) == {
        "observations": 81,
        "passed": 81,
        "failures": 0,
    }


async def test_default_fixture_main_exits_nonzero_when_enrich_fails(
    tmp_path, monkeypatch
):
    from semantic_entry import evaluation

    broken = deepcopy(CASES[:1])
    broken[0]["expected"]["fields"]["amount"] = 9999
    monkeypatch.setattr(
        sys, "argv", ["evaluation", "--mode", "fixture", "--out", str(tmp_path)]
    )
    with (
        patch(
            "semantic_entry.evaluation.subprocess.check_output",
            return_value="deadbeef\n",
        ),
        patch(
            "semantic_entry.eval_enrich.Path.read_bytes",
            return_value=json.dumps(broken).encode(),
        ),
    ):
        with pytest.raises(SystemExit) as exc:
            await evaluation.main()
    assert exc.value.code == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_enrich_cases_match_v3_graph_with_fake_adapter(case):
    suite_result = enrich_result(case)

    adapter = Mock()
    adapter.authenticate = AsyncMock(
        return_value={"id": "a", "email": case["context"]["currentUserEmail"]}
    )
    adapter.load_context = AsyncMock(return_value=deepcopy(case["context"]))
    adapter.lookup_completed = AsyncMock(return_value=None)
    adapter.consume_quota = AsyncMock(return_value=True)

    async def fake_persist(_request_id, _digest, expense):
        return {"expense": expense, "replayed": False}

    adapter.persist_expense = AsyncMock(side_effect=fake_persist)
    extract = AsyncMock(
        return_value={
            "raw": deepcopy(case["raw"]),
            "model": "synthetic",
            "inputTokens": None,
            "outputTokens": None,
        }
    )
    deps = Dependencies(Mock(return_value=adapter), extract, Mock(), router_mode="off")

    request = {"requestId": REQUEST_ID, "text": case["text"]}
    if case.get("history"):
        request["history"] = deepcopy(case["history"])
    if case["context"].get("referenceDate"):
        request["referenceDate"] = case["context"]["referenceDate"]

    graph_result = await invoke(request, "synthetic-token", deps, version3=True)
    assert extract.await_count == 1

    expected = case["expected"]
    if expected["status"] == "valid":
        assert suite_result["status"] == "valid"
        assert graph_result["status"] == "created"
        adapter.persist_expense.assert_awaited_once()
        persisted = adapter.persist_expense.call_args.args[2]
        assert persisted == suite_result["expense"]
        for field, value in expected["fields"].items():
            assert persisted[field] == value
            assert graph_result["expense"][field] == value
    else:
        assert suite_result["status"] == "needs_input"
        assert graph_result["status"] == "needs_input"
        adapter.persist_expense.assert_not_awaited()
        assert sorted(
            (i["field"], i["code"]) for i in graph_result["issues"]
        ) == sorted((i["field"], i["code"]) for i in suite_result["issues"])
        assert graph_result["question"] == suite_result["question"]
        if "purpose" in expected:
            assert graph_result["purpose"] == expected["purpose"]
        for part in expected.get("questionContains", []):
            assert part in graph_result["question"]
        for part in expected.get("questionExcludes", []):
            assert part not in graph_result["question"]
