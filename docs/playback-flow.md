# Lammot — как трек появляется, нажимается и заиграет

Документ отвечает на один вопрос: **какой механизм в проекте отвечает за то,
что пользователь видит трек, нажимает на него и звук начинает играть, и что
управляет временем ожидания перед первым звуком.**

Ссылки на код даны в формате `файл:строка` и проверены по текущему `main`.

---

## 1. Короткий ответ

Главный механизм — это **цепочка «клиентский `startTrack()` → `GET /api/stream`
→ `resolver.get_stream_url()` → подписанная ссылка → `GET /audio` → `<audio>`**.
Клиент не получает ссылку на YouTube: сервер сам разрешает CDN-URL через
yt-dlp и релеит байты через свой `/audio`.

За время ожидания отвечают **четыре независимых вещи**:

| Что ждёт пользователь | Кто отвечает | Файл |
|---|---|---|
| Поиск (треки вообще появились) | `ytmusicapi` + `search.py` | `frontend/app.js:869`, `app/search.py` |
| «Крутилку» вместо Play после нажатия | `player.loading` + `setLoading()` | `frontend/app.js:1811`, `frontend/style.css:698` |
| Пауза до ответа `/api/stream` | yt-dlp extraction + pre-roll gate + семафоры | `app/resolver.py:930`, `:1041`, `:1165` |
| Пауза до первого байта звука | `/audio` relay: повторный resolve, CDN, Range/206 | `app/main.py:876`, `:845` |

Плюс два «предохранителя от ожидания»: **серверный prefetch топ-3 результатов
поиска** (`app/prefetch.py`) и **клиентский prefetch следующего трека**
(`frontend/app.js:1795`).

---

## 2. С точки зрения пользователя

1. Пользователь вводит запрос и жмёт Enter. Строка поиска блокируется, в теле
   экрана появляется `.spinner` (`app.js:1037`), пока идёт `/api/search`.
2. Результаты приходят списком. Каждая строка — `<li class="track">` с
   кнопкой `.track-play` (иконка Play), обложкой, названием, артистом,
   длительностью и сердечком.
3. Пользователь нажимает строку/кнопку Play. Кнопка Play **мгновенно**
   превращается в крутящуюся «крутилку» — это класс `is-loading`
   (`style.css:698`). Старый трек при этом замолкает сразу, ещё до сети.
4. Мини-плеер уже показывает название, артиста и обложку нового трека — они
   берутся из метаданных результата поиска, а не из аудио.
5. Через какое-то время (обычно ~2–3 с, иногда до ~5–7 с) звук начинается,
   «крутилка» меняется на Pause. Если трек недоступен — тост и автоматический
   переход к следующему.
6. Дальше очередь («Up next») заполняется похожими песнями (радио) или
   следующим элементом списка (избранное/плейлист), а следующий трек
   подогревается заранее.

Важно: **нажатие всегда одно и то же действие** — `opts.onPlay`. Разница
только в том, что происходит с очередью: `playRadio()` (поиск → бесконечное
радио) или `playList()` (избранное/плейлист → просто список).

---

## 3. Технически: полный путь одного трека

```mermaid
sequenceDiagram
    participant U as Пользователь
    participant JS as "frontend/app.js"
    participant API as "FastAPI app/main.py"
    participant R as "app/resolver.py"
    participant YT as "yt-dlp / YouTube"
    participant CDN as "googlevideo CDN"

    U->>JS: tap .track-play (onPlay)
    JS->>JS: startTrack(): unlockAudio, stopPlaybackNow, setLoading(true)
    JS->>API: GET /api/stream/{id}?format=opus|aac
    API->>R: get_stream_url(id, fmt) в threadpool
    R->>R: кэш? (app/cache.py)
    alt кэш пуст
        R->>YT: _resolve_tap(): гонка клиентов web,default / default / web_embedded,default
        YT-->>R: форматы 251/140/18 + available_at (pre-roll gate)
        R->>R: _wait_until_available() до 5 с
        R->>R: cache_set(url, headers) по expire
    end
    R-->>API: CDN URL + заголовки
    API->>API: sign_audio_token() (HMAC, 6 ч)
    API-->>JS: {"stream_url": "/audio/{id}?t=..."}
    JS->>JS: audio.src = stream_url; audio.play()
    JS->>API: GET /audio/{id}?t=...
    API->>R: get_stream_url() ещё раз (обычно cache hit)
    API->>CDN: GET cdn_url с Range: bytes=0-
    CDN-->>API: 206 + байты
    API-->>JS: StreamingResponse (байты, без диска)
    JS-->>U: событие 'playing' → setLoading(false), звук
```

