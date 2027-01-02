# TESTING.md — как проверяется Lammot

Практическая инструкция: что и как проверяется перед merge, во время деплоя и после него.
Все команды ниже реально используются в этом проекте. Если проверки нет — это написано прямо.

Обозначения:
- `<branch>` — рабочая ветка, `<PR>` — номер пулл-реквеста.
- `<DOMAIN>` — значение `DOMAIN` из `/opt/lammot/.env` на сервере (не секрет, но и не хардкодим).
- Локально Python-интерпретатор — `./venv/bin/python` (в `PATH` может не быть `python`).
- SSH-алиас VPS — `lammot-vps` (описан в `~/.ssh/config`, адрес и ключ в репозиторий не попадают).
- Документ для владельца (простыми словами, актуальный отчёт) — [PROJECT_STATUS.md](PROJECT_STATUS.md).

---

## 1. Подключение к VPS по SSH

Откуда берутся параметры:

| Что | Где задано | В документации/репо |
|---|---|---|
| Адрес сервера, пользователь | `~/.ssh/config`, блок `Host lammot-vps` | не хранятся |
| Приватный ключ | `IdentityFile` в том же блоке (`~/.ssh/lammot_vps`, права `600`) | не хранится |
| Публичный ключ | `/root/.ssh/authorized_keys` на VPS | не хранится |

Блок в `~/.ssh/config` (пример без значений):

```
Host lammot-vps
    HostName <IP-адрес VPS>
    User root
    IdentityFile ~/.ssh/lammot_vps
    IdentitiesOnly yes
```

`IdentitiesOnly yes` обязателен: на машине несколько ключей, без него ssh перебирает их и получает `Permission denied (publickey)`.

Проверка подключения (неинтерактивно, чтобы агент не ждал ввода):

```bash
ssh -o BatchMode=yes -o ConnectTimeout=10 lammot-vps 'hostname; whoami'
```

Успех — строка с именем хоста и `root` и код возврата 0.
`Permission denied (publickey,password)` — ключ не добавлен в `/root/.ssh/authorized_keys` (или пользователь другой). Проверить отпечаток: `ssh-keygen -lf ~/.ssh/lammot_vps.pub`.

Что агент делает сразу после подключения (всё read-only):

1. `hostname; whoami` — подтверждение, что это тот сервер.
2. Ресурсы: `nproc`, `free -h`, `df -h /`.
3. Состояние git в `/opt/lammot`: `git log --oneline -1`, `git status --short`.
4. Контейнеры: `docker compose ps --format 'table {{.Name}}\t{{.Image}}\t{{.Status}}'`.
5. Доступность приложения и резолвера: `/healthz` и `/health` (раздел 2).
6. Логи (раздел 3) — только последние записи, без ротации и без чистки.
7. Проверка БД через `app.migration --verify` (read-only, раздел 2).

Запрещено на сервере: `docker compose down -v`, `git clean -fd`, удаление `data/`, чтение/печать `BOT_TOKEN` и cookies в вывод, любые записи в БД, `docker compose exec ... yt-dlp --cookies /data/cookies.txt` (CLI перезаписывает файл cookies на выходе!).

---

## 2. Проверка состояния VPS

Сервер: VPS nano G11s, 2 vCPU / ~2 ГБ RAM, Ubuntu 24.04. Прод лежит в `/opt/lammot`:

