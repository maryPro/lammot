# Lammot — Project Status

Last updated: 2027-01-02
Verified against: `main @ 886b528` (2027-01-02)
Maintained by: Project Manager / Architect

> Read this first for current state. Use [ARCHITECTURE.md](../ARCHITECTURE.md)
> for system design and [UI_SPEC.md](../UI_SPEC.md) for UI behavior. This file
> records only current work, known issues, recent decisions, and recent
> completions.

## Current focus

- Artist profile, discography and artist links: the Artists shelf in Songs,
  artist pages (Popular / Albums / Singles and EPs), album screens, and
  tappable artist names in track rows and the full-screen player.
- Artist-profile polish: swipe-down / down-chevron close with the standard
  grabber, right-aligned remove controls in Up next, and artist navigation from
  Favorites and playlists (including rows saved before artist ids).
- Production verification of recently merged playback work: trimming
  (#41/#42), favourite hearts (#44/#45), next/previous behavior (#46),
  Extended search (#38/#39), and the player loading state (#34).

## In progress

| Task | Owner | State | Next step | Updated |
|---|---|---|---|---|
| Artist profile, discography and links (`artist`) | Developer | Merged in #53; manual verification pending | Verify the Artists shelf, artist and album screens, artist links, Back behavior and the `artist_id` migration in a real Telegram WebView; confirm the second open of an artist logs `cache=hit` | 2026-11-21 |
| Extended search production verification | PM/Developer | Merged in #38/#39; manual verification pending | Search `kirman lost` in production; confirm the 9:29 remix is playable, the `Video` badge is visible, video radio works, and long videos stay out of the queue; then close | 2026-11-21 |
| Cold-start fast path (`cold-start`) | Developer (cold-start worktree) | Implemented, tests green; pending deploy/verification | Deploy and compare `resolve_ms`; watch player-cache reuse and prune logs | 2026-11-20 |
| Search-prefetch latency and log-hygiene fix (`PREFETCH-001`, `PREFETCH-002`) | Developer (fix-prefetch worktree) | Follow-up implemented, tests green; pending deploy/verification | Deploy and repeat the production-timing check | 2026-11-20 |
| Player loading state: remove the dimmed intermediate Pause (`PLAYER-001`) | Developer (remove-pause worktree) | Merged in PR #34; manual verification pending | Verify in a real Telegram WebView; confirm spinner, no dimmed Pause, and Pause only after playback | 2026-11-21 |
| Playback trimming — non-destructive start/end (`edit-track`) | Developer (edit-track worktree) | Merged in #41/#42; manual verification pending | Verify trim sheet, preview, trimmed progress/seek, and shared-playlist isolation in a real Telegram WebView | 2026-11-21 |
| Full-player quick actions and borderless hearts (`fix-player-meta-actions`) | Developer | Merged in #50–#52; manual verification pending | Verify in a real Telegram WebView: hearts are accent outlines with no circle and fill when saved in search, Favorites, shared playlists, and the player; the close chevron is top-right, `♡` and `⋯` sit beside the title, and the transport row holds only prev/play/next | 2026-11-21 |
| Resolver format availability (`RESOLVER-001`) | Developer (resolver-format-fix worktree) | Implemented, non-integration tests green; pending merge/deploy verification | Merge, rebuild so yt-dlp 2026.11.23 is installed, and play the previously failing tracks on iOS (AAC) and Android (Opus); confirm `outcome=ready`, `clients=web,default`, `itag=251/140/18`, then close RESOLVER-001 | 2026-11-25 |
| `/status` monitoring, Phase 1 (`feat/status-phase-1`) | Developer | Implemented, 383 Python tests green; pending deploy | Deploy, add the cron line for `deploy/ops-collector.sh` on the VPS, then check `/status` as the owner (sections, buttons, copy button) and silence for a stranger; verify `data/ops/*.jsonl` grows | 2027-01-02 |
| `/status` monitoring, Phases 2–3 (`feat/status-phase-2-3`) | Developer | Implemented, 439 Python + 150 JS tests green; pending deploy | Deploy, confirm `data/monitoring/perf.jsonl` grows after playback, the `🎵 Производительность` section shows warm/cold and p95, `▶️ Проверить сейчас` respects the hourly limit, and `data/monitoring/alerts.json` appears; confirm the host watchdog sends one message after three unhealthy samples | 2027-01-02 |
| Launch test: 5 new tracks, headless browser (`feat/perf-new-track-test`) | Developer | Implemented, 524 Python tests green; pending deploy and manual run | Build the `perf-browser` sidecar, seed the catalog with `deploy/seed-perf-catalog.py`, press `▶️ Проверить сейчас` and confirm 5 tracks, statistics and the comparison; restart the container and confirm the history survives | 2027-01-02 |
| Playback latency (`perf/latency`) | Developer | Phases 0–7 implemented locally, non-integration tests green; VPS baseline, ad-free spike, geo experiment and 3-run benchmark pending (no VPS access in the implementation environment) | Deploy the branch, run the five-track test (`▶️ Проверить сейчас`), collect `perf_track`/`stream` JSONL, record the baseline/result table, then run the player-client spike (`tv`, `tv_embedded`, `android_vr`, `web_music`) against production cookies and decide ad-free client / Premium / geo / accept gate | 2027-01-02 |

## Known bugs

| ID | Severity | Symptom | Area | Workaround | Next step | Updated |
|---|---|---|---|---|---|---|
| PREFETCH-001 | High | After a search, waiting several seconds and tapping the top result can still take ~4–11 s to start audio. The final query’s prefetch can be blocked behind a stale in-flight job, and a tap can then wait for a cold resolve that competes with background extraction for slots. | Search prefetch / resolver | Use `SEARCH_PREFETCH_ENABLED=0` as an operational fallback if prefetch makes latency worse; otherwise retry | Add a settle window; give prefetch its own 1-slot sequential extraction path; add correlation/timing logs and regression tests; verify production `api_stream resolve_ms` and `audio_relay first_chunk_ms` | 2026-11-20 |
| PREFETCH-002 | Medium | Parallel yt-dlp extractions can truncate or rewrite the shared cookies file, producing `does not look like a Netscape format cookies file` and risking permanent cookie corruption. | Resolver / cookies | Re-upload cookies with `/cookies` if errors persist | Make extraction read-only for cookies; keep `/cookies` as the only atomic writer; add a test | 2026-11-20 |
| RESOLVER-001 | High | Many tracks fail with `FormatUnavailableError`; `/api/stream` returns 502 (or 404 after a negative prefetch) and music does not start. Logs show repeated `Requested format is not available`; `/health` reports `last_error_class: FormatUnavailableError`; there are no bot-check errors. | Resolver / yt-dlp player clients | Set `YTDLP_PLAYER_CLIENTS=web,default` in `/opt/lammot/.env` on the VPS and restart the stack. The fast and tap passes then use a client set that exposes itags 140/251/18. | Implemented in `resolver-format-fix`: every client set now includes `default`, `_ydl_opts()` uses `format="all"`, and standalone `web`/`web_embedded` sets are gone. Deploy and verify the failing tracks, then close | 2026-11-25 |

## Known limitations / tech debt

| Item | Impact | Next step | Updated |
|---|---|---|---|
| `tests/js/player-time.test.js` is required by `AGENTS.md` but is not run by `.github/workflows/tests.yml` | Player-time regressions can pass CI | Add it to CI (alongside the pytest run that already invokes `tests/audio-format.test.js` via Node) | 2026-11-20 |
| `stream_cache` and `track_resolution` exist in SQLite but are unused | Schema contains dead tables and unused helper functions | Decide whether to remove them or wire up a persistent cache | 2026-11-20 |
| In-memory cache, rate limiter, and resolver state require a single process | Multiple replicas would split state, multiply yt-dlp load, and contend on SQLite | Keep one replica, or redesign shared state before scaling out | 2026-11-20 |
| Resolver depends on Deno and a fresh `yt-dlp` | YouTube changes can break resolution until dependencies are updated | Keep `yt-dlp[default]` and Deno current; watch the canary and `/health` | 2026-11-20 |
| First track after a player version change pays the full EJS analysis | The fast path is ~2 s for later tracks but can be ~3 s for the first one; a fresh container has no player cache | Keep the cache on the volume; prefetch warms it after deploys | 2026-11-20 |
| The fast pass may use muxed itag 18 when audio-only is gated | Playback starts immediately, but it relays a 360p MP4 with AAC instead of audio-only 251/140, using more bandwidth and a lower audio bitrate | Keep the `_MAX_AVAILABILITY_WAIT` trade-off; use a PO token provider if audio-only without a gate becomes available | 2026-11-20 |
| The preprocessed player cache is ~4.4 MB per player version | Without rotation it would fill the 434 MB volume | `_cleanup_player_cache()` keeps the newest 3 files; watch volume usage and `pruned` logs | 2026-11-20 |
| The preprocessed player cache needs a 384 MB Deno heap | The old 160 MB cap aborts with `Fatal JavaScript out of memory` at ~158 MB; `/data/cache/challenge-solver` stays empty and every resolve re-analyzes the player | Keep `DENO_V8_FLAGS=--max-old-space-size=384`; limit extraction concurrency to 2 on a 2 GB host | 2026-12-30 |
| Parallel prefetch is off in production (`SEARCH_PREFETCH_PARALLEL=0`) | Enabling it makes three prefetches compete; the tapped first result can wait 6.6 s + gate instead of ~2-3 s | Keep it off; consider a staggered prefetch that starts the first result alone | 2026-11-20 |
| Favorites and playlist rows saved before `artist_id` existed resolve the artist by name through `/api/artists` when tapped | The lookup is a best-effort ytmusicapi search; a transient failure or a missing artist card shows “Artist profile not found” and is not cached, so the next tap retries | Keep the name→browse-id cache in memory; revisit a DB backfill only if lookups show up in production latency | 2026-11-22 |
| Artist metadata is not prefetched and is cached in-process only | A cold artist/album page costs one ytmusicapi request; a restart empties the cache | Keep the 5 min / 15 min / 1 h TTLs; add prefetch only if production latency shows a need | 2026-11-21 |
| `/status` needs the host collector cron running; without it the Server section is UNKNOWN | Container uptime, restarts, cold start and downtime are unavailable | Add `* * * * * cd /opt/lammot && ./deploy/ops-collector.sh` to root cron and confirm `data/ops/*.jsonl` grows | 2027-01-02 |
| Cold start and downtime from `ops.jsonl` are estimates | Sampler granularity is 60 s, so values carry ±30 s error and 24 h need a full day of history | State the period in the report; use the actual history length when shorter than 24 h | 2027-01-02 |
| `p95` in the performance section needs ≥ 20 measurements in the 7-day window | A quiet instance shows «мало данных» instead of a misleading percentile | Keep the threshold; the report says why p95 is absent | 2027-01-02 |
| Warm/cold is an observation, not a guarantee | `has_cached_stream` runs just before the resolve, so a concurrent request can fill the cache in between; the label can be `miss` for a request that was served warm | Accept for monitoring; the value is a trend, not a billing metric | 2027-01-02 |
| The host watchdog depends on the collector cron and on `.env` being readable by root | Without cron there are no samples and no watchdog message; a moved `.env` silently disables sending | Keep the cron line and `.env` at `/opt/lammot`; the collector exits 0 on any watchdog error | 2027-01-02 |
| Pre-roll ad gate is a physical limit on first playback | With a gate on every client, cold start cannot beat extraction + gate even with gate-aware prefetch/cache; `t_gate_ms` is therefore reported separately from the ≤3 s target | Use an ad-free client / Premium / acceptable geo egress if the VPS spike finds one; otherwise show `t_gate_ms` honestly | 2027-01-02 |
| VPS baseline and post-change benchmark for `perf/latency` are not yet recorded | The isolated worktree had no VPS/production-cookie access, so the baseline table and 3-run medians remain empty | Deploy, run the owner-triggered five-track test, fill the baseline/result table and the spike decision | 2027-01-02 |
| Ad-free client, `YTDLP_PLAYER_SKIP`, `YTDLP_PROXY`/`CDN_PROXY` are env-gated and unvalidated | Default client set, extraction options and direct egress are unchanged; enabling an unverified option can return only muxed/SABR formats, add latency, or (geo) violate YouTube ToS | Spike on VPS first; only then set `YTDLP_PLAYER_CLIENTS`, `YTDLP_PLAYER_SKIP` or the paired proxies | 2027-01-02 |

## Recent decisions

| Date | Decision | Why | Evidence |
|---|---|---|---|
| 2027-01-02 | Playback latency: the resolver fills `extract_ms`/`gate_ms`/`gate_remaining_ms`/`wait_ms`/`passes`/`itag`/`clients`/`outcome` into an optional `timings` dict; `stream` events and in-memory `TrackResult` carry them, `perf_track` is written to `perf.jsonl`, and `🔧 Технические детали` shows `extract / gate / handoff / playing / passes / itag` per track. The five-track test passes `parallel=True` so it measures the real tap race (canary stays serial) | The old test measured the serial canary path and hid ~2–2.5 s of fallback extraction; `gate_ms` must be visible separately because pre-roll ads are a physical limit, not a resolver regression | `app/resolver.py`, `app/main.py`, `app/monitoring/perf_test.py`, `app/monitoring/perf_stats.py`, `app/monitoring/formatter.py`, `tests/test_resolver.py`, `tests/test_perf_test.py`, `tests/test_perf_formatter.py` |
| 2027-01-02 | The URL cache stores the `available_at` gate and a cache hit waits only the remaining gate; prefetch caches gated URLs without waiting and skips CDN warm-up until the gate passes. The tap race starts at most two client sets at once and settles up to 250 ms for an ungated response; the Opus/AAC/muxed switch threshold is 0.5 s (env-overridable) | Prefetch previously waited the full ad before caching, so the first tap gained nothing. Capping the race fits two extraction slots on the VPS, and settling avoids a 1–2 s gate when another client answers slightly later without ads | `app/resolver.py`, `app/prefetch.py`, `tests/test_resolver.py`, `tests/test_search_prefetch.py` |
| 2027-01-02 | Ad-free client selection reuses the existing `YTDLP_PLAYER_CLIENTS` override; `YTDLP_PLAYER_SKIP` and the paired `YTDLP_PROXY`/`CDN_PROXY` are env-gated experiments. Defaults stay on the validated client sets and direct egress until a VPS spike proves a better option | No verifiable VPS/account/cookie data was available in the isolated implementation environment; hardcoding an unverified YouTube client or proxy could break formats (RESOLVER-001) or egress bound to CDN URLs | `.env.example`, `app/resolver.py`, `app/main.py`, `docs/PROJECT_STATUS.md` |
| 2027-01-02 | Timing history comes from explicit `record_event` calls next to the existing `api_stream`/`audio_relay`/`cdn_warm`/canary logs, not from parsing log files; warm/cold uses `resolver.has_cached_stream` before the resolve | Parsing logs is brittle and would duplicate the source of truth; the cache label is the only honest way to separate a warm resolve from a cold yt-dlp extraction, and the check is a cheap read | `app/main.py`, `app/monitoring/playback.py`, `app/resolver.py`, `tests/test_monitoring_playback.py` |
| 2027-01-02 | Alerts are a rule engine over the report with state in `data/monitoring/alerts.json`; resolver transitions stay in `_alert_on_transition` and are excluded from the loop | The existing transition alert already dedups via `transition_seq`; a second sender would double every bot-check message. Disk/db/restart/deploy/canary rules need a cooldown and a one-shot recovery | `app/monitoring/alerts.py`, `app/main.py`, `tests/test_monitoring_alerts.py` |
| 2027-01-02 | The host watchdog is stdlib-only, sends one message after three unhealthy samples, and never restarts the app | A dead app cannot report itself, but an automatic restart hides the cause and the task spec forbids restarts from `/status`; stdlib keeps it runnable by the host `python3` without the container venv | `app/monitoring/watchdog.py`, `deploy/ops-collector.sh`, `tests/test_monitoring_watchdog.py` |
| 2027-01-02 | `/status` reads host facts from a cron collector (`data/ops/ops-*.jsonl`) instead of a Docker socket | The app container must not mount the Docker socket, and a crashed app cannot report itself; a host sampler keeps `docker inspect` outside the container | `deploy/ops-collector.sh`, `app/monitoring/host.py`, `docker-compose.yml` |
| 2027-01-02 | Monitoring history is append-only JSONL under `/data/monitoring` (`errors.jsonl`, later `perf.jsonl`), not new SQLite tables | Changing `app/database.py` is out of scope for monitoring and extra writes must not touch the working DB/WAL; JSONL also survives restarts without schema migrations | `app/monitoring/events.py`, `app/monitoring/errors.py`, `app/monitoring/status.py` |
| 2027-01-02 | `/status` is owner-only (`OWNER_TG_IDS`, fallback `OWNER_TG_ID`), built in a background task, and every check is PASS/WARNING/FAIL/UNKNOWN behind a timeout with a TTL cache that keeps `measured_at` | Telegram rejects slow webhooks, strangers must not learn the command exists, and an unrun check must never be shown as PASS | `app/monitoring/permissions.py`, `app/monitoring/handlers.py`, `app/main.py`, `tests/test_monitoring_*` |
| 2027-01-02 | Build facts (`GIT_SHA`, `GIT_SUBJECT`, `BUILD_TIME`) arrive as Docker build args; `deploy/deploy.sh` writes `data/deploy.json` after `up -d --wait` (and on failure before rollback) | `.git` is excluded from the image and no GitHub token is used; the report must separate "on GitHub", "deployed" and "started healthy" | `Dockerfile`, `docker-compose.yml`, `deploy/deploy.sh`, `app/monitoring/updates.py` |
| 2027-01-01 | YouTube streaming goes through the bgutil PO-token sidecar (`BGUTIL_BASE_URL`); the resolver canary now probes bytes from the CDN, not only the resolve | On the VPS IP googlevideo answers 403 for every resolved URL (opus and aac) because yt-dlp has no GVS PO token, and the old canary reported `ok` because it never fetched a byte | `docker-compose.yml`, `requirements.txt`, `app/main.py`, `tests/test_api.py` |
| 2027-01-01 | The main scenario «search → tap → plays» is covered by two layers: a manual checklist for a real Telegram WebView (`docs/smoke-test.md`) and an integration Playwright test in Chromium (`tests/test_webview_smoke.py`) with a signed initData | Chromium is not the Telegram WebView: autoplay, iOS duration doubling and player rendering only reproduce on a device; the Chromium test still catches regressions in the client → /api/stream → /audio chain without a phone | `docs/smoke-test.md`, `tests/test_webview_smoke.py`, `requirements-e2e.txt` |
| 2027-01-01 | Production moved from Railway to the VPS (nano G11s); `railway.json` and `docs/eu-migration.md` are removed, deploy is `docker compose` (`app` + `caddy`) driven by `deploy/deploy.sh`, backups by `deploy/backup.sh` | The Railway trial expired and the service can no longer start; the VPS is the only production host | `docker-compose.yml`, `Caddyfile`, `deploy/`, `README.md`, `ARCHITECTURE.md` |
| 2026-12-30 | VPS resolver defaults are a 384 MB Deno heap, `APP_MEM_LIMIT=1400m`, `YTDLP_EXTRACT_CONCURRENCY=2`, and `YTDLP_RESOLVE_CONCURRENCY=2`; cookies and a canary id are documented in `.env.example` | yt-dlp 2026.12.12 plus the preprocessed player cache aborted Deno at the old 160 MB cap (`Fatal JavaScript out of memory` at 158 MB), so the cache was never written and resolves took 10-12 s. Two workers race the client sets; the VPS IP still needs cookies (or a PO token) because googlevideo otherwise answers 403 for the resolved URL | `Dockerfile`, `.env.example`, production logs 2026-12-30 |
| 2026-11-25 | Every resolver client set includes `default`; `web` is only used as `web,default`; `_ydl_opts()` sets `format="all"`; standalone `web`/`web_embedded` sets are gone | Production failed many tracks with `FormatUnavailableError`. Local reproduction on `rnO-MflYxCw` with yt-dlp 2026.10.26 and 2026.11.23: `web`, `web_embedded`, and `web,web_embedded` all return `Requested format is not available`, while `web,default`, `web_embedded,default`, and `default` return 43–50 formats including 140/251/18. The implicit yt-dlp selector also fails when a response has only muxed/SABR formats | `app/resolver.py`, `tests/test_resolver.py`, `ARCHITECTURE.md` |
| 2026-11-22 | The artist page closes on swipe down or a top-right down-chevron and shows the same grabber pill as the player; artist names stay tappable in lists without an underline; the player keeps the only artist underline; Up next pins `×` to the right edge | The artist page looked like a modal but only offered Telegram Back; list underlines added visual noise; unequal title lengths made the queue remove column ragged. Swipe starts only at the top of the page and only for vertical drags so shelves and scrolling keep working | `frontend/app.js`, `frontend/style.css`, `tests/js/artist-profile-ux.test.js`, `tests/js/artist-links.test.js`, `tests/js/up-next-layout.test.js` |
| 2026-11-21 | Search rows use the borderless `♡`/`♥` again instead of the filled `＋`/`✓`; artist links were underlined in every track list (reverted on 2026-11-22); and when a track has no duration metadata on the iOS AAC relay, the doubled AVFoundation media estimate is halved | The plus read as a cross and split the favourite control from every other list; artist links looked like plain text in Favorites and playlists; the artist Popular shelf can omit durations, which let the player show 7:07 for a 3:34 track. Halving is gated on the known Apple media stack plus the AAC relay, so other platforms keep the raw media duration | `frontend/app.js`, `frontend/player-time.js`, `frontend/audio-format.js`, `frontend/style.css`, `tests/js/player-time.test.js`, `tests/js/track-row-layout.test.js`, `tests/js/favorite-heart.test.js` |
| 2026-11-21 | Track rows use one vertically centred flex line (cover, title + artist text block, duration, actions). All track lists use the borderless `♡`/`♥` favourite control. The artist page drops the duplicate in-app header and header Play, relying on Telegram's BackButton, and backfills missing popular durations from the artist's top-songs shelf | The two-row grid and duplicate artist header broke alignment and repeated the name; the reference design expects one compact row and standard back navigation. The shelf backfill restores duration labels without failing the page when upstream omits them | `frontend/app.js`, `frontend/style.css`, `app/artist.py`, `tests/js/track-row-layout.test.js`, `tests/test_artist.py` |
| 2026-11-21 | Tracks gain an optional `artist_id` (YouTube Music browse id); it is persisted only in `favorites` and `playlist_tracks`, with an idempotent `ALTER TABLE` migration. Artist metadata comes only from ytmusicapi; no second provider or new dependency | Make artist names tappable without duplicating search, and keep old databases compatible | `app/artist.py`, `app/search.py`, `app/database.py`, `tests/test_artist.py`, `tests/test_database.py` |
| 2026-11-21 | Songs search issues `/api/search` and `/api/artists` in parallel with one abort controller; an artist failure hides only the shelf | The artist shelf must never slow down or break song results | `frontend/app.js`, `frontend/artist-view.js` |
| 2026-11-21 | Favorite hearts are borderless accent glyphs everywhere: the accent draws the outline and the accent fill marks the saved state. Favorites rows show the filled heart to unlike. In the full-screen player the close chevron stays in the top-right, `♡` and `⋯` sit together beside the track title, and the centred bottom row holds only Previous, Play/Pause, and Next | Keep the heart readable against wallpapers and cards without an extra circle, keep transport controls the loudest element in the player, and keep the close where the user expects it | `frontend/index.html`, `frontend/style.css`, `frontend/app.js`, `tests/js/favorite-heart.test.js`, `tests/js/full-player-actions.test.js` |
| 2026-11-21 | Playback trims are per-user metadata (`track_trims`), not media edits; playback starts at Start and advances at End, and shared playlists do not share trims | Let users cut trailing silence or pick a favourite part without downloading, copying, or re-encoding audio | `app/database.py`, `app/main.py`, `frontend/trim-range.js`, `frontend/app.js` |
| 2026-11-21 | Favorites use heart buttons: outlined `♡` adds, filled `♥` removes; the Favorites tab and search menus follow the same state | Make the add/remove favourite action explicit and consistent across screens | `frontend/app.js`, `frontend/style.css`, `tests/js/favorite-heart.test.js`, #44/#45 |
| 2026-11-21 | Next/previous stops the current track and warms the next one early | Avoid overlapping playback and reduce the gap before the next track | `frontend/app.js`, `tests/js/radio-skip.test.js`, #46 |
| 2026-11-21 | Songs stays the default search; Extended is opt-in video search with a 45–900 s duration window, and video radio is seeded by the selected video | Remixes and fan uploads are regular YouTube videos that `filter="songs"` never returns; duration is a reliable contract where title heuristics are not | `app/search.py`, `app/radio.py`, `frontend/search-tabs.js` |
| 2026-11-21 | Playback icon is driven by actual `playing` state, with a spinner during load | The `play` event fires before audio is audible; an explicit state avoids the dimmed Pause stage | `frontend/playback-view.js`, `frontend/app.js`, PR #34 |
| 2026-11-17 | Background search prefetch is enabled by default: top 3 results, queue size 12, one worker, stale searches dropped | Warm the resolver cache without delaying search responses or queueing a tap behind prefetch work | `app/prefetch.py`, `app/main.py`, PR #18–#19 |
| 2026-11-17 | iOS uses AAC; track metadata duration is authoritative; doubled media duration is ignored and a forced track end is used | Old iOS webviews cannot play WebM/Opus reliably and some report roughly doubled duration | `frontend/audio-format.js`, `frontend/player-time.js`, PR #20–#21 |
| Current | Audio is relayed through the server; audio files are not stored | googlevideo URLs only work from the resolving IP, and the server must not store media | `app/main.py` `/audio`, `ARCHITECTURE.md` section 1 |
| 2026-11-20 | Implementation work stays off `main` and follows the documented TDD cycle | Keep `main` deployable and prove every fix with a regression test | `AGENTS.md`, PR #22 |
| 2026-11-20 | Prefetch settle is interruptible and defaults to 1 s; a background prefetch does not wait for a per-key lock already held by a tap | Production logs showed the final track's prefetch 3.4 s behind a stale job while the tap cold-resolved for 4.3 s | `app/prefetch.py`, `app/resolver.py`, Railway logs 17:54 |
| 2026-11-20 | Search is explicit-submit only; typing does not call `/api/search` or start prefetch | Intermediate keystroke queries enqueued unnecessary prefetch work and could delay the final query | `frontend/search-query.js`, `frontend/app.js`, PR #27 |
| 2026-11-20 | Top search results prefetch in parallel behind `SEARCH_PREFETCH_PARALLEL=1`: three workers, no settle, three prefetch slots plus one tap slot, audio-only client set first | Sequential warm-up took 14–22 s for three results and a 5 s tap waited for the first in-flight resolve | `app/prefetch.py`, `app/resolver.py`, PR #28 |
| 2026-11-20 | Taps/prefetch use `web + web_embedded` in one extraction and enable the preprocessed player cache; visionos is not usable from the Railway IP | Production diagnostics: visionos returns HTTP 400 with cookies and bot-check without; web_embedded works but re-analyzes the player every track. With the cache, tracks resolve in ~1.7–2.4 s | `app/resolver.py`, `tests/test_resolver.py` |
| 2026-11-20 | Taps race the combined fast set with fallbacks from the start; `_MAX_TAP_GATE_WAIT` raised to 5 s; parallel prefetch disabled in production | A gated fast pass made taps wait 4.6–5.1 s, and parallel prefetch pushed the first tapped track to 6.6 s + gate. The race returns ~2–2.9 s; 5 s covers observed 4–5 s gates | `app/resolver.py`, `tests/test_resolver.py`, Railway logs 23:10 |
| 2026-11-20 | iOS lock screen uses previous/next, and the system timeline is fed by `setPositionState` with the metadata duration | iOS ignores action handlers registered before playback starts and otherwise uses its doubled media duration; `seekbackward`/`seekforward` would replace prev/next | `frontend/app.js`, `frontend/player-time.js`, `tests/js/player-time.test.js` |

## Recently completed

| Date | Change | Commit / PR |
|---|---|---|
| 2027-01-02 | Playback latency plan implemented (instrumentation, parallel perf test, gate-aware cache/prefetch, race settle + 0.5 s switch threshold, env-gated player_skip/proxies, docs and regression tests); VPS baseline/spike/benchmark pending | branch `perf/latency` (worktree `.kilo/worktrees/perf-latency`) |
| 2027-01-02 | Monitoring Phase 1: owner-only `/status` (bot, server, database, storage, music, errors, updates), host ops collector, JSONL error history, build-info in the image, `GET /readyz` separate from `/healthz` | branch `feat/status-phase-1` |
| 2027-01-02 | Monitoring Phases 2–3: timing history in `perf.jsonl` written next to the existing logs, warm/cold split via `resolver.has_cached_stream`, performance section with a throttled manual canary, alert engine with dedup/cooldown/recovery, and a stdlib-only host watchdog | branch `feat/status-phase-2-3` |
| 2027-01-01 | `AUDIO-403` closed: with the bgutil PO-token sidecar and a fresh cookie export the search→tap→play smoke test passes against prod (`tests/test_webview_smoke.py` passed in 13 s; logs show `cdn_warm status=206`, `/audio` 206 and `audio_relay bytes=1418982`). Root cause was a rotated YouTube session in `cookies.txt` (yt-dlp: cookies are no longer valid) plus the missing GVS PO token; URLs cached before the refresh answer 403 on the first warm, then `/audio` invalidates and re-resolves | `feat/bgutil-po-token` (PR #63) + fresh `/cookies` |
| 2027-01-01 | bgutil PO-token sidecar wired into compose, canary checks CDN bytes (`canary_cdn_blocked`) | branch `feat/bgutil-po-token` |
| 2027-01-01 | Added the WebView smoke checklist, the Playwright search→tap→play smoke test (`requirements-e2e.txt`, integration-marked) and the JS test job in CI | branch `feat/webview-smoke-test` |
| 2027-01-01 | CI runs the frontend tests too: a `node` job with `node --test` covers all 150 JS tests instead of none; `AGENTS.md` documents the full command | PR #60, `chore/ci-js-tests` |
| 2027-01-01 | Railway config and EU-migration runbook removed; docs, comments and `.env.example` rewritten for the VPS; compose/Caddyfile/deploy scripts added | branch `chore/drop-railway-vps` (PR #59) |
| 2026-12-30 | VPS resolver defaults: 384 MB Deno heap, two extraction workers, and documented cookies/canary; fixes the player-cache OOM and 10-12 s waits | `fix/deno-cache-defaults` (PR #58) |
| 2026-11-22 | Artist page swipe/chevron close, Up next remove alignment, and artist links in Favorites/playlists (`fix-bugs-artist` worktree) | `dfc59ac` (#56) |
| 2026-11-21 | Player duration, artist-link underline, and search hearts (`fix-2-artist` worktree) | `9d7a776` (#55) |
| 2026-11-21 | Track row alignment, artist page header/duration/heart fix (`fix-artist` worktree) | `be275d9` (#54) |
| 2026-11-21 | Artist profile, discography and artist links (`artist` worktree) | `d73ef59` (#53) |
| 2026-11-21 | Full-screen player: `⋯` track actions and `♡` favorite toggle | PR #49 |
| 2026-11-21 | Next/previous stops the current track and warms the next one early | `2bc0774` (#46) |
| 2026-11-21 | Favorites polish: larger heart glyph and red Remove from Favorites action | `a047725` (#45) |
| 2026-11-21 | Favorites use heart buttons: outlined `♡` to add, filled `♥` to remove | `4ca18a8` (#44) |
| 2026-11-21 | Clearing the search field resets Extended back to Songs | `f33284b` (#43) |
| 2026-11-21 | Show saved trim durations and keep playback when opening trim | `7304398` (#42) |
| 2026-11-21 | Playback trimming: per-user start/end, preview, trimmed progress/seek/MediaSession | `6ba8107` (#41) |
| 2026-11-21 | Extended tabs centered and Video badge placed before duration | `783b41d` (#39) |
| 2026-11-21 | Extended search: Songs/Extended tabs, video search, video radio | `56ad376` (#38) |
| 2026-11-21 | iOS lock-screen controls: previous/next and correct timeline | `364e9e8` (#35) |
| 2026-11-21 | Player loading state: spinner during load; Pause only after actual playback | `f181d9d` (#34) |

## Next up

- Deploy `perf/latency`, run the five-track test, collect `perf_track`/`stream` JSONL, fill the baseline/result table (`t_extract + t_handoff + t_playing ≤ 3000`, `t_gate` separately), then run the player-client spike and decide ad-free client / Premium / geo / accept gate.
- Seed the launch-test catalog (`python deploy/seed-perf-catalog.py --per-category 6`), review the JSON and commit it; without a catalog the button honestly says «Каталог пуст».
- Deploy the `perf-browser` sidecar and run the five-track test once; compare the median with the next run only when both have 5/5 successes.
- Run the main-scenario smoke checklist [docs/smoke-test.md](smoke-test.md) on a real Telegram WebView (iOS and Android) before the next release, and record the result table in the PR.
- Manually verify the artist feature: `Земфира` in Songs shows up to 3 artists,
  Extended shows no shelf, artist and album screens load with empty shelves
  hidden, artist names in rows and the player open the profile, Back keeps the
  search intact, album Play stops after the last track, and the second open of
  an artist logs `cache=hit`.
- Manually verify playback trimming in a real Telegram WebView: set Start/End,
  preview stops at End, progress/seek use the trimmed length, the next track
  starts at End, Reset restores the full track, shared playlists do not expose
  the owner’s trim, and **Delete all my data** removes trims.
- Manually verify favourite hearts and next/previous behavior: heart toggle
  across search/favourites, red Remove action, current-track stop, and early
  warm-up of the next track.
- Validate Extended search in production: search `kirman lost`, confirm the
  9:29 remix is playable, the `Video` badge is visible, video radio works, and
  long videos stay out of the queue.
- Consider an “Include long mixes” toggle only if users ask for it.
- Deploy the resolver format fix and confirm the previously failing tracks
  start with `clients=parallel(web,default)` / `prefetch(web,default)`,
  `itag=251/140/18`, and a non-zero `formats=` count; confirm the player cache
  is reused and pruned on the volume.
- Manually verify the merged player loading-state fix (`PLAYER-001`) in a real
  Telegram WebView (iOS/Android); confirm the spinner, no dimmed Pause, and
  Pause only after playback starts.
- Keep `SEARCH_PREFETCH_PARALLEL=0`; revisit with a staggered prefetch that
  starts the first result alone.
- Fix `PREFETCH-001`: stale in-flight prefetch and extraction-slot contention.
- Fix `PREFETCH-002`: concurrent cookie writes during yt-dlp extraction.
- Reduce log noise: expected INFO must not appear as Docker `[err]`.
- Decide whether to remove or wire up the unused SQLite cache tables.
- Keep docs and this status file current after behavior changes.

## How to update this file

1. Update it in the same PR as any behavior change, or at the end of a work
   session.
2. Always update `Last updated` and `Verified against`.
3. Add durable decisions and notable completions; do not log routine refactors.
4. When a bug is fixed, move it from **Known bugs** to **Recently completed**.
5. Keep the file short; archive or drop entries older than the last 10
   decisions/completions.
6. Never include secrets, tokens, cookies, Telegram ids, or personal data.
7. Do not duplicate architecture or UI details; link to the dedicated
   documents.

## References

- [ARCHITECTURE.md](../ARCHITECTURE.md)
- [UI_SPEC.md](../UI_SPEC.md)
- [AGENTS.md](../AGENTS.md)
- [docs/bugfix-workflow.md](bugfix-workflow.md)
- [docs/playback-flow.md](playback-flow.md)
- [TESTING.md](../TESTING.md) — how the project is tested (for agents)
- [PROJECT_STATUS.md](../PROJECT_STATUS.md) — owner-facing status report
