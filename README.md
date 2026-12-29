# Mnema

Автопротокол созвонов Zoom: «Mnema помнит, кто что сказал».

Mnema подключается к встречам Zoom веб‑клиентом (Playwright/Chromium), пишет
микс WebRTC‑аудио, распознаёт речь (внешний ASR/LLM), определяет говорящих
**только по голосу** (диаризация + голосовой реестр) и формирует протокол
(md/docx/json) с полной аудио‑выгрузкой. Единственный интерфейс управления —
веб‑панель (`api`).

Внешние ASR (`gigastt`, OpenAI‑совместимый `POST /v1/audio/transcriptions`) и
LLM (`ollama`) **не деплоятся** Mnema — подключение по URL
(`ASR_BASE_URL` / `LLM_BASE_URL`). Поэтому при заданных URL аудио уходит на ASR,
а стенограмма (фрагменты текста) — на LLM: это внешние получатели данных наряду
с самим Zoom и SMTP‑сервером для писем (см. «Приватность и безопасность»). Без
них система деградирует корректно: локальный faster‑whisper в worker, протокол
замирает на стенограмме (`awaiting_llm`).

## Возможности

- автоподключение к запланированным встречам Zoom по расписанию (импорт `.ics`),
- автоматический приём расписания из почты (IMAP + ICS-приглашения): создание,
  перенос и отмена встреч по письмам (`MAIL_*` в `.env`, страница «Почта»),
  фильтры тем/комнат `MAIL_TOPIC_*_MATCHES` и `MAIL_ROOM_*_MATCHES`,
- запись микса с ack‑протоколом и **salvage**‑восстановлением после обрывов —
  приоритет «звук записывается всегда»,
- VAD → диаризация (pyannote) → ASR по сегментам → эмбеддинги → матчинг с
  реестром голосов; уточнение нераспознанных говорящих оператором,
- пословное разделение перебиваний: смена говорящего внутри одной ASR‑фразы
  режется на отдельные реплики по word‑level таймстампам и границам диаризации
  (`DIAR_WORD_SPLIT`), короткие вставки атрибутируются по диаризации,
- стенограмма с коалесценцией реплик и разделением непрерывной записи на
  несколько совещаний (LLM‑детекция границ),
- LLM‑протокол: сводки по темам, решения, задачи с дедлайнами; вывод
  md/docx/json + плеер mp3 с переходом по реплике,
- загрузка архивных аудио/видео записей (чанки с возобновлением) — полный
  цикл анализа как у живых встреч,
- HTML‑уведомления о сбоях (со скриншотом), готовности протокола и т. п.,
- опциональное SMB‑зеркало результатов (`dd.mm.yy/<Топик>.mp3 + протокол`),
- распознавание говорящих исключительно по голосу — web‑микс не содержит
  имён участников.

## Архитектура

4 контейнера, 2 своих образа (3 с GPU‑оверрайдом):

```
api      FastAPI + Jinja2/htmx + APScheduler (планировщик, maintenance)   :8000
worker   RQ: очереди prep / asr / speaker / structure (тот же python-образ)
web-bot  Node 20 + Playwright + Chromium, запись webm/wav/mp3,
         headful под Xvfb, экраны через noVNC                             :8080-8100
redis    очередь RQ + локи (порт наружу не публикуется, только docker-сеть)
db       не контейнер: SQLite на volume /data (Alembic; Postgres = смена DATABASE_URL)
```

Worker потребляет четыре RQ‑очереди (`WORKER_QUEUES=prep,asr,speaker,structure`,
`WORKER_CONCURRENCY` процессов + встроенный RQScheduler для depends_on).
`prep` (распаковка/VAD) подключается всегда, даже если его нет в
`WORKER_QUEUES`: тяжёлый ASR не блокируется подготовкой (head-of-line).
Планировщик встреч и maintenance — APScheduler внутри `api`.

