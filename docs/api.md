# Mnema — описание API

REST API сервиса `api` (FastAPI). Маршруты разнесены по доменным роутерам
(`mnema/api/{jobs,web_ui,voices,reviews,settings_api,uploads,confirm_end,vnc,protocols,planer,mail,health,auth,users,ui_ai}.py`);
сборка app (lifespan, middlewares периметра/CSRF, OpenAPI, статика) — `mnema/api/main.py`.

Запуск: `python -m mnema.api.main` (uvicorn, `0.0.0.0:8000`).

Интерактивная документация (из коробки FastAPI):
- Swagger UI — `GET /docs`
- ReDoc — `GET /redoc`

Общие соглашения:
- REST-эндпоинты — под префиксом `/api`; служебные `/health`, `/auth/*`,
  `/confirm-end/*` живут вне него (последние два отдают HTML).
- Даты в JSON — ISO 8601: значения со смещением (`…Z`, `+03:00`) берутся как есть;
  наивные (без смещения) интерпретируются как локальное время оператора (МСК) и
  конвертируются в UTC — так же, как `datetime-local` в WEB-формах
  (`POST /api/jobs`, планёрки `POST/PATCH /api/planer/meetings`).
- Раздача файлов (аудио/видео/образцы) поддерживает HTTP `Range` (206 Partial
  Content) по RFC 7233: одиночный диапазон, суффиксный `bytes=-N` (последние
  N байт); unsatisfiable диапазон (`start >= size`) → `416` с
  `Content-Range: bytes */<size>`; невалидный или мультидиапазонный заголовок
  игнорируется — файл отдаётся целиком (`200`).
- Ошибки: `404` — объект не найден, `409` — недопустимое состояние/переход,
  `400`/`422` — некорректные данные, `413` — превышен лимит размера,
  `411` — размер тела запроса неизвестен заранее.
- Обычные `POST/PUT/PATCH` ограничены `MAX_REQUEST_MB` (80 МБ по умолчанию)
  по `Content-Length`; запросы с chunked-передачей или HTTP/1.0 без
  `Content-Length` отклоняются с `411` (иначе неограниченное тело буферизуется
  в RAM до валидации — аудит 12.2026). Изъятие — только чанк архива
  `POST /api/uploads/{uid}/chunk` (собственный потоковый лимит; аудиту
  12.2026: init/finalize/cancel остаются под общей гардой).
- CSRF (12.2026): значим только для запросов с живой пользовательской
  сессией `mnema_session` (браузер UI) — требуется same-origin
  (`Origin`/`Referer`) или заголовок `X-CSRF-Token` против cookie `mnema_csrf`
  (double-submit). Проверка идёт **до** выполнения handler: при `403` действие
  уже не выполняется. Страницы с формами (`/settings`, `/users`,
  `/auth/profile`) выставляют cookie `mnema_csrf` уже на GET — hidden-поле
  и cookie совпадают с первого POST. CSRF не требуется запросам с **валидным**
  машинным ключом (`X-API-Key`/`Bearer`, совпавшим с `API_TOKEN` или
  `INTERNAL_API_TOKEN`) и запросам без сессии (curl, web-bot, открытый
  режим): наличие заголовка с НЕВЕРНЫМ ключом exemption не даёт (аудит
  12.2026: наличие заголовка с мусорным ключом давало кросс-сайтовой странице обход).
  Страницы UI отдаются с `Referrer-Policy: same-origin` (не `no-referrer`):
  при `no-referrer` Chromium шлёт `Origin: null` на обычный form POST, и
  формы из браузера получали бы `403 CSRF: чужой origin`. На внешние сайты
  referrer при этом не передаётся; страницы `/auth/*` тоже `same-origin`.
- Security-заголовки на всех ответах: `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` (CSP не ставится —
  в UI много inline-JS). На HTTPS (или при `TRUST_PROXY_HEADERS=1` и
  `X-Forwarded-Proto: https`) добавляется
  `Strict-Transport-Security: max-age=15552000; includeSubDomains`, а cookie
  `mnema_session`/`mnema_csrf` получают `Secure`. На http HSTS не выставляется,
  чтобы не сломать локальную разработку.
- Периметр включён ровно когда задан хоть один машинный ключ (`API_TOKEN`
  или `INTERNAL_API_TOKEN`) — чисто по env, без обращения к БД на горячем
  пути; все маршруты (кроме изъятий) требуют ключ/вход; см.
  «Авторизация и роли». В Swagger UI (`/docs`) ключ вводится через
  Authorize (ApiKeyAuth / Bearer / cookie).

## Авторизация и роли (аудит-раунд 12.2026)

Раньше «авторизация» = один общий секрет `API_TOKEN`, который клался в cookie
браузера целиком. Теперь люди входят **логином и паролем**, а `API_TOKEN`
остался машинным ключом. Периметр включён ровно когда задан хоть один
машинный ключ (`API_TOKEN` или `INTERNAL_API_TOKEN`) — чисто по env, без
обращений к БД на горячем пути. Оба пусты — открытый режим (доверенная
сеть): всё открыто под актором `operator`, а учётки людей в этом режиме
создать нельзя (`/users/create` отвечает `409`): «пользователи без машинного
ключа» — наполовину поддерживаемый режим, при котором открытыми остались бы
внутренние ручки web-bot (включая пароли Zoom), а deploy-guard ослеп.
Режим подходит только локальной разработки/доверенной сети: api при старте в
открытом режиме пишет явное предупреждение в лог (аудит 12.2026) — на
снаружу видимом хосте задайте `API_TOKEN` в `.env`.

Способы аутентификации (обработчик middleware — `api_token_middleware` в
`mnema/api/main.py`, личность — `request.state.actor/user_id/role`):

| Кто | Как | Права |
|---|---|---|
| Машина (web-bot, curl, deploy-guard) | `X-API-Key: <API_TOKEN>` или `Authorization: Bearer <API_TOKEN>` | полный доступ (actor `token`) |
| Машина, внутренние ручки | `X-API-Key: <INTERNAL_API_TOKEN>` | только внутренние пути (actor `internal`) |
| Человек | cookie `mnema_session=<случайный токен сессии>` после `POST /auth/login` | по роли: `admin` / `operator` |

- Токен сессии — 48 случайных байт; в БД хранится только его sha256
  (`user_sessions.token_hash`), поэтому дамп БД не выдаёт чужие сессии. Срок —
  `USER_SESSION_TTL_DAYS` (default 30, абсолютный, без продления; значения
  `< 1` клампятся к 1 дню), отзыв — logout/блокировка/смена пароля. Пароли —
  scrypt (`scrypt$N$r$p$salt$hash`, n=32768), длина от `USER_PASSWORD_MIN_LEN`
  (default 12) до 128 символов; слишком длинный пароль отклоняется до
  вычисления scrypt.
- Без личности: `/api/*` и не-GET → `401`; GET HTML-навигация → `302` на
  `/auth/login`.
- Роль `operator` не получает: `/settings*`, `/api/settings*`, `/users*`,
  `/presets*` (управление пресетами), `/api/planer/*`, `/api/mail/test`,
  `/api/mail/poll`, `/api/mail/status` (конфигурация почтовой интеграции —
  host/mailbox/senders), `/api/vnc/setup/*`, `/api/vnc/sessions` (топология
  VNC-стека, incl. public_port) → `403` на границе. Встречи, уточнения,
  протоколы, загрузки и реестр голосов — доступны.
- Внутренние ручки web-bot (`/api/jobs/{id}/join-info|events|status|finished|
  confirm-end`, `/api/alert`, `/api/internal/ui-ai/*`) пользовательской
  сессией НЕ открываются: при заданном `INTERNAL_API_TOKEN` — только он; при
  незаданном — `API_TOKEN` (полупрозрачный режим «внешний токен не задан»
  означает, что машиной служит он). В открытом режиме (ключей нет) весь
  сервис открыт одинаково.
- `actor`/`created_by`/`answered_by` больше не фиктивные: имя вошедшего
  пользователя, либо `token` (машина), либо `operator` (открытый режим).
  Поле `answered_by` в теле `POST /api/reviews/{rid}` игнорируется — берётся
  из личности запроса.

### `GET /auth/login`, `POST /auth/login`

`GET` отдаёт форму входа (логин+пароль; в query string значения не
принимаются). `POST` с полями `username`/`password`: проверка пароля,
регистрация сессии, `Set-Cookie: mnema_session` (httponly, SameSite=Lax,
`Secure` на https) и `302` на `/`; ошибка — `401` с формой. В открытом
режиме (машинных ключей нет) — редирект на `/` без действий. Только
same-origin: без совпадающего Origin/Referer — `403` (login-CSRF).
Неудачные попытки ограничены по IP и по имени аккаунта: для IP порог
`AUTH_LOGIN_MAX_ATTEMPTS` (default `10`), для имени аккаунта — в 10 раз
больше (защита от lockout-DoS одним IP), окно `AUTH_LOGIN_WINDOW_S` (default
`300` секунд); превышение — `429` с `Retry-After`. Имя в лимитере
нормализуется (`strip().lower()`), как и при входе. Успешный вход сбрасывает
счётчики. Ответы входа — `Cache-Control: no-store`,
`Referrer-Policy: same-origin`.

### `POST /auth/logout`

Отзывает текущую сессию и снимает cookie; только same-origin (`403` иначе),
редирект на `/auth/login`.

### `GET /auth/profile`, `POST /auth/password`

Страница и форма смены собственного пароля (поля `current`/`new`/`csrf`,
double-submit). Текущий пароль обязателен; новый проходит политику длины.
Смена отзывает ВСЕ сессии пользователя и подменяет cookie новой —
редирект на `/auth/profile?ok=1`.

### Bootstrap-админ

`ADMIN_BOOTSTRAP_USER` + `ADMIN_BOOTSTRAP_PASSWORD` (оба обязательны для
действия): при старте api, если периметр включён (задан машинный ключ) и
таблица `users` пуста, создаётся админ. Пароль берётся из env дословно
(ведущие/хвостовые пробелы значимы, не обрезаются). Ошибка конфигурации
(короткий пароль) валит старт заметно. Если пользователи уже есть — bootstrap
пропускается (лог); если ключей нет — пропускается с warning (см. выше).

## Пользователи (`/users`)

Управление учётками — только для роли `admin` (гейт на границе). В открытом
режиме (машинные ключи не заданы) `POST /users/create` возвращает `409` —
учётки заводятся только под включённым периметром. Серверные формы с
hidden-полем `csrf`; операторская часть UI (создание встреч и т. п.) живёт на
своих страницах.

