import json
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from conftest import REQUEST, REQUEST_ID, ROW
from fakes_v3 import IMAGE_REQUEST, PATH, client_draft, make_setup
from test_tracing import capture as capture

from semantic_entry import tracing
from semantic_entry.conversation_io import messages
from semantic_entry.server import create_app

POST = "/semantic-entry"
TEXT = {**REQUEST, "action": "analyze"}
INPUT = "langfuse.observation.input"
OUTPUT = "langfuse.observation.output"


@pytest.fixture
async def service(capture, monkeypatch):
    monkeypatch.setenv("LANGFUSE_LOG_IO", "true")
    client, collect = capture
    deps, adapter, _ = make_setup()
    app = create_app(deps)
    app.state.tracing = client
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={
            "Authorization": "Bearer auth-canary",
            "Accept": "application/json; semantic-version=3",
            "X-Semantic-Conversation": str(uuid4()),
        },
    ) as http:
        yield http, collect, adapter, deps


def exported(spans, *, expect_converted: bool = False):
    root = spans[0]
    (generation,) = [s for s in spans if s.name == "conversation-io"]
    assert generation.parent.span_id == root.context.span_id
    assert generation.end_time <= root.end_time
    assert generation.attributes["langfuse.observation.type"] == "generation"
    assert generation.attributes["session.id"] == root.attributes["session.id"]
    assert "langfuse.observation.model.name" not in generation.attributes
    assert root.attributes[INPUT] == generation.attributes[INPUT]
    for key in (INPUT, OUTPUT):
        assert len(root.attributes[key].encode()) <= 16384
        assert len(generation.attributes[key].encode()) <= 16384
        assert all(
            key not in s.attributes for s in spans if s not in (root, generation)
        )
    if expect_converted:
        assert root.attributes[OUTPUT] != generation.attributes[OUTPUT]
        assert "langfuse.observation.metadata.referenceDate" in root.attributes
        assert "langfuse.observation.metadata.evalContext" in root.attributes
    else:
        assert root.attributes[OUTPUT] == generation.attributes[OUTPUT]
        assert "langfuse.observation.metadata.referenceDate" not in root.attributes
        assert "langfuse.observation.metadata.evalContext" not in root.attributes
    for span in spans:
        for private in (
            PATH,
            "auth-canary",
            REQUEST_ID,
            ROW["id"],
            ROW["category_id"],
            "resume-canary",
            "history-canary",
            "base64-canary",
            "signed-canary",
        ):
            assert private not in span.to_json()
        if span is root and expect_converted:
            data = json.loads(span.to_json())
            attrs = data.get("attributes", {})
            attrs.pop(OUTPUT, None)
            attrs.pop("langfuse.observation.metadata.evalContext", None)
            assert "@example.test" not in json.dumps(data)
        else:
            assert "@example.test" not in span.to_json()
    (output,) = json.loads(generation.attributes[OUTPUT])
    assert output["role"] == "assistant"
    return json.loads(generation.attributes[INPUT]), json.loads(
        output["content"].splitlines()[-1]
    )


@pytest.mark.parametrize("value", [None, "TRUE", "1", "false"])
async def test_off(service, monkeypatch, value):
    http, collect, _, _ = service
    if value is None:
        monkeypatch.delenv("LANGFUSE_LOG_IO")
    else:
        monkeypatch.setenv("LANGFUSE_LOG_IO", value)
    assert (await http.post(POST, json=TEXT)).status_code == 200
    spans = collect()
    assert spans
    for s in spans:
        assert (
            s.name != "conversation-io"
            and INPUT not in s.attributes
            and OUTPUT not in s.attributes
        )


