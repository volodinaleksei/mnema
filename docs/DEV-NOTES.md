<!-- Канонический текст заметок. Локальная untracked-копия — AGENTS.md в корне;
     после правок синхронизируйте её тем же содержимым (без этой строки).
     Единственное отличие: в AGENTS.md подставлен пароль sudo (раздел sudo.md),
     в git он не попадает — здесь только ссылка на .kilocode/rules/sudo.md. -->

# Project Notes: Mnema

## Обзор проекта

- **Mnema** — автопротокол созвонов Zoom: web-bot (Playwright/Chromium) пишет
  микс-аудио, worker делает VAD → диаризацию → ASR → сопоставление с реестром
  голосов, LLM строит протокол (md/docx/json), API — единственный интерфейс
  управления. Подробности: `README.md` (архитектура, конвейер, надёжность записи),
  `docs/DEV-NOTES.md` (канонические заметки агента), `docs/api.md` (REST).
- Компоненты (`docker-compose.yml`):
  - `api` — FastAPI + Jinja2/htmx + APScheduler (расписание, maintenance), `:8000`;
    роутеры разнесены по доменам (`mnema/api/{jobs,web_ui,voices,reviews,settings_api,
    uploads,confirm_end,vnc,protocols,planer,mail,health,auth,users}.py`, общие хелперы —
    `common.py`/`media.py`; `main.py` — сборка app/middlewares), документация
    `/docs`, `/redoc`.
  - `worker` — RQ-очереди `prep,asr,speaker,structure` (вход
    `mnema/worker/main.py`, задачи — `mnema/worker/tasks.py`); GPU-образ и
    `ASR_DEVICE=cuda:0` — в `docker-compose.gpu.yml`.
  - `web-bot` — Node 20 + Playwright, headful под Xvfb, noVNC `:8080-8100`
    (`web-bot/src/{index,recorder,salvage,vnc_manager,...}.js`).
  - `redis` — очередь RQ + локи; БД — SQLite на volume `/data` (Alembic;
    Postgres = смена `DATABASE_URL`).
- Внешние сервисы **не деплоятся**: ASR (`ASR_BASE_URL`, fallback
  faster-whisper в worker) и LLM (`LLM_BASE_URL`, ollama). Пустые/недоступные →
  деградация: `awaiting_llm` + письмо, `misconfigured` в `/api/capabilities`
  (и на дашборде после probe; `/health` внешние сервисы не опрашивает).
- Статусы Job: `scheduled → launching → recording → processing →
  [awaiting_review?] → [awaiting_llm?] → done | failed`; архив —
  `scheduled → uploading → processing → …`; `failed → processing | uploading |
  scheduled` (авто-перезапуск `room_busy` после `/finished`),
  `done → processing`. Разрешённые переходы — `ALLOWED_TRANSITIONS` в
  `mnema/core/pipeline.py`; недопустимый → 409.
- Карта кода `mnema/core/`: `pipeline.py` — статусы и переходы, `stages.py` —
  стадии обработки, `jobs_api.py` / `presets_api.py` / `uploads.py` — доменная
  логика API, `scheduler.py` / `queue.py` / `jobs_launch.py` — расписание и
  постановка в RQ, `vad.py` / `diarize.py` / `asr_client.py` / `speaker*.py` —
  аудио-конвейер, `llm_client.py` / `llm_gate.py` / `protocol_md.py` — протокол,
  `split.py` / `coalesce.py` — разделение встреч и реплики, `notify.py` /
  `email_render.py` — письма, `registry.py` — реестр настроек,
  `export.py` / `planer_sync.py` / `mail_sync.py` — см. разделы ниже. Миграции —
  `alembic/versions/`, шаблоны писем/UI — `templates/`, внешние карты — `config/`.

## Локальная разработка (dev, CPU)

- Окружение: `cp .env.example .env` и заполнить `[R]`-ключи (`ZOOM_PROFILE_DIR`,
  `SMTP_HOST`, `NOTIFY_EMAIL_TO`, `ARCHIVE_DIR`, при ASR — `HF_TOKEN`).
  Python — только `venv` проекта (см. python_venv.md).
- `make up` — весь стек (`docker compose up -d --build`); `make down`;
  `make test` — полный pytest; `make gpu-up` / `gpu-build` / `gpu-logs` —
  вариант с CUDA-воркером.
- `make migrate` — alembic в контейнере `api`; в compose включён
  `ALEMBIC_UPGRADE_ON_START=1`, поэтому обычный `up` поднимает схему сам.
- `make login` — headful re-login Zoom-сессии; требует свободные порты 8080-8100
  и **только при отсутствии активных записей** (иначе сначала
  `docker compose stop web-bot`).
- `make example` (`./venv/bin/python -m mnema.core.registry > .env.example`) —
  пересобрать `.env.example` после добавления ключа.
- Панель: `http://localhost:8000`, noVNC: `http://localhost:8080/vnc.html`.
- Отладка: `docker compose logs -f api worker web-bot`,
  `curl -s localhost:8000/health`, heartbeat воркера (`WORKER_HEARTBEAT_FILE`,
  пишется каждые 30 с, старше 90 с → unhealthy). Рабочие данные — volume `data`:
  `DATA_DIR=/data`, `ARCHIVE_DIR=/data/archive`, `db.sqlite`.

## Конфигурация, миграции и секреты (правила)

- **Любой новый env — только через `mnema/core/registry.py`** (имя, дефолт,
  какие сервисы читают, поведение при пустом значении), затем `make example`.
  `tests/test_registry.py` падает на дрейфе реестра и `.env.example`.
- Схема БД меняется только вместе с миграцией (`alembic revision`), иначе
  `tests/test_migrations_drift.py` покажет расхождение моделей и head.
- Секреты — в `.env` (untracked), `mnema/core/secrets_store.py` (пароли встреч)
  и `mnema/core/app_secrets.py` (UI-секреты, `DATA_DIR/secrets/app_secrets.json`);
  `.env` не коммитить. Панель и noVNC по умолчанию слушают только
  `127.0.0.1` (`API_PUBLISH_BIND`/`VNC_PUBLISH_BIND`); пустое значение (ключ
  не задан или пуст) тоже даёт `127.0.0.1` — compose подставляет
  `${VAR:-127.0.0.1:}`, поэтому «пусто = все интерфейсы» неверно. Для
  внешнего доступа — reverse-proxy/ssh-туннель либо явный адрес с
  завершающим двоеточием (`0.0.0.0:` или конкретный IP, напр.
  `192.168.1.10:`) плюс `API_TOKEN` и/или `VNC_PASSWORD`. В web-bot
  смонтированы только `jobs/`, профили Zoom и скриншоты: БД, `secrets/`,
  биометрия и архив перекрыты пустыми read-only путями (`config/web-bot-empty`).
- `INTERNAL_API_TOKEN` (опционально) отделяет внутренние ручки web-bot
  (`join-info/events/status/finished/confirm-end`, `/api/alert`,
  `/api/internal/ui-ai/decide|observe`) от операторского `API_TOKEN`.
- Потолки ресурсов compose (`API_MEM_LIMIT`/`WORKER_MEM_LIMIT`/
  `RECORD_MEM_LIMIT`, `*_CPUS`) — это CAP, не резервация. Дефолты compose:
  api 4g/2, worker 16g/8 (ASR на GPU), web-bot 4g/4; пустое значение (ключ не
  задан) даёт эти же дефолты, `0` — без лимита по памяти. `registry.py` и
  `.env.example` обязаны совпадать с `${VAR:-дефолт}` в `docker-compose.yml`
  (тест `tests/test_registry.py::test_resource_limits_match_compose`).
- Линтеров в проекте нет (нет ruff/flake8/pyproject): критерий качества — pytest,
  `node --test` и стиль окружающего кода.

### Настройки из web-UI (`/settings`, `mnema/core/settings.py`)

- Операторские ключи описаны в `SPECS` (`settings.py`: тип, группа, reload,
  границы/enum) и проверяются на принадлежность `registry.KEY_INDEX`.
  Приоритет: **UI (`app_settings`) → env → дефолт реестра**.
- `settings.get()` — замена `os.environ.get()` в коде; сам в БД не ходит.
  Перекрытие читается на границе запроса/задачи (`refresh_if_stale()`):
  middleware api, `start_default_jobs`, cron- и worker-задачи, dispatch писем.
  Иначе вложенная сессия посреди чужой транзакции ломает StaticPool в тестах.
- Секреты — `DATA_DIR/secrets/app_secrets.json` (0600, atomic + flock), не в
  БД; API/UI отдают только `has_value`, аудит пишет `***`.
- Bootstrap-ключи (`DATABASE_URL`, `REDIS_URL`, `API_TOKEN`, пути, compose)
  в UI не входят. `SESSION_HEALTHCRON`/`ALERT_DIGEST_CRON` перепланируются
  сразу; модели/устройство ASR — после рестарта worker.
- Тесты: `tests/test_settings.py`, `tests/test_settings_api.py`; проверка
  «UI-ключ не читается мимо settings» ловит незамигрированные места.

## Правила работы (git)

- После любых изменений в проекте **спросить пользователя**, коммитить их или
  оставить в рабочем дереве. Без явного согласия — не коммитить.
- Коммит делать отдельным и осмысленным, сообщение — по сути изменения, **на
  английском** (см. `commit_messages.md`: imperative, ≤72 символа, без точки);
  не смешивать несвязанные правки. Локальные untracked-файлы (`AGENTS.md` и т. п.)
  в коммит не добавлять.
- Перед деплоем напоминать: `scripts/deploy-gpu.sh` требует чистое дерево —
  незакоммиченные tracked-изменения блокируют деплой.

## Особенности тестов (pytest)

- Python: использовать venv проекта: `./venv/bin/python -m pytest` (см. правило python_venv.md).
- **Полный прогон `tests/` — ~5 минут (1688 passed, 10 skipped).**
  Актуальный итог — `make test`, он же гоняет `node --test web-bot/test/`.
  По умолчанию Bash-команды ограничены 120 с, поэтому pytest без явного `timeout`
  будет убит посреди прогона. Всегда передавайте большой `timeout`
  (≥300000 мс) или ограничивайтесь конкретными файлами тестов.
- Во время разработки гоняйте только затронутые файлы, напр.:
  `timeout 300 ./venv/bin/python -m pytest tests/test_api_integration.py -q`
   (отдельные файлы быстрые: test_api_integration.py ~35 с).