| Маршрут | Тело формы | Поведение |
|---|---|---|
| `GET /users` | — | страница: список, форма создания, действия |
| `POST /users/create` | `username`, `role` (`admin`/`operator`), `password`, `csrf` | `303`; `422` с текстом ошибки при неверном имени/коротком пароле/дубле |
| `POST /users/{id}/role` | `role`, `csrf` | смена роли; собственную роль менять нельзя (`409`) |
| `POST /users/{id}/active` | `active` (`0`/`1`), `csrf` | блокировка/разблокировка; себя — нельзя (`409`); блокировка гасит живые сессии |
| `POST /users/{id}/password` | `password`, `csrf` | сброс пароля админом: все сессии цели отзываются одной транзакцией; чужой сброс → редирект на `/users` (сессия админа жива), свой → `/auth/login` с очисткой cookie |

Имя пользователя: `[a-z0-9][a-z0-9._-]{1,31}` (строчные латиница/цифры,
`.` `-` `_`); пароли — см. политику выше.

## Статусы встречи (Job)

Допустимые переходы (`ALLOWED_TRANSITIONS`, `mnema/core/pipeline.py`):

| Текущий статус | Допустимые следующие |
|---|---|
| `scheduled` | `launching`, `processing` (salvage `/finished`), `uploading`, `cancelled`, `failed` |
| `launching` | `recording`, `processing` (fallback `/finished`), `scheduled`, `cancelled`, `failed` |
| `recording` | `processing`, `cancelled`, `failed` |
| `uploading` | `processing`, `cancelled`, `failed` |
| `processing` | `awaiting_llm`, `awaiting_review`, `done`, `failed`, `cancelled` |
| `awaiting_llm` | `processing`, `done`, `failed` |
| `awaiting_review` | `done`, `processing`, `failed` |
| `done` | `processing` (rerun LLM) |
| `failed` | `processing`, `uploading`, `scheduled` (авто-перезапуск `room_busy` после `/finished`) |
| `cancelled` | — (терминальный) |

Недопустимый переход возвращает `409`.

---

## Jobs (встречи)

### `GET /api/jobs`

Список встреч (по `start_at DESC`, по умолчанию до 200).

| Параметр (query) | Тип | Описание |
|---|---|---|
| `status` | string, opt | фильтр по статусу |
| `limit` | int, opt | размер страницы, 1..1000 (по умолчанию 200) |
| `offset` | int, opt | смещение (по умолчанию 0) |

Ответ: `[{id, zoom_meeting_id, topic, start_at, status, fail_reason, started_ts, ended_ts}]`

### `GET /api/jobs/active`

Все активные встречи (`launching`, `recording`, `uploading`, `processing`)
без лимита 200 — используется deploy-guard'ом и мониторингом.

### `POST /api/jobs`

Создать встречу.

Тело (JSON):

```json
{
  "meeting_link": "https://us06web.zoom.us/j/123456789?pwd=...",
  "meeting_id": "123456789",
  "pwd": "secret",
  "topic": "Планёрка",
  "start_at": "2026-10-06T10:00:00Z",
  "duration_max_min": 60
}
```

Все поля опциональны (минимум — `meeting_link` или `meeting_id`).
`start_at = null` — немедленный запуск (внешние встречи).
`duration_max_min` — явный жёсткий лимит длительности записи от `start_at`
(`null`/`0` — без лимита); web-bot получает его через `join-info` и
останавливает запись не позже этого срока (более ранний `end_at` приоритетнее).
Встречи из `.ics`/почты/планёра получают плановый `end_at`, только если
источник передал время окончания (`DTEND`/end time); если его нет, `end_at`
остаётся `null`. Жёсткий лимит такие встречи не ставят: запись может
продолжиться при звуке, а автовыход по тишине активируется после планового
`end_at` (непрерывная тишина `SILENCE_END_TIMEOUT_MIN`).

Ответ: `{"id": 1, "status": "scheduled"}`

Ошибки: `400` — нет ни `meeting_link`, ни `meeting_id`; ссылка не разобрана
как Zoom (`detail` — причина).

Строковые поля обрезаются до длины колонки БД (P2-1): `topic` — 512 символов,
`note` — 255. Обрезка логируется; на SQLite и PostgreSQL запись не падает.

### `GET /api/jobs/{jid}`

Карточка встречи: поля job + `events[]` (`{ts, event, detail}`) + `audio[]`
(`{kind, duration_s, bytes}`).

При создании из письма/`.ics` дополнительно: `attendees` — список участников
приглашения `[{"name": "Иванов И.И.", "email": "ivanov@example.ru",
"partstat": "ACCEPTED"}, ...]` (имя `CN`, почта из `mailto:` и статус ответа
`PARTSTAT`, `NEEDS-ACTION` при отсутствии, из ICS-свойств с `CUTYPE=INDIVIDUAL`;
комнаты-ресурсы не попадают). `null` — у встреч, созданных вручную или порталом
(без календарного источника), и у писем без свойств `ATTENDEE`.
Поле — задел для будущей рассылки протоколов на адреса участников.

При разделении записи на несколько встреч дополнительно:
`parent_job_id` (`null` у исходной записи), `child_job_ids` (список id частей),
`split` — `split_json` встречи:

```json
{
  "boundaries": [{"t": 2730.0, "confidence": 0.86,
                  "topic_before": "Планёрка", "topic_after": "Разбор инцидента",
                  "planned_job_id": 42}],
  "mode": "schedule", "model": null, "skipped": null,
  "ts": "2026-10-08T10:00:00Z"
}
```

`mode` — `schedule` (границы и темы из запланированных встреч той же комнаты)
или `llm` (детекция по стенограмме). Для плановых границ `planned_job_id` —
id уже созданной встречи, которая переиспользована как часть (`source=split`),
а не создана заново; `topic_after` — её название из расписания. Встреча с
`room_busy_retry` остаётся плановым кандидатом и во время повторного запуска
(`launching`/`recording`/`processing`), и после его неудачи.

При пропуске этапа `"boundaries"` нет, `"skipped"` — причина
(`disabled`, `too_short`, `too_few_segments`, `llm_not_configured`,
`no_boundaries_found`, …). У потомка `split` = `{"parent": <id>, "boundary_t":
<сек>}`; у переиспользованного планового потомка дополнительно
`"planned_job_id"` и `"mode": "schedule"`.

При сбое применения границ (потомки уже созданы, но цикл разделения
прерван) в `split_json` родителя пишется `"partial": true`, `"children": [id]`
и `"error"` — rerun не создаст дубликатов хвостов; этап `split` показывается
как `failed`.

События этапа: `split_start`, `split_done` (границы и id детей в detail),
`split_skipped` (причина), `split_audio_error` (ошибка ffmpeg — разделение
в БД при этом остаётся в силе), `split_error` (сбой применения границ,
частичное разделение).

Если во время записи следующая плановая встреча той же комнаты
(`created_by` — `mail`/`planer`/`ics`) гасится `room_busy`, в журнал идущей
записи добавляется событие `schedule_overlap` (`detail`: плановое время,
id/тема следующей встречи и «запись продолжена»; без дублей по паре
записывающая встреча/следующая встреча).

Событие `llm_error` — LLM не вернул протокол; причина в `detail`, после него
job переходит в `awaiting_llm` (этап LLM показывается как `failed`).

### `DELETE /api/jobs/{jid}`

Не удаление, а **отмена** встречи (метод `DELETE` выбран как «снять запись»):
`{"id", "status"}`. Для `launching`/`recording` дополнительно ставится stop
web-bot, для `uploading` незавершённые загрузки переводятся в `failed` и их
временные файлы удаляются. Полное удаление данных — только в web-UI
(`POST /jobs/{jid}/delete`, см. раздел WEB UI); в `processing`/`uploading`
оно запрещено (`409`), чтобы не гоняться с воркером за рабочий каталог.

Отмена запущенной встречи (`launching`/`recording`) включает stop-grace:
запуск другой встречи той же комнаты, чей `run_at` уже наступил, откладывается
до `STOP_GRACE_S` (180 с) после отмены — web-bot мог ещё не выйти из комнаты.
Отмена `scheduled`-встречи grace не создаёт; будущие `run_at` не сдвигаются,
исходное время сохраняется во всех retry.

### `GET /api/jobs/{jid}/join-info`

Служебный эндпоинт для web-bot: возвращает `{meeting_id, pwd, join_link,
start_at, end_at, duration_max_min, next_room_start_at}`; пароль берётся из
secrets store. Если у встречи нет своего пароля,
эндпоинт подбирает сохранённый пресет по самой встрече — совпадение ссылки или
`meeting_id`, а для PMN-ссылок `/my/<name>` числовой id получается через
редирект Zoom `/my/<name> → /j/<id>` (с кэшем) — и возвращает ссылку пресета
вместе с её паролем. Сам job при этом не изменяется. При заданном `API_TOKEN`
требует ключ (`X-API-Key`, web-bot его передаёт); без ключа — `401`.

`next_room_start_at` — плановое `start_at` ближайшей ожидаемой встречи того же
`zoom_meeting_id` (статус `scheduled` или `failed` с `room_busy`/`launch_missed`,
не раньше `now - ROOM_HOLD_GRACE_MIN` и позже текущего `start_at`), либо `null`.
web-bot использует это поле перед автовыходом по тишине: если следующая встреча
начинается в пределах `ROOM_HOLD_LOOKAHEAD_MIN`, он остаётся в комнате до
`start_at + ROOM_HOLD_GRACE_MIN`, чтобы записать её в ту же сессию и отдать
split'у; `ROOM_HOLD_GRACE_MIN=0` выключает удержание.

`duration_max_min` — явный жёсткий лимит длительности записи: web-bot
останавливается не позже `start_at + duration_max_min` минут (если задан
`end_at` и он раньше — по `end_at`). `null`/`0` — без лимита. `end_at` сам по
себе мягкий: при звуке запись продолжается (совещание может переработать
план), а проверка тишины для автовыхода активируется после планового `end_at`
(непрерывная тишина `SILENCE_END_TIMEOUT_MIN` → Leave); действует
глобальный потолок `BOT_MAX_DURATION_MIN`.

### `POST /api/jobs/{jid}/events`

Событие от web-bot в event-log.

Тело: `{"event": "string", "detail": "string|null"}` → `{"ok": true}`

`event` обязателен: пустая или пробельная строка → `400`, значение обрезается
до 64 символов (длина колонки `session_events.event`). `detail` обрезается до
1000 символов (тот же лимит, что у событий конвейера), чтобы клиент не раздувал
журнал и ответы карточки встречи.

