# LammotBot — Architecture

**Telegram Mini App Music Player**
Version: 1.6 | Stack: Python + FastAPI + SQLite + HTML/CSS/JS | Deploy: Docker Compose + Caddy on a VPS

Last verified against: `main @ 9d7a776` (2026-11-21)
Project status: [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md)

---

## 1. System Overview

```
User (Telegram) → Mini App (HTML/CSS/JS)
                     │  search, history, favorites, playlists
                     ▼
                FastAPI backend ─┬→ ytmusicapi (search, radio)
                     ▲           ├→ yt-dlp + Deno (resolve CDN URL)
                     │           ├→ SQLite (favorites, history, playlists)
                     │           └→ SearchPrefetcher (top search results)
                     │
      /audio relay   │  ← googlevideo CDN
      (Range)        └──────────────────────────────
```

The server **never stores audio files**. It resolves a CDN URL with yt-dlp and
relays the bytes to the browser, which plays them with the HTML5 `<audio>` tag.

**Why a relay and not the CDN URL directly:** a googlevideo URL only works from
the IP address that resolved it. In production that is the server, not the
user's phone, so the browser would get 403. The relay costs egress traffic
(~5 MB per song) but is the only reliable option.

Key behaviors spread across backend and client:

- **Songs and Extended search** — `app/search.py` exposes two entry points.
  `search_songs()` calls ytmusicapi with `filter="songs"` and stays the default.
  `search_videos()` calls it with `filter="videos"` for the opt-in Extended tab:
  it asks for up to 25 raw results, then keeps only items with an 11-character
  id, a known duration inside 45–900 s, and no live/upcoming flag. Exactly
  15:00 is included; unknown durations are dropped. Video results carry
  `"kind": "video"` and `artist_id: null`; song results may omit `kind` and the
  client treats a missing `kind` as a song. A malformed item is skipped, but
  upstream ytmusicapi errors propagate so `/api/search` can answer 502.
- **Artists, artist pages and albums** — `app/artist.py` wraps three more
  ytmusicapi calls: `search_artists()` (`filter="artists"`, up to 5 cards),
  `get_artist_page()` (Popular, Albums, Singles and EPs) and
  `get_album_page()` (album header + ordered tracks). The Songs tab now issues
  `/api/search` and `/api/artists` in parallel with one abort controller; an
  artist failure only hides the shelf and never fails the song results.
  Malformed pages become 404, upstream failures 502, and every response is
  cached in-process (5 min / 15 min / 1 h).
- **Background prefetch of search results** — after `/api/search` answers,
  `app/prefetch.py` resolves the top 3 results in the background so a tap hits
  a warm resolver cache. A newer search from the same user supersedes older
  queued prefetches. The Mini App calls `/api/search` only on explicit submit
  (Enter or the keyboard Search action); typing alone does not trigger search
  or prefetch. With `SEARCH_PREFETCH_PARALLEL=1` the top results are warmed by
  three concurrent workers (no settle window), each with its own extraction
  slot, while one resolve/extract slot stays reserved for a user tap.
- **Client-side prefetch of the next queue track** — the frontend asks for the
  next track's stream about 15 seconds before the current one ends.
- **Opus/AAC selection on the client** — `frontend/audio-format.js` chooses the
  format. iOS/iPadOS always gets `aac`; other platforms get Opus only when
  `canPlayType('audio/webm; codecs="opus"')` answers `"probably"`. A failed
  Opus stream is retried once as AAC.
- **iOS duration normalization** — `frontend/player-time.js` treats track
  metadata duration as authoritative and ignores the roughly doubled media
  duration some iOS webviews report. It also forces the track end when the
  element keeps playing through the phantom tail.
- **`/audio` relay** — forwards CDN bytes with `Range` support so seeking works,
  and re-resolves once when the CDN answers 403/410.

---

## 2. Project Structure

