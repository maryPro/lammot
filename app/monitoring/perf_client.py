"""
app/monitoring/perf_client.py — HTTP client for the ``perf-browser`` sidecar.

The sidecar owns a headless Chromium that loads the real ``/audio`` relay in a
minimal page and reports when the media element actually started playing.  This
module is the only place the app talks to it.

Two safety rules:

* the sidecar is internal-only, so the URL we hand it must point at our own
  ``/audio`` endpoint — a compromised or confused caller cannot turn the
  browser into an SSRF proxy;
* every transport failure becomes a ``MeasureResult`` with ``ok=False`` and a
  short machine-readable reason, never an exception into the test run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT_SECONDS = 50.0
ERROR_UNAVAILABLE = "perf_env_unavailable"
ERROR_TIMEOUT = "timeout"
ERROR_BAD_RESPONSE = "bad_response"


class PerfClientError(Exception):
    """Configuration or argument error: the request was never sent."""


@dataclass(frozen=True)
class MeasureResult:
    ok: bool
    playing_ms: Optional[float] = None
    received_at: Optional[float] = None
    playing_at: Optional[float] = None
    current_time: Optional[float] = None
    events: Tuple[str, ...] = field(default_factory=tuple)
    error: Optional[str] = None
    media_error_code: Optional[int] = None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class PerfClient:
    def __init__(
        self,
        base_url: str,
        app_internal_url: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.app_internal_url = (app_internal_url or "").strip().rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.app_internal_url)

    def _allowed(self, url: str) -> bool:
        """Only our own /audio endpoint may be handed to the browser."""
        try:
            candidate = urlsplit(url)
            allowed = urlsplit(self.app_internal_url)
        except ValueError:
            return False
        if candidate.scheme not in ("http", "https"):
            return False
        if not allowed.hostname:
            return False
        return (
            candidate.scheme == allowed.scheme
            and candidate.hostname == allowed.hostname
            and (candidate.port or _default_port(candidate.scheme))
            == (allowed.port or _default_port(allowed.scheme))
        )

    def _http(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        return httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self._transport,
            follow_redirects=False,
        )

    async def measure(self, audio_url: str, *, timeout_ms: int) -> MeasureResult:
        if not self.configured:
            raise PerfClientError("perf-browser не настроен")
        if not self._allowed(audio_url):
            raise PerfClientError("audio_url вне разрешённого хоста")

        owned = self._client is None
        client = self._http()
        try:
            response = await client.post(
                f"{self.base_url}/measure",
                json={"audio_url": audio_url, "timeout_ms": int(timeout_ms)},
                timeout=(self.timeout_seconds, self.timeout_seconds),
            )
        except httpx.TimeoutException:
            return MeasureResult(ok=False, error=ERROR_TIMEOUT)
        except httpx.HTTPError:
            return MeasureResult(ok=False, error=ERROR_UNAVAILABLE)
        finally:
            if owned:
                await client.aclose()

        if response.status_code != 200:
            return MeasureResult(ok=False, error=f"http_{response.status_code}")
        try:
            payload: Mapping[str, Any] = response.json()
        except ValueError:
            return MeasureResult(ok=False, error=ERROR_BAD_RESPONSE)
        if not isinstance(payload, Mapping):
            return MeasureResult(ok=False, error=ERROR_BAD_RESPONSE)

        ok = payload.get("ok") is True
        playing_ms = _number(payload.get("playing_ms"))
        error = payload.get("error")
        if ok and playing_ms is None:
            return MeasureResult(ok=False, error=ERROR_BAD_RESPONSE)

        events: Sequence[Any] = payload.get("events") or ()
        media_error_code = payload.get("media_error_code")
        return MeasureResult(
            ok=ok,
            playing_ms=playing_ms,
            received_at=_number(payload.get("received_at")),
            playing_at=_number(payload.get("playing_at")),
            current_time=_number(payload.get("current_time")),
            events=tuple(str(item) for item in events if item),
            error=None if ok else str(error or "media_error"),
            media_error_code=(
                int(media_error_code)
                if isinstance(media_error_code, (int, float))
                and not isinstance(media_error_code, bool)
                else None
            ),
        )

    async def health(self) -> bool:
        if not self.base_url:
            return False
        owned = self._client is None
        client = self._http()
        try:
            response = await client.get(f"{self.base_url}/healthz")
            return response.status_code == 200
        except httpx.HTTPError:
            return False
        finally:
            if owned:
                await client.aclose()


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80