| Команда | Норма | Признак проблемы |
|---|---|---|
| `nproc` | `2` | меньше — сервер не тот |
| `free -h` | total ~1.9Gi, available ≥ 400Mi | available < 200Mi — риск OOM; смотреть `docker stats` |
| `df -h /` | занято < 80 % (обычно < 10 %) | > 80 % — чистить образы/бэкапы, не `data/lammot.db` |
| `cd /opt/lammot && git log --oneline -1` | HEAD = `origin/main` | другая ревизия — деплой не прошёл/не запускался |
| `git status --short` | пусто (`data/` в `.gitignore`) | изменённые отслеживаемые файлы — ручные правки на сервере |
| `docker compose ps` | `app` — `Up ... (healthy)`, `caddy` — `Up`, `bgutil` — `Up` | `unhealthy`, `Restarting`, `Exited`, отсутствует сервис |
| `docker compose exec -T app python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read().decode())"` | `{"ok":true}` | таймаут/ошибка — приложение не отвечает |
| `curl -fsS https://<DOMAIN>/healthz` (снаружи) | `{"ok":true}` | ошибка TLS/502 — caddy или сеть |
| `curl -fsS https://<DOMAIN>/health` | `"status":"ok"`, `"reason":"canary_ok"` (или `"ok"`), `active_account":"primary"` | `bot_check`, `degraded`, `reason` `canary_cdn_blocked`/`canary_bot_check` — см. раздел 3 |
| `docker compose exec -T app python -m app.migration --verify /data/lammot.db` | `"integrity": "ok"` и ненулевые counts | `integrity` ≠ ok — не трогать прод, восстанавливать из `data/backups` |
| `crontab -l \| grep -v '^#'` | строка `15 3 * * * cd /opt/lammot && ./deploy/backup.sh >> /root/lammot-backup.log 2>&1` | нет строки — бэкапы не идут |
| `ls -lt /opt/lammot/data/backups \| head` | свежий `lammot-*.db` (права `600`) за последние сутки | старше суток — смотреть `/root/lammot-backup.log` |
| `grep -E '^(DOMAIN\|PUBLIC_URL\|DATABASE_PATH\|APP_MEM_LIMIT\|BGUTIL_BASE_URL\|YTDLP_EXTRACT_CONCURRENCY\|YTDLP_COOKIES_FILE)=' /opt/lammot/.env` | `DATABASE_PATH=/data/lammot.db`, `BGUTIL_BASE_URL=http://bgutil:4416`, `APP_MEM_LIMIT=1400m`, `YTDLP_EXTRACT_CONCURRENCY=2` | значения по умолчанию/пусто — проверить `docker-compose.yml` и `.env` |

Порты: наружу опубликованы только `80` и `443` (колонка `PORTS` в `docker compose ps` у `caddy`); `app:8000` и `bgutil:4416` — только внутри compose-сети (`expose`, не `ports`).

Сетевые/процессные проверки, которых нет в проекте (не выдумывать): `netstat`/`ss`-аудит, `ufw status`, `systemd`-юниты приложения (приложение живёт только в Docker), мониторинг CPU-графиков. Отдельного healthcheck у `bgutil` нет — его живость видна по `docker compose ps` и по логам раздела 3.

---

## 3. Проверка логов

Источники:

| Что | Где / команда (на сервере) |
|---|---|
| Приложение (uvicorn, FastAPI, resolver) | `cd /opt/lammot && docker compose logs --tail=100 app` |
| PO-token провайдер | `docker compose logs --tail=30 bgutil` |
| Caddy (TLS/прокси) | `docker compose logs --tail=50 caddy` |
| Бэкапы (cron) | `tail -20 /root/lammot-backup.log` |
| Системные журналы | используются только точечно: `journalctl -u docker -n 30` при падении Docker |

Полезные выборки:

```bash
# ошибки и предупреждения за сутки
docker compose logs --since 24h app 2>&1 | grep -Ei "error|traceback|exception|warning|403|502|bot_check|degraded" | tail -30

# события резолвера и воспроизведения
docker compose logs --since 1h app 2>&1 | grep -E "api_stream|audio_start|audio_relay|cdn_warm|Resolver:" | tail -20

# старт приложения и вебхук
docker compose logs --tail=200 app 2>&1 | grep -E "webhook|menu button|Started server"
```

Как читать основные строки:

| Строка | Значение |
|---|---|
| `Telegram webhook and menu button set for https://<DOMAIN>` | старт прошёл, вебхук установлен |
| `api_stream video_id=... format=opus resolve_ms=...` | резолв успешен (200 от `/api/stream`) |
| `Resolver: ... outcome=ready ... itag=251\|140\|18` | формат выбран |
| `cdn_warm status=206` | CDN отдаёт байты — стрим рабочий |
| `cdn_warm status=403` + `Audio: CDN answered 403` | CDN блокирует: нет валидной сессии cookies и/или PO-токена (см. AUDIO-403) |
| `audio_relay ... bytes=NNN` | байты реально ушли клиенту |
| `Resolver: switched to <account> cookies` | резолвер переключился на резервные cookies |
| `cookies: user=... target=primary result=replaced` | владелец обновил cookies через `/cookies` |
| `bgutil-1 \| Started POT server (v2.0.2) on address 0.0.0.0:4416` | провайдер токенов поднят |
| `bgutil-1 \| Generating POT for <video_id>` | токен запрошен (нормально 1–2 строки на трек) |

Классификация:

- **Критично** (стоп, разбираться до деплоя/продолжения): `Traceback`, `healthz` ≠ 200, контейнер не `healthy`/`Restarting`, `integrity` ≠ ok, массовые `Audio: CDN answered 403` на всех треках, `webhook` не выставлен после старта, `bot_check` в `/health`.
- **Предупреждение** (можно продолжать, зафиксировать): единичный `FormatUnavailableError`/`TransientResolveError` на конкретном треке, `cdn_warm 403` на URL из старого кэша (после обновления cookies), редкие `Resolver: switched`.