- На `tests/` целиком вывод лучше писать в файл:
  `./venv/bin/python -m pytest tests/ -q > /tmp/pytest_out.txt 2>&1; tail -f не нужен — итог в конце файла`.
  Вывод с `| tail` при таймауте теряется полностью.
- 10 тестов скипаются штатно (нет внешних зависимостей) — это не ошибка.
- Redis в тестах недоступен намеренно (`REDIS_URL` указывает на заведомо пустой
  порт `redis://127.0.0.1:6399/0`): enqueue/stop падают в no-op. Проверку
  постановки в очередь делайте через `monkeypatch.setattr("mnema.core.jobs_launch.request_stop", ...)`
  или аналог, а не через реальный redis.
- Тесты БД используют in-memory SQLite (`set_engine_for_test` + StaticPool);
  env-переменные (`DATA_DIR`, `ARCHIVE_DIR`, `DATABASE_URL`, ...) задаются через
  `os.environ.setdefault` в начале тестовых файлов — новые env добавляйте туда же.
- Переходы статусов в тестах эмулируют web-bot через внутренние
  `POST /api/jobs/{id}/status` (см. `ALLOWED_TRANSITIONS` в `mnema/core/pipeline.py`);
  недопустимый переход → 409, это проверяемое поведение.
- web-bot (Node.js, `web-bot/`) — тесты на встроенном раннере: `node --test web-bot/test/`
  (346 тестов, ~23 с, без npm-зависимостей).
  Минимальная синтаксическая проверка изменённого файла — `node --check src/<file>.js`.
- Postgres-smoke (`tests/test_postgres_smoke.py`) выполняется только при
  `TEST_POSTGRES_URL` (например
  `postgresql+psycopg2://postgres:postgres@localhost:5432/mnema_test`), иначе
  тесты штатно skip: полный прогон на SQLite не должен требовать внешней БД.
  Файл запускает `alembic upgrade head` и Job CRUD/sequence в отдельных
  подпроцессах — так подмена `DATABASE_URL` не ломает общий SQLite StaticPool.
  Локально: поднять `postgres:16` (сервис не входит в compose) и
  `TEST_POSTGRES_URL=... ./venv/bin/python -m pytest tests/test_postgres_smoke.py -q`.
  Драйвер (`psycopg2-binary`) уже в `requirements.txt`; при другом драйвере
  в URL тест делает ленивый `importorskip` с понятным сообщением.
- CI — `.github/workflows/ci.yml`, три независимых job'а: python (безопасное
  подмножество `test_registry`, `test_migrations_drift`, `test_validation_limits`,
  `test_queue_dedupe`), node (`node --test web-bot/test/`) и postgres
  (service `postgres:16` + `alembic upgrade head` + `test_postgres_smoke.py`).
  Полный `tests/` с pyannote/whisper/GPU в CI намеренно не запускается.

## Деплой на GPU-сервер (удалённый ИИ-сервер)

- Сервер: задать в `scripts/deploy-gpu.local.env` (untracked; `DEST_SSH=user@host`,
  `DEST_DIR=...`) или через переменные окружения; в git — только плейсхолдер
  `user@mnema-gpu.internal`. Каталог задаётся `DEST_DIR` (в примерах — `/srv/mnema`).
- Деплой из репо: `./scripts/deploy-gpu.sh` — сервер сам забирает текущую ветку
  из публичного GitHub по HTTPS (`git fetch <origin-url> refs/heads/<branch>`),
  сверяет `FETCH_HEAD` с локальным HEAD и только затем делает `git reset --hard`
  (untracked-файлы сервера не затрагиваются). Поэтому ветка должна быть
  запушена, а у сервера — исходящий доступ к `github.com`; иначе деплой
  останавливается, не выкатывая старый код. URL переопределяется
  `DEPLOY_GIT_URL` (форк/зеркало). Далее —
  `docker compose -f docker-compose.yml -f docker-compose.gpu.yml -f docker-compose.override.yml build` +
  повторная проверка активных записей на сервере +
  `run --rm --no-deps api python -m alembic upgrade head` (миграции после
  первого guard) + ПОВТОРНЫЙ guard активных записей (аудит 12.2026: тяжёлая
  миграция занимает минуты — окно между первым guard и `up` открывалось
  заново; повторный гард стоит непосредственно перед up, обход — тот же
  `FORCE_DEPLOY=1` с записью в syslog) +
  `up -d --force-recreate --no-deps api worker web-bot` (`--no-deps` обязательно —
  иначе up пересоздаст изменённые зависимости, напр. redis, и сбросит очередь).
  После up скрипт проверяет `/health`; если он не поднялся — выход с ошибкой.
  Требует чистое дерево (иначе выходит с ошибкой); коммит и push — до деплоя.
  Перед деплоем проверяет активные записи через `GET :8000/api/jobs`
  (`scripts/check-active-jobs.sh`: launching/recording/uploading/processing →
  выход с ошибкой, чтобы `--force-recreate web-bot` не убил живой браузер,
  а `--force-recreate worker` — не оборвал ASR/диаризацию посередине встречи);
  проверка повторяется на сервере непосредственно перед `force-recreate` (build/alembic
  длятся минуты — встречa может начаться в этом окне); неизвестное состояние
  (API недоступен/ответ не разобрался) блокирует так же; политика — `scripts/deploy-guard-lib.sh`
  (тестируется в tests/test_deploy_active_check.py); обход — `FORCE_DEPLOY=1`.
- Периметр (P1-4, аудит 12.2026) включается ровно когда задан машинный ключ
  `API_TOKEN` или `INTERNAL_API_TOKEN` — только по env, без запроса к БД.
  Все `/api/*` требуют `X-API-Key`/Bearer (люди — сессию `mnema_session`);
  `curl` /api на сервере без токена вернёт 401 = «неизвестное состояние»,
  деплой заблокируется. Деплой-гард берёт токен из `deploy-gpu.local.env`
  (локально) и из серверного `.env` (опциональные кавычки значения
  снимаются), передаёт его через окружение `MNEMA_API_TOKEN`, а не аргументом
  командной строки (argv виден соседям по хосту через `ps`). web-bot получает
  его же явным pass-through в compose и шлёт `X-API-Key` в каждом запросе.
  `/health`, `/static/`, `/auth/`, `/confirm-end/` — без токена.
  Миграции БД api поднимает сам при старте (`ALEMBIC_UPGRADE_ON_START=1` в
  compose; в шапке deploy-скрипта `alembic upgrade head` остался как страховка).
- **ВАЖНО: все команды compose на сервере — только с тремя `-f`.** Без
  `docker-compose.gpu.yml` worker поднимется из лёгкого CPU-образа и
  `ASR_DEVICE=cuda:0` потеряется (диаризация/ASR молча пойдут на CPU).
- `docker-compose.override.yml` на сервере untracked (ручной файл): GPU device_ids
  (`device_ids: ["9"]`), порты web-bot `8100-8120:6080-6100`, `!override`-теги.
  `git reset --hard` его не трогает, но при пересоздании с нуля настройки потеряются —
  всё, что должно жить постоянно, добавляйте в `docker-compose.gpu.yml` в git.
- Ключевые env worker'а (GPU): `ASR_DEVICE=cuda:0`, `WHISPER_COMPUTE_TYPE=float16`,
  `DIAR_FP16=0` (в fp16 pyannote склеивает разных говорящих в один кластер —
  качество диаризации важнее скорости; локально на CPU переменная не нужна).
- Веса pyannote: кэш HF — volume `mnema_hf-cache` (смонтирован в
  `/home/mnema/.cache/huggingface`, контейнер с 12.2026 работает от
  пользователя mnema); кэш `/home/mnema/.cache/torch/pyannote` ephemeral.
  Признак устаревших весов в логах: `Model was trained with
  pyannote.audio 0.0.1, yours is 3.4.0` — лечение:
  `docker exec -u root mnema-worker-1 rm -rf /home/mnema/.cache/torch/pyannote`
  в контейнере + `docker restart mnema-worker-1` (HF_TOKEN в контейнере есть,
  скачается заново).
- Проверка после деплоя: `docker compose ps`, `curl -s localhost:8000/health`,
  `docker exec mnema-worker-1 printenv ASR_DEVICE DIAR_FP16` (ожидание: `cuda:0`, `0`).

## HTTPS за reverse-proxy: HSTS и Secure-cookie (P3-3)

- Прокси терминирует TLS, до api доходит http; без доверия к заголовку схема
  считалась бы http, и cookie сессии (`mnema_session`) / CSRF (`mnema_csrf`)
  уходили бы без `Secure`, а HSTS не выставлялся.
- `TRUST_PROXY_HEADERS=1` (default `0`, ключ в `mnema/core/registry.py`) —
  api берёт схему из первого значения `X-Forwarded-Proto` (`https`/`http`);
  при `0` заголовок игнорируется и используется реальная схема соединения.
  Включать только когда порт 8000 недоступен в обход прокси — иначе прямой
  клиент подделает `https` и получит `Secure`/HSTS там, где TLS нет.
- HSTS (`Strict-Transport-Security: max-age=15552000; includeSubDomains`)
  ставится middleware `security_headers` только при схеме `https`: на http
  (локальная разработка, доверенная сеть) его нет, иначе браузер запомнил бы
  https на полгода.
- Проверка после деплоя: `curl -sI https://<host>/health | grep -i
  strict-transport` и `curl -sI https://<host>/auth/login | grep -i
  set-cookie` (ожидание: `Secure`).

## Авторизация и роли (аудит 12.2026)

- Периметр включается только по env: задан `API_TOKEN` или
  `INTERNAL_API_TOKEN` (БД на горячем пути не опрашивается). Оба пусты —
  открытый режим доверенной сети: доступ под `operator`, учётки не создаются
  (`409`), внутренние ручки web-bot открыты.
- Люди входят логином/паролем (`/auth/login`) и получают cookie
  `mnema_session` (48 случайных байт; в `user_sessions` только sha256).
  TTL — `USER_SESSION_TTL_DAYS` (default 30, кламп снизу 1 день), отзыв —
  logout/блокировка/смена пароля. Пароли — scrypt n=32768, длина
  `USER_PASSWORD_MIN_LEN` (12)…128; пароль длиннее 128 отклоняется до scrypt
  (CPU-амплификация). `set_password` меняет хеш и отзывает сессии одной
  транзакцией.