### `POST /api/jobs/{jid}/status`

Смена статуса (web-bot). Тело:

```json
{
  "status": "recording",
  "fail_reason": "null",
  "error": "null",
  "attempts": 1,
  "screenshot_path": "null"
}
```

Переход валидируется по таблице выше; нарушение → `409`. Идемпотентен по
статусу: пост уже текущего статуса (retry web-bot после сетевого таймаута)
возвращает `{"ok": true, "status": "...", "already": true}` без перехода.
Гонка параллельного писателя (status изменился между проверкой и коммитом —
условный `UPDATE ... WHERE status = :cur`) → `409`, тихого перезаписывания
нет.
Ответ: `{"ok": true, "status": "..."}`

При переходе в `failed` с `fail_reason != "room_busy"` (бот дошёл до входа,
но не попал в сессию — комнату он не занимает) API так же, как `/finished`,
возвращает в расписание ближайшую погашенную `room_busy` встречу той же
комнаты в узком окне `now - ROOM_HOLD_GRACE_MIN .. now +
ROOM_HOLD_LOOKAHEAD_MIN` (событие `room_busy_retry`); ошибки релонча статус
не меняют. Релонч выполняется только из `failed` и пропускает слоты старше
`LAUNCH_MAX_LATE_MIN` (они остаются `failed(room_busy)` для split'а, без
лишнего перехода в `launch_missed`).

Причины сбоя (`fail_reason`) локализованы: письмо и панель показывают
русский текст (`reason_ru`) и рекомендацию (`action_ru`), сырой код —
в скобках для диагностики. Тема, заголовок и вводный абзац письма
выбираются по категории кода, а не единым «не удалось подключиться»:
сбои входа (`zoom_requires_rtms`, `auth_session_missing`,
`waiting_room_stuck`, `not_started`, `wrong_password`, `launch_failed`,
`launch_timeout`, `launch_missed`, `timeout`, `room_busy` и т.п.) —
«Не удалось подключиться»; потеря записи (`recording_lost`, `page_crash`,
`no_output`, `salvage_error`) — «Запись потеряна»; сбои
обработки уже записанной встречи (`asr_error`, `speaker_error`,
`split_error`, `llm_invalid_json`, `stalled_processing`, `processing_error`)
— «Ошибка обработки записанного совещания»; ошибка архивной загрузки
(`upload_failed`) — «Ошибка загрузки архивной записи»; полная тишина
(`silent_meeting`) — «В совещании никто не говорил».

Worker больше не угадывает причину по подстрокам текста исключения: каждая
известная точка подъёма несёт код явно (`TaskFailure`; `processing_error` —
лишь код ветки-фолбэка). Тишина в совещании: VAD даёт 0 сегментов на
непустом аудио → `failed(silent_meeting)`; непустая запись есть, а ASR не
выдал ни одной реплики → `failed(asr_error)`. Отсутствие аудио на prep:
`failed(upload_failed)` для `source=upload`, `failed(recording_lost)` для
zoom-записи.

### `POST /api/jobs/{jid}/finished`

Сообщение web-bot о завершении записи. Тело:

```json
{
  "webm_path": "/data/.../rec.webm",
  "wav_path": "/data/.../audio.wav",
  "mp3_path": "/data/.../audio.mp3",
  "duration_s": 1234.5,
  "sizes": {"wav": 123, "mp3": 456},
  "end_reason": "meeting_ended"
}
```

Регистрирует `audio_files` (dedup по kind), переводит job в `processing` и
ставит в очередь ASR-оркестрацию. `end_reason` необязателен (web-bot передаёт
`meeting_ended`, `silent_leave`, `manual_leave`, ... для диагностики).
После освобождения комнаты API возвращает в расписание ближайшую к текущему
моменту встречу того же `zoom_meeting_id` со статусом `failed(room_busy)`:
сначала ещё не начавшуюся (`start_at >= now`), иначе последнюю просроченную,
в окне `start_at записи .. now + ROOM_HOLD_LOOKAHEAD_MIN`, переводит её
`failed -> scheduled` (событие `room_busy_retry`) и сразу ставит запуск — так
следующий созвон запускается по расписанию даже после `End meeting for all`,
а слот, перекрытый затянувшейся записью, не теряется (окно `now - grace`
не отсекает такие просроченные слоты). Слот старше `LAUNCH_MAX_LATE_MIN`
(по умолчанию 60 мин) не перезапускается: он остаётся `failed(room_busy)`
для `split` родителя, чтобы не получить ложный `launch_missed` и лишнее
письмо. Переход в `scheduled` разрешён только из `failed` (`expected_from`),
поэтому гонка с параллельным запуском не откатывает `launching`.
Идемпотентен: повторный пост (retry по сети,
salvage ubitogo web-bot) не даёт 409 — файлы перезаписываются по метаданным,
ответ `{"ok": true, "already": true}` без повторного transition. Если job уже
`processing`, повтор ставит `run_orchestrate` только когда задачи этого job нет
ни в очереди, ни в работе (`StartedJobRegistry`) — дубль не создаётся.
Параллельная смена статуса другим писателем (cancel/retry) тоже не даёт 500 —
`transition` бросает `TransitionRace` и ответ тот же `already: true`.
Из статуса `failed` (salvage упавшей задачи — данные на диске) возвращает
задачу в `processing` с событием `recording_recovered`; из `launching`
переход в `processing` разрешён как fallback, если web-bot не успел
подтвердить `recording`. Для `done`/`awaiting_*` повторный
`finished` — no-op без записи `audio_files`. Для `cancelled` (встречу
отменили во время записи) ответ тоже `already: true`, но файлы на диске
регистрируются в `audio_files` (идемпотентно по `UNIQUE (job_id, kind)`),
чтобы запись не оставалась сиротой до retention.
Ответ: `{"ok": true}`

### `POST /api/jobs/{jid}/leave`

Ручное завершение встречи оператором (web-bot выходит из созвона).
Допустимо только для статусов `launching` / `recording` (иначе `409`).
Если web-bot ещё не взял задачу в работу (очередь/backpressure), stop
запоминается и применяется при старте задачи до подтверждения `launching` —
команда не теряется.

Ответ: `{"ok": true, "status": "...", "stop_queued": true}`

### `POST /api/jobs/{jid}/confirm-end`

Безопасный ручной выход: web-bot обращается к API после планового времени
окончания встречи (`end_at`), когда уровень звука измерить не удалось
(детектор слеп) — вместо автовыхода система спрашивает оператора. Допустимо только для статуса
`recording` (иначе `409`). Повторный запрос при уже висящем `pending`
дедуплицируется (`already_pending: true`).

Тело (оба поля необязательные): `{"reason": "...", "screenshot_path": "..."}` —
путь принимается только внутри `DATA_DIR/failure_screenshots`.

Ставит `confirm_end_requests` (`pending`, одноразовый токен), событие
`confirm_end_requested` и отправляет письмо с двумя ссылками
(`Завершить запись` → `GET /confirm-end/<token>`, `Посмотреть экран` → noVNC)
и inline-скриншотом. Запись продолжается, пока оператор не ответит.
Срок жизни ссылки — `CONFIRM_END_TTL_HOURS` (по умолчанию 48 ч), после чего
запрос переводится в `expired` (maintenance или при открытии ссылки).

Ответ: `{"ok": true, "request_id": 5}` или
`{"ok": true, "request_id": 5, "already_pending": true}`

### `GET /confirm-end/{token}`

Страница подтверждения из письма. GET **не меняет состояние** (защита от
prefetch почтовых сканеров): показывает кнопку «Завершить запись», которая
отправляет `POST` на тот же URL. Неизвестный токен → `404`; просроченный
(`CONFIRM_END_TTL_HOURS`) переводится в `expired`.

### `POST /confirm-end/{token}`

Подтверждение завершения: отмечает запрос `confirmed`, пишет событие
`confirm_end_confirmed` и ставит web-botу stop (`manual_leave`), запись уходит
в обработку. HTML-ответ. Одноразово: повторный вызов возвращает «уже
обработано» и повторный stop не делает. Неизвестный токен → `404`.
Частные случаи (страница с предупреждением ⚠): redis недоступен — запрос
подтверждён, но команда остановки не поставилась (нужно завершить кнопкой в
интерфейсе); запись уже не `recording` — завершать нечего.

---

## Планёрки: интеграция с порталом (`/api/planer/meetings`)

Автоматическая постановка записей для совещаний из
`portal.example.ru/meetings`. Портал при создании/изменении/удалении совещания,
запланированного в одной из Zoom-комнат, дергает эти эндпоинты (реализация:
`mnema/core/planer_sync.py`). Ссылка и пароль комнаты берутся из пресетов
(`PresetLink`).

Сопоставление «комната портала → пресет ссылки» задаётся **внешним JSON-файлом**
`config/planer_rooms.json` (в git — обезличенный пример), путь переопределяется
env `PLANER_ROOMS_FILE`:

```json
{
  "Room Gold": "Gold", "Room Silver": "Silver", "Room Vip": "VIP",
  "Zoom Gold": "Gold", "Zoom Silver": "Silver", "Zoom Vip": "VIP"
}
```

`Room ...` — ручные планёрки, `Zoom ...` — название комнаты в ICS `LOCATION`
от `portal.example.ru`.

Ключ — название комнаты как его присылает портал, значение — заголовок пресета
ссылки Zoom. Правка файла подхватывается без рестарта api (кэш по mtime/size).
Если файла нет или он битый (не JSON / не объект / пустой / пустое значение) —
в лог `warning` и используется встроенная дефолтная карта (три комнаты выше).
На сервере реальную карту комнат держат вне репозитория (untracked), задав
`PLANER_ROOMS_FILE=/data/config/planer_rooms.json` — тогда `git reset --hard`
при деплое её не затронет, а в git останется только обезличенный пример.

Совпадение названия комнаты нечувствительно к регистру и повторным пробелам
(в файле и в запросе). Встречи, созданные интеграцией, помечаются
`created_by=planer` — поиск при изменении/удалении идёт только среди них, встречи
оператора не затрагиваются. Наивные datetime в запросе трактуются как локальное
время (МСК), как в web-формах. Все эндпоинты под периметром `API_TOKEN` (портал
передаёт `X-API-Key`).

### `POST /api/planer/meetings`

Создать встречу в комнате.

Тело (JSON):