```
lammot/
├── app/
│   ├── main.py          # FastAPI app: API routes, audio relay, webhook, security headers,
│   │                    #   canary loop, rate limiters, search prefetch wiring
│   ├── auth.py          # Telegram initData verification, signed audio links
│   ├── bot.py           # Bot API: setWebhook, menu button, /start reply, /cookies parsing
│   ├── search.py        # ytmusicapi search: official songs + Extended videos
│   ├── artist.py        # ytmusicapi artist search, artist pages, album pages + TTL cache
│   ├── resolver.py      # yt-dlp stream resolver: format choice, gate race, cookies,
│   │                    #   concurrency limits, resolver state
│   ├── cache.py         # In-memory TTL cache for stream URLs and headers
│   ├── prefetch.py      # Background worker that warms the top search results
│   ├── radio.py         # Infinite radio queue algorithm
│   ├── migration.py     # SQLite backup/verify CLI for volume moves (WAL-safe)
│   ├── database.py      # SQLite async operations, schema, retention
│   └── monitoring/      # /status: checks (PASS/WARNING/FAIL/UNKNOWN), JSONL history,
│                        #   formatter, owner-only handlers; never imports app.main
├── frontend/
│   ├── index.html       # App shell, mini-player, full-screen player, sheet, toast
│   ├── style.css        # Design tokens, themes, accents, wallpaper, layout
│   ├── app.js           # All UI logic: search, screens, player, queue, MediaSession
│   ├── audio-format.js  # Pure Opus/AAC choice, loaded before app.js
│   ├── search-query.js  # Pure submit rules (explicit-submit search)
│   ├── search-tabs.js   # Pure Songs/Extended tab rules
│   ├── artist-view.js   # Pure artist/album view models, loaded before app.js
│   ├── trim-range.js    # Pure trim math: clamping, progress, seek, end detection
│   └── player-time.js   # Pure duration/progress helpers (iOS normalization)
├── tests/
│   ├── conftest.py
│   ├── test_api.py
│   ├── test_artist.py
│   ├── test_artist_view.py        # Runs tests/js/artist-view.test.js + source checks
│   ├── test_auth.py
│   ├── test_bot.py
│   ├── test_database.py
│   ├── test_migration.py
│   ├── test_radio.py
│   ├── test_resolver.py
│   ├── test_search.py           # integration marker (real YouTube)
│   ├── test_search_videos.py
│   ├── test_search_tabs.py      # Runs tests/js/search-tabs.test.js through Node
│   ├── test_search_prefetch.py
│   ├── test_audio_format.py     # Runs audio-format.test.js through Node
│   ├── test_trim_range.py       # Runs tests/js/trim-range.test.js through Node
│   ├── test_webview_smoke.py    # integration: Chromium search→tap→play (docs/smoke-test.md)
│   ├── audio-format.test.js
│   └── js/player-time.test.js
├── docs/
│   ├── bugfix-workflow.md       # Bugfix process and branch rules
│   ├── playback-flow.md         # Playback path and first-sound latency map (Russian)
│   ├── smoke-test.md            # Manual search→tap→play checklist for Telegram WebView
│   └── PROJECT_STATUS.md        # Living status journal
├── .github/workflows/tests.yml  # CI: pytest -m "not integration" + node --test
├── Dockerfile                   # Python 3.12 + Deno, non-root user
├── docker-entrypoint.sh         # Hands the data dir to the app user, starts uvicorn
├── docker-compose.yml           # app + caddy, ./data:/data, mem_limit, healthcheck
├── Caddyfile                    # TLS for {$DOMAIN}, streaming without buffering
├── deploy/
│   ├── deploy.sh                # fetch origin/main, build, up -d, healthcheck
│   ├── ops-collector.sh         # host cron: one ops sample per minute into data/ops
│   └── backup.sh                # WAL-safe DB snapshot + cookies, cron-driven
├── requirements.txt             # runtime
├── requirements-dev.txt         # runtime + pytest
├── requirements-e2e.txt         # + playwright for the WebView smoke test
├── .env.example                 # all settings, documented (real .env is never committed)
├── ARCHITECTURE.md
└── UI_SPEC.md
```

`app/migration.py` is a CLI (`python -m app.migration`) that uses the SQLite
backup API, so it captures rows still in the WAL file. `deploy/backup.sh` runs
it inside the running container.

---

## 3. Stream Resolver (`app/resolver.py`)

Converts a YouTube `video_id` into a playable audio stream. Blocking yt-dlp
calls run in the FastAPI thread pool; the resolver itself is synchronous.

### Format choice

`get_stream_url(video_id, prefer="opus", ...)` validates the id and keeps a
separate cache entry per format:

- `prefer="opus"`: itag **251** (WebM/Opus, ~160 kbps), then itag **140**
  (M4A/AAC, ~128 kbps).
- `prefer="aac"`: itag **140** first, then itag **251**.
- itag **18** (muxed 360p MP4/AAC) is a gate-free fallback. When the audio-only
  stream is behind a pre-roll gate and itag 18 is usable at least 0.5 s sooner
  (`_GATE_SWITCH_MIN_SAVING`, env `YTDLP_GATE_SWITCH_MIN_SAVING`), the resolver
  returns itag 18 instead.

The client picks the requested format (see `frontend/audio-format.js`) and
passes it as `?format=opus|aac`.

### Extraction and pre-roll gates

YouTube assigns a pre-roll gate per player response and exposes it as
`available_at`; the CDN answers 403 before that moment. The resolver:

- `_resolve_tap()` is the interactive path. It races the fast `web,default`
  set with `("default",)` and `("web_embedded", "default")` as fallbacks.
  At most two client sets are extracted at once so the race fits the VPS
  extraction budget; the remaining sets start only when the active pair has no
  usable format. `web` contributes the muxed itag 18 that is usually gate-free;
  `default` supplies audio-only 251/140. Every set must include `default`:
  since the 2026.10 YouTube changes, standalone `web` and `web_embedded`
  return only muxed/SABR formats and fail with `Requested format is not
  available`. yt-dlp downloads the player once per extraction and solves all
  n/sig challenges in one Deno process. Format ids with an audio-track suffix
  (`251-0`) are matched by their leading itag. `YTDLP_PLAYER_CLIENTS`
  overrides the fast set (recommended `web,default`); `default` is appended
  when the override omits it. After a player-client spike, an ad-free set can
  be put first through this same override.
- `_ydl_opts()` sets `format="all"` so yt-dlp does not run its own format
  selector, which fails when a client response contains only muxed/SABR
  formats. `_pick_format()` remains the only place that chooses 251 / 140 / 18.