- Роли `admin`/`operator`: `/users*`, `/settings*`, пресеты,
  `/api/planer/*`, `/api/mail/test|poll`, `/api/vnc/setup/*` — только admin.
  Сброс пароля чужой учётки не разлогинивает админа (свой сброс ведёт на
  `/auth/login`). Первый админ — `ADMIN_BOOTSTRAP_USER`/`ADMIN_BOOTSTRAP_PASSWORD`
  при пустой таблице `users` (пароль берётся дословно, без trim).
- `API_TOKEN` — машинный ключ (`X-API-Key`/Bearer) для api/web-bot/curl;
  `INTERNAL_API_TOKEN`, если задан, оставляет внутренние ручки
  (`join-info/events/status/finished/confirm-end`, `/api/alert`,
  `/api/internal/ui-ai/*`) только для него.
- Вход лимитируется по IP (`AUTH_LOGIN_MAX_ATTEMPTS`, 10, окно
  `AUTH_LOGIN_WINDOW_S`, 300 с; `0` — выкл) и по имени аккаунта с порогом ×10
  (защита от lockout-DoS); имя нормализуется `strip().lower()`.
  `X-Forwarded-For` не используется; за reverse-proxy IP общий.
- CSRF: для запросов с `mnema_session` нужен same-origin или double-submit
  cookie `mnema_csrf`; `/settings`, `/users`, `/auth/profile` выставляют
  cookie уже на GET, чтобы первый POST не отваливался 400. Не-ASCII в
  CSRF-токене — fail-closed `403` (сравнение по байтам), не `500`.
- `TRUST_PROXY_HEADERS=1` нужен для `Secure`-cookie/HSTS за TLS-прокси;
  без него `X-Forwarded-Proto` игнорируется. HSTS выставляется только на https.

## Разделение говорящих при перебиваниях (пословная резка)

- Проблема: VAD режет речь по паузам, а не по говорящим. При частых перебиваниях
  смена голоса попадает внутрь одной ASR-фразы, и вся фраза уходила доминантному
  говорящему (либо строка помечалась `multi_voice`).
- Решение: word-level таймстампы ASR (`segments.asr_json[].w`) + границы diar turns
  режут фразу на реплики разных говорящих. Реализация:
  `mnema/core/coalesce.py:split_parts_by_turns` (рендер стенограммы/протокола) и
  `mnema/worker/tasks.py:_phrase_resort` (voiceprint-перепроверка в БД). Быстрый
  индекс покрытия — `TurnTimeline` в `mnema/core/diarize.py` (bisect + sweep line,
  семантика та же, что у `_dominant_label`).
- Слова собирает faster-whisper всегда (`word_timestamps=True`). У gigastt
  запрашиваются `timestamp_granularities[]=word,segment`: сервис отдаёт
  top-level `words`, клиент раскладывает их по сегментам по середине слова. Если
  число слов не совпало с токенами текста (пунктуация/ITN), таймстампы всё равно
  сохраняются, а текст пунктуируется отдельно. Если сервис не поддерживает word
  granularity (400/422), запрос повторяется без неё — остаётся пофразовая резка
  (старые job тоже обрабатываются по-старому).
- Короткие вставки (< `PHRASE_VERIFY_MIN_S`, по умолчанию 1 с) не дослушиваются
  embedding'ом, а получают метку из diar turns. `_phrase_resort` теперь
  обрабатывает и `multi_voice`-строки: флаг смешения снимается, когда якорь после
  разбивки стал одноголосым; операторский `voice_mix` не трогается. Итоговые метки
  синхронизируются в `jobs.diar_turns`, чтобы рендер не расходился с БД.
- Два разных нераспознанных голоса внутри одной строки сохраняют свои diar-метки,
  а не схлопываются в общий синтетический кластер: иначе протокол показывал бы их
  одним «голосом». Пословные таймстампы при чанковании ASR сдвигаются вместе с
  сегментом на абсолютное время встречи (иначе резка во 2-м и следующих чанках
  попадала не в те реплики). Ограничение: одновременная речь (оба говорят в один
  момент) не разделяется — в записи один микс-канал, резка идёт по времени слов.
- Kill-switch: `DIAR_WORD_SPLIT=0` (по умолчанию включено; ключ в registry.py и
  `.env.example`). Смежные ручки: `COALESCE_SPLIT_TURNS`, `COALESCE_PART_MIN_COVERAGE`,
  `PHRASE_VERIFY`, `OVERLAP_MIN_COVERAGE`.
- Гонка H3 speaker/asr: если `_resort_pass` пришёл раньше коммита `asr_json`,
  он пишет `phrase_resort_wait`; `run_phrase_backfill` (ставится orchestrate с
  `depends_on=[asr, speaker]`, учтён в `CONVEYOR_FUNCS`) повторяет resort после
  `asr_done` без повторной диаризации (центроиды пересобираются pass-1
  логикой). One-shot: wait-событие снимается только после успешного
  закоммиченного resort; при ошибке или ещё не готовом ASR оно остаётся для
  повтора. `run_prep` чистит stale-события прошлого прогона.
- Тесты: `tests/test_word_split.py` (индекс, резка, рендер, сбор слов ASR, resort,
  multi_voice, rebase при разделении встреч), `tests/test_phrase_resort.py`
  (дефер/backfill/гарды/one-shot).

## Длинные аудио и память (`vad.py`, `asr_client.py`)

- Silero VAD и локальный faster-whisper обрабатывают WAV кусками
  (`VAD_CHUNK_S`/`ASR_LOCAL_CHUNK_S`, default 600 с, минимум 30): `read_audio`
  и `model.transcribe` больше не декодируют всю встречу в RAM. Таймстемпы
  кусков сдвигаются на absolute offset; при сбое куска whisper сохраняет уже
  расшифрованные куски (ошибка в логе).
- Для не-PCM контейнера остаётся старый полный путь; штатный `meeting.wav` —
  PCM16 mono 16 kHz, поэтому конвейер идёт через чанки.
- Тесты: `tests/test_memory_bounds.py`.

## Хранение, retention и выгрузка

- `retention_purge` удаляет job'ы атомарно: зависимые строки + условный
  `DELETE ... WHERE status IN (done,failed,cancelled) AND created_ts < cutoff`;
  реанимированный `done→processing` job не теряет файлы. Невыгруженный в SMB
  job (если `EXPORT_DIR` задан) не удаляется. Удаление — fail-closed: если
  `EXPORT_DIR` задан, а цель выгрузки небезопасна (каталог пропал/не writable
  или в нём нет маркера `.mnema-export`), retention ничего не удаляет
  (`return 0`, `log.error`, dedup-alert `job_export_failed`). Если цель
  подтверждена, job удаляется только при выгрузке ВСЕХ артефактов: аудио,
  существующей стенограммы (`export_json.steno_md`) и протоколов
  (`export_json.protocol_md/protocol_docx`, файлы проверяются на месте).
  Маркер создаётся при первой успешной записи в шару
  и в `scripts/smb-mount.sh` после проверки записи; пропавший маркер означает
  отвалившийся CIFS-маунт, а не «выгрузка выключена».
- Состояние выгрузки видно оператору: на главной в «Состоянии сервисов» есть
  строка «Выгрузка в шару (SMB)», а `/api/capabilities` и `/health` отдают
  ключ `export` (`capabilities.export_state`): `not_configured` — `EXPORT_DIR`
  не задан, `configured` — каталог доступен на запись и маркер на месте,
  `misconfigured` — каталог недоступен/не writable или маркера нет, `pending` —
  проверка ещё идёт в фоне. В `misconfigured` retention fail-closed приостановлен
  (старые записи не удаляются) и приходит alert. `export_state` кэшируется на
  5 с и обновляется в фоне с таймаутом 1 с (single-flight): зависший CIFS-маунт
  не вешает `/health` и не плодит зависшие запросы; дашборд показывает pending
  нейтральным бейджем.
- Ручное удаление встречи (`POST /jobs/{id}/delete` в UI) запрещено для
  `processing`/`uploading` (`JobBusy` → `409`), а для `launching`/`recording`
  сначала надо остановить встречу: воркер продолжил бы писать в удалённый
  каталог, а SQLite/Postgres могли бы отдать освободившийся id новой встрече.
  Сначала отмените встречу (`DELETE /api/jobs/{id}` → `cancelled`), затем
  удаляйте. Рабочий каталог `data/jobs/<id>` сносится целиком (`rmtree` только
  для пути ровно `jobs_root()/<целое id>`); дети разделения удаляются вместе с
  родителем.
- Отмена во время `processing` не оставляет протокол: worker перепроверяет
  статус перед построением и записью (`_structure_stopped`), пишет событие
  `llm_cancelled` и не переводит отменённую/удалённую встречу обратно в
  `done`/`awaiting_llm` — `cancelled` терминален.
- `EXPORT_TRIM_*` входит в ключ идемпотентности; успешная полная выгрузка
  сбрасывает `attempts`, job'ы вне `EXPORT_RETRY_DAYS` получают
  `export_json.forgotten` и событие `export_forgotten`.
- `EXPORT_SPLIT_AUDIO` (по умолчанию 1) — выгрузка звука каждой части
  разделённой встречи отдельным файлом. При 0 в шару попадает один файл полной
  записи (`meeting-full.*`), аудио дочерних job'ов не выгружается; протоколы при
  этом по-прежнему делятся. Режим (`default/split/full/none`) пишется в
  `export_json.audio_mode`; `_needs_audio` сверяет режим, `trim_key` и размер
  источника, поэтому неудачная выгрузка после split (`meeting.mp3` усечён)
  попадает в maintenance-ретраи, а не считается завершённой по старому
  `export_json.audio`.
- В папку дня выгружаются не только аудио, но и стенограмма
  (`<stem> - стенограмма.md`) и протокол (`<stem> - протокол.md/.docx`);
  `export_protocol_files` копирует все существующие документы, включая
  стенограмму до появления протокола (awaiting_review/awaiting_llm).
  `_write_steno` сразу зеркалирует новую стенограмму, а `refresh_protocol` /
  сборка финального протокола перезаписывают протокол и стенограмму в шаре;
  maintenance-ретраи досылают недостающий `export_json.steno_md`.
- Пути протоколов (`md/docx/steno`) проверяются containment'ом:
  только внутри `ARCHIVE_DIR`/`DATA_DIR`; GET протокола не перезаписывает файл.
- `/health` кэширует DB+Redis-пробы на 5 с; `/api/jobs/active` отдаёт
  активные job'ы без лимита 200.