---

## 4. Слой 1 — как трек вообще появляется на экране

- **Данные**: `GET /api/search` (`app/main.py:664`) вызывает
  `search.search_songs()` (или `search_videos()` для Extended) через
  `run_in_threadpool`. Ответ — массив треков одной формы:
  `video_id, title, artist, artist_id, duration_seconds, thumbnail_url`
  (+ `kind: "video"` для видео).
- **Состояние клиента**: `state.search` (`app.js:291`), статусы
  `idle | loading | done | error`.
- **Отрисовка**: `renderHome()` (`app.js:1012`) строит `ul.track-list` из
  `s.results.map(track => trackRow(...))`.
- **Строка трека**: `trackRow()` (`app.js:408`) — это и есть «место, где
  пользователю виден трек». Внутри:
  - `button.track-play` с `onClick: opts.onPlay` (`app.js:410–415`) — главный
    обработчик нажатия;
  - обложка `thumb()`, название, артист (может быть ссылкой на профиль),
    бейдж `Video`, длительность, сердечко, «⋯».
- **Кто передаёт `onPlay`**:
  - поиск: `playRadio(track)` (`app.js:1080–1086`);
  - избранное: `playList(items, i, 'Favorites')` (`app.js:1230`);
  - плейлист: `playList(tracks, i, pl.name)` (`app.js:1310`);
  - популярные у артиста / альбом / shared: `app.js:1383`, `:1436`, `:1464`.

`trackRow` — единственная точка, где «видимость» трека превращается в
действие. Никакой другой механизм не открывает воспроизведение.

---

## 5. Слой 2 — нажатие: `playRadio` / `playList` → `startTrack`

```js
// app.js:1953
function playRadio(track) {
  player.mode = 'radio';
  player.radioKind = SearchTabs.isVideoTrack(track) ? 'video' : 'song';
  player.queue = [];              // очередь заполнится уже во время игры
  startTrack(track);
}

// app.js:1963
function playList(tracks, index, sourceName) {
  player.mode = 'list';
  player.queue = tracks.slice(index + 1);
  startTrack(tracks[index]);
}
```

`startTrack()` (`app.js:1818`) — центральная функция воспроизведения. Она
делает всё, что должно произойти **синхронно, до любого `await`**:

1. `unlockAudio()` (`app.js:1648`) — первый тап проигрывает 0.1 с тишины
   (`SILENT_WAV`), чтобы `<audio>` получил media-permission; без этого
   последующие автопереходы не смогут вызвать `play()`.
2. `stopPlaybackNow()` (`app.js:1804`) — старый трек замолкает **сразу**, он
   не должен звучать во время resolve.
3. `prefetchQueue.length = 0` — нажатие не должно соревноваться с
   фоновыми подогревами.
4. `seq = ++player.loadSeq` — номер загрузки; все `await` проверяют
   `seq === player.loadSeq`, поэтому устаревшая загрузка не «догоняет» новый
   трек.
5. Сброс состояния (`recorded`, `forcedEnd`, `format`, `triedFallback`),
   применение trim (`player.startAt`), `renderPlayer()`,
   `markCurrentRows()`, `updateMediaSession()`.
6. `setLoading(true)` (`app.js:1811`) — включает `.is-loading` на мини- и
   полноэкранном плеере, то есть «крутилку».

Затем:

```js
const url = await streamLink(track, player.format);
audio.src = url;
applyStartSeek();
await audio.play();
```

и в `finally` — `setLoading(false)`, если `seq` ещё актуален.

`togglePlay()` (`app.js:2058`) во время загрузки специально **ничего не
делает** (`if (!player.current || player.loading) return;`) — нельзя
поставить на паузу то, что ещё не начало играть.

---

## 6. Слой 3 — получение ссылки: `streamLink()` и два уровня кэша

`streamLink(track, format, {prefetch})` (`app.js:1732`) — единственное место,
где клиент просит аудио.

- Ключ `"${video_id}:${format}"`; успешные ссылки лежат в `player.links`
  (Map) с TTL `LINK_LIFETIME_MS = 5 ч` (`app.js:33`; сервер подписывает
  ссылки на 6 ч).