async def test_actions(service):
    http, collect, adapter, _ = service
    assert (await http.post(POST, json=TEXT)).status_code == 200
    spans = collect()
    inputs, data = exported(spans, expect_converted=True)
    assert inputs == [{"role": "user", "content": "[analyze] 午餐851"}]
    assert data["expenses"][0]["category"] == "其他"
    root_output = json.loads(spans[0].attributes[OUTPUT])
    assert root_output == {
        "status": "valid",
        "fields": {
            "amount": 851,
            "currency": "TWD",
            "scope": "personal",
            "category_id": "00000004-1111-4111-8111-111111111111",
            "ts": "2026-02-28T16:00:00.000Z",
            "payer_email": "a@example.test",
            "shares_json": {"a@example.test": 851},
            "is_settled": True,
        },
        "noteContains": ["午餐"],
    }
    for extra in ({}, {"text": "早餐"}):
        response = await http.post(
            POST,
            json={**IMAGE_REQUEST, **extra},
            headers={"Accept": "text/event-stream; semantic-version=3"},
        )
        assert "event: result" in response.text
        inputs, data = exported(collect())
        assert (
            inputs[0]["content"] == ("[analyze] 早餐 " if extra else "") + "[images: 1]"
        )
    payload = {"requestId": REQUEST_ID, "drafts": [client_draft()]}
    assert (
        await http.post(POST, json={**payload, "action": "revise", "text": "修改"})
    ).status_code == 200
    spans = collect()
    inputs, data = exported(spans, expect_converted=True)
    assert inputs[0]["role"] == "assistant" and "午餐" in inputs[0]["content"]
    assert inputs[1]["content"] == "[revise] 修改" and data["status"] == "drafts"
    assert json.loads(spans[0].attributes[OUTPUT])["status"] == "valid"
    for replay in (False, True):
        if replay:
            adapter.lookup_completed_v3.return_value = {
                "expenses": [ROW],
                "replayed": True,
            }
        assert (
            await http.post(POST, json={**payload, "action": "commit"})
        ).status_code == 200
        inputs, data = exported(collect())
        assert inputs[0]["content"].startswith("[commit: 1 drafts]")
        assert data["replayed"] is replay and data["status"] == "created"


async def test_exclusions(service):
    http, collect, adapter, _ = service
    await http.get(f"{POST}/{REQUEST_ID}")
    await http.post(f"{POST}/{REQUEST_ID}/feedback", json={})
    adapter.authenticate.side_effect = RuntimeError("private stack")
    assert (await http.post(POST, json=TEXT)).is_error
    spans = collect()
    assert any(s.name == "semantic-status" for s in spans)
    for s in spans:
        assert (
            s.name != "conversation-io"
            and INPUT not in s.attributes
            and OUTPUT not in s.attributes
        )


@pytest.mark.parametrize(
    "status", ["reply", "needs_input", "drafts", "created", "rejected"]
)
async def test_projection(service, monkeypatch, status):
    from semantic_entry import handler

    http, collect, _, _ = service
    draft = client_draft()
    draft["payerEmail"]["value"] = "A@example.test"
    draft["splitMemberEmails"]["value"] = ["b@example.test", "a@example.test"]
    draft["note"]["value"] = (
        f"午餐 {REQUEST_ID} a@example.test https://signed-canary/test"
    )
    result = {
        "status": status,
        "reply": "提醒",
        "question": "哪一天？",
        "options": [{"id": REQUEST_ID, "label": "今天"}],
        "resumeToken": "resume-canary",
        "issues": [{"field": "date", "code": "invalid"}],
        "expenses": [ROW],
        "drafts": [draft],
        "historyRows": [{"note": "history-canary"}],
        "bytes": "base64-canary",
    }

    async def invoke(parsed, *args, **kwargs):
        tracing.correlate({"id": "a"}, REQUEST_ID, "revise")
        tracing.capture_request(
            {**parsed, "history": [{"question": "問題", "answer": "答案"}]}
        )
        return result

    monkeypatch.setattr(handler, "invoke_v3", invoke)
    response = await http.post(
        POST,
        json={
            "action": "revise",
            "requestId": REQUEST_ID,
            "text": "修改",
            "drafts": [draft],
        },
    )
    assert response.status_code == (422 if status == "rejected" else 200)
    inputs, data = exported(collect())
    assert [m["content"] for m in inputs[:2]] == ["問題", "答案"]
    assert data["status"] == status and data["reply"] == "提醒"
    before = json.loads(inputs[2]["content"])["drafts"][0]
    assert before["payer"] == "member_1" and before["splitMembers"] == [
        "member_2",
        "member_1",
    ]
    if status == "drafts":
        assert data["drafts"][0] == before
    if status == "needs_input":
        assert data["question"] == "哪一天？" and data["options"] == ["今天"]
    if status == "rejected":
        assert data["issues"][0]["code"] == "invalid"


