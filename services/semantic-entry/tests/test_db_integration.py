"""Explicit opt-in, localhost-only disposable SQL tests (never production)."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from conftest import ROW


def local_url(value):
    parsed = urlparse(value)
    if (
        parsed.scheme not in ("http", "https")
        or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Integration tests require an explicit localhost Supabase URL")
    return value.rstrip("/")


def jwt(role, email=None, sub=None):
    def encode(value):
        return base64.urlsafe_b64encode(
            json.dumps(value, separators=(",", ":")).encode()
        ).rstrip(b"=")

    body = (
        encode({"alg": "HS256", "typ": "JWT"})
        + b"."
        + encode({"role": role, "email": email, "sub": sub, "exp": 4102444800})
    )
    signature = hmac.new(
        b"synthetic-local-test-secret-at-least-32-characters", body, hashlib.sha256
    ).digest()
    return (body + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def payload(email="a@example.test"):
    return {
        "note": "synthetic integration",
        "amount": 851,
        "currency": "TWD",
        "ts": "2026-03-01T16:00:00.000Z",
        "payer_email": email,
        "scope": "personal",
        "shares_json": {email: 851},
        "category_id": ROW["category_id"],
        "is_settled": True,
    }


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    # Fail closed before obtaining credentials, clients or performing mutations.
    url = local_url(os.environ.get("TEST_SUPABASE_URL", os.environ.get("API_URL", "")))
    standalone = os.environ.get("TEST_STANDALONE_POSTGREST") == "1"
    key = (
        jwt("anon")
        if standalone
        else os.environ.get("TEST_SUPABASE_ANON_KEY", os.environ.get("ANON_KEY", ""))
    )
    service_key = (
        jwt("service_role")
        if standalone
        else os.environ.get(
            "TEST_SUPABASE_SERVICE_KEY", os.environ.get("SERVICE_ROLE_KEY", "")
        )
    )
    prefix = "" if standalone else "/rest/v1"
    if not key or not service_key:
        raise ValueError("Local test keys required")
    async with httpx.AsyncClient(
        base_url=url, timeout=30, limits=httpx.Limits(max_connections=120)
    ) as client:

        async def call(role, method, path, body=None, params=None):
            token = {"admin": service_key, "anon": key}.get(role, tokens.get(role, key))
            return await client.request(
                method,
                prefix + path,
                json=body,
                params=params,
                headers={
                    "apikey": key,
                    "Authorization": f"Bearer {token}",
                    "Prefer": "return=representation",
                },
            )

        tokens = {}
        for letter in ("a", "b"):
            email = f"{letter}@example.test"
            if standalone:
                tokens[letter] = jwt(
                    "authenticated",
                    email,
                    f"{letter * 8}-{letter * 4}-4{letter * 3}-8{letter * 3}-{letter * 12}",
                )
            else:
                headers = {"apikey": key}
                body = {"email": email, "password": "Synthetic-only-test-password-573!"}
                signed = await client.post(
                    "/auth/v1/token?grant_type=password", headers=headers, json=body
                )
                if not signed.is_success:
                    signed = await client.post(
                        "/auth/v1/signup", headers=headers, json=body
                    )
                signed.raise_for_status()
                tokens[letter] = signed.json()["access_token"]
        for table in (
            "semantic_entry_requests",
            "semantic_entry_quota",
            "scheduled_expenses",
            "expenses",
        ):
            column = "id" if table in ("expenses", "scheduled_expenses") else "user_id"
            result = await call(
                "admin", "DELETE", f"/{table}", params={column: "not.is.null"}
            )
            result.raise_for_status()
        yield call


async def create(db, role, identifier, expense=None, digest="a" * 64):
    return await db(
        role,
        "POST",
        "/rpc/create_semantic_expense",
        {
            "p_request_id": identifier,
            "p_input_hash": digest,
            "p_expense": expense or payload(),
        },
    )


pytestmark = pytest.mark.asyncio(loop_scope="module")


async def test_concurrent_matching_requests(db):
    identifier = str(uuid4())
    responses = await asyncio.gather(*(create(db, "a", identifier) for _ in range(20)))
    assert all(r.is_success for r in responses)
    results = [r.json() for r in responses]
    assert len({r["expense"]["id"] for r in results}) == 1
    assert sum(not r["replayed"] for r in results) == 1
    rows = await db(
        "admin", "GET", "/expenses", params={"id": f"eq.{results[0]['expense']['id']}"}
    )
    assert len(rows.json()) == 1


async def test_hash_and_user_isolation(db):
    identifier = str(uuid4())
    first = await create(db, "a", identifier)
    assert first.is_success
    conflict = await create(db, "a", identifier, digest="b" * 64)
    assert conflict.status_code == 409 and conflict.json()["code"] == "PT409"
    second = await create(db, "b", identifier, payload("b@example.test"))
    assert (
        second.is_success
        and first.json()["expense"]["id"] != second.json()["expense"]["id"]
    )
    rows = await db(
        "b",
        "GET",
        "/semantic_entry_requests",
        params={"expense_id": f"eq.{first.json()['expense']['id']}"},
    )
    assert rows.is_success and rows.json() == []


@pytest.mark.parametrize(
    "patch",
    [
        {"amount": -1},
        {"currency": "USD"},
        {"amount": 1.5},
        {"payer_email": "b@example.test"},
        {"is_settled": False},
        {"shares_json": {"unknown@example.test": 851}},
        {
            "scope": "household",
            "is_settled": False,
            "shares_json": {"a@example.test": 850, "b@example.test": 2},
        },
        {"ts": "2026-03-01T17:00:00Z"},
        {"note": "fixture_insert_failure"},
    ],
)
async def test_failed_write_rolls_back(db, patch):
    before = await db("admin", "GET", "/expenses", params={"select": "id"})
    identifier = str(uuid4())
    failed = await create(db, "a", identifier, {**payload(), **patch})
    assert not failed.is_success
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    after = await db("admin", "GET", "/expenses", params={"select": "id"})
    assert ledger.is_success and ledger.json() == [] and after.json() == before.json()


async def test_discarded_response_edits_and_deletion(db):
    identifier = str(uuid4())
    assert (await create(db, "a", identifier)).is_success
    replay = (await create(db, "a", identifier)).json()
    assert replay["replayed"]
    expense_id = replay["expense"]["id"]
    params = {"id": f"eq.{expense_id}"}
    assert (await db("a", "PATCH", "/expenses", {"note": "edited"}, params)).is_success
    assert (await create(db, "a", identifier)).json()["expense"][
        "note"
    ] == "synthetic integration"
    assert (await db("a", "GET", "/expenses", params=params)).json()[0][
        "note"
    ] == "edited"
    assert (await db("a", "DELETE", "/expenses", params=params)).is_success
    assert (await create(db, "a", identifier)).json()["expense"]["id"] == expense_id
    assert (await db("a", "GET", "/expenses", params=params)).json() == []


async def test_denied_mutations_and_anonymous_rpc(db):
    for table in ("semantic_entry_requests", "semantic_entry_quota"):
        for method in ("POST", "PATCH", "DELETE"):
            response = await db(
                "a",
                method,
                f"/{table}",
                {"user_id": str(uuid4())} if method != "DELETE" else None,
                {"user_id": "not.is.null"} if method != "POST" else None,
            )
            assert not response.is_success
    assert not (await create(db, "anon", str(uuid4()))).is_success
    assert not (
        await db("anon", "POST", "/rpc/consume_semantic_entry_quota", {})
    ).is_success


async def test_101_quota_attempts(db):
    responses = await asyncio.gather(
        *(db("a", "POST", "/rpc/consume_semantic_entry_quota", {}) for _ in range(101))
    )
    assert all(r.is_success for r in responses)
    assert sum(r.json() is True for r in responses) == 100
    assert sum(r.json() is False for r in responses) == 1


async def create_batch(db, role, identifier, expenses, digest="a" * 64):
    return await db(
        role,
        "POST",
        "/rpc/create_semantic_expenses",
        {
            "p_request_id": identifier,
            "p_input_hash": digest,
            "p_expenses": expenses,
        },
    )


async def batch_expense_ids(db):
    response = await db("admin", "GET", "/expenses", params={"select": "id"})
    response.raise_for_status()
    return {row["id"] for row in response.json()}


async def test_batch_length_one_and_replay(db):
    before = await batch_expense_ids(db)
    identifier = str(uuid4())
    first = await create_batch(db, "a", identifier, [payload()])
    assert first.is_success, first.text
    result = first.json()
    assert result["replayed"] is False and len(result["expenses"]) == 1
    replay = await create_batch(db, "a", identifier, [payload()])
    assert replay.is_success
    assert replay.json() == {**result, "replayed": True}
    assert await batch_expense_ids(db) == before | {result["expenses"][0]["id"]}


async def test_batch_concurrent_matching_requests(db):
    before = await batch_expense_ids(db)
    identifier = str(uuid4())
    responses = await asyncio.gather(
        *(create_batch(db, "a", identifier, [payload(), payload()]) for _ in range(20))
    )
    assert all(response.is_success for response in responses)
    results = [response.json() for response in responses]
    assert sum(result["replayed"] is False for result in results) == 1
    ids = {expense["id"] for expense in results[0]["expenses"]}
    assert len(ids) == 2
    assert all(result["expenses"] == results[0]["expenses"] for result in results)
    assert await batch_expense_ids(db) == before | ids


async def test_batch_hash_conflict_and_user_isolation(db):
    identifier = str(uuid4())
    first = await create_batch(db, "a", identifier, [payload()])
    assert first.is_success
    conflict = await create_batch(db, "a", identifier, [payload()], digest="b" * 64)
    assert conflict.status_code == 409 and conflict.json()["code"] == "PT409"
    second = await create_batch(db, "b", identifier, [payload("b@example.test")])
    assert second.is_success and second.json()["replayed"] is False
    assert first.json()["expenses"][0]["id"] != second.json()["expenses"][0]["id"]
    ledger = await db(
        "b",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.is_success and len(ledger.json()) == 1
    assert ledger.json()[0]["result"]["expenses"] == second.json()["expenses"]


@pytest.mark.parametrize(
    "patch",
    [{"amount": 1.5}, {"currency": "USD"}, {"note": "fixture_insert_failure"}],
)
async def test_batch_failed_write_rolls_back(db, patch):
    before = await batch_expense_ids(db)
    identifier = str(uuid4())
    failed = await create_batch(
        db, "a", identifier, [payload(), {**payload(), **patch}]
    )
    assert not failed.is_success
    if patch.get("note") != "fixture_insert_failure":
        body = failed.json()
        assert failed.status_code == 422 and body["code"] == "PT422"
        assert json.loads(body["details"]) == {"index": 1}
        print("Batch PT422 response:", json.dumps(body, sort_keys=True))
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.is_success and ledger.json() == []
    assert await batch_expense_ids(db) == before


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"ts": "not-a-date"}, "Invalid expense date"),
        ({"category_id": "not-a-uuid"}, "Invalid category"),
        (
            {
                "scope": "household",
                "is_settled": False,
                "amount": 10000000000,
                "shares_json": {
                    "a@example.test": 5000000000,
                    "b@example.test": 5000000000,
                },
            },
            "Invalid amount",
        ),
    ],
)
async def test_batch_cast_boundary_errors_keep_index(db, patch, message):
    # The integration fixture uses unrestricted numeric; the RPC enforces the limit.
    before = await batch_expense_ids(db)
    identifier = str(uuid4())
    failed = await create_batch(
        db, "a", identifier, [payload(), {**payload(), **patch}]
    )
    body = failed.json()
    print("Batch cast-boundary PT422 response:", json.dumps(body, sort_keys=True))
    assert failed.status_code == 422 and body["code"] == "PT422"
    assert body["message"] == message
    assert json.loads(body["details"]) == {"index": 1}
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.is_success and ledger.json() == []
    assert await batch_expense_ids(db) == before


@pytest.mark.parametrize("size", [0, 21])
async def test_batch_invalid_length(db, size):
    identifier = str(uuid4())
    before = await batch_expense_ids(db)
    response = await create_batch(db, "a", identifier, [payload()] * size)
    assert response.status_code == 422 and response.json()["code"] == "PT422"
    assert response.json()["message"] == "Invalid expense batch"
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.is_success and ledger.json() == []
    assert await batch_expense_ids(db) == before


async def test_batch_anonymous_rpc_denied(db):
    response = await create_batch(db, "anon", str(uuid4()), [payload()])
    assert not response.is_success


def batch_adapter_client(db):
    from semantic_entry.supabase import SupabaseAdapter

    async def forward(request):
        # Exercise the real adapter wire format through the fixture's caller JWT.
        path = request.url.path.removeprefix("/rest/v1")
        return await db(
            "a",
            request.method,
            path,
            json.loads(request.content) if request.content else None,
            dict(request.url.params),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(forward))
    adapter = SupabaseAdapter(
        client,
        "http://localhost",
        jwt("anon"),
        {},
        jwt("authenticated", "a@example.test"),
    )
    return client, adapter


async def set_batch_adapter_identity(db, adapter, identifier):
    ledger = await db(
        "a",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    ledger.raise_for_status()
    adapter.verified = {"id": ledger.json()[0]["user_id"], "email": "a@example.test"}


async def test_adapter_batch_success_replay_lookup_and_v2_guard(db):
    from semantic_entry.errors import SemanticError

    identifier = str(uuid4())
    client, adapter = batch_adapter_client(db)
    async with client:
        first = await adapter.persist_expenses(
            identifier, "a" * 64, [payload(), payload()]
        )
        assert len(first["expenses"]) == 2 and first["replayed"] is False
        replay = await adapter.persist_expenses(
            identifier, "a" * 64, [payload(), payload()]
        )
        assert replay == {**first, "replayed": True}
        await set_batch_adapter_identity(db, adapter, identifier)
        assert await adapter.lookup_completed_v3(identifier, "a" * 64) == replay
        with pytest.raises(SemanticError) as exc:
            await adapter.lookup_completed(identifier, "a" * 64)
        assert exc.value.status == 409 and exc.value.code == "unsupported_version"


async def test_adapter_batch_second_row_rejected_atomically(db):
    from semantic_entry.errors import SemanticError

    identifier = str(uuid4())
    before = await batch_expense_ids(db)
    client, adapter = batch_adapter_client(db)
    async with client:
        with pytest.raises(SemanticError) as exc:
            await adapter.persist_expenses(
                identifier, "a" * 64, [payload(), {**payload(), "currency": "USD"}]
            )
        assert exc.value.status == 422 and exc.value.code == "rpc_rejected"
        assert exc.value.diagnostics["rowIndex"] == 1
    assert await batch_expense_ids(db) == before
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.json() == []


async def test_adapter_single_rpc_after_batch_is_certain_conflict(db):
    from semantic_entry.errors import SemanticError

    client, adapter = batch_adapter_client(db)
    async with client:
        identifier = str(uuid4())
        await adapter.persist_expenses(identifier, "a" * 64, [payload(), payload()])
        with pytest.raises(SemanticError) as exc:
            await adapter.persist_expense(identifier, "a" * 64, payload())
        assert (
            exc.value.status == 409
            and exc.value.code == "conflict"
            and not exc.value.uncertain
        )


async def test_adapter_batch_different_hash_conflicts(db):
    from semantic_entry.errors import SemanticError

    client, adapter = batch_adapter_client(db)
    async with client:
        identifier = str(uuid4())
        await adapter.persist_expenses(identifier, "a" * 64, [payload()])
        with pytest.raises(SemanticError) as exc:
            await adapter.persist_expenses(identifier, "b" * 64, [payload()])
        assert exc.value.status == 409 and exc.value.code == "conflict"


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "shares",
    [
        {"a@example.test": 850, "b@example.test": 1},
        {"a@example.test": 851, "b@example.test": 0},
        {"a@example.test": 426, "b@example.test": 425},
    ],
)
async def test_custom_and_equal_shares_persist_exactly(db, batch, shares):
    expense = {
        **payload(),
        "scope": "household",
        "is_settled": False,
        "shares_json": shares,
    }
    identifier = str(uuid4())
    response = (
        await create_batch(db, "a", identifier, [expense])
        if batch
        else await create(db, "a", identifier, expense)
    )
    assert response.is_success, response.text
    result = response.json()
    row = result["expenses"][0] if batch else result["expense"]
    assert row["shares_json"] == shares
    persisted = await db("a", "GET", "/expenses", params={"id": f"eq.{row['id']}"})
    assert persisted.json()[0]["shares_json"] == shares


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "shares",
    [
        {"a@example.test": 850, "b@example.test": 2},
        {"a@example.test": 852, "b@example.test": -1},
        {"a@example.test": 850.5, "b@example.test": 0.5},
        {"a@example.test": 850, "outsider@example.test": 1},
    ],
)
async def test_invalid_custom_shares_rollback(db, batch, shares):
    before = await batch_expense_ids(db)
    expense = {
        **payload(),
        "scope": "household",
        "is_settled": False,
        "shares_json": shares,
    }
    identifier = str(uuid4())
    response = (
        await create_batch(db, "a", identifier, [payload(), expense])
        if batch
        else await create(db, "a", identifier, expense)
    )
    assert response.status_code == 422 and response.json()["code"] == "PT422"
    assert await batch_expense_ids(db) == before
    ledger = await db(
        "admin",
        "GET",
        "/semantic_entry_requests",
        params={"request_id": f"eq.{identifier}"},
    )
    assert ledger.json() == []


async def test_adapter_recent_household_reads_visible_rows_only(db):
    """Disposable fixture RLS coverage; does not establish production policy behavior."""
    household = {
        **payload(),
        "scope": "household",
        "is_settled": False,
        "amount": 100,
        "shares_json": {"a@example.test": 50, "b@example.test": 50},
        "ts": "2026-03-03T16:00:00.000Z",
    }
    created = await create(db, "a", str(uuid4()), household)
    created.raise_for_status()
    await create(
        db,
        "b",
        str(uuid4()),
        {**payload("b@example.test"), "ts": "2026-03-04T16:00:00.000Z"},
    )
    client, adapter = batch_adapter_client(db)
    async with client:
        adapter.verified = {"id": "a", "email": "a@example.test"}
        rows = await adapter.find_recent_household_splits()
    assert 1 <= len(rows) <= 10
    assert all(
        r["scope"] == "household" and set(r) == {"ts", "amount", "scope", "shares_json"}
        for r in rows
    )
    assert any(r["ts"].startswith("2026-03-03") for r in rows)


def taipei_date_iso(days_offset: int) -> str:
    target = datetime.now(ZoneInfo("Asia/Taipei")).date() + timedelta(days=days_offset)
    return f"{target.isoformat()}T00:00:00+08:00"


def scheduled_payload(email="a@example.test", **overrides):
    return {
        "note": "房租",
        "amount": 18000,
        "currency": "TWD",
        "scheduled_for": taipei_date_iso(2),
        "payer_email": email,
        "scope": "personal",
        "shares_json": {email: 18000},
        "category_id": ROW["category_id"],
        "kind": "one_time",
        "recurrence_rule": None,
        "recurrence_weekday": None,
        "recurrence_month_day": None,
        **overrides,
    }


async def create_scheduled(db, role, identifier, schedule=None, digest="d" * 64):
    return await db(
        role,
        "POST",
        "/rpc/create_semantic_scheduled_expense",
        {
            "p_request_id": identifier,
            "p_input_hash": digest,
            "p_schedule": schedule if schedule is not None else scheduled_payload(),
        },
    )


async def test_scheduled_rpc_creates_replays_and_rejects_conflict(db):
    identifier = str(uuid4())
    first = await create_scheduled(db, "a", identifier)
    assert first.is_success, first.text
    body = first.json()
    assert body["replayed"] is False
    row = body["scheduledExpense"]
    assert row["owner_email"] == "a@example.test"
    assert row["status"] == "pending"
    assert row["timezone"] == "Asia/Taipei"
    assert row["created_expense_id"] is None

    replay = await create_scheduled(db, "a", identifier)
    assert replay.is_success, replay.text
    assert replay.json() == {"scheduledExpense": row, "replayed": True}

    conflict = await create_scheduled(db, "a", identifier, digest="e" * 64)
    assert conflict.status_code == 409 and conflict.json()["code"] == "PT409"


async def test_scheduled_rpc_auth_and_validation(db):
    anon = await create_scheduled(db, "anon", str(uuid4()))
    assert anon.status_code in (401, 403)

    with_owner = await create_scheduled(
        db, "a", str(uuid4()), scheduled_payload(owner_email="b@example.test")
    )
    assert with_owner.status_code == 422 and with_owner.json()["code"] == "PT422"

    past = await create_scheduled(
        db,
        "a",
        str(uuid4()),
        scheduled_payload(scheduled_for=taipei_date_iso(-1)),
    )
    assert past.status_code == 422 and past.json()["code"] == "PT422"

    recurring = await create_scheduled(
        db,
        "a",
        str(uuid4()),
        scheduled_payload(
            scheduled_for=taipei_date_iso(0),
            kind="recurring",
            recurrence_rule="monthly",
            recurrence_month_day=5,
        ),
    )
    assert recurring.is_success, recurring.text
    assert recurring.json()["scheduledExpense"]["recurrence_rule"] == "monthly"
    assert recurring.json()["scheduledExpense"]["recurrence_month_day"] == 5
