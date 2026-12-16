"""Per-user tokens for the LLM proxy, from an EGI Check-in token exchange (EGI Jira EDCWP3-15).

The LLM proxy accepts a Check-in access token only when it was issued for the proxy's own client.
The user's access token is issued to Matchmaker, so it is exchanged at Check-in (RFC 8693) for one
whose audience is `settings.llm_token_audience`. The proxy then knows who is calling and can apply
budgets and rate limits per person, instead of everyone sharing one API key.

Two things measured against aai-dev shape this module:

- An exchange takes about 75 seconds. It is therefore started in the background as soon as a
  request brings a new access token (`schedule_exchange`), so that `get_llm_token` usually finds
  the result ready.
- The exchanged token expires when the access token it came from expires. Each access token
  therefore needs one exchange, and a refresh of the session means a new one.

Results are shared by all workers through Postgres (`llm_tokens`), so a user needs one exchange per
access token, not one per worker. A lease in the row lets only one worker run the exchange while
the others wait for its result.

The table never holds anything usable on its own. Both the row id and the encryption key are
derived from the user's access token (HKDF-SHA256), and the token is stored encrypted with AES-GCM.
Only a request carrying that access token, which Check-in has just validated, can find and decrypt
its row, so a copy of the table or a backup reveals no token. Each worker also keeps the tokens it
has decrypted in memory, so most requests do not touch the database.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from data_commons_search.config import settings
from data_commons_search.db import engine
from data_commons_search.utils import logger

# A token is only handed out while it stays valid at least this long, so the caller can still use it.
MIN_VALIDITY = timedelta(minutes=2)
# Check-in answered exchanges in about 75 s on aai-dev; give up well after that.
EXCHANGE_TIMEOUT_S = 150.0
# How long a worker may hold the right to exchange for an access token. Longer than the exchange
# timeout, so a lease only runs out on its own when its worker died in the middle of an exchange.
LEASE = timedelta(seconds=180)
# How often a request waiting for another worker's exchange looks for the result, and for how long.
POLL_INTERVAL_S = 1.0
WAIT_LIMIT_S = LEASE.total_seconds() + 30
# How often a worker looks for a token in the background while it has none, and how long it leaves
# an access token alone after a failed background exchange (a misconfiguration fails every time).
RECHECK_INTERVAL_S = 60.0
FAILURE_BACKOFF_S = 600.0

TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105
# Domain separation for the keys derived from an access token. Change the version to invalidate all rows.
_HKDF_INFO = b"data-commons-search llm_tokens v1"
_NONCE_BYTES = 12


class LlmTokenError(Exception):
    """No usable token: the exchange failed, or none can be produced right now."""

    def __init__(self, message: str, *, status_code: int = 502, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True, repr=False)
class LlmToken:
    """A bearer token for the LLM proxy and the moment it expires."""

    token: str
    expires_at: datetime

    def valid_for(self, now: datetime) -> timedelta:
        return self.expires_at - now

    def __repr__(self) -> str:
        # Keeps the token itself out of logs and tracebacks
        return f"LlmToken(expires_at={self.expires_at.isoformat()})"


class LlmTokenOut(BaseModel):
    """Response of `GET /auth/llm-token`."""

    access_token: str
    token_type: str = "Bearer"  # noqa: S105
    expires_at: int  # Unix time in seconds
    expires_in: int  # seconds from now

    @classmethod
    def from_token(cls, token: LlmToken) -> LlmTokenOut:
        return cls(
            access_token=token.token,
            expires_at=int(token.expires_at.timestamp()),
            expires_in=max(0, int(token.valid_for(_now()).total_seconds())),
        )


def enabled() -> bool:
    """Whether the exchange is configured: it needs the LLM proxy's client id and our client's credentials."""
    return bool(settings.llm_token_audience and settings.oidc_client_id and settings.oidc_client_secret)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def jwt_expiry(token: str) -> datetime | None:
    """The `exp` claim of a JWT, read without checking its signature; None when it is not a JWT.

    Only used to learn when a token expires, on tokens that Check-in has just validated or issued.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]), tz=timezone.utc)
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error, OverflowError, OSError):
        return None


# ── Keys derived from the access token ────────────────────────────────────────


@dataclass(frozen=True, repr=False)
class _Keys:
    """Where an access token's exchanged token is stored, and the key it is encrypted with."""

    row_id: str
    cipher_key: bytes

    def __repr__(self) -> str:
        return f"_Keys(row_id={self.row_id[:8]}...)"


