"""tests/test_monitoring_health.py — probes, readiness and the /readyz route."""

import httpx

from app.monitoring import health


async def test_readiness_ok(temp_db):
    result = await health.readiness()
    assert result["ok"] is True
    assert result["db"] == "ok"


async def test_readiness_missing_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "absent.db"))
    result = await health.readiness()
    assert result["ok"] is False
    assert result["db"] == "error"


async def test_probe_healthz_ok():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    )
    try:
        ok, elapsed_ms = await health.probe_healthz(client, "http://test/healthz")
    finally:
        await client.aclose()
    assert ok is True
    assert elapsed_ms >= 0


async def test_probe_healthz_failure():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    )
    try:
        ok, _ = await health.probe_healthz(client, "http://test/healthz")
    finally:
        await client.aclose()
    assert ok is False


async def test_get_me_is_cached():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        assert "bot" in str(request.url)
        return httpx.Response(200, json={"ok": True, "result": {"username": "lammot_bot"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    health.reset_cache()
    try:
        assert await health.get_me_cached(client, "test-token") == "lammot_bot"
        assert await health.get_me_cached(client, "test-token") == "lammot_bot"
    finally:
        await client.aclose()
    assert len(calls) == 1


async def test_canary_freshness_from_resolver():
    from app import resolver

    resolver.set_status("ok", reason="canary_ok")
    age, status_value = health.canary_freshness()
    assert age is not None and age >= 0
    assert status_value == "ok"


def test_readyz_route_registered():
    from app.main import app

    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/readyz" in paths
    assert "/healthz" in paths
