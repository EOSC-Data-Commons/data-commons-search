"""Tests for the per-user LLM token exchange (`llm_token.py`) and its `/auth/llm-token` endpoint.

Check-in is replaced by an `httpx.MockTransport` and the shared table by an in-memory store, so these
tests need neither network nor database. `test_postgres_store_*` exercise the real SQL and are
skipped when PostgreSQL is unreachable.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from data_commons_search import auth, llm_token, main
from data_commons_search.config import settings
from data_commons_search.db import LlmToken as LlmTokenRow
from data_commons_search.llm_token import LlmToken, LlmTokenError
from data_commons_search.models import UserInfo

TOKEN_ENDPOINT = "https://aai-dev.example.org/auth/realms/egi/protocol/openid-connect/token"
SUB = "user-1"


def make_jwt(lifetime_s: float, **claims: object) -> str:
    """An unsigned JWT that expires `lifetime_s` seconds from now, unique per call."""

    def encode(part: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=")

    now = int(time.time())
    payload = {"iat": now, "exp": now + int(lifetime_s), "jti": uuid.uuid4().hex, "sub": SUB, **claims}
    return f"{encode({'alg': 'RS256'})}.{encode(payload)}.c2lnbmF0dXJl"


def row_of(access_token: str) -> str:
    return llm_token._keys(access_token).row_id


class FakeStore:
    """In-memory stand-in for `llm_token._Store`, with the same lease rules."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.reads = 0

    def read(self, row_id: str) -> llm_token._Row | None:
        self.reads += 1
        row = self.rows.get(row_id)
        if row is None:
            return None
        lease = row.get("lease_until")
        return llm_token._Row(
            sealed_token=row.get("sealed_token"),
            expires_at=row.get("expires_at"),
            leased=lease is not None and lease > datetime.now(timezone.utc),
        )

    def try_lease(self, row_id: str) -> bool:
        row = self.rows.setdefault(row_id, {})
        lease = row.get("lease_until")
        if lease is not None and lease > datetime.now(timezone.utc):
            return False
        row["lease_until"] = datetime.now(timezone.utc) + llm_token.LEASE
        return True

    def save(self, row_id: str, sealed: bytes, expires_at: datetime) -> None:
        self.rows[row_id] = {"sealed_token": sealed, "expires_at": expires_at, "lease_until": None}

    def release(self, row_id: str) -> None:
        self.rows.setdefault(row_id, {})["lease_until"] = None

    # Test helpers, acting as another worker that has the user's access token

    def put(self, access_token: str, token: LlmToken) -> None:
        keys = llm_token._keys(access_token)
        self.save(keys.row_id, llm_token._seal(keys, token.token), token.expires_at)

    def token_for(self, access_token: str) -> str | None:
        keys = llm_token._keys(access_token)
        sealed = self.rows.get(keys.row_id, {}).get("sealed_token")
        return llm_token._open(keys, sealed) if sealed is not None else None


class CheckIn:
    """Mock Check-in token endpoint that records the exchanges it receives."""

    def __init__(self, *, lifetime_s: float = 3600, status: int = 200, body: dict | None = None) -> None:
        self.lifetime_s = lifetime_s
        self.status = status
        self.body = body
        self.requests: list[httpx.Request] = []
        self.delay_s = 0.0
        self.error: Exception | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        if self.status != 200:
            return httpx.Response(self.status, json=self.body or {})
        body = self.body or {"access_token": make_jwt(self.lifetime_s, aud="fedllmopenwebui"), "token_type": "Bearer"}
        return httpx.Response(200, json=body)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr(llm_token, "_store", fake)
    return fake


@pytest.fixture
def checkin(monkeypatch: pytest.MonkeyPatch) -> CheckIn:
    mock = CheckIn()
    monkeypatch.setattr(
        llm_token, "_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(mock.handle))
    )
    return mock


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch):
    """Exchange enabled, per-worker state empty, short waits."""
    monkeypatch.setattr(settings, "llm_token_audience", "fedllmopenwebui")
    monkeypatch.setattr(settings, "oidc_client_id", "eoscdcmatchmaker")
    monkeypatch.setattr(settings, "oidc_client_secret", "test-client-secret")
    monkeypatch.setattr(llm_token, "POLL_INTERVAL_S", 0.02)
    llm_token._memo.clear()
    llm_token._inflight.clear()
    llm_token._next_check.clear()
    yield
    llm_token._memo.clear()
    llm_token._inflight.clear()
    llm_token._next_check.clear()