def _keys(access_token: str) -> _Keys:
    material = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=_HKDF_INFO).derive(access_token.encode())
    return _Keys(row_id=material[:32].hex(), cipher_key=material[32:])


def _seal(keys: _Keys, token: str) -> bytes:
    """Encrypt a token for its row. The row id is authenticated too, so a sealed token cannot be moved."""
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(keys.cipher_key).encrypt(nonce, token.encode(), keys.row_id.encode())


def _open(keys: _Keys, sealed: bytes) -> str | None:
    """Decrypt a sealed token; None when the key does not match or the data was altered."""
    try:
        plain = AESGCM(keys.cipher_key).decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], keys.row_id.encode())
    except (InvalidTag, ValueError):
        return None
    return plain.decode()


# ── Exchange at Check-in ───────────────────────────────────────────────────────


def _http_client() -> httpx.AsyncClient:
    """HTTP client for the exchange; tests replace it."""
    return httpx.AsyncClient(timeout=EXCHANGE_TIMEOUT_S)


async def exchange_access_token(access_token: str, token_endpoint: str) -> LlmToken:
    """Exchange the user's Check-in access token for one addressed to the LLM proxy (RFC 8693).

    Authenticates as our own OIDC client. Raises `LlmTokenError` when Check-in refuses or does not answer.
    """
    try:
        async with _http_client() as client:
            resp = await client.post(
                token_endpoint,
                auth=(settings.oidc_client_id, settings.oidc_client_secret),
                data={
                    "grant_type": TOKEN_EXCHANGE_GRANT,
                    "subject_token": access_token,
                    "subject_token_type": ACCESS_TOKEN_TYPE,
                    "audience": settings.llm_token_audience,
                },
            )
    except httpx.TimeoutException as exc:
        raise LlmTokenError(
            f"Check-in did not answer the token exchange within {EXCHANGE_TIMEOUT_S:.0f} s", status_code=504
        ) from exc
    except httpx.HTTPError as exc:
        raise LlmTokenError(f"Could not reach Check-in for the token exchange: {type(exc).__name__}") from exc

    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}
    if resp.status_code != 200:
        error = body.get("error") or f"HTTP {resp.status_code}"
        description = body.get("error_description") or ""
        logger.warning(f"Check-in refused the LLM token exchange ({resp.status_code}): {error} {description}".rstrip())
        detail = f"{error} ({description})" if description else str(error)
        raise LlmTokenError(f"Check-in refused the token exchange: {detail}")

    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise LlmTokenError("Check-in answered the token exchange without a token")
    expires_at = jwt_expiry(token)
    if expires_at is None:
        expires_in = body.get("expires_in")
        if not isinstance(expires_in, (int, float)):
            raise LlmTokenError("Check-in answered the token exchange without an expiry")
        expires_at = _now() + timedelta(seconds=expires_in)
    return LlmToken(token=token, expires_at=expires_at)


# ── Shared table ───────────────────────────────────────────────────────────────

# Takes the lease unless another worker holds one that has not run out. Returns a row only on success.
_LEASE_SQL = """
INSERT INTO llm_tokens (row_id, lease_until)
VALUES (:row_id, now() + make_interval(secs => :secs))
ON CONFLICT (row_id) DO UPDATE
SET lease_until = EXCLUDED.lease_until
WHERE llm_tokens.lease_until IS NULL OR llm_tokens.lease_until < now()
RETURNING row_id
"""

_SAVE_SQL = """
INSERT INTO llm_tokens (row_id, sealed_token, expires_at, lease_until)
VALUES (:row_id, :sealed, :expires_at, NULL)
ON CONFLICT (row_id) DO UPDATE
SET sealed_token = EXCLUDED.sealed_token, expires_at = EXCLUDED.expires_at, lease_until = NULL
"""

# Expired tokens are useless, so they are not kept around. Rows with a live lease stay.
_PURGE_SQL = """
DELETE FROM llm_tokens
WHERE (expires_at IS NULL OR expires_at < now()) AND (lease_until IS NULL OR lease_until < now())
"""


@dataclass(frozen=True)
class _Row:
    sealed_token: bytes | None
    expires_at: datetime | None
    leased: bool  # another worker is exchanging for this access token right now


