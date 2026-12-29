import json
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import Mock

import pytest
from conftest import CONTEXT

from semantic_entry.eval_dataset import main


def write(path: Path, data: Any) -> str:
    path.write_text(json.dumps(data))
    return str(path)


def export(
    key: str = "one", category: str = CONTEXT["categories"][0]["id"], **changes: Any
) -> dict[str, Any]:
    context = deepcopy(CONTEXT)
    context["categories"][0]["id"] = category
    candidate = {
        "id": key + "-1",
        "context": context,
        "text": "午餐80",
        "expected": {
            "status": "valid",
            "edited": True,
            "fields": {"amount": 80, "note": "午餐", "category_id": category},
        },
    }
    return {
        "conversationId": key,
        "phase": "created",
        "completed": True,
        "status": "已完成",
        "candidates": [candidate],
        **changes,
    }


def test_import(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "nested" / "cases"
    first = write(tmp_path / "first", export())
    second = write(
        tmp_path / "second", export("two", "22222222-2222-4222-8222-222222222222")
    )
    image = write(
        tmp_path / "image", export(candidates=[], conversation=[{"imageCount": 1}])
    )
    args = ["import-export", first, second, image, "--out", str(out)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "added": 2,
        "receipts": 1,
        "duplicates": 0,
    }
    rows = json.loads(out.read_text())
    for i, case in enumerate(rows, 1):
        category = f"0000000{i}-1111-4111-8111-111111111111"
        assert case["context"]["referenceDate"] == CONTEXT["today"]
        assert case["context"]["categories"][0]["id"] == category
        assert case["expected"] == {
            "status": "valid",
            "fields": {"amount": 80, "category_id": category},
            "noteContains": ["午餐"],
        }
        assert case["metadata"]["edited"] is True
        assert case["reviewStatus"] == "draft"
    assert CONTEXT["categories"][0]["id"] not in out.read_text()
    rows[0].update(reviewStatus="approved", text="人工確認")
    rows[1]["text"] = "人工修改"
    write(out, rows)
    assert main([*args, "--auto-approve-complete"]) == 0
    assert json.loads(out.read_text()) == rows
    third = write(tmp_path / "third", export("three"))
    assert (
        main(["import-export", third, "--auto-approve-complete", "--out", str(out)])
        == 0
    )
    case = json.loads(out.read_text())[-1]
    assert case["reviewStatus"] == "approved"
    assert case["expected"]["fields"]["category_id"].startswith("00000003")
    assert main(["validate", str(out)]) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"history": [{"question": " 金額？", "answer": "80", "extra": "drop"}, {}]},
        {"clarification": {"question": "金額？"}},
        {"phase": "rejected"},
        {"phase": "drafts", "completed": False},
        {"status": "unsaved"},
        {"candidates": [], "text": "午餐", "context": CONTEXT},
    ],
)
def test_drafts(tmp_path: Path, changes: dict[str, Any]) -> None:
    out = tmp_path / "cases"
    source = write(tmp_path / "export", export(**changes))
    assert (
        main(["import-export", source, "--auto-approve-complete", "--out", str(out)])
        == 0
    )
    (case,) = json.loads(out.read_text())
    assert case["expected"] is None and case["reviewStatus"] == "draft"
    assert case["metadata"]["conversationId"] == "one"
    if "history" in changes:
        assert case["history"] == [{"question": "金額？", "answer": "80"}]


