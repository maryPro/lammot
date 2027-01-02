"""
deploy/perf-browser/spike.py — does headless Chromium really play media here?

The launch test counts a track as started only when ``currentTime`` advances.
This script proves that the container's Chromium does that, without the app,
without YouTube and without network: it plays one second of silence from a
``data:`` URI and prints the result.

    docker run --rm -v "$PWD/deploy/perf-browser:/src:ro" \
        lammot-perf-browser python /src/spike.py

Exit code 0 means the measurement is meaningful; 1 means ``playing`` never
advanced and the test would report «Браузер не начал воспроизведение».
"""

from __future__ import annotations

import base64
import json
import struct
import sys

ARGS = [
    "--autoplay-policy=no-user-gesture-required",
    "--mute-audio",
    "--disable-dev-shm-usage",
    "--no-sandbox",
]

JS = """
async () => {
  const audio = document.getElementById('a');
  const events = [];
  const seen = new Set();
  const record = (name) => { if (!seen.has(name)) { seen.add(name); events.push(name); } };
  ['loadstart', 'loadedmetadata', 'canplay', 'playing', 'error']
    .forEach((name) => audio.addEventListener(name, () => record(name)));
  audio.play().catch(() => {});
  const started = performance.now();
  while (audio.currentTime <= 0 && performance.now() - started < 5000) {
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  return {
    currentTime: audio.currentTime,
    paused: audio.paused,
    events,
    mediaError: audio.error ? audio.error.code : null,
    waitedMs: performance.now() - started,
  };
}
"""


def silent_wav(seconds: int = 1, rate: int = 8000) -> str:
    samples = b"\x00\x00" * (rate * seconds)
    header = b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(samples))
    return base64.b64encode(header + samples).decode("ascii")


def main() -> int:
    from playwright.sync_api import sync_playwright

    source = "data:audio/wav;base64," + silent_wav()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=ARGS)
        try:
            page = browser.new_page()
            page.set_content(
                '<audio id="a" autoplay preload="auto" src="%s"></audio>' % source
            )
            result = page.evaluate(JS)
        finally:
            browser.close()

    print(json.dumps(result, ensure_ascii=False))
    ok = float(result.get("currentTime") or 0.0) > 0.0
    print("OK: currentTime идёт, замер имеет смысл" if ok else "FAIL: currentTime не сдвинулся")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