Что делает агент при проблеме: фиксирует строки лога (без токенов и URL с подписями), проверяет `/health` и БД, при регрессии после деплоя откатывает (`DEPLOY_SHA=<sha> ./deploy/deploy.sh`), заводит запись в `docs/PROJECT_STATUS.md` и не мержит PR, если ошибка воспроизводится на тестах.

---

## 4. Основные тесты проекта

Полный фактический набор (других проверок — линтера, mypy, flake8, prettier — в проекте **нет**):

| Проверка | Тип | Команда | Успех | При ошибке |
|---|---|---|---|---|
| Python unit/contract | unit + API + БД (ASGI-клиент, без сети) | `./venv/bin/python -m pytest -m "not integration" -q` | `383 passed, 3–4 deselected` (число растёт) | разобрать упавший тест, не коммитить; в CI — блокирует merge |
| JS-логика фронтенда | unit (встроенный раннер Node, без npm) | `node --test` | `150 pass, 0 fail` | то же; в CI job `node` |
| Интеграционные (настоящий YouTube Music) | integration | `./venv/bin/python -m pytest -m integration -v` | только по явному запросу; 3 теста `tests/test_search.py` + smoke | не в CI; ошибки сети/YouTube не считаются регрессией, смотреть текст |
| **Главный тест**: поиск → тап → играет | e2e-суррогат (Chromium + живой сервер) | см. ниже `tests/test_webview_smoke.py` | `1 passed` за ~13 с | блокирует релиз: значит на проде не играет |
| Ручной чек-лист WebView | manual (Telegram iOS/Android) | `docs/smoke-test.md` | все шаги OK на iOS и Android | релиз без прогона не выпускаем |
| Проверка БД | CLI, read-only | `docker compose exec -T app python -m app.migration --verify /data/lammot.db` | `integrity: ok` | не деплоить/не трогать данные, восстановить из бэкапа |
| Сборка/конфиг compose | статическая | `DOMAIN=example.com docker compose config --quiet` | код 0, пусто | ошибка YAML/переменных |
| Синтаксис shell | статическая | `bash -n deploy/deploy.sh && bash -n deploy/backup.sh` | код 0 | исправить до PR |
| CI GitHub Actions | auto | `.github/workflows/tests.yml` | оба job'а зелёные | merge заблокирован (required check `pytest`) |

Тестовые файлы: `tests/test_api.py` (контракты `/api/*`, `/audio`, вебхук, canary), `tests/test_database.py`, `tests/test_resolver.py` (yt-dlp замокан), `tests/test_auth.py`, `tests/test_bot.py`, `tests/test_search*.py`, `tests/test_migration.py`, `tests/test_radio.py`, `tests/test_search_prefetch.py`, плюс Python-обёртки, запускающие `node --test` для `tests/js/*.test.js` и `tests/audio-format.test.js`. Тесты используют `monkeypatch`/`patch`, реальных обращений к YouTube и Telegram в `not integration` нет.

Сборка образа проверяется фактически при деплое (`docker compose build --pull` в `deploy/deploy.sh`) и локально `docker compose build` (долго, не обязательно для doc-only PR).

### Главный тест проекта

`tests/test_webview_smoke.py::test_search_tap_first_result_and_play` — единственная автоматическая проверка, которая доказывает, что приложение **играет**, а не просто собирается: открывает Mini App в Chromium, подменяет `telegram-web-app.js` заглушкой с подписанным `initData`, ищет `E2E_QUERY`, нажимает Play у первого результата, ждёт `/api/stream` 200 и рост `currentTime` у `<audio>`.

```bash
# один раз на машине
./venv/bin/pip install -r requirements-e2e.txt
./venv/bin/python -m playwright install chromium

# прогон против прода (токен берём из /opt/lammot/.env на сервере, не печатаем)
E2E_BOT_TOKEN="$(ssh lammot-vps 'grep ^BOT_TOKEN= /opt/lammot/.env | cut -d= -f2-')" \
E2E_URL="https://<DOMAIN>" E2E_QUERY="Земфира" E2E_TIMEOUT=90 \
./venv/bin/python -m pytest -m integration tests/test_webview_smoke.py -v
```

