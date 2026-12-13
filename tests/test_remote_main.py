"""Тесты Фазы 3 Universal Engine: remote_main (Streamable HTTP вход).

Проверяем auth + /healthz + mount /mcp + rate-limit + circuit breaker
на легковесном фейк-app (без построения реального create_mcp_server).
Гейт (снаружи внутрь): rate-limit (per-token + per-IP, /healthz exempt) →
Bearer-auth → circuit-breaker на /mcp (503 при каскадных сбоях движка).
"""

import time

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.core.rate_limiter import CircuitBreaker, SlidingWindowRateLimiter
from src.remote_main import RemoteConfigError, _validate_remote_config, build_app


def _fake_mcp_app() -> Starlette:
    async def _echo(request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/inner", _echo)])


def _client(token: str, **kwargs) -> TestClient:
    return TestClient(
        build_app(mcp_app=_fake_mcp_app(), token=token, host="127.0.0.1", **kwargs)
    )


@pytest.fixture(autouse=True)
def _insecure_optin(monkeypatch):
    """Пустой токен в тестах — только в явно разрешённом insecure-режиме."""
    monkeypatch.setenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", "1")


def test_healthz_open_without_auth():
    c = _client("SECRET")
    r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_mcp_requires_bearer():
    c = _client("SECRET")
    assert c.get("/mcp/inner").status_code == 401
    r = c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_wrong_token_rejected():
    c = _client("SECRET")
    assert c.get("/mcp/inner", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_no_token_means_no_auth():
    c = _client("")
    assert c.get("/mcp/inner").status_code == 200


# ── ADR-0010: insecure-режим только по явному согласию ──────────


def test_build_app_refuses_missing_token_without_optin(monkeypatch):
    """F-2: production-путь (token=None) без токена не строит открытый app."""
    monkeypatch.delenv("MSCODEBASE_REMOTE_TOKEN", raising=False)
    monkeypatch.delenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", raising=False)
    with pytest.raises(RemoteConfigError):
        build_app(mcp_app=_fake_mcp_app(), token=None)


def test_build_app_refuses_explicit_empty_token_without_optin(monkeypatch):
    """Явный token="" — тоже отказ: иначе `build_app(token=os.environ.get(...))`
    молча открывает MCP (red-team 2026-12-09)."""
    monkeypatch.delenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", raising=False)
    with pytest.raises(RemoteConfigError):
        build_app(mcp_app=_fake_mcp_app(), token="")


def test_insecure_loopback_requires_optin(monkeypatch):
    """Даже на loopback пустой токен без флага — отказ (мутация ловится здесь)."""
    monkeypatch.delenv("MSCODEBASE_REMOTE_TOKEN", raising=False)
    monkeypatch.delenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", raising=False)
    with pytest.raises(RemoteConfigError):
        build_app(mcp_app=_fake_mcp_app(), token="", host="127.0.0.1")


def test_build_app_allows_insecure_with_explicit_flag(monkeypatch):
    """Loopback-режим остаётся доступным, но только с явным флагом."""
    monkeypatch.delenv("MSCODEBASE_REMOTE_TOKEN", raising=False)
    monkeypatch.setenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", "1")
    c = TestClient(build_app(mcp_app=_fake_mcp_app(), token=None, host="127.0.0.1"))
    assert c.get("/mcp/inner").status_code == 200


@pytest.mark.parametrize(
    "host,token,allow_insecure,ok",
    [
        ("127.0.0.1", "", True, True),
        ("127.0.0.5", "", True, True),
        ("localhost", "", True, True),
        ("::1", "", True, True),
        ("127.0.0.1", "", False, False),  # loopback без opt-in — тоже отказ
        ("::1", "", False, False),
        ("0.0.0.0", "", True, False),
        ("192.0.2.10", "", False, False),
        ("", "", False, False),
        ("::", "", True, False),
        ("127.evil.com", "", True, False),  # hostname, не литерал loopback
        ("0.0.0.0", "SECRET", False, True),
        ("127.0.0.1", "SECRET", False, True),
    ],
)
def test_validate_remote_config(host, token, allow_insecure, ok):
    """Без токена: только loopback и только с явным opt-in."""
    got = _validate_remote_config(host, token, allow_insecure=allow_insecure)
    assert (got is None) is ok


def test_insecure_flag_is_not_a_lan_switch(monkeypatch):
    """Флаг разрешает только loopback: host не подтверждён или не loopback — отказ."""
    monkeypatch.setenv("MSCODEBASE_ALLOW_INSECURE_REMOTE", "1")
    monkeypatch.delenv("MSCODEBASE_REMOTE_TOKEN", raising=False)
    for bad_host in (None, "0.0.0.0", "192.0.2.10"):
        with pytest.raises(RemoteConfigError):
            build_app(mcp_app=_fake_mcp_app(), token="", host=bad_host)


def test_live_sync_gets_the_http_token(monkeypatch):
    """WS не должен читать env отдельно: иначе HTTP с токеном, WS без."""
    import src.mcp.context as ctx
    import src.remote_main as rm

    captured = {}

    class _FakeLiveSync:
        def __init__(self, services, token=""):
            captured["token"] = token

    monkeypatch.setattr(ctx, "_services_cache", object())
    monkeypatch.setattr(rm, "LiveSyncServer", _FakeLiveSync)
    rm._make_live_sync("SECRET")
    assert captured["token"] == "SECRET"


def test_healthz_ignores_auth_even_no_token():
    # /healthz не auth'ится при включённом токене
    c = _client("SECRET")
    assert c.get("/healthz").status_code == 200


# ── Rate limit (Фаза 3 шаг 4: SlidingWindowRateLimiter reuse) ──


def test_rate_limit_per_token_first():
    # token-ключ проверяется раньше IP: один и тот же токен исчерпывает
    # свой бюджет → 429 с key=token (IP ещё не исчерпан)
    c = _client("SECRET", rate_limit_rps=1.0)
    assert c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"}).status_code == 200
    r = c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"})
    assert r.status_code == 429
    assert r.json()["key"] == "token"
    assert r.headers.get("Retry-After") == "1"


def test_rate_limit_ip_backstop():
    # auth выключен, но лимитер всё равно строит token-ключи из Bearer-заголовка
    c = _client("", rate_limit_rps=1.0)
    assert c.get("/mcp/inner", headers={"Authorization": "Bearer A"}).status_code == 200
    # второй токен с того же IP: token-бюджет свободен, но IP исчерпан
    r = c.get("/mcp/inner", headers={"Authorization": "Bearer B"})
    assert r.status_code == 429
    assert r.json()["key"] == "ip"


def test_rate_limit_healthz_exempt():
    c = _client("SECRET", rate_limit_rps=1.0)
    # исчерпываем лимит на /mcp
    assert c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"}).status_code == 200
    assert c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"}).status_code == 429
    # /healthz не лимитируется (uptime-мониторы)
    assert c.get("/healthz").status_code == 200
    assert c.get("/healthz").status_code == 200


def test_rate_limit_disabled_when_rps_non_positive():
    c = _client("", rate_limit_rps=0)
    for _ in range(5):
        assert c.get("/mcp/inner").status_code == 200


def test_rate_limit_tracks_token_hash_not_plaintext():
    limiter = SlidingWindowRateLimiter()
    c = _client("SECRET", rate_limit_rps=100.0, limiter=limiter)
    c.get("/mcp/inner", headers={"Authorization": "Bearer SECRET"})
    keys = list(limiter._windows.keys())
    assert not any("SECRET" in k for k in keys)
    assert any(k.startswith("token:") for k in keys)


# ── Circuit breaker (Фаза 3 шаг 4: CircuitBreaker reuse) ──


def _broken_mcp_app(counter: dict) -> Starlette:
    async def _boom(request):
        counter["calls"] += 1
        raise RuntimeError("engine down")

    return Starlette(routes=[Route("/inner", _boom)])


def test_circuit_breaker_returns_503_and_opens():
    counter = {"calls": 0}
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=60.0, name="test")
    c = TestClient(
        build_app(
            mcp_app=_broken_mcp_app(counter), token="", host="127.0.0.1", breaker=breaker
        )
    )
    # до порога движок вызывается, 5xx/exception → 503 (fallback)
    assert c.get("/mcp/inner").status_code == 503
    assert counter["calls"] == 1
    # 2-й промах достигает порога → OPEN
    assert c.get("/mcp/inner").status_code == 503
    assert counter["calls"] == 2
    # OPEN: движок БОЛЬШЕ не вызывается (short-circuit), 503
    assert c.get("/mcp/inner").status_code == 503
    assert counter["calls"] == 2
    assert breaker.get_state()["state"] == "open"
    # /healthz не под circuit breaker
    assert c.get("/healthz").status_code == 200


def test_circuit_breaker_half_open_recovery():
    counter = {"calls": 0}
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.1, name="test")
    c = TestClient(
        build_app(
            mcp_app=_broken_mcp_app(counter), token="", host="127.0.0.1", breaker=breaker
        )
    )
    assert c.get("/mcp/inner").status_code == 503  # failure → OPEN
    assert c.get("/mcp/inner").status_code == 503  # OPEN bypass
    assert counter["calls"] == 1

    time.sleep(0.12)  # recovery_timeout истёк → HALF_OPEN на следующем запросе

    async def _ok(request):
        counter["calls"] += 1
        return JSONResponse({"ok": True})

    healed = Starlette(routes=[Route("/inner", _ok)])
    c2 = TestClient(
        build_app(mcp_app=healed, token="", host="127.0.0.1", breaker=breaker)
    )
    assert c2.get("/mcp/inner").status_code == 200
    assert counter["calls"] == 2  # пробный запрос дошёл до движка
    assert breaker.get_state()["state"] == "closed"


def test_circuit_breaker_passthrough_when_healthy():
    counter = {"calls": 0}

    async def _echo(request):
        counter["calls"] += 1
        return JSONResponse({"ok": True})

    c = TestClient(
        build_app(
            mcp_app=Starlette(routes=[Route("/inner", _echo)]),
            token="",
            host="127.0.0.1",
        )
    )
    assert c.get("/mcp/inner").status_code == 200
    assert counter["calls"] == 1
    assert c.get("/healthz").status_code == 200
