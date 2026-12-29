"""Local private regression case import, feedback collection and review checks."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote

from .contracts import JSON, object_, parse_request
from .eval_langfuse import ConfigError, build_langfuse_client
from .evaluation import load_cases

EMAIL = re.compile(r"[^\s@\"]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
CATEGORY_SUFFIX = "-1111-4111-8111-111111111111"
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TAIPEI = timezone(timedelta(hours=8))


def _request(text: Any, history: Any) -> JSON:
    return parse_request(
        {
            "requestId": "00000000-0000-4000-8000-000000000000",
            "text": text,
            "history": history,
        }
    )


def _scorable(expected: Any) -> bool:
    if not isinstance(expected, dict):
        return False
    status = expected.get("status")
    if status not in ("valid", "rejected", "reply", "scheduled_created", "needs_input"):
        return False
    if status == "valid" and not isinstance(expected.get("fields"), dict):
        return False
    if status == "scheduled_created" and not isinstance(
        expected.get("fields", {}), dict
    ):
        return False
    notes = expected.get("noteContains", [])
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        return False
    if status in ("rejected", "needs_input"):
        issues = expected.get("issues", [] if status == "needs_input" else None)
        return isinstance(issues, list) and all(
            isinstance(i, dict) and "field" in i and "code" in i for i in issues
        )
    if status == "reply":
        groups = expected.get("replyContainsAnyPerGroup")
        return isinstance(groups, list) and all(
            isinstance(g, list) and all(isinstance(t, str) for t in g) for g in groups
        )
    return True


def _is_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_DATE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_context(context: Any) -> bool:
    if not isinstance(context, dict):
        return False
    if not _is_iso_date(context.get("today")) or not _is_iso_date(
        context.get("referenceDate")
    ):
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
    categories = context.get("categories")
    if not isinstance(categories, list):
        return False
    return all(
        isinstance(c, dict)
        and all(isinstance(c.get(k), str) and c[k].strip() for k in ("id", "name"))
        for c in categories
    )


def _has_uploads_path(content: str) -> bool:
    current = content
    for _ in range(3):
        if "uploads/" in current.lower():
            return True
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return "uploads/" in current.lower()


def validate_cases(raw: Any) -> tuple[list[JSON], Counter[str], list[str]]:
    errors = []
    content = json.dumps(raw, ensure_ascii=False)
    if any(m[1].rstrip(".").lower() != "example.test" for m in EMAIL.finditer(content)):
        errors.append("email outside example.test")
    if _has_uploads_path(content):
        errors.append("uploads/ path")
    rows = raw.get("cases") if isinstance(raw, dict) else raw
    counts: Counter[str] = Counter()
    if not isinstance(rows, list):
        return [], counts, [*errors, "expected a list of cases"]
    ids = set()
    for index, case in enumerate(rows, 1):
        prefix = f"case {index}: "
        if not isinstance(case, dict):
            errors.append(prefix + "expected object")
            continue
        key = case.get("id")
        if not isinstance(key, str) or not key.strip() or key in ids:
            errors.append(prefix + "missing or duplicate id")
        else:
            ids.add(key)
        if case.get("suite") != "model":
            errors.append(prefix + "expected model suite")
        if not _valid_context(case.get("context")):
            errors.append(prefix + "invalid context")
        if not isinstance(case.get("metadata", {}), dict):
            errors.append(prefix + "invalid metadata")
        try:
            _request(case.get("text"), case.get("history", []))
        except ValueError:
            errors.append(prefix + "invalid text or history")
        status = case.get("reviewStatus")
        if status not in ("approved", "draft"):
            errors.append(prefix + "invalid reviewStatus")
        else:
            counts[status] += 1
            if status == "approved" and not _scorable(case.get("expected")):
                errors.append(prefix + "approved case needs scorable expected")
    return rows, counts, errors


def _history(turns: Any) -> list[JSON]:
    if not isinstance(turns, list):
        return []
    result = []
    for turn in turns[:3]:
        if isinstance(turn, dict):
            clean = {
                k: turn[k]
                for k in ("question", "answer", "questionId", "optionId")
                if turn.get(k) is not None
            }
            try:
                result.extend(_request("x", [clean])["history"])
            except ValueError:
                continue
    return result


def _draft(
    key: str, text: str, context: JSON, history: list[JSON], metadata: JSON
) -> JSON:
    case: JSON = {
        "id": key,
        "suite": "model",
        "group": "private",
        "text": text,
        "context": context,
        "metadata": metadata,
        "expected": None,
        "reviewStatus": "draft",
    }
    if history:
        case["history"] = history
    return case


def _imports(
    args: argparse.Namespace, existing: list[JSON], counts: Counter[str]
) -> Iterator[JSON]:
    used = set(re.findall(r"\d{8}" + CATEGORY_SUFFIX, json.dumps(existing)))
    mapping: dict[str, str] = {}
    number = 0

    def remap(original: str) -> str:
        nonlocal number
        if original not in mapping:
            while True:
                number += 1
                candidate = f"{number:08d}{CATEGORY_SUFFIX}"
                if candidate not in used:
                    mapping[original] = candidate
                    break
        return mapping[original]

    for path in args.files:
        record = object_(json.loads(path.read_bytes()))
        turns = record.get("conversation") or []
        payload = record.get("payload") or {}
        if any(
            t.get("imageCount") or t.get("imagePaths") for t in turns
        ) or payload.get("images"):
            counts["receipts"] += 1
            continue
        meta = {k: record.get(k) for k in ("conversationId", "phase", "status")}
        if record.get("revised"):
            meta["revised"] = True
        history = record.get("history") or payload.get("history") or []
        candidates = record.get("candidates") or []
        if not candidates:
            text = (
                record.get("text")
                or payload.get("text")
                or next((t.get("text") for t in turns if t.get("role") == "user"), None)
            )
            if not isinstance(text, str) or not text.strip():
                counts["empty"] += 1
                continue
            candidates = [
                {
                    "id": record["conversationId"],
                    "text": text,
                    "context": record.get("context")
                    or load_cases("live")[1][0]["context"],
                }
            ]
        for candidate in candidates:
            context = deepcopy(candidate["context"])
            context.setdefault("referenceDate", context["today"])
            for category in context["categories"]:
                category["id"] = remap(category["id"])
            cleaned_history = _history(history)
            for turn in cleaned_history:
                option_id = turn.get("optionId")
                if isinstance(option_id, str):
                    for original, synthetic in mapping.items():
                        if original in option_id:
                            option_id = option_id.replace(original, synthetic)
                    turn["optionId"] = option_id
            case = _draft(
                candidate["id"],
                candidate["text"],
                context,
                cleaned_history,
                {"source": "export", **meta},
            )
            expected = candidate.get("expected")
            complete = (
                not history
                and not record.get("clarification")
                and not record.get("draftRejected")
                and not record.get("revised")
                and meta["phase"]
                not in (
                    "rejected",
                    "unsaved",
                    "needs_input",
                    "drafts",
                    "error",
                    "uncertain",
                    "input",
                    "processing",
                    "persisting",
                )
                and meta["status"]
                not in ("rejected", "unsaved", "進行中", "needs_input")
                and (record.get("completed") is not False or meta["phase"] == "created")
            )
            if complete and _scorable(expected):
                converted = deepcopy(expected)
                fields = converted.get("fields")
                if isinstance(fields, dict):
                    note = fields.pop("note", None)
                    if isinstance(note, str) and note.strip():
                        converted["noteContains"] = [note.strip()]
                    if isinstance(fields.get("category_id"), str):
                        fields["category_id"] = remap(fields["category_id"])
                    ts = fields.get("ts")
                    if isinstance(ts, str):
                        try:
                            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        except ValueError:
                            pass
                        else:
                            if parsed.tzinfo is not None:
                                fields["ts"] = (
                                    parsed.astimezone(UTC)
                                    .isoformat(timespec="milliseconds")
                                    .replace("+00:00", "Z")
                                )
                if "edited" in converted:
                    case["metadata"]["edited"] = converted.pop("edited")
                case["expected"] = converted
                if args.auto_approve_complete and _scorable(converted):
                    case["reviewStatus"] = "approved"
            yield case


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _pages(endpoint: Any, **params: Any) -> Iterator[Any]:
    cursor = None
    seen = set()
    while True:
        page = endpoint.get_many(limit=100, cursor=cursor, **params)
        yield from _get(page, "data") or []
        cursor = _get(_get(page, "meta"), "cursor")
        if not cursor or cursor in seen:
            return
        seen.add(cursor)


def _messages(raw: Any) -> list[JSON]:
    if isinstance(raw, str):
        raw = json.loads(raw)
    if (
        not isinstance(raw, list)
        or not raw
        or not all(
            isinstance(m, dict)
            and isinstance(m.get("content"), str)
            and m["content"].strip()
            for m in raw
        )
    ):
        raise ValueError
    return raw


def _trace_case(
    api: Any, trace: str, context: JSON, metadata: JSON, counts: Counter[str]
) -> JSON | None:
    reason = "missing_io"
    for selector in ({"name": "conversation-io"}, {"is_root_observation": True}):
        for obs in _pages(
            api.observations, trace_id=trace, fields="core,basic,io", **selector
        ):
            if not _get(obs, "input") or not _get(obs, "output"):
                continue
            try:
                messages = _messages(_get(obs, "input"))
                last = messages[-1]
                text = last["content"].strip()
                if "[images:" in text or text.startswith("[commit:"):
                    counts["images" if "[images:" in text else "commits"] += 1
                    return None
                action = re.fullmatch(r"\[(analyze|revise)\]\s+(.+)", text, re.S)
                if last.get("role") != "user" or not action:
                    raise ValueError
                prior = messages[:-1]
                if (
                    action[1] == "revise"
                    and prior
                    and prior[-1].get("role") == "assistant"
                ):
                    prior.pop()
                if len(prior) % 2 or any(
                    m.get("role") != ("assistant", "user")[i % 2]
                    for i, m in enumerate(prior)
                ):
                    raise ValueError
                history = [
                    {"question": q["content"], "answer": a["content"]}
                    for q, a in zip(prior[::2], prior[1::2], strict=True)
                ]
                request = _request(action[2], history)
                output = _messages(_get(obs, "output"))[-1]
                if output.get("role") != "assistant":
                    raise ValueError
                metadata["capturedOutputPreview"] = output["content"][:500]
                return _draft(
                    f"langfuse-{trace}",
                    request["text"],
                    context,
                    request.get("history", []),
                    metadata,
                )
            except ValueError:
                reason = "invalid_io"
    counts[reason] += 1
    return None


def _pull(
    args: argparse.Namespace, client: Any, counts: Counter[str], seen: set[str]
) -> Iterator[JSON]:
    context = (
        object_(json.loads(args.context_template.read_bytes()))
        if args.context_template
        else load_cases("live")[1][0]["context"]
    )
    since = args.since
    if since and since.tzinfo is None:
        since = since.replace(tzinfo=TAIPEI).astimezone(UTC)
    api = client.api
    seen_duplicates: set[str] = set()
    traces: dict[str, JSON] = {}
    for kind, name, value in (
        ("downvote", "user_feedback", 0),
        ("edited", "draft_edited", 1),
    ):
        if args.score_filter not in ("all", kind):
            continue
        for score in _pages(
            api.scores, name=name, fields="details,subject", from_timestamp=since
        ):
            trace = _get(score, "subject") or score
            key = _get(trace, "trace_id") or _get(trace, "traceId")
            if _get(trace, "kind") == "trace":
                key = _get(trace, "id")
            if not isinstance(key, str) or not key or _get(score, "value") != value:
                continue
            if key in seen:
                if key not in seen_duplicates:
                    seen_duplicates.add(key)
                    counts["duplicates"] += 1
                continue
            if key in traces:
                traces[key][name] = value
            elif len(traces) < args.limit:
                traces[key] = {name: value}
            if len(traces) >= args.limit and (
                kind == "downvote" or args.score_filter != "all"
            ):
                break
    for key, scores in traces.items():
        metadata = {
            "source": "langfuse",
            "traceId": key,
            "triggerScores": scores,
            "editedFields": [],
        }
        case = _trace_case(api, key, context, metadata, counts)
        if case:
            if "draft_edited" in scores:
                fields = (
                    _get(s, "value")
                    for s in _pages(
                        api.scores,
                        name="edited_fields",
                        trace_id=key,
                        fields="details,subject",
                    )
                )
                metadata["editedFields"] = sorted(
                    {f for f in fields if isinstance(f, str)}
                )
            yield case


def _is_in_git_worktree(path: Path) -> bool:
    resolved = path.resolve()
    probe = resolved if resolved.is_dir() else resolved.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        top = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        for parent in (resolved, *resolved.parents):
            git = parent / ".git"
            if git.is_dir() and (git / "HEAD").is_file():
                return True
            if git.is_file():
                try:
                    if (
                        git.read_text(encoding="utf-8", errors="ignore")
                        .lstrip()
                        .startswith("gitdir:")
                    ):
                        return True
                except OSError:
                    continue
        return False
    if top.returncode == 0 and top.stdout.strip():
        root = Path(top.stdout.strip()).resolve()
        return resolved == root or root in resolved.parents
    inside_git_dir = subprocess.run(
        ["git", "-C", str(probe), "rev-parse", "--is-inside-git-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    return inside_git_dir.returncode == 0 and inside_git_dir.stdout.strip() == "true"


def _merge(args: argparse.Namespace, env: Mapping[str, str], client: Any) -> None:
    out = args.out.resolve()
    if not args.allow_in_repo and _is_in_git_worktree(out):
        raise ConfigError(
            "Save --out outside the git work tree (--allow-in-repo is for tests only)"
        )
    raw = json.loads(out.read_bytes()) if out.exists() else []
    cases = raw.get("cases") if isinstance(raw, dict) else raw
    if not isinstance(cases, list):
        raise ConfigError("Expected a list of cases")
    ids = {c["id"] for c in cases}
    seen = {
        trace_id
        for c in cases
        if isinstance(meta := c.get("metadata"), dict)
        and isinstance(trace_id := meta.get("traceId"), str)
        and trace_id
    }
    counts: Counter[str] = Counter(added=0, duplicates=0)
    if args.command == "import-export":
        incoming = _imports(args, cases, counts)
    else:
        if args.limit < 1:
            raise ConfigError("--limit must be positive")
        incoming = _pull(args, client or build_langfuse_client(env), counts, seen)
    for case in incoming:
        if case["id"] in ids:
            counts["duplicates"] += 1
            continue
        ids.add(case["id"])
        cases.append(case)
        counts["added"] += 1
    if counts["added"] or not out.exists():
        payload: Any = {**raw, "cases": cases} if isinstance(raw, dict) else cases
        out.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=out.parent, mode="w", encoding="utf-8", delete_on_close=False
        ) as tmp:
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.close()
            Path(tmp.name).replace(out)
    print(json.dumps(counts))


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: Any = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    imports = commands.add_parser("import-export")
    imports.add_argument("files", nargs="+", type=Path)
    imports.add_argument("--auto-approve-complete", action="store_true")
    pull = commands.add_parser("pull-langfuse")
    pull.add_argument("--limit", type=int, default=100)
    pull.add_argument("--since", type=datetime.fromisoformat)
    pull.add_argument(
        "--score-filter", choices=("all", "downvote", "edited"), default="all"
    )
    pull.add_argument("--context-template", type=Path)
    for sub in (imports, pull):
        sub.add_argument("--out", type=Path, required=True)
        sub.add_argument("--allow-in-repo", action="store_true")
    commands.add_parser("validate").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            _, counts, errors = validate_cases(json.loads(args.file.read_bytes()))
            print(
                f"approved={counts['approved']} draft={counts['draft']} errors={len(errors)}"
            )
            for error in errors:
                print(error, file=sys.stderr)
            return int(bool(errors))
        _merge(args, os.environ if env is None else env, client)
        return 0
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, ConfigError)
            else f"Cannot process {args.command} ({type(exc).__name__})"
        )
        print(message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