- The preprocessed player analysis is cached in `YTDLP_CACHE_DIR` (yt-dlp's
  `_ENABLE_PREPROCESSED_PLAYER_CACHE`). The first track for a player version
  pays the full analysis; later tracks only solve the new n/sig challenge.
  `_cleanup_player_cache()` keeps the newest 3 player files (~4.4 MB each) so
  the volume cannot fill up.
- The first set that yields an ungated (or short-gated) format wins. A usable
  response with a gate above `_RACE_SETTLE_GATE_MS` (500 ms) waits up to
  `_RACE_SETTLE_MS` (env `YTDLP_RACE_SETTLE_MS`, default 250 ms) for a better
  response from the same race. A gated fast response does not delay the
  fallback retry; the race is capped by `_MAX_TAP_EXTRACT_WAIT` (12 s).
- If every set is gated, the earliest gate is waited for, bounded by
  `_MAX_TAP_GATE_WAIT` (5 s; observed gates are 4-5 s). When the audio-only
  streams are gated but the muxed itag 18 is not, the resolver intentionally
  uses itag 18 to start playback immediately.
- `_resolve_serial()` is the serial path used by the canary and cookie
  validation (`dedicated=True`): try the configured first-pass client(s)
  (`YTDLP_PLAYER_CLIENTS`, default `web,default`), then one fallback pass with
  `("web_embedded", "default")` when the first pass has no format usable within
  `_MAX_AVAILABILITY_WAIT` (2 s). Cookie validation stays on a cookie-capable
  client. `parallel=True` explicitly selects the tap race even with
  `dedicated=True`, which is how the five-track launch test measures the real
  interactive path; the canary keeps `parallel=None` (serial).
- `_wait_until_available()` sleeps for the remaining gate and returns the slept
  seconds. A gate longer than the allowed wait raises `TransientResolveError`,
  not `UnavailableError`, so the track is not negative-cached.
- **Gate-aware cache** — the URL cache also stores `{key}:gate` with the
  absolute `available_at` timestamp (same TTL as the URL; `invalidate()`
  removes it). A cache hit waits only `max(0, available_at - now)` and fails
  fast with `TransientResolveError` when the remainder exceeds
  `_MAX_TAP_GATE_WAIT`. `_resolve_prefetch()` caches a gated URL without
  waiting, and the search prefetcher skips CDN warm-up while that gate is in
  the future. `get_stream_url(..., timings=...)` fills `extract_ms`,
  `gate_ms`, `gate_remaining_ms`, `wait_ms` (semaphore + lock), `passes`,
  `itag`, `clients`, `outcome` for monitoring; `api_stream` records them in
  `stream` events.
- **Extraction options** — `YTDLP_PLAYER_SKIP` (e.g. `webpage,configs`) is
  passed to yt-dlp only when configured, and `YTDLP_PROXY` is passed to yt-dlp
  only for the optional geo experiment. `CDN_PROXY` creates a separate
  googlevideo HTTP client so `/audio` and `_warm_cdn` use the same egress
  without routing Telegram traffic through that proxy.

### Concurrency and state

- One `threading.Lock` per cache key, so concurrent `/api/stream` and `/audio`
  requests for the same track share one extraction.
- `_RESOLVE_SEMAPHORE` limits interactive resolves (default 2, or 4 when
  `SEARCH_PREFETCH_PARALLEL=1`; `YTDLP_RESOLVE_CONCURRENCY`).
- `_EXTRACT_SEMAPHORE` limits all yt-dlp extractions, including the serial
  canary and cookie validation (default 3, or 4 when
  `SEARCH_PREFETCH_PARALLEL=1`; `YTDLP_EXTRACT_CONCURRENCY`).
- `_EXTRACT_POOL` bounds background extraction threads.
- `_CANARY_SEMAPHORE` gives the canary its own single slot.
- `_PREFETCH_GUARD` allows at most one prefetch to occupy a resolve slot
  (three in parallel mode). Other prefetches wait without taking a slot, so a
  user tap is never queued behind background work.
- `_PREFETCH_EXTRACT_SEMAPHORE` gives prefetch its own extraction budget (one
  slot, or three in parallel mode) on top of the global cap.
- `YTDLP_MIN_RESOLVE_INTERVAL` optionally paces extractions.
- `app/main.py` keeps a shared `httpx.AsyncClient` and warms the CDN with a
  1-byte Range request after `/api/stream` answers.

### Cookies and bot checks

- `YTDLP_COOKIES_FILE` is the primary account; `YTDLP_RESERVE_COOKIES_FILE` is
  the reserve account.
- `_resolve_with_accounts()` tries the active account first. Only
  `BotCheckError` switches to the other file; transient network errors do not.
- A recent bot check gates fresh extractions for `_BOT_CHECK_COOLDOWN` (60 s).
  Cached URLs still play during the cooldown.
- Resolver state (`status`: `unknown|ok|bot_check|degraded`, `active_account`,
  `transition_seq`, `last_error_class`, `reason`) is in memory and exposed by
  `GET /health`. `transition_seq` lets `app/main.py` alert the owner only on
  meaningful state changes.

### Negative cache and canary

- `VideoUnavailableError` and `FormatUnavailableError` negative-cache the cache
  key for 1 hour (`_NEGATIVE_TTL`). `invalidate()` clears the URL, headers and
  negative marker after a CDN 403/410.
