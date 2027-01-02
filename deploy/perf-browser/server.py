"""
deploy/perf-browser/server.py — headless Chromium that reports when audio starts.

The app resolves a stream URL, signs a short-lived ``/audio`` link and asks this
service to play it.  We measure the time from receiving the request to the
moment the media element has actually started advancing (``playing`` event and
``currentTime > 0``), which is the closest observable equivalent of "the user
hears sound".

The service is internal-only: it is published with ``expose`` and never with a
``ports`` mapping, and it refuses any URL outside ``PERF_APP_INTERNAL_URL`` so a
caller cannot use the browser as an SSRF proxy.

Playwright's sync API is not thread-safe, so one dedicated worker thread owns
the browser and serves jobs from a queue.  HTTP handlers stay free to answer
``/healthz`` while a track is being measured.

Only the standard library is used here; Playwright is the one dependency.
"""

from __future__ import annotations

import html
import json
import os
import queue
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

PORT = int(os.getenv("PERF_BROWSER_PORT", "8001"))
APP_INTERNAL_URL = os.getenv("PERF_APP_INTERNAL_URL", "http://app:8000").rstrip("/")
MAX_BODY_BYTES = 8 * 1024
MAX_TIMEOUT_MS = 180_000
WORKER_GRACE_SECONDS = 15.0

CHROMIUM_ARGS = [
    "--autoplay-policy=no-user-gesture-required",
    "--mute-audio",
    "--disable-dev-shm-usage",
    "--no-sandbox",
    # Headless pages are treated as occluded/background; without these Chromium
    # throttles media loading and the measurement stalls or times out.
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
]

PAGE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>perf</title></head>
<body><audio id="a" autoplay preload="auto" src="{src}"></audio></body></html>
"""

# Resolves when the media element is really playing: the ``playing`` event fires
# and ``currentTime`` has advanced.  Headless Chromium has no audio device, so
# the polling branch is what actually proves the media pipeline is running.
MEASURE_JS = """
async ({timeout}) => {
  const audio = document.getElementById('a');
  const events = [];
  const seen = new Set();
  const record = (name) => { if (!seen.has(name)) { seen.add(name); events.push(name); } };
  ['loadstart', 'loadedmetadata', 'canplay', 'playing', 'progress', 'stalled', 'waiting', 'error']
    .forEach((name) => audio.addEventListener(name, () => record(name)));

  const started = () => audio.currentTime > 0;
  audio.play().catch(() => {});

  const outcome = await new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearInterval(poll);
      clearTimeout(timer);
      audio.removeEventListener('playing', onPlaying);
      audio.removeEventListener('error', onError);
      resolve(value);
    };
    const onPlaying = () => { if (started()) finish('ok'); };
    const onError = () => finish('error');
    const poll = setInterval(() => { if (started()) finish('ok'); }, 25);
    const timer = setTimeout(() => finish('timeout'), timeout);
    audio.addEventListener('playing', onPlaying);
    audio.addEventListener('error', onError);
  });

  return {
    outcome,
    currentTime: audio.currentTime,
    paused: audio.paused,
    events,
    mediaError: audio.error ? audio.error.code : null,
  };
}
"""

_jobs: "queue.Queue[Optional[Tuple[str, int, Future]]]" = queue.Queue()
_worker_started = False
_worker_lock = threading.Lock()


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _allowed(url: str) -> bool:
    try:
        candidate = urlsplit(url)
        allowed = urlsplit(APP_INTERNAL_URL)
    except ValueError:
        return False
    if candidate.scheme not in ("http", "https") or not allowed.hostname:
        return False
    return (
        candidate.scheme == allowed.scheme
        and candidate.hostname == allowed.hostname
        and (candidate.port or _default_port(candidate.scheme))
        == (allowed.port or _default_port(allowed.scheme))
    )


def _worker() -> None:
    """Own Playwright and Chromium for the process lifetime."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=CHROMIUM_ARGS)
        page = browser.new_page()
        while True:
            job = _jobs.get()
            if job is None:
                break
            audio_url, timeout_ms, future = job
            try:
                page.bring_to_front()
                # A real http origin instead of about:blank: some Chromium media
                # paths behave differently for opaque origins.
                page.goto(
                    f"http://127.0.0.1:{PORT}/page?src={quote(audio_url, safe='')}",
                    wait_until="domcontentloaded",
                )
                result = page.evaluate(MEASURE_JS, {"timeout": timeout_ms})
                future.set_result(result)
            except Exception as exc:  # noqa: BLE001 - report to the caller
                future.set_exception(exc)
        try:
            browser.close()
        except Exception:  # noqa: BLE001
            pass


def _ensure_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        thread = threading.Thread(target=_worker, name="perf-browser", daemon=True)
        thread.start()
        _worker_started = True


def _measure(audio_url: str, timeout_ms: int) -> Tuple[Dict[str, Any], float]:
    """Queue one measurement and return (browser result, playing_at wall clock)."""
    _ensure_worker()
    future: Future = Future()
    _jobs.put((audio_url, timeout_ms, future))
    result = future.result(timeout=timeout_ms / 1000.0 + WORKER_GRACE_SECONDS)
    return result, time.time()


class Handler(BaseHTTPRequestHandler):
    server_version = "lammot-perf-browser/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        # Never log the signed audio URL: only status lines reach this.
        print(f"perf-browser: {fmt % args}", flush=True)

    def _send(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz":
            self._send(200, {"ok": True})
            return
        if parsed.path == "/page":
            src = (parse_qs(parsed.query).get("src") or [""])[0]
            if not _allowed(src):
                self._send(403, {"ok": False, "error": "forbidden_url"})
                return
            body = PAGE_HTML.format(src=html.escape(src, quote=True)).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/measure":
            self._send(404, {"ok": False, "error": "not_found"})
            return
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            self._send(400, {"ok": False, "error": "bad_length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send(400, {"ok": False, "error": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self._send(400, {"ok": False, "error": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"ok": False, "error": "bad_json"})
            return

        audio_url = str(payload.get("audio_url") or "")
        try:
            timeout_ms = int(payload.get("timeout_ms") or 45_000)
        except (TypeError, ValueError):
            self._send(400, {"ok": False, "error": "bad_timeout"})
            return
        timeout_ms = max(1000, min(MAX_TIMEOUT_MS, timeout_ms))

        if not _allowed(audio_url):
            self._send(403, {"ok": False, "error": "forbidden_url"})
            return

        received_at = time.time()
        try:
            result, playing_at = _measure(audio_url, timeout_ms)
        except Exception as exc:  # noqa: BLE001 - report, never crash the server
            self._send(500, {"ok": False, "error": f"browser_error:{type(exc).__name__}"})
            return

        outcome = result.get("outcome")
        response: Dict[str, Any] = {
            "ok": outcome == "ok",
            "current_time": float(result.get("currentTime") or 0.0),
            "events": list(result.get("events") or []),
            "received_at": received_at,
            "playing_at": playing_at,
        }
        if outcome == "ok":
            response["playing_ms"] = (playing_at - received_at) * 1000.0
        elif outcome == "timeout":
            response["error"] = "playing_timeout"
        else:
            response["error"] = "media_error"
            if result.get("mediaError"):
                response["media_error_code"] = result["mediaError"]
        self._send(200, response)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"perf-browser listening on :{PORT}, app={APP_INTERNAL_URL}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _jobs.put(None)


if __name__ == "__main__":
    main()
