import asyncio
import base64
import json
import re
from unittest.mock import Mock

import httpx
import mcp.types as types
import pytest
from jsonschema import Draft202012Validator

from semantic_entry import mcp_auth, mcp_context, mcp_endpoint, tracing
from semantic_entry.errors import SemanticError
from semantic_entry.mcp_endpoint import PRM, VERSION
from semantic_entry.query_tools import TOOLS
from semantic_entry.server import create_app, environment_dependencies
from semantic_entry.supabase import SupabaseAdapter

ME = "b@test.invalid"
OTHER = "a@test.invalid"
ORIGIN = "https://client.invalid"
MONTH = "2026-12"
META = {
    types.PROTOCOL_VERSION_META_KEY: VERSION,
    types.CLIENT_CAPABILITIES_META_KEY: {},
}


def token(**claims):
    payload = (
        base64.urlsafe_b64encode(
            json.dumps({"aud": "authenticated", **claims}).encode()
        )
        .decode()
        .rstrip("=")
    )
    return f"h.{payload}.s"


def row(i, amount, **kwargs):
    return dict(
        {
            "id": str(i),
            "ts": "2026-11-30T16:00:00Z",
            "amount": amount,
            "currency": "TWD",
            "payer_email": OTHER,
            "shares_json": {ME: 1, OTHER: amount - 1},
            "scope": "household",
            "category_id": "food",
            "note": "茶" * 220,
            "is_settled": True,
            "updated_at": "2026-12-02T01:00:00Z",
            "meta": "private",
            "created_at": "private",
        },
        **kwargs,
    )


class Backend:
    today = "2026-12-15"

    def __init__(self):
        self.token = token(client_id="app")
        self.allowed = [ME, OTHER]
        self.requests = []
        self.logs = []
        self.rows = [
            row(1, 999, scope="personal", note="hidden"),
            row(
                2,
                75,
                scope="personal",
                payer_email=ME,
                shares_json={ME: 75},
                is_settled=False,
            ),
            row(3, 40),
            row(4, 12.25, updated_at="2026-12-02T00:59:00Z"),
            row(5, 10, updated_at="2026-12-02T00:58:59Z"),
            row(6, 5, currency="USD", is_settled=False),
        ]
        self.total = None

    def respond(self, req):
        self.requests.append(req)
        assert req.headers["apikey"] == "public"
        assert req.headers["Authorization"] == "Bearer " + self.token
        if req.url.path == "/rest/v1/rpc/create_expense_draft":
            assert req.method == "POST"
            body = json.loads(req.content)
            key = body["p_idempotency_key"]
            if key.endswith("_exceeded") or key == "idempotency_conflict":
                status = 409 if key == "idempotency_conflict" else 429
                return httpx.Response(
                    status, json={"code": f"PT{status}", "message": key}
                )
            return httpx.Response(
                200,
                json={
                    **body["p_expense"],
                    "id": "draft-1",
                    "status": "pending",
                    "replayed": key == "retry",
                    "possible_duplicate": key == "duplicate",
                    "original_payload": body["p_original_payload"],
                },
            )
        assert req.method == "GET"
        match req.url.path:
            case "/auth/v1/user":
                return (
                    httpx.Response(401)
                    if self.token == "expired"
                    else httpx.Response(200, json={"id": "b", "email": ME})
                )
            case "/rest/v1/app_settings":
                data = [{"allowed_emails": self.allowed}]
            case "/rest/v1/categories":
                data = [{"id": "food", "name": "餐飲"}]
            case "/rest/v1/expenses":
                p = req.url.params
                assert (
                    p["or"]
                    == f"(and(scope.eq.personal,payer_email.eq.{ME}),scope.eq.household)"
                )
                assert "meta" not in p["select"]
                # Deliberately return other personal rows too to exercise the second guard.
                data = self.rows.copy()
                if "note" in p:
                    pattern = p["note"]
                    assert pattern.startswith("ilike.*") and pattern.endswith("*")
                    term = re.sub(r"\\([%_*\\])", r"\1", pattern[7:-1])
                    data = [r for r in data if term.casefold() in r["note"].casefold()]
                if p["order"] == "updated_at.desc,id.desc":
                    data.sort(key=lambda r: (r["updated_at"], r["id"]), reverse=True)
                if "note" in p:
                    data.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
                total = self.total if self.total is not None else len(data)
                return httpx.Response(
                    200,
                    json=data[: int(p["limit"])],
                    headers={"Content-Range": f"0-999/{total}"},
                )
            case _:
                pytest.fail("unexpected Supabase request")
        return httpx.Response(200, json=data)

    async def rpc(self, method="tools/list", params=None, **kwargs):
        headers = {"Authorization": "Bearer " + self.token, **kwargs.pop("headers", {})}
        headers.setdefault("Content-Type", "application/json")
        params = dict(params or {})
        if method != "initialize":
            params.setdefault("_meta", META)
            headers.setdefault("MCP-Protocol-Version", VERSION)
            headers.setdefault("Mcp-Method", method)
            if "name" in params:
                headers.setdefault("Mcp-Name", params["name"])
        return await self.client.post(
            "/mcp",
            content=json.dumps(
                {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}
            ),
            headers=headers,
            **kwargs,
        )

    async def tool(self, name, **args):
        response = await self.rpc("tools/call", {"name": name, "arguments": args})
        assert response.status_code == 200
        result = response.json()["result"]
        assert not result["isError"], result
        data = result["structuredContent"]
        assert data["untrusted"] and json.loads(result["content"][0]["text"]) == data
        Draft202012Validator(TOOLS[name].output_schema).validate(data)
        assert all(
            s not in response.text for s in (ME, OTHER, "hidden", "private", "999")
        )
        return data


