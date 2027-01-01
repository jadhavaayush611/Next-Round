import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config.settings import Settings, settings
from app.core.rate_limit import SlidingWindowRateLimiter, auth_rate_limiter


def test_register_ip_rate_limit_429_and_retry_after(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AUTH_REGISTER_IP_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)

    for idx in range(2):
        resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": f"rl-reg-{idx}-{uuid.uuid4().hex[:6]}@example.com",
                "password": "StrongPassword123!",
                "name": "RL Register",
            },
        )
        assert resp.status_code == 201

    blocked = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-reg-3-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL Register",
        },
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_login_ip_and_account_scopes_and_no_cross_ip_lockout(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email_a = f"rl-a-{uuid.uuid4().hex[:6]}@example.com"
    email_b = f"rl-b-{uuid.uuid4().hex[:6]}@example.com"
    for email in (email_a, email_b):
        assert (
            client.post(
                "/api/v1/auth/register",
                json={
                    "email": email,
                    "password": "StrongPassword123!",
                    "name": "RL Login",
                },
            ).status_code
            == 201
        )

    monkeypatch.setattr(settings, "AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "AUTH_LOGIN_IP_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 1)

    # Exhaust account_ip limit for email_a from IP 1.1.1.1
    for _ in range(2):
        r = client.post(
            "/api/v1/auth/login",
            data={"username": email_a, "password": "WrongPassword123!"},
            headers={"X-Forwarded-For": "1.1.1.1"},
        )
        assert r.status_code == 401

    blocked_a = client.post(
        "/api/v1/auth/login",
        data={"username": email_a, "password": "StrongPassword123!"},
        headers={"X-Forwarded-For": "1.1.1.1"},
    )
    assert blocked_a.status_code == 429
    assert int(blocked_a.headers["Retry-After"]) >= 1

    # Different account (email_b) from same IP still works (IP limit 5 not reached)
    ok_b = client.post(
        "/api/v1/auth/login",
        data={"username": email_b, "password": "StrongPassword123!"},
        headers={"X-Forwarded-For": "1.1.1.1"},
    )
    assert ok_b.status_code == 200

    # Legitimate user for email_a from a different IP (2.2.2.2) is NOT locked out!
    ok_a_other_ip = client.post(
        "/api/v1/auth/login",
        data={"username": email_a, "password": "StrongPassword123!"},
        headers={"X-Forwarded-For": "2.2.2.2"},
    )
    assert ok_a_other_ip.status_code == 200


def test_spoofed_xff_ignored_when_proxy_trust_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"rl-spoof-{uuid.uuid4().hex[:6]}@example.com"
    assert (
        client.post(
            "/api/v1/auth/register",
            json={
                "email": email,
                "password": "StrongPassword123!",
                "name": "RL Spoof",
            },
        ).status_code
        == 201
    )

    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(settings, "AUTH_LOGIN_IP_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS", 10)

    # Attacker spoofs different X-Forwarded-For on every request, but TRUST_PROXY_HEADERS=False
    for spoof_ip in ("9.9.9.1", "9.9.9.2"):
        r = client.post(
            "/api/v1/auth/login",
            data={"username": email, "password": "WrongPassword123!"},
            headers={"X-Forwarded-For": spoof_ip},
        )
        assert r.status_code == 401

    blocked = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "WrongPassword123!"},
        headers={"X-Forwarded-For": "9.9.9.3"},
    )
    assert blocked.status_code == 429


def test_trusted_proxy_uses_rightmost_trusted_hop_ignoring_client_spoof(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 1)
    monkeypatch.setattr(settings, "AUTH_REGISTER_IP_MAX_ATTEMPTS", 2)

    # Client spoofs leftmost XFF values, but Render appends real client IP on the right
    for idx, spoof_left in enumerate(("8.8.8.1", "8.8.8.2")):
        r = client.post(
            "/api/v1/auth/register",
            json={
                "email": f"rl-xff-{idx}-{uuid.uuid4().hex[:6]}@example.com",
                "password": "StrongPassword123!",
                "name": "RL XFF",
            },
            headers={"X-Forwarded-For": f"{spoof_left}, 203.0.113.10"},
        )
        assert r.status_code == 201

    blocked = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-xff-3-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL XFF",
        },
        headers={"X-Forwarded-For": "8.8.8.3, 203.0.113.10"},
    )
    assert blocked.status_code == 429