Переменные: `E2E_URL` (по умолчанию `http://127.0.0.1:8000`), `E2E_BOT_TOKEN` (обязателен, иначе тест `skipped`), `E2E_QUERY`, `E2E_USER_ID` (по умолчанию `900000001` — синтетический пользователь), `E2E_TIMEOUT` (сек, по умолчанию `90`). Помни: против прода тест создаёт строку пользователя и записи истории для `E2E_USER_ID`.

Что тест **не** проверяет: настоящий Telegram WebView (автоплей, удвоение длительности на iOS, экран блокировки) — это только `docs/smoke-test.md` руками.

---

## 5. Проверка через GitHub и Pull Request

1. Ветка от актуального `main`, правки только по задаче:
   `git switch -c <branch>` → правки → `git add <files>` (не `git add -A`, чтобы не захватить чужое/секреты) → коммит.
2. Локальные проверки до PR: `./venv/bin/python -m pytest -m "not integration" -q`, `node --test`, при правках compose/скриптов — `docker compose config --quiet` / `bash -n`.
3. Diff и затронутые файлы: `git diff --stat main...HEAD`, `git diff main...HEAD`, `git status --short`. Проверяется: нет `.env*`, `cookies*`, `*.db`, нет секретов.
4. Пуш и PR (origin работает по SSH):
   `git push -u origin <branch>`
   `gh pr create --base main --head <branch> --title "..." --body "..."` — в теле: причина, что изменилось, как проверено, риски/откат.
5. CI: workflow `tests`, два job'а — `pytest` и `node`.
   `gh pr checks <PR> --watch --interval 20`
   Защита `main` требует обязательный check **`pytest`**; `node` сейчас тоже зелёный по факту, но в protection не входит (ограничение, зафиксировано).
6. Перед merge: `gh pr view <PR>` (или `gh api repos/<owner>/<repo>/pulls/<PR>`), убедиться что `mergeable` = true, `mergeable_state` не `dirty`, конфликтов нет.
   `mergeable_state: dirty` → влить `origin/main` в ветку: `git merge origin/main`, разрешить конфликты, прогнать тесты, запушить. `rebase`/force-push в проекте запрещены.
7. Merge: `gh pr merge <PR> --squash --delete-branch`.

Условия, при которых merge разрешён:

- локальные тесты зелёные (Python + при необходимости JS);
- CI `pytest` — зелёный (и `node` — зелёный);
- нет конфликтов с `main`;
- нет незакрытых критических находок ревью/известных багов, которые задевает PR;
- в ветке нет секретов и файлов из `.gitignore` (`.envOLD`, cookies, БД);
- если правка меняет поведение — обновлены тесты и `docs/PROJECT_STATUS.md`; если меняет деплой/инфраструктуру — обновлены `README.md`/`ARCHITECTURE.md`.

Если проверка упала: не мержить; при флаках в CI (`pytest` упал на тесте, локально зелёный) — перезапустить job (`gh run rerun <id>`), разобрать причину; при конфликтах — merge `main` в ветку, как выше.

---

## 6. Проверка после Merge и деплоя

Что автоматически: только CI на push в `main` (job `pytest` + `node`). **Автодеплоя в проекте нет** — деплой запускает агент/владелец вручную на VPS.

1. Убедиться, что merge попал в `main`:
   `git fetch origin && git log --oneline -2 origin/main` — верхний коммит ваш (squash).
2. Деплой (на сервере, из `main`):
   `ssh lammot-vps 'cd /opt/lammot && ./deploy/deploy.sh'`
   Что делает скрипт: `git fetch` + `git reset --hard origin/main` (или `DEPLOY_SHA`), сохраняет текущий образ как `lammot-app:prev`, снимает снапшот БД (`deploy/backup.sh`), `docker compose build --pull` (с `--no-cache` при `REBUILD=1` — нужно, если менялись зависимости), `docker compose up -d --wait --wait-timeout 180 --remove-orphans`; при неудаче сам откатывает контейнер на `lammot-app:prev` и выходит с кодом 1; затем пересоздаёт `caddy` (чтобы применился Caddyfile), `docker image prune -f`, печатает `docker compose ps` и проверяет `/healthz` изнутри контейнера.