Экраны браузера web‑бота доступны через noVNC: slot 0 (порт 8080) — экран
настройки/логина Zoom, slot 1…N (8081+, `VNC_MAX_SLOTS`) — экраны живых встреч
(кнопка «Экран» на странице встречи). Нужны для ручного прохода reCAPTCHA и
контроля записи. По умолчанию экраны noVNC и панель API опубликованы только
на loopback (`API_PUBLISH_BIND`/`VNC_PUBLISH_BIND=127.0.0.1:`) — с рабочей
станции доступ через ssh-туннель/reverse-proxy. Пустое значение (ключ не
задан или оставлен пустым) тоже означает `127.0.0.1`: compose использует
`${API_PUBLISH_BIND:-127.0.0.1:}`. Для публикации во внешнюю сеть задайте
адрес с завершающим двоеточием — `API_PUBLISH_BIND=0.0.0.0:` (все интерфейсы)
или `API_PUBLISH_BIND=192.168.1.10:` (конкретный IP), аналогично
`VNC_PUBLISH_BIND` — и обязательно `API_TOKEN`/`VNC_PASSWORD`.

Контейнеры работают от непривилегированного пользователя `mnema` (uid 10001,
один и тот же в api/worker/web-bot — общий volume `/data`). Entrypoint при
старте разово выравнивает владельца `/data` (O(1)-проверка; полный `chown -R`
— только на первом запуске после перехода).

Все LLM‑анализы (протокол и детекция границ) сериализованы FIFO‑локом в
redis — одновременно к LLM идёт ровно один запрос.

## Быстрый старт (dev, CPU)

```bash
cp .env.example .env         # заполните [R]-ключи: ZOOM_PROFILE_DIR, SMTP_HOST, NOTIFY_EMAIL_TO, ARCHIVE_DIR
docker compose up -d --build # 4 контейнера
# первый login/perelogin Zoom-сессии (headful, окно доступно по noVNC :8080;
# если стек уже запущен — сначала `docker compose stop web-bot`, только когда нет
# активных записей: порты 8080-8100 заняты):
make login                   # = HEADFUL=1 docker compose run --rm --service-ports web-bot
# панель: http://localhost:8000, noVNC-настройка: http://localhost:8080/vnc.html
```

## Быстрый старт (GPU)

Тот же стек, но `worker` собирается на CUDA‑образе
(`docker/Dockerfile.python.gpu`, torch + cu124) и считает
диаризацию/ASR/эмбеддинги на NVIDIA GPU:

```bash
cp .env.example .env
make gpu-up        # = docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
make gpu-logs      # в логе: "pyannote: device=cuda:0 ..."
make gpu-down
```

Требования к хосту: драйвер NVIDIA (CUDA ≥12.4) +
`nvidia-container-toolkit`. `api`/`web-bot` остаются на лёгком CPU‑образе.
Если CUDA недоступна, worker молча откатывается на CPU.

Ключевые переменные: `ASR_DEVICE=cuda:0`, `WHISPER_COMPUTE_TYPE=float16`
(ASR ~×2), `DIAR_BATCH_SIZE` (по умолчанию 4 — безопасный дефолт; на GPU
можно поднять, но 32 на 30-минутной записи даёт OOM).
`DIAR_FP16` по умолчанию 1, но `docker-compose.gpu.yml` выставляет
`DIAR_FP16=0`: в fp16 pyannote склеивает разных говорящих в один кластер,
а качество диаризации важнее скорости. pyannote‑модели gated — нужен
`HF_TOKEN`.

Голосовой матчинг использует `EMBEDDING_MODEL`
(по умолчанию `pyannote/wespeaker-voxceleb-resnet34-LM`, 256-D — та же
WeSpeaker-модель, что внутри диаризации 3.1); смена модели/обновление с
легаси 32-D/512-D эталонов требует пересборки профилей: автоматически
(maintenance → `run_repair_profiles`; профили, чьи записи уже удалены
retention, не чинятся и в авто-цикле не участвуют) или вручную
`python -m mnema.core.speaker_backfill --refresh` / кнопка «Пересобрать
несовместимые эталоны» на странице «Реестр голосов». Диагностика и
предложение порогов: `python -m mnema.core.voice_diagnostics` и
`python -m mnema.core.voice_calibration`. Диаризация поддерживает pyannote
3.x (3.1) и 4.x (`speaker-diarization-community-1`, VBx): модель
выбирается автоматически по версии библиотеки или задаётся `DIAR_MODEL`.
Подсказка числа спикеров по участникам (`DIAR_ATTENDEES_HINT`) передаётся
только для комнат до 14 участников: для больших ложный потолок-16 схлопывал
бы реальных говорящих — без подсказки честнее.

## Конвейер обработки