class _Store:
    """The `llm_tokens` table. Synchronous, so called through `run_in_threadpool`."""

    def read(self, row_id: str) -> _Row | None:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT sealed_token, expires_at, lease_until > now() AS leased "
                    "FROM llm_tokens WHERE row_id = :row_id"
                ),
                {"row_id": row_id},
            ).one_or_none()
        if row is None:
            return None
        sealed = bytes(row.sealed_token) if row.sealed_token is not None else None
        return _Row(sealed_token=sealed, expires_at=row.expires_at, leased=bool(row.leased))

    def try_lease(self, row_id: str) -> bool:
        """Take the right to exchange for this access token, unless another worker holds it."""
        with engine.begin() as conn:
            row = conn.execute(text(_LEASE_SQL), {"row_id": row_id, "secs": LEASE.total_seconds()}).one_or_none()
        return row is not None

    def save(self, row_id: str, sealed: bytes, expires_at: datetime) -> None:
        """Store a sealed token and end the lease."""
        with engine.begin() as conn:
            conn.execute(text(_SAVE_SQL), {"row_id": row_id, "sealed": sealed, "expires_at": expires_at})
            conn.execute(text(_PURGE_SQL))

    def release(self, row_id: str) -> None:
        """End the lease without a token, so the next request can try again at once."""
        with engine.begin() as conn:
            conn.execute(text("UPDATE llm_tokens SET lease_until = NULL WHERE row_id = :row_id"), {"row_id": row_id})


_store = _Store()

# Per worker, by row id: the tokens decrypted or exchanged here, so most requests need no database access.
_memo: dict[str, LlmToken] = {}
# Per worker, by row id: the lookup or exchange running, so concurrent requests share it. Also keeps a
# reference to background tasks, which asyncio would otherwise be free to drop.
_inflight: dict[str, asyncio.Task[LlmToken | None]] = {}
# Per worker, by row id: monotonic time before which `schedule_exchange` leaves an access token alone.
_next_check: dict[str, float] = {}


def _remember(row_id: str, token: LlmToken) -> None:
    now = _now()
    for stale in [rid for rid, known in _memo.items() if known.expires_at <= now]:
        del _memo[stale]
    _memo[row_id] = token


async def _read_token(keys: _Keys) -> tuple[LlmToken | None, bool]:
    """The stored token for this access token, decrypted, and whether an exchange is in progress."""
    row = await run_in_threadpool(_store.read, keys.row_id)
    if row is None:
        return None, False
    if row.sealed_token is None or row.expires_at is None:
        return None, row.leased
    plain = _open(keys, row.sealed_token)
    if plain is None:
        logger.warning("Could not decrypt a stored LLM token, exchanging again")
        return None, row.leased
    return LlmToken(token=plain, expires_at=row.expires_at), row.leased


# ── Getting a token ────────────────────────────────────────────────────────────


async def _exchange_and_save(keys: _Keys, access_token: str, token_endpoint: str) -> LlmToken:
    """Run the exchange while holding the lease, then share the result."""
    try:
        token = await exchange_access_token(access_token, token_endpoint)
    except BaseException:
        # Free the lease at once, so the next request can retry instead of waiting for it to run out
        try:
            await run_in_threadpool(_store.release, keys.row_id)
        except Exception as exc:
            logger.warning(f"Could not release the LLM token lease: {type(exc).__name__}: {exc}")
        raise
    _remember(keys.row_id, token)
    try:
        await run_in_threadpool(_store.save, keys.row_id, _seal(keys, token.token), token.expires_at)
    except SQLAlchemyError as exc:
        # The token is good, only sharing it failed: other workers exchange on their own once the lease runs out
        logger.warning(f"Could not store the LLM token: {type(exc).__name__}: {exc}")
    return token


async def _obtain(keys: _Keys, access_token: str, token_endpoint: str, *, wait: bool) -> LlmToken | None:
    """The token for this access token from the shared table, or from an exchange no other worker runs.

    A stored token is always as good as an exchange can make it, since it came from this very access
    token. With `wait`, waits for another worker's exchange; without it (background), leaves that
    worker to it and returns None.
    """
    deadline = time.monotonic() + WAIT_LIMIT_S
    while True:
        stored, leased = await _read_token(keys)
        if stored is not None:
            _remember(keys.row_id, stored)
            return stored
        if not leased and await run_in_threadpool(_store.try_lease, keys.row_id):
            return await _exchange_and_save(keys, access_token, token_endpoint)
        if not wait:
            return None
        if time.monotonic() > deadline:
            raise LlmTokenError("Timed out waiting for the token exchange", status_code=503, retry_after=10)
        await asyncio.sleep(POLL_INTERVAL_S)


