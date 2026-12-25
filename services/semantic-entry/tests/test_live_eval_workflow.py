from __future__ import annotations

import re
from pathlib import Path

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


def _top_level_block(text: str, key: str) -> str:
    lines = text.splitlines()
    start: int | None = None
    for idx, line in enumerate(lines):
        if line == f"{key}:" or line.startswith(f"{key}: "):
            start = idx
            break
    assert start is not None, f"Missing top-level section '{key}:'"
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        block.append(line)
    return "\n".join(block)


def test_workflow_triggers_only_workflow_dispatch() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    on_block = _top_level_block(text, "on")
    assert "workflow_dispatch:" in on_block
    for forbidden in ("pull_request:", "pull_request_target:", "push:", "schedule:"):
        assert forbidden not in on_block
    assert "pull_request_target" not in text


def test_workflow_permissions_are_minimal() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    perm_block = _top_level_block(text, "permissions")
    entries = {}
    for line in perm_block.splitlines()[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        k, v = stripped.split(":", 1)
        entries[k.strip()] = v.strip()
    assert entries == {
        "contents": "read",
        "pull-requests": "write",
    }


def test_workflow_security_guards_environment_and_fork_check() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "if: github.ref == 'refs/heads/master'" in text
    assert "environment: semantic-entry-eval" in text
    assert "persist-credentials: false" in text
    assert "head_full != repo" in text
    assert "base_full != repo" in text
    assert "actions/checkout@v4" in text

    # Setup-uv pin matches semantic-entry-check.yml
    check_text = CHECK_WORKFLOW_PATH.read_text(encoding="utf-8")
    uv_pin = re.search(r"astral-sh/setup-uv@[0-9a-f]{40}", check_text)
    assert uv_pin is not None
    assert uv_pin.group(0) in text
    assert "version: '0.12.7'" in text


def test_workflow_inputs_never_interpolated_in_run_scripts() -> None:
    lines = WORKFLOW_PATH.read_text(encoding="utf-8").splitlines()
    in_run = False
    run_indent = 0
    for lineno, line in enumerate(lines, start=1):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if re.match(r"^(?:-\s+)?run:\s*", stripped):
            assert "${{ inputs." not in stripped, (
                f"Direct inputs interpolation in run: on line {lineno}"
            )
            if stripped.endswith("|") or stripped.endswith(">"):
                in_run = True
                run_indent = indent
            else:
                in_run = False
            continue
        if in_run:
            if stripped and indent <= run_indent:
                in_run = False
            else:
                assert "${{ inputs." not in line, (
                    f"Direct inputs interpolation in run script on line {lineno}"
                )

    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "INPUT_PR_NUMBER: ${{ inputs.pr_number }}" in text
    assert "INPUT_RUNS: ${{ inputs.runs }}" in text
    assert "INPUT_DATASET_NAME: ${{ inputs.dataset_name }}" in text