- `CANARY_VIDEO_IDS` (up to 5 ids, at least 60 s interval) are probed in the
  background by `_canary_loop()`. The canary updates resolver status and is
  also used to validate replacement cookies before they are installed.

### Prefetch mode

`get_stream_url(..., prefetch=True)` uses the sequential prefetch path and
starts with the same `web,default` fast set, so a warm-up normally costs one
extraction and reuses the preprocessed player cache. It enters
`_PREFETCH_GUARD` before taking a resolve slot. A tap starts its own
interactive request instead of joining a background warm-up, so the tap never
waits for queued prefetch work. Prefetch does not wait for a pre-roll gate: it
caches the URL immediately with its `available_at`, so a later tap waits only
the remaining gate.

---

## 4. Infinite Radio Algorithm (`app/radio.py`)

Source: `ytmusicapi.get_watch_playlist(videoId=...)`.

### Server-side queue post-processing

- **Seed exclusion** — the track already playing is never returned.
- **History exclusion** — `/api/radio` builds the exclusion list from the
  client's queue plus the user's last 50 played tracks (`RADIO_HISTORY`).
- **Client queue exclusion** — the client sends up to 50 `exclude` ids
  (`MAX_EXCLUDE`).
- **Diversity filter** — at most one track per artist in any 4 consecutive
  tracks (`_DIVERSITY_WINDOW = 3`, so the last 3 artists are checked).
- **Artist name** — `artists[0].name`, then `channel`, then `Unknown Artist`.
- **Video seeds** — `/api/radio?...&kind=video` accepts a video seed (any
  duration) and filters the queue to known durations of 45–900 s, skipping
  live/upcoming entries. The first pass keeps the diversity filter; if it
  returns fewer than `limit` tracks, a second pass fills the queue from the
  remaining tracks without the diversity filter. The seed itself still plays
  even when it is longer than 15 minutes.
- The default remains `kind=song`, which preserves the songs-only behavior
  without a second pass.

### Client-side behavior

- The client also excludes its last 20 local history entries when requesting
  radio.
- It resolves the next queue track about 15 seconds before the current track
  ends (`PREFETCH_SECONDS`).
- Search results use **radio mode**: the queue refills with similar songs.
- Favorites and playlists use **list mode**: next track in the list only, and
  playback stops after the last track.

---

## 5. API Endpoints (`app/main.py`)

