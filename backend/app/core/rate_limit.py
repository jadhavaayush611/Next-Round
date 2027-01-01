import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import HTTPException, Request, status

from app.config.settings import settings
from app.core.security import hash_refresh_token


class SlidingWindowRateLimiter:
    """
    Thread-safe in-process sliding-window rate limiter.
    Intended for single-instance FastAPI deployments (e.g., Render web service)
    without external Redis dependencies.

    Memory is strictly bounded to ``max_buckets`` active keys. Expired buckets
    are pruned periodically under the lock; if the map remains full after
    pruning, active buckets are never evicted. Instead, unseen identifiers are
    conservatively throttled (collateral 429) until an active bucket expires.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        max_buckets: int = 10_000,
        cleanup_interval: int = 256,
    ) -> None:
        if max_buckets <= 0:
            raise ValueError("max_buckets must be positive.")
        if cleanup_interval <= 0:
            raise ValueError("cleanup_interval must be positive.")
        self._clock = clock
        self._max_buckets = max_buckets
        self._cleanup_interval = cleanup_interval
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], tuple[deque[float], int]] = {}
        self._ops_since_cleanup = 0

    def _prune_expired_locked(self, now: float) -> None:
        expired_keys = [
            key
            for key, (dq, window_seconds) in self._buckets.items()
            if not dq or dq[-1] <= now - window_seconds
        ]
        for key in expired_keys:
            del self._buckets[key]

    def _soonest_retry_after_locked(self, now: float) -> int:
        earliest_expiry = min(
            (
                dq[-1] + window_seconds
                for dq, window_seconds in self._buckets.values()
                if dq
            ),
            default=now + 1,
        )
        return max(1, math.ceil(earliest_expiry - now))

    def check_and_record(
        self,
        scope: str,
        identifier: str,
        *,
        max_attempts: int,
        window_seconds: int,
    ) -> tuple[bool, int]:
        """
        Check whether a request is within the sliding window limit and record it
        if permitted. Returns (allowed, retry_after_seconds).
        """
        now = self._clock()
        cutoff = now - window_seconds
        bucket_key = (scope, identifier)

        with self._lock:
            self._ops_since_cleanup += 1
            pruned = False
            if self._ops_since_cleanup >= self._cleanup_interval:
                self._prune_expired_locked(now)
                self._ops_since_cleanup = 0
                pruned = True

            entry = self._buckets.get(bucket_key)
            if entry is None:
                if len(self._buckets) >= self._max_buckets:
                    if not pruned:
                        self._prune_expired_locked(now)
                        self._ops_since_cleanup = 0
                    if len(self._buckets) >= self._max_buckets:
                        # Conservative overflow: never evict unexpired buckets
                        # to admit a new key; throttle unseen keys until a
                        # tracked bucket expires.
                        return False, self._soonest_retry_after_locked(now)
                dq: deque[float] = deque()
                self._buckets[bucket_key] = (dq, window_seconds)
            else:
                dq, _ = entry
                if entry[1] != window_seconds:
                    self._buckets[bucket_key] = (dq, window_seconds)

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= max_attempts:
                retry_after = max(1, math.ceil((dq[0] + window_seconds) - now))
                return False, retry_after

            dq.append(now)
            return True, 0

    def reset(self) -> None:
        """Clear all tracked rate-limit buckets (for test isolation)."""
        with self._lock:
            self._buckets.clear()
            self._ops_since_cleanup = 0


auth_rate_limiter = SlidingWindowRateLimiter()


def extract_client_ip(request: Request) -> str:
    """
    Extract client IP safely.

    When TRUST_PROXY_HEADERS is False (default), X-Forwarded-For is ignored so
    clients cannot spoof headers to bypass IP rate limits.
    When TRUST_PROXY_HEADERS is True (e.g., behind Render's reverse proxy),
    the rightmost TRUSTED_PROXY_COUNT hops are trusted and the client IP added
    immediately before those proxies is selected.
    """
    direct_host = (
        request.client.host if request.client and request.client.host else "unknown"
    )
    if not settings.TRUST_PROXY_HEADERS:
        return direct_host

    xff = request.headers.get("x-forwarded-for")
    if not xff:
        return direct_host

    parts = [part.strip() for part in xff.split(",") if part.strip()]
    trusted_hops = max(1, settings.TRUSTED_PROXY_COUNT)
    if len(parts) >= trusted_hops:
        return parts[-trusted_hops]
    return direct_host


def _enforce_limit(
    scope: str,
    identifier: str,
    *,
    max_attempts: int,
    window_seconds: int,
) -> None:
    allowed, retry_after = auth_rate_limiter.check_and_record(
        scope,
        identifier,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


async def enforce_register_rate_limit(request: Request) -> None:
    """IP-based rate limit for POST /api/v1/auth/register."""
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    client_ip = extract_client_ip(request)
    _enforce_limit(
        "register:ip",
        client_ip,
        max_attempts=settings.AUTH_REGISTER_IP_MAX_ATTEMPTS,
        window_seconds=settings.AUTH_RATE_LIMIT_WINDOW_SECONDS,
    )


async def enforce_login_rate_limit(request: Request) -> None:
    """
    IP and IP+account scoped rate limit for POST /api/v1/auth/login.
    Composite account+IP scoping prevents an attacker from locking out another
    user's legitimate login from a different IP.
    """
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    client_ip = extract_client_ip(request)
    window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS

    _enforce_limit(
        "login:ip",
        client_ip,
        max_attempts=settings.AUTH_LOGIN_IP_MAX_ATTEMPTS,
        window_seconds=window,
    )

    username = ""
    try:
        form = await request.form()
        raw_user = form.get("username")
        if isinstance(raw_user, str):
            username = raw_user.strip().lower()
    except Exception:
        username = ""

    if username:
        _enforce_limit(
            "login:account_ip",
            f"{client_ip}:{username}",
            max_attempts=settings.AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS,
            window_seconds=window,
        )


async def enforce_refresh_rate_limit(request: Request) -> None:
    """IP and IP+hashed-token scoped rate limit for POST /api/v1/auth/refresh."""
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    client_ip = extract_client_ip(request)
    window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS

    _enforce_limit(
        "refresh:ip",
        client_ip,
        max_attempts=settings.AUTH_REFRESH_IP_MAX_ATTEMPTS,
        window_seconds=window,
    )

    token_digest = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            raw_token = body.get("refresh_token")
            if isinstance(raw_token, str) and raw_token.strip():
                token_digest = hash_refresh_token(raw_token.strip())[:16]
    except Exception:
        token_digest = ""

    if token_digest:
        _enforce_limit(
            "refresh:token_ip",
            f"{client_ip}:{token_digest}",
            max_attempts=settings.AUTH_REFRESH_TOKEN_MAX_ATTEMPTS,
            window_seconds=window,
        )
