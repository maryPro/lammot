"""
tests/test_webview_smoke.py — the main user scenario end to end:
search a track, tap the first result, wait for the resolve and for audio.

It drives a real Chromium against a running Lammot server (local or prod) with
a signed Telegram initData for a synthetic user, so the whole chain is real:
/api/search → tap → /api/stream → yt-dlp resolve → /audio relay → <audio>.

Chromium is NOT the Telegram WebView. Autoplay, iOS duration doubling and the
player rendering inside the WebView are covered only by the manual checklist
in docs/smoke-test.md.

Marked `integration`: it hits YouTube and needs a running server, so it is
excluded from `pytest -m "not integration"`.

Run it with:

    pip install -r requirements-e2e.txt
    python -m playwright install chromium
    E2E_BOT_TOKEN=<token of the target bot> E2E_URL=http://127.0.0.1:8000 \
        pytest -m integration tests/test_webview_smoke.py -v

Only run it against the VPS when you accept that the synthetic user
(E2E_USER_ID, default 900000001) gets a users row plus search/play history.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.parse

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("E2E_URL", "http://127.0.0.1:8000").rstrip("/")
BOT_TOKEN = os.getenv("E2E_BOT_TOKEN", "").strip()
QUERY = os.getenv("E2E_QUERY", "Земфира")
USER_ID = int(os.getenv("E2E_USER_ID", "900000001"))
TIMEOUT_MS = int(os.getenv("E2E_TIMEOUT", "90")) * 1000

# Minimal window.Telegram.WebApp: only the members frontend/app.js touches.
# It replaces https://telegram.org/js/telegram-web-app.js, which otherwise
# overwrites window.Telegram with an empty initData outside Telegram.
WEBAPP_STUB = """
(() => {
  const initData = %s;
  const user = %s;
  window.Telegram = { WebApp: {
    initData,
    initDataUnsafe: { user },
    ready() {},
    expand() {},
    disableVerticalSwipes() {},
    isVersionAtLeast() { return true; },
    setHeaderColor() {},
    setBackgroundColor() {},
    setBottomBarColor() {},
    openTelegramLink(url) { window.open(url, '_blank'); },
    showConfirm(_message, cb) { if (cb) cb(true); },
    BackButton: { show() {}, hide() {}, onClick() {} },
    HapticFeedback: { impactOccurred() {}, notificationOccurred() {} },
  } };
})();
"""

TELEGRAM_SDK = "**/telegram-web-app.js"


def _init_data(bot_token: str, user: dict) -> str:
    """Signed Telegram initData, same algorithm as app/auth.py verifies."""
    data = {
        "auth_date": str(int(time.time())),
        "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(data)


def test_search_tap_first_result_and_play():
    if not BOT_TOKEN:
        pytest.skip("set E2E_BOT_TOKEN (bot token of the target server) to run this smoke test")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    user = {"id": USER_ID, "first_name": "Smoke", "username": "lammot_smoke"}
    stub = WEBAPP_STUB % (json.dumps(_init_data(BOT_TOKEN, user)), json.dumps(user))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"],
        )
        context = browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
        )
        page = context.new_page()
        page.route(
            TELEGRAM_SDK,
            lambda route: route.fulfill(
                status=200, content_type="application/javascript", body=stub
            ),
        )
        console_errors: list[str] = []
        stream_status: list[int] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on(
            "response",
            lambda resp: stream_status.append(resp.status) if "/api/stream" in resp.url else None,
        )

        try:
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            page.wait_for_selector("#search-input:not([disabled])", timeout=TIMEOUT_MS)

            page.fill("#search-input", QUERY)
            page.press("#search-input", "Enter")
            page.wait_for_selector(".track-list .track", timeout=TIMEOUT_MS)

            first = page.locator(".track-list .track").first
            title = first.locator(".track-title").inner_text()
            first.locator(".track-play").click()

            page.wait_for_function(
                """() => {
                    const a = document.getElementById('audio');
                    return !!a && !a.paused && a.currentTime > 1 && a.readyState >= 2;
                }""",
                timeout=TIMEOUT_MS,
            )
            advanced = page.evaluate(
                """() => new Promise((resolve) => {
                    const a = document.getElementById('audio');
                    const from = a.currentTime;
                    setTimeout(() => resolve(a.currentTime - from), 1500);
                })"""
            )
        except Exception as exc:
            detail = f"stream={stream_status} console={console_errors[-5:]}"
            raise AssertionError(
                f"search→tap→play failed against {BASE_URL}: {exc}; {detail}"
            ) from exc
        finally:
            context.close()
            browser.close()

    assert any(status == 200 for status in stream_status), f"/api/stream statuses: {stream_status}"
    assert advanced > 0.5, f"audio did not advance after 1.5 s on {title!r}: +{advanced:.2f} s"