```
запись микса (webm) -> ffmpeg -> WAV + mp3 -> VAD -> диаризация
-> ASR по сегментам (внешний STT; fallback faster-whisper) -> эмбеддинги
кластеров -> матчинг с голосовым реестром -> (пороги) -> уточнение
оператора -> накопление профилей -> стенограмма (коалесценция реплик)
-> разделение встреч (LLM-детекция границ) -> LLM-протокол
```

Длинные записи VAD и локальный faster-whisper обрабатывают кусками
(`VAD_CHUNK_S`/`ASR_LOCAL_CHUNK_S`, по умолчанию 600 с), поэтому память
worker'а ограничена размером куска, а не длительностью встречи.

Атрибуция говорящих уточняется пофразово и пословно: ASR‑фразы режутся по
границам diar turns (при частых перебиваниях — по словам, `DIAR_WORD_SPLIT`),
чужие фразы переносятся в свой кластер по voiceprint‑проверке (`_phrase_resort`).
Если speaker‑ветка обогнала ASR, resort откладывается (`phrase_resort_wait`) и
выполняется задачей `run_phrase_backfill` после `asr_done`; успешный проход
one-shot снимает wait‑событие, при ошибке/отсутствии ASR оно сохраняется для
повтора.

Порядок «уточнение людей → анализ»: LLM‑протокол строится **после** того,
как все говорящие определены. При нераспознанных голосах Job останавливается
в `awaiting_review` (дедлайн `REVIEW_TIMEOUT_HOURS`), после закрытия уточнений
обработка продолжается.

Состояния Job: `scheduled → launching → recording → processing →
[awaiting_review?] → [awaiting_llm?] → done | failed`. Для архивных загрузок:
`scheduled → uploading → processing → …`. Из `failed` возможен возврат в
`processing` (перезапуск), `uploading` (salvage‑досыл аудио) и `scheduled`
(авто-перезапуск `room_busy` после освобождения комнаты); `launching →
processing` разрешён как fallback для `/finished`, если статус `recording` не
дошёл. Перезапуск LLM из `done`/`awaiting_llm` — кнопка в UI и
`POST /jobs/{id}/rerun-llm`. Отмена (`DELETE /api/jobs/{id}`) из активного
статуса переводит Job в `cancelled`; если worker уже в `processing`, протокол
не строится (событие `llm_cancelled`), а `cancelled` терминален.

### Надёжность записи

- **ack‑протокол чанков**: страница хранит чанки в памяти, пока Node не
  запишет их на диск и не подтвердит; ENOSPC/IO не теряет аудио;
- disk‑guard (`MIN_FREE_DISK_MB`), мониторинг здоровья MediaRecorder/AudioContext
  с оживлением (`recorder_revived`);
- ранний алерт о тишине: если уровень звука ниже порога держится
  `SILENCE_ALERT_MIN` минут, оператор получает письмо с noVNC, не дожидаясь
  автовыхода по плановой встрече;
- плановое окончание `end_at` — мягкое: пока идёт звук, бот не выходит, поэтому
  совещание может переработать план (в т. ч. зайти в слот следующей встречи
  той же комнаты — `room_busy` погасит второй запуск, а запись потом
  разделится). После планового `end_at` активируется проверка тишины:
  непрерывная тишина `SILENCE_END_TIMEOUT_MIN` → Leave (продолжающийся
  звук/переработка не даст выйти);
- **удержание в комнате**: перед автовыходом по тишине web-bot перечитывает
  `next_room_start_at` из `join-info` и, если следующая встреча того же
  Zoom-ID по плану начинается не позже `ROOM_HOLD_LOOKAHEAD_MIN` (30 мин),
  остаётся в комнате и ждёт её фактического начала до
  `start_at + ROOM_HOLD_GRACE_MIN` (15 мин; `0` — выключить). Так встреча,
  чей запуск уже погашен `failed(room_busy)` на prejoin, попадает в ту же
  запись и выделяется split'ом; окно ограничено, поэтому большой перерыв
  бот пережидает только при настроенном lookahead;