@pytest.fixture
async def backend(monkeypatch):
    b = Backend()
    for key, value in {
        "MCP_ENABLED": "true",
        "MCP_ALLOWED_ORIGINS": ORIGIN,
        "SUPABASE_URL": "https://db.invalid",
        "SUPABASE_PUBLISHABLE_KEY": "public",
        "SEMANTIC_MEMBER_NAMES": json.dumps({ME: "乙", OTHER: "甲"}),
        "SUPABASE_SERVICE_ROLE_KEY": "forbidden",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    original = SupabaseAdapter.load_context

    async def fixed(self, user):
        return {**await original(self, user), "today": b.today}

    monkeypatch.setattr(SupabaseAdapter, "load_context", fixed)
    async with httpx.AsyncClient(transport=httpx.MockTransport(b.respond)) as upstream:
        b.deps = environment_dependencies(upstream)
        b.deps.log = b.logs.append
        app = create_app(b.deps)
        app.state.tracing = Mock()
        b.observe = Mock(side_effect=AssertionError("unexpected trace"))
        monkeypatch.setattr(tracing, "observe", b.observe)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://local"
        ) as b.client:
            yield b


async def test_protocol(backend, monkeypatch):
    b = backend
    for path in (PRM, PRM + "/mcp"):
        assert (await b.client.get(path)).json() == {
            "resource": "https://local/mcp",
            "authorization_servers": ["https://db.invalid/auth/v1"],
            "bearer_methods_supported": ["header"],
        }
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://remote/mcp")
    assert (await b.client.get(PRM)).json()["resource"] == "https://remote/mcp"
    assert (await b.rpc("initialize", {"protocolVersion": VERSION})).json()["result"][
        "protocolVersion"
    ] == VERSION
    assert (
        await b.rpc(
            "server/discover",
            headers={"MCP-Protocol-Version": VERSION, "Mcp-Method": "server/discover"},
        )
    ).json()["result"]["supportedVersions"] == [VERSION]
    assert (await b.rpc("ping")).status_code == 200
    assert (
        await b.client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Authorization": "Bearer " + b.token},
        )
    ).status_code == 202
    assert (await b.rpc(headers={"MCP-Protocol-Version": "old"})).status_code == 400
    assert (await b.rpc("initialize", {"protocolVersion": "old"})).status_code == 400
    tools = (await b.rpc()).json()["result"]["tools"]
    assert len(tools) == 7
    for tool in tools:
        assert (
            "note" in tool["description"]
            and not tool["inputSchema"]["additionalProperties"]
        )
        for key in ("inputSchema", "outputSchema"):
            Draft202012Validator.check_schema(tool[key])
    assert (
        (await b.client.get("/mcp")).status_code
        == (await b.client.delete("/mcp/")).status_code
        == 405
    )
    b.observe.assert_not_called()


async def test_access(backend, monkeypatch):
    b = backend
    for value in (
        "",
        "Basic test",
        "Bearer expired",
        "Bearer " + token(),
        "Bearer " + token(client_id=" "),
        "Bearer " + token(client_id="a", aud="wrong"),
    ):
        b.token = value.removeprefix("Bearer ")
        r = await b.rpc(headers={"Authorization": value})
        assert (
            r.status_code == 401
            and r.headers["WWW-Authenticate"]
            == f'Bearer resource_metadata="https://local{PRM}/mcp"'
        )
    b.token = token(client_id="app")
    b.allowed = []
    params = {"name": "search_expenses"}
    assert (await b.rpc("tools/call", params)).status_code == 403
    b.allowed = [ME]
    assert mcp_auth.granted_permissions({"client_id": "app"}) == {
        "expenses:read",
        "drafts:write",
    }
    assert not mcp_auth.granted_permissions({})
    monkeypatch.setattr(mcp_auth, "granted_permissions", lambda claims: frozenset())
    assert (await b.rpc()).json()["result"]["tools"] == []
    assert (await b.rpc("tools/call", params)).json()["result"]["isError"]
    assert not any(r.url.path.endswith("expenses") for r in b.requests)