- Если ссылка уже есть и не истекла — **сеть не нужна вообще**.
- Если по этому ключу уже есть запрос в `player.inflight` — он
  **переиспользуется, даже для нажатия**. Второй resolve дублировал бы
  extraction и повышал риск bot-check (`app.js:1736–1740`).
- Иначе: `GET /api/stream/{id}?format=opus|aac`, при `prefetch` добавляется
  `&prefetch=1`.

Формат выбирает `frontend/audio-format.js`:
iOS/iPadOS → `aac`, остальные → `opus` только при
`canPlayType('audio/webm; codecs="opus"') === 'probably'`, иначе `aac`
(`audio-format.js:19`). Успешный формат запоминается в `preferredFormat`,
чтобы не платить вторым resolve (`app.js:1635`).

### Клиентский prefetch следующего трека

- `prefetchUpcoming()` (`app.js:1795`) вызывается из события `playing`
  (`app.js:2467`), то есть **с самого начала текущего трека**, а не только
  под конец.
- Ограничение `PREFETCH_LIMIT = 1` (`app.js:1758`): одновременно живёт
  максимум один фоновый запрос, чтобы не множить extraction и bot-check.
- Дополнительный повтор: в `timeupdate` (`app.js:2473`), если до конца
  осталось меньше `PREFETCH_SECONDS = 15` с (`app.js:30`) и этот трек ещё
  не подогревался — один повторный запрос.
- `next()` (`app.js:2019`) сначала останавливает звук и включает
  `setLoading(true)`, потом (для радио) может дождаться `refillRadio(true)`,
  и только затем `startTrack(upcoming)`. Если трек был подогрет, resolve
  мгновенный; если нет — ожидание как у обычного нажатия.

---

## 7. Слой 4 — сервер: `/api/stream` и `/audio`

### `GET /api/stream/{video_id}` (`app/main.py:778`)

1. `stream_limiter.check(user.id)` — 60 запросов/мин.
2. `resolver.get_stream_url(video_id, fmt, prefetch=...)` в threadpool.
   Смысл: **разрешить трек сразу**, чтобы ошибка (404/502/503) пришла до
   начала воспроизведения, а не из `<audio>`.
3. Ошибки превращаются в контракт:
   - `BotCheckError` → 503 `bot_check`;
   - `UnavailableError` → 404 `unavailable`;
   - `TransientResolveError` / любое другое → 502 `upstream_error`.
4. `resolve_ms` пишется в лог `api_stream … resolve_ms=` и в заголовок
   `Server-Timing` (`main.py:823–831`) — это главная метрика ожидания.
5. `_schedule_cdn_warm(cdn_url, headers)` (`main.py:835`) — фоновая
   одно-байтовая Range-запрос к CDN, чтобы заполнить keep-alive пул до того,
   как браузер попросит `/audio` (`_warm_cdn`, `main.py:172`). Ответ
   пользователю не блокирует.
6. `auth.sign_audio_token(...)` — HMAC по `video_id + format + user + expiry`
   (6 ч). `<audio>` не умеет отправлять заголовки авторизации, поэтому
   подпись живёт в самой ссылке.
7. Ответ: `{"video_id", "format", "stream_url": "/audio/{id}?t=…"}`.

### `GET /audio/{video_id}` (`app/main.py:876`)

Это relay: сервер **никогда не хранит файлы**, только переливает байты.

1. Проверка подписанного токена (`auth.verify_audio_token`).
2. `resolver.get_stream_url(...)` вызывается **ещё раз** — обычно это cache
   hit, но это второй барьер, если ссылка истекла между запросами.
3. Range-заголовок:
   - если браузер прислал `Range` — он пробрасывается (нужен для seek);
   - если **не прислал** — сервер сам подставляет `Range: bytes=0-`.
     Причина: обычный 200 Cloudflare-туннель буферизует на несколько
     секунд, а 206 начинает стримить сразу (`main.py:923–930`).
4. `client.send(..., stream=True)` → `StreamingResponse(_relay(...))`.
5. Если CDN ответил 403/410 (URL истёк/отозван) — `resolver.invalidate()`
   и **одна повторная попытка** с новым resolve (`main.py:939–944`).
6. `_relay()` (`main.py:845`) пишет `audio_relay … resolve_ms cdn_ms
   first_chunk_ms total_ms bytes` — метрика «сколько ждать первый байт» и
   «сколько трафика ушло» (egress, ~5 МБ на трек).