- **End meeting for all / `/finished`**: когда запись всё же освободила
  комнату (ведущий завершил её для всех, сработал лимит или ручной выход),
  API в `/finished` возвращает в расписание ближайшую к текущему моменту
  встречу той же комнаты, уже погашенную `failed(room_busy)` (сначала ещё не
  начавшуюся, иначе последнюю просроченную; окно `start_at записи ..
  now + ROOM_HOLD_LOOKAHEAD_MIN`), и сразу ставит её запуск
  (`room_busy_retry`) — бот заходит в следующий созвон по расписанию, не
  дожидаясь ручного перезапуска. Расширенное (относительно grace) окно
  покрывает слот, который затянувшаяся запись перекрыла надолго: без этого
  встреча оставалась бы `failed(room_busy)` и не записалась бы. Слот старше
  `LAUNCH_MAX_LATE_MIN` не перезапускается — остаётся `failed(room_busy)`
  для split'а без лишнего `launch_missed`; переход в `scheduled` разрешён
  только из `failed` (защита от гонки с уже стартовавшим `launching`).
  Неудачный вход (`/status failed`, не `room_busy`) тоже освобождает
  комнату — погашенные соседи возвращаются в запуск в узком окне `now -
  grace .. now + lookahead`, чтобы каскад перезапусков не уходил в старые
  слоты.
  `JOIN_DEADLINE_MIN` ждётся от запуска web-bot (по умолчанию
  15 мин, т.е. до `start_at + 8 мин` при prejoin 7 мин), поэтому опоздание
  ведущего не обрывает вход;
- явный жёсткий лимит длительности `duration_max_min` (API): web‑бот завершает
  запись не позже `start_at + duration_max_min`, более ранний `end_at`
  приоритетнее; `0`/не задано — без лимита. `.ics` сохраняет `DTEND` в
  `end_at` и `duration_max_min` не задаёт;
- **salvage**: web‑бот дособирает сырые сегменты с диска (в т. ч. orphan'ы
  после краха) в финальные файлы и досылает через `POST .../finished`;
  повторный `/finished` идемпотентен (уже выполняющаяся задача не ставится в
  очередь второй раз), watchdog `stalled_recording_watch` поднимает зависшие
  в `recording`;
- EBML‑склейка сегментов без потерь на битых швах;
- **отмена запущенной встречи**: `launching`/`recording` получают stop, а запуск
  другой встречи той же комнаты с наступившим `run_at` откладывается на
  stop‑grace (`STOP_GRACE_S` = 180 с), пока бот не вышел из комнаты; отмена
  `scheduled` grace не создаёт, будущие `run_at` не сдвигаются. Если stop
  пришёл, когда job ещё не взята в работу, web-bot запоминает его и проверяет
  до первого `POST launching` (`confirmLaunch`), не запуская браузер зря;
- **`/finished` на `cancelled`**: если встречу отменили во время записи,
  web-bot всё равно регистрирует аудиофайлы (идемпотентно по `UNIQUE (job_id,
  kind)`), чтобы запись не оставалась сиротой до retention; статус остаётся
  терминальным `cancelled`;
- ручной безопасный выход из «бессмертной» встречи: `POST /api/jobs/{id}/confirm-end`
  присылает письмо со ссылками «Завершить» / «Посмотреть экран».

### Разделение встреч

Одна запись может содержать несколько совещаний подряд. Если вокруг записи в
том же Zoom‑ID есть запланированные почтой/планером/ICS встречи, кандидаты
границ берутся из их `start_at` относительно фактического начала записи
(`started_ts`), а темы частей — из названий этих встреч. Такие уже созданные
Job'ы переиспользуются как части (`source=split`), а не остаются
`failed(room_busy)` дублями; встреча, погашенная `room_busy` и перезапущенная
после освобождения комнаты (событие `room_busy_retry`), остаётся кандидатом
границы и после повторной неудачи перезапуска, и пока релонч ещё идёт
(`launching`/`recording`/`processing`) — её слот покрыт записью родителя.
Завершённый отдельно релонч (`done`) границей не подменяется. При
настроенном LLM фактическая граница
уточняется по стенограмме (встреча могла переработать — режем по реальному
переходу; LLM получает число плановых встреч, их времена и темы как подсказку
и явное указание делить запись); если LLM недоступен,
упал или не нашёл уверенного кандидата, остаётся плановая граница, сдвинутая
к ближайшей паузе. Без плана работает прежняя LLM‑детекция границ по
стенограмме; при уверенности ≥ `SPLIT_MIN_CONFIDENCE` хвосты переезжают в
дочерние Job'ы, аудио режется, каждая часть получает свой протокол.
Kill‑switch `SPLIT_MEETINGS=0` (весь этап) и `SPLIT_BY_SCHEDULE=0` (только
LLM‑детекция). Если следующая встреча той же комнаты по расписанию не
смогла стартовать (`room_busy`), в журнале идущей записи появляется событие
`schedule_overlap` («по расписанию в HH:MM должна была начаться другая
встреча … — запись продолжена»). Решение фиксируется в `jobs.split_json` —
повторный запуск не делит повторно. Pending-уточнения кластеров переносятся
(или дублируются при пересечении границы) в дочерние встречи вместе с
сегментами, поэтому карточка `/reviews` не остаётся с пустыми
«Эталонными фрагментами»; осиротевшие заявки лечит maintenance-тик.