@pytest.mark.parametrize("worktree", [False, True])
def test_guard(tmp_path: Path, worktree: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", str(repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    if worktree:
        target = tmp_path / "linked"
        target.mkdir()
        (target / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    else:
        target = repo
    out = target / "inner" / "cases"
    args = ["import-export", write(tmp_path / "export", export()), "--out", str(out)]
    assert main(args) != 0
    assert main(["pull-langfuse", "--out", str(out)], env={}) != 0
    assert not out.exists()
    assert main([*args, "--allow-in-repo"]) == 0
    assert main(["validate", str(out)]) == 0


def test_guard_refuses_current_repo_and_allows_invalid_dot_git(
    tmp_path: Path,
) -> None:
    repo_out = Path(__file__).resolve().parents[1] / "should-not-be-written-120.json"
    assert not repo_out.exists()
    src = write(tmp_path / "export", export())
    assert main(["import-export", src, "--out", str(repo_out)]) != 0
    assert main(["pull-langfuse", "--out", str(repo_out)], env={}) != 0
    assert not repo_out.exists()

    # An empty/invalid .git directory (like /tmp/.git) is not a git work tree.
    fake_parent = tmp_path / "not-a-repo"
    (fake_parent / ".git").mkdir(parents=True)
    allowed_out = fake_parent / "cases.json"
    assert main(["import-export", src, "--out", str(allowed_out)]) == 0
    assert allowed_out.exists()


def feedback() -> Mock:
    client = Mock()

    def scores(name: str, cursor: str | None, **kwargs: Any) -> Any:
        if name == "edited_fields":
            return {"data": [{"value": "amount"}]}
        if name == "draft_edited":
            return {
                "data": [
                    {"subject": {"kind": "trace", "id": "edited"}, "value": True},
                    {"traceId": "down", "value": 1},
                    {"traceId": "ignored", "value": 0},
                ]
            }
        if not cursor:
            return NS(
                meta=NS(cursor="next"),
                data=[
                    NS(subject=NS(kind="trace", id="down"), value=False),
                    NS(value=0),
                ],
            )
        return {
            "data": [
                {"trace_id": key, "value": 0}
                for key in ("missing", "images", "commit", "bad", "root")
            ]
        }

    def observations(trace_id: str, **kwargs: Any) -> Any:
        if trace_id == "missing" or (trace_id == "root" and kwargs.get("name")):
            return {"data": [{}]}
        text = {
            "images": "[images: 1]",
            "commit": "[commit: 1 drafts] []",
            "bad": "no action",
            "edited": "[revise] 午餐90",
        }.get(trace_id, "[analyze] 午餐80")
        messages = [
            {"role": "assistant", "content": "金額？"},
            {"role": "user", "content": "80"},
        ]
        if trace_id == "edited":
            messages.append({"role": "assistant", "content": '{"drafts":[]}'})
        messages.append({"role": "user", "content": text})
        output = [{"role": "assistant", "content": '已建立\n{"status":"created"}'}]
        return NS(data=[NS(input=json.dumps(messages), output=output)])

    client.api.scores.get_many.side_effect = scores
    client.api.observations.get_many.side_effect = observations
    return client


def test_pull(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "cases"
    client = feedback()
    args = ["pull-langfuse", "--out", str(out), "--since", "2026-03-01"]
    assert main(args, client=client) == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts == dict(
        added=3, duplicates=0, missing_io=1, images=1, commits=1, invalid_io=1
    )
    assert (
        client.api.scores.get_many.call_args_list[0]
        .kwargs["from_timestamp"]
        .isoformat()
        == "2026-03-01T00:00:00+00:00"
    )
    cases = json.loads(out.read_text())
    assert {c["text"] for c in cases} == {"午餐80", "午餐90"}
    for case in cases:
        assert case["history"] == [{"question": "金額？", "answer": "80"}]
        assert case["reviewStatus"] == "draft" and case["expected"] is None
        assert case["context"]["referenceDate"]
        assert "created" in case["metadata"]["capturedOutputPreview"]
    assert cases[0]["metadata"]["triggerScores"] == {
        "user_feedback": 0,
        "draft_edited": 1,
    }
    assert cases[0]["metadata"]["editedFields"] == ["amount"]
    cases[0].update(id="manual", text="人工修改")
    write(out, cases)
    assert main(args, client=client) == 0
    assert json.loads(out.read_text()) == cases


@pytest.mark.parametrize(
    ("kind", "trace"), [("edited", "edited"), ("downvote", "down")]
)
def test_pull_filter(tmp_path: Path, kind: str, trace: str) -> None:
    out = tmp_path / "out"
    client = feedback()
    template = {**CONTEXT, "referenceDate": CONTEXT["today"]}
    args = [
        "pull-langfuse",
        "--out",
        str(out),
        "--limit",
        "1",
        "--score-filter",
        kind,
        "--context-template",
        write(tmp_path / "context", template),
    ]
    assert main(args, client=client) == 0
    (case,) = json.loads(out.read_text())
    assert case["context"] == template and case["metadata"]["traceId"] == trace
    out.unlink()
    client.api.scores.get_many.side_effect = lambda **kw: {"data": []}
    assert main(args, client=client) == 0
    assert json.loads(out.read_text()) == []


def test_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    row = {**export()["candidates"][0], "suite": "model", "reviewStatus": "approved"}
    path = write(tmp_path / "cases", {"cases": [row]})
    assert main(["validate", path]) == 0
    for invalid in [
        None,
        {},
        [None],
        [row, row],
        [{**row, "reviewStatus": "other"}],
        [{**row, "text": ""}],
        [{**row, "expected": None}],
        [{**row, "expected": {"status": "valid", "fields": []}}],
        [{**row, "expected": {"status": "unknown"}}],
        [{**row, "metadata": {"preview": "a@other.invalid"}}],
        {"cases": [row], "extra": "uploads/private"},
    ]:
        write(Path(path), invalid)
        assert main(["validate", path]) != 0
    captured = capsys.readouterr()
    assert "approved=1" in captured.out and "uploads/" in captured.err
    assert "email" in captured.err and "other.invalid" not in captured.err