3. Проверка после деплоя (агент запускает сам):
   - `ssh lammot-vps 'cd /opt/lammot && git log --oneline -1 && git status --short'` — HEAD совпадает с `origin/main`, дерево чистое;
   - `docker compose ps` — `app` healthy, `caddy` Up, `bgutil` Up;
   - `curl -fsS https://<DOMAIN>/healthz` → `{"ok":true}`;
   - `curl -fsS https://<DOMAIN>/health` → `status: ok`, `active_account` ожидаемый, `reason` без `bot_check`/`canary_cdn_blocked`;
   - логи: `docker compose logs --tail=100 app | grep -E "webhook|Traceback|error|Audio: CDN answered 403"` — есть `Telegram webhook and menu button set for ...`, нет трейсбеков и массовых 403;
   - БД: `docker compose exec -T app python -m app.migration --verify /data/lammot.db` → `integrity: ok`, counts не уменьшились против предыдущего прогона;
   - свежий бэкап: `ls -lt data/backups | head -3` — есть `lammot-*.db` момента деплоя, права `600`.
4. Smoke test (главный): `tests/test_webview_smoke.py` против прода — `1 passed`; при правках фронтенда/плеера дополнительно ручной чек-лист `docs/smoke-test.md` на iOS/Android.
5. Подтверждение версии: HEAD на сервере = смерженный коммит, `/health` ок, smoke прошёл, в логах есть `audio_relay ... bytes=` для реального прослушивания.

Если после деплоя проблема:

- откат кода: `DEPLOY_SHA=<предыдущий sha> ./deploy/deploy.sh` (или вернуть образ `lammot-app:prev` и `up -d`);
- откат БД (только если миграция/данные повреждены): остановить стек, удалить `lammot.db-wal`/`-shm`, положить снапшот из `data/backups` как `lammot.db`, поднять стек;
- зафиксировать инцидент в `docs/PROJECT_STATUS.md`.

---

## 7. Общий алгоритм тестирования

1. Получить задачу и актуальный `main`: `git switch main && git pull --ff-only` (origin — SSH).
2. Создать ветку: `git switch -c <branch>`.
3. Написать/поправить тест (TDD): сначала падающий, затем реализация.
4. `git diff --stat main...HEAD` и `git diff main...HEAD` — ревью своих изменений, поиск секретов/лишних файлов.
5. Локальные тесты: `./venv/bin/python -m pytest -m "not integration" -q`; `node --test` (если трогался фронтенд); `docker compose config --quiet` / `bash -n` при инфраструктурных правках.
6. Обновить `docs/PROJECT_STATUS.md` (баг/фича/решение) и документацию, если поведение или деплой изменились.
7. Коммит, `git push -u origin <branch>`, `gh pr create`.
8. `gh pr checks <PR> --watch` — дождаться `pytest` и `node`; проверить `mergeable`/отсутствие конфликтов.
9. `gh pr merge <PR> --squash --delete-branch` — только при зелёных обязательных проверках.
10. `git fetch origin && git log --oneline -2 origin/main` — подтвердить merge.
11. `ssh lammot-vps 'cd /opt/lammot && ./deploy/deploy.sh'` — деплой (простой ~2 с на пересоздание caddy).
12. Проверки сервера: `git log -1`, `docker compose ps`, `/healthz`, `/health`, `app.migration --verify`, свежий бэкап.
13. Логи: `docker compose logs --tail=100 app` (и `bgutil`/`caddy` при необходимости) — без трейсбеков и 403.
14. Главный тест: `tests/test_webview_smoke.py` против прода.
15. Ручной чек-лист `docs/smoke-test.md` на реальном Telegram WebView (iOS/Android) — перед релизом/после правок плеера.
16. Зафиксировать результат (таблица из чек-листа — в PR/задачу; закрыть баг в `PROJECT_STATUS.md`).

---

## 8. Чек-листы

### Перед merge

- [ ] Ветка от свежего `main`, в diff только файлы задачи.
- [ ] `./venv/bin/python -m pytest -m "not integration" -q` — зелёный.
- [ ] `node --test` — зелёный (если затронут фронтенд; в CI гоняется всегда).
- [ ] `docker compose config --quiet` и `bash -n deploy/*.sh` — ок (если правились).
- [ ] CI: `pytest` зелёный, `node` зелёный, конфликтов нет (`mergeable_state` ≠ `dirty`).
- [ ] Секретов и ignored-файлов в diff нет (`.env*`, `cookies*`, `*.db`, `data/`).
- [ ] `docs/PROJECT_STATUS.md` обновлён; при изменении деплоя — `README.md`/`ARCHITECTURE.md`.

### После деплоя