async def settle() -> None:
    """Let background tasks and their done callbacks run."""
    for task in list(llm_token._inflight.values()):
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)


# ── jwt_expiry ─────────────────────────────────────────────────────────────────


def test_jwt_expiry_reads_exp() -> None:
    expiry = llm_token.jwt_expiry(make_jwt(600))
    assert expiry is not None
    assert abs((expiry - datetime.now(timezone.utc)).total_seconds() - 600) < 5


@pytest.mark.parametrize("token", ["opaque-token", "a.b.c", "a..c", make_jwt(60).replace(".", "", 1), ""])
def test_jwt_expiry_none_for_non_jwt(token: str) -> None:
    assert llm_token.jwt_expiry(token) is None


# ── Keys and encryption ────────────────────────────────────────────────────────


def test_keys_are_stable_per_access_token_and_differ_between_them() -> None:
    subject = make_jwt(3000)
    assert llm_token._keys(subject).row_id == llm_token._keys(subject).row_id
    assert llm_token._keys(subject).row_id != llm_token._keys(make_jwt(3000)).row_id
    assert len(llm_token._keys(subject).row_id) == 64
    assert subject not in repr(llm_token._keys(subject))


def test_seal_and_open_roundtrip() -> None:
    keys = llm_token._keys(make_jwt(3000))
    sealed = llm_token._seal(keys, "secret-llm-token")
    assert b"secret-llm-token" not in sealed
    assert llm_token._open(keys, sealed) == "secret-llm-token"
    assert llm_token._seal(keys, "secret-llm-token") != sealed  # fresh nonce each time


def test_another_access_token_cannot_open_a_sealed_token() -> None:
    sealed = llm_token._seal(llm_token._keys(make_jwt(3000)), "secret-llm-token")
    assert llm_token._open(llm_token._keys(make_jwt(3000)), sealed) is None


def test_a_sealed_token_cannot_be_moved_to_another_row() -> None:
    keys = llm_token._keys(make_jwt(3000))
    sealed = llm_token._seal(keys, "secret-llm-token")
    moved = llm_token._Keys(row_id=row_of(make_jwt(3000)), cipher_key=keys.cipher_key)
    assert llm_token._open(moved, sealed) is None


@pytest.mark.parametrize("damage", [lambda b: b[:-1] + bytes([b[-1] ^ 1]), lambda b: b[:5], lambda _b: b""])
def test_altered_data_does_not_open(damage) -> None:
    keys = llm_token._keys(make_jwt(3000))
    assert llm_token._open(keys, damage(llm_token._seal(keys, "secret-llm-token"))) is None


# ── exchange_access_token ──────────────────────────────────────────────────────


async def test_exchange_sends_rfc8693_request(checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    token = await llm_token.exchange_access_token(subject, TOKEN_ENDPOINT)

    request = checkin.requests[0]
    assert request.method == "POST"
    assert str(request.url) == TOKEN_ENDPOINT
    basic = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
    assert basic == "eoscdcmatchmaker:test-client-secret"
    form = dict(httpx.QueryParams(request.content.decode()))
    assert form == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": subject,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "audience": "fedllmopenwebui",
    }
    assert abs(token.valid_for(datetime.now(timezone.utc)).total_seconds() - 3600) < 5
    assert token.token not in repr(token)


async def test_exchange_refused_names_check_in_error(checkin: CheckIn) -> None:
    checkin.status = 400
    checkin.body = {"error": "invalid_client", "error_description": "Audience not found"}
    with pytest.raises(LlmTokenError) as caught:
        await llm_token.exchange_access_token(make_jwt(3000), TOKEN_ENDPOINT)
    assert caught.value.status_code == 502
    assert "invalid_client" in str(caught.value)
    assert "Audience not found" in str(caught.value)


async def test_exchange_timeout_is_504(checkin: CheckIn) -> None:
    checkin.error = httpx.ReadTimeout("slow")
    with pytest.raises(LlmTokenError) as caught:
        await llm_token.exchange_access_token(make_jwt(3000), TOKEN_ENDPOINT)
    assert caught.value.status_code == 504


async def test_exchange_opaque_token_uses_expires_in(checkin: CheckIn) -> None:
    checkin.body = {"access_token": "opaque", "expires_in": 900}
    token = await llm_token.exchange_access_token(make_jwt(3000), TOKEN_ENDPOINT)
    assert token.token == "opaque"
    assert abs(token.valid_for(datetime.now(timezone.utc)).total_seconds() - 900) < 5


# ── get_llm_token ──────────────────────────────────────────────────────────────