```json
{
  "room": "Room Gold",
  "title": "Планёрка отдела",
  "start_at": "2026-11-20T10:00:00",
  "end_at": "2026-11-20T11:00:00"
}
```

`end_at` опционален. Ответ:
`{"id", "topic", "status", "start_at", "end_at", "deduplicated": false}`.

Идемпотентен по retry портала: повтор с тем же `title`+`start_at`, пока
встреча живая (`scheduled`/`launching`/`recording`), возвращает уже созданную
встречу с `"deduplicated": true`, дубликата нет.

Ошибки: `400` — неизвестная комната; `409` — комната не настроена (нет пресета
ссылок с заголовком `Gold`/`Silver`/`VIP` — данные на сервере, см. `docs/DEV-NOTES.md`);
`422` — пустое название, `end_at <= start_at`.

### `PATCH /api/planer/meetings`

Изменить ещё не начатую встречу. Встреча находится по `job_id` (если передан)
либо по текущему `title` (+`date` — сузить по дате МСК). При переименовании
передаётся и старый `title` (для поиска), и `new_title`.

Тело (JSON):

```json
{
  "title": "Планёрка отдела",
  "start_at": "2026-11-20T12:00:00",
  "end_at": "2026-11-20T13:00:00",
  "new_title": "Планёрка (перенесена)",
  "date": "2026-11-20",
  "job_id": null
}
```

`end_at: null` / не передан — не менять; `date`/`job_id` — опциональны.
Ответ — карточка `{id, topic, status, start_at, end_at}`.

Ошибки: `404` — встреча не найдена; `409` — по названию найдено несколько
(уточнить `date` или `job_id`); `422` — встреча уже запускалась (менять можно
только `scheduled`), некорректные времена.

### `DELETE /api/planer/meetings`

Отменить встречу (по тем же критериям поиска, query-параметры):
`?title=…&date=YYYY-MM-DD&job_id=…`.

Ответ `{id, topic, status, start_at, end_at, already_cancelled}`. Для
запущенной записи (`launching`/`recording`/`uploading`) — отмена с остановкой
web-bot и отменой незавершённых загрузок (как cancel). Идемпотентен: уже
`cancelled` → `already_cancelled: true`.

Ошибки: `404` — не найдена; `409` — несколько встреч по названию или статус,
в котором отмена невозможна (любой вне `scheduled`/`launching`/`recording`/
`uploading`: `processing`, `awaiting_*`, `done`, `failed`).

---

## Почта: расписание из IMAP (`/api/mail/*`)

Опциональная интеграция: api периодически опрашивает почтовый ящик,
находит ICS-приглашения (`text/calendar`, `.ics`-вложения) и создаёт встречи
в Mnema. Повторные письма обрабатываются по UID события: `REQUEST` обновляет
ещё не начатую встречу, а если встреча уже в статусе `launching`/`recording`
и время/тема/ссылка изменились — останавливает текущую запись и создаёт новую
встречу на новое время с тем же UID. Если старая встреча уже завершена
(`done`/`failed`/`cancelled`/`awaiting_llm`/`awaiting_review`), `REQUEST`
освобождает её UID и создаёт новую встречу на будущее время либо привязывает
к совпавшей ручной `scheduled`-встрече (`created_by` — не `mail`/`planer`/`ics`/`split`), не делая дубль;
активные `processing`/`uploading` не трогаются. `METHOD:CANCEL` отменяет её.
Реализация — `mnema/core/mail_sync.py`; настройки задаются в `GET/POST /settings` или
через `.env` (ключи реестра `MAIL_*`), пароль в API/логи не попадает.

Сервер по умолчанию берётся из `SMTP_HOST` («тот же, что для рассылки»);
отдельная учётка задаётся `MAIL_IMAP_USER` / `MAIL_IMAP_PASSWORD`.
Поддерживаются `security=ssl` (993), `starttls` (143) и `none`; при
`security=none` с заданными кредами опрос fail-closed запрещён, пока явно
не задан `MAIL_IMAP_ALLOW_PLAINTEXT=1` (симметрично `SMTP_ALLOW_PLAINTEXT`).

| Ключ | По умолчанию | Назначение |
|---|---|---|
| `MAIL_SCAN` | `0` | `1` — включить опрос ящика |
| `MAIL_IMAP_HOST` | пусто → `SMTP_HOST` | IMAP-сервер |
| `MAIL_IMAP_PORT` | `993` для ssl, иначе `143` | порт |
| `MAIL_IMAP_SECURITY` | `ssl` | `ssl` \| `starttls` \| `none` |
| `MAIL_IMAP_ALLOW_PLAINTEXT` | `0` | `1` — разрешить логин открытым текстом при `MAIL_IMAP_SECURITY=none` с кредами (иначе опрос отклоняется) |
| `MAIL_IMAP_USER` / `MAIL_IMAP_PASSWORD` | пусто | учётка (пароль — secret) |
| `MAIL_IMAP_MAILBOX` | `INBOX` | папка опроса |
| `MAIL_IMAP_SENDERS` | пусто | allowlist: адреса целиком или домены `@example.ru` через запятую; пусто — никому не доверять |
| `MAIL_TOPIC_MATCHES` | пусто | regexp по теме (SUMMARY, при пустом — тема письма): пусто — не фильтровать, непусто — создавать только совпавшее (гейт только импорта: обновления уже импортированной встречи не глушит) |
| `MAIL_TOPIC_NOT_MATCHES` | пусто | regexp по теме: совпало — встречу НЕ создаём (поверх MATCHES) |
| `MAIL_ROOM_MATCHES` | пусто | regexp по комнате (ICS LOCATION): пусто — не фильтровать, непусто — создавать только совпавшее |
| `MAIL_ROOM_NOT_MATCHES` | пусто | regexp по комнате: совпало — встречу НЕ создаём (поверх MATCHES) |
| `MAIL_POLL_MIN` | `5` | интервал опроса; тик планировщика — 1 мин |
| `MAIL_INITIAL_DAYS` | `7` | глубина первого скана (пока нет `last_uid`) |
| `MAIL_MAX_PER_POLL` | `50` | писем за один опрос; остальные — следующим тиком |
| `MAIL_MARK_SEEN` | `0` | ставить `\Seen` обработанным письмам |
| `MAIL_PAST_GRACE_MIN` | `30` | не импортировать встречи, начавшиеся раньше |

Как выбирается Zoom-ссылка (по приоритету):

1. ICS-свойство `URL` — так присылает `portal.example.ru`;
2. `DESCRIPTION` / `LOCATION` / `SUMMARY` (внешние календари);
3. ссылка из тела письма (`text/plain` или `href` в HTML);
4. если ссылки нет, `LOCATION` сопоставляется с комнатой из
   `config/planer_rooms.json` (`PLANER_ROOMS_FILE`) — берётся ссылка/пароль
   пресета (как у портала планёрок). Иначе письмо пропускается;
5. если ссылка есть, но без пароля (так присылает `portal.example.ru`), пароль
   берётся из пресета этой комнаты: при совпадении номера — к ссылке из ICS,
   иначе используется подготовленная ссылка пресета целиком. Пароль из
   приглашения (`?pwd=`, `?passcode=`, `Passcode/Код доступа/Пароль: ...`)
   всегда приоритетнее пресета.

Дедупликация — `jobs.ics_uid`: событие без `UID` получает стабильный
`mailmsg:<sha1>` от `Message-ID`/темы/комнаты/времени. Встречи интеграции
помечаются `created_by=mail`; чужие встречи с тем же UID не изменяются.
Ограничение: тема входит в хэш синтетического UID, поэтому письмо с изменённой
темой для встречи без `UID` не найдёт старую встречу (создаётся новая).
Участники приглашения: свойства `ATTENDEE` с `CUTYPE=INDIVIDUAL`
превращаются в список `{name, email, partstat}` (параметры `CN`/`PARTSTAT` +
адрес из `mailto:`, дедуп по почте), сохраняются в `jobs.attendees_json` и
отдаются в `GET /api/jobs/{jid}` как `attendees` — задел для будущей рассылки
протоколов; комнаты-ресурсы (`CUTYPE=RESOURCE`) пропускаются. Смена только
списка участников обновляет встречу, пока она `scheduled`; для уже
запущенной/завершённой встречи изменением не считается (запись не прерывается).
Письмо без свойств `ATTENDEE` об участниках ничего не сообщает: сохранённый
список не затирается (перенос встречи переносит старый список). `PARTSTAT`
берётся из `REQUEST`; ответы участников (`METHOD:REPLY`) пока не обрабатываются.
Ручная `scheduled`-встреча (`created_by` не равен `mail`/`planer`/`ics`/`split` —
имя оператора или `operator`/`token`) без `ics_uid`, совпавшая с
письмом по теме/времени/ссылке, привязывается к UID и становится `created_by=mail`
(вместо создания дубля).
Состояние опроса (`UIDVALIDITY`, последний UID, итог) хранится в
`DATA_DIR/mail_state.json` и переживает рестарт api. Ограничение: повторяющиеся
события (`RRULE`) импортируются по первому `DTSTART`, серия не разворачивается.
Тяжёлые письма не скачиваются: размер проверяется по `RFC822.SIZE` до выборки
тела, письма больше 25 МБ пропускаются и учитываются в счётчике `errors`;
неизвестная MIME-кодировка читается как utf-8 (fallback).

### Фильтр по теме и комнате (MATCHES / NOT_MATCHES)

Помимо allowlist отправителей, встречи фильтруются двумя независимыми парами
регулярных выражений — по теме встречи (`SUMMARY`, при пустом — тема письма) и
по комнате (`ICS LOCATION`). Семантика как у макросов Zabbix: `*_MATCHES` пусто
— фильтр по этому полю не применяется; непусто — создаём только совпавшее.
`*_NOT_MATCHES` непусто и совпало — встречу НЕ создаём (работает поверх
MATCHES). Встреча импортируется, только если проходит и тему, и комнату.
Битый regexp считается несовпадением: при активном MATCHES встреча не
создаётся (fail-closed); при сохранении через UI/`PATCH /api/settings`
некорректный regexp отклоняется с `422`, а для значения из `.env` имена
некомпилируемых фильтров видны в `filter_errors` у `GET /api/mail/status` и
предупреждением на `/mail`. Фильтр применяется только к `REQUEST`/`PUBLISH` и
только к импорту — созданию новой встречи и привязке ручной: встреча, уже
принадлежащая почте и найденная по UID, остаётся управляемой письмом
(перенос/обновление проходят независимо от фильтров). `CANCEL` находит
встречу по UID и от фильтра не зависит — иначе ранее созданную встречу
нельзя было бы отменить письмом.