- [ ] `cd /opt/lammot && git log --oneline -1` = смерженный коммит, `git status --short` пуст.
- [ ] `docker compose ps`: `app` healthy, `caddy` Up, `bgutil` Up.
- [ ] `/healthz` → `{"ok":true}`; `/health` → `status: ok`, без `bot_check`/`canary_cdn_blocked`.
- [ ] В логах есть `Telegram webhook and menu button set for ...`, нет `Traceback` и массовых `Audio: CDN answered 403`.
- [ ] `app.migration --verify /data/lammot.db` → `integrity: ok`, counts не просели.
- [ ] Свежий `data/backups/lammot-*.db` (права `600`) и строка в `/root/lammot-backup.log`.
- [ ] `tests/test_webview_smoke.py` против прода — `1 passed`.
- [ ] Ручной чек-лист `docs/smoke-test.md` пройден на iOS и Android (перед релизом).

---

## 9. Ограничения и известные пробелы

- Настоящий Telegram WebView не автоматизируется (нет хуков, нужен Appium + устройство) — только ручной чек-лист `docs/smoke-test.md`. Chromium-суррогат его не заменяет.
- Линтера, форматтера и проверки типов (ruff/mypy/black) в проекте нет — «зелёный» = только тесты.
- Staging-окружения нет: smoke-тест ходит в прод и создаёт синтетического пользователя `E2E_USER_ID` (по умолчанию `900000001`) с записями истории.
- Автодеплоя нет: CI проверяет PR/push, но на VPS код ставится вручную `./deploy/deploy.sh`.
- В branch protection обязательным является только check `pytest`; job `node` зелёный, но не защищён — проверять глазами в `gh pr checks`.
- `bgutil` без healthcheck: его падение видно по `docker compose ps` и по `cdn_warm status=403`/`Audio: CDN answered 403` в логах приложения.
- Cookies YouTube живут ограниченное время (ротация сессии Google); их протухание видно как `Resolver` bot check / `canary_cdn_blocked` и требует нового `/cookies` от владельца.
- Проверки «снаружи» (`curl https://<DOMAIN>/...`) выполняются с машины агента; если у машины нет доступа в интернет/к домену — использовать `curl` изнутри контейнера или на сервере.

---

## 10. Мониторинг: `/status` и host-коллектор

`/status` отвечает только владельцу (id из `OWNER_TG_IDS`, fallback —
`OWNER_TG_ID`) через тот же webhook, что и `/start`. Отчёт собирается в фоне:
webhook отвечает 200 сразу, тяжёлые проверки идут в `asyncio.create_task`.

### Источники данных (всё read-only)

| Раздел | Источник | Что проверяется |
|---|---|---|
| Бот | `/healthz`, `getMe` (кэш 5 мин), `data/ops/*.jsonl` | отвечает ли приложение, uptime контейнера, рестарты 24 ч, cold start |
| Сервер | `data/ops/ops-YYYYMMDD.jsonl` | CPU, RAM, диск, uptime хоста, недоступность по пропускам сэмплов |
| База | `PRAGMA quick_check(1)` (раз в час), файл и WAL | целостность, размер, counts (users/favorites/playlists/playlist_tracks) |
| Хранилище | `os.statvfs(/data)`, размеры каталогов | свободное место, `cache/`, `backups/`, cookies, monitoring; «аудио не хранится» |
| Музыка | состояние резолвера, canary, версия yt-dlp, `bgutil /ping` | `bot_check`/`degraded`, свежесть canary, PO-провайдер |
| Ошибки | `data/monitoring/errors.jsonl` | WARNING+ из логов за 24 ч, группировка, `E-xxxxxxxx` |
| Производительность | `data/monitoring/perf.jsonl` | резолв, CDN, первый байт, canary; warm/cold, avg/median/p95 за 7 дней |
| Обновление | build args образа, `data/deploy.json` | commit в образе, дата/результат деплоя, ссылки commit/PR |

Правила: проверка с таймаутом (`MONITOR_CHECK_TIMEOUT`, по умолчанию 2 с);
исключение/нет данных → `UNKNOWN`, а не `PASS`; кэш TTL (процесс 5 с, host
30 с, БД и хранилище 60 с, обновления 300 с) хранит исходное `measured_at`;
состояние canary читается без кэша. `/healthz` не менялся: на нём висит compose healthcheck.
`/readyz` — отдельный endpoint с пингом БД, в healthcheck не входит.

### Host-коллектор (обязателен для раздела «Сервер»)

В контейнере нет Docker-сокета. На хосте от root:

```bash
crontab -e
# раз в минуту:
* * * * * cd /opt/lammot && ./deploy/ops-collector.sh
```

Скрипт пишет `data/ops/ops-YYYYMMDD.jsonl` (строка = один сэмпл: `ts`, `host`,
`container` с `RestartCount`/`StartedAt`/`Health.Log`, `containers` из
`docker compose ps`), ставит файлу права `644`, каталогу `755` и удаляет
сэмплы старше 7 дней. Нужен `python3` (есть на Ubuntu 24.04). Пропуски сэмплов
≥ 3 интервалов дают WARNING «коллектор не работает?».

