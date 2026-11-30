<!-- Канонический текст заметок. Локальная untracked-копия — AGENTS.md в корне;
     после правок синхронизируйте её тем же содержимым (без этой строки). -->

# Project Notes: Mnema

## Правила работы (git)

- После любых изменений в проекте **спросить пользователя**, коммитить их или
  оставить в рабочем дереве. Без явного согласия — не коммитить.
- Коммит делать отдельным и осмысленным, сообщение — по сути изменения; не
  смешивать несвязанные правки. Локальные untracked-файлы (`AGENTS.md` и т. п.)
  в коммит не добавлять.
- Перед деплоем напоминать: `scripts/deploy-gpu.sh` требует чистое дерево —
  незакоммиченные tracked-изменения блокируют деплой.

## Особенности тестов (pytest)

- Python: использовать venv проекта: `./venv/bin/python -m pytest` (см. правило python_venv.md).
- **Полный прогон `tests/` — ~2.5–3 минуты (782 passed, 7 skipped).**
  По умолчанию Bash-команды ограничены 120 с, поэтому pytest без явного `timeout`
  будет убит посреди прогона. Всегда передавайте большой `timeout`
  (≥300000 мс) или ограничивайтесь конкретными файлами тестов.
- Во время разработки гоняйте только затронутые файлы, напр.:
  `timeout 300 ./venv/bin/python -m pytest tests/test_api_integration.py -q`
   (отдельные файлы быстрые: test_api_integration.py ~35 с).
- На `tests/` целиком вывод лучше писать в файл:
  `./venv/bin/python -m pytest tests/ -q > /tmp/pytest_out.txt 2>&1; tail -f не нужен — итог в конце файла`.
  Вывод с `| tail` при таймауте теряется полностью.
- 7 тестов скипаются штатно (нет внешних зависимостей) — это не ошибка.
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
  (186 тестов, ~18 с, без npm-зависимостей).
  Минимальная синтаксическая проверка изменённого файла — `node --check src/<file>.js`.

## Деплой на GPU-сервер (удалённый ИИ-сервер)

- Сервер: задать в `scripts/deploy-gpu.local.env` (untracked; `DEST_SSH=user@host`,
  `DEST_DIR=...`) или через переменные окружения; в git — только плейсхолдер
  `user@mnema-gpu.internal`. Каталог на сервере: `/srv/mnema`.
- Деплой из репо: `./scripts/deploy-gpu.sh` — локально создаётся git-bundle текущей
  ветки, копируется по scp на сервер, там `git fetch <bundle> + git reset --hard FETCH_HEAD`
  (push в origin не используется, untracked-файлы сервера не затрагиваются), затем
  `docker compose -f docker-compose.yml -f docker-compose.gpu.yml -f docker-compose.override.yml build` +
  `run --rm --no-deps api python -m alembic upgrade head` (миграции перед up) +
  `up -d --force-recreate --no-deps api worker web-bot` (`--no-deps` обязательно —
  иначе up пересоздаст изменённые зависимости, напр. redis, и сбросит очередь).
  Требует чистое дерево (иначе выходит с ошибкой); коммитить нужно до деплоя.
  Перед деплоем проверяет активные записи через `GET :8000/api/jobs`
  (`scripts/check-active-jobs.sh`: launching/recording/uploading/processing →
  выход с ошибкой, чтобы `--force-recreate web-bot` не убил живой браузер,
  а `--force-recreate worker` — не оборвал ASR/диаризацию посередине встречи);
  проверка повторяется на сервере непосредственно перед `force-recreate` (build/alembic
  длятся минуты — встречa может начаться в этом окне); неизвестное состояние
  (API недоступен/ответ не разобрался) блокирует так же; политика — `scripts/deploy-guard-lib.sh`
  (тестируется в tests/test_deploy_active_check.py); обход — `FORCE_DEPLOY=1`.