def test_refresh_endpoint_rate_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"rl-ref-{uuid.uuid4().hex[:6]}@example.com"
    client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "StrongPassword123!",
            "name": "RL Refresh",
        },
    )
    tok = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "StrongPassword123!"},
    ).json()

    monkeypatch.setattr(settings, "AUTH_REFRESH_TOKEN_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "AUTH_REFRESH_IP_MAX_ATTEMPTS", 10)

    # Two attempts on the same token key are allowed (1st rotates, 2nd fails 401)
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tok["refresh_token"]}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tok["refresh_token"]}
        ).status_code
        == 401
    )
    # Third attempt with same token hits 429
    blocked = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tok["refresh_token"]}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_rate_limiter_thread_safety_and_reset() -> None:
    now = 100.0
    limiter = SlidingWindowRateLimiter(clock=lambda: now)
    barrier = threading.Barrier(12)

    def _hit(_idx: int) -> bool:
        barrier.wait(timeout=5)
        allowed, _retry = limiter.check_and_record(
            "login:ip", "127.0.0.1", max_attempts=5, window_seconds=60
        )
        return allowed

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_hit, range(12)))

    assert results.count(True) == 5
    assert results.count(False) == 7

    limiter.reset()
    allowed_after_reset, _ = limiter.check_and_record(
        "login:ip", "127.0.0.1", max_attempts=5, window_seconds=60
    )
    assert allowed_after_reset is True
    assert auth_rate_limiter is not None


def test_expired_bucket_cleanup_and_active_bucket_preservation() -> None:
    now = 100.0
    limiter = SlidingWindowRateLimiter(
        clock=lambda: now, max_buckets=100, cleanup_interval=5
    )

    # Create two buckets that will expire before t=170
    assert limiter.check_and_record(
        "login:ip", "10.0.0.1", max_attempts=3, window_seconds=60
    ) == (True, 0)
    assert limiter.check_and_record(
        "login:ip", "10.0.0.2", max_attempts=3, window_seconds=60
    ) == (True, 0)

    # Advance to t=140 and hit an active bucket (expires at t=200)
    now = 140.0
    assert limiter.check_and_record(
        "login:ip", "10.0.0.3", max_attempts=2, window_seconds=60
    ) == (True, 0)
    assert limiter.check_and_record(
        "login:ip", "10.0.0.3", max_attempts=2, window_seconds=60
    ) == (True, 0)

    # At t=170 (4th op triggers cleanup), 10.0.0.1 and 10.0.0.2 are expired,
    # while 10.0.0.3 is still active and throttled.
    now = 170.0
    allowed, retry_after = limiter.check_and_record(
        "login:ip", "10.0.0.3", max_attempts=2, window_seconds=60
    )
    assert allowed is False
    assert retry_after == 30
    assert ("login:ip", "10.0.0.1") not in limiter._buckets
    assert ("login:ip", "10.0.0.2") not in limiter._buckets
    assert ("login:ip", "10.0.0.3") in limiter._buckets


def test_sliding_window_recovery_after_expiration() -> None:
    now = 200.0
    limiter = SlidingWindowRateLimiter(clock=lambda: now)

    for _ in range(2):
        allowed, _ = limiter.check_and_record(
            "login:ip", "192.0.2.1", max_attempts=2, window_seconds=60
        )
        assert allowed is True

    allowed, retry_after = limiter.check_and_record(
        "login:ip", "192.0.2.1", max_attempts=2, window_seconds=60
    )
    assert allowed is False
    assert retry_after == 60

    now = 260.0
    allowed_after, retry_after_ok = limiter.check_and_record(
        "login:ip", "192.0.2.1", max_attempts=2, window_seconds=60
    )
    assert allowed_after is True
    assert retry_after_ok == 0