В SMB‑зеркало по умолчанию выгружается отдельный аудиофайл на каждую часть
(`EXPORT_SPLIT_AUDIO=1`); при `EXPORT_SPLIT_AUDIO=0` в шару попадает один файл
исходной записи, а аудио дочерних встреч не выгружается.

## Управление

- **Веб‑панель**: дашборд, встречи/расписание (импорт `.ics`, пресеты ссылок
  Zoom с паролями), детали Job (event‑log, стадии, аудио, экран VNC, выход из
  встречи, rerun LLM), протоколы (плеер с переходом по реплике), очередь
  уточнений, реестр голосов (регистрация с микрофона, прослушивание эталонов
  и кластеров, переверификация), редактирование сегментов, почта (состояние
  IMAP, ручная проверка ящика, последние встречи из писем), настройки
  оператора (`/settings`: почта, SMTP, LLM/ASR, пороги, retention, экспорт),
  управление учётками (`/users`: роли, блокировка, сброс пароля — только admin).
- **REST**: полное описание — `docs/api.md`; Swagger — `GET /docs`.
- **Уведомления** — HTML‑письма: failure + скриншот, `protocol_ready`,
  `awaiting_llm`, `confirm_end`, `job_export_failed`; cooldown и дайджест
  настраиваются.

## Конфигурация

Bootstrap-ключи и инфраструктура — в `.env` или переменных окружения;
полный самодокументированный список — `.env.example` (генерируется из реестра
`mnema/core/registry.py`: `python -m mnema.core.registry > .env.example`,
`make example`). Классы ключей: `[R]` required, `[D]` defaulted,
`[C:*]` capability. Тесты ловят дрейф реестра и примера
(`tests/test_registry.py`); на старте сервисов — preflight `[R]`‑ключей.

Операторские настройки (почта, уведомления, LLM/ASR, пороги, retention,
экспорт) можно менять в веб-интерфейсе **`/settings`** или через
`/api/settings`. Приоритет: значение из UI → `.env` → дефолт реестра.
Секреты хранятся отдельно в `DATA_DIR/secrets/app_secrets.json` (каталог
`0700`, файл `0600`) и никогда не отдаются в UI/API в открытом виде. Смена
хоста LLM/ASR/IMAP/SMTP требует нового секрета в том же запросе — иначе
сохранённый ключ мог бы уйти на подменённый хост. Ключи моделей/устройства ASR
применяются после рестарта worker; остальные — без рестарта (см.
`docs/api.md`, раздел «Настройки»). Лимиты: `MAX_REQUEST_MB` (80) для обычных
тел, `UPLOAD_MAX_CONCURRENT` (4) для архивных загрузок; длинные аудио
обрабатываются кусками `VAD_CHUNK_S`/`ASR_LOCAL_CHUNK_S`.

Capabilities (деградация без внешних сервисов):

- `LLM_BASE_URL` пуст → запись и стенограмма делаются, Job → `awaiting_llm` + письмо;
- `ASR_BASE_URL` пуст → fallback faster‑whisper в worker;
- задан, но не отвечает → `misconfigured` видно в `/api/capabilities`
  (свежий probe) и на дашборде после первого probe; `/health` внешние
  сервисы не опрашивает;