async def test_get_returns_stored_token_without_exchanging(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    store.put(subject, LlmToken("stored-token", datetime.now(timezone.utc) + timedelta(minutes=30)))
    token = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    assert token.token == "stored-token"
    assert checkin.requests == []


async def test_get_exchanges_once_then_serves_from_memory(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    first = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    await settle()
    assert len(checkin.requests) == 1
    assert store.token_for(subject) == first.token
    assert store.rows[row_of(subject)]["lease_until"] is None

    reads = store.reads
    second = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    assert second == first
    assert store.reads == reads  # answered from memory


async def test_the_table_holds_no_token_or_access_token(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    token = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    await settle()
    dumped = repr(store.rows).encode() + b"".join(r["sealed_token"] for r in store.rows.values())
    assert token.token.encode() not in dumped
    assert subject.encode() not in dumped
    assert SUB.encode() not in dumped


async def test_another_access_token_of_the_same_user_does_not_get_the_stored_token(
    store: FakeStore, checkin: CheckIn
) -> None:
    first = await llm_token.get_llm_token(make_jwt(3000), TOKEN_ENDPOINT)
    second = await llm_token.get_llm_token(make_jwt(3000), TOKEN_ENDPOINT)
    assert first.token != second.token
    assert len(checkin.requests) == 2


async def test_an_unreadable_stored_token_is_exchanged_again(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    store.save(row_of(subject), b"x" * 40, datetime.now(timezone.utc) + timedelta(minutes=30))
    token = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    await settle()
    assert len(checkin.requests) == 1
    assert store.token_for(subject) == token.token


async def test_concurrent_requests_share_one_exchange(store: FakeStore, checkin: CheckIn) -> None:
    checkin.delay_s = 0.1
    subject = make_jwt(3000)
    tokens = await asyncio.gather(*(llm_token.get_llm_token(subject, TOKEN_ENDPOINT) for _ in range(5)))
    assert len({t.token for t in tokens}) == 1
    assert len(checkin.requests) == 1


async def test_waits_for_the_worker_holding_the_lease(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    assert store.try_lease(row_of(subject))  # another worker is exchanging
    theirs = LlmToken("other-worker-token", datetime.now(timezone.utc) + timedelta(minutes=50))

    async def other_worker_finishes() -> None:
        await asyncio.sleep(0.1)
        store.put(subject, theirs)

    finisher = asyncio.create_task(other_worker_finishes())
    token = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    await finisher
    assert token.token == "other-worker-token"
    assert checkin.requests == []


async def test_failed_exchange_releases_the_lease(store: FakeStore, checkin: CheckIn) -> None:
    checkin.status = 403
    checkin.body = {"error": "access_denied", "error_description": "Client not allowed to exchange"}
    subject = make_jwt(3000)
    with pytest.raises(LlmTokenError):
        await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    await settle()
    assert store.rows[row_of(subject)]["lease_until"] is None


async def test_session_about_to_expire_is_503_with_retry_after(store: FakeStore, checkin: CheckIn) -> None:
    with pytest.raises(LlmTokenError) as caught:
        await llm_token.get_llm_token(make_jwt(60), TOKEN_ENDPOINT)
    assert caught.value.status_code == 503
    assert caught.value.retry_after is not None
    assert 55 <= caught.value.retry_after <= 70
    assert checkin.requests == []


async def test_database_down_falls_back_to_an_unshared_exchange(
    monkeypatch: pytest.MonkeyPatch, store: FakeStore, checkin: CheckIn
) -> None:
    def down(*_args: object) -> None:
        raise SQLAlchemyError("database down")

    monkeypatch.setattr(store, "read", down)
    token = await llm_token.get_llm_token(make_jwt(3000), TOKEN_ENDPOINT)
    assert token.token
    assert len(checkin.requests) == 1


# ── schedule_exchange ──────────────────────────────────────────────────────────


async def test_schedule_exchanges_in_the_background_once(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    llm_token.schedule_exchange(subject, TOKEN_ENDPOINT)
    assert row_of(subject) in llm_token._inflight
    await settle()
    assert len(checkin.requests) == 1
    assert store.token_for(subject)

    reads = store.reads
    llm_token.schedule_exchange(subject, TOKEN_ENDPOINT)  # same access token: nothing to gain
    assert row_of(subject) not in llm_token._inflight
    assert store.reads == reads
    # A request now finds the token in memory, without waiting
    token = await llm_token.get_llm_token(subject, TOKEN_ENDPOINT)
    assert token.token == store.token_for(subject)


async def test_schedule_after_refresh_exchanges_again(store: FakeStore, checkin: CheckIn) -> None:
    checkin.lifetime_s = 600  # token from the session's first access token
    llm_token.schedule_exchange(make_jwt(600), TOKEN_ENDPOINT)
    await settle()

    checkin.lifetime_s = 3600  # the refreshed access token lives longer
    llm_token.schedule_exchange(make_jwt(3600), TOKEN_ENDPOINT)
    await settle()
    assert len(checkin.requests) == 2


async def test_schedule_uses_a_token_another_worker_stored(store: FakeStore, checkin: CheckIn) -> None:
    subject = make_jwt(3000)
    store.put(subject, LlmToken("from-another-worker", datetime.now(timezone.utc) + timedelta(seconds=3000)))
    llm_token.schedule_exchange(subject, TOKEN_ENDPOINT)
    await settle()
    assert checkin.requests == []
    assert llm_token._memo[row_of(subject)].token == "from-another-worker"


async def test_schedule_does_nothing_when_disabled(
    monkeypatch: pytest.MonkeyPatch, store: FakeStore, checkin: CheckIn
) -> None:
    monkeypatch.setattr(settings, "llm_token_audience", "")
    llm_token.schedule_exchange(make_jwt(3000), TOKEN_ENDPOINT)
    assert llm_token._inflight == {}
    assert store.reads == 0


async def test_schedule_backs_off_after_a_failure(store: FakeStore, checkin: CheckIn) -> None:
    checkin.status = 400
    checkin.body = {"error": "invalid_client"}
    subject = make_jwt(3000)
    llm_token.schedule_exchange(subject, TOKEN_ENDPOINT)
    await settle()
    assert len(checkin.requests) == 1
    assert llm_token._next_check[row_of(subject)] > time.monotonic() + llm_token.RECHECK_INTERVAL_S

    llm_token.schedule_exchange(subject, TOKEN_ENDPOINT)
    assert row_of(subject) not in llm_token._inflight


# ── Hook in get_current_user ──────────────────────────────────────────────────


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, UserInfo, str]:
    """A request with a valid access token cookie, with Check-in's userinfo replaced."""
    subject = make_jwt(3000)
    user = UserInfo(sub=SUB, email="user@example.org")

    async def fake_userinfo(_token: str) -> tuple[UserInfo, int]:
        return user, 200

    async def fake_oidc_config() -> dict:
        return {"token_endpoint": TOKEN_ENDPOINT}

    monkeypatch.setattr(auth, "_fetch_userinfo", fake_userinfo)
    monkeypatch.setattr(auth, "get_oidc_config", fake_oidc_config)
    request = SimpleNamespace(cookies={"access_token": subject}, state=SimpleNamespace())
    return request, user, subject


async def test_authenticated_request_schedules_the_exchange(monkeypatch: pytest.MonkeyPatch, signed_in) -> None:
    request, user, subject = signed_in
    calls: list[tuple] = []
    monkeypatch.setattr(llm_token, "schedule_exchange", lambda *args: calls.append(args))
    assert await auth.get_current_user(request, Response()) is user
    assert calls == [(subject, TOKEN_ENDPOINT)]


async def test_scheduling_failure_does_not_log_the_user_out(monkeypatch: pytest.MonkeyPatch, signed_in) -> None:
    request, user, _ = signed_in

    def broken(*_args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(llm_token, "schedule_exchange", broken)
    assert await auth.get_current_user(request, Response()) is user


# ── /auth/llm-token endpoint ───────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    """A test client and an access token that Check-in's (mocked) userinfo accepts."""
    subject = make_jwt(3000)

    async def fake_userinfo(token: str) -> tuple[UserInfo | None, int]:
        if token == subject:
            return UserInfo(sub=SUB, email="user@example.org"), 200
        return None, 401

    async def fake_oidc_config() -> dict:
        return {"token_endpoint": TOKEN_ENDPOINT}

    monkeypatch.setattr(auth, "_fetch_userinfo", fake_userinfo)
    monkeypatch.setattr(auth, "get_oidc_config", fake_oidc_config)
    monkeypatch.setattr(main, "get_oidc_config", fake_oidc_config)
    return TestClient(main.app), subject


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_endpoint_returns_token(client, store: FakeStore, checkin: CheckIn) -> None:
    http, subject = client
    resp = http.get("/auth/llm-token", headers=bearer(subject))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["token_type"] == "Bearer"
    assert body["access_token"] == store.token_for(subject)
    assert 3500 <= body["expires_in"] <= 3600
    assert body["expires_at"] > time.time()


def test_endpoint_refuses_the_browser_cookie(client, store: FakeStore, checkin: CheckIn) -> None:
    """What a browser sends through Matchmaker's proxy: a valid session cookie, but no bearer header."""
    http, subject = client
    http.cookies.set("access_token", subject)
    resp = http.get("/auth/llm-token")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert checkin.requests == []
    assert store.rows == {}


@pytest.mark.parametrize(
    "authorization", ["Basic dXNlcjpwYXNz", "Bearer", "Bearer ", "Bearer not-a-valid-token", "not-a-valid-token"]
)
def test_endpoint_refuses_other_authorization(client, store: FakeStore, checkin: CheckIn, authorization: str) -> None:
    http, _ = client
    assert http.get("/auth/llm-token", headers={"Authorization": authorization}).status_code == 401
    assert checkin.requests == []


def test_endpoint_accepts_lowercase_scheme(client, store: FakeStore, checkin: CheckIn) -> None:
    http, subject = client
    assert http.get("/auth/llm-token", headers={"Authorization": f"bearer {subject}"}).status_code == 200


def test_endpoint_503_when_check_in_is_unreachable(client, monkeypatch: pytest.MonkeyPatch) -> None:
    http, subject = client

    async def unreachable(_token: str) -> tuple[UserInfo | None, int]:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(auth, "_fetch_userinfo", unreachable)
    assert http.get("/auth/llm-token", headers=bearer(subject)).status_code == 503


def test_endpoint_404_when_not_configured(client, monkeypatch: pytest.MonkeyPatch) -> None:
    http, subject = client
    monkeypatch.setattr(settings, "llm_token_audience", "")
    assert http.get("/auth/llm-token", headers=bearer(subject)).status_code == 404


def test_endpoint_reports_check_in_refusal(client, store: FakeStore, checkin: CheckIn) -> None:
    http, subject = client
    checkin.status = 400
    checkin.body = {"error": "invalid_client", "error_description": "Audience not found"}
    resp = http.get("/auth/llm-token", headers=bearer(subject))
    assert resp.status_code == 502
    assert "Audience not found" in resp.json()["detail"]


# ── Real SQL against PostgreSQL ────────────────────────────────────────────────


def postgres_available() -> bool:
    try:
        with llm_token.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture
def pg_store():
    if not postgres_available():
        pytest.skip("PostgreSQL unreachable")
    LlmTokenRow.__table__.create(llm_token.engine, checkfirst=True)
    subjects = [make_jwt(3000) for _ in range(2)]
    yield llm_token._Store(), subjects
    with llm_token.engine.begin() as conn:
        conn.execute(text("DELETE FROM llm_tokens WHERE row_id = ANY(:ids)"), {"ids": [row_of(s) for s in subjects]})


def test_postgres_store_lease_save_release(pg_store) -> None:
    pg, (subject, _) = pg_store
    keys = llm_token._keys(subject)
    assert pg.read(keys.row_id) is None
    assert pg.try_lease(keys.row_id) is True
    assert pg.try_lease(keys.row_id) is False  # a second worker does not get it
    assert pg.read(keys.row_id) == llm_token._Row(sealed_token=None, expires_at=None, leased=True)

    expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
    pg.save(keys.row_id, llm_token._seal(keys, "pg-token"), expires_at)
    row = pg.read(keys.row_id)
    assert row is not None
    assert row.leased is False
    assert row.sealed_token is not None
    assert llm_token._open(keys, row.sealed_token) == "pg-token"
    assert row.expires_at is not None
    assert abs((row.expires_at - expires_at).total_seconds()) < 1

    with llm_token.engine.connect() as conn:
        raw = conn.execute(text("SELECT * FROM llm_tokens WHERE row_id = :id"), {"id": keys.row_id}).one()
    assert b"pg-token" not in bytes(raw.sealed_token)
    assert subject not in repr(raw)

    assert pg.try_lease(keys.row_id) is True
    pg.release(keys.row_id)
    row = pg.read(keys.row_id)
    assert row is not None
    assert row.leased is False


def test_postgres_store_purges_expired_tokens(pg_store) -> None:
    pg, (subject, other) = pg_store
    keys, other_keys = llm_token._keys(subject), llm_token._keys(other)
    pg.save(
        other_keys.row_id, llm_token._seal(other_keys, "expired"), datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    pg.save(keys.row_id, llm_token._seal(keys, "fresh"), datetime.now(timezone.utc) + timedelta(minutes=30))
    assert pg.read(other_keys.row_id) is None
    assert pg.read(keys.row_id) is not None