- Периметр `API_TOKEN` (P1-4): когда в `.env` задан `API_TOKEN`, все `/api/*`
  требуют заголовок `X-API-Key` (или Bearer/cookie); `curl` /api на сервере без
  токена вернёт 401 = «неизвестное состояние», деплой заблокируется. Деплой-гард
  берёт токен из `deploy-gpu.local.env` (локально) и из серверного `.env`
  (на сервере); web-bot получает его же через `env_file: .env` и шлёт `X-API-Key`
  в каждом запросе. `/health`, `/static/`, `/auth/`, `/confirm-end/` — без токена.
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
- Веса pyannote: кэш HF — volume `mnema_hf-cache`; кэш `/root/.cache/torch/pyannote`
  ephemeral. Признак устаревших весов в логах: `Model was trained with
  pyannote.audio 0.0.1, yours is 3.4.0` — лечение: `rm -rf /root/.cache/torch/pyannote`
  в контейнере + `docker restart mnema-worker-1` (HF_TOKEN в контейнере есть,
  скачается заново).
- Проверка после деплоя: `docker compose ps`, `curl -s localhost:8000/health`,
  `docker exec mnema-worker-1 printenv ASR_DEVICE DIAR_FP16` (ожидание: `cuda:0`, `0`).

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
- Тесты: `tests/test_word_split.py` (индекс, резка, рендер, сбор слов ASR, resort,
  multi_voice, rebase при разделении встреч).

## Выгрузка в самба-шару (SMB-зеркало, `mnema/core/export.py`)

- Транспорт — CIFS-маунт на хосте (`//server/share` → `/mnt/mnema-export`,
  настройка: `scripts/smb-mount.sh`), bind-mount в `worker`/`api` как `/export`.
  В коде — обычная запись файлов, SMB-библиотек нет.
- Хостовый маунт **обязательно** с `iocharset=utf8` (есть в fstab-строке
  скрипта), иначе имена кириллицей бьются.
- `.env` на сервере (untracked): `EXPORT_HOST_DIR=/mnt/mnema-export`,
  `EXPORT_DIR=/export`. Без них выгрузка — no-op (`export_configured()=False`).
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
- **Сопоставление комнат — внешний JSON** `config/planer_rooms.json` (в git), путь
  переопределяется env `PLANER_ROOMS_FILE`. Формат — объект
  `{"<комната портала>": "<заголовок пресета>"}`, по дефолту
  `{"Room Gold":"Gold","Room Silver":"Silver","Room Vip":"VIP"}`. Правка файла
  подхватывается без рестарта (кэш по mtime/size); нет/битый файл → warning в лог и
  встроенная дефолтная карта. На сервере можно вынести за репозиторий:
  `PLANER_ROOMS_FILE=/data/config/planer_rooms.json` (untracked, `git reset --hard`
  при деплое не затронет).
- Встречи интеграции помечаются `created_by=planer`; поиск при PATCH/DELETE — по
  title (+date) или job_id только среди них, ручные встречи не затрагиваются.
- Наивные datetime из портала = локальное время (APP_TZ, МСК). На сервере APP_TZ
  закреплён в compose литералом `Europe/Moscow` — не менять, иначе съедет расписание.
- Проверка после деплоя: API-логи на warning `planer integration: нет пресетов...`
  (lifespan проверяет `missing_room_presets()` по карте комнат); при нём — завести
  пресеты (`POST /presets/add`) для недостающих комнат.

## Документация API

- `docs/api.md` — описание REST API (маршруты, ответы, переходы статусов,
  авторизация `API_TOKEN`); автодокументация FastAPI — `/docs`, `/redoc`
  (security-схемы X-API-Key/Bearer/cookie регистрируются в `_custom_openapi`
  в `mnema/api/main.py`). При изменении маршрутов/поведения/периметра —
  обновляйте `docs/api.md` в том же коммите (проверялось по `26b1a8c`:
  код ушёл без документации).
