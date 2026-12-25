from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[3]
    / ".github"
    / "workflows"
    / "semantic-entry-live-eval.yml"
)
CHECK_WORKFLOW_PATH = (
    Path(__file__).resolve().parents[3]
    / ".github"
    / "workflows"
    / "semantic-entry-check.yml"
)


def _load_workflow() -> dict[str, Any]:
    parsed = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def test_workflow_triggers_only_workflow_dispatch() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    parsed = _load_workflow()
    # PyYAML 1.1 parses unquoted `on:` as boolean True.
    triggers = parsed.get(True) if True in parsed else parsed.get("on")
    assert isinstance(triggers, dict)
    assert set(triggers.keys()) == {"workflow_dispatch"}
    inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
    assert {"pr_number", "runs", "dataset_name"} <= set(inputs.keys())
    assert "pull_request_target" not in text


def test_workflow_permissions_are_minimal() -> None:
    parsed = _load_workflow()
    assert parsed.get("permissions") == {
        "contents": "read",
        "pull-requests": "write",
    }


def test_workflow_security_guards_environment_and_fork_check() -> None:
    parsed = _load_workflow()
    jobs = parsed.get("jobs") or {}
    assert set(jobs.keys()) == {"live-eval"}
    job = jobs["live-eval"]
    assert job.get("if") == "github.ref == 'refs/heads/master'"
    assert job.get("environment") == "semantic-entry-eval"

    steps = job.get("steps") or []
    assert isinstance(steps, list) and steps

    resolve_step = next(s for s in steps if s.get("id") == "resolve")
    resolve_run = str(resolve_step.get("run") or "")
    assert "head_full != repo" in resolve_run
    assert "base_full != repo" in resolve_run
    assert "len(dataset_name) > 200" in resolve_run

    checkout_step = next(
        s for s in steps if str(s.get("uses") or "").startswith("actions/checkout@")
    )
    assert checkout_step["uses"] == "actions/checkout@v4"
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False

    # Setup-uv pin matches semantic-entry-check.yml
    check_text = CHECK_WORKFLOW_PATH.read_text(encoding="utf-8")
    uv_pin = re.search(r"astral-sh/setup-uv@[0-9a-f]{40}", check_text)
    assert uv_pin is not None
    uv_step = next(
        s for s in steps if str(s.get("uses") or "").startswith("astral-sh/setup-uv@")
    )
    assert uv_step["uses"] == uv_pin.group(0)
    assert (uv_step.get("with") or {}).get("version") == "0.12.7"


def test_workflow_inputs_never_interpolated_in_run_scripts() -> None:
    parsed = _load_workflow()
    steps = parsed["jobs"]["live-eval"]["steps"]
    for step in steps:
        run_script = step.get("run")
        if run_script is not None:
            assert "${{ inputs." not in str(run_script), (
                f"Direct inputs interpolation in run script of step {step.get('name')}"
            )

    resolve_step = next(s for s in steps if s.get("id") == "resolve")
    resolve_env = resolve_step.get("env") or {}
    assert resolve_env.get("INPUT_PR_NUMBER") == "${{ inputs.pr_number }}"
    assert resolve_env.get("INPUT_RUNS") == "${{ inputs.runs }}"
    assert resolve_env.get("INPUT_DATASET_NAME") == "${{ inputs.dataset_name }}"