async def test_questions(backend):
    b = backend
    assert (await b.tool("top_expenses"))["byCurrency"]["TWD"][0]["amount"] == 75
    assert b.requests[-1].url.params["order"].startswith("ts.desc")
    assert (await b.tool("top_expenses", scope="household"))["byCurrency"]["TWD"][0][
        "amount"
    ] == 40
    assert (await b.tool("top_expenses", basis="my_share"))["byCurrency"]["TWD"][0][
        "my_share"
    ] == 75
    purchase = await b.tool("last_purchase", query="茶")
    assert purchase["expenses"][0]["date"] == "2026-12-01"
    assert b.requests[-1].url.params["note"] == "ilike.*茶*"
    settlement = await b.tool("last_settlement")
    assert settlement["approximate"] and len(settlement["expenses"]) == 2
    assert settlement["expenses"][0]["updated_at"] == "2026-12-02T09:00:00+08:00"
    p = b.requests[-1].url.params
    assert (p["scope"], p["is_settled"], p["order"]) == (
        "eq.household",
        "eq.true",
        "updated_at.desc,id.desc",
    )
    for group, expected in [
        ("category", {"餐飲": 137.25}),
        ("payer", {"乙": 75, "甲": 62.25}),
        ("member_share", {"乙": 78, "甲": 59.25}),
    ]:
        assert (await b.tool("summarize_spending", month=MONTH, group_by=group))[
            "totals"
        ]["TWD"] == expected
    assert (await b.tool("summarize_spending", month=MONTH, settled="unsettled"))[
        "totals"
    ] == {"TWD": {"total": 75}, "USD": {"total": 5}}
    assert b.requests[-1].url.params.get_list("ts") == [
        "gte.2026-11-30T16:00:00+00:00",
        "lt.2026-12-31T16:00:00+00:00",
    ]
    assert b.requests[-1].url.params["limit"] == "1001"
    assert all(
        set(log) == {"tool", "status", "duration_ms", "row_count"} for log in b.logs
    )
    b.observe.assert_not_called()


async def test_search(backend):
    b = backend
    b.rows = [
        row(1, 10, ts="2026-11-30T15:59:59Z"),
        row(2, 20, note="茶" * 220 + "%_*"),
        row(3, 30, ts="2026-12-01T16:00:00Z"),
    ]
    result = await b.tool(
        "search_expenses",
        query="%_*",
        category="餐飲",
        payer="甲",
        **{"from": "2026-12-01", "to": "2026-12-01"},
    )
    assert result["expenses"] == [
        dict(
            id="2",
            date="2026-12-01",
            time="00:00",
            amount=20,
            currency="TWD",
            scope="household",
            category="餐飲",
            note="茶" * 200,
            payer="甲",
            shares={"甲": 19, "乙": 1},
            my_share=1,
            is_settled=True,
        )
    ]
    p = b.requests[-1].url.params
    assert (
        p["note"] == r"ilike.*\%\_\**"
        and p["payer_email"] == "eq." + OTHER
        and p["category_id"] == "eq.food"
    )
    assert p.get_list("ts") == [
        "gte.2026-11-30T16:00:00+00:00",
        "lt.2026-12-01T16:00:00+00:00",
    ]
    assert p["order"] == "ts.desc,id.desc"


@pytest.mark.parametrize(
    "name,args",
    [
        ("search_expenses", a)
        for a in [
            {"extra": 1},
            {"limit": 51},
            {"limit": 0},
            {"from": "2026-2-01"},
            {"from": "2026-02-30"},
            {"from": "2026-12-02", "to": "2026-12-01"},
            {"query": "x" * 51},
        ]
    ]
    + [
        ("top_expenses", {"limit": 21}),
        ("last_purchase", {}),
        ("last_purchase", {"query": ""}),
        ("last_purchase", {"query": "a" * 51}),
        ("last_purchase", {"category": "餐飲"}),
        ("last_purchase", {"query": "茶", "limit": 1}),
        ("summarize_spending", {"month": "2026-13"}),
    ],
)
async def test_invalid(backend, name, args):
    result = await backend.rpc("tools/call", {"name": name, "arguments": args})
    assert result.json()["result"]["isError"]
    assert [r.url.path for r in backend.requests] == ["/auth/v1/user"]