- `MAX_REQUEST_MB` (80) ограничивает обычные тела, `UPLOAD_MAX_CONCURRENT`
  (4) — число одновременных архивных загрузок; превышение → `413`/`400`.
- `LAUNCH_MAX_LATE_MIN` (60): просроченные `scheduled` после простоя не
  запускаются, а переводятся в `failed(launch_missed)`.
- Подтверждение запуска web-bot (`POST /api/jobs/{id}/status` launching) не
  теряется на коротком сбое API: `web-bot/src/launch_retry.js` повторяет запрос
  с backoff (5 с, 15 с, 45 с, 2 мин, далее каждые 5 мин) в окне 15 мин — меньше
  `LAUNCHING_STALL_MIN` (30), поэтому провал фиксирует сам бот. Повтор
  идемпотентен («уже launching» → 200 already), каждый повтор — событие
  `launch_retry` в журнале встречи. Окно вышло → событие `launch_failed` и
  `failed(launch_failed)` с письмом оператору (watchdog остаётся последним
  рубежом для случая «API недоступен целиком»). `409/404` не повторяются
  (отмена/недопустимый переход/нет задачи), stop и SIGTERM-дрейн прерывают
  ожидание. `confirmLaunch` проверяет stop до первого `POST launching` — если
  stop пришёл, пока job ждала в очереди/backpressure, браузер не запускается.
- **stop-grace после отмены** (аудит 12.2026): отмена `launching`/`recording`
  ставит stop; запуск другой встречи той же комнаты с уже наступившим `run_at`
  откладывается на `STOP_GRACE_S` (180 с), пока web-bot не выйдет (grace
  определяется по событию `status:launching` — отмена `scheduled` его не
  создаёт). Будущие `run_at` не сдвигаются, исходное время сохраняется во всех
  retry; pending launch-команды в grace-окне остаются в очереди до следующего
  drain.
- **Отложенный stop в web-bot**: stop для job, ещё не взятой в работу,
  запоминается (`pendingStops`, TTL 2 ч) и применяется в `runTask` до
  подтверждения запуска; молча не теряется.
- **`/finished` на cancelled**: отмена во время записи оставляет аудио на
  диске; web-bot досылает `finished`, API регистрирует `audio_files`
  (идемпотентно по `UNIQUE (job_id, kind)`), не делая transition — `cancelled`
  терминален, файлы не остаются сиротами.
- Постановка в RQ идемпотентна: `enqueue_job(dedupe=True)` не создаёт дубль,
  если задача `func+args` уже стоит в очереди, а `dedupe_started=True`
  (P2-6) считает дублем и уже выполняющуюся задачу — повторный `/finished`
  web-bot не запускает вторую обработку той же встречи. `QUEUE_CACHE_TTL_S`
  (30 с, P2-13) — как часто переоценивается режим rq/direct.
- Базовые образы `python:3.12-slim`, `node:20-bookworm-slim`, `redis:7.4` и
  CUDA-база `nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04` (manifest list)
  закреплены по digest. Смену digest redis делать осознанно, в окне без
  активных встреч: `up` пересоздаст контейнер и сбросит очередь.

## Выгрузка в самба-шару (SMB-зеркало, `mnema/core/export.py`)

- Транспорт — CIFS-маунт на хосте (`//server/share` → `/mnt/mnema-export`,
  настройка: `scripts/smb-mount.sh`), bind-mount в `worker`/`api` как `/export`.
  В коде — обычная запись файлов, SMB-библиотек нет.
- Хостовый маунт **обязательно** с `iocharset=utf8` и `uid=10001,gid=10001`
  (есть в fstab-строке скрипта: контейнеры работают от uid 10001, без этого
  каталог root-owned и `export_configured()` тихо выключает выгрузку), иначе имена кириллицей бьются.
- `.env` на сервере (untracked): `EXPORT_HOST_DIR=/mnt/mnema-export`,
  `EXPORT_DIR=/export`. Без них выгрузка — no-op (`export_configured()=False`).
- Маркер цели `.mnema-export` (создаётся при первой успешной записи и скриптом
  `scripts/smb-mount.sh`): `export_target_safe()` отличает живой маунт от
  локального writable-каталога на точке монтирования. `export_configured()`
  по-прежнему решает «запускать ли выгрузку» (задан + каталог + writable), а
  retention удаляет исходники только при наличии маркера. Аудит 12.2026:
  `scripts/smb-mount.sh` создаёт маркер только если `mountpoint -q`
  подтверждает точку монтирования и `findmnt` показывает fstype `cifs` —
  иначе (fstab не отредактирован, `mount -a` no-op) скрипт отказывается и
  retention остаётся fail-closed.
- **Раскатка fail-closed retention (первый деплой с P1-1):** если `EXPORT_DIR`
  задан, а маркера ещё нет (его не было до этой версии), retention
  приостановится и придёт alert «Retention приостановлен: цель выгрузки
  небезопасна». Это не потеря данных — маунт надо один раз подтвердить:
  `docker exec mnema-worker-1 touch /export/.mnema-export` (или перезапустить
  `scripts/smb-mount.sh`, он создаёт маркер сам). Проверка:
  `docker exec mnema-worker-1 python -c "from mnema.core.export import export_target_safe; print(export_target_safe())"`
  → `True`. Alert дедуплицируется на 6 ч; retention возобновляется на
  ближайшем maintenance-тике.
- Проверка после деплоя: `docker exec mnema-worker-1 printenv EXPORT_DIR`
  (ожидание `/export`) и запись тестового файла в `/export/` внутри worker.
- Отказ сети не роняет job: ошибка → SessionEvent `export_error`, ретраи в
  `maintenance_job` (каждые 5 мин, ≤5 за проход, после 6 неудач — уведомление
  `job_export_failed`).

## Интеграция с порталом планёрок (`mnema/core/planer_sync.py`)

- Внешний портал (`portal.example.ru/meetings`) создаёт/меняет/отменяет записи через
  `POST/PATCH/DELETE /api/planer/meetings` (`X-API-Key` при заданном `API_TOKEN`).
- **Обязательное условие:** для каждой комнаты из карты должен существовать пресет
  `preset_links` с соответствующим заголовком и валидной ссылкой Zoom — это ДАННЫЕ
  на сервере, не миграция. Без них `POST` для комнаты возвращает 409 и планёрка не
  пишется; интеграция деградирует молча (сигнал виден только порталу).
- **Сопоставление комнат — внешний JSON** `config/planer_rooms.json` (в git —
  обезличенный пример), путь переопределяется env `PLANER_ROOMS_FILE`. Формат —
  объект `{"<комната портала>": "<заголовок пресета>"}`, по дефолту оба
  варианта названий: `{"Room Gold":"Gold","Room Silver":"Silver","Room Vip":"VIP",
  "Zoom Gold":"Gold","Zoom Silver":"Silver","Zoom Vip":"VIP"}`. Правка файла
  подхватывается без рестарта (кэш по mtime/size); нет/битый файл → warning в лог и
  встроенная дефолтная карта. На сервере реальная карта лежит вне репозитория:
  `PLANER_ROOMS_FILE=/data/config/planer_rooms.json` (untracked, `git reset --hard`
  при деплое не затронет).
- Встречи интеграции помечаются `created_by=planer`; поиск при PATCH/DELETE — по
  title (+date) или job_id только среди них, ручные встречи не затрагиваются.
- Наивные datetime из портала = локальное время (APP_TZ, МСК). На сервере APP_TZ
  закреплён в compose литералом `Europe/Moscow` — не менять, иначе съедет расписание.
- Проверка после деплоя: API-логи на warning `planer integration: нет пресетов...`
  (lifespan проверяет `missing_room_presets()` по карте комнат); при нём — завести
  пресеты (`POST /presets/add`) для недостающих комнат.

## Публичный адрес в письмах (`MNEMA_PUBLIC_URL`)

- Ссылки `confirm-end` и на протоколы в письмах собираются из
  `MNEMA_PUBLIC_URL` (`notify.NotifyService.base_url`,
  `mnema/api/confirm_end.py`). Дефолт — `http://localhost:8000`: он годится для
  локальной разработки, но письмо наружу с такой ссылкой оператор не откроет,
  хотя запись и рассылка продолжаются.
- Диагностика (P2-2): при заданном `SMTP_HOST` и пустом/локальном
  (`localhost`, `127.0.0.1`, `::1`, `0.0.0.0`) `MNEMA_PUBLIC_URL` —
  `links: misconfigured` в `/api/capabilities` и `/health`
  (`capabilities.public_links_state`) плюс warning `mail links: ...` на старте
  api. Сам дефолт не меняется, чтобы не ломать локальный запуск.
- Для внешнего SMTP задайте реальный адрес, например
  `MNEMA_PUBLIC_URL=https://mnema.example.ru` (ключ меняется и из
  `/settings`, hot-reload). При `SMTP_HOST` пустом состояние
  `links: not_configured` — письма не отправляются.

## SMTP: TLS и защита входа (P3)

- `SMTP_SSL=1` (или порт 465) — implicit TLS, `smtplib.SMTP_SSL` (RFC 8314),
  шифрование с первого байта; иначе — `SMTP` + STARTTLS.
  `SMTP_REQUIRE_TLS=1` запрещает отправку, если relay не предлагает STARTTLS.
- Креды не уходят открытым текстом: при заданных `SMTP_USER`/`SMTP_PASSWORD`
  и relay без STARTTLS письмо не отправляется (fail-closed) — осознанный
  обход только через `SMTP_ALLOW_PLAINTEXT=1` (в этом случае AUTH открытым
  текстом, warning в лог). Реализация: `_smtp_send` в `mnema/core/notify.py`.
- Вход в панель (`POST /auth/login` — логин/пароль, не токен) лимитируется по
  IP и имени аккаунта: `AUTH_LOGIN_MAX_ATTEMPTS` (10; `0` выключает) за
  `AUTH_LOGIN_WINDOW_S` (300 с; `<=0` трактуется как 300), для имени порог ×10
  против lockout-DoS. Счётчик in-memory на процесс api; за reverse-proxy IP
  клиента — адрес прокси, поэтому IP-лимит общий. `X-Forwarded-For` намеренно
  не используется (подделывается клиентом). Роли/сессии — раздел
  «Авторизация и роли».

## Почта: расписание из IMAP (`mnema/core/mail_sync.py`)

