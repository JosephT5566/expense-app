import asyncio
import base64
import json
from unittest.mock import Mock

import httpx
import pytest
from jsonschema import Draft202012Validator

from semantic_entry import mcp_auth, mcp_endpoint, tracing
from semantic_entry.mcp_endpoint import PRM, VERSION
from semantic_entry.query_tools import TOOLS
from semantic_entry.server import create_app, environment_dependencies
from semantic_entry.supabase import SupabaseAdapter

ME = "b@test.invalid"
OTHER = "a@test.invalid"
ORIGIN = "https://client.invalid"
MONTH = "2026-12"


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
        assert req.method == "GET" and req.headers["apikey"] == "public"
        assert req.headers["Authorization"] == "Bearer " + self.token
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
                if p["order"].startswith("amount.desc"):
                    data.sort(key=lambda r: r["amount"], reverse=True)
                if self.total:
                    return httpx.Response(
                        200, json=data, headers={"Content-Range": f"0-999/{self.total}"}
                    )
            case _:
                pytest.fail("unexpected Supabase request")
        return httpx.Response(200, json=data)

    async def rpc(self, method="tools/list", params=None, **kwargs):
        headers = {"Authorization": "Bearer " + self.token, **kwargs.pop("headers", {})}
        return await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1},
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
        return {**await original(self, user), "today": "2026-12-15"}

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
    assert len(tools) == 5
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
    assert mcp_auth.granted_permissions({"client_id": "app"}) == {"expenses:read"}
    assert not mcp_auth.granted_permissions({})
    monkeypatch.setattr(mcp_auth, "granted_permissions", lambda claims: frozenset())
    assert (await b.rpc()).json()["result"]["tools"] == []
    assert (await b.rpc("tools/call", params)).json()["result"]["isError"]
    assert not any(r.url.path.endswith("expenses") for r in b.requests)


async def test_questions(backend):
    b = backend
    assert (await b.tool("top_expenses"))["expenses"][0]["amount"] == 75
    assert b.requests[-1].url.params["order"].startswith("amount.desc")
    assert (await b.tool("top_expenses", scope="household"))["expenses"][0][
        "amount"
    ] == 40
    assert (await b.tool("top_expenses", basis="my_share"))["expenses"][0][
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
        "updated_at.desc",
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
        row(2, 20),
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
                    headers={"Authorization": "Bearer " + b.token},
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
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
            assert len((await client.list_tools()).tools) == 5
            result = await client.call_tool("search_expenses", {})
            assert result.structured_content["untrusted"]


async def test_counts_sentinel_and_labels(backend):
    b = backend
    b.rows = [row(1, 20, shares_json={ME: 15, OTHER: 5})]
    b.total = 7
    result = await b.tool("last_purchase", category="餐飲", payer="me", limit=1)
    assert result["match_count"] == 7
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
