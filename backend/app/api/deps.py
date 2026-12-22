"""API dependencies including credential authentication and Admin RBAC."""

from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from threading import Lock
from time import time

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies import get_db
from app.models.registry import APIKey
from app.services.admin_identity import find_active_session
from app.services.api_keys import LOOKUP_KEY_NAME, find_active_api_key, has_active_admin_keys
from app.services.security_events import record_invalid_credential
from app.services.serve_errors import serve_error
from app.services.source_clients import find_active_source_client

settings = get_settings()

# API Key header security
api_key_header = APIKeyHeader(
    name=settings.API_KEY_HEADER,
    auto_error=False,
    description=(
        "API key issued by FinDB; Serve keys need the `serve` scope."
        "\n\nFinDB 核發的 API key；Serve key 需要 `serve` scope。"
    ),
)
bearer_scheme = HTTPBearer(auto_error=False)


class SlidingWindowLimiter:
    """In-process sliding-window limiter whose memory stays bounded.

    Every identity keeps only its timestamps inside its own window. Expired
    identities are swept periodically, and once ``max_keys`` identities are
    tracked the least recently used one is evicted, so one-off callers (new
    visitor IPs, rotated usernames) can never grow the process without limit.
    """

    SWEEP_EVERY = 256

    def __init__(self, max_keys: Callable[[], int]) -> None:
        self._max_keys = max_keys
        self._lock = Lock()
        self._buckets: OrderedDict[str, tuple[float, deque[float]]] = OrderedDict()
        self._calls = 0

    def hit(
        self, key: str, *, limit: int, window: float, now: float | None = None, cost: int = 1
    ) -> bool:
        """Record an attempt costing ``cost`` units; False when it would exceed ``limit``."""
        now = time() if now is None else now
        cost = max(1, cost)
        with self._lock:
            self._calls += 1
            if self._calls % self.SWEEP_EVERY == 0:
                self._sweep(now)
            _, bucket = self._buckets.pop(key, (window, deque()))
            while bucket and bucket[0] <= now - window:
                bucket.popleft()
            allowed = len(bucket) + cost <= limit
            if allowed:
                bucket.extend([now] * cost)
            if bucket:
                self._buckets[key] = (window, bucket)
            while len(self._buckets) > max(1, self._max_keys()):
                self._buckets.popitem(last=False)
            return allowed

    def _sweep(self, now: float) -> None:
        expired = [key for key, (window, b) in self._buckets.items() if b[-1] <= now - window]
        for key in expired:
            del self._buckets[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._calls = 0


def _max_tracked_keys() -> int:
    return settings.RATE_LIMIT_MAX_TRACKED_KEYS


_source_rate_limiter = SlidingWindowLimiter(_max_tracked_keys)
_serve_rate_limiter = SlidingWindowLimiter(_max_tracked_keys)
# Intraday reads are counted apart from the rest of Serve, so heavy bar and tick
# paging cannot use up a key's allowance for EOD and catalog queries.
_serve_intraday_rate_limiter = SlidingWindowLimiter(_max_tracked_keys)
_admin_login_rate_limiter = SlidingWindowLimiter(_max_tracked_keys)
_admin_login_ip_rate_limiter = SlidingWindowLimiter(_max_tracked_keys)

ROLE_LEVEL = {"viewer": 1, "operator": 2, "owner": 3}


@dataclass(frozen=True)
class AdminPrincipal:
    actor_type: str
    actor_id: str | None
    display_name: str
    role: str
    session_id: str | None = None
    must_change_password: bool = False

    def __str__(self) -> str:
        return f"{self.actor_type}:{self.actor_id or self.display_name}:{self.display_name}"


def get_admin_break_glass_api_key() -> str:
    return settings.ADMIN_BREAK_GLASS_API_KEY.strip()


def secret_equals(supplied: str, expected: str) -> bool:
    """Constant-time compare; header values may carry non-ASCII latin-1 characters."""
    return compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _extract_client_ip(request: Request) -> str | None:
    if settings.SOURCE_TRUST_PROXY_HEADERS:
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            candidate = forwarded_for.split(",")[0].strip()
            if candidate:
                return candidate

    if request.client:
        return request.client.host
    return None


def request_client_ip(request: Request) -> str | None:
    """Trusted client IP for security events outside this module."""
    return _extract_client_ip(request)


def _get_source_client_ip(request: Request) -> str:
    client_ip = _extract_client_ip(request)
    if not client_ip:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client IP unavailable",
        )
    return client_ip