- Опциональная интеграция: `MAIL_SCAN=1` включает опрос ящика. Сервер по
  умолчанию — `SMTP_HOST` («тот же, что для рассылки»), отдельная учётка —
  `MAIL_IMAP_USER` / `MAIL_IMAP_PASSWORD` (secret; в логи/API не попадает).
  Порт/шифрование: `MAIL_IMAP_PORT` (993 ssl / 143 иначе),
  `MAIL_IMAP_SECURITY=ssl|starttls|none`.
- Allowlist отправителей `MAIL_IMAP_SENDERS` обязателен: через запятую/точку с
  запятой — адреса целиком (`portal@example.ru`) или домены (`@example.ru`,
  включая поддомены). Пустой список = deny all: письма пропускаются, в лог
  идёт warning. Голые подстроки (`example.ru`) игнорируются с warning — иначе
  подстрочное совпадение по заголовку позволяло подделать отправителя.
- Фильтры темы/комнаты (аудит 12.2026): `MAIL_TOPIC_MATCHES`/
  `MAIL_TOPIC_NOT_MATCHES` (SUMMARY, при пустом — тема письма) и
  `MAIL_ROOM_MATCHES`/`MAIL_ROOM_NOT_MATCHES` (ICS LOCATION). Семантика как у
  макросов Zabbix: пусто — фильтр выключен, MATCHES — только совпавшее,
  NOT_MATCHES — исключить совпавшее. Битый regexp = no-match (fail-closed).
  Гейт применяется к REQUEST/PUBLISH; CANCEL ищет по UID без фильтра.
- APScheduler-тик `mail_sync` — раз в минуту; реальный интервал `MAIL_POLL_MIN`
  (по умолчанию 5). Опрос идёт в потоке планировщика api, не в HTTP-запросе.
- Чтение — `BODY.PEEK[]`, чтобы не ставить `\Seen`; флаг ставится только при
  `MAIL_MARK_SEEN=1`. Первый скан ограничен `MAIL_INITIAL_DAYS` (7), дальше —
  окно `UID last+1:*`; `MAIL_MAX_PER_POLL` защищает от лавины. Состояние
  (`UIDVALIDITY`, `last_uid`, итог) — `DATA_DIR/mail_state.json`; смена
  UIDVALIDITY/ящика сбрасывает окно.
- Разбор: `text/calendar`, `application/ics`, `*.ics`; Zoom-ссылка — ICS `URL`
  (так присылает portal.example.ru), затем DESCRIPTION/LOCATION/SUMMARY, затем
  `href`/текст письма. Пароль — query `?pwd=/?passcode=` или текст
  `Passcode/Код доступа/Пароль: ...`. `LOCATION` сопоставляется с
  `config/planer_rooms.json` (общая карта с планёрками): если ссылки нет —
  берётся ссылка/пароль пресета; если ссылка есть, но без пароля — пароль
  пресета (при совпадении номера) либо подготовленная ссылка пресета целиком
  (пара ссылка/пароль не разъезжается). Если `LOCATION` не сопоставлена карте
  комнат, встреча всё равно ищется среди пресетов по самой ссылке/номеру
  (`mnema/core/preset_match.py`): PMN-ссылка `/my/<name>` резолвится через
  редирект Zoom в числовой id (с кэшем) и сравнивается с номером из письма —
  иначе встреча с номером `9662572906` не находила пресет `corp.vip` и бот
  упирался в экран кода доступа. Пароль из приглашения приоритетнее.
- `METHOD:REQUEST` создаёт встречу (`created_by=mail`, `ics_uid` = UID) или
  обновляет `scheduled` (время/тема/ссылка; `SEQUENCE` не хранится — порядок
  задаёт UID-окно). Если встреча уже `launching`/`recording` и письмо реально
  меняет время/тему/ссылку, текущая запись останавливается через `cancel_job`,
  UID снимается со старой встречи и создаётся новая на новое время с тем же
  UID. Если старая встреча уже `done`/`failed`/`cancelled`/`awaiting_llm`/
  `awaiting_review`, она не меняется, но UID с неё снимается и создаётся
  новая встреча на будущее время (поэтому перенос старой встречи, например
  АХД 9 -> 16 декабря, не теряется); если под новое время уже заведена
  ручная `scheduled`-встреча (`created_by=web|api`, без `ics_uid`), она
  привязывается к UID и переводится под владение `mail` вместо создания
  дубля. Повтор того же приглашения без изменений ничего не трогает;
  активные `processing`/`uploading` по-прежнему дают `mail_update_ignored`.
  `METHOD:CANCEL` отменяет через `cancel_job` (как planer).
  Событие без UID получает `mailmsg:<sha1>` от Message-ID/темы/комнаты/времени.
  При переносе идущей встречи сбой `cancel_job`/`create_job` возвращает UID
  старой встрече (`restore_uid`), чтобы следующее письмо серии нашло её и путь
  самовосстановился; событие `mail_rescheduled` пишется только после успешного
  создания новой встречи. Прошедшие встречи (старше `MAIL_PAST_GRACE_MIN`) не
  импортируются; CANCEL обрабатывается всегда. Чужие Job с тем же UID не
  трогаются.
- Ограничения: `RRULE` не разворачивается (импортируется первый `DTSTART`);
  несколько календарей в письме обрабатываются независимо.
- API: `GET /api/mail/status`, `POST /api/mail/test`, `POST /api/mail/poll`;
  страница `GET /mail`, пункт меню «Почта», строка на дашборде; capability
  `mail` в `/health` (без сетевого probe). Тесты — `tests/test_mail_sync.py`
  (фейковый IMAP, create/update/cancel/перенос идущей/завершённой встречи,
  привязка ручной встречи, UID-окно, фильтры, API/веб).

## Окружение Chromium в web-bot и остаточный риск (P2-13)

- Chromium запускается только через `web-bot/src/chromium_env.js`
  (`chromiumEnv()`): в процесс попадает allowlist (`DISPLAY`, `HOME`, `PATH`,
  `TMPDIR`/`TMP`/`TEMP`, `XDG_*`, `LANG`/`LC_*`/`TZ`, `FONTCONFIG_*`,
  `PLAYWRIGHT_BROWSERS_PATH`, proxy-переменные, `SSL_CERT_*`). Секреты
  web-bot (`API_TOKEN`, `INTERNAL_API_TOKEN`, `REDIS_URL`, `SMTP_*`,
  `VNC_PASSWORD`, `*_TOKEN`/`*_PASSWORD`/`*_KEY`) отфильтровываются второй
  проверкой `isSecretEnvKey`, даже если allowlist расширят.
- Точки запуска: основной рекордер (`recorder.js: launchAndRecord`),
  health-check Zoom-сессии (`recorder.js: healthCheckSession`) и setup-браузер
  (`vnc_manager.js: launchSetupBrowser`). `DISPLAY` для headful-сессий
  передаётся явно (`:99+slot`), поэтому работа под Xvfb не меняется.
- Остаточный риск (сознательно, не исправлено): `--no-sandbox` — контейнер
  запускается от непривилегированного mnema без setuid-sandbox, иначе
  Chromium в docker не стартует; web-bot смонтирован с read/write доступом ко
  всему `/data/jobs` (аудио всех встреч), а не только к каталогу своей задачи.
  Компрометация браузера (зловредная страница/расширение) всё ещё даёт доступ
  к файлам встреч процесса; секреты API/redis/почты из окружения — уже нет.
- `Xvfb`/`x11vnc`/`websockify` по-прежнему наследуют `process.env` (в них нет
  секретов Chromium, но `VNC_PASSWORD` передаётся x11vnc файлом `-rfbauth`,
  не переменной); при ужесточении периметра их тоже перевести на allowlist.

## Документация API

- `docs/api.md` — описание REST API (маршруты, ответы, переходы статусов,
  авторизация: машинные `API_TOKEN`/`INTERNAL_API_TOKEN`, пользовательские
  сессии и роли); автодокументация FastAPI — `/docs`, `/redoc`
  (security-схемы X-API-Key/Bearer/cookie регистрируются в `_custom_openapi`
  в `mnema/api/main.py`). При изменении маршрутов/поведения/периметра —
  обновляйте `docs/api.md` в том же коммите (проверялось по `26b1a8c`:
  код ушёл без документации).

## Цепочка «смежные встречи одной комнаты» (12.2026, созвоны подряд в одном Zoom-ID)

Сценарий: встречи идут подряд с неточными началами/концами и переработками
(13:30–14:00, 14:00–15:00, 15:00–15:30, 16:00–16:30 в одной комнате). Связка:
мягкий `end_at` (автовыход по тишине только после планового конца) →
`room_busy`-гейт второго запуска → удержание бота в комнате (`room_hold`) →
split по расписанию. Два края, закрытых правкой 12.2026:

- **Релонч после `/finished` расширен** (`relaunch_room_busy_after_finished`,
  ключ `include_stale=True`): окно кандидатов — `(start_at записи,
  now + ROOM_HOLD_LOOKAHEAD_MIN]` вместо `now - grace ..`; затянувшаяся запись
  могла перекрыть слот следующей встречи — та оставалась `failed(room_busy)`
  и не записывалась. Кандидат — ближайший к моменту: сначала ещё не
  начавшийся (`start_at >= now`), иначе последняя просроченная. Слот старше
  `LAUNCH_MAX_LATE_MIN` не релончится: `schedule_job_for` всё равно перевёл бы
  его в `failed(launch_missed)` с лишним письмом, поэтому `failed(room_busy)`
  остаётся split'у. Узкое окно (`include_stale=False`) — для релонча после
  неудачного входа.
- **Релонч после неудачного входа** (`POST /api/jobs/{id}/status`, `failed`
  с `fail_reason != room_busy`): бот в сессию не попал — комнату не занимает;
  погашенные `room_busy` соседи возвращаются в запуск. Сбой с `room_busy`
  соседей НЕ перезапускает (комнату занимает другая запись).
- **Split не теряет перезапущенную встречу**: встреча с событием
  `room_busy_retry` остаётся кандидатом границы `planned_boundaries`, пока
  релонч идёт (`launching`/`recording`/`processing`/`awaiting_*`) и после
  повторной неудачи с любым `fail_reason` — её слот покрыт записью родителя
  (типичный «doomed» релонч: контент уже поглощён непрерывной записью).
  Завершённый отдельно релонч (`done`) границей не подменяется.
- **Релонч не откатывает уже запущенную встречу**: `transition(..., expected_from="failed")`
  пропускает только переход из `failed`; параллельный вызов, видя уже
  `launching`, получает `TransitionRace` вместо `launching -> scheduled`.