The user id is **never** in the URL: it always comes from verified initData.
Success responses use the standard envelope `{"ok": true, "data": ...}`.
Tracks always have one shape:
`video_id, title, artist, artist_id, duration_seconds, thumbnail_url`.
`artist_id` is the YouTube Music artist browse id, or `null` when the source
has no artist channel (all Extended videos).

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/me` | ✓ | Current user + `share_base` URL for share links |
| `DELETE` | `/api/me?confirm=true` | ✓ | Delete all of the user's data (204) |
| `GET` | `/api/search?q=...&limit=10&format=opus\|aac&type=songs\|videos` | ✓ | Search songs (default) or Extended videos (rate limit 60/min). Video results are filtered to 45–900 s and carry `kind="video"`. `format` selects the prefetch warm-up format; `limit` is 1–25, default 10 |
| `GET` | `/api/artists?q=...&limit=3` | ✓ | Artist shelf cards `{browse_id, name, thumbnail_url}` (rate limit 60/min). `limit` is 1–5, default 3; empty result is `[]`; cached 5 min |
| `GET` | `/api/artists/{browse_id}` | ✓ | Artist page `{artist, popular[5], albums[10], singles[10]}`. Empty shelves are `[]`; malformed page 404; cached 15 min |
| `GET` | `/api/albums/{browse_id}` | ✓ | Album page `{album, tracks}` in release order; malformed page 404; cached 1 h |
| `GET` | `/api/stream/{video_id}?format=opus\|aac&prefetch=1` | ✓ | Resolve and return a signed `/audio/...` link (60/min). `prefetch=1` marks a background warm-up |
| `GET` | `/audio/{video_id}?t=...` | signed link | Audio relay with Range support (not in OpenAPI schema) |
| `GET` | `/api/radio/{video_id}?exclude=...&limit=5&kind=song\|video` | ✓ | Next radio tracks; up to 50 exclude ids, limit 1–20, default 5. `kind=video` filters the queue to 45–900 s videos |
| `GET` | `/api/favorites` | ✓ | User's favorites, newest first |
| `POST` | `/api/favorites` | ✓ | Add track `{video_id, title, artist, artist_id, duration_seconds, thumbnail_url}` |
| `DELETE` | `/api/favorites/{video_id}` | ✓ | Remove from favorites |
| `GET` | `/api/trims` | ✓ | All playback trims of the user: `[{video_id, start_seconds, end_seconds}]` |
| `PUT` | `/api/trims/{video_id}` | ✓ | Save `{start_seconds, end_seconds}` (null end = full track); rejects inverted or sub-1-second ranges |
| `DELETE` | `/api/trims/{video_id}` | ✓ | Remove a trim; returns `{removed}` |
| `GET` | `/api/history` | ✓ | `data` = `{searches: [string], played: [track]}`: last 10 distinct searches and last 20 plays |
| `POST` | `/api/history` | ✓ | `{kind: "search", query}` or `{kind: "play", track}` |
| `DELETE` | `/api/history?type=search\|play\|all` | ✓ | Clear history (204) |
| `GET` | `/api/playlists` | ✓ | User's playlists with track counts |
| `POST` | `/api/playlists` | ✓ | Create `{name}` (max 100 per user) |
| `GET` | `/api/playlists/shared/{share_token}` | public | Read-only shared playlist (no owner data) |
| `GET` | `/api/playlists/{playlist_id}` | ✓ | Playlist + tracks (404 if not yours) |
| `DELETE` | `/api/playlists/{playlist_id}` | ✓ | Delete playlist (204) |
| `POST` | `/api/playlists/{playlist_id}/tracks` | ✓ | Add track |
| `DELETE` | `/api/playlists/{playlist_id}/tracks/{video_id}` | ✓ | Remove track |
| `POST` | `/telegram/webhook` | secret header | Bot updates from Telegram |
| `GET` | `/healthz` | public | Liveness probe for docker compose |
| `GET` | `/readyz` | public | Readiness: database ping + resolver age; not used by the compose healthcheck |
| `GET` | `/health` | public | Last canary/resolver state (never resolves) |

The frontend is mounted last at `/` with `StaticFiles(html=True)`.

### Error contract

- Resolver failures from `/api/stream` use
  `{"ok": false, "detail": "...", "code": "..."}`:
  - `bot_check` → HTTP 503, "Music service is temporarily unavailable"
  - `unavailable` → HTTP 404, "This track is not available"
  - `upstream_error` → HTTP 502, "Stream service unavailable"
- The frontend maps `bot_check` to a friendly user message and treats other
  failures as skippable track errors.
- Rate limiting returns HTTP 429, invalid input HTTP 422, and failed auth
  HTTP 401.

### Authentication

- Header format: `Authorization: tma <initData>`
- HMAC-SHA256 checked with `hmac.compare_digest` (constant time)
- `auth_date` older than `INIT_DATA_MAX_AGE` (default 24 h) is rejected
- The app refuses to start without `BOT_TOKEN`
- Audio links: `<audio>` cannot send headers, so `/api/stream` returns a link
  signed with HMAC over video_id + format + user + expiry (6 h)
- Webhook: Telegram sends `X-Telegram-Bot-Api-Secret-Token`; the secret is
  derived from the bot token and checked in constant time
- All keys are derived from `BOT_TOKEN`; revoking the token in BotFather
  invalidates every link and the webhook secret

### Other protections

- Someone else's playlist returns 404 (same as a missing one)
- Content-Security-Policy, `nosniff`, `no-referrer`; `/api/*` is `no-store`
- httpx request logging is off, so the bot token (part of Bot API URLs) never reaches logs
- Upstream error details are logged, never sent to the client

---

## 6. Database Schema (`app/database.py`)

**SQLite** via `aiosqlite` (async). File path from `DATABASE_PATH` (in Docker:
`/data/lammot.db`, the host's `./data` bind mount). `PRAGMA foreign_keys = ON` is set on every
connection; WAL mode and the schema are set once in `init_db()`.

Retention: the newest 50 searches and 200 plays are kept per user; older rows
are deleted in the same transaction as the insert. Users can clear history or
delete all their data from Settings.

`init_db()` is idempotent. After creating missing tables it checks
`PRAGMA table_info(favorites)` and `PRAGMA table_info(playlist_tracks)` and
adds an `artist_id TEXT` column with `ALTER TABLE` only when it is absent, so
existing production databases migrate on startup and repeated starts are a
no-op. Old rows keep `artist_id = NULL` until the track is saved again.

```sql
CREATE TABLE users (
    telegram_user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL
        REFERENCES users(telegram_user_id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    duration INTEGER,              -- API maps this to duration_seconds
    thumbnail_url TEXT,
    artist_id TEXT,                -- NULL for tracks saved before this column existed
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(telegram_user_id, track_id)
);
CREATE INDEX idx_favorites_user ON favorites(telegram_user_id, id);

CREATE TABLE playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL
        REFERENCES users(telegram_user_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    share_token TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_playlists_user ON playlists(telegram_user_id, id);

CREATE TABLE playlist_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL
        REFERENCES playlists(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    duration INTEGER,
    thumbnail_url TEXT,
    artist_id TEXT,
    position INTEGER NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(playlist_id, track_id)
);

CREATE TABLE search_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL
        REFERENCES users(telegram_user_id) ON DELETE CASCADE,
    query TEXT NOT NULL,
    searched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_search_history_user ON search_history(telegram_user_id, id);

CREATE TABLE play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL
        REFERENCES users(telegram_user_id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    thumbnail_url TEXT,
    played_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_play_history_user ON play_history(telegram_user_id, id);

CREATE TABLE track_trims (
    telegram_user_id INTEGER NOT NULL
        REFERENCES users(telegram_user_id) ON DELETE CASCADE,
    video_id TEXT NOT NULL,
    start_seconds REAL NOT NULL DEFAULT 0 CHECK (start_seconds >= 0),
    end_seconds REAL CHECK (end_seconds IS NULL OR end_seconds > start_seconds),
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (telegram_user_id, video_id)
);

-- Legacy/unused shared-cache tables. The running app uses app/cache.py.
CREATE TABLE stream_cache (
    video_id TEXT PRIMARY KEY,
    stream_url TEXT NOT NULL,
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE track_resolution (
    track_key TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    resolved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

Notes:

- `stream_cache` and `track_resolution` are created for a possible persistent
  cache, but no runtime path uses them. Helper functions exist in
  `app/database.py`; the resolver and API use the in-memory cache only.
- `share_token` is generated with `secrets.token_urlsafe(16)` and is
  `NOT NULL UNIQUE`; shared links stop working when the playlist or user data is
  deleted.
- `playlist_tracks.position` defines order; adding a track appends
  `MAX(position) + 1`.
- `track_trims` stores playback-only ranges: one row per user and video; a
  `NULL` `end_seconds` means “until the end of the track”. It never changes or
  stores media, and shared playlists do not share trims.
- `delete_user_data()` removes favorites, playlists with their tracks, both
  histories, and playback trims in one transaction. It does not touch the
  shared cache tables, which contain no personal data.

---

## 7. Caching Strategy (`app/cache.py`)

The working cache is an in-memory TTL dict. No Redis.

- Max 5000 entries with lazy eviction; expired entries are removed on access.
- Keys: `"<video_id>"` for Opus, `"<video_id>:aac"` for AAC,
  `"<key>:headers"` for CDN headers, and `"<key>:unavailable"` for the negative
  cache.
- **TTL is derived from the CDN URL's `expire` parameter** (minus a 30 min
  safety margin, capped at 6 h); **2 h is the fallback** when `expire` is
  unavailable. URLs with less than 60 s left are not cached.
- Dead videos and unavailable formats are negative-cached for 1 h.
- Per-key resolver locks prevent duplicate extractions for the same key.
- One process only (single uvicorn worker), so the cache, resolver state and
  rate limiter are consistent.

`app/artist.py` keeps a second in-process TTL cache for YouTube Music metadata:
dict + `threading.Lock`, max 512 entries, lazy expiry. Keys are
`artist_search:<sha256(query+limit)>`, `artist:<browse_id>` and
`album:<browse_id>`; TTLs are 5 minutes, 15 minutes and 1 hour. Artist search
shares the existing `search_limiter` (60/min); artist and album pages share one
`RateLimiter(limit=60)` per user. Artist metadata is never prefetched.

---

## 8. Hosting & Operations

**Platform: VPS (nano G11s, Ubuntu 24.04, 2 vCPU / 2 GB RAM)** in
`/opt/lammot`, orchestrated by `docker compose` (`app` + `caddy` + `bgutil`).

| What | How |
|---|---|
| Backend + frontend | One `app` container; FastAPI serves `frontend/` with `StaticFiles` |
| Edge | `caddy` publishes 80/443, gets Let's Encrypt for `DOMAIN`, proxies `app:8000` with `flush_interval -1` (no audio buffering) |
| PO tokens | `bgutil` sidecar (`brainicism/bgutil-ytdlp-pot-provider`, :4416); the `bgutil-ytdlp-pot-provider` yt-dlp plugin calls it via `BGUTIL_BASE_URL` |
| SQLite | Bind mount `./data:/data`, `DATABASE_PATH=/data/lammot.db` |
| Secrets | `/opt/lammot/.env` (`chmod 600`, `env_file` in compose), never in git |
| Deploy | `./deploy/deploy.sh` on the server: `git reset --hard origin/main` → build → `up -d` |
| Backups | `./deploy/backup.sh` (cron `15 3 * * *`): `app.migration` snapshots into `data/backups`; DB kept 14 days, cookies 60 |
| Rollback | `deploy.sh` keeps the serving image as `lammot-app:prev` and restores it when `up -d` fails; a DB snapshot is taken first |
| Bot webhook | Set automatically on startup when `PUBLIC_URL` is set |
| Health | `GET /healthz` (liveness) and `GET /health` (resolver state; the canary also fetches `Range: bytes=0-1` so a CDN 403 shows as `degraded` / `canary_cdn_blocked`) |
| Process user | Non-root (uid 10001); entrypoint gives it the volume |

### Resolver operations

- **Canary** — `CANARY_VIDEO_IDS` (comma-separated, up to 5) is probed in the
  background every `CANARY_INTERVAL_SECONDS` (default 900, minimum 60).
  `CANARY_START_DELAY_SECONDS` defaults to 15.
- **Cookie replacement** — the owner (`OWNER_TG_ID`) sends a Netscape
  `cookies.txt` document with `/cookies` (or `/cookies reserve`). The server
  validates the file (≤100 KB, YouTube cookies present), tests it against a
  canary track, then atomically replaces
  `YTDLP_COOKIES_FILE` or `YTDLP_RESERVE_COOKIES_FILE`.
- **Alerts** — `OWNER_TG_ID` also receives Telegram alerts on resolver state
  transitions: bot check, recovery, degradation, or cookie-account switch.
- **yt-dlp tuning** — `YTDLP_CACHE_DIR` enables the persistent preprocessed
  player cache and n/sig cache (the Dockerfile sets `/data/cache`; the resolver
  keeps the newest 3 player files). The preprocessed player analysis needs
  `DENO_V8_FLAGS=--max-old-space-size=384` (the Dockerfile default); at 160 MB
  Deno aborts with `Fatal JavaScript out of memory` and the cache stays empty.
  Keep `YTDLP_EXTRACT_CONCURRENCY` at 2 on a 2 GB host. `YTDLP_PLAYER_CLIENTS`
  overrides the first player-client chain; the recommended value is
  `web,default`, and `default` is appended when the override omits it.
  `BGUTIL_BASE_URL` enables a bgutil PO-token provider when the plugin is
  installed.
- **Backups and moves** — never copy `lammot.db` alone while the app runs: the
  WAL file holds committed rows. Use `python -m app.migration` (also wrapped by
  `deploy/backup.sh`), which takes a consistent snapshot through SQLite's
  backup API. To restore, stop the stack, delete `lammot.db-wal`/`-shm`, put the
  snapshot in place as `lammot.db`, then start the stack.

### Single-process assumptions

The in-memory cache, rate limiter, resolver semaphores, per-key locks,
prefetch queue, and resolver state are process-local. Running multiple
replicas would split this state, multiply yt-dlp load, and create SQLite write
contention. Keep one replica.

Costs: one VPS, billed monthly by the provider. Audio relay traffic is egress,
about 5 MB per track; watch the provider's traffic limit. `APP_MEM_LIMIT`
(compose `mem_limit`, default `1400m`) keeps the app inside the 2 GB RAM
while leaving room for Caddy and the OS.

---

## 9. Telegram Bot Integration

- Bot username: whatever you register in BotFather (read via `getMe` on startup)
- `/start` → bot replies with the **"Open Lammot 🎵"** web_app button
- Chat menu button "Open" is set via `setChatMenuButton` on startup
- Identity: `telegram_user_id` from verified initData
- `/cookies` and `/cookies reserve` are owner-only commands handled through
  the same webhook (see section 8)

### Playlist sharing

`/api/me` returns `share_base`, built from the bot username and optional
`MINI_APP_SHORT_NAME`:

- without a short name: `https://t.me/<bot>?startapp=`
- with `MINI_APP_SHORT_NAME`: `https://t.me/<bot>/<short_name>?startapp=`

The frontend appends `playlist_<share_token>` and uses
`openTelegramLink` to open Telegram's share sheet. The Mini App reads
`initDataUnsafe.start_param`, validates the token, and opens the playlist
read-only via `/api/playlists/shared/{share_token}`. Fallback:
`/start playlist_<token>` makes the bot reply with a button that opens it.

---

## 10. Monitoring (`/status`)

`/status` is a third bot command (after `/start` and `/cookies`) served by the
same webhook; the report is built in a background task so the webhook still
answers 200 immediately. Only ids in `OWNER_TG_IDS` (or the legacy
`OWNER_TG_ID`) get any reply, for the command and for every callback button.

**Data sources (all read-only):**

- `app/monitoring/host.py` reads `data/ops/ops-YYYYMMDD.jsonl`, written by
  `deploy/ops-collector.sh` from host cron once a minute: `docker inspect`
  State/RestartCount/StartedAt/Health.Log, `docker compose ps`, `/proc/stat`,
  `/proc/meminfo`, `/proc/uptime`, `df`/`statvfs`. The container has **no**
  Docker socket. Restarts are counted as growth of `RestartCount` inside the
  window; cold start is `StartedAt` → first `Health.Log` entry with
  `ExitCode: 0`; downtime is estimated from sampler gaps and non-healthy
  samples (60 s granularity, stated in the report).
- `database_stats.py` — file/WAL size, row counts, and `PRAGMA quick_check(1)`
  (cached for an hour; counts every minute).
- `storage.py` — `statvfs(/data)`, sizes of `cache/`, `backups/`, cookies and
  monitoring files. Audio is never stored, which the report says explicitly.
- `health.py` — `/healthz` probe, `getMe` (cached 300 s), yt-dlp version,
  `bgutil` `/ping`; `readiness()` backs `GET /readyz`.
- `updates.py` — build args (`GIT_SHA`, `GIT_COMMIT_DATE`, `GIT_SUBJECT`,
  `BUILD_TIME`) and `data/deploy.json` written by `deploy/deploy.sh`.
- `errors.py` — a logging handler appends WARNING+ records to
  `data/monitoring/errors.jsonl`; entries are grouped by
  `(logger, category, normalized text)` with a stable `E-xxxxxxxx` id.
- `playback.py` — the existing timing logs in `app/main.py` (`api_stream`,
  `audio_relay`, `cdn_warm`, canary) also call `record_event`, which appends to
  `data/monitoring/perf.jsonl` (5 MB × 3). The module aggregates count/ok/fail/
  timeout, avg, median, p95 (only with ≥ 20 samples) and max over a 7-day
  window, and splits `resolve_ms` into warm (`cache=hit`) and cold
  (`cache=miss`). `stream` events also carry the resolver breakdown
  (`extract_ms`, `gate_ms`, `wait_ms`, `passes`, `itag`, `clients`, `outcome`),
  and each five-track measurement writes a `perf_track` event. These are
  server phases; the report says so explicitly.
- `alerts.py` — rules for disk, database size, container restarts, failed
  deploy and a canary failure streak, with state in
  `data/monitoring/alerts.json` (per-rule `last_sent`, `count`, `active`).
  A cooldown (`MONITOR_ALERT_COOLDOWN`, default 3600 s) turns a repeating
  problem into one message, and a recovery is sent once. Resolver transitions
  stay in `_alert_on_transition`; the alert loop excludes those keys.
- `watchdog.py` — stdlib-only host helper called by `deploy/ops-collector.sh`.
  After three non-healthy samples in a row it sends one owner message through
  the Bot API (token from `.env`, never logged). Auto-restart is intentionally
  not implemented.

**Honesty rules:** every check returns `PASS | WARNING | FAIL | UNKNOWN` behind
an `asyncio.wait_for` timeout; an exception or missing data is `UNKNOWN`, never
a fake `PASS` and never a 500. Results are TTL-cached (process 5 s, host 30 s,
database/storage 60 s, updates 300 s) together with their original
`measured_at`, so the report shows when a value was measured. The canary
state is read live and is never cached, so the latest resolver transition is
not hidden.

`/healthz` stays untouched because the compose healthcheck calls it every 30 s;
a database check there could restart-loop the app while the WAL is locked.
`/readyz` is separate and is not in the healthcheck. History is JSONL under
`/data/monitoring` (rotated by size) instead of new SQLite tables, so the
working database and its WAL are never touched.

The `🎵 Производительность` section shows the newest manual launch test;
server-side timings from `perf.jsonl` moved behind `🔧 Технические детали`,
which also shows the in-memory per-track breakdown (`extract / gate / handoff /
playing / passes / itag`) for the latest run in the current process.

### Launch test and the `perf-browser` sidecar

`app/monitoring/perf_test.py` runs the owner-triggered check: five previously
untested tracks, one per duration/language category, measured from the
simulated tap to the moment the browser actually plays audio.

- **Catalog** — `app/monitoring/perf_catalog.json` (or `PERF_CATALOG_PATH`),
  seeded once by `deploy/seed-perf-catalog.py` and reviewed by the owner.
  Tables `perf_catalog`, `perf_runs`, `perf_run_tracks` in `/data/lammot.db`
  are additive; `perf_abort_stale_runs()` closes a run a crash left in
  `running`.
- **Coldness** — `resolver.get_stream_url(..., force=True, dedicated=True)`:
  the cache is not read and the canary's own semaphore is used, so the test
  never takes a user tap's resolve slot. The test passes `parallel=True` so it
  measures the same race as an interactive tap, not the serial canary path.
  A track that still comes from the cache is labelled and excluded from the
  cold statistics.
- **Breakdown** — the resolver fills per-track timings (`extract_ms`,
  `gate_ms`, `wait_ms`, `passes`, `itag`, `clients`). They are kept in memory
  on `TrackResult` (not in `as_row()`), written as `perf_track` events to
  `perf.jsonl`, and shown per track in `🔧 Технические детали` as
  `extract / gate / handoff / playing / passes / itag`. `t_gate_ms` is the
  pre-roll ad wait and is reported separately from the ≤3 s target
  (`t_extract_ms + t_handoff_ms + t_playing_ms`).
- **Browser** — `deploy/perf-browser/` is a separate compose service
  (`expose` only, `PERF_BROWSER_MEM_LIMIT` default 512 MB, `shm_size` 256 MB).
  It launches one headless Chromium, loads a minimal page with
  `<audio autoplay src="/audio/...">` and reports `playing` with
  `currentTime > 0`. It refuses any URL outside `PERF_APP_INTERNAL_URL`, so it
  cannot be used as an SSRF proxy.
- **Measurement** — the app records the cold resolve, signs a short-lived
  `/audio` token and hands the URL to the sidecar. The browser hits the real
  `/audio` relay, so CDN latency and byte transfer are included. Total time is
  `playing_at - tap_started_at`; a clock disagreement between containers falls
  back to summing the measured phases.
- **Boundaries** — search and prefetch are not part of the metric (prefetch
  would warm the URL before the tap), the Mini App's JS layer is bypassed, and
  Google's own CDN cache is outside the project's control. Headless Chromium
  has no audio device, so the test proves media playback started, not that a
  human heard it.
- **Failure isolation** — one run at a time (`asyncio` lock), a cooldown
  (`PERF_RUN_COOLDOWN_SECONDS`), per-track and whole-run timeouts. A missing
  sidecar or an empty catalog is reported as such; the bot keeps working.

---

## 11. Current Status

Sprints 1–8 are complete. Post-release hardening includes:

- **#18–#19** — background search prefetch and the resolver gate work that
  lets prefetch survive pre-roll gates and drop stale searches.
- **#20–#21** — iOS playback: metadata duration is authoritative, doubled
  media duration is ignored, and a forced track end is used.
- **#22** — the multi-agent workflow and TDD rules in `AGENTS.md`.

CI (`.github/workflows/tests.yml`) runs only
`python -m pytest -m "not integration" -v`. `tests/test_audio_format.py` runs
the Node test for `frontend/audio-format.js` through pytest.
`tests/js/player-time.test.js` is documented in `AGENTS.md` but is **not**
executed by the current workflow.

Live status, known bugs, limitations, and recent decisions are maintained in
[docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md).