---

## 8. Слой 5 — серверный resolve: `app/resolver.py`

`get_stream_url()` (`resolver.py:1293`) — самая «дорогая» часть ожидания.

### Кэш и блокировки (`resolver.py:1343–1402`)

- Негативный кэш (`:unavailable`, 1 ч) и позитивный кэш
  (`<id>` / `<id>:aac`, TTL из `expire` URL) — `app/cache.py`.
- Если bot-check «активен» (`_BOT_CHECK_COOLDOWN`, 60 с) — свежий resolve
  блокируется, но **закэшированные ссылки продолжают играть**.
- `_resolve_lock(key)` — один `threading.Lock` на ключ: одновременные
  `/api/stream` и `/audio` для одного трека делят один extraction.
- `_RESOLVE_SEMAPHORE` (2, или 4 при `SEARCH_PREFETCH_PARALLEL=1`) —
  интерактивные resolve.
- `_EXTRACT_SEMAPHORE` (3, или 4) — все extraction yt-dlp, включая canary.
- `_PREFETCH_GUARD` (1) и `_PREFETCH_EXTRACT_SEMAPHORE` (1) — фоновая работа
  никогда не занимает слот, который нужен нажатию.
- `_CANARY_SEMAPHORE` (1) — канарейка отдельно.

### Гонка клиентов (`_resolve_tap` → `_resolve_parallel`, `resolver.py:930`)

- Одновременно запускаются наборы клиентов `("web","default")`,
  `("default",)`, `("web_embedded","default")` (`resolver.py:169–173`).
  `web` даёт muxed itag 18 (обычно без gate), `default` даёт audio-only
  251/140. Каждый набор обязан содержать `default` — после изменений
  YouTube 2026.10 отдельные `web`/`web_embedded` возвращают только
  muxed/SABR и падают с «Requested format is not available».
- Побеждает первый набор, давший формат, доступный **сейчас**
  (`_usable_now`). Жёсткий лимит гонки — `_MAX_TAP_EXTRACT_WAIT = 12 с`
  (`resolver.py:150`).
- `_pick_format` выбирает 251 (Opus) → 140 (AAC) → 18 (muxed MP4/AAC) с
  учётом `prefer`. itag 18 может быть выбран намеренно, если audio-only
  закрыт gate, но 18 доступен минимум на 1.5 с раньше — так звук начинается
  сразу, пусть и с большим битрейтом/трафиком.

### Pre-roll gate (`_wait_until_available`, `resolver.py:1165`)

- YouTube возвращает `available_at` — до этого времени CDN отвечает 403.
  Свежий resolve не помогает: новый URL несёт новый gate.
- Если ждать больше `_MAX_TAP_GATE_WAIT = 5 с` (`resolver.py:145`) —
  бросается `TransientResolveError`, **не** `UnavailableError`: трек не
  попадает в негативный кэш и его можно повторить.
- Наблюдаемые gate — 4–5 с; 2 с (`_MAX_AVAILABILITY_WAIT`,
  `resolver.py:140`) — порог для serial/fallback путей.

### Prefetch-путь (`_resolve_prefetch`, `resolver.py:1067`)

Фоновая подогрева не запускает гонку: она проходит те же наборы клиентов
**последовательно**, чтобы не отнимать extraction-слоты у нажатия, и
поддерживает `should_stop` — отменённая работа останавливается между
попытками и перед ожиданием gate.

---

## 9. Слой 6 — воспроизведение и автопереходы

- `audio` — обычный `<audio id="audio" preload="auto">` (`index.html:144`).
- `'playing'` (`app.js:2457`):
  - `player.playing = true`, `setLoading(false)` — «крутилка» уходит;
  - повторная регистрация `MediaSession` (iOS игнорирует обработчики,
    зарегистрированные до начала звука);
  - `prefetchUpcoming()` — подогрев следующего;
  - запись в историю `POST /api/history` (один раз на трек).
- `'timeupdate'` (`app.js:2473`): прогресс, трим-границы, MediaSession
  позиция, принудительное завершение на iOS (двойная duration) и
  fallback-подогрев следующего трека за 15 с до конца.
- `'ended'` → `next({auto:true})` (`app.js:2520`).
- `next()` / `prev()` (`app.js:2019`, `:2044`): стоп → `setLoading(true)` →
  refill радио (если очередь пуста) → `startTrack`.