- `MAIL_SCAN=0`/нет `MAIL_IMAP_HOST` → почта не опрашивается (`mail: not_configured`);
  при включении — `MAIL_IMAP_USER`/`MAIL_IMAP_PASSWORD` и обязательный
  allowlist `MAIL_IMAP_SENDERS` (адреса или `@домены`); пусто — письма
  не импортируются; хост по умолчанию — `SMTP_HOST`. Дополнительно тема
  (`SUMMARY`/тема письма) и комната (`LOCATION`) фильтруются regexp-парами
  `MAIL_TOPIC_MATCHES`/`MAIL_TOPIC_NOT_MATCHES` и
  `MAIL_ROOM_MATCHES`/`MAIL_ROOM_NOT_MATCHES` (пусто — без фильтра; битый
  regexp — fail-closed; CANCEL фильтров не касается).
- `SMTP_HOST` задан, а `MNEMA_PUBLIC_URL` пуст/дефолтный `localhost`/`127.0.0.1` →
  `links: misconfigured` в `/api/capabilities` (и в `/health`) плюс warning на
  старте api: ссылки `confirm-end` и на протоколы в письмах откроются только на
  сервере. Для писем наружу задайте внешний адрес, например
  `MNEMA_PUBLIC_URL=https://mnema.example.ru`; запись при этом не прерывается.
- `EXPORT_DIR` задан, но каталог недоступен/не writable или в нём нет маркера
  `.mnema-export` → `export: misconfigured` в `/api/capabilities` и `/health`,
  а также в строке «Выгрузка в шару» на дашборде; retention работает
  fail-closed — старые записи не удаляются, приходит alert. Маркер появляется
  после первой успешной выгрузки или создаётся `scripts/smb-mount.sh`.
  Проверка `export_state` кэшируется на 5 с и обновляется в фоне (таймаут 1 с):
  зависший CIFS-маунт не блокирует `/health`, на холодном кэше отдаётся
  `export: pending` (нейтральный бейдж на дашборде).
- `SMTP_SSL=1` (или порт 465) — implicit TLS с первого байта, иначе STARTTLS;
  `SMTP_REQUIRE_TLS=1` запрещает отправку без него. Если заданы
  `SMTP_USER`/`SMTP_PASSWORD`, а relay не предлагает STARTTLS, письмо не
  отправляется (fail-closed) — открытый AUTH разрешается явно
  `SMTP_ALLOW_PLAINTEXT=1`.

## LLM через ChatGPT/Codex OAuth (опционально)

Mnema общается с LLM только по OpenAI-совместимому `/v1/chat/completions`
(`LLM_BASE_URL`). Подписку ChatGPT можно подключить через опциональный
sidecar `llm-proxy` (профиль compose `llm-oauth`, образ CLIProxyAPI): он
делает OAuth-логин Codex/ChatGPT, хранит и обновляет токены и переводит
ChatGPT Responses API в chat completions.

1. В `.env`: `LLM_API_KEY=mnema-local` (или свой ключ) — он же станет
   клиентским ключом прокси; порт 8317 по умолчанию слушается только на
   `127.0.0.1`.
2. `docker compose --profile llm-oauth up -d llm-proxy`
3. Логин по device-code (печатает URL и код; токены — в volume
   `llm-proxy-auth`):
   `docker compose --profile llm-oauth exec llm-proxy /CLIProxyAPI/CLIProxyAPI -config /tmp/config.yaml -codex-device-login`
4. Список моделей: `curl -H "Authorization: Bearer mnema-local" http://127.0.0.1:8317/v1/models`
5. В `.env` или `/settings`: `LLM_BASE_URL=http://llm-proxy:8317/v1`,
   `LLM_MODEL=<модель из списка>`; пересоздать api/worker:
   `docker compose up -d --force-recreate api worker`.
6. Проверка: `curl -s localhost:8000/api/capabilities`.

Профиль `llm-oauth` не стартует при обычном `docker compose up -d`; на
сервере для него используйте те же `-f` и `--profile llm-oauth`. При смене
`LLM_API_KEY` пересоздайте `llm-proxy` (конфиг рендерится из шаблона при
старте). Эндпоинт ChatGPT/Codex недокументирован, а подписка не предназначена
для сторонних приложений: лимиты и блокировки — на стороне OpenAI.

## Загрузка архивных записей

На вкладке «Встречи» — загрузка видео/аудиофайла прошедшей встречи
(mp4/mkv/mov/avi/webm/m4a/mp3/wav/…): чанки с возобновлением
(`POST /api/uploads*`), затем полный цикл анализа как у живых записей.
Лимиты: `UPLOAD_MAX_GB` (8), `UPLOAD_CHUNK_MB` (16), `UPLOAD_MAX_CONCURRENT`
(4 одновременные загрузки); обычные запросы ограничены `MAX_REQUEST_MB` (80).

