"""Authentication endpoints and utilities for OIDC integration."""

import base64
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, Response
from fastapi.exceptions import HTTPException
from fastapi.requests import Request
from fastapi.responses import RedirectResponse
from fastapi.security import OpenIdConnect
from mcp.server.auth.provider import AccessToken, TokenVerifier

from data_commons_search import llm_token
from data_commons_search.config import settings
from data_commons_search.db import ensure_user_exists
from data_commons_search.models import UserInfo
from data_commons_search.utils import logger

# OIDC Configuration cache
_oidc_config_cache: dict[str, dict[str, Any]] = {}

router = APIRouter(tags=["Authentication"])

# OpenID Connect scheme for OpenAPI docs
oidc_scheme = OpenIdConnect(
    openIdConnectUrl=settings.oidc_config_url,
    auto_error=False,
)

DEFAULT_EXPIRY = 3600  # 1 hour
DEFAULT_REFRESH_EXPIRY = 2592000  # 30 * 24 * 3600 = 30 days


async def get_oidc_config() -> dict[str, Any]:
    """Fetch and cache the OIDC discovery document from the provider.

    Raises a clear 503 (instead of a bare 500) when the identity provider is unreachable or slow,
    so an IdP outage does not surface as an opaque Internal Server Error.
    """
    if "config" not in _oidc_config_cache:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(settings.oidc_config_url)
                resp.raise_for_status()
                _oidc_config_cache["config"] = resp.json()
        except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.HTTPError) as exc:
            logger.error(f"OIDC provider unreachable at {settings.oidc_config_url}: {type(exc).__name__}: {exc}")
            raise HTTPException(
                status_code=503,
                detail="Identity provider is currently unreachable. Please try again later.",
            ) from exc
    return _oidc_config_cache["config"]


def _set_auth_cookies(
    response: Response,
    access_token: str,
    expires_in: int = DEFAULT_EXPIRY,
    refresh_token: str | None = None,
    refresh_expires_in: int = DEFAULT_REFRESH_EXPIRY,
) -> None:
    """Set auth cookies for access and optionally refresh tokens."""
    response.set_cookie(
        key="access_token",
        value=access_token,
        max_age=expires_in,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        # domain=".eosc-data-commons.eu",
    )
    if refresh_token:
        # Prefer explicit refresh token expiry from token response when available.
        response.set_cookie(
            key="refresh_token",
            value=refresh_token,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=refresh_expires_in,
        )


async def _fetch_userinfo(access_token: str) -> tuple[UserInfo | None, int | None]:
    """Fetch userinfo for the given access token.

    Returns:
        Tuple of (userinfo, status_code). userinfo is None when request fails.
    """
    oidc_config = await get_oidc_config()
    userinfo_endpoint = oidc_config["userinfo_endpoint"]
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            userinfo_endpoint,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code == 200:
            return UserInfo(**resp.json()), resp.status_code
        return None, resp.status_code


def oidc_issuer_url() -> str:
    """Best-effort OIDC issuer URL derived from the configured discovery URL.

    Used to advertise the authorization server in the MCP Protected Resource Metadata.
    """
    return settings.oidc_config_url.split("/.well-known/")[0]


class EgiAccessToken(AccessToken):
    """Validated bearer token enriched with the resolved OIDC user identity.

    The SDK never renders these extra fields back to clients, so it is safe to carry the full
    `UserInfo` alongside the standard `AccessToken` fields. Tools recover it via `get_access_token()`
    """

    userinfo: UserInfo | None = None