async def _obtain_or_exchange_alone(
    keys: _Keys, access_token: str, token_endpoint: str, *, wait: bool
) -> LlmToken | None:
    """`_obtain`, falling back to an unshared exchange when the database is unavailable."""
    try:
        return await _obtain(keys, access_token, token_endpoint, wait=wait)
    except SQLAlchemyError as exc:
        logger.warning(f"LLM token table unavailable: {type(exc).__name__}: {exc}")
        if not wait:
            return None
        token = await exchange_access_token(access_token, token_endpoint)
        _remember(keys.row_id, token)
        return token


def _finished(row_id: str, task: asyncio.Task[LlmToken | None]) -> None:
    if _inflight.get(row_id) is task:
        del _inflight[row_id]
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # Logged here, once, also when nobody awaited the task (background, or the request went away)
        logger.warning(f"LLM token exchange failed: {type(exc).__name__}: {exc}")
        _next_check[row_id] = time.monotonic() + FAILURE_BACKOFF_S


def _start(keys: _Keys, access_token: str, token_endpoint: str, *, wait: bool) -> asyncio.Task[LlmToken | None]:
    task = asyncio.create_task(_obtain_or_exchange_alone(keys, access_token, token_endpoint, wait=wait))
    _inflight[keys.row_id] = task
    task.add_done_callback(lambda done: _finished(keys.row_id, done))
    return task


def _too_late(expiry: datetime | None) -> LlmTokenError | None:
    """The error to raise when this access token expires too soon to give a usable token."""
    if expiry is None:
        return None
    seconds_left = (expiry - _now()).total_seconds()
    if seconds_left >= MIN_VALIDITY.total_seconds():
        return None
    # The session gets a new access token once this one expires; the exchange works again from then on
    return LlmTokenError(
        "The session is about to expire, retry once it has been renewed",
        status_code=503,
        retry_after=max(1, int(seconds_left) + 5),
    )


async def get_llm_token(access_token: str, token_endpoint: str) -> LlmToken:
    """The LLM proxy token for this access token, valid for at least `MIN_VALIDITY`.

    `access_token` must be one Check-in has just validated. The token is usually already in memory or
    in the shared table; otherwise this runs the exchange, or waits for the one in progress, which can
    take over a minute. The work runs in its own task, so a request that goes away does not cancel an
    exchange other requests are waiting for.
    """
    keys = _keys(access_token)

    def usable(token: LlmToken) -> bool:
        return token.valid_for(_now()) >= MIN_VALIDITY

    while True:
        cached = _memo.get(keys.row_id)
        if cached is not None and usable(cached):
            return cached
        running = _inflight.get(keys.row_id)
        if running is None:
            break
        # A background exchange may give a usable token; its failure is this request's failure too
        token = await asyncio.shield(running)
        if token is not None and usable(token):
            return token
        if _inflight.get(keys.row_id) is running:
            break

    # Every token from this access token expires with it, so check before spending an exchange
    too_late = _too_late(jwt_expiry(access_token))
    if too_late is not None:
        raise too_late
    token = await asyncio.shield(_start(keys, access_token, token_endpoint, wait=True))
    if token is None:  # only a background lookup returns None
        raise LlmTokenError("No token for the LLM proxy", status_code=503, retry_after=10)
    if not usable(token):
        raise _too_late(token.expires_at) or LlmTokenError("No usable token for the LLM proxy", status_code=503)
    return token


def schedule_exchange(access_token: str, token_endpoint: str) -> None:
    """Start the exchange for this access token in the background, unless it ran or runs already.

    Called each time a request authenticates, so it returns at once in the usual case: this worker
    already holds the token, an exchange is running, or it looked less than a minute ago. Never raises.
    """
    if not enabled():
        return
    expiry = jwt_expiry(access_token)
    if expiry is None or _too_late(expiry) is not None:
        # Unknown lifetime, or too short for a usable token: left to `get_llm_token`
        return
    keys = _keys(access_token)
    if keys.row_id in _memo or keys.row_id in _inflight:
        return
    now = time.monotonic()
    if _next_check.get(keys.row_id, 0.0) > now:
        return
    for stale in [rid for rid, at in _next_check.items() if at <= now]:
        del _next_check[stale]
    _next_check[keys.row_id] = now + RECHECK_INTERVAL_S
    try:
        _start(keys, access_token, token_endpoint, wait=False)
    except RuntimeError as exc:  # no running event loop
        logger.warning(f"Could not start the LLM token exchange: {exc}")