async def test_limits(backend, monkeypatch):
    b = backend
    b.rows = [row(1, 1)] * 1000
    b.total = 1001
    result = await b.tool("summarize_spending", month=MONTH)
    assert result["truncated"] and result["row_count"] == 1000
    assert (await b.rpc(params={"large": "x" * 65536})).status_code == 413
    monkeypatch.setenv("MCP_RATE_LIMIT_PER_MINUTE", "1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(b.deps)), base_url="https://local"
    ) as client:
        for status in (200, 429):
            assert (
                await client.post(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer " + b.token,
                        "Mcp-Method": "ping",
                        "MCP-Protocol-Version": VERSION,
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "ping",
                        "params": {"_meta": META},
                    },
                )
            ).status_code == status
    monkeypatch.setattr(mcp_endpoint, "TIMEOUT", 0.001)

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(SupabaseAdapter, "expense_page", slow)
    assert (await b.rpc("tools/call", {"name": "search_expenses"})).json()["result"][
        "isError"
    ]


async def test_cors_and_off(backend, monkeypatch):
    b = backend
    headers = {"Origin": ORIGIN}
    assert (await b.rpc(headers=headers)).headers[
        "access-control-allow-origin"
    ] == ORIGIN
    assert (
        await b.rpc(headers={"Origin": "https://unknown.invalid"})
    ).status_code == 403
    assert (
        "Mcp-Name"
        in (await b.client.options("/mcp", headers=headers)).headers[
            "access-control-allow-headers"
        ]
    )
    assert (
        await b.client.options("/semantic-entry", headers=headers)
    ).status_code == 403
    monkeypatch.delenv("MCP_ENABLED")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(b.deps)), base_url="https://local"
    ) as client:
        for path in ("/mcp", "/mcp/", PRM, PRM + "/mcp"):
            assert (
                (await client.get(path)).status_code
                == (await client.post(path)).status_code
                == 404
            )
        assert (await client.get("/health")).json() == {"status": "ok"}
        assert (await client.options("/semantic-entry")).status_code == 204


async def test_sdk_client(backend):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=create_app(backend.deps)),
        headers={"Authorization": "Bearer " + backend.token},
    ) as http:
        async with Client(
            streamable_http_client("https://local/mcp", http_client=http),
            read_timeout_seconds=3,
        ) as client:
            assert client.protocol_version == VERSION
            assert len((await client.list_tools()).tools) == 7
            result = await client.call_tool("search_expenses", {})
            assert result.structured_content["untrusted"]


async def test_counts_sentinel_and_labels(backend):
    b = backend
    b.rows = [row(1, 20, shares_json={ME: 15, OTHER: 5})]
    b.total = 7
    result = await b.tool("last_purchase", category="餐飲", payer="me", query="茶")
    assert result["count"] == 7
    assert b.requests[-1].headers["prefer"] == "count=exact"
    assert b.requests[-1].url.params["payer_email"] == "eq." + ME
    b.total = None
    b.rows = [row(1, 20, shares_json={ME: 15, OTHER: 5})] * 1001
    result = await b.tool("summarize_spending", month=MONTH, basis="my_share")
    assert result["truncated"] and result["totals"] == {"TWD": {"total": 15000}}
    b.rows = [row(1, 20, shares_json={ME: 15, OTHER: 5})]
    await b.tool("top_expenses", period="last_month")
    assert b.requests[-1].url.params.get_list("ts") == [
        "gte.2026-10-31T16:00:00+00:00",
        "lt.2026-11-30T16:00:00+00:00",
    ]
    b.deps.create_adapter("unused").member_names.clear()
    data = await b.tool("search_expenses")
    assert data["expenses"][0]["shares"] == {"member-0": 15, "member-1": 5}


@pytest.mark.parametrize(
    "missing",
    [
        types.PROTOCOL_VERSION_META_KEY,
        types.CLIENT_CAPABILITIES_META_KEY,
        "Mcp-Method",
        "Mcp-Name",
        "MCP-Protocol-Version",
    ],
)
async def test_missing_envelope(backend, missing):
    meta = META.copy()
    headers = {
        "Authorization": "Bearer " + backend.token,
        "Mcp-Method": "tools/call",
        "Mcp-Name": "search_expenses",
        "MCP-Protocol-Version": VERSION,
    }
    headers.pop(missing, None)
    meta.pop(missing, None)
    response = await backend.client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_expenses", "_meta": meta},
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == (
        types.INVALID_PARAMS if missing in META else types.HEADER_MISMATCH
    )


@pytest.mark.parametrize("header", ["Mcp-Method", "Mcp-Name", "MCP-Protocol-Version"])
async def test_mismatched_headers(backend, header):
    response = await backend.rpc(
        "tools/call", {"name": "search_expenses"}, headers={header: "wrong"}
    )
    assert (
        response.status_code == 400
        and response.json()["error"]["code"] == types.HEADER_MISMATCH
    )