class EgiTokenVerifier(TokenVerifier):
    """Verify EGI Check-in bearer tokens via the OIDC userinfo endpoint (RFC 9728 resource server).

    This is the standard MCP server-side `TokenVerifier` hook. Validating against userinfo
    works for both opaque and JWT access tokens. Successful validations are cached briefly so a
    burst of MCP calls from one client does not hammer the identity provider. Any failure
    (invalid/expired token, IdP unreachable) resolves to `None` -> the request is treated as
    anonymous, keeping the public MCP tools available.
    """

    def __init__(self, ttl: int = 300) -> None:
        self._ttl = ttl
        self._cache: dict[str, tuple[float, EgiAccessToken]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        now = time.monotonic()
        cached = self._cache.get(token)
        if cached and cached[0] > now:
            return cached[1]
        try:
            user, status = await _fetch_userinfo(token)
        except Exception as exc:  # IdP unreachable / network error -> treat as anonymous
            logger.warning(f"MCP token verification failed: {type(exc).__name__}: {exc}")
            return None
        if user is None:
            logger.debug(f"MCP token rejected by userinfo endpoint (status {status})")
            return None
        access = EgiAccessToken(
            token=token,
            client_id=user.sub,
            scopes=[],
            expires_at=None,
            userinfo=user,
        )
        # Drop expired entries opportunistically to keep the cache bounded.
        self._cache = {t: v for t, v in self._cache.items() if v[0] > now}
        self._cache[token] = (now + self._ttl, access)
        return access


async def _refresh_access_token(refresh_token: str) -> dict[str, Any] | None:
    """Exchange refresh token for a new access token."""
    if not settings.oidc_client_id:
        return None

    oidc_config = await get_oidc_config()
    token_endpoint = oidc_config["token_endpoint"]
    data: dict[str, str] = {
        "grant_type": "refresh_token",
        "client_id": settings.oidc_client_id,
        "refresh_token": refresh_token,
    }
    if settings.oidc_client_secret:
        data["client_secret"] = settings.oidc_client_secret

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            token_endpoint,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code != 200:
            logger.warning(f"Refresh token exchange failed: {resp.status_code} - {resp.text}")
            return None
        return resp.json()


async def _schedule_llm_token(access_token: str) -> None:
    """Start the LLM token exchange for a validated access token in the background, see `llm_token.py`.

    Runs on every authenticated request, so a new access token (after login or a refresh) starts
    the slow exchange right away. Never raises: a failure here must not log the user out.
    """
    if not llm_token.enabled():
        return
    try:
        oidc_config = await get_oidc_config()
        llm_token.schedule_exchange(access_token, oidc_config["token_endpoint"])
    except Exception as exc:
        logger.warning(f"Could not schedule the LLM token exchange: {type(exc).__name__}: {exc}")


async def get_current_user(request: Request, response: Response) -> UserInfo | None:
    """Extract current user from access token cookie.

    Returns user info dict if authenticated, None otherwise.
    """
    # # TODO: support Bearer token in Authorization header?
    # auth_header = request.headers.get("authorization")
    # if auth_header and auth_header.startswith("Bearer "):
    #     try:
    #         user, _ = await _fetch_userinfo(auth_header.split(" ", 1)[1].strip())
    #         return user
    #     except Exception:
    #         # If a header token is present but invalid, do not fall back to cookie refresh.
    #         return None

    # Fall back to cookie-based tokens (used by the browser/OIDC flow)
    access_token = request.cookies.get("access_token")
    refresh_token = request.cookies.get("refresh_token")
    if not access_token and not refresh_token:
        return None
    try:
        if access_token:
            user, status_code = await _fetch_userinfo(access_token)
            if user is not None:
                request.state.access_token = access_token
                await _schedule_llm_token(access_token)
                return user
            # Token may be expired/invalid, try refresh flow below.
            if status_code not in (401, 403):
                return None
        if not refresh_token:
            return None

        refreshed_tokens = await _refresh_access_token(refresh_token)
        if not refreshed_tokens:
            response.delete_cookie(key="access_token")
            response.delete_cookie(key="refresh_token")
            return None

        new_access_token = refreshed_tokens.get("access_token")
        if not new_access_token:
            logger.warning("Refresh response missing access_token")
            response.delete_cookie(key="access_token")
            response.delete_cookie(key="refresh_token")
            return None

        new_refresh_token = refreshed_tokens.get("refresh_token")
        expires_in = refreshed_tokens.get("expires_in", DEFAULT_EXPIRY)
        refresh_expires_in = refreshed_tokens.get("refresh_expires_in", DEFAULT_REFRESH_EXPIRY)
        _set_auth_cookies(response, new_access_token, expires_in, new_refresh_token, refresh_expires_in)
        # Store new tokens in request state for endpoints that need to apply them to streaming responses
        request.state.pending_auth_tokens = {
            "access_token": new_access_token,
            "refresh_token": new_refresh_token,
            "expires_in": expires_in,
            "refresh_expires_in": refresh_expires_in,
        }
        request.state.access_token = new_access_token
        user, _ = await _fetch_userinfo(new_access_token)
        if user is not None:
            await _schedule_llm_token(new_access_token)
        return user
    except Exception as e:
        logger.warning(f"Failed to get user info: {e}")
        return None


def apply_pending_auth_cookies(request: Request, response: Response) -> None:
    """Apply refreshed auth cookies from request state to a custom response.

    This is needed for endpoints returning custom Response objects (e.g. StreamingResponse),
    where cookies set on injected `Response` in dependencies are not propagated automatically.
    """
    # TODO: we could make this a middleware so we don't have to call it manually
    pending_tokens = getattr(request.state, "pending_auth_tokens", None)
    if not pending_tokens:
        return
    _set_auth_cookies(
        response,
        pending_tokens["access_token"],
        pending_tokens["expires_in"],
        pending_tokens.get("refresh_token"),
        pending_tokens.get("refresh_expires_in"),
    )


async def require_auth(
    request: Request,
    response: Response,
    token: str | None = Depends(oidc_scheme),
) -> UserInfo:
    """Dependency that requires authentication.

    Raises HTTPException if not authenticated.
    This will show a padlock icon in Swagger UI for protected endpoints.
    """
    user = await get_current_user(request, response)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_bearer(request: Request) -> UserInfo:
    """Dependency for server-to-server routes: an access token in an `Authorization: Bearer` header.

    Cookies are ignored on purpose. Browsers reach this API through Matchmaker's proxies carrying the
    httpOnly `access_token` cookie, which no script in the page can read, so they cannot build this
    header. A route using this dependency therefore only answers callers that hold the access token
    themselves, such as the Matchmaker server, and an injected script cannot use it. Sets
    `request.state.access_token`. Does not refresh: the caller sends a current access token.
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=401, detail="Bearer access token required", headers={"WWW-Authenticate": "Bearer"}
        )
    try:
        user, _ = await _fetch_userinfo(token)
    except httpx.HTTPError as exc:
        logger.warning(f"Could not validate a bearer token: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=503, detail="Could not validate the access token") from exc
    if user is None:
        raise HTTPException(
            status_code=401, detail="Invalid or expired access token", headers={"WWW-Authenticate": "Bearer"}
        )
    request.state.access_token = token
    return user


async def optional_auth(
    request: Request,
    response: Response,
    token: str | None = Depends(oidc_scheme),
) -> UserInfo | None:
    """Dependency that optionally extracts user info.

    Returns user info if authenticated, None otherwise.
    This will show a padlock icon in Swagger UI for endpoints with optional auth.
    """
    return await get_current_user(request, response)


def generate_pkce_pair() -> tuple[str, str]:
    """Generate PKCE code_verifier and code_challenge.

    Returns:
        Tuple of (code_verifier, code_challenge)
    """
    # Generate code_verifier: 43-128 characters using unreserved characters
    # Using 32 bytes gives us 43 characters when base64url encoded
    code_verifier = secrets.token_urlsafe(32)
    # Generate code_challenge: BASE64URL(SHA256(code_verifier))
    code_challenge_digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(code_challenge_digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def _callback_url(request: Request) -> str:
    """Build the OIDC `redirect_uri`."""
    base = settings.api_public_url or str(request.base_url)
    return base.rstrip("/") + "/auth/callback"


def _is_safe_redirect(request: Request, redirect: str) -> bool:
    """Check whether a post-login redirect target is allowed.

    Relative paths (same-origin) are always allowed. Absolute URLs must use
    https (or match our own origin) and target an allowlisted host.
    """
    parsed = urlparse(redirect)
    # Relative path (e.g. "/dashboard"): same-origin, always safe
    if not parsed.scheme and not parsed.netloc:
        return redirect.startswith("/") and not redirect.startswith("//")
    # Same origin as the current request is always allowed
    base = urlparse(str(request.base_url))
    if (parsed.scheme, parsed.hostname) == (base.scheme, base.hostname):
        return True
    # External targets must be https and on an allowlisted host
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    for entry in settings.allowed_redirect_hosts:
        allowed = entry.lower()
        if allowed.startswith("."):
            if host == allowed[1:] or host.endswith(allowed):
                return True
        elif host == allowed:
            return True
    return False


@router.get("/auth/login")
async def auth_login(request: Request, redirect: str | None = None) -> RedirectResponse:
    """Redirect to OpenID Connect provider for authentication.

    Optional `redirect` query param sets where the user is sent after a successful
    login (defaults to "/"). External targets must pass the allowlist check.
    """
    if not settings.oidc_client_id:
        raise HTTPException(status_code=500, detail="OpenID Connect not configured")

    oidc_config = await get_oidc_config()
    auth_endpoint = oidc_config["authorization_endpoint"]
    # Generate state for CSRF protection
    state = secrets.token_urlsafe(32)
    # Generate PKCE code_verifier and code_challenge
    code_verifier, code_challenge = generate_pkce_pair()

    params = {
        "client_id": settings.oidc_client_id,
        "response_type": "code",
        "scope": "openid email profile voperson_id entitlements offline_access",
        "redirect_uri": _callback_url(request),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{auth_endpoint}?{urlencode(params)}"

    response = RedirectResponse(url=auth_url)
    # Store state in cookie for CSRF validation
    response.set_cookie(
        key="oauth_state",
        value=state,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        # samesite="none",
        max_age=600,  # 10min
    )
    # Store code_verifier in cookie for PKCE validation
    response.set_cookie(
        key="pkce_verifier",
        value=code_verifier,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        # samesite="none",
        max_age=600,
    )
    # Store the validated post-login redirect target (used by /auth/callback)
    if redirect and _is_safe_redirect(request, redirect):
        response.set_cookie(
            key="post_login_redirect",
            value=redirect,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=600,
        )
    elif redirect:
        logger.warning(f"Rejected disallowed post-login redirect target: {redirect}")
    return response


@router.get("/auth/callback")
async def auth_callback(request: Request, state: str, code: str | None = None) -> RedirectResponse:
    """Handle OpenID Connect callback and exchange code for tokens."""
    # Validate state for CSRF protection
    stored_state = request.cookies.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid state parameter")

    # Retrieve PKCE code_verifier
    code_verifier = request.cookies.get("pkce_verifier")
    if not code_verifier:
        raise HTTPException(status_code=400, detail="Missing PKCE code verifier")

    oidc_config = await get_oidc_config()
    token_endpoint = oidc_config["token_endpoint"]

    # Exchange code for tokens with PKCE code_verifier
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            token_endpoint,
            data={
                "grant_type": "authorization_code",
                "client_id": settings.oidc_client_id,
                "client_secret": settings.oidc_client_secret,
                "code": code,
                "redirect_uri": _callback_url(request),
                "code_verifier": code_verifier,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code != 200:
            logger.error(f"Token exchange failed: {resp.text}")
            raise HTTPException(status_code=400, detail="Token exchange failed")
        tokens = resp.json()

    # Redirect to the requested post-login target (re-validated) or home page
    redirect_target = request.cookies.get("post_login_redirect")
    if not redirect_target or not _is_safe_redirect(request, redirect_target):
        redirect_target = "/"
    response = RedirectResponse(url=redirect_target)
    _set_auth_cookies(
        response,
        tokens.get("access_token"),
        tokens.get("expires_in", DEFAULT_EXPIRY),
        tokens.get("refresh_token"),
        tokens.get("refresh_expires_in", DEFAULT_REFRESH_EXPIRY),
    )

    # Clear the state and PKCE cookies
    response.delete_cookie(key="oauth_state")
    response.delete_cookie(key="pkce_verifier")
    response.delete_cookie(key="post_login_redirect")
    # Never log the tokens themselves: logs are shipped to ELK, and anyone holding a user's access or
    # refresh token can act as that user until it expires.
    logger.info("User authenticated successfully via OIDC")
    if settings.debug_enabled:
        # Local development only, to call the API with curl
        logger.info(f"export ACCESS_TOKEN={tokens.get('access_token')}")
    user, _ = await _fetch_userinfo(tokens.get("access_token"))
    if user is not None:
        ensure_user_exists(user)
        await _schedule_llm_token(tokens.get("access_token"))
    return response


@router.get("/auth/logout")
async def auth_logout(request: Request) -> RedirectResponse:
    """Logout user and clear cookies."""
    response = RedirectResponse(url="/")
    response.delete_cookie(key="access_token")
    response.delete_cookie(key="refresh_token")
    # Optionally redirect to OIDC end session endpoint
    if settings.oidc_client_id:
        try:
            oidc_config = await get_oidc_config()
            end_session_endpoint = oidc_config.get("end_session_endpoint")
            if end_session_endpoint:
                post_logout_redirect = str(request.base_url)
                logout_url = f"{end_session_endpoint}?{urlencode({'post_logout_redirect_uri': post_logout_redirect, 'client_id': settings.oidc_client_id})}"
                response = RedirectResponse(url=logout_url)
                response.delete_cookie(key="access_token")
                response.delete_cookie(key="refresh_token")
        except Exception as e:
            logger.warning(f"Failed to get end session endpoint: {e}")
    return response


@router.get("/auth/user")
async def auth_user(user: UserInfo | None = Depends(optional_auth)) -> UserInfo:
    """Get current authenticated user info."""
    # print(user)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


# def _extract_refresh_expires(token_response: dict[str, Any]) -> int | None:
#     """Try common fields for refresh-token expiry in token responses.

#     Returns the expiry in seconds if found, otherwise None.
#     """
#     if not token_response:
#         return None
#     candidates = [
#         "refresh_expires_in",
#         "refresh_token_expires_in",
#         "refresh_expires",
#         "refresh_token_expires",
#     ]
#     for key in candidates:
#         val = token_response.get(key)
#         if val is None:
#             continue
#         try:
#             return int(val)
#         except Exception:
#             try:
#                 return int(float(val))
#             except Exception:
#                 continue
#     return None