def _enforce_source_rate_limit(
    bucket_identity: str,
    client_ip: str,
    *,
    limit: int | None = None,
    window_seconds: int | None = None,
) -> None:
    limit = max(1, int(limit or settings.RATE_LIMIT_REQUESTS))
    window_seconds = max(1, int(window_seconds or settings.RATE_LIMIT_WINDOW))
    bucket_key = f"{bucket_identity}:{client_ip}"
    if not _source_rate_limiter.hit(bucket_key, limit=limit, window=window_seconds):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(window_seconds)},
        )


def _enforce_serve_rate_limit(key: APIKey, client_ip: str, *, intraday_cost: int = 0) -> None:
    limit = max(1, int(key.rate_limit_requests))
    window_seconds = max(1, int(key.rate_limit_window))
    bucket_key = f"{key.key_id}:{client_ip}"
    if intraday_cost:
        allowed = _serve_intraday_rate_limiter.hit(
            bucket_key, limit=limit, window=window_seconds, cost=intraday_cost
        )
        bucket = "intraday"
    else:
        allowed = _serve_rate_limiter.hit(bucket_key, limit=limit, window=window_seconds)
        bucket = "serve"
    if not allowed:
        raise serve_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "RATE_LIMITED",
            f"Rate limit of {limit} requests per {window_seconds} seconds exceeded",
            details={
                "bucket": bucket,
                "limit": limit,
                "window_seconds": window_seconds,
                "retry_after_seconds": window_seconds,
            },
            headers={"Retry-After": str(window_seconds)},
        )


def reset_source_rate_limit_state() -> None:
    for limiter in (
        _source_rate_limiter,
        _serve_rate_limiter,
        _serve_intraday_rate_limiter,
        _admin_login_rate_limiter,
        _admin_login_ip_rate_limiter,
    ):
        limiter.clear()


def enforce_admin_login_rate_limit(request: Request, username: str) -> None:
    """Throttle per client IP and username, and per client IP across all usernames.

    The per-IP total stops one client from creating unlimited buckets by rotating
    usernames; it relies on the trusted client IP forwarded through nginx and the
    Dashboard (``SOURCE_TRUST_PROXY_HEADERS``).
    """
    window = settings.ADMIN_LOGIN_RATE_LIMIT_WINDOW
    ip = _extract_client_ip(request) or "unknown"
    allowed = _admin_login_ip_rate_limiter.hit(
        ip, limit=settings.ADMIN_LOGIN_IP_RATE_LIMIT_REQUESTS, window=window
    ) and _admin_login_rate_limiter.hit(
        f"{ip}:{username.strip().lower()}",
        limit=settings.ADMIN_LOGIN_RATE_LIMIT_REQUESTS,
        window=window,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts",
            headers={"Retry-After": str(window)},
        )