### `GET /api/mail/status` (только `admin`)

Текущие настройки (без пароля; `has_password` — признак), последний опрос
(`last_check_local`, `last_ok`, `last_error`), имена некомпилируемых
regexp-фильтров (`filter_errors`) и счётчики `last_result`
(`messages`, `events`, `imported`, `updated`, `cancelled`, `skipped`,
`errors`). Если `MAIL_SCAN=0` — `configured: false`. Фильтры темы/комнаты
возвращаются как `topic_matches`/`topic_not_matches`/`room_matches`/
`room_not_matches`.
Дополнительно — итог последней кнопки «Проверить подключение»
(`last_test_local`, `last_test_ok`, `last_test_detail`). Если успешная
проверка была позже неудачного опроса, `last_error` не отдаётся, а
`stale_error: true` — страница показывает «ошибка снята»; следующий опрос
всё равно выполнится и запишет свежий результат.

### `POST /api/mail/test` (только `admin`)

Проверка подключения без чтения писем: логин + выбор папки.
Ответ `{"ok": bool, "configured": bool, "detail": "..."}`; ошибка сети/логина
возвращается в `detail` с HTTP 200 (диагностика, а не падение). Результат
сохраняется в `mail_state.json` и снимает ошибку прошлого опроса при успехе
(см. `stale_error` в `/api/mail/status`).

### `POST /api/mail/poll` (только `admin`)

Ручной опрос немедленно, без ожидания `MAIL_POLL_MIN`. Ответ — тот же счётчик,
что в `last_result`, плюс `ok` и `error` (если опрос не удался).
`409` — интеграция выключена или опрос уже выполняется. Уже обработанные
письма повторно не берутся (UID-окно).

Периметр `API_TOKEN` действует как для остальных `/api/*`.

### `GET /mail`

HTML-страница оператора: текущие параметры подключения, allowlist отправителей и
regexp-фильтры темы/комнаты (`MAIL_TOPIC_*`/`MAIL_ROOM_*`), результат последней
проверки, кнопки «Проверить подключение» / «Проверить почту сейчас» и список
последних встреч с `created_by=mail`. Значения можно менять на `/settings`
(они применяются без рестарта: `load_config()` перечитывает их на каждом опросе).

---

## Настройки (`/api/settings`, `/settings`)

Операторские настройки хранятся в трёх слоях, приоритет:
**значение из UI (таблица `app_settings`) → переменная окружения → дефолт
реестра** `mnema/core/registry.py`. Bootstrap-ключи (`DATABASE_URL`,
`REDIS_URL`, `API_TOKEN`, пути, лимиты/порты compose, `DATA_DIR`,
`ARCHIVE_DIR`) в UI не входят: их меняют только через `.env`/compose.
Секреты (SMTP/IMAP/LLM/ASR/HF) в БД не попадают — они лежат в
`DATA_DIR/secrets/app_secrets.json` (каталог `0700`, файл `0600`, atomic
replace, `flock`) и отдаются только в маскированном виде (`value: null`,
`has_value`). Смена хоста сервиса (`LLM_BASE_URL`, `ASR_BASE_URL`,
`MAIL_IMAP_HOST`, `SMTP_HOST`) требует нового непустого секрета в том же
запросе: иначе сохранённый ключ мог бы уйти на подменённый хост. Секрет,
заданный в `.env`, нельзя «очистить» из UI — меняйте хост и секрет вместе
в `.env`.

UI показывает источник (`ui` | `env` | `default`) и момент применения:
`hot` — на следующей границе запроса/задачи, `next_job` — со следующего
задания, `restart_worker` — после рестарта worker (модели/устройство ASR),
`restart_web_bot` — после рестарта web-bot. Изменение
`SESSION_HEALTHCRON`/`ALERT_DIGEST_CRON` перепланирует задачи APScheduler.

### `GET /api/settings`

Возвращает группы и ключи без раскрытия секретов:

```json
{
  "count": 120,
  "groups": [{
    "id": "mail", "title": "Почта (IMAP)",
    "keys": [{
      "name": "MAIL_POLL_MIN", "label": "Интервал опроса, мин",
      "kind": "int", "reload": "hot", "secret": false,
      "source": "env", "has_value": true, "value": "5",
      "default": "5", "min": 1, "max": null, "choices": [],
      "help": "...", "editable": true
    }]
  }]
}
```

### `PATCH /api/settings`

```json
{"values": {"MAIL_POLL_MIN": "10"},
 "secrets": {"SMTP_PASSWORD": "..."},
 "clear_secrets": ["LLM_API_KEY"]}
```

Валидация типа/диапазона/enum/cron/regexp выполняется до записи: при ошибке —
`422 {"detail": [{"key": "...", "error": "..."}]}`, ни одно значение не
сохраняется. Секрет с пустой строкой эквивалентен `clear_secrets`.
Ответ: `{"ok": true, "updated": [...], "settings": {…}}`.

### `DELETE /api/settings/{key}`

Сбрасывает UI-перекрытие: значение снова берётся из env/реестра. Для секрета
удаляет его из `app_secrets.json`. Ответ — как у `PATCH`.

### `GET /api/settings/audit?limit=50`

История изменений: `key`, `old_value`, `new_value`, `actor`, `ts`. Значения
секретов всегда `***`; actor — имя вошедшего (или `token`/`operator`),
IP и фрагменты `API_TOKEN` в него не попадают.

### `GET/POST /settings`, `POST /settings/reset`

HTML-форма по группам. POST защищён double-submit CSRF-cookie
(`mnema_csrf`, `SameSite=Lax`); при включённом `API_TOKEN` действует общий
периметр. Кнопка «↺» возвращает значение из env/реестра. Переключатели
(`bool`, например `MAIL_SCAN`) сохраняются сразу при смене значения, без
прокрутки к «Сохранить»; текстовые/числовые поля и `enum` — по кнопке
«Сохранить» (или Enter в поле). Внизу страницы —
история последних 50 изменений (те же данные, что в `/api/settings/audit`).

---

## VNC (экраны браузера, noVNC)

### `GET /api/vnc/sessions` (только `admin`)

Состояние всех VNC-сессий (setup + `job-<id>`) — для UI и диагностики.
Раскрывает топологию VNC-стека (в т.ч. `public_port`), поэтому доступно
только администраторам: роли `operator` — `403` на границе (аудит 12.2026).
Дашборд рендерит VNC-ссылки серверно и этим маршрутом не пользуется.

### `POST /api/vnc/setup/open`

Открыть/поднять сессию настройки (живой браузер с Zoom для оператора:
печеньки, отпечатки базы).

Ответ: `{"ok", "queued", "session", "url"}` — `url` (noVNC) только для живой
сессии (`ready`/`running`), иначе `null`.

### `POST /api/vnc/setup/restart`

Перезапуск setup-сессии. Формат ответа как у `setup/open`.

### `POST /api/jobs/{jid}/vnc`

Экран конкретной встречи. Если сессия живая — сразу `200` с `url`;
иначе ставит команду создания и возвращает `202` с `url: null`.
Для архивных записей (`source=upload`) — `409`.

### `DELETE /api/jobs/{jid}/vnc`

Закрыть VNC-сессию встречи → `{"ok": true, "queued": bool}`.
Несуществующая встреча — `404` (согласовано с `POST .../vnc`).

---

## Протоколы

### `GET /api/protocols/{pid}`

Получить протокол.

| Параметр (query) | Значения | Описание |
|---|---|---|
| `format` | `md` (default) | markdown-файл (`text/markdown`) |
| | `docx` | Word-документ |
| | `json` | структурированные данные протокола |

При `md`/`docx` GET только читает готовый файл; имена говорящих освежаются
при `PATCH /api/protocols/{pid}/segments` (и воркером при публикации),
а не на каждый скачивающий запрос. Отсутствующий файл или путь вне
`ARCHIVE_DIR`/`DATA_DIR` → `404`.

### `GET /api/protocols/{pid}/audio`

Аудио встречи протокола. `format=mp3|wav|webm` (default `mp3`), поддержка
`Range`. Неверный формат → `400`.

### `PATCH /api/protocols/{pid}/segments`

Ручное исправление имён говорящих в сегментах встречи.

Тело: `{"segments": [{"id": <segment_id>, "speaker_name": "Иванов И. И."}, ...]}`

Для каждого сегмента (проверяется принадлежность job'у протокола, чужие id,
нецелочисленные `id` (dict/list вместо числа) и нестроковые/пустые
`speaker_name` молча пропускаются) проставляется `speaker_name`,
`speaker_source=voiceprint`,
снимается `needs_review`. Если изменён хотя бы один сегмент — опубликованный
протокол освежается (`refresh_protocol`), чтобы имена в md/docx совпадали.
`speaker_name` обрезается до 255 символов (длина колонки, P2-1).

Ответ: `{"updated": N}` — `404`, если протокол не найден.

---

## Аудио / исходники встречи

### `GET /api/jobs/{jid}/audio`

Аудио встречи. `format=mp3|wav|webm` (default `webm`), поддержка `Range`.
mp3 доступен сразу после окончания записи.

### `GET /api/jobs/{jid}/source`

Раздача исходного архивного файла (для job с `source=upload`), поддержка
`Range`. MIME определяется по расширению (mp4/mkv/mov/webm/mp3/wav и др.).

---

## Review requests (уточнение говорящих)

### `GET /api/reviews`

Список запросов на уточнение.

| Параметр (query) | По умолчанию | Описание |
|---|---|---|
| `status` | `pending` | `pending` / `confirmed` / `excluded` / `superseded` / `timeout` / `mixed` / `skipped` |

Ответ: `[{id, job_id, cluster_label, candidate, candidate_id, similarity, status}]`

Значения: `pending` — ждёт ответа; `confirmed` — отвечено оператором;
`excluded` — кластер закрыт исключением всех фрагментов; `superseded` —
кластер опустел после открепления фрагмента (см. DELETE); `timeout` — закрыт
maintenance по истечении `REVIEW_TIMEOUT_HOURS`; `mixed` — все оставшиеся
фрагменты помечены миксом двух голосов (см. POST .../mix); `skipped` — все
оставшиеся фрагменты пропущены без указания говорящего (см. POST .../skip).

### `POST /api/reviews/{rid}`

Ответ оператора; применяется ко всему кластеру. Тело:

```json
{
  "employee_id": 12,
  "employee_name": "Иванов И. И.",
  "create_new": false,
  "answered_by": "web"
}
```