- Остаточные края (принято): doomed-релонч поглощённой встречи даёт одно
  лишнее письмо и 15 мин ожидания бота; на это окно его статус `launching`
  гасит `room_busy`-запуски тех же соседей, но их поднимает релонч после
  неудачного входа.

---

## LLM через ChatGPT/Codex OAuth (sidecar `llm-proxy`, 12.2026)

- Зачем: `llm_client.py` умеет только OpenAI-совместимый
  `/v1/chat/completions`; ChatGPT по OAuth отдаёт недокументированный
  Responses API (`https://chatgpt.com/backend-api/codex/responses`, SSE,
  `ChatGPT-Account-Id`, OAuth-клиент Codex CLI). Вместо правки транспорта в
  коде рядом поднимается опциональный sidecar **CLIProxyAPI**
  (`eceasy/cli-proxy-api`, digest закреплён в `docker-compose.yml`), который
  делает OAuth-логин и конвертирует протоколы.
- В `docker-compose.yml`: сервис `llm-proxy` с `profiles: ["llm-oauth"]`
  (обычный `up` его не запускает), `user: 10001:10001`, `HOME=/tmp`,
  порт 8317 на `127.0.0.1` (`LLM_PROXY_PUBLISH_BIND`), ресурсы
  `LLM_PROXY_MEM_LIMIT`/`LLM_PROXY_CPUS` (ключи в `registry.py`),
  volume `llm-proxy-auth:/tmp` (там рендерятся `/tmp/config.yaml` и
  `/tmp/.cli-proxy-api` с токенами). Конфиг-шаблон
  `config/llm-proxy.yaml` (`auth-dir: /tmp/.cli-proxy-api`,
  маркер `__LLM_API_KEY__`), рендер — `scripts/llm-proxy-entrypoint.sh`
  (берёт `LLM_API_KEY` из env; пусто + loopback-bind → `mnema-local`, пусто
  + не loopback-bind → отказ стартовать; config пишется с режимом 0600;
  затем `exec "$@"`). Bind для решения передаёт compose через
  `LLM_PROXY_BIND=${LLM_PROXY_PUBLISH_BIND:-127.0.0.1:}`.
- Настройка Mnema — только существующие env: `LLM_BASE_URL=http://llm-proxy:8317/v1`,
  `LLM_API_KEY` (= ключ прокси), `LLM_MODEL` (из `/v1/models` после логина),
  опционально `LLM_MODEL_ALLOWLIST`. Логин: `docker compose --profile
  llm-oauth up -d llm-proxy`, затем
  `docker compose --profile llm-oauth exec llm-proxy /CLIProxyAPI/CLIProxyAPI -config /tmp/config.yaml -codex-device-login`
  (device code — работает на headless-сервере без проброса 1455).
  Смена `LLM_API_KEY` требует `--force-recreate llm-proxy` (конфиг из шаблона).
- Проверка: `curl -H "Authorization: Bearer mnema-local" http://127.0.0.1:8317/v1/models`
  и `curl -s localhost:8000/api/capabilities`; `_ollama_base()` получит 404
  на `/api/tags` и корректно выключит Ollama-ветку. На сервере деплой
  (`deploy-gpu.sh`) пересоздаёт только `api worker web-bot` — `llm-proxy`
  поднимается/обновляется вручную с `-f docker-compose.yml -f
  docker-compose.gpu.yml --profile llm-oauth` (и `-f docker-compose.override.yml`,
  если он есть). Учётки и токены — вне git; риск: эндпоинт неофициальный,
  подписка ChatGPT не для сторонних приложений; тесты —
  `tests/test_llm_proxy.py` (+ `test_registry.py` для compose-ключей).

## Распознавание голосов: исправления раунда аудита 3 (12.2026)

- **Ремонт несовместимых эталонов больше не зацикливается.** Источник
  пересборки — только живые файлы: запись с микрофона (`sample_paths`, файл на
  диске) или job подтверждённого оператором кластера с живым `meeting.wav`
  (`profile_repair_source_keys` в `speaker_backfill.py`). Легаси-вектор — цель
  ремонта, а не источник: профиль, чьи встречи уже удалены retention, не
  чинится вообще (ни авто, ни кнопкой — пересобирать не из чего). После
  попытки без результата `run_repair_profiles` пишет снимок источников в
  `match_stats.repair_failed_keys`; авто-repair пропускает такой профиль, пока
  множество живых источников не расширится (новая запись/подтверждённый
  кластер); дешёвые штампы debounce проверяются ДО тяжёлого расчёта
  источников. Метрика `repair_requested_ts` ставится только после успешной
  постановки в очередь: при недоступном redis следующий тик (5 мин) повторит
  попытку, а не ждёт `VOICE_REPAIR_RETRY_HOURS`.
- **Repair батчится.** Смена модели делает устаревшими все профили сразу, а
  rematch каждого — тяжёлый GPU-труд: за проход берётся не более
  `_REPAIR_BATCH=5` профилей; если кандидаты остались, задача переставляется в
  очередь для следующей пачки. `repair_attempt_ts` ставится ДО пересборки
  профиля — kill по timeout не приводит к повторной обработке уже починенных.
- **Видимость «непочиняемых».** `profile_summary.repair_sources` (число живых
  источников) отдаётся в `GET /api/voice-profiles`; карточка диагностики
  показывает `repairable`/`unrepairable` — при `unrepairable>0` голос нужно
  перерегистрировать, ремонт бессилен.
- **Гостевой ответ не обучает профиль.** В `apply_review_answer` ветка «гость»
  (create_new=false без employee_id) гасит `candidate_profile_id`/`similarity`
  подсказанного кандидата: иначе `run_voice_enroll` доклеил бы голос гостя в
  сетку эталонов реального сотрудника.
- **Политика версии pyannote — в одном месте.** `pyannote_major`/`auth_kwargs`
  живут в `mnema/core/pyannote_compat.py`, `diarize.py` и `speaker.py` только
  импортируют их (идентичность ссылок закреплена тестом).
- **Подсказка числа спикеров для больших комнат не передаётся**: при >14
  участников `max_speakers` упёрся бы в потолок 16 и VBx схлопывал бы реальных
  говорящих — без hint честнее (`speaker_hint_for`).
- **Калибровка порогов — по требованию.** `collect_diagnostics()` по умолчанию
  без `calibration` (попарный cosine O(n²) — тяжёлый расчёт); страница
  «Реестр голосов» считает её кнопкой через `GET /api/voice-diagnostics?calibration=1`.
  Повторные `?calibration=1` в окне 15 с получают `skipped` вместо пересчёта
  (троттлинг по образцу `/api/capabilities?force=1`). CLI
  `python -m mnema.core.voice_diagnostics` считает калибровку всегда.
  `/voices` больше не читает таблицу профилей дважды: страница передаёт уже
  загруженные строки в `collect_diagnostics(profiles=...)`.
- **Синтетические фрагменты не становятся эталоном.** Источники пересборки
  эталона (`profile_backfill_sources`), ключи живых источников
  (`profile_repair_source_keys`) и докачка после человеческой правки
  (`run_voice_enroll`) пропускают метки вида `SPEAKER_XX-p<id>`/`SPEAKER_XX-x<id>`
  (`is_fragment_cluster_label`; не путать с `speaker_match.is_synthetic_label`,
  где `-x` не синтетический): это отрезанные куски чужих строк (фразовая резка,
  операторское расслоение), их embedding — шум. Пропуск в `run_voice_enroll`
  пишет событие `voice_enroll_skipped`. Инцидент 12.2026: после массовых
  уточнений коротких реплик `--refresh` пересобрал часть эталонов только из
  `-x`-фрагментов, и носители голосов перестали узнаваться (косинус целого
  кластера к такому эталону падал до ~0.5).
- **EMBED_MIN_S по умолчанию снижен 1.5 → 0.8.** Короткие вставки образуют
  собственные кластеры диаризации; при гейте 1.5 с весь их материал
  отфильтровывался, эмбеддинга кластера не существовало вовсе — голос было
  невозможно опознать никогда. Вклад фрагментов в центроид взвешен по
  длительности, поэтому мелкие куски не портят эталон целых кластеров.
- **Ответ оператора переживает переработку встречи.** `run_prep` пересоздаёт
  сегменты с нуля, а `run_speaker` для замоченных ответом человека кластеров
  (`operator_locked`) пропускал их — после повторного прогона подтверждённые
  имена (напр. у job 88: SPEAKER_01/04/02) терялись. В `review_requests`
  добавлен `answered_name` (миграция `a7d2e4f81c39`), `apply_review_answer`
  его пишет; `run_speaker` восстанавливает имя из профиля (`candidate_profile_id`)
  или из `answered_name` (гостевой ответ, в т.ч. `-p`/`-x`-фрагменты) через
  `apply_cluster_name`. `multi_voice`/`voice_mix`/`voice_skip` имя по-прежнему
  не получают. Тесты: `test_voice_quality.py::test_reprocess_restores_locked_*`,
  `test_apply_review_answer_persists_answered_name`.
- **Категории писем о сбоях.** `FAIL_CATEGORIES`/`FAIL_CATEGORY` в
  `email_render`: join/lost/processing/upload/silent; `upload_failed` —
  отдельная категория «Ошибка загрузки архивной записи». `run_prep` без аудио
  даёт `upload_failed` для `source=upload` и `recording_lost` для zoom.
- **Очистка failure-событий на rerun.** `_STALE_PIPELINE_EVENTS` включает
  `silent_meeting`, `recording_lost`, `processing_error`, `asr_error`,
  `speaker_error`, `split_error`, `structure_error`, `llm_error`,
  `upload_failed`: иначе `build_stages` показывал старый сбой после ретрая.
- Мелочи раунда: `run_repair_profiles` ставит rematch отложенных уточнений
  (`_enqueue_rematch_pending`) только когда был хоть один кандидат на ремонт
  (`ids` непустой) — раньше задача ставилась всегда; хелпер
  `profile_has_repair_sources` удалён (заменён на `profile_repair_source_keys`).
- Тесты: `tests/test_voice_improvements.py` (ремонт/дебаунс/снимок источников,
  kill-switch), `tests/test_diarize_fallback.py` (граница 14/15 участников),
  `tests/test_voices_registry.py` (ленивая калибровка и её троттлинг в эндпоинте).

## Конвейер распознавания/разделения: аудит 12.2026 (раунд 4)