- `jumpTo(i)` (`app.js:2068`) — тап по строке в «Up next»: срезает очередь
  и стартует выбранный трек тем же `startTrack`.

---

## 10. Что отвечает за время ожидания — полный бюджет

Ожидание = сумма (не всех, но многих) этих этапов:

| Этап | Типично | Кто и где | Как уменьшается |
|---|---|---|---|
| `unlockAudio` (только первый тап) | ~0 мс | `app.js:1648` | одноразовый |
| `POST /api/history` и прочее до звука | не блокирует | `app.js:2470` | — |
| Поиск, если трек только что найден | 0.3–2 с | `app/search.py`, `/api/search` | TTL-кэш, prefetch |
| yt-dlp extraction (гонка клиентов) | ~2–3 с | `resolver.py:930` | preprocessed player cache (`YTDLP_CACHE_DIR`), пропуск при cache hit |
| Первый трек после смены player-версии | ~3 с | `resolver.py` | кэш плеера в `/data/cache` (первые 3 файла) |
| Ожидание gate (`available_at`) | 0–5 с | `resolver.py:1165` | гонка клиентов (другой клиент часто без gate), itag 18 |
| `/audio`: повторный resolve | ~0 мс при cache hit | `main.py:905` | кэш URL (TTL из `expire`) |
| `/audio`: первый байт CDN | 100–500 мс | `main.py:845` `_relay` | `_warm_cdn` 1-байтовым Range-запросом |
| Cloudflare-туннель | 0 или секунды | `main.py:923` | сервер всегда просит `Range: bytes=0-`, получает 206 |
| Буферизация `<audio>` до звука | ~0.2–0.5 с | браузер | `preload="auto"` |

Ключевые константы, которые задают «сколько максимум ждать»:

| Константа | Значение | Файл |
|---|---|---|
| `_MAX_TAP_EXTRACT_WAIT` | 12 с (гонка extraction) | `resolver.py:150` |
| `_MAX_TAP_GATE_WAIT` | 5 с (ожидание pre-roll gate) | `resolver.py:145` |
| `_MAX_AVAILABILITY_WAIT` | 2 с (serial/fallback) | `resolver.py:140` |
| `_RESOLVE_CONCURRENCY` | 2 (4 с параллельным prefetch) | `resolver.py:285` |
| `_EXTRACT_CONCURRENCY` | 3 (4) | `resolver.py:295` |
| `_BOT_CHECK_COOLDOWN` | 60 с | `resolver.py:132` |
| `_NEGATIVE_TTL` | 1 ч | `resolver.py:131` |
| `PREFETCH_SECONDS` | 15 с до конца трека | `app.js:30` |
| `LINK_LIFETIME_MS` | 5 ч | `app.js:33` |
| `AUDIO_LINK_TTL` | 6 ч | `main.py:94` |
| `SEARCH_PREFETCH_SETTLE_SECONDS` | 1 с | `main.py:126` |

---

## 11. Два prefetch-механизма (важно не путать)

### 11.1 Серверный prefetch результатов поиска

- `app/prefetch.py`, класс `SearchPrefetcher` (`prefetch.py:64`).
- Включается `SEARCH_PREFETCH_ENABLED=1` (по умолчанию), запускается в
  `lifespan` (`main.py:379`).
- `api_search` после ответа вызывает `enqueue_results(...)`
  (`main.py:679–688`) с `top_n=3`, `queue_size=12`, `workers=1`.
- Свойства:
  - settle 1 с (`prefetch.py:233`): новая поисковая выдача того же
    пользователя «перебивает» старую до того, как она займёт extraction-слот;
  - дедупликация одинаковых наборов за 1 с;
  - `should_stop` — отменённая работа не доходит до кэша;
  - `BotCheckError` → очередь дренится целиком (`prefetch.py:350`).
- Смысл: топ-3 результата уже лежат в кэше резолвера, когда пользователь
  нажимает первую строку.

### 11.2 Клиентский prefetch следующего трека

- `prefetchTrack` / `prefetchUpcoming` (`app.js:1781`, `:1795`), лимит 1
  параллельный запрос, `&prefetch=1`.
- Стартует при `'playing'` текущего трека и повторяется за 15 с до конца.
- Смысл: автопереход и кнопка «next» не платят за холодный resolve.

Любой prefetch идёт **тем же** `streamLink()` → `/api/stream`, только с
флагом `prefetch`, и на сервере попадает в `_resolve_prefetch` с отдельными
семафорами — поэтому нажатие никогда не стоит в очереди за фоновой работой.