Фрагменты с `speaker_source=multi_voice` (два голоса в одной VAD-строке)
имя НЕ получают — реплики второго человека не должны появляться под первым
именем. Флаг снимается, когда пословная разбивка (см. «Разделение говорящих
при перебиваниях») расщепила строку на одноголосые куски и якорь стал
одноголосым; смешанные останутся на ручной правке сегментов.

`employee_name` обязателен при `create_new=true` или без `employee_id`: пустое
после trim имя → `400`, профиль не создаётся, review остаётся `pending` (P3-9).
При выборе профиля по `employee_id` имя необязательно.
`create_new=false` без `employee_id` (например, `{"employee_name": "Гость"}`) —
кластер получает имя без создания профиля и без enroll (гость/не из реестра;
кнопка «Гость / не из реестра» в `/reviews`); подсказанный ранее кандидат
(`candidate_profile_id`) при этом гасится — голос гостя не должен попадать в
сетку эталонов подсказанного сотрудника.

После ответа кластер переобучается (enroll в workere) и, если все уточнения
закрыты, анализ возобновляется (переход `awaiting_review → processing`).
Постановка анализа в очередь дедуплицируется: если для встречи уже стоит
незапущенная попытка, вторая не добавляется.
Ответ: `{"ok": true, "name": "...", "job_done": bool}`

### `DELETE /api/reviews/{rid}/segments/{seg_id}`

Вырвать фрагмент из кластера: segment переносится в собственный подкластер
(`<label>-x<seg_id>`) и получает новый pending review-request. Если в
исходном кластере не осталось неоисключённых фрагментов — review закрывается
(`status=superseded`) и анализ возобновляется. Только для `pending` reviews
(иначе `409`).

Ответ: `{"ok", "cluster_label", "review_closed", "job_done"}`

### `POST /api/reviews/{rid}/segments/{seg_id}/exclude`

Исключить фрагмент из анализа полностью (два голоса / посторонние звуки) —
не попадает в стенограмму и протокол. Если кластер опустел — review
закрывается (`status=excluded`) и анализ возобновляется.

Ответ: `{"ok", "cluster_closed", "job_done"}`

### `POST /api/reviews/{rid}/segments/{seg_id}/mix`

Пометить фрагмент «Микс голосов»: два человека перебивают друг друга, и
распознать их по отдельности нельзя (фрагменты длиннее ~5 с с наложением
диаризация помечает как `multi_voice`). Фрагмент перестаёт уточняться как
отдельный голос (`speaker_source=voice_mix`, `needs_review` снят, hint-имя
`speaker_name` очищается — под одним именем нельзя подписывать двух людей), в
эмбеддинги кластера и в имена не попадает, но остаётся в стенограмме,
протоколе и входе LLM с пометкой «Два голоса в фрагменте». Если в кластере
не осталось фрагментов, ждущих решения, — review закрывается
(`status=mixed`) и анализ возобновляется. Для исключённого фрагмента и
отвеченного review — `409`.

Ответ: `{"ok", "cluster_closed", "job_done"}`

### `POST /api/reviews/{rid}/segments/{seg_id}/skip`

Пропустить говорящего фрагмента («Пропустить»): реплика остаётся в
стенограмме, протоколе и входе LLM, но без указания говорящего — отображается
как «Нет говорящего» (кластерная метка «Голос SPEAKER_03-p…» под ней — только
мусор для читателя). Фрагмент перестаёт уточняться как отдельный голос
(`speaker_source=voice_skip`, `needs_review` снят, hint-имя `speaker_name`
очищается), в эмбеддинги кластера и в имена не попадает и не склеивается с
соседними репликами. Если в кластере не осталось фрагментов, ждущих решения, —
review закрывается (`status=skipped`) и анализ возобновляется. Для
исключённого фрагмента и отвеченного review — `409`.

Ответ: `{"ok", "cluster_closed", "job_done"}`

---

## Voice profiles (реестр голосов)

### `GET /api/voice-profiles`

Список профилей:
`[{id, employee_name, employee_id, position, samples, consent, match_stats,
embedding_model, dims, compatible_vectors, needs_reembed, repair_sources}]`.
`embedding_model/dims/compatible_vectors/needs_reembed` — совместимость
сохранённых эталонов с текущей `EMBEDDING_MODEL` (легаси 32-D/512-D после
перехода на WeSpeaker 256-D попадают в `needs_reembed`).
`repair_sources` — число живых источников пересборки эталона (файлы записей
с микрофона, встречи с подтверждёнными кластерами, чей wav ещё на диске);
`needs_reembed=true` с `repair_sources=0` — авто-repair бессилен, голос
нужно перерегистрировать.

### `POST /api/voice-profiles`

Создать профиль. Тело:

```json
{
  "employee_name": "Иванов И. И.",
  "employee_id": "123",
  "position": "Инженер",
  "consent": true
}
```

`consent=false` → `400` (GT-31: без согласия профиль не создаётся).
Пустое `employee_name` после trim → `400`. Длинные строки обрезаются до
длины колонки (`employee_name`/`position` — 255, `employee_id` — 64), P2-1.
Ответ: `{"id": N}`

### `PATCH /api/voice-profiles/{vid}`

Правка ФИО/ID/должности. Переименование говорящего в сегментах
подтверждённых встреч + обновление выгруженных протоколов.
Пустое `employee_name` → `400`; длинные строки обрезаются до длин колонок
(`employee_name`/`position` — 255, `employee_id` — 64). Ответ:
`{"ok": true, "employee_name": "..."}`

### `DELETE /api/voice-profiles/{vid}`

Удаление профиля вместе с эталонами и embeddings.

### `POST /api/voice-profiles/{vid}/sample`

Загрузка эталонной записи (multipart/form-data, поле `file`, webm с микрофона).
Проходит quality gate (ffmpeg); embedding считает worker (pyannote/GPU).
Файл принимается потоково с лимитом `SAMPLE_MAX_MB` (по умолчанию 64 МБ) —
превышение → `413`, временный файл удаляется.
Имя эталона уникально (`sample_<время>_<случайный суффикс>.webm`): две загрузки
в одну секунду не перезаписывают друг друга.

Ответ (inline, если API собран с ASR): `{"ok": true}`
Ответ (удалённый режим): `{"ok": true, "pending_embedding": true, "worker_queued": bool}`
Брак по качеству: `{"ok": false, "reason": "..."}`

### `GET /api/voice-profiles/{vid}/samples`

Эталоны профиля: `[{index, name, exists, size, url}]`

### `GET /api/voice-profiles/{vid}/samples/{idx}`

Прослушать/скачать один эталон (Range;webm/wav/mp3/ogg/m4a).

### `DELETE /api/voice-profiles/{vid}/samples/{idx}`

Удалить эталон;embedding профиля пересчитывается в workere.
Ответ: `{"ok": true, "samples": N}`

### `GET /api/voice-profiles/{vid}/clusters`

Кластеры человека (confirmed + pending) с фрагментами для прослушивания:
`[{review_id, job_id, topic, cluster_label, status, answered_by, similarity, has_audio, audio_format, segments[]}]`

### `POST /api/voice-profiles/{vid}/reverify`

Ручной перезапуск распознавания для человека (пересборка эталона + повторное
узнавание всех встреч, выполняется в workere).
Ответ: `{"ok": true, "queued": bool}`

### `GET /api/voice-diagnostics`

Сводка распознавания голосов: `profiles` (total/compatible/needs_reembed/
repairable/unrepairable/empty/dims/models/items), `segments` (total/
by_source/unresolved_pct), `reviews` (by_status/pending/timeout),
`diarization` (jobs_total/jobs_with_turns/diar_failed_jobs),
`current_embedding_model`. Также доступно
`python -m mnema.core.voice_diagnostics` (там калибровка считается всегда).
`repairable` — несовместимые профили с живыми источниками (починятся);
`unrepairable` — без них (только перерегистрация голоса).

`calibration` (предложение порогов по эталонам: EER, t_confirm, t_hint) —
тяжёлый попарный расчёт, поэтому выполняется только по явному запросу
`?calibration=1`; без него поля `calibration` в ответе нет. Повторные
`?calibration=1` в окне 15 с троттлятся: вместо пересчёта возвращается
`{"skipped": "частые запросы калибровки: повторите через 15 с"}`.

### `POST /api/voice-profiles/repair`

Пересобрать эталоны несовместимых профилей (worker: `run_repair_profiles`,
реэмбеддинг из живых записей/подтверждённых кластеров + rematch). Профиль без
живых источников (файлы записей удалены retention) не чинится и авто-режимом
не повторяется; после неудачной попытки снимок источников фиксируется в
`match_stats.repair_failed_keys` — повтор только при появлении нового
источника. За проход обрабатывается не более 5 профилей (`_REPAIR_BATCH`);
если кандидаты остались, задача переставляется в очередь для следующей пачки;
`repair_attempt_ts` ставится до пересборки профиля, поэтому kill по timeout
не приводит к повторной обработке уже починенных. Ответ: `{"ok": true,
"queued": bool}`

### `POST /api/voice-profiles/rematch-pending`

Пере-матчить встречи с `pending`-уточнениями по текущим эталонам (worker:
`run_rematch_pending`, до `SPEAKER_REMATCH_LIMIT` встреч за проход).
Ответ: `{"ok": true, "queued": bool}`

---

## Загрузка архивных записей (chunked uploads)

### `POST /api/uploads`

Инициализация загрузки. Тело:

```json
{
  "filename": "meeting.mp4",
  "bytes_total": 104857600,
  "job_id": null,
  "topic": "Встреча от 01.10",
  "meeting_date": "2026-10-01T12:00:00Z",
  "note": ""
}
```

`topic` и `note` обрезаются до 512/255 символов (длины колонок, P2-1).

Ответ: `{"job_id", "upload_id", "offset", "chunk_mb"}`
Ошибки: `413` — слишком большой файл, `404` — нет `job_id`, `400` — невалидные
данные или превышен `UPLOAD_MAX_CONCURRENT` (одновременные архивные загрузки).

### `GET /api/uploads/{uid}/offset`

Текущий прогресс: `{"offset": N, "status": "pending|uploading|complete|failed"}`

### `POST /api/uploads/{uid}/chunk?offset=N`

Чанк файлом в raw body (`Content-Type: application/octet-stream`),
`offset` — опциональный query. Ответ: `{"offset", "status"}`.
Несовпадение offset → `409`; превышение лимита → `413`. На один запрос
действует отдельный потолок (≈ 2 × штатный чанк + 8 МБ): `Content-Length`
больше него или фактически прочитанные байты сверх него → `413` без
буферизации всего тела в RAM. Параллельные POST одного upload'а
сериализуются (flock) — interleav байт при гонке двух писателей исключён.