Альтернатива cron на systemd-хосте (unit-файлов в репозитории нет — это ручная
настройка): oneshot-сервис `lammot-ops.service` с
`ExecStart=/opt/lammot/deploy/ops-collector.sh` и таймер
`OnCalendar=*:0/1`; включить `systemctl enable --now lammot-ops.timer`.
Скрипт идемпотентен, поэтому cron и таймер одновременно держать не нужно.

Как читать вручную:

```bash
ssh lammot-vps 'tail -n 1 /opt/lammot/data/ops/ops-$(date -u +%Y%m%d).jsonl'
ssh lammot-vps 'ls -l /opt/lammot/data/ops | tail'
```

### Ручная проверка `/status`

1. С аккаунта владельца: `/status` → отчёт и кнопки; `🔄 Обновить` редактирует
   то же сообщение (не чаще раза в 5 с), `🗄 База`, `🖥 Сервер`, `📦 Обновление`,
   `📋 Ошибки` открывают разделы, `🎵 Производительность` показывает последний
   тест запуска и кнопку `▶️ Проверить сейчас`, `🔧 Технические детали` —
   серверные тайминги (резолв, CDN, первый байт, canary).
2. С чужого аккаунта: `/status` и нажатия кнопок молчат (бот не отвечает).
3. Кнопка `📋 E-xxxxxxxx` копирует текст ошибки (ID, время, причина, влияние).
4. `curl -fsS https://<DOMAIN>/readyz` → `{"ok": true, "db": "ok", ...}`.

### Производительность и алерты

`data/monitoring/perf.jsonl` пишет само приложение рядом с существующими
тайминг-логами (`api_stream`, `audio_relay`, `cdn_warm`, canary); ротация
5 МБ × 3. `warm` — ссылка из кэша резолвера, `cold` — новый резолв через
yt-dlp; p95 показывается только при ≥ 20 измерениях, иначе «мало данных».
События `stream` дополнительно содержат разбивку резолвера: `extract_ms`
(время yt-dlp/гонки), `gate_ms` (сколько реально ждали pre-roll), `wait_ms`
(семафор + lock), `passes`, `itag`, `clients`, `outcome`. `gate_ms` —
рекламная задержка, её нельзя складывать с `extract_ms` в цель ≤3 с.
Каждый трек ручного теста пишет событие `perf_track` с теми же полями плюс
`t_handoff_ms`, `t_playing_ms`, `total_ms`. Эти фазы доступны за кнопкой
`🔧 Технические детали`; там же строка на трек:
`extract / gate / handoff / playing / passes / itag`. Основной экран
«Производительности» показывает ручной тест ниже.

### Тест запуска пяти новых композиций

`🎵 Производительность` → `▶️ Проверить сейчас` запускает ручную проверку:
5 ранее не тестировавшихся треков из каталога, по одному на категорию
(🇬🇧 2–3 мин, 🇷🇺 3–4, 🇨🇳 4–5, 🌍 5–6, 🎵 7–8). Тест идёт один за другим,
одновременно может выполняться только один прогон.

Как это работает:

1. Бот берёт самый старый неиспользованный трек каждой категории и сразу
   помечает его использованным — упавший прогон не оставит прогретый трек
   «новым».
2. Ссылка резолвится заново: `force=True` исключает чтение кэша,
   `dedicated=True` берёт отдельный слот резолвера, `parallel=True` включает
   тот же параллельный race, что у реального тапа (не serial-путь канарейки),
   поэтому тап пользователя никогда не ждёт за тестом.
3. Приложение подписывает короткую ссылку `/audio` (TTL `PERF_AUDIO_TOKEN_TTL`)
   и передаёт её sidecar-контейнеру `perf-browser`.
4. Headless Chromium открывает минимальную страницу с `<audio autoplay>` и
   сообщает момент, когда элемент реально заиграл: событие `playing` и
   `currentTime > 0`.
5. Время запуска = от старта резолва до этого момента. Браузер ходит в тот же
   `/audio`-relay, что и пользователь, поэтому CDN и передача байтов входят в
   измерение.
6. Цель запуска — `t_extract_ms + t_handoff_ms + t_playing_ms ≤ 3000` (p50);
   `t_gate_ms` (pre-roll) показывается отдельно и в цель не входит. Prefetch
   кэширует URL сразу и не ждёт gate, поэтому первый тап после поиска ждёт
   только остаток рекламы.