---

## 12. Ошибки и их влияние на ожидание

| Ситуация | Сервер | Клиент |
|---|---|---|
| YouTube просит bot-check | 503 `code=bot_check`, 60 с cooldown | `player.botCheck = true`, prefetch-очередь очищается, тост «Music service is temporarily unavailable» (`app.js:1875`) |
| Трек/формат недоступен | 404 `unavailable` (негативный кэш 1 ч) | тост + авто-скип через 1.2 с; `MAX_FAILED_IN_ROW = 3` — после трёх подряд игра останавливается |
| Gate длиннее лимита / сеть | 502 `upstream_error` (`TransientResolveError`) | тост + авто-скип (трек не негативно закэширован, можно повторить) |
| 429 | rate limit 60/мин (stream) | «Too many requests…» (`app.js:235`) |
| WebM/Opus не декодируется или сетевой сбой | — | один повтор как AAC: `fallbackToAac()` (`app.js:1900`), `onMediaError()` (`app.js:1938`) |
| CDN 403/410 на `/audio` | `resolver.invalidate()` + один повторный resolve | — |

`errorMessage()` (`app.js:235`) переводит контракт ошибок в тексты для
пользователя; детали upstream в ответ не попадают.

---

## 13. Где смотреть реальные цифры

- `api_stream … resolve_ms=` — сколько занял resolve до ответа
  (`main.py:824`).
- `Resolver: … outcome=ready|gated clients=parallel(...)|prefetch(...)
  extract_ms=… gate_ms=… itag=…` (`resolver.py:1023`) — кто выиграл гонку и
  сколько стоили extraction и gate.
- `audio_relay … resolve_ms cdn_ms first_chunk_ms total_ms bytes`
  (`main.py:863`) — путь байтов и egress.
- Заголовок `Server-Timing` на `/api/stream` (`resolve`) и `/audio`
  (`resolve`, `cdn`) — можно читать прямо в DevTools.
- `GET /health` — состояние резолвера (`ok | bot_check | degraded`,
  активный cookie-аккаунт, `last_error_class`).

---

## 14. Итоговая карта ответственности

| Вопрос | Ответ | Файл |
|---|---|---|
| Где пользователь видит трек | `trackRow` → `renderHome`/`playList`-экраны | `frontend/app.js:408`, `:1012` |
| Что происходит при нажатии | `onClick: opts.onPlay` → `playRadio` / `playList` → `startTrack` | `app.js:414`, `:1953`, `:1963`, `:1818` |
| Кто просит аудио | `streamLink()` | `app.js:1732` |
| Кто разрешает CDN-URL | `resolver.get_stream_url` + `_resolve_tap` | `app/resolver.py:1293`, `:1041` |
| Кто отдаёт байты браузеру | `/audio` relay + `_relay` | `app/main.py:876`, `:845` |
| Кто показывает «крутилку» | `setLoading` + `.is-loading` spinner | `app.js:1811`, `style.css:698` |
| Кто управляет таймаутами ожидания | константы `_MAX_TAP_*`, семафоры, gate-wait | `app/resolver.py:140–150`, `:285–318` |
| Кто сокращает ожидание | серверный prefetch топ-3 и клиентский prefetch следующего | `app/prefetch.py`, `app.js:1781` |
| Кто решает Opus vs AAC | `chooseFormat` + `fallbackToAac` | `audio-format.js:19`, `app.js:1900` |

---

## 15. Известные ограничения, связанные с ожиданием

Из `docs/PROJECT_STATUS.md` (на момент написания документа):

- **PREFETCH-001** — prefetch может стоять за устаревшей in-flight задачей, а
  нажатие затем ждёт холодный resolve, соревнуясь за слоты.
- **PREFETCH-002** — параллельные extraction могут перезаписывать общий
  `cookies.txt`.
- **RESOLVER-001** — `FormatUnavailableError` при неверном наборе клиентов;
  лечение: `YTDLP_PLAYER_CLIENTS=web,default`, `format="all"`, все наборы
  содержат `default`.
- Параллельный prefetch в production выключен (`SEARCH_PREFETCH_PARALLEL=0`).
- Первый трек после смены player-версии платит полный анализ (~3 с вместо ~2).
- Если audio-only закрыт gate, может уйти muxed itag 18: быстрый старт, но
  больше трафика и ниже битрейт.