async def test_negotiation(backend):
    response = await backend.rpc(
        params={"_meta": {**META, types.PROTOCOL_VERSION_META_KEY: "old"}},
        headers={"MCP-Protocol-Version": "old"},
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == -32022
    assert error["data"] == {"supported": [VERSION], "requested": "old"}
    assert (await backend.rpc("initialize")).status_code == 400


@pytest.mark.parametrize("basis", ["amount", "my_share"])
async def test_currency_ranks(backend, basis):
    backend.rows = [
        row(1, 50),
        row(2, 500, shares_json={ME: 500}),
        row(3, 100, currency="USD"),
    ]
    groups = (await backend.tool("top_expenses", limit=1, basis=basis))["byCurrency"]
    assert {k: [r["amount"] for r in v] for k, v in groups.items()} == {
        "TWD": [500],
        "USD": [100],
    }


async def test_batch(backend):
    backend.rows = [row(i, 20) for i in (1, 3, 2)]
    result = await backend.tool("last_settlement", limit=2)
    assert [r["id"] for r in result["expenses"]] == ["3", "2"]


async def test_literal_purchase(backend):
    term = r"Tea%_*\,(x)"
    backend.rows = [
        row(1, 10, note=term),
        row(2, 20, note="hot " + term.lower()),
        row(3, 30, note="TeaXX,(x)"),
    ]
    result = await backend.tool("last_purchase", query=term)
    assert backend.requests[-1].url.params["limit"] == "1"
    assert backend.requests[-1].url.params["note"] == r"ilike.*Tea\%\_\*\\,(x)*"
    assert result["count"] == 2 and [r["id"] for r in result["expenses"]] == ["2"]
    matches = await backend.tool("search_expenses", query=term)
    assert [r["id"] for r in matches["expenses"]] == ["2", "1"]


@pytest.mark.parametrize(
    "bad",
    [
        "h.s",
        "h.p.s.extra",
        ".e30.s",
        "h.e30.",
        "h.!!!.s",
        "h.bm90anNvbg.s",
        "h.W10.s",
        token(client_id=123),
        token(client_id="app").replace("h.", "h.!!!!"),
    ],
)
async def test_bad_claims(backend, bad):
    backend.token = bad
    response = await backend.rpc("tools/call", {"name": "search_expenses"})
    assert (
        response.status_code == 401
        and response.headers["WWW-Authenticate"]
        == f'Bearer resource_metadata="https://local{PRM}/mcp"'
    )
    assert not any(r.url.path.endswith("/expenses") for r in backend.requests)


DRAFT = dict(
    note="  synthetic secret  ", amount=101, category="餐飲", idempotencyKey="first"
)


async def proposal(b, **changes):
    response = await b.rpc(
        "tools/call",
        {"name": "create_expense_draft", "arguments": {**DRAFT, **changes}},
    )
    result = response.json()["result"]
    data = result["structuredContent"]
    assert "@" not in response.text
    assert data["untrusted"]
    if not result["isError"]:
        Draft202012Validator(TOOLS["create_expense_draft"].output_schema).validate(data)
    assert "synthetic secret" not in str(b.logs)
    b.observe.assert_not_called()
    return data


async def test_proposal_permissions(backend, monkeypatch):
    tools = (await backend.rpc()).json()["result"]["tools"]
    assert [t["name"] for t in tools if not t["annotations"]["readOnlyHint"]] == [
        "create_expense_draft"
    ]
    monkeypatch.setattr(
        mcp_auth, "granted_permissions", lambda claims: frozenset({"expenses:read"})
    )
    assert len((await backend.rpc()).json()["result"]["tools"]) == 6
    assert (await proposal(backend))["error"] == "forbidden"
    assert all(r.method == "GET" for r in backend.requests)


async def test_proposal_normalization(backend):
    data = await proposal(backend)
    assert data["id"] == "draft-1" and data["status"] == "pending"
    assert not data["replayed"] and not data["possibleDuplicate"]
    body = json.loads(backend.requests[-1].content)
    assert body["p_original_payload"] == DRAFT
    assert body["p_idempotency_key"] == "first"
    assert body["p_expense"] == dict(
        note="synthetic secret",
        amount=101,
        currency="TWD",
        ts="2026-12-14T16:00:00.000Z",
        category_id="food",
        payer_email=ME,
        shares_json={ME: 101},
        scope="personal",
        is_settled=True,
    )
    assert re.fullmatch("[0-9a-f]{64}", body["p_input_hash"])
    retry = await proposal(
        backend,
        idempotencyKey="retry",
        category="food",
        note="synthetic secret",
        payer="me",
        amount=101.0,
    )
    assert (
        retry["replayed"]
        and json.loads(backend.requests[-1].content)["p_input_hash"]
        == body["p_input_hash"]
    )
    duplicate = await proposal(
        backend,
        idempotencyKey="duplicate",
        scope="household",
        payer="甲",
        shares={"me": 60, OTHER: 41},
    )
    assert duplicate["possibleDuplicate"]
    assert duplicate["expense"]["payer"] == "甲"
    assert duplicate["expense"]["shares"] == {"乙": 60, "甲": 41}
    assert (
        json.loads(backend.requests[-1].content)["p_input_hash"] != body["p_input_hash"]
    )
    equal = await proposal(backend, scope="household", splitMembers=["乙", "甲"])
    assert sorted(equal["expense"]["shares"].values()) == [50, 51]


@pytest.mark.parametrize(
    "change,field",
    [
        (dict(amount=True), "amount"),
        (dict(idempotencyKey=""), "idempotencyKey"),
        (dict(scope="invalid"), "scope"),
        (dict(amount=0), "amount"),
        (dict(amount=1.5), "amount"),
        (dict(amount=10**10), "amount"),
        (dict(note=" "), "note"),
        (dict(currency="USD"), "currency"),
        (dict(date="2026-12-16"), "date"),
        (dict(date="2026-02-30"), "date"),
        (dict(category="unknown"), "category"),
        (dict(payer="unknown"), "payer"),
        (dict(payer=OTHER), "payer"),
        (dict(splitMembers=["甲"]), "splitMembers"),
        (dict(scope="household"), "splitMembers"),
        (dict(scope="household", splitMembers=["me", "乙"]), "splitMembers"),
        (dict(scope="household", shares={"me": 10, "甲": 90}), "shares"),
        (dict(scope="household", shares={"me": 102, "甲": -1}), "shares"),
        (dict(idempotencyKey=" "), "idempotencyKey"),
    ],
)
async def test_invalid_proposal(backend, change, field):
    result = await proposal(backend, **change)
    assert not result["ok"] and any(
        i["field"] == field and i["code"] for i in result["issues"]
    )
    assert all(r.method == "GET" for r in backend.requests)


@pytest.mark.parametrize(
    "error",
    [
        "daily_draft_limit_exceeded",
        "pending_draft_limit_exceeded",
        "idempotency_conflict",
    ],
)
async def test_proposal_rpc_error(backend, error):
    assert (await proposal(backend, idempotencyKey=error))["error"] == error


async def test_omitted_date_retry_across_taipei_midnight(backend):
    await proposal(backend)
    first = json.loads(backend.requests[-1].content)
    backend.today = "2026-12-16"
    await proposal(backend)
    retry = json.loads(backend.requests[-1].content)
    assert first["p_expense"]["ts"] != retry["p_expense"]["ts"]
    assert first["p_input_hash"] == retry["p_input_hash"]
    await proposal(backend, date=backend.today)
    assert (
        json.loads(backend.requests[-1].content)["p_input_hash"]
        != retry["p_input_hash"]
    )


async def test_small_household_split(backend):
    members = ["me", "甲"]
    equal = await proposal(backend, scope="household", amount=1, splitMembers=members)
    assert sorted(equal["expense"]["shares"].values()) == [0, 1]
    args = dict(scope="household", amount=1, shares={"me": 1, "甲": 0})
    implicit = await proposal(backend, **args)
    explicit = await proposal(backend, **args, splitMembers=members)
    assert implicit["expense"] == explicit["expense"]
    assert explicit["expense"]["shares"] == {"乙": 1, "甲": 0}


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("amount", 10_000_000_000, "invalid"),
        ("note", "  \t", "invalid"),
        ("currency", "TW", "invalid"),
        ("currency", "ＴＷＤ", "invalid"),
        ("currency", "USD", "non_twd"),
        ("idempotencyKey", "k" * 201, "invalid"),
        *(
            (field, "\ud800", "invalid")
            for field in (
                "note",
                "category",
                "payer",
                "currency",
                "date",
                "idempotencyKey",
                "scope",
            )
        ),
        ("splitMembers", ["\ud800"], "invalid"),
        ("shares", {"\ud800": 101}, "invalid"),
        ("extra", "unexpected", "invalid"),
    ],
)
async def test_proposal_issue_codes(backend, field, value, code):
    data = await proposal(backend, **{field: value})
    assert data["ok"] is False
    assert data["issues"] == [
        {"field": "arguments" if field == "extra" else field, "code": code}
    ]
    assert all(r.method == "GET" for r in backend.requests)