Что **не** входит в метрику: поиск и prefetch (это шаг до «тапа», и
`SEARCH_PREFETCH_ENABLED=1` прогрел бы ссылку), JS-слой `frontend/app.js`
(страница теста минимальная), кэш YouTube/CDN на стороне Google.

Как исключается кэш проекта: `force=True` не читает URL-кэш и negative-кэш;
перед треком проверяется `has_cached_stream`. Если трек всё же пришёл из кэша,
строка помечается «Из кэша» и не входит в холодную статистику. Preprocessed-player
кэш yt-dlp относится к версии плеера, а не к треку, и холодность не нарушает.
Таблицы `stream_cache`/`track_resolution` резолвером не используются.

Статистика: среднее, медиана, минимум и максимум — только по успешным
холодным запускам; неудача никогда не считается нулём. Показывается число
успешных и неудачных запусков, дата и время. Сравнение — по медианам и только
когда в обоих прогонах 5/5 успехов; иначе «Несопоставимо». Вывод о регрессии
всегда сопровождается оговоркой, что треки в прогонах разные.

История: таблицы `perf_catalog`, `perf_runs`, `perf_run_tracks` в
`/data/lammot.db` (аддитивно, старые таблицы не меняются). Перезапуск
контейнера историю не теряет; прогон, оборванный рестартом, помечается
`aborted` при следующем старте.

Ошибки различаются: источник недоступен, bot-check, временная ошибка,
таймаут резолва, ошибка браузера, таймаут воспроизведения, попадание в кэш,
недоступная тестовая среда, ошибка relay. Источник, недоступный до измерения,
не показывается как «0 секунд».

Каталог: `app/monitoring/perf_catalog.json` (или `PERF_CATALOG_PATH`). Пустой
каталог — это честное «Каталог пуст», а не повтор старых треков. Заполняется
один раз:

```bash
python deploy/seed-perf-catalog.py --per-category 6
# проверьте названия и длительности, затем закоммитьте файл и передеплойте
```

Sidecar: `perf-browser` собирается из `deploy/perf-browser/`, публикуется
только через `expose` (наружу не доступен), принимает ссылки лишь на
`PERF_APP_INTERNAL_URL` и ограничен `PERF_BROWSER_MEM_LIMIT` (по умолчанию
512 МБ). Если контейнер не поднят, бот работает, а кнопка отвечает «Тестовая
среда недоступна».

Ограничения: headless Chromium не имеет аудиовыхода, поэтому проверяется
факт старта медиа (`playing` + идущий `currentTime`), а не слышимость в
наушниках; кэш Google не контролируется; прогон расходует реальные запросы к
YouTube (5 резолвов). Ad-free клиент можно выбрать через `YTDLP_PLAYER_CLIENTS`;
перед включением проверьте, что он возвращает 251/140/18 и `available_at=0`.
`YTDLP_PLAYER_SKIP` и `YTDLP_PROXY`/`CDN_PROXY` — env-gated эксперименты:
оставляйте их пустыми, пока спайк на VPS не подтвердит результат.

`data/monitoring/alerts.json` хранит состояние правил (`last_sent`, `count`,
`active`). Алерты: диск, размер БД (`MONITOR_DB_MAX_MB`), рестарт контейнера,
неудачный деплой, серия провалов canary (`MONITOR_CANARY_FAIL_STREAK`).
Повтор внутри `MONITOR_ALERT_COOLDOWN` молчит; восстановление приходит одним
сообщением. Переходы резолвера по-прежнему шлёт `_alert_on_transition`, поэтому
движок вызывается без `resolver.*`.

Watchdog на хосте: `deploy/ops-collector.sh` после записи сэмпла вызывает
`python3 -m app.monitoring.watchdog`; после трёх нездоровых сэмплов подряд
владельцу уходит одно сообщение (токен из `.env`, не логируется). Авто-рестарта
нет намеренно; `WATCHDOG_ENABLED=0` отключает проверку.

```bash
ssh lammot-vps 'tail -n 3 /opt/lammot/data/monitoring/perf.jsonl'
ssh lammot-vps 'cat /opt/lammot/data/monitoring/alerts.json'
ssh lammot-vps 'cat /opt/lammot/data/ops/.watchdog.json'
```

Ограничения: cold start и downtime — оценка по сэмплам 60 с (точность ±30 c);
история `ops.jsonl` — 7 дней; `/status` не запускает yt-dlp и не делает новых
проб; кнопка `copy_text` требует Bot API 7.11+ (в старых клиентах просто не
сработает).
