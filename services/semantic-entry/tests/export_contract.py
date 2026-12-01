"""Emit synthetic Python contract cases for the browser's TypeScript validators."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import Mock

import httpx
from conftest import CONTEXT, RAW, REQUEST, REQUEST_ID, ROW
from fakes_images import FakeImageStore
from test_contract_v3 import JSON_INVALID, export_v3

from semantic_entry.contracts import parse_request, parse_response_v3
from semantic_entry.errors import SemanticError
from semantic_entry.graph import Dependencies, input_hash
from semantic_entry.images import issue_read_urls, parse_upload_request
from semantic_entry.server import create_app


class Adapter:
    saved = None

    async def authenticate(self):
        return {"id": "a", "email": "a@example.test"}

    async def load_context(self, user):
        return CONTEXT

    async def lookup_completed(self, request_id, input_hash=None):
        return self.saved

    async def consume_quota(self):
        return True

    async def persist_expense(self, request_id, input_hash, expense):
        return {"expense": ROW, "replayed": False}


def export_uploads():
    file = {"contentType": "image/png", "size": 1}
    mib = 1024 * 1024
    inputs = [
        {"files": [file]},
        {"files": [file] * 4},
        {"files": [{**file, "size": 10 * mib}]},
        {"files": [{**file, "size": 10 * mib}] * 2},
        {"files": []},
        {"files": [file] * 5},
        *[{"files": [{**file, "size": size}]} for size in [0, 1.5, "1", 10 * mib + 1]],
        {"files": [{**file, "size": 10 * mib}] * 2 + [file]},
        {"files": [{**file, "contentType": "image/gif"}]},
        {"files": [file], "extra": True},
        {"files": [{**file, "extra": True}]},
        {},
        {"files": [{"contentType": "image/png"}]},
        {"files": [{"size": 1}]},
    ]
    cases = []
    for raw in inputs:
        try:
            parsed = parse_upload_request(raw)
            cases.append({"raw": raw, "parsed": {"files": parsed}})
        except (SemanticError, ValueError, TypeError):
            cases.append({"raw": raw, "invalid": True})
    return cases


async def export_read_urls():
    store = FakeImageStore()
    paths = [f"uploads/a/{i}.jpg" for i in reversed(range(4))]
    for path in paths:
        store.add(path)
    return [await issue_read_urls(store, "a", paths[:count]) for count in (1, 4)]


async def main():
    inputs = [
        REQUEST,
        *[
            {**REQUEST, "referenceDate": value}
            for value in [
                "2026-02-28",
                "0100-01-01",
                "2000-02-29",
                "2026-02-29",
                "1900-02-29",
                "2026-13-01",
                "2026-1-01",
                "0099-12-31",
                "20260301",
                None,
                20260301,
            ]
        ],
        {
            **REQUEST,
            "referenceDate": "2026-02-28",
            "history": [{"question": "金額？", "answer": "100"}],
        },
        {**REQUEST, "history": []},
        {**REQUEST, "history": [{"question": " 金額？ ", "answer": " e\u0301 "}]},
        {**REQUEST, "history": [{"question": "金額？", "answer": "100"}]},
        {**REQUEST, "history": None},
        {
            **REQUEST,
            "history": [{"question": "金額？", "answer": "100", "userId": "a"}],
        },
        {**REQUEST, "history": [{"question": "q", "answer": "a"}] * 4},
        {**REQUEST, "text": " " + "🍜" * 500 + " "},
        {**REQUEST, "text": "e\u0301"},
        {**REQUEST, "text": "\ufeff 午餐851 \ufeff"},
        {**REQUEST, "text": "🍜" * 501},
        {**REQUEST, "text": "e\u0301" * 250 + "x"},
        {**REQUEST, "text": " "},
        {**REQUEST, "requestId": "bad"},
        {**REQUEST, "userId": "a"},
        {**REQUEST, "hash": "x"},
    ]
    requests = []
    for raw in inputs:
        try:
            parsed = parse_request(raw)
            requests.append({"raw": raw, "parsed": parsed, "hash": input_hash(parsed)})
        except ValueError:
            requests.append({"raw": raw, "invalid": True})
    adapter = Adapter()
    extraction = {
        "raw": deepcopy(RAW),
        "model": "synthetic",
        "inputTokens": None,
        "outputTokens": None,
    }

    async def extract(text, context):
        return extraction

    async def stream_extract(text, context, callback):
        await callback("辨識午餐🍜")
        return extraction

    deps = Dependencies(
        Mock(return_value=adapter), extract, stream_entry=stream_extract
    )
    responses = []
    for field in ("sharedIntent", "amountBasis"):
        for status in ("needs_input", "rejected"):
            body = {
                "status": status,
                "requestId": REQUEST_ID,
                "issues": [{"field": field, "code": "unconfirmed"}],
            }
            if status == "needs_input":
                body["question"] = "請確認"
            responses.append({"kind": "response", "body": parse_response_v3(body)})
    streams = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(deps)), base_url="http://localhost"
    ) as client:
        headers = {"Authorization": "Bearer synthetic"}
        responses.append(
            {
                "kind": "response",
                "body": (
                    await client.post("/semantic-entry", headers=headers, json=REQUEST)
                ).json(),
            }
        )
        extraction["raw"]["amount"] = None
        responses.append(
            {
                "kind": "response",
                "body": (
                    await client.post("/semantic-entry", headers=headers, json=REQUEST)
                ).json(),
            }
        )
        responses.append(
            {
                "kind": "status",
                "body": (
                    await client.get(f"/semantic-entry/{REQUEST_ID}", headers=headers)
                ).json(),
            }
        )
        for raw in (deepcopy(extraction["raw"]), deepcopy(RAW)):
            extraction["raw"] = raw
            stream = await client.post(
                "/semantic-entry",
                headers={**headers, "Accept": "text/event-stream"},
                json=REQUEST,
            )
            for frame in stream.text.strip().split("\n\n"):
                lines = frame.splitlines()
                streams.append(
                    {
                        "event": lines[0].removeprefix("event: "),
                        "body": json.loads(lines[1].removeprefix("data: ")),
                    }
                )
        extraction["raw"] = deepcopy(RAW)
        stream = await client.post(
            "/semantic-entry",
            headers={**headers, "Accept": "text/event-stream; semantic-version=2"},
            json=REQUEST,
        )
        for frame in stream.text.strip().split("\n\n"):
            lines = frame.splitlines()
            streams.append(
                {
                    "event": lines[0].removeprefix("event: "),
                    "body": json.loads(lines[1].removeprefix("data: ")),
                }
            )
        adapter.saved = {"expense": ROW, "replayed": True}
        responses.append(
            {
                "kind": "status",
                "body": (
                    await client.get(f"/semantic-entry/{REQUEST_ID}", headers=headers)
                ).json(),
            }
        )
        responses.append(
            {
                "kind": "response",
                "body": (
                    await client.post("/semantic-entry", headers=headers, json=REQUEST)
                ).json(),
            }
        )
    print(
        json.dumps(
            {
                "uploads": export_uploads(),
                "readUrls": await export_read_urls(),
                "requests": requests,
                "responses": responses,
                "streams": streams,
                "v3": export_v3(),
                "jsonInvalidV3": JSON_INVALID,
            },
            ensure_ascii=True,
        )
    )


asyncio.run(main())