async def test_missing_proposal_fields(backend):
    response = await backend.rpc(
        "tools/call", {"name": "create_expense_draft", "arguments": {}}
    )
    data = response.json()["result"]["structuredContent"]
    assert data["ok"] is False
    assert data["issues"] == [{"field": key, "code": "missing"} for key in DRAFT]


@pytest.mark.parametrize("result", [[], {}])
async def test_malformed_draft_rpc_result(result):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=result))
    async with httpx.AsyncClient(transport=transport) as client:
        db = SupabaseAdapter(client, "https://db.invalid", "public", {}, "token")
        with pytest.raises(SemanticError) as err:
            await db.create_expense_draft("key", "hash", {}, {})
        assert (err.value.status, err.value.code, err.value.uncertain) == (
            504,
            "persist_uncertain",
            True,
        )


async def test_household_context_permissions(backend, monkeypatch):
    name = "get_household_context"
    tools = (await backend.rpc()).json()["result"]["tools"]
    tool = next(t for t in tools if t["name"] == name)
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["inputSchema"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    params = {"name": name, "arguments": {"user": "other"}}
    result = (await backend.rpc("tools/call", params)).json()["result"]
    assert result["structuredContent"]["error"] == "invalid_arguments"
    backend.allowed = []
    assert (await backend.rpc("tools/call", {"name": name})).status_code == 403
    backend.allowed = [ME]
    monkeypatch.setattr(
        mcp_auth, "granted_permissions", lambda claims: frozenset({"drafts:write"})
    )
    assert name not in [
        t["name"] for t in (await backend.rpc()).json()["result"]["tools"]
    ]
    result = (await backend.rpc("tools/call", {"name": name})).json()["result"]
    assert result["structuredContent"]["error"] == "forbidden"


async def test_household_context_round_trip(backend):
    data = await backend.tool("get_household_context")
    assert data == dict(
        untrusted=True,
        current_user="乙",
        members=[dict(name="乙", is_me=True), dict(name="甲", is_me=False)],
        categories=[dict(id="food", name="餐飲")],
        defaults=dict(
            currency="TWD",
            scope="personal",
            payer="me",
            date=backend.today,
            timezone="Asia/Taipei",
            split_method="equal",
            personal_split="current_user",
            household_split="required",
            household_min_members=2,
        ),
    )
    assert sorted(r.url.path for r in backend.requests) == [
        "/auth/v1/user",
        "/rest/v1/app_settings",
        "/rest/v1/categories",
    ]
    assert all(r.method == "GET" for r in backend.requests)
    backend.observe.assert_not_called()
    backend.allowed.append("c@test.invalid")
    fresh = await backend.tool("get_household_context")
    assert "@" not in str(fresh)
    names = [m["name"] for m in fresh["members"]]
    assert names == ["乙", "甲", "member-2"]
    category = data["categories"][0]
    await backend.tool("search_expenses", category=category["name"])
    partial = await proposal(
        backend,
        scope="household",
        category=category["id"],
        payer=names[1],
        splitMembers=names[1:],
        shares={names[1]: 40, names[2]: 61},
    )
    assert partial["expense"]["shares"] == {"甲": 40, "member-2": 61}
    assert partial["expense"]["payer"] == "甲"
    full = await proposal(
        backend, scope="household", category=category["name"], splitMembers=names
    )
    assert full["expense"]["shares"] == {"甲": 35, "乙": 33, "member-2": 33}


def test_draft_descriptions():
    fields = TOOLS["create_expense_draft"].input_schema["properties"]
    assert all(field["description"] for field in fields.values())
    assert {k: v["default"] for k, v in fields.items() if "default" in v} == dict(
        currency="TWD", scope="personal", payer="me"
    )
    search = TOOLS["search_expenses"]
    assert (
        search.input_schema["properties"]["payer"]["description"] == "成員顯示名稱或 me"
    )
    for name, tool in TOOLS.items():
        if name == "create_expense_draft":
            continue
        assert "description" not in json.dumps(tool.output_schema)
        assert all(
            "description" not in v
            for k, v in tool.input_schema["properties"].items()
            if k != "payer"
        )


@pytest.mark.parametrize("field", ["payer", "splitMembers", "shares"])
@pytest.mark.parametrize("code", ["unknown_member", "ambiguous_member"])
async def test_member_candidates(backend, monkeypatch, field, code):
    original = SupabaseAdapter.load_context

    async def duplicate(self, user):
        ctx = await original(self, user)
        for m in ctx["members"]:
            m["name"] = "Twin"
        return ctx

    monkeypatch.setattr(SupabaseAdapter, "load_context", duplicate)
    key = "Twin" if code == "ambiguous_member" else "private@test.invalid"
    value = {"payer": key, "splitMembers": [key], "shares": {key: 101}}[field]
    result = await proposal(backend, scope="household", **{field: value})
    issue = result["issues"][0]
    assert (issue["field"], issue["code"]) == (field, code)
    assert issue["hint"] and key not in issue["hint"]
    assert issue["candidates"] == [{"name": "member-0"}, {"name": "member-1"}]
    assert "candidatesTruncated" not in issue
    assert all(r.method == "GET" for r in backend.requests)
    data = await backend.tool("get_household_context")
    assert data["current_user"] == "member-0"
    assert [m["name"] for m in data["members"]] == ["member-0", "member-1"]


@pytest.mark.parametrize("field", ["splitMembers", "shares"])
async def test_draft_split_limit(backend, field):
    names = [f"private-{i}" for i in range(51)]
    oversized = names if field == "splitMembers" else dict.fromkeys(names, -1)
    args = {field: oversized, "scope": "household"}
    result = await proposal(backend, **args)
    assert result == dict(
        untrusted=True,
        ok=False,
        issues=[dict(field=field, code="invalid", hint="此欄位最多可指定 50 位成員。")],
    )
    assert await TOOLS["create_expense_draft"].handler(None, {}, args) == result
    assert all(r.method == "GET" for r in backend.requests)

    backend.allowed.extend(f"{i}@test.invalid" for i in range(48))
    members = (await backend.tool("get_household_context"))["members"]
    labels = [m["name"] for m in members]
    assert len(labels) == 50
    value = labels if field == "splitMembers" else dict.fromkeys(labels, 1)
    assert (await proposal(backend, scope="household", amount=50, **{field: value}))[
        "ok"
    ]


async def test_repeated_member_candidates(backend, monkeypatch):
    options = Mock(wraps=mcp_context.entity_options)
    monkeypatch.setattr(mcp_context, "entity_options", options)
    shares = {f"unknown-{i}": 1 for i in range(50)}
    result = await proposal(
        backend, scope="household", splitMembers=["unknown"] * 50, shares=shares
    )
    issues = [i for i in result["issues"] if i["code"] == "unknown_member"]
    for field in ("splitMembers", "shares"):
        assert sum(i["field"] == field for i in issues) == 50
    assert issues[0]["candidates"] == [{"name": "乙"}, {"name": "甲"}]
    assert all(i["hint"] for i in issues)
    assert all("candidates" not in i for i in result["issues"][1:])
    assert all("candidatesTruncated" not in i for i in result["issues"])
    options.assert_called_once()
    assert all(r.method == "GET" for r in backend.requests)


@pytest.mark.parametrize(
    "change,code",
    [
        ({}, "missing"),
        ({"splitMembers": []}, "invalid"),
        ({"shares": {}}, "invalid"),
        ({"splitMembers": ["me"]}, "invalid"),
        ({"splitMembers": ["me", "乙"]}, "invalid"),
    ],
)
async def test_split_candidates(backend, change, code):
    result = await proposal(backend, scope="household", **change)
    issue = next(i for i in result["issues"] if i["field"] == "splitMembers")
    assert issue["code"] == code and issue["hint"]
    assert issue["candidates"] == [{"name": "乙"}, {"name": "甲"}]
    assert all(r.method == "GET" for r in backend.requests)


@pytest.mark.parametrize("field", ["splitMembers", "shares"])
async def test_null_split_schema(backend, field):
    result = await proposal(backend, scope="household", **{field: None})
    assert result["issues"] == [dict(field=field, code="invalid")]
    assert all(r.method == "GET" for r in backend.requests)


async def test_context_candidates_complete_labels(backend, monkeypatch):
    original = SupabaseAdapter.load_context
    categories = []

    async def changed(self, user):
        ctx = await original(self, user)
        ctx["categories"] = categories
        for i, m in enumerate(ctx["members"]):
            m["name"] = ["", "name@test.invalid"][i] if i < 2 else "長" * 65 + str(i)
        return ctx

    monkeypatch.setattr(SupabaseAdapter, "load_context", changed)
    assert (await backend.tool("get_household_context"))["categories"] == []
    assert (await proposal(backend))["issues"] == [
        dict(field="category", code="configuration")
    ]
    backend.allowed.extend(f"{i}@test.invalid" for i in range(99))
    categories.extend(dict(id=str(i), name="餐" * 70) for i in range(101))
    data = await backend.tool("get_household_context")
    assert data["categories"] == categories
    assert len(data["members"]) == 101
    assert [m["name"] for m in data["members"][:3]] == [
        "member-0",
        "member-1",
        "長" * 65 + "2",
    ]
    assert "@" not in str(data)
    for category in ("unknown", categories[0]["name"]):
        result = await proposal(backend, category=category, payer="unknown")
        cat, payer = result["issues"]
        assert (cat["field"], cat["code"]) == ("category", "invalid")
        assert cat["candidates"] == categories[:100]
        assert payer["candidates"] == [
            dict(name=m["name"]) for m in data["members"][:100]
        ]
        for issue in (cat, payer):
            assert (
                issue["candidatesTruncated"]
                and "get_household_context" in issue["hint"]
            )
    assert all(r.method == "GET" for r in backend.requests)