async def verify_source_api_key(
    request: Request,
    api_key: str = Security(api_key_header),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Verify API key for Source API endpoints."""
    db.info.pop("provider_work", None)
    db.info.pop("provider_work_body_sha256", None)
    db.info.pop("provider_work_locked_owner", None)
    db.info.pop("historical_completion_validated", None)
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key",
        )

    try:
        source_client = await find_active_source_client(db, api_key)
    except DBAPIError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ingestion is temporarily unavailable",
            headers={"Retry-After": "30"},
        )
    if source_client is None:
        record_invalid_credential(
            "source",
            endpoint=request.url.path,
            client_ip=_extract_client_ip(request),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key",
        )

    client_ip = _get_source_client_ip(request)
    if source_client is not None:
        request.state.credential_ref = ("source", source_client.client_id)
        db.info["source_client_id"] = source_client.client_id
        db.info["source_name"] = source_client.source_name
        db.info["allowed_datasets"] = source_client.allowed_datasets
        if request.headers.get("X-FinDB-Work-Id"):
            from uuid import UUID

            try:
                db.info["provider_work"] = {
                    "work_id": UUID(request.headers["X-FinDB-Work-Id"]),
                    "generation": int(request.headers["X-FinDB-Work-Generation"]),
                    "token": UUID(request.headers["X-FinDB-Work-Token"]),
                    "member_key": request.headers.get("X-FinDB-Work-Member", ""),
                }
            except (ValueError, KeyError):
                raise HTTPException(
                    status_code=422, detail="provider work headers are invalid"
                ) from None
        _enforce_source_rate_limit(
            str(source_client.client_id),
            client_ip,
            limit=source_client.rate_limit_requests,
            window_seconds=source_client.rate_limit_window,
        )
    return api_key


async def verify_admin_api_key(
    request: Request,
    api_key: str | None = Security(api_key_header),
    bearer: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> AdminPrincipal:
    """Resolve exactly one Admin credential into a named principal."""
    if api_key and bearer:
        raise HTTPException(status_code=400, detail="Provide exactly one admin credential")
    if bearer:
        pair = await find_active_session(db, bearer.credentials)
        if pair is None:
            raise HTTPException(status_code=403, detail="Invalid admin credential")
        session, user = pair
        request.state.credential_ref = None
        password_allowed_paths = {
            f"{settings.API_V1_PREFIX}/admin/auth/me",
            f"{settings.API_V1_PREFIX}/admin/auth/logout",
            f"{settings.API_V1_PREFIX}/admin/auth/change-password",
        }
        if user.must_change_password and request.url.path not in password_allowed_paths:
            raise HTTPException(status_code=403, detail="Password change required")
        return AdminPrincipal(
            "user",
            str(user.user_id),
            user.display_name,
            user.role,
            str(session.session_id),
            user.must_change_password,
        )
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing admin credential")

    break_glass = get_admin_break_glass_api_key()
    if break_glass and secret_equals(api_key, break_glass):
        return AdminPrincipal(
            "break_glass",
            sha256(api_key.encode("utf-8")).hexdigest()[:12],
            "break-glass",
            "owner",
        )
    db_key = await find_active_api_key(db, api_key)
    if db_key is not None and db_key.kind == "admin":
        request.state.credential_ref = ("admin", db_key.key_id)
        return AdminPrincipal(
            "machine", str(db_key.key_id), db_key.name or db_key.owner, db_key.role or "viewer"
        )
    if not break_glass and not await has_active_admin_keys(db):
        raise HTTPException(status_code=500, detail="No admin credential configured")
    record_invalid_credential(
        "admin",
        endpoint=request.url.path,
        client_ip=_extract_client_ip(request),
    )
    raise HTTPException(status_code=403, detail="Invalid admin credential")


def require_admin_role(minimum_role: str):
    async def dependency(
        principal: AdminPrincipal = Depends(verify_admin_api_key),
    ) -> AdminPrincipal:
        if principal.must_change_password:
            raise HTTPException(status_code=403, detail="Password change required")
        if ROLE_LEVEL.get(principal.role, 0) < ROLE_LEVEL[minimum_role]:
            raise HTTPException(status_code=403, detail="Insufficient admin role")
        return principal

    return dependency


require_viewer = require_admin_role("viewer")
require_operator = require_admin_role("operator")
require_owner = require_admin_role("owner")


def _enforce_serve_api_key_policy(
    request: Request,
    key: APIKey,
    *,
    default_page_size: int | None = None,
    intraday_cost: Callable[[int], int] | None = None,
    extra_scope: str | None = None,
) -> None:
    scopes = key.scopes or []
    for scope in ("serve", extra_scope):
        if scope is not None and scope not in scopes:
            raise serve_error(
                status.HTTP_403_FORBIDDEN,
                "SCOPE_REQUIRED",
                f"API key does not have the {scope} scope",
                details={"scope": scope},
            )

    if default_page_size is not None:
        page_size = request.query_params.get("page_size")
        if page_size:
            try:
                requested_page_size = int(page_size)
            except ValueError:
                requested_page_size = 0
        else:
            requested_page_size = default_page_size

        limit = key.page_size_limit
        # Only the instrument list needs larger batches for Dashboard CSV.
        if (
            key.owner == "deployment"
            and key.name == LOOKUP_KEY_NAME
            and getattr(request.scope.get("route"), "operation_id", None) != "list_instruments"
        ):
            limit = min(limit, 100)
        if requested_page_size > limit:
            raise serve_error(
                status.HTTP_400_BAD_REQUEST,
                "PAGE_SIZE_EXCEEDS_KEY_LIMIT",
                f"page_size exceeds API key limit of {limit}",
                details={"limit": limit, "requested": requested_page_size},
            )
    else:
        requested_page_size = 0

    client_ip = _extract_client_ip(request) or "unknown"
    _enforce_serve_rate_limit(
        key,
        client_ip,
        intraday_cost=intraday_cost(max(1, requested_page_size)) if intraday_cost else 0,
    )


async def _authenticate_serve_api_key(
    request: Request,
    api_key: str,
    db: AsyncSession,
    *,
    required: bool,
    default_page_size: int | None = None,
    intraday_cost: Callable[[int], int] | None = None,
    extra_scope: str | None = None,
) -> str | None:
    if not api_key:
        if not required and not settings.SERVE_REQUIRE_AUTH:
            return None
        raise serve_error(
            status.HTTP_401_UNAUTHORIZED,
            "API_KEY_REQUIRED",
            f"This endpoint needs a Serve API key in the {settings.API_KEY_HEADER} header",
        )

    # A key that is sent is always checked, even where Serve auth is optional, so
    # its page-size and rate limits apply the same way everywhere.
    db_key = await find_active_api_key(db, api_key)
    if db_key is not None and db_key.kind == "serve":
        _enforce_serve_api_key_policy(
            request,
            db_key,
            default_page_size=default_page_size,
            intraday_cost=intraday_cost,
            extra_scope=extra_scope,
        )
        request.state.credential_ref = ("serve", db_key.key_id)
        return str(db_key.key_id)

    record_invalid_credential(
        "serve",
        endpoint=request.url.path,
        client_ip=_extract_client_ip(request),
    )
    raise serve_error(
        status.HTTP_401_UNAUTHORIZED,
        "API_KEY_INVALID",
        "API key is unknown, revoked, expired or not a Serve key",
    )


async def verify_serve_api_key(
    request: Request,
    api_key: str = Security(api_key_header),
    db: AsyncSession = Depends(get_db),
) -> str | None:
    """Verify API key for an unpaginated Serve API endpoint."""
    return await _authenticate_serve_api_key(
        request,
        api_key,
        db,
        required=False,
    )


def verify_paginated_serve_api_key(default_page_size: int):
    """Build Serve authentication with the route's effective page-size default."""

    async def dependency(
        request: Request,
        api_key: str = Security(api_key_header),
        db: AsyncSession = Depends(get_db),
    ) -> str | None:
        return await _authenticate_serve_api_key(
            request,
            api_key,
            db,
            required=False,
            default_page_size=default_page_size,
        )

    return dependency


def require_intraday_serve_api_key(
    default_page_size: int | None,
    cost: Callable[[int], int],
    *,
    scope: str | None = None,
):
    """Require a Serve key for intraday reads, counted at ``cost(page_size)`` units.

    Intraday queries always need a key, whatever ``SERVE_REQUIRE_AUTH`` says, and
    draw on an allowance of their own.  ``scope`` is a further scope the key
    must hold besides ``serve``.
    """

    async def dependency(
        request: Request,
        api_key: str = Security(api_key_header),
        db: AsyncSession = Depends(get_db),
    ) -> str:
        credential = await _authenticate_serve_api_key(
            request,
            api_key,
            db,
            required=True,
            default_page_size=default_page_size,
            intraday_cost=cost,
            extra_scope=scope,
        )
        assert credential is not None
        return credential

    return dependency


async def require_serve_api_key(
    request: Request,
    api_key: str = Security(api_key_header),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Require an active DB-backed Serve key, regardless of optional Serve auth."""
    credential = await _authenticate_serve_api_key(
        request,
        api_key,
        db,
        required=True,
    )
    assert credential is not None
    return credential