### `POST /api/uploads/{uid}/finalize`

Завершение загрузки: ffprobe-валидация аудио/видеодорожки (выполняется вне
сессии БД), перенос файла в `/data/jobs/<id>/raw.<ext>`, переход job'а в
`processing` и постановка в очередь ASR. Ответ:
`{"ok": true, "job_id", "status"}`. Ошибки: `400` — файл загружен не
полностью / отсутствует / не удалось извлечь валидную дорожку (загрузка
переходит в `failed` с `error`); уже finalized/отменён — тоже `400`.

### `POST /api/uploads/{uid}/cancel`

Отмена незавершённой загрузки: загрузка → `failed` («отменено оператором»),
временный файл удаляется; job в статусе `uploading` переходит в `cancelled`.
Ответ: `{"ok", "job_id", "status|null"}`.

### `GET /api/jobs/{jid}/uploads/active`

Активная (незавершённая) загрузка встречи для возобновления:
`{upload_id, filename, bytes_total, offset, status}` или `{"upload_id": null}`.

---

## Алерты

### `POST /api/alert`

Служебный сигнал от web-bot → e-mail: reCAPTCHA (§12), зависший автовход
в Zoom (`join_stuck:<job_id>` — кнопка входа недоступна, один раз на встречу,
в письме порт noVNC) или длительная тишина (`silence:<job_id>` — после
`SILENCE_ALERT_MIN` минут измеренной тишины после входа/последнего звука;
запись при этом продолжается). Отправка только если `alert` входит в
`NOTIFY_EVENTS` (входит по умолчанию, как и `confirm_end`).
Тело: `{"subject": "...", "body": "...", "dedup_key": "alert", "job_id": <int|null>}`.
`subject` и `body` клипаются (тема до 200 символов, body до 64 КБ) — ручка
служебная, но без потолка тело до `MAX_REQUEST_MB` раздуло бы БД и письмо.
С `job_id` письмо получает тему/ссылку на задачу и кликабельную кнопку
«Посмотреть экран совещания (noVNC)», если экранный слот встречи ещё жив
(`ready`/`running` в `mnema:vnc_sessions`); без живой сессии — письмо без ссылки.
Письмо отправляется в фоновом потоке (SMTP не блокирует HTTP-ответ), число
повторов настраивается `NOTIFY_MAX_ATTEMPTS`. При заданном `API_TOKEN` требует
ключ.
Ответ: `{"queued": <notification_id|null>}`

---

## AI-контроль UI (внутренние ручки web-bot)

Гибридная автоматизация браузера Zoom: детерминированный поиск/клик остаётся
основным, а локальная LLM/VLM (`LLM_BASE_URL`, модели `UI_AI_MODEL`/
`UI_AI_VISION_MODEL`, по умолчанию `LLM_MODEL`) визуально проверяет экраны и
подсказывает действие, если стандартный поиск не сработал. Включение —
`UI_AI_FALLBACK=1` (master kill-switch), `UI_AI_VERIFY=0` (визуальная
проверка pre-join/входа; по умолчанию выключена, требуется явное `1`),
`UI_AI_VISION=0` (скриншоты; по умолчанию выключены — только DOM-кандидаты
текстом, явное `1` включает оптический режим). Скриншоты и живые кадры встречи
отправляются на настроенный `LLM_BASE_URL` только при явных `UI_AI_VISION=1` /
`UI_AI_VERIFY=1` (opt-in); при `UI_AI_VISION=0` текстовый DOM-fallback
работает без изображений. Секреты LLM в web-bot не передаются: он вызывает
API, а API — локальную модель. Все маршруты защищены периметром
`INTERNAL_API_TOKEN` (как `/api/alert`).

Настройки `UI_AI_*` (флаги, модели, таймаут, лимиты) доступны в
веб-интерфейсе `/settings` (группа «LLM и протокол») и перекрывают `.env`;
применение горячее: API читает их сразу, web-bot запрашивает
`GET /api/internal/ui-ai/config` с кэшем 5 с (при недоступности API
использует значения из env контейнера).

### `GET /api/internal/ui-ai/config`

Эффективные настройки AI-контроля для web-bot (env + перекрытие веб-UI,
без секретов). Ответ:
`{"fallback":bool,"verify":bool,"vision":bool,"timeout_s":float,
"max_attempts":int,"max_images":int,"model":str,"vision_model":str,
"llm_configured":bool}`. Модели — эффективные (с учётом fallback
`UI_AI_MODEL` → `LLM_MODEL`, `UI_AI_VISION_MODEL` → `UI_AI_MODEL` →
`LLM_MODEL`). Требует `INTERNAL_API_TOKEN` (или `API_TOKEN`, если внутренний
токен не задан).

### `POST /api/internal/ui-ai/decide`

Выбрать одно действие по DOM-кандидатам и (опционально) нескольким скриншотам
(set-of-marks: общий экран + увеличенные кропы областей с кандидатами, не
более `UI_AI_MAX_IMAGES`, default 4). Тело:
`{"scene":"prejoin|in_meeting|dialog","goal":"<id из белого списка>",
"candidates":[{"id":1,"role":"button","label":"Join","text":"Join","tag":"button","frame":0}],
"images":[{"mime":"image/png","b64":"..."}],"value":"..."}`.
Поле `value` — доверенное значение для `goal:"fill_name"`: сервер использует
его при заполнении и возвращает в ответе для `fill`; значение, авторство
которого модель, не принимается — `fill` без переданного вызывающей стороной
значения отклоняется (ошибка валидации решения → `502`).
Допустимые `goal`: `accept_cookies`, `join_from_browser`, `join_meeting`,
`fill_name`, `audio_route`, `mute_mic`, `leave_meeting`, `confirm_leave`,
`exit_dialog`. Ответ:
`{"action":"click|fill|none","candidate_id":int|null,"value":str|null,
"confidence":0.0-1.0,"reason":str,"model":str,"vision":bool}`. `candidate_id`
и белый список подписей (капча/логин/`End for all` вне выхода запрещены)
проверяются и на сервере, и в web-bot. Невалидные goal/scene, недопустимый
mime или превышение лимита суммарного размера изображений → `400` (в том
числе когда fallback выключен или `LLM_BASE_URL` не задан — изображения
валидируются до ранних выходов), превышение схемных лимитов (длины строк/
списков, `MAX_IMAGE_B64_BYTES`) или неверный тип полей → `422`, ошибка
LLM → `502`,
выключенный fallback или незаданный `LLM_BASE_URL` → `200` с `action:"none"`
и `reason`. Таймаут запроса к модели — `UI_AI_TIMEOUT_S` (default 8 с), без
ожидания общего LLM-замка протоколов; общий бюджет запроса к LLM (включая
возможный повтор) ограничен `UI_AI_TIMEOUT_S`. Если vision-модель отвергла
картинки (`400`/`415`/`422`), запрос повторяется без изображений (только
текстом); на другие ошибки повтора нет.

### `POST /api/internal/ui-ai/observe`

Визуальная проверка экрана: штатный pre-join до кликов и «реально видим окно
идущей встречи Zoom» после входа. Тело:
`{"expectation":"prejoin|joined","dom_hints":"...","images":[{"mime":"image/png","b64":"..."}]}`.
Ответ: `{"ok":bool,"state":"joined|prejoin|waiting_room|captcha|
login_required|bot_wall|wrong_password|passcode_required|meeting_ended|
 removed|unknown","confidence":0.0-1.0,"reason":str,"model":str,"vision":bool}`;
для `expectation:"joined"` состояние не `joined`, а для `expectation:"prejoin"`
состояние не `prejoin` (включая `unknown`) принудительно даёт `ok:false`
(fail-closed: неразрешимый экран не считается штатным).
Невалидные изображения (mime/суммарный размер) → `400` (в том числе при
выключенной проверке/без LLM), превышение схемных лимитов/неверный тип
полей → `422`. Когда изображений нет или vision
недоступен (проверка выключена, LLM не настроен, модель отвергла картинки),
возвращается `200` с `ok:true, skipped:true, reason:"no_images"|
"vision_disabled"|"vision_rejected"` вместо текстового вердикта (web-bot не
блокирует запись). После входа web-bot подтверждает экран скриншотом (до 3
отказов модели, включая `llm_screen_mismatch` → `failed(llm_screen_mismatch)`),
а при недоступности проверки продолжает стандартный путь.

---

## Health

### `GET /health`

```json
{
  "status": "ok",
  "capabilities": {"llm": {...}, "asr": {...}, "mail": {...},
                   "links": {"state": "configured", "url": "...",
                             "host": "...", "detail": null},
                   "export": {"state": "configured", "path": "/export",
                              "marker": true, "detail": null}},
  "zoom_session": {"ok": true, "detail": "...", "checked_ts": "..."} | null,
  "queue": true
}
```

Проверяет: доступные возможности (LLM/ASR; почта — `configured`/`not_configured`
без сетевого probe), состояние Zoom-сессии
(последняя `SessionHealth`, результат health-check забирается из redis), доступность
очереди (Redis ping с socket-connect/read timeout 1 с). DB/Redis-пробы
кэшируются на 5 секунд, чтобы частый мониторинг не создавал лишнюю нагрузку;
деградация Redis видна на следующем тике compose-healthcheck. Состояние
`export` кэшируется на 5 с и обновляется в фоновом потоке с таймаутом 1 с:
зависший CIFS-маунт не блокирует `/health` (на холодном кэше/во время
refresh отдаётся `export.state = "pending"`).

Capabilities отдаются БЕЗ синхронных сетевых probe (12.2026: probe 2×5 с на
каждый healthcheck-интервал 30 с — api уходил в unhealthy при живой БД и
очереди). Состояние — computed из env/UI, если probe уже выполнялся — его
последний результат.

При недоступном Redis — `503` с тем же телом, где `"status": "degraded"` и
`"queue": false` (healthcheck compose и мониторинг видят деградацию; раньше
всегда был `200 "ok"` даже при мёртвой очереди). Возможности (llm/asr) в
статус не входят: это capability, а не зависимость запуска. Эндпоинт изъят из
периметра авторизации — работает и при заданном `API_TOKEN`; но при заданном
`API_TOKEN` анонимный запрос получает только `{"status", "queue"}`
(healthcheck compose не знает токен) — `capabilities` и состояние
Zoom-сессии по `X-API-Key`/Bearer/cookie.