def test_bucket_count_bounded_under_high_cardinality_preserves_active_bucket() -> None:
    now = 100.0
    limiter = SlidingWindowRateLimiter(
        clock=lambda: now, max_buckets=5, cleanup_interval=100
    )

    # Create an active bucket with 2 of 3 attempts used
    for _ in range(2):
        assert limiter.check_and_record(
            "login:ip", "target-ip", max_attempts=3, window_seconds=60
        ) == (True, 0)

    # Fill remaining capacity (4 more buckets -> total 5 == max_buckets)
    for idx in range(4):
        assert limiter.check_and_record(
            "login:ip", f"filler-{idx}", max_attempts=3, window_seconds=60
        ) == (True, 0)
    assert len(limiter._buckets) == 5

    # Additional unseen identifiers cannot evict unexpired buckets and are
    # conservatively throttled while capacity is full.
    now = 110.0
    for idx in range(10):
        allowed, retry_after = limiter.check_and_record(
            "login:account_ip",
            f"1.2.3.4:attacker-{idx}@example.com",
            max_attempts=3,
            window_seconds=60,
        )
        assert allowed is False
        assert retry_after >= 1
        assert len(limiter._buckets) == 5

    # Existing active client continues to be processed normally and its prior
    # 2 attempts remain enforced (3rd allowed, 4th rejected).
    assert limiter.check_and_record(
        "login:ip", "target-ip", max_attempts=3, window_seconds=60
    ) == (True, 0)
    allowed_4th, retry_after_4th = limiter.check_and_record(
        "login:ip", "target-ip", max_attempts=3, window_seconds=60
    )
    assert allowed_4th is False
    assert retry_after_4th == 50
    assert len(limiter._buckets) == 5

    # Once active windows expire, expired buckets are pruned and new keys succeed.
    now = 171.0
    assert limiter.check_and_record(
        "login:ip", "new-client-after-expiry", max_attempts=3, window_seconds=60
    ) == (True, 0)
    assert len(limiter._buckets) == 1


def test_concurrent_requests_during_periodic_cleanup() -> None:
    now_lock = threading.Lock()
    now = 100.0

    def _clock() -> float:
        with now_lock:
            return now

    limiter = SlidingWindowRateLimiter(clock=_clock, max_buckets=8, cleanup_interval=2)
    barrier = threading.Barrier(12)

    def _worker(idx: int) -> bool:
        barrier.wait(timeout=5)
        if idx % 3 == 0:
            with now_lock:
                nonlocal now
                now += 35.0
        allowed, _ = limiter.check_and_record(
            "login:ip", f"198.51.100.{idx % 6}", max_attempts=2, window_seconds=60
        )
        return allowed

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_worker, range(24)))

    assert any(results)
    assert len(limiter._buckets) <= 8


def test_rate_limit_disabled_bypasses_throttling(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "AUTH_REGISTER_IP_MAX_ATTEMPTS", 1)

    for idx in range(3):
        resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": f"rl-disabled-{idx}-{uuid.uuid4().hex[:6]}@example.com",
                "password": "StrongPassword123!",
                "name": "RL Disabled",
            },
        )
        assert resp.status_code == 201


def test_trusted_proxy_count_gt_one_and_malformed_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_COUNT", 2)
    monkeypatch.setattr(settings, "AUTH_REGISTER_IP_MAX_ATTEMPTS", 1)

    # Multi-proxy chain: client spoofed 9.9.9.x, CDN saw 198.51.100.42, Render saw 172.70.0.1
    ok = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-hop2-1-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL Hop2",
        },
        headers={"X-Forwarded-For": "9.9.9.1, 198.51.100.42, 172.70.0.1"},
    )
    assert ok.status_code == 201

    blocked = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-hop2-2-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL Hop2",
        },
        headers={"X-Forwarded-For": "9.9.9.2, 198.51.100.42, 172.70.0.2"},
    )
    assert blocked.status_code == 429

    # Malformed / short / empty X-Forwarded-For safely falls back to direct_host ("testclient")
    ok_empty = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-malformed-1-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL Malformed",
        },
        headers={"X-Forwarded-For": " , , "},
    )
    assert ok_empty.status_code == 201

    blocked_short = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"rl-malformed-2-{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
            "name": "RL Malformed",
        },
        headers={"X-Forwarded-For": "203.0.113.99"},
    )
    assert blocked_short.status_code == 429


def test_invalid_rate_limit_settings_rejected() -> None:
    with pytest.raises(ValidationError, match="AUTH_RATE_LIMIT_WINDOW_SECONDS"):
        Settings(AUTH_RATE_LIMIT_WINDOW_SECONDS=0)

    with pytest.raises(ValidationError, match="AUTH_LOGIN_IP_MAX_ATTEMPTS"):
        Settings(AUTH_LOGIN_IP_MAX_ATTEMPTS=-1)

    with pytest.raises(ValidationError, match="TRUSTED_PROXY_COUNT"):
        Settings(TRUSTED_PROXY_COUNT=0)