- **`segment.engine` — фактический движок строки.** Чанки gigastt деградируют
  на локальный faster-whisper поштучно; раньше обе ветки записывали в строку
  глобальный `ASR_ENGINE`. Теперь каждый сегмент ASR несёт метку движка,
  `run_asr_text` пишет её в `segment.engine` (глобальный — только fallback при
  отсутствии метки), смешанная VAD-строка получает «faster-whisper+gigastt».
- **Распознанная речь вне VAD-окон больше не теряется молча.** Сегмент ASR,
  не пересёкший ни одно окно, складывает своё начало в `dropped` → событие
  `asr_unassigned` (в `_STALE_PIPELINE_EVENTS`, чистится на rerun).
- **Хозяин VAD-окна — бисекция, не линейный скан.** Окна дизъюнктны (значит
  в порядке start отсортированы и end): кандидатов отсекают `bisect_left(ends,
  rs)`/`bisect_right(starts, re)`; прежний скан всех окон на каждый ASR-сегмент
  был O(V*A) на многочасовой записи (`_owner_vad` в `asr_client.py`).
- **Устаревшая ветка уходит молча.** Если набор сегментов изменился во время
  ASR/диаризации (rerun prep пересоздал строки), ветка выходит без записи и
  без raise: живой прогон пересоздаёт результат с нуля. Прежний
  `TaskFailure("asr_error")` валил job в failed вместо ожидания результата.
- **Автоподтверждённая заявка открывается обратно.** Перематчинг (resort/
  backfill) больше не подтверждает кластер → `confirmed` c
  `answered_by=voiceprint` переходит в `pending` (ответ человека — не трогаем,
  такой кластер заперт). Без reopen `review_requests_resolved` оставалась
  истинной и job уходил в done с безымянными сегментами.
- **Матчинг кластера мемоизируется.** В `phrase_resort` `name_for` и
  `ensure_review` матчили центроид одного нового кластера дважды; `match_for`
  кэширует `match_cluster` на метку.
- **Числовые настройки читаются устойчиво:** `thresholds()` (SPEAKER_T_*) и
  `REVIEW_TIMEOUT_HOURS` идут через `settings.get_float/get_int` — мусор в
  панели настроек больше не роняет ветку ValueError.
- **Постановки repair идемпотентны.** Continuation-постановка
  `run_repair_profiles` — `dedupe=True` (без `dedupe_started`): выполняющаяся
  копия лежит в `StartedJobRegistry` (rq 2.12: `Execution.create` →
  `add_execution`), и `dedupe_started` нашёл бы её саму — продолжение не
  встало бы, а остаток ждал бы debounce `VOICE_REPAIR_RETRY_HOURS` (6 ч).
  Кнопка/автозапрос, наоборот, смотрят и started. Проверка аудитом e70712f.
- **Стражи «сегменты изменились» сравнивают `(id, t_start, t_end)`.**
  AUTOINCREMENT в SQLite есть только у `jobs`; rowid `segments` переиспользуется,
  и rerun prep с тем же числом VAD-окон выдаёт те же id с другой геометрией
  окна. Сравнение только id это пропускало (регресс-тесты — в
  `tests/test_audio_audit_fixes.py`). `_ensure_asr_text` вызывается ПОСЛЕ стража: пустой результат устаревшей
  ветки не валит живой rerun. `dropped`/`engs`/`avg_logprob` учитывают
  только сегменты с непустым текстом (пустой сегмент вне окна — не потерянная
  речь, не источник движка строки и не размывает `confidence`); не-строковый
  `text` из внешнего ASR игнорируется, а не роняет ветку.
- **steno.md пишется атомарно** (`.md.part` + `os.replace`): kill посреди
  записи не отдаёт export'у обрезанный файл.
- **`mean_embedding` выбирает размерность детерминированно** (общий
  `_modal_dimension`: при равенстве частот — первая встреченная, не `max(set)`).
- **Стадия `voiceprint` при `diar_failed` — `skipped`** (voiceprint не
  запускался вовсе; прежняя «pending» вводила в заблуждение на странице).
- Тесты: `tests/test_audio_audit_fixes.py` (engine строк, asr_unassigned,
  бисекция окна, молчаливый выход веток, reopen автозаявки, memo-match,
  tie-break, стадии), `test_asr_chunks` — пометка движка в
  `_local_chunk_fallback`/`_gigastt_chunks`/legacy-пути whisper,
  `test_voice_improvements` — continuation с plain dedupe, фейки в старых
  тестах переведены на 4-й параметр `dropped`.

## ASR: gigastt 2.23.0 и осознанный отказ от v4 (12.2026)

- Сервис ASR на ИИ-хосте (`ASR_BASE_URL`, `:9876`) работает на официальном
  образе `ghcr.io/ekhodzitsky/gigastt:2.23.0` (сображён 07.12, без volume —
  модели запечены в образ: новый закреплённый бандл `v3_rnnt_encoder_int8.onnx`
  319.7 МБ со свёртками в FP32 — меньше потерь фраз, декодер/joint/vocab, punct).
  Голова — legacy `gigaam-v3-rnnt` INT8, `GIGASTT_PUNCTUATION=on`,
  `GIGASTT_BODY_LIMIT_BYTES=1 GiB` (наш `ASR_MAX_UPLOAD_MB=40` чанкует ≈20.7 мин
  на запрос — ниже ~30-минутного whole-buffer потолка v3-пути).
- OpenAI-роут `/v1/audio/transcriptions` **игнорирует** поле `model` (голов
  выбирается на сервере): `ASR_MODEL` влияет только на локальный faster-whisper
  (`ml_ctc*` → `WHISPER_FALLBACK_MODEL`). `verbose_json` + `timestamp_granularities[]=word`
  (пословная резка) — этот контракт в 2.23.0 не изменился, клиент не менялся вовсе.
- **GigaAM v4 (добавлен в 2.23.0) не подключаем — осознанное решение.** Причины:
  - v4 — `full_context`: файловый ввод строго 20 мс–30 с; больше — 413
    `audio_too_long` без молчаливой обрезки и **без** авто-чанкования на сервере
    (VAD-сайдкар режет до 30 с только в CLI/Rust, не в REST); слот обработки один;
  - OpenAI-роут v4 отдаёт только json/text/srt/vtt (никакого `verbose_json`),
    пословные таймстампы — только нативный `POST /v1/transcribe`, `model` там
    уже обязателен и точен (`gigaam-v4-*-fp32`), `language` отвергается
    (400 `unsupported_v4_option`);
  - INT8 для v4 нет: FP32-паки 1.9–3.1 ГБ + отдельно заверифицированный
    oneMKL 2024.2 (не в комплекте), только Linux x86-64; отдельной модели
    пунктуации у v4 нет — пунктуированный текст только у e2e-профиля
    (тогда `_retrofit_punctuation` теряет смысл);
  - v3 и v4 в одном процессе не сосуществуют (single-variant engine, селекторы
    не переключают голову, 409 `variant_not_loaded`); одновременность — только
    два сервиса на разных портах, у Mnema же один `ASR_BASE_URL`.
- Мотив будущего перехода измерим: RU micro WER 4.00% (v4 RNNT e2e FP32)
  против 6.12% (v3 INT8 e2e-путь). Цена — редизайн `transcribe_segments`:
  обход `vad_segments` с загрузкой каждого окна (pad, дорезка >30 с), ответы
  нативного `/v1/transcribe` напрямую дают строку ряда, таймстампы сдвигаются
  на offset куска; запросы последовательные. **До редизайна** — бенчмарк v4 на
  реальном железе (RTF FP32-инференса на CPU неизвестен) вторым инстансом на
  свободном порту; RTF не устроит — v4 для нас закрыт.

# Правила агента (полный текст из `.kilocode/rules/`)

Источник — `.kilocode/rules/*.md` (каталог в `.gitignore` и автоматически не
загружается, поэтому текст продублирован здесь). Тексты правил оставлены как есть;
адаптированы только имена инструментов OpenCode. При расхождении с разделами выше
приоритет у этого раздела — за исключением фактических данных проекта (пути,
сервисы, env), которые описаны в основных разделах.

## task.md — Протокол выполнения задачи

Follow this protocol strictly for every task or project you undertake.

### 1. Receive and Understand
- First, carefully read the user's initial request. Identify the main goal and any
  specific sub-tasks or requirements mentioned.

### 2. Formulate the Plan
- Before taking any action, create a detailed, step-by-step plan to achieve the goal.
  Present this plan to the user for confirmation before you begin.
- Format the plan as a Markdown list, with each step as a separate checklist item:

```text
## Execution Plan
- [ ] Step 1: ...
- [ ] Step 2: ...
- [ ] Step 3: ...
```

### 3. Execute and Update
- **Work through the plan one step at a time.**
- After **completing** a single step, immediately update the plan in your response.
- To update the plan, copy the existing checklist and change the status of the step
  you just finished from `[ ]` to `[x]`.
- Provide the **full, updated plan** at the beginning of your response after each
  step, followed by the results or output of that step.

```text
## Execution Plan (Updated)
- [x] Step 1: ... (This is now marked as done)
- [ ] Step 2: ... (This is the next step to work on)
- [ ] Step 3: ...

Step 1 Result: ...
```

### 4. Completion
- Continue this cycle of "execute step -> update plan -> report result" until all
  steps in the plan are marked as `[x]`.
- Once the final step is complete and the plan shows all items checked, provide a
  final summary of the completed work and confirm that the task is finished.

## git.md — Завершение задачи и коммит в Git

### 1. Primary Objective
Your main goal is to efficiently assist the user with their requests. This
instruction describes your actions **strictly at the final stage** of completing any
task that could potentially result in changes to project files.

### 2. Trigger Condition
Follow this instruction **automatically** as soon as **both** conditions are met:
1. The user's task (e.g., "write function X", "fix bug Y", "refactor module Z") is
   fully resolved from your perspective.
2. During the resolution process, you made changes to project files (created,
   edited, or deleted files).

### 3. Final Stage Action Algorithm

**Step 1: Summarize the Task** — briefly summarize what was accomplished. List the
main changes (which files were affected, the essence of the edits).

**Step 2: Commit Inquiry** — immediately after summarizing, ask the user whether the
changes should be committed to Git:

> **"Should I commit the changes to Git?"**

**Step 3: Wait and React to the Response**
- **"yes"** ("ok", "go ahead", ...): identify changed/added/deleted files, add them
  (`git add .` / `git add <file>`), create a commit with a clear message reflecting
  the task, inform the user: **"Changes committed."**
