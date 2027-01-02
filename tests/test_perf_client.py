"""tests/test_perf_client.py — the HTTP client for the headless-browser sidecar."""

import json

import httpx
import pytest

from app.monitoring.perf_client import MeasureResult, PerfClient, PerfClientError

APP = "http://app:8000"
SIDECAR = "http://perf-browser:8001"


def _client(handler, *, app=APP, sidecar=SIDECAR):
    return PerfClient(sidecar, app, timeout_seconds=5.0, transport=httpx.MockTransport(handler))


async def test_measure_returns_playing_time():
    def handler(request):
        assert str(request.url) == f"{SIDECAR}/measure"
        payload = json.loads(request.content)
        assert payload["audio_url"] == f"{APP}/audio/abcdefghijk?t=token"
        assert payload["timeout_ms"] == 30000
        return httpx.Response(
            200,
            json={
                "ok": True,
                "playing_ms": 812.5,
                "received_at": 1000.25,
                "playing_at": 1001.0625,
                "current_time": 0.18,
                "events": ["loadedmetadata", "canplay", "playing"],
            },
        )

    result = await _client(handler).measure(
        f"{APP}/audio/abcdefghijk?t=token", timeout_ms=30000
    )

    assert isinstance(result, MeasureResult)
    assert result.ok is True
    assert result.playing_ms == pytest.approx(812.5)
    assert result.received_at == pytest.approx(1000.25)
    assert result.playing_at == pytest.approx(1001.0625)
    assert result.current_time == pytest.approx(0.18)
    assert "playing" in result.events


async def test_foreign_host_is_rejected_before_any_request():
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("request must not be sent")

    with pytest.raises(PerfClientError):
        await _client(handler).measure("http://evil.example/audio/x?t=1", timeout_ms=1000)


async def test_http_error_becomes_a_result_not_an_exception():
    def handler(request):
        return httpx.Response(500, text="boom")

    result = await _client(handler).measure(f"{APP}/audio/x?t=1", timeout_ms=1000)

    assert result.ok is False
    assert result.error == "http_500"
    assert result.playing_ms is None


async def test_timeout_is_reported():
    def handler(request):
        raise httpx.ReadTimeout("too slow", request=request)

    result = await _client(handler).measure(f"{APP}/audio/x?t=1", timeout_ms=1000)

    assert result.ok is False
    assert result.error == "timeout"


async def test_broken_json_is_reported():
    def handler(request):
        return httpx.Response(200, text="not json")

    result = await _client(handler).measure(f"{APP}/audio/x?t=1", timeout_ms=1000)

    assert result.ok is False
    assert result.error == "bad_response"


async def test_sidecar_error_payload_is_preserved():
    def handler(request):
        return httpx.Response(200, json={"ok": False, "error": "media_error"})

    result = await _client(handler).measure(f"{APP}/audio/x?t=1", timeout_ms=1000)

    assert result.ok is False
    assert result.error == "media_error"


async def test_missing_playing_time_is_not_success():
    def handler(request):
        return httpx.Response(200, json={"ok": True})

    result = await _client(handler).measure(f"{APP}/audio/x?t=1", timeout_ms=1000)

    assert result.ok is False
    assert result.error == "bad_response"


async def test_health_probe():
    def handler(request):
        assert str(request.url) == f"{SIDECAR}/healthz"
        return httpx.Response(200, json={"ok": True})

    assert await _client(handler).health() is True


async def test_health_probe_failure_is_false():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    assert await _client(handler).health() is False


def test_empty_base_url_means_unconfigured():
    client = PerfClient("", APP)

    assert client.configured is False


def test_app_url_with_other_port_is_rejected():
    client = PerfClient(SIDECAR, APP)

    assert client._allowed("http://app:9999/audio/x") is False
    assert client._allowed(f"{APP}/audio/x") is True