## Выгрузка в SMB-шару (опционально)

Зеркало результатов: `EXPORT_DIR` (в контейнере `/export`) — хостовый
CIFS‑маунт (`scripts/smb-mount.sh`, обязателен `iocharset=utf8`), bind‑mount в
`worker`/`api`. Структура: `<EXPORT_DIR>/дд.мм.гг/<Топик>.mp3`,
`<Топик> - стенограмма.md` и `<Топик> - протокол.md/.docx` (протокол
обновляется при пересборке/уточнениях).
Для разделённой встречи каждая часть получает свой файл (`EXPORT_SPLIT_AUDIO`,
по умолчанию включено); при выключении выгружается один файл полной записи.
Без `EXPORT_DIR`/`EXPORT_HOST_DIR` выгрузка — no‑op. Отказ сети не роняет job:
событие `export_error` + ретраи в maintenance. Реализация: `mnema/core/export.py`.

## Тесты

```bash
python -m venv venv && ./venv/bin/pip install -r requirements.txt && ./venv/bin/pip install -r requirements-dev.txt
./venv/bin/python -m pytest    # 1688 passed, 10 skip, unit + api-integration + offline pipeline smoke (без сети/Zoom/GPU, ~5 мин)
node --test web-bot/test/      # 346 тестов web-bot: ack-drain, record guard, salvage, склейка webm, детектор тишины, лимит длительности, launch-retry
```

Postgres-smoke (миграции, Job CRUD, sequence) запускается только при
`TEST_POSTGRES_URL`; без него `tests/test_postgres_smoke.py` пропускается.
Драйвер `psycopg2-binary` уже в `requirements.txt`:

```bash
# Postgres 16 для локального прогона
docker run --rm -d --name mnema-pg -p 5432:5432 \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=mnema_test postgres:16

TEST_POSTGRES_URL=postgresql+psycopg2://postgres:postgres@localhost:5432/mnema_test \
  ./venv/bin/python -m pytest tests/test_postgres_smoke.py -q
```

CI — `.github/workflows/ci.yml`: три независимых job'а (подмножество
pytest на SQLite, `node --test web-bot/test/`, Postgres 16 service с
`alembic upgrade head` и smoke-тестом). Полный набор с ASR/диаризацией в CI
не гоняется — для него нужны GPU и внешние сервисы.

## Deploy на прод-сервер

```bash
./scripts/deploy-gpu.sh    # сервер сам забирает запушенный origin/main по HTTPS; push обязателен

# вручную на сервере — только с тремя -f (base + gpu + локальный override):
docker compose -f docker-compose.yml -f docker-compose.gpu.yml \
  -f docker-compose.override.yml up -d --build
# миграции api поднимает сам (ALEMBIC_UPGRADE_ON_START=1), либо:
docker compose -f docker-compose.yml -f docker-compose.gpu.yml \
  -f docker-compose.override.yml run --rm --no-deps api python -m alembic upgrade head
```

`scripts/deploy-gpu.sh` — эталонный деплой‑скрипт: сервер сам делает `git fetch`
из публичного GitHub-репозитория по HTTPS, сверяет приехавший коммит с локальным
HEAD и только потом выполняет `reset --hard`; compose запускается с тремя `-f`
(base + gpu + override). Реальные адрес сервера и каталог задаются в untracked
`scripts/deploy-gpu.local.env` (`DEST_SSH`, `DEST_DIR`), URL можно переопределить
через `DEPLOY_GIT_URL`. Незапушенный HEAD останавливает деплой, а не выкатывает
старый код. Миграции выполняются после финального deploy-guard, непосредственно
перед `--force-recreate`; если `/health` после запуска не поднялся, скрипт
завершается с ошибкой. Подробности эксплуатации — `docs/DEV-NOTES.md`.

Персистентное (не в git): `db.sqlite`, `/data/archive`, `/data/zoom-profile`.
Проверка Zoom‑сессии по расписанию — `SESSION_HEALTHCRON` (ежедневно по
умолчанию); результат виден в `/health` и на дашборде. `mkvmerge`, `ffmpeg` —
в образе.