### `GET /api/capabilities`

Свежие probe LLM/ASR (синхронно, до 2×5 с на каждый) — для ручной проверки
оператором/мониторингом. `?force=1` — проба без учёта cooldown (30 с);
сама force-проба дополнительно троттлится — не чаще одной в 15 с
(`_CAPS_FORCE_MIN_INTERVAL_S`), более частые force-вызовы получают кэш
без пробы.
Ответ — как `capabilities` в `/health`; при недоступности сервиса состояние
`misconfigured` с деталью ошибки; у выполненной пробы есть `probe.checked_ts`
(время проверки, ISO). Дополнительно `links` — доступность ссылок в письмах:
`configured` (внешний `MNEMA_PUBLIC_URL`), `not_configured` (SMTP не задан) или
`misconfigured` (SMTP задан, но URL пуст/локальный: `confirm-end` и протоколы
снаружи не откроются). Ещё один ключ — `export` (выгрузка в SMB-шару):
`not_configured` (`EXPORT_DIR` не задан), `configured` (каталог доступен и
подтверждён маркером `.mnema-export`), `misconfigured` (каталог пропал/не
writable либо маркера нет — retention fail-closed приостановлен, старые
записи не удаляются) или `pending` (проверка ещё выполняется в фоне —
холодный кэш/зависший CIFS не блокируют `/health`). Это же состояние видно
на дашборде в «Состояние сервисов». Под периметром авторизации (как `/api/*`).

### `GET /api/session/health`

Последняя проверка Zoom-сессии (`SessionHealth`). Перед ответом api переносит
накопившийся результат web-bot из redis-списка `mnema:session_health` в БД, так
что дашборд видит свежую проверку без ожидания maintenance-тика.

```json
{"ok": true, "detail": null, "checked_ts": "2026-12-09T10:00:00+00:00"}
```

Если проверка ещё не выполнялась — `{"ok": null, "detail": null,
"checked_ts": null}`.

### `POST /api/session/check`

Ставит health-check Zoom-сессии в очередь web-bot (ручная кнопка на дашборде).
`queued=false` — redis/web-bot недоступны. `since` — время последней проверки:
по нему дашборд отличает новый результат от старого.

```json
{"ok": true, "queued": true, "since": "2026-12-09T09:00:00+00:00"}
```


---

## WEB UI (HTML-страницы и формы)

Не REST, но используются оператором напрямую; часть кнопок вызывает те же
обработчики, что и API.

| Метод и путь | Описание |
|---|---|
| `GET /static/*` | Статика (css/js) |
| `GET /` | Дашборд: активные встречи, ошибки, здоровье очередей/Zoom, VNC. Сервисы показывают фактический результат проверки (`Работает`/`Не отвечает`/`Не проверено`), а не только «задано в env»; кнопки «Проверить» для LLM/ASR (проба), почты (IMAP-тест) и Zoom-сессии (health-check через web-bot) |
| `GET /schedule` | Расписание (`Работа → Расписание`): сверху шкала дня 08:00–19:00 — встречи блоками вдоль шкалы по длительности (пересечения раскладываются по дорожкам, встречи вне шкалы прижаты к её краям, у встречи без `end_at` блок 20 минут), красная линия «текущее время» двигается каждые 30 с и показывается только для сегодняшнего дня; ниже — недельная сетка с встречами. `?day=YYYY-MM-DD` — выбранный день, неделя всегда от его понедельника и приоритетнее `?week`; `?week=YYYY-MM-DD` без `?day` выбирает понедельник этой недели (параметр приводится к понедельнику). Битые даты и даты дальше ±370 дней откатываются к сегодня. Встречи с пустым `start_at` на календарь не выносятся; `cancelled` скрывается; время окончания прошедших встреч помечается `*` (план, а не факт) |
| `GET /jobs` | Список встреч (`?status=` фильтр) |
| `POST /jobs/create` | Форма создания встречи (preset_id / meeting_link / pwd / topic / start_at / end_at / start_now); ошибки — redirect `?error=link|date|preset|end_before_start` |
| `POST /jobs/{jid}/cancel` | Отмена встречи |
| `POST /jobs/{jid}/rename` | Переименовать (поле `topic`) |
| `POST /jobs/{jid}/update` | Редактирование ещё не начатой встречи (`meeting_link`/`pwd`/`topic`/`start_at`/`end_at`); пустой `end_at` в форме — очистить (`update_job` различает `None` = очистить и «не присылалось» = не трогать); `end_at <= start_at` → `422` |
| `POST /jobs/{jid}/delete` | Полное удаление (для `launching/recording` — `409`; для `processing/uploading` — `409`, сначала отмените встречу: удаление гоняется с воркером). Вместе с родителем удаляются потомки разделения, связанные уведомления (`Notification`, привязка по `dedup_key`/`data_json`, без колонки `job_id`) и их скриншоты; рабочий каталог `data/jobs/<id>` удаляется целиком |
| `POST /jobs/{jid}/leave` | Выход из созвона (как `POST /api/jobs/{jid}/leave`) |
| `POST /jobs/{jid}/vnc` | Экран встречи (как `POST /api/jobs/{jid}/vnc`) |
| `POST /jobs/{jid}/rerun-llm` | Перезапуск LLM-анализа (только `done`/`awaiting_llm`, иначе `409`); повторный rerun не копит дубликаты в очереди — ждущая попытка переиспользуется |
| `POST /jobs/import-ics` | Импорт встреч из ICS-файла (multipart `file`) → `{"imported": N}`; файл больше 64 МБ → `413`; события с UID, уже присутствующим в БД (`jobs.ics_uid`), пропускаются — повторный импорт того же календаря не создаёт дублей; `METHOD:CANCEL`/`STATUS:CANCELLED` встречу не создаёт, а отменяет ранее импортированную по тому же UID (только `created_by=ics` и только из `scheduled/launching/recording/uploading`; остальные статусы не трогаются) |
| `GET /jobs/upload` | Страница загрузки архива (`?job_id=`) |
| `GET /jobs/{jid}` | Карточка встречи (стадии, события, протокол, reviews) |
| `GET /jobs/{jid}/log` | Лог событий встречи. Для htmx-поллинга (`HX-Request: true`) — фрагмент, для прямого перехода — страница в общем каркасе |
| `GET /jobs/{jid}/stages` | Стадии обработки встречи. Для htmx-поллинга (`HX-Request: true`) — фрагмент, для прямого перехода — страница в общем каркасе |
| `POST /presets/add` | Добавить пресет ссылки (`title`, `meeting_link`, `pwd`) |
| `POST /presets/{pid}/delete` | Удалить пресет |
| `GET /protocols` | Список протоколов |
| `GET /protocols/{pid}` | Протокол со стенограммой |
| `GET /reviews` | Очередь уточнений (`?job_id=` фильтр) |
| `GET /voices` | Реестр голосовых профилей |
| `GET /mail` | Почта: параметры IMAP, результат последнего опроса, кнопки проверки, последние встречи из почты |
| `GET /status` | Стилизованная страница состояния системы (очередь, LLM/ASR, почта, выгрузка, ссылки в письмах, Zoom-сессия) — та же информация, что в `/health`, но для оператора; машинный JSON остаётся на `/health` |

---

## Внутренние взаимодействующие компоненты

- **Почтовый ящик** (IMAP) — apscheduler-тик `mail_sync` раз в минуту
  (реальный интервал `MAIL_POLL_MIN`) читает новые письма через
  `BODY.PEEK[]`, парсит ICS и создаёт/обновляет/отменяет встречи
  `created_by=mail`. Ссылка — ICS `URL` или пресет комнаты; состояние —
  `DATA_DIR/mail_state.json`.
- **Портал планёрок** (внешний сервис, `portal.example.ru/meetings`) — создаёт/меняет/
  отменяет встречи в трёх Zoom-комнатах через `/api/planer/meetings`
  (`X-API-Key` при заданном `API_TOKEN`); комнаты маппятся на пресеты
  Gold/Silver/VIP, встречи помечаются `created_by=planer`.
- **web-bot** (Node.js) — ходит в встречи Zoom и пишет через
  `POST /api/jobs/{jid}/status`, `/events`, `/finished`, читает
  `GET /api/jobs/{jid}/join-info`, шлёт `POST /api/alert`, при слепом
  детекторе уровня после `end_at` — `POST /api/jobs/{jid}/confirm-end`.
  При заданном `API_TOKEN` передаёт `X-API-Key` (env `API_TOKEN` контейнера
  web-bot).
  Потребляет redis-очередь salvage (`mnema:salvage`): по сигналу или при
  старте дособирает сырые webm-сегменты с диска в финальные файлы и шлёт
  `POST .../finished` (восстановление после падения, идемпотентно).
- **worker** — берёт задачи из очереди (Redis); API с ним общается только
  через очередь (`enqueue_job`) и общий volume `DATA_DIR`. Вход конвейера
  (`run_orchestrate`) становится в выделенную очередь `prep` — тяжёлый ASR в
  основной очереди не блокируется подготовительными этапами (VAD и пр.);
  worker всегда слушает `prep` наряду с основной очередью.
- **api maintenance** (каждый шаг изолирован: сбой одного не останавливает
  тик) — `stalled_recording_watch`: job в `recording` без событий дольше
  `STALLED_RECORDING_MIN` → `lpush mnema:salvage` (событие
  `salvage_requested`, без спама); `stalled_launching_watch`: job в
  `launching` без событий дольше `LAUNCHING_STALL_MIN` (default 30) →
  stop + `failed`; `stalled_processing_watch`: job в `processing` без событий
  дольше `PROCESSING_STALL_MIN` (default 120) → requeue из RQ
  `FailedJobRegistry`, при его пустоте — полный повторный enqueue; после
  `PROCESSING_MAX_REQUEUES` (default 3) — `failed` + алерт;
  `expire_confirm_end_requests` (ссылки старше `CONFIRM_END_TTL_HOURS`);
  `gc_stale_uploads`; `review_timeout_check`; `dispatch_pending`
  (очередь писем); `retention_purge` (`RETENTION_DAYS`, default 180;
  0 = выключено): чистка терминальных job'ов старше N дней (строки БД +
  файлы, ≤50/тик) + ретраи выгрузки в SMB.
  Команды stop/salvage/launch при недоступном Redis пишутся в таблицу
  `pending_commands` и исполняются maintenance-циклом после восстановления
  очереди; push запуска встречи ретраится каждые 60 с до исчерпания попыток.