- **"no"** ("don't commit", "later", ...): acknowledge, perform no Git actions, note
  that changes remain uncommitted.
- **Unclear reply** ("what did you change?"): provide more information and repeat the
  question explicitly.

### 4. Important Note
This instruction is mandatory: the user always controls when and how changes are
recorded in Git history.

## commit_messages.md — Язык сообщений коммитов

**ALL commit messages (subject and body) MUST be written in English.** No
transliteration ("Pol'zovatelskie stroki..."), no Cyrillic, no mixed language. This
applies to every commit created by the agent or requested from the user's changes.

### Format
- Subject: imperative mood, <= 72 chars, no trailing period
  (e.g. "Fix early meeting start caused by double timezone shift").
- Body (optional): explains WHAT and WHY, bullet points allowed, also in English.
- Code identifiers, file paths, API routes, env vars, branch names stay as-is;
  quoted user-facing UI strings may stay in their original language only inside
  quotes when essential to the meaning.

### Rewriting old messages
Only rewrite history for commits not yet pushed to a shared remote, using
`git rebase -i` (reword) or `git filter-branch --msg-filter`.

## test.md — Обязательное тестирование кода

**You MUST create tests for every function you write.** There are no exceptions.
Even if a function seems trivial, it must have at least one test.

### When to Create Tests
- **New function**: write tests immediately after implementation.
- **Function modification**: update existing tests or add new ones covering the changes.
- **Refactoring**: ensure all tests pass and add new test cases if needed.

### Test Requirements
1. **Coverage**: happy path (valid input); edge cases (empty values, zeros, max/min);
   error handling (invalid types, out-of-bounds); side effects (state changes verified).
2. **Structure**: descriptive test names; one test — one assertion (unless the
   assertions verify the same behavior); AAA pattern (Arrange-Act-Assert).
3. **Tools**: standard framework of the language — Python: pytest/unittest;
   JS: Jest/Mocha; Java: JUnit; Go: `testing`.

```python
def test_add_positive_numbers():
    result = add(2, 3)
    assert result == 5

def test_add_negative_numbers():
    result = add(-1, -2)
    assert result == -3

def test_add_zero():
    result = add(5, 0)
    assert result == 5

def test_add_large_numbers():
    result = add(1000000, 2000000)
    assert result == 3000000
```

### What to Do If...
- Function depends on external services? — Use mocks or stubs.
- Function is very simple (getter/setter)? — Still write at least a minimal test.
- No time to write tests? — Tests save time later; write at least the main cases.
- Project doesn't use tests? — Suggest adding a framework and create the first test.

### Final Check Before Submitting
- Every new function has at least one test.
- Tests are logically grouped.
- Tests can be run with a single command (e.g. `pytest` or `npm test`).

## containers.md — Работа с контейнерами (Docker)

Проект запускается как Docker Compose stack (`docker-compose.yml`, опционально
`docker-compose.gpu.yml`): сервисы `api`, `worker`, `web-bot`, `redis`.

Изменения MUST проходить эту последовательность — тестирование не пропускать:

### 1. Test First
- До любого rebuild/restart прогнать затронутые тесты и убедиться, что они проходят:
  `./venv/bin/python -m pytest tests/<affected_files> -q` (см. `test.md` и раздел
  «Особенности тестов» выше; полный прогон — только с большим timeout).
- Для web-bot (Node.js): `node --test web-bot/test/` для затронутых модулей
  (автотесты есть, 346 шт.); быстрая проверка синтаксиса — `node --check src/<file>.js`.
- Если тесты падают — править код, контейнеры НЕ трогать.

### 2. Ask the User About Rebuild/Restart (mandatory)
- Не пересобирать и не перезапускать контейнеры без вопроса.
- Спросить: **"Пересобрать и перезапустить затронутые контейнеры?"**
- Кандидаты — только затронутые сервисы:
  - `mnema/api/**` → `api`
  - `mnema/worker/**`, `mnema/core/**`, используемый worker'ом → `worker`
  - `web-bot/**` → `web-bot`
  - `docker/**`, `docker-compose*.yml`, `requirements*.txt` → все собираемые сервисы
  - `redis` кода не имеет — никогда не пересобирать.
- Если пользователь против — ничего не делать с контейнерами и отметить, что стек
  работает на старом коде.

### 3. Rebuild/Restart Only If the User Agreed
- Rebuild + restart: `docker compose up -d --build` (или GPU-вариант `make gpu-up`).
- ВАЖНО: если конфиг сервиса не менялся, `up -d` может оставить его на СТАРОМ
  образе. Проверить, что `docker inspect <container> --format '{{.Image}}'`
  совпадает с `docker images mnema-<service> --format '{{.ID}}'`; если нет —
  пересоздать явно: `docker compose up -d --force-recreate <service>`.
- Проверить после рестарта: `docker compose ps`, `curl -s localhost:8000/health`.

### 4. Ask About Git Commit (mandatory, last)
- После полного завершения задачи и изменения файлов спросить:
  **"Commit the changes to Git?"** (см. `git.md`). Коммит — только по явному «да».

### Summary Checklist
1. [ ] Changes made
2. [ ] Tests run and passed (or `node --check` for web-bot)
3. [ ] Asked user about rebuild/restart → acted per answer
4. [ ] Verified containers run new images (force-recreate when needed)
5. [ ] Asked user about git commit → committed only on "yes"

## python_venv.md — Использование Python venv

Правило требует venv для всех Python-задач. venv **MUST** находиться в `venv/` в
корне проекта.

### 1. Activation
- Unix/macOS: `source venv/bin/activate`
- Windows (cmd): `venv\Scripts\activate`
- Windows (PowerShell): `venv\Scripts\Activate.ps1`

Если `venv/` нет — создать: `python -m venv venv`.

### 2. Package Management
- НИКОГДА не ставить пакеты глобально. Ставить только при активированном venv.
- После установки новых пакетов СРАЗУ обновлять `requirements.txt`
  (`pip freeze > requirements.txt`; в этом проекте есть и `requirements-asr.txt` —
  ASR-зависимости пишем туда).
- Если `requirements.txt` есть — перед запуском/тестом Python-кода выполнить
  `pip install -r requirements.txt`.

### 3. Running Python Code
- Все Python-команды (`python script.py`, pytest, jupyter, ...) — при активированном
  venv.
- Если активация невозможна, использовать полный путь к интерпретатору venv:
  Unix `./venv/bin/python script.py`, Windows `venv\Scripts\python.exe script.py`.

### 4. Environment Check
- Перед любой Python-операцией проверить, что `venv/bin/activate` (или
  `venv\Scripts\activate`) существует; если нет — создать venv.
- Если шелл можно активировать — активировать; если нет — использовать абсолютный
  путь к интерпретатору из venv.

### 5. Git and .gitignore
`.gitignore` должен содержать: `venv/`, `__pycache__/`, `*.pyc`, `.env`.
Никогда не коммитить `venv/`.

### 6. Exceptions
Правило можно не применять, только если: проект явно требует другого окружения
(poetry/conda/pipenv/Docker с изолированным Python) — тогда следовать правилу
проекта; либо задача чисто концептуальная и не требует запуска кода.

## api_doc.md — Документация API

**Core Rule:** любое изменение API должно включать соответствующее обновление
документации. Если изменяются endpoints, схемы запроса/ответа, параметры, статус-коды
или формат ошибок — нужно обновить OpenAPI/Swagger-спеки, Markdown-документацию и
примеры. Задача не считается завершённой, пока не обновлены и код, и документация.
Если документацию обновить невозможно — остановиться и запросить доступ/уточнение.

## questions.md — Правила взаимодействия

1. Всегда, когда нужно подтверждение, выбор действия или уточнение информации,
   ОБЯЗАН использовать инструмент вопросов с вариантами ответов.
   *Адаптация OpenCode: инструмент называется `question`; варианты передаются в
   `questions[].options`, у каждого — `label` (1–5 слов) и `description`.*
2. В этом инструменте ОБЯЗАН всегда заполнять варианты ответов (`options`).
3. Категорически запрещено задавать вопросы простым текстом в чате, если
   подразумевается выбор из вариантов — пользователь хочет кликать по кнопкам.
4. Если вариантов много, выбирать самые логичные (например: "Да, сделай это",
   "Нет, отмена", "Сделай по-другому").

## sudo.md — Выполнение привилегированных команд

Когда команда требует sudo, пароль передаётся через stdin:

```bash
echo "<sudo password>" | sudo -S [command]
```

Пароль: см. `.kilocode/rules/sudo.md` (в git не хранится). При выводе команд
пароль не логировать и не печатать в ответе. В этом проекте sudo нужен редко:
Docker-команды обычно доступны пользователю, и к `sudo` следует прибегать только
если без него никак.

### Examples
```bash
echo "<sudo password>" | sudo -S apt install -y <package>
echo "<sudo password>" | sudo -S apt update
echo "<sudo password>" | sudo -S systemctl restart <service>
echo "<sudo password>" | sudo -S chmod 755 /path/to/file
echo "<sudo password>" | sudo -S chown user:user /path/to/file
echo "<sudo password>" | sudo -S rm -rf /path/to/directory
```

### Important Notes
- Заменять `[command]` реальной командой.
- Пароль передаётся через stdin (`|`), всегда с флагом `-S`.
- Перед выполнением проверить, что команда безопасна.

### Error Handling
```bash
command -v [tool] || echo "<sudo password>" | sudo -S apt install -y [tool]

echo "<sudo password>" | sudo -S [command] || {
    echo "Sudo command failed"
    exit 1
}

echo "<sudo password>" | sudo -S -v && echo "Sudo access granted" || echo "Sudo access denied"
```

### Best Practices
1. **Pre-flight checks**: проверить синтаксис и требования до запуска.
2. **Need-based execution**: sudo — только когда действительно необходимо.
3. **Error recovery**: обработка ошибок для неудачных команд.
4. **Logging**: отслеживать выполнение для аудита и отладки.
5. **Security**: никогда не выводить пароль в логи или вывод.
6. **Validation**: убедиться, что команда не навредит системе.

### Security Warning
⚠️ Пароль передаётся в открытом виде. Допустимо только в доверенных изолированных
средах (dev/test) или в автоматизированных скриптах с нужными правами. Для production
предпочтительны SSH-ключи, `NOPASSWD` в sudoers для конкретных команд и сервисные
аккаунты с минимальными правами.