## Приватность и безопасность

- Биометрия голоса — только при согласии участников.
- Данные не покидают вашу инфраструктуру, **кроме явно настроенных каналов**:
  - **Zoom** — встреча идёт через серверы Zoom (транспорт вне контроля Mnema);
  - **ASR** — при заданном `ASR_BASE_URL` аудио (микс или VAD‑сегменты)
    отправляется на этот внешний STT‑сервис;
  - **LLM** — при заданном `LLM_BASE_URL` стенограмма/её фрагменты и служебный
    текст уходят на этот внешний LLM (ollama и совместимые);
  - **SMTP** — письма‑уведомления (с ссылками на протокол) уходят через ваш
    `SMTP_HOST`;
  - **SMB‑шара** — при включённом `EXPORT_DIR` копия аудио, стенограммы и протоколов
    пишется на смонтированный сетевой ресурс.
- Чем меньше внешних URL, тем меньше поверхность утечки: без `ASR_BASE_URL`
  речь распознаётся локально (faster‑whisper в worker), без `LLM_BASE_URL`
  протокол не строится (Job → `awaiting_llm`). Локального LLM в поставке нет —
  даже ollama подключается как `LLM_BASE_URL`.
- БД, биометрия и профили Zoom наружу не выгружаются. Архив (аудио/протоколы)
  живёт на volume `data`; копия на сетевой ресурс появляется только при
  включённом SMB‑зеркале (`EXPORT_DIR`).
- Пароли встреч не пишутся в логи и письма (`pwd_ref`, секреты вне git).
- Авторизация: машинный ключ `API_TOKEN` (`X-API-Key`/Bearer, web-bot/curl)
  и учётки людей — вход логином/паролем (`POST /auth/login`), cookie
  `mnema_session` (в БД только sha256 токена, TTL `USER_SESSION_TTL_DAYS`,
  default 30, минимум 1 день), роли `admin`/`operator`; пароли — scrypt,
  от `USER_PASSWORD_MIN_LEN` (12) до 128 символов. Периметр включается чисто
  по env — задан `API_TOKEN` или `INTERNAL_API_TOKEN`; при обоих пустых
  открытый режим доверенной сети (учётки не заводятся). Первый админ —
  `ADMIN_BOOTSTRAP_USER`/`ADMIN_BOOTSTRAP_PASSWORD` (пароль дословно) при
  пустой таблице `users`. Неудачные входы лимитируются по IP
  (`AUTH_LOGIN_MAX_ATTEMPTS`, 10, за `AUTH_LOGIN_WINDOW_S`, 300 с) и по имени
  аккаунта (порог ×10 — против lockout-DoS); `0` отключает лимит. Браузерные
  POST с сессией защищены CSRF (same-origin или double-submit cookie
  `mnema_csrf`). Панель и noVNC (порты 8000, 8080‑8100) по умолчанию слушают
  только `127.0.0.1`; не выставляйте их в недоверенную сеть без
  reverse-proxy/SSH-туннелей, `API_TOKEN`/учётных записей, `VNC_PASSWORD`.
- Контейнеры — от непривилегированного пользователя `mnema` (uid 10001);
  web-bot не получает секреты из `.env` (SMTP/IMAP/HF/LLM-ключи — только
  api/worker, web-bot'у передан явный список рантайм-переменных в compose).
  В web-bot смонтированы только `jobs/`, профили Zoom и скриншоты; БД,
  секреты, биометрия и архив перекрыты пустыми read-only путями.
- `INTERNAL_API_TOKEN` (опционально) отделяет внутренние ручки web-bot
  (`join-info/events/status/finished/confirm-end`, `/api/alert`,
  `/api/internal/ui-ai/decide|observe`) от операторского `API_TOKEN`.
- За TLS reverse-proxy задайте `TRUST_PROXY_HEADERS=1`: только тогда api
  доверяет `X-Forwarded-Proto`, выставляет HSTS на HTTPS и помечает `Secure`
  cookie сессии/CSRF. Без прокси оставляйте `0` (default) — заголовок
  игнорируется, HSTS на http не включается.

## Документация

- `docs/api.md` — REST API
- `docs/DEV-NOTES.md` — заметки по разработке и эксплуатации (локально зеркалируется в `AGENTS.md`)

## Лицензия

MIT — см. [LICENSE](LICENSE).