def test_cap():
    text = '🍜"午餐' * 5000
    for side in messages({"text": text}, {"status": "reply", "reply": text}, {}):
        assert len(json.dumps(side).encode()) <= 16384
        assert side[-1]["content"].endswith("…[truncated]")


@pytest.mark.parametrize("failure", ["serialize", "update"])
async def test_fail_open(service, monkeypatch, failure):
    http, collect, _, _ = service
    broken = Mock(side_effect=ValueError("private stack"))
    if failure == "serialize":
        monkeypatch.setattr(tracing, "messages", broken)
    else:
        from langfuse import LangfuseGeneration

        monkeypatch.setattr(LangfuseGeneration, "update", broken)
    response = await http.post(POST, json=TEXT)
    assert response.status_code == 200 and response.json()["status"] == "created"
    broken.assert_called_once()
    assert all("private stack" not in s.to_json() for s in collect())


@pytest.mark.parametrize("stream", [False, True])
async def test_authenticated_failure(service, stream):
    http, collect, adapter, _ = service
    adapter.load_context.side_effect = RuntimeError("private stack")
    if stream:
        http.headers["Accept"] = "text/event-stream; semantic-version=3"
    response = await http.post(POST, json=TEXT)
    assert "event: error" in response.text if stream else response.is_error
    spans = collect()
    _, data = exported(spans)
    assert data["status"] == "error"
    assert data["code"] in response.text
    assert all("private stack" not in s.to_json() for s in spans)


async def test_tracing_switch_required(service, monkeypatch):
    http, collect, _, _ = service
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    assert (await http.post(POST, json=TEXT)).status_code == 200
    assert all(
        INPUT not in s.attributes and s.name != "conversation-io" for s in collect()
    )


@pytest.mark.parametrize(
    "private",
    [
        "uploads%2Fabc%2Freceipt.jpg",
        "https%3A%2F%2Fhost%2Fphoto.jpg%3Fsig%3Dprivate",
        "gs%253a%252f%252fbucket%252fprivate",
        "data%3aimage%2fpng%3bbase64%2cQQ==",
        "data:image/png;base64,QQ==",
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB",
        "/9j/4AAQ",
        "R0lGODlh",
        "UklGRiIAAABXRUJQ",
        "JVBERi0x",
    ],
)
def test_private_tokens(private):
    inputs, _ = messages({"text": f"午餐 {private} 300元"}, {"status": "reply"}, {})
    assert inputs[-1]["content"] == "[analyze] 午餐 [redacted] 300元"


@pytest.mark.parametrize(
    "header",
    [
        "Authorization: Basic YWJjOmRlZg==",
        "authorization=Digest username=test, response=secret",
    ],
)
def test_authorization(header):
    inputs, _ = messages({"text": header}, {"status": "reply"}, {})
    assert inputs[-1]["content"] == "[analyze] [redacted]"


def test_email_preserves_surrounding_text():
    text = "午餐300元，請向a@example.test收款、通知（B+food@EXAMPLE.TEST）。"
    inputs, _ = messages({"text": text}, {"status": "reply"}, {})
    assert (
        inputs[-1]["content"]
        == "[analyze] 午餐300元，請向[redacted]收款、通知（[redacted]）。"
    )


@pytest.mark.parametrize("action", ["revise", "commit"])
def test_large_drafts_keep_current_user(action):
    draft = client_draft()
    draft["note"]["value"] = "餐" * 180
    request = {"action": action, "drafts": [draft] * 20}
    if action == "revise":
        request["text"] = "改成晚餐"
    inputs, _ = messages(request, {"status": "reply"}, {})
    assert len(json.dumps(inputs).encode()) <= 16384
    assert inputs[0]["content"].endswith("…[truncated]")
    assert inputs[-1]["role"] == "user"
    if action == "revise":
        assert inputs[-1]["content"] == "[revise] 改成晚餐"
    else:
        assert inputs[-1]["content"].startswith("[commit: 20 drafts]")
