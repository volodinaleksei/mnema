"""Реестр ключей конфигурации (SSOT).

Классы ключей (по образцу Vexa config.v1):
  - "required-explicit": не задан/пуст => сервис НЕ стартует;
  - "defaulted":         пуст => документированный дефолт;
  - "capability":        ключ опциональной возможности (llm/asr);
                         сервис стартует в любом случае.

Из этого же реестра генерируется .env.example; тест на дрейф
сравнивает файл с генерацией.
"""
from __future__ import annotations

from dataclasses import dataclass, field

REQUIRED = "required-explicit"
DEFAULTED = "defaulted"
CAPABILITY = "capability"


@dataclass(frozen=True)
class Key:
    name: str
    klass: str
    default: str | None = None
    secret: bool = False
    readers: str = ""
    when: str = ""
    if_empty: str = ""
    capability: str | None = None
    comment: str | None = None


@dataclass(frozen=True)
class Block:
    title: str
    keys: tuple[Key, ...]


REGISTRY: tuple[Block, ...] = (
    Block("core (api/worker/web-bot)", (
        Key("DATABASE_URL", DEFAULTED, "sqlite:////data/db.sqlite",
            readers="api/worker", when="всегда",
            if_empty="SQLite на /data (6.4); postgres при росте",
            comment="SQLite на старте; postgres: ...postgresql://..."),
        Key("REDIS_URL", DEFAULTED, "redis://redis:6379/0",
            readers="api/worker/web-bot", when="всегда",
            if_empty="redis:6379 по умолчанию"),
        Key("MNEMA_PUBLIC_URL", DEFAULTED, "http://localhost:8000",
            readers="notifier/api", when="ссылки в письмах",
            if_empty="http://localhost:8000"),
        Key("APP_TZ", DEFAULTED, "Europe/Moscow",
            readers="api/worker/web-bot (UI, уведомления, cron)",
            when="отображение и ввод даты",
            if_empty="Europe/Moscow",
            comment="пояс веб-интерфейса и писем; хранение всегда UTC"),
        Key("DATA_DIR", DEFAULTED, "/data",
            readers="api/worker/web-bot", when="каталоги job/db/secrets/samples",
            if_empty="/data (общий docker volume)"),
        Key("LOG_LEVEL", DEFAULTED, "INFO",
            readers="api/worker/web-bot", when="уровень лога",
            if_empty="INFO"),
        Key("WORKER_QUEUES", DEFAULTED, "prep,asr,speaker,structure",
            readers="worker", when="роли RQ-worker (6.4); P3-15: prep/VAD "
            "отдельно от тяжёлого ASR (без head-of-line)",
            if_empty="prep,asr,speaker,structure",
            comment="'prep' поднимается всегда, даже если задано без него"),
        Key("WORKER_CONCURRENCY", DEFAULTED, "2",
            readers="worker", when="одновременных RQ-воркеров",
            if_empty="2 процесса (один родитель + N-1 детей)",
            comment="детей убивает OOM-killer: перезапускает надзиратель в main.py"),
        Key("WORKER_HEARTBEAT_FILE", DEFAULTED, "/data/worker.heartbeat",
            readers="worker (docker healthcheck)", when="молоток живости worker",
            if_empty="/data/worker.heartbeat (общий volume)",
            comment="пишет главный процесс каждые 30 с; mtime старше 90 с -> unhealthy"),
        Key("FFMPEG_TIMEOUT_S", DEFAULTED, "7200",
            readers="worker/api (audio)", when="таймаут любого внешнего ffmpeg",
            if_empty="7200 s",
            comment="зависший ffmpeg держал RQ-воркера до 4-ч queue-таймаута и "
                    "осиротлял процесс; теперь kill по группе и returncode=124"),
        Key("ROOM_BUSY_GATE", DEFAULTED, "1",
            readers="api/worker (jobs_launch)", when="не запускать встречу с тем же "
            "zoom_meeting_id, который уже жив (launching/recording)",
            if_empty="включено (0 = не проверять занятость комнаты)"),
        Key("API_TOKEN", DEFAULTED, "", secret=True,
            readers="api", when="P1-4: машинный ключ X-API-Key/Bearer "
            "(web-bot, curl); периметр включён, когда задан ОН или "
            "INTERNAL_API_TOKEN",
            if_empty="при обоих пустых — открытый режим: всё открыто, "
                     "учётки людей не заводятся (доверенная сеть)",
            comment="в браузерные cookie больше не кладётся (аудит 12.2026: "
                    "раньше сам токен жил в cookie 30 дней); люди входят "
                    "через POST /auth/login, сессия — mnema_session. "
                    "/health, /confirm-end/*, /static, /auth/ всегда открыты"),
        Key("ADMIN_BOOTSTRAP_USER", DEFAULTED, "",
            readers="api", when="имя первого админа; создаётся при старте, "
            "пока таблица users пуста (только при включённом периметре: "
            "задан API_TOKEN или INTERNAL_API_TOKEN)",
            if_empty="bootstrap выключен; с предупреждением в лог: людям некем "
                     "входить, заведите пару ADMIN_BOOTSTRAP_*",
            comment="пары USER+PASSWORD обязательны оба; в открытом режиме "
                    "(без машинных ключей) игнорируется с warning"),
        Key("ADMIN_BOOTSTRAP_PASSWORD", DEFAULTED, "", secret=True,
            readers="api", when="пароль первого админа (bootstrap)",
            if_empty="bootstrap выключен"),
        Key("USER_PASSWORD_MIN_LEN", DEFAULTED, "12",
            readers="api (auth)", when="минимальная длина пароля при "
            "создании/смене/сбросе",
            if_empty="12"),
        Key("USER_SESSION_TTL_DAYS", DEFAULTED, "30",
            readers="api (auth)", when="срок жизни cookie mnema_session",
            if_empty="30 дней (абсолютный, без продления; отзыв — logout)"),
        Key("API_PUBLISH_BIND", DEFAULTED, "127.0.0.1:",
            readers="docker-compose", when="публикация api на хосте",
            if_empty="127.0.0.1 и когда ключ не задан, и когда значение явно "
                     "пустое (compose: `${API_PUBLISH_BIND:-127.0.0.1:}`)",
            comment="значение — префикс адреса с завершающим двоеточием: "
                    "127.0.0.1: — только локально/через ssh-туннель; для "
                    "внешнего доступа задайте 0.0.0.0: или конкретный IP "
                    "(напр. 192.168.1.10:) и обязательно API_TOKEN; пусто "
                    "(не задано) = 127.0.0.1"),
        Key("INTERNAL_API_TOKEN", DEFAULTED, "", secret=True,
            readers="api/web-bot", when="отдельный токен внутренних web-bot "
            "endpoint'ов (join-info/status/finished/events/alert/confirm-end); "
            "как и API_TOKEN, включает периметр",
            if_empty="внутренние ручки защищаются общим API_TOKEN",
            comment="если задан, UI-токен не даёт доступ к внутренним ручкам"),
        Key("AUTH_LOGIN_MAX_ATTEMPTS", DEFAULTED, "10",
            readers="api (auth)", when="P3-2: неудачных входов с одного IP "
            "(и против одного имени) за окно",
            if_empty="10 (0 = лимит выключен)",
            comment="in-memory на процесс api; за reverse-proxy IP клиента "
                    "совпадает с адресом прокси, т.е. IP-лимит общий"),
        Key("AUTH_LOGIN_WINDOW_S", DEFAULTED, "300",
            readers="api (auth)", when="P3-2: окно подсчёта неудачных входов",
            if_empty="300 s (<=0 трактуется как 300)"),
        Key("QUEUE_CACHE_TTL_S", DEFAULTED, "30",
            readers="api/worker (queue)", when="P2-13: переоценка rq/direct режима",
            if_empty="30 s (0 = кеш навсегда, как раньше)"),
        Key("LAUNCH_PUSH_RETRIES", DEFAULTED, "30",
            readers="api (scheduler)", when="P1-3: попыток re-push launch при redis-blip",
            if_empty="30 (через 60 s каждая; ~30 min)"),
        Key("PROCESSING_STALL_MIN", DEFAULTED, "120",
            readers="api (maintenance)", when="P1-1: sweeper зависших в processing",
            if_empty="120 min без событий",
            comment="requeue failed/упущенный конвейер; "
                    "после PROCESSING_MAX_REQUEUES — failed"),
        Key("PROCESSING_MAX_REQUEUES", DEFAULTED, "3",
            readers="api (maintenance)", when="P1-1: лимит перестановок перед failed",
            if_empty="3"),
        Key("MAX_REQUEST_MB", DEFAULTED, "80",
            readers="api", when="потолок Content-Length обычных запросов",
            if_empty="80 MB (кроме /api/uploads/* — там свой cap)"),
        Key("TRUST_PROXY_HEADERS", DEFAULTED, "0",
            readers="api", when="P3-3: доверять X-Forwarded-Proto от своего "
            "reverse-proxy (схема для HSTS и Secure-cookie)",
            if_empty="0 — заголовок игнорируется, схема = реальная",
            comment="включать только когда api не доступен в обход прокси: "
                    "иначе клиент подделает X-Forwarded-Proto: https и получит "
                    "HSTS/Secure там, где TLS нет"),
        Key("API_MEM_LIMIT", DEFAULTED, "4g",
            readers="docker-compose", when="P3-16: потолок памяти api-контейнера",
            if_empty="4g (compose `${API_MEM_LIMIT:-4g}`; 0 снимает лимит)",
            comment="это CAP, не резервация: высокое значение безопасно и на "
                    "маленькой машине"),
        Key("API_CPUS", DEFAULTED, "2",
            readers="docker-compose", when="потолок CPU api-контейнера",
            if_empty="2"),
        Key("WORKER_CPUS", DEFAULTED, "8",
            readers="docker-compose", when="потолок CPU worker-контейнера",
            if_empty="8"),
        Key("RECORD_CPUS", DEFAULTED, "4",
            readers="docker-compose", when="потолок CPU web-bot-контейнера",
            if_empty="4"),
        Key("LLM_PROXY_MEM_LIMIT", DEFAULTED, "512m",
            readers="docker-compose",
            when="потолок памяти sidecar llm-proxy (профиль llm-oauth)",
            if_empty="512m (compose `${LLM_PROXY_MEM_LIMIT:-512m}`; 0 снимает лимит)"),
        Key("LLM_PROXY_CPUS", DEFAULTED, "1",
            readers="docker-compose", when="потолок CPU sidecar llm-proxy",
            if_empty="1"),
        Key("LLM_PROXY_PUBLISH_BIND", DEFAULTED, "127.0.0.1:",
            readers="docker-compose", when="публикация порта 8317 sidecar llm-proxy",
            if_empty="127.0.0.1 и когда ключ не задан, и когда значение явно "
                     "пустое (compose: `${LLM_PROXY_PUBLISH_BIND:-127.0.0.1:}`)",
            comment="как API_PUBLISH_BIND: 127.0.0.1: — только локально/через "
                    "ssh-туннель; для внешнего доступа задайте 0.0.0.0: или "
                    "конкретный IP и обязательно свой LLM_API_KEY"),
        Key("ALEMBIC_UPGRADE_ON_START", DEFAULTED, "0",
            readers="api (main)", when="миграции при старте api",
            if_empty="0 (выключено); docker-compose для api передаёт 1"),
        Key("PLANER_ROOMS_FILE", DEFAULTED, "",
            readers="api (planer_sync)", when="карта комнат портала планёрок",
            if_empty="config/planer_rooms.json из репозитория"),
        Key("REDIS_PASSWORD", DEFAULTED, "", secret=True,
            readers="redis/docker-compose", when="пароль redis (опционально)",
            if_empty="без пароля; при задании добавьте его в REDIS_URL"),
        Key("WORKER_MEM_LIMIT", DEFAULTED, "16g",
            readers="docker-compose", when="P3-16: потолок памяти worker (ASR на GPU ест RAM)",
            if_empty="16g (compose `${WORKER_MEM_LIMIT:-16g}`; 0 снимает лимит)",
            comment="лимит >= размер загружаемых моделей + аудио; при "
                    "превышении OOM-killer убьёт воркер, надзиратель "
                    "(main.py) перезапустит"),
        Key("RECORD_MEM_LIMIT", DEFAULTED, "4g",
            readers="docker-compose", when="P3-16: потолок памяти web-bot (N Chromium)",
            if_empty="4g (compose `${RECORD_MEM_LIMIT:-4g}`; 0 снимает лимит)"),
        Key("UPLOAD_CONCURRENT_RESERVE", DEFAULTED, "2",
            readers="api (uploads)", when="P2-11: место проверяется с запасом на N "
            "параллельных загрузок",
            if_empty="2"),
        Key("UPLOAD_MAX_CONCURRENT", DEFAULTED, "4",
            readers="api (uploads)", when="потолок одновременных архивных загрузок",
            if_empty="4"),
        Key("NOTIFY_MAX_ATTEMPTS", DEFAULTED, "5",
            readers="notifier", when="P2-9: попыток SMTP перед статусом 'error'",
            if_empty="5"),
    )),
    Block("recorder (web-bot читает всё)", (
        Key("ZOOM_PROFILE_DIR", REQUIRED,
            readers="web-bot", when="всегда",
            if_empty="=> web-bot не стартует"),
        Key("BOT_NAME", DEFAULTED, "Mnema",
            readers="web-bot", when="pre-join", if_empty="Mnema"),
        Key("RECORDER_URL_TEMPLATE", DEFAULTED,
            "https://app.zoom.us/wc/{meeting_id}/join?pwd={pwd}",
            readers="web-bot", when="старт сессии",
            if_empty="встроенный шаблон"),
        Key("BOT_PREJOIN_SECONDS", DEFAULTED, "420",
            readers="scheduler", when="плановые встречи",
            if_empty="7 min до start_at",
            comment="запас на LLM/VLM-проверки входа; должен быть меньше "
                    "JOIN_DEADLINE_MIN (дедлайн входа считается от запуска)"),
        Key("JOIN_DEADLINE_MIN", DEFAULTED, "15",
            readers="web-bot", when="дедлайн входа в встречу", if_empty="15 min"),
        Key("SILENCE_END_TIMEOUT_MIN", DEFAULTED, "5",
            readers="web-bot", when="автовыход по тишине", if_empty="5 min"),
        Key("SILENCE_ALERT_MIN", DEFAULTED, "10",
            readers="web-bot", when="ранний алерт оператору при тишине",
            if_empty="10 min; 0 — выключено",
            comment="измеренная тишина >= это время после входа/последнего "
                    "звука -> письмо оператору (запись продолжается; не заменяет "
                    "автовыход по SILENCE_END_TIMEOUT_MIN)"),
        Key("SILENCE_GRACE_MIN", DEFAULTED, "30",
            readers="web-bot", when="автовыход по тишине", if_empty="30 min",
            comment="после включения записи ждём это время (плановый end_at "
                    "мягкий; проверка тишины для автовыхода активируется после "
                    "него); RMS ниже SILENCE_LEVEL_DB >= SILENCE_END_TIMEOUT_MIN "
                    "непрерывно -> вывод из конференции (Leave + подтверждение)"),
        Key("ROOM_HOLD_LOOKAHEAD_MIN", DEFAULTED, "30",
            readers="web-bot", when="удержание бота в комнате до следующей встречи",
            if_empty="30 min",
            comment="если после срабатывания автовыхода по тишине следующая "
                    "ожидаемая встреча того же Zoom-ID начинается не позже чем "
                    "через это окно, бот остаётся в комнате (не делает Leave), "
                    "чтобы записать её в ту же сессию; 0 — не ждать будущую"),
        Key("ROOM_HOLD_GRACE_MIN", DEFAULTED, "15",
            readers="web-bot/api",
            when="удержание бота в комнате до следующей встречи",
            if_empty="15 min; 0 — выключено",
            comment="сколько ждать фактического начала следующей встречи после "
                    "её планового start_at; 0 отключает удержание и "
                    "авто-перезапуск failed(room_busy) после /finished; api "
                    "использует значение как окно поиска уже просроченного "
                    "failed(room_busy)"),
        Key("SILENCE_LEVEL_DB", DEFAULTED, "-50",
            readers="web-bot", when="порог звука в dBFS для детектора тишины",
            if_empty="-50",
            comment="звук выше порога сбрасывает таймер; comfort-noise Zoom "
                    "~ -60..-70 dBFS, шёпот ~ -45"),
        Key("BOT_MAX_DURATION_MIN", DEFAULTED, "360",
            readers="web-bot", when="жёсткий лимит длительности записи",
            if_empty="6 ч"),
        Key("PAGE_RELOAD_RETRIES", DEFAULTED, "2",
            readers="web-bot", when="перезагрузка страницы при сбое", if_empty="2"),
        Key("CAPTCHA_WAIT_MIN", DEFAULTED, "15",
            readers="web-bot", when="reCAPTCHA на Join (§12)",
            if_empty="15 min ждём ручного прохода через noVNC"),
        Key("VNC_MAX_SLOTS", DEFAULTED, "20",
            readers="web-bot/api", when="индивидуальные экраны VNC встреч",
            if_empty="20 слотов (порты 6081-6100 / 8081-8100)",
            comment="setup-экран всегда slot 0 (6080 / 8080)"),
        Key("VNC_PUBLIC_PORT_BASE", DEFAULTED, "8080",
            readers="api/web-bot", when="ссылки noVNC в UI и письмах",
            if_empty="8080+slot"),
        Key("VNC_SCREEN", DEFAULTED, "1440x900x24",
            readers="web-bot", when="разрешение Xvfb-экранов",
            if_empty="1440x900x24"),
        Key("VNC_PASSWORD", DEFAULTED, None, secret=True,
            readers="web-bot", when="пароль VNC-протокола (rfbauth) для экранов",
            if_empty="без пароля (rfb закрыт -localhost, доступ через websockify)",
            comment="рекоменд. при публикации 8080-8100 на недоверенную сеть"),
        Key("VNC_PUBLISH_BIND", DEFAULTED, "127.0.0.1:",
            readers="docker-compose", when="публикация noVNC на хосте",
            if_empty="127.0.0.1 и когда ключ не задан, и когда значение явно "
                     "пустое (compose: `${VNC_PUBLISH_BIND:-127.0.0.1:}`)",
            comment="значение — префикс адреса с завершающим двоеточием: "
                    "127.0.0.1: — только локально/через ssh-туннель; для "
                    "внешнего доступа задайте 0.0.0.0: или конкретный IP "
                    "(напр. 192.168.1.10:) и обязательно VNC_PASSWORD; пусто "
                    "(не задано) = 127.0.0.1"),
        Key("VNC_BIND_ADDR", DEFAULTED, None,
            readers="web-bot", when="bind-адрес websockify внутри контейнера",
            if_empty="все интерфейсы (0.0.0.0)",
            comment="это НЕ ограничение host-publish: для доступа снаружи "
                    "используйте VNC_PUBLISH_BIND; 127.0.0.1 здесь сделает "
                    "опубликованный порт недоступным"),
        Key("SESSION_HEALTHCRON", DEFAULTED, "0 9 * * *",
            readers="scheduler", when="health-check Zoom-сессии",
            if_empty="09:00 ежедневно"),
        Key("ANNOUNCE_ENABLED", DEFAULTED, "1",
            readers="web-bot", when="анонс при входе в созвон",
            if_empty="включён",
            comment="0/false/off/no -> анонс пропускается; файла нет -> без анонса"),
        Key("ANNOUNCE_WAV", DEFAULTED, "templates/announce.wav",
            readers="web-bot", when="аудио-объявление при входе",
            if_empty="templates/announce.wav; нет файла -> без объявления"),
        Key("WEBBOT_HEARTBEAT_FILE", DEFAULTED, "/data/web-bot.heartbeat",
            readers="web-bot/api", when="диагностика watchdog-а (в деталях события)",
            if_empty="/data/web-bot.heartbeat (общий volume)",
            comment="молоток живости web-bot, пишется каждые 15 s"),
        Key("STALLED_RECORDING_MIN", DEFAULTED, "20",
            readers="api (maintenance_job)", when="watchdog recording",
            if_empty="20 min", comment="нет событий дольше — в salvage-очередь"
                    " (сырые сегменты -> финальные файлы, POST finished)"),
        Key("LAUNCHING_STALL_MIN", DEFAULTED, "30",
            readers="api (maintenance_job)", when="watchdog launching",
            if_empty="30 min", comment="web-bot не сообщил recording — "
                    "stop + failed, чтобы job не висел активным вечно"),
        Key("LAUNCH_MAX_LATE_MIN", DEFAULTED, "60",
            readers="api (scheduler)", when="не запускать просроченные scheduled",
            if_empty="60 min", comment="встреча старше этого окна не "
                    "запускается после простоя/рестарта: бот не должен "
                    "заходить в чужой/завершившийся созвон"),
        Key("MIN_FREE_DISK_MB", DEFAULTED, "100",
            readers="web-bot", when="disk-guard при записи чанков",
            if_empty="100 MB", comment="падение/IO ошибка -> alert + чанки"
                    " остаются в памяти страницы до освобождения"),
        Key("API_URL", DEFAULTED, "http://api:8000",
            readers="web-bot", when="путь POST status/finished/events/alert",
            if_empty="http://api:8000 (service-name в сети compose)"),
        Key("API_TIMEOUT_MS", DEFAULTED, "15000",
            readers="web-bot", when="каждый HTTP запрос к api (status/events/meta)",
            if_empty="15000 ms (ниже 5000 — игнорируется)",
            comment="без него зависший API тормозит задачу на минуты (undici ~300 s)"),
        Key("CHUNK_FLUSH_MS", DEFAULTED, "5000",
            readers="web-bot", when="периоды выкачки чанков из страницы на диск",
            if_empty="5000 ms"),
        Key("BOT_MAX_CONCURRENT", DEFAULTED, "4",
            readers="web-bot", when="одновременных живых записей (параллельные Chromium)",
            if_empty="4",
            comment="свыше cap — задача возвращается в очередь (не теряется); "
                    "защита памяти от OOM при всплеске расписания"),
        Key("CAPTCHA_ALERT_COOLDOWN_MIN", DEFAULTED, "60",
            readers="web-bot", when="частота писем reCAPTCHA/waiting-room оператору",
            if_empty="60 min",
            comment="раньше первый alert глушил все последующие навсегда (вечный latch)"),
        Key("HEADFUL", DEFAULTED, "",
            readers="web-bot", when="Chromium с GUI (под Xvfb) или headless",
            if_empty="1 в compose (noVNC для reCAPTCHA §12); пусто — headless"),
        Key("NOVNC_DIR", DEFAULTED, "/usr/share/novnc",
            readers="web-bot (vnc_manager)", when="каталог vnc_lite.html для websockify",
            if_empty="/usr/share/novnc (путь образа)"),
    )),
    Block("notify (обязателен; сбой без письма = дефект)", (
        Key("SMTP_HOST", REQUIRED,
            readers="notifier", when="всегда",
            if_empty="=> сервис не стартует"),
        Key("SMTP_PORT", DEFAULTED, "587",
            readers="notifier", when="всегда",
            if_empty="587 STARTTLS; 465 — implicit TLS (SMTP_SSL)"),
        Key("SMTP_REQUIRE_TLS", DEFAULTED, "0",
            readers="notifier", when="relay обязан поддерживать STARTTLS",
            if_empty="0: без STARTTLS письмо/login идут открытым текстом "
                     "(warning в лог); 1: ошибка отправки без TLS"),
        Key("SMTP_SSL", DEFAULTED, "0",
            readers="notifier", when="relay с implicit TLS (SMTPS, порт 465)",
            if_empty="0: STARTTLS; 1: smtplib.SMTP_SSL (шифрование с первого "
                     "байта); порт 465 включает его и без флага"),
        Key("SMTP_ALLOW_PLAINTEXT", DEFAULTED, "0",
            readers="notifier", when="relay без TLS, но с SMTP_USER/SMTP_PASSWORD",
            if_empty="0: при заданных кредах и отсутствии STARTTLS письмо не "
                     "отправляется (fail-closed); 1: разрешить AUTH открытым "
                     "текстом"),
        Key("SMTP_USER", DEFAULTED, "", secret=False,
            readers="notifier", when="relay с авторизацией",
            if_empty="без авторизации"),
        Key("SMTP_PASSWORD", DEFAULTED, "", secret=True,
            readers="notifier", when="relay с авторизацией",
            if_empty="без пароля"),
        Key("NOTIFY_EMAIL_TO", REQUIRED,
            readers="notifier", when="всегда",
            if_empty="=> сервис не стартует"),
        Key("NOTIFY_EMAIL_ADMIN", DEFAULTED, "",
            readers="notifier", when="копия администратору", if_empty="без копии"),
        Key("NOTIFY_FROM", DEFAULTED, "Mnema <mnema@localhost>",
            readers="notifier", when="всегда", if_empty="Mnema <mnema@localhost>"),
        Key("ALERT_COOLDOWN_MIN", DEFAULTED, "60",
            readers="notifier", when="кулдаун повторяющихся алертов",
            if_empty="60 min"),
        Key("ALERT_DIGEST_CRON", DEFAULTED, "0 9 * * *",
            readers="scheduler", when="дайджест накопленных алертов", if_empty="09:00"),
        Key("NOTIFY_EVENTS", DEFAULTED,
            "job_failed=email,protocol_ready=email,"
            "awaiting_llm=email,job_export_failed=email,confirm_end=email,"
            "alert=email",
            readers="notifier", when="событие -> канал; при отказе выгрузки в самбу; "
            "alert — письма от web-bot (/api/alert: reCAPTCHA, зависший вход)",
            if_empty="дефолт + job_export_failed, confirm_end, alert"),
    )),
    Block("mail (расписание из IMAP; опционально)", (
        Key("MAIL_SCAN", DEFAULTED, "0",
            readers="api (mail_sync)", when="забирать расписание встреч из почты",
            if_empty="0 — интеграция выключена",
            comment="1 — опрашивать ящик по MAIL_IMAP_*; настройки только в .env"),
        Key("MAIL_IMAP_HOST", DEFAULTED, "",
            readers="api (mail_sync)", when="IMAP-сервер",
            if_empty="SMTP_HOST — тот же сервер, что для рассылки"),
        Key("MAIL_IMAP_PORT", DEFAULTED, "",
            readers="api (mail_sync)", when="порт IMAP",
            if_empty="993 для security=ssl, иначе 143"),
        Key("MAIL_IMAP_SECURITY", DEFAULTED, "ssl",
            readers="api (mail_sync)", when="шифрование IMAP",
            if_empty="ssl (варианты: ssl | starttls | none)"),
        Key("MAIL_IMAP_ALLOW_PLAINTEXT", DEFAULTED, "0",
            readers="api (mail_sync)", when="IMAP без шифрования "
            "(MAIL_IMAP_SECURITY=none) с MAIL_IMAP_USER/MAIL_IMAP_PASSWORD",
            if_empty="0: при security=none и заданных кредах ящик не "
                     "опрашивается (fail-closed, симметрично "
                     "SMTP_ALLOW_PLAINTEXT); 1: разрешить логин открытым "
                     "текстом"),
        Key("MAIL_IMAP_USER", DEFAULTED, "",
            readers="api (mail_sync)", when="учётка ящика для расписания",
            if_empty="логин без авторизации (редко)"),
        Key("MAIL_IMAP_PASSWORD", DEFAULTED, "", secret=True,
            readers="api (mail_sync)", when="пароль учётки",
            if_empty="без пароля",
            comment="если в пароле # или пробелы — в .env берите в кавычки"),
        Key("MAIL_IMAP_MAILBOX", DEFAULTED, "INBOX",
            readers="api (mail_sync)", when="папка для опроса",
            if_empty="INBOX"),
        Key("MAIL_IMAP_SENDERS", DEFAULTED, "",
            readers="api (mail_sync)", when="allowlist отправителей",
            if_empty="никому не доверять (письма пропускаются); через "
                     "запятую — адреса целиком или домены вида @example.ru"),
        Key("MAIL_TOPIC_MATCHES", DEFAULTED, "",
            readers="api (mail_sync)", when="создавать только встречи, чья тема "
            "(SUMMARY, а при пустом — тема письма) совпала с regexp; гейт "
            "решает только импорт (создание/привязка) — обновления уже "
            "импортированной по UID встречи фильтры не глушат",
            if_empty="пусто — не фильтровать по теме (все проходящие по "
                     "отправителю письма импортируются)"),
        Key("MAIL_TOPIC_NOT_MATCHES", DEFAULTED, "",
            readers="api (mail_sync)", when="не создавать встречи, чья тема "
            "совпала с regexp (работает поверх MAIL_TOPIC_MATCHES)",
            if_empty="пусто — ничего не исключать по теме"),
        Key("MAIL_ROOM_MATCHES", DEFAULTED, "",
            readers="api (mail_sync)", when="создавать только встречи, чья "
            "комната (ICS LOCATION) совпала с regexp (гейт — только импорт, "
            "как у MAIL_TOPIC_MATCHES)",
            if_empty="пусто — не фильтровать по комнате (пустая LOCATION "
                     "тоже проходит)"),
        Key("MAIL_ROOM_NOT_MATCHES", DEFAULTED, "",
            readers="api (mail_sync)", when="не создавать встречи, чья комната "
            "совпала с regexp (работает поверх MAIL_ROOM_MATCHES)",
            if_empty="пусто — ничего не исключать по комнате"),
        Key("MAIL_POLL_MIN", DEFAULTED, "5",
            readers="api (mail_sync)", when="интервал опроса ящика",
            if_empty="5 min (тик планировщика — 1 min)"),
        Key("MAIL_INITIAL_DAYS", DEFAULTED, "7",
            readers="api (mail_sync)", when="глубина первого скана (нет last_uid)",
            if_empty="7 дней; 0 — весь ящик (осторожно)"),
        Key("MAIL_MAX_PER_POLL", DEFAULTED, "50",
            readers="api (mail_sync)", when="потолок писем за один опрос",
            if_empty="50; остальные будут взяты следующим тиком"),
        Key("MAIL_MARK_SEEN", DEFAULTED, "0",
            readers="api (mail_sync)", when="помечать обработанные письма прочитанными",
            if_empty="0 — не менять флаги (письма остаются непрочитанными)"),
        Key("MAIL_PAST_GRACE_MIN", DEFAULTED, "30",
            readers="api (mail_sync)", when="не импортировать прошедшие встречи",
            if_empty="30 min назад; CANCEL обрабатывается всегда"),
    )),
    Block("asr (capability:asr; worker как клиент)", (
        Key("ASR_ENGINE", DEFAULTED, "gigastt",
            readers="worker:asr", when="выбор ASR-движка",
            if_empty="gigastt | faster-whisper"),
        Key("ASR_BASE_URL", CAPABILITY, "", capability="asr",
            readers="worker:asr", when="подключение к внешнему ASR",
            if_empty="=> asr=not_configured, fallback faster-whisper",
            comment="пример: http://ai-host:9876"),
        Key("ASR_API_KEY", CAPABILITY, "", secret=True, capability="asr",
            readers="worker:asr", when="gigastt с API_TOKEN",
            if_empty="без auth"),
        Key("ASR_MODEL", CAPABILITY, "ml_ctc_large", capability="asr",
            readers="worker:asr", when="выбор модели ASR; v3-роут gigastt поле model "
            "игнорирует — голов выбран на сервере (gigaam-v3-rnnt)",
            if_empty="ml_ctc_large",
            comment="значение решает только для faster-whisper-fallback: "
                   "ml_ctc/ml_ctc_large → WHISPER_FALLBACK_MODEL; у v4-профилей "
                   "model, наоборот, обязателен и точен (не подключены)"),
        Key("ASR_MAX_UPLOAD_MB", DEFAULTED, "40",
            readers="worker:asr", when="gigastt >=2.21 (GIGASTT_BODY_LIMIT_BYTES=1 GiB)",
            if_empty="40 MB (чанкование)"),
        Key("ASR_DEVICE", DEFAULTED, "cpu",
            readers="worker", when="fallback-whisper и эмбеддинги",
            if_empty="cpu | cuda:0"),
        Key("WHISPER_COMPUTE_TYPE", DEFAULTED, "",
            readers="worker:asr", when="GPU-версия (float16 ~x2 быстрее)",
            if_empty="float16 на cuda, int8 на cpu"),
        Key("DIAR_FP16", DEFAULTED, "1",
            readers="worker:asr", when="GPU-версия: half precision диаризация",
            if_empty="0 выставить fp32"),
        Key("DIAR_BATCH_SIZE", DEFAULTED, "4",
            readers="worker:asr", when="GPU-версия: segmentation/embedding batch",
            if_empty="4 (32 на 30-мин записи даёт OOM; поднимать осторожно)"),
        Key("DIARIZER", DEFAULTED, "pyannote-3.1",
            readers="worker:asr", when="выбор модели диаризации", if_empty="pyannote-3.1"),
        Key("DIAR_MODEL", DEFAULTED, "",
            readers="worker:asr", when="модель диаризации pyannote (HF id)",
            if_empty="авто: speaker-diarization-community-1 на pyannote 4.x, "
                     "speaker-diarization-3.1 на 3.x",
            comment="community-1 (VBx, overlap, exclusive) точнее 3.1 на "
                    "собраниях; для отката задайте pyannote/speaker-diarization-3.1"),
        Key("DIAR_ATTENDEES_HINT", DEFAULTED, "1",
            readers="worker:speaker", when="подсказка числа спикеров из "
            "attendees_json (max_speakers = участников + 2; для >14 участников "
            "не передаётся)",
            if_empty="вкл (0 — не передавать max_speakers в pyannote)"),
        Key("EMBEDDING_MODEL", DEFAULTED,
            "pyannote/wespeaker-voxceleb-resnet34-LM",
            readers="worker:speaker", when="модель voiceprint-эмбеддингов",
            if_empty="pyannote/wespeaker-voxceleb-resnet34-LM (256-D)",
            comment="раньше был pyannote/embedding (старый 512-D x-vector); "
                    "смена модели требует пересборки эталонов профилей"),
        Key("DIAR_SEG_STEP", DEFAULTED, "0",
            readers="worker:speaker", when="чувствительность к коротким сменам голоса",
            if_empty="дефолт pyannote (1.0 s)",
            comment="шаг слияния segmentation в s; "
                    "0 < DIAR_SEG_STEP < 10 (длина окна); "
                    "меньше — точные границы, дороже расчёт"),
        Key("DIAR_WORD_SPLIT", DEFAULTED, "1",
            readers="api/worker", when="резка ASR-фраз по словам на границах смены говорящего",
            if_empty="вкл (0 = выключить пословную резку)",
            comment="при частых перебиваниях смена голоса попадает внутрь "
                    "одной ASR-фразы; пословные таймстампы (asr_json[].w) "
                    "режут её на реплики разных говорящих по diar turns"),
        Key("HF_TOKEN", CAPABILITY, "", secret=True, capability="asr",
            readers="worker:asr,worker:speaker", when="gated-веса pyannote",
            if_empty="pyannote gated weights недоступны: диаризация/эмбеддинги stub"),
        Key("HUGGINGFACE_TOKEN", CAPABILITY, "", secret=True, capability="asr",
            readers="worker:asr,worker:speaker", when="алиас HF_TOKEN (HF-SDK standard)",
            if_empty="читается если HF_TOKEN пуст"),
        Key("VAD", DEFAULTED, "",
            readers="worker:asr", when="выбор VAD-движка (segment_speech)",
            if_empty="silero; energy/off/rms — энергетический fallback (тесты/без модели)"),
        Key("VAD_RETRY_SEC", DEFAULTED, "600",
            readers="worker:asr", when="повторная попытка загрузки Silero после отказа",
            if_empty="600 s",
            comment="раньше отказ загрузки кешировался навсегда и все следующие "
                    "job тратили качественный VAD без лога"),
        Key("VAD_CHUNK_S", DEFAULTED, "600",
            readers="worker:asr", when="нарезка WAV для Silero VAD",
            if_empty="600 s (минимум 30)",
            comment="read_audio всей встречи декодировал её в RAM (OOM); кусок "
                    "держит память O(chunk), таймстемпы сдвигаются на offset"),
        Key("WHISPER_FALLBACK_MODEL", DEFAULTED, "large-v3",
            readers="worker:asr", when="модель faster-whisper при gigastt-fallback",
            if_empty="large-v3"),
        Key("ASR_CHUNK_RETRIES", DEFAULTED, "3",
            readers="worker:asr", when="попыток POST одного ASR-чанка до локального fallback",
            if_empty="3 s backoff",
            comment="раньше исключение на чанке 9/10 запускало полный "
                    "faster-whisper-прогон всей встречи в том же job"),
        Key("ASR_LOCAL_CHUNK_S", DEFAULTED, "600",
            readers="worker:asr", when="нарезка WAV для локального faster-whisper",
            if_empty="600 s (минимум 30)",
            comment="model.transcribe(str(wav)) декодировал всю встречу в RAM "
                    "(OOM); кусок держит память O(chunk), сегменты сдвигаются "
                    "на absolute offset, успешные куски сохраняются при сбое"),
        Key("ASR_TOTAL_BUDGET_S", DEFAULTED, "10800",
            readers="worker:asr", when="общий дедлайн транскрипции",
            if_empty="10800 s (3 ч)", comment="ниже RQ default_timeout 4 ч"),
        Key("DECODE_GUARD_S", DEFAULTED, "3600",
            readers="worker (audio)", when="лимит полного PCM-декода одного файла",
            if_empty="3600 s",
            comment="защита памяти от RAM-взрыва: длинные файлы не смикшируются "
                    "целиком; 0 = без лимита"),
        Key("DIAR_RETRY_SEC", DEFAULTED, "600",
            readers="worker:speaker", when="повторная попытка загрузки pyannote-pipe",
            if_empty="600 s"),
        Key("OVERLAP_MIN_COVERAGE", DEFAULTED, "0.7",
            readers="worker:speaker", when="доля доминантного говорящего, при которой "
            "сегмент считается смешанным",
            if_empty="0.7"),
        Key("ENROLL_MIN_RMS", DEFAULTED, "50",
            readers="worker:speaker", when="мин уровень записи при регистрации профиля",
            if_empty="50"),
        Key("ENROLL_MIN_SNR_DB", DEFAULTED, "3",
            readers="worker:speaker", when="мин SNR при регистрации профиля",
            if_empty="3 dB"),
        Key("SPEAKER_T_CONFIRM", DEFAULTED, "0.65",
            readers="worker:speaker", when="порог автоматического сопоставления",
            if_empty="0.65 (калибровать!)"),
        Key("SPEAKER_T_HINT", DEFAULTED, "0.45",
            readers="worker:speaker", when="порог кандидата на уточнение",
            if_empty="0.45"),
        Key("SPEAKER_MARGIN", DEFAULTED, "0.05",
            readers="worker:speaker", when="мин отрыв лучшего профиля от второго "
            "для авто-подтверждения",
            if_empty="0.05 (0 — не проверять отрыв)"),
        Key("SPEAKER_REMATCH_PENDING", DEFAULTED, "1",
            readers="worker:speaker", when="после enroll перематчить встречи с "
            "pending-уточнениями (фоновая задача speaker)",
            if_empty="вкл (0 — выкл)"),
        Key("SPEAKER_REMATCH_LIMIT", DEFAULTED, "20",
            readers="worker:speaker", when="потолок встреч за один rematch pending",
            if_empty="20"),
        Key("VOICE_AUTO_REPAIR", DEFAULTED, "1",
            readers="api (maintenance)", when="авто-пересборка несовместимых "
            "эталонов профилей (после смены модели/легаси); профиль без живых "
            "источников (записи удалены retention) не гоняется вечно",
            if_empty="вкл (0 — только кнопка/CLI)"),
        Key("VOICE_REPAIR_RETRY_HOURS", DEFAULTED, "6",
            readers="api (maintenance)", when="пауза между попытками авто-ремонта",
            if_empty="6 ч"),
        Key("SPEAKER_MERGE_COS", DEFAULTED, "0.75",
            readers="worker:speaker",
            when="слияние переразбитых кластеров одного голоса до матчинга",
            if_empty="0.75 (0 — выключить)"),
        Key("SPEAKER_MIN_REVIEW_S", DEFAULTED, "4",
            readers="worker:speaker",
            when="мелкие обрывки не выносим на уточнение",
            if_empty="4 s (0 — выключить)"),
        Key("EMBED_MIN_S", DEFAULTED, "0.8",
            readers="worker:speaker", when="минимальная длительность фрагмента для "
            "эмбеддинга кластера",
            if_empty="0.8 s"),
        Key("PHRASE_VERIFY", DEFAULTED, "1",
            readers="worker:speaker",
            when="фразы, звучащие не как говорящий кластера, переносятся в другой/подкластер",
            if_empty="включено (0 = выкл)"),
        Key("PHRASE_VERIFY_MIN_S", DEFAULTED, "1.0",
            readers="worker:speaker", when="фразы короче не проверяются "
            "(эмбеддинг ненадёжен от шума)",
            if_empty="1.0 s"),
        Key("PHRASE_KEEP_COS", DEFAULTED, "0.30",
            readers="worker:speaker", when="cos с центроидом кластера, при котором "
            "фраза остаётся в нём",
            if_empty="0.30"),
        Key("PHRASE_MATCH_COS", DEFAULTED, "0.45",
            readers="worker:speaker", when="мин cos с чужим центроидом для переноса "
            "фразы в него",
            if_empty="0.45"),
        Key("PHRASE_NEW_COS", DEFAULTED, "0.15",
            readers="worker:speaker", when="макс cos с базой, при котором фраза "
            "создаёт новый синтетический кластер",
            if_empty="0.15 (выше — остаётся в базе как вариация голоса)"),
        Key("PHRASE_CLASSIFY_MARGIN", DEFAULTED, "0.10",
            readers="worker:speaker", when="минимальный отрыв чужого центроида "
            "от своего для переноса фразы в другой кластер",
            if_empty="0.10"),
        Key("REVIEW_TIMEOUT_HOURS", DEFAULTED, "48",
            readers="worker:speaker", when="тайм-аут уточнения", if_empty="48 ч"),
        Key("REVIEW_REMINDER_HOURS", DEFAULTED, "6",
            readers="api (maintenance)", when="напоминание о pending-уточнениях "
            "до тайм-аута", if_empty="6 ч (0 — без напоминаний)"),
        Key("CONFIRM_END_TTL_HOURS", DEFAULTED, "48",
            readers="api (maintenance)", when="ссылка «Завершить запись» из письма",
            if_empty="48 ч", comment="<=0 — без срока действия (не рекомендуется)"),
    )),
    Block("llm (capability:llm; структурирование протокола)", (
        Key("LLM_BASE_URL", CAPABILITY, "", capability="llm",
            readers="worker:structure", when="подключение к LLM",
            if_empty="=> llm=not_configured, Job в awaiting_llm",
            comment="пример: http://ai-host:11434/v1"),
        Key("LLM_API_KEY", CAPABILITY, "", secret=True, capability="llm",
            readers="worker:structure", when="не-Ollama бренды",
            if_empty="пусто для Ollama"),
        Key("LLM_MODEL", CAPABILITY, "llama3-saiga:32b", capability="llm",
            readers="worker:structure", when="выбор модели LLM",
            if_empty="llama3-saiga:32b"),
        Key("LLM_MODEL_ALLOWLIST", DEFAULTED, "",
            readers="worker:structure", when="операторский гейт",
            if_empty="разрешены все модели"),
        Key("LLM_THINKING", DEFAULTED, "off",
            readers="worker:structure", when="размышления модели (режим мыслей)",
            if_empty="off (минимум размышлений: think=false)",
            comment="on = разрешить глубокие размышления моделей (медленнее; "
                    "если сервер не знает флаг think — он автоматически "
                    "отключается и больше не передаётся)"),
        Key("LLM_WINDOW_CHARS", DEFAULTED, "60000",
            readers="worker:structure", when="окно стенограммы на 1 запрос LLM",
            if_empty="60000 символов; свыше — map-reduce по окнам",
            comment="в docker-compose задано 60000 (context 131k, предпочтителен "
                    "один запрос вместо нескольких последовательных)"),
        Key("LLM_REQUEST_TIMEOUT_S", DEFAULTED, "900",
            readers="worker:structure", when="таймаут 1 HTTP-запроса к LLM",
            if_empty="900 s (всегда >= 30)",
            comment="поднят с 600: большая стенограмма на медленной модели "
                    "генерирует протоколы штатно >10 min"),
        Key("LLM_MAX_TOKENS", DEFAULTED, "16000",
            readers="worker:structure", when="потолок генерации протокола",
            if_empty="16000; 0 — без поля max_tokens",
            comment="развёрнутый протокол (сводки по темам со всеми цифрами, блок "
                    "changes) не помещается в 6-8k токенов; без поля модель "
                    "выкладывает стоп-потолок и запрос выходит за таймаут"),
        Key("LLM_LOCK_WAIT_TIMEOUT_S", DEFAULTED, "3600",
            readers="worker:structure", when="ожидание своей очереди к LLM",
            if_empty="3600 s; свыше — LLMError (awaiting_llm / split_skipped)",
            comment="в docker-compose задано 7200 (очередь на один LLM)"),
        Key("LLM_LOCK_LEASE_S", DEFAULTED, "720",
            readers="worker:structure", when="аренда LLM-токена (redis замок)",
            if_empty="всегда >= LLM_REQUEST_TIMEOUT_S+60; умерший процесс "
                     "отпустит не дольше",
            comment="одновременно к LLM — ровно один запрос (FIFO-очередь)"),
        Key("LLM_LOCK_POLL_S", DEFAULTED, "2",
            readers="worker:structure", when="частота опроса очереди LLM-замка",
            if_empty="2 s"),
        Key("LLM_JOB_BUDGET_S", DEFAULTED, "10800",
            readers="worker:structure", when="тотальный бюджет одного протокола "
            "(retry + ожидание очереди + все окна map-reduce)",
            if_empty="10800 s (3 ч)",
            comment="держать ниже RQ default_timeout (4 ч), чтобы job не убивались "
                    "SIGKILL посреди обработки; раньше retry × часовое ожидание "
                    "замка выходили за таймаут"),
        Key("UI_AI_FALLBACK", DEFAULTED, "1",
            readers="api/web-bot", when="AI-fallback нажатия кнопок в браузере "
            "(гибрид DOM + set-of-marks)",
            if_empty="1 (включён; 0 = только детерминированные правила)",
            comment="работает только при заданном LLM_BASE_URL; LLM-секреты в "
                    "web-bot не передаются — решение принимает API через "
                    "внутренний endpoint"),
        Key("UI_AI_VISION", DEFAULTED, "0",
            readers="api/web-bot", when="передавать vision-модели скриншоты "
            "с нумерованными рамками и увеличенные кропы",
            if_empty="0 (включено только явно; 0 = только DOM-кандидаты текстом)"),
        Key("UI_AI_VERIFY", DEFAULTED, "0",
            readers="api/web-bot", when="визуальная проверка экранов через "
            "LLM/VLM: штатный pre-join до кликов и «видим встречу Zoom» после входа",
            if_empty="0 (включено только явно; требует UI_AI_VISION=1; "
                     "0 = без визуальной проверки)"),
        Key("UI_AI_TIMEOUT_S", DEFAULTED, "8",
            readers="api/web-bot", when="таймаут одного запроса решения UI",
            if_empty="8 s"),
        Key("UI_AI_MAX_ATTEMPTS", DEFAULTED, "2",
            readers="web-bot", when="попыток AI-fallback на один переход "
            "состояния страницы",
            if_empty="2"),
        Key("UI_AI_MAX_IMAGES", DEFAULTED, "4",
            readers="api/web-bot", when="максимум скриншотов в одном запросе",
            if_empty="4",
            comment="полный экран с set-of-marks + увеличенные кропы областей "
                    "с кандидатами"),
        Key("UI_AI_MODEL", DEFAULTED, "",
            readers="api", when="модель для UI-решений",
            if_empty="LLM_MODEL"),
        Key("UI_AI_VISION_MODEL", DEFAULTED, "",
            readers="api", when="vision-модель для UI-решений",
            if_empty="UI_AI_MODEL или LLM_MODEL"),
    )),
    Block("разделение встреч (этап split)", (
        Key("SPLIT_MEETINGS", DEFAULTED, "1",
            readers="worker:structure", when="kill-switch этапа разделения одной "
            "записи на несколько встреч",
            if_empty="включён (0 = никогда не делить)"),
        Key("SPLIT_MIN_MINUTES", DEFAULTED, "20",
            readers="worker:structure", when="минимальная протяжённость части",
            if_empty="20 min"),
        Key("SPLIT_MIN_CONFIDENCE", DEFAULTED, "0.7",
            readers="worker:structure", when="минимальная уверенность LLM в границе",
            if_empty="0.7"),
        Key("SPLIT_WINDOW_CHARS", DEFAULTED, "40000",
            readers="worker:structure", when="размер окна детекции границ",
            if_empty="40000 символов"),
        Key("SPLIT_SILENCE_GAP_S", DEFAULTED, "60",
            readers="worker:structure", when="окно тишины около предлагаемой границы",
            if_empty="60 s"),
        Key("SPLIT_BY_SCHEDULE", DEFAULTED, "1",
            readers="worker:structure", when="приоритет плана/расписания: "
            "темы и planned_job_id частей из запланированных встреч той же "
            "комнаты; фактическая граница уточняется LLM по стенограмме, "
            "если LLM настроен, иначе берётся плановая",
            if_empty="включён (0 = только LLM-детекция)"),
    )),
    Block("storage", (
        Key("ARCHIVE_DIR", REQUIRED,
            readers="archiver/api", when="всегда",
            if_empty="=> сервис не стартует"),
        Key("RETENTION_DAYS", DEFAULTED, "180",
            readers="scheduler", when="HT-3", if_empty="180"),
        Key("UPLOAD_MAX_GB", DEFAULTED, "8",
            readers="api", when="загрузка архивных записей",
            if_empty="8 GB на файл"),
        Key("UPLOAD_CHUNK_MB", DEFAULTED, "16",
            readers="api", when="chunk при загрузке архива",
            if_empty="16 MB"),
        Key("KEEP_UPLOADED_SOURCE", DEFAULTED, "1",
            readers="worker", when="после извлечения аудио из архива",
            if_empty="хранить исходник (0 = удалять после конверсии)"),
        Key("EXPORT_DIR", DEFAULTED, "",
            readers="api/worker", when="выгрузка в самба-зеркало (/export)",
            if_empty="выгрузка выключена (no-op)"),
        Key("EXPORT_HOST_DIR", DEFAULTED, "",
            readers="docker-compose", when="хостовый CIFS-маунт для /export",
            if_empty="маунт неактивен (скрипт scripts/smb-mount.sh)"),
        Key("EXPORT_RETRY_DAYS", DEFAULTED, "60",
            readers="worker (maintenance)", when="окно ретраев выгрузки по created_ts",
            if_empty="60 дней",
            comment="старше окна считаем забытыми (повторить выгрузку можно "
                    "ручным export); 0 = без окна, но каждый тик смотрит все archive"
                    "-job со stat() по CIFS"),
        Key("EXPORT_TRIM_SILENCE", DEFAULTED, "1",
            readers="worker/api (export)", when="обрезка тишины по краям копии в шару",
            if_empty="включена (0 = выключить)"),
        Key("EXPORT_TRIM_PAD_S", DEFAULTED, "0.5",
            readers="worker/api (export)", when="запас тишины, оставляемый при обрезке",
            if_empty="0.5 s"),
        Key("EXPORT_TRIM_NOISE_DB", DEFAULTED, "-30",
            readers="worker/api (export)", when="порог, ниже которого участок "
            "считается тишиной",
            if_empty="-30 dBFS"),
        Key("EXPORT_TRIM_MIN_S", DEFAULTED, "0.5",
            readers="worker/api (export)", when="минимальная оставляемая часть "
            "(резка не короче)",
            if_empty="0.5 s"),
        Key("EXPORT_SPLIT_AUDIO", DEFAULTED, "1",
            readers="worker/api (export)", when="выгрузка звука частями "
            "разделённой встречи",
            if_empty="включена (0 = один аудиофайл исходной записи, без аудио "
                     "дочерних встреч)"),
        Key("SAMPLE_MAX_MB", DEFAULTED, "64",
            readers="api", when="потолок размера голосового образца (POST /sample)",
            if_empty="64 MB"),
    )),
    Block("стенограмма: коалесценция", (
        Key("COALESCE_MAX_GAP_S", DEFAULTED, "20",
            readers="api/worker", when="слияние соседних реплик одного говорящего",
            if_empty="20 s",
            comment="при выводе (пустые реплики выкидываются всегда)"),
        Key("COALESCE_SPLIT_TURNS", DEFAULTED, "1",
            readers="api/worker", when="разбиение VAD-строки с двумя голосами",
            if_empty="вкл (0 = выключить резку по turns)",
            comment="строка с двумя говорящими делается на отдельные "
                    "реплики по границам diar turns и таймстампам ASR-частей"),
        Key("COALESCE_PART_MIN_COVERAGE", DEFAULTED, "0.35",
            readers="api/worker", when="порог отделения ASR-части с чужим голосом",
            if_empty="0.35",
            comment="доля покрытия чужим turn-ом, при которой часть "
                    "отделяется от строки (ниже — мелкое нахождение не режется)"),
    )),
)


KEY_INDEX: dict[str, Key] = {
    k.name: k for block in REGISTRY for k in block.keys
}


def render_env_example() -> str:
    """Генерирует .env.example: комментарий у каждого ключа."""
    lines: list[str] = []
    lines.append("# Mnema — .env.example")
    lines.append("# Автогенерация из mnema/core/registry.py.")
    lines.append("# Классы: [R] required-explicit, [D] defaulted, [C:*] capability.")
    lines.append("# Пустое значение = ключ не задан; поведение — в комментарии.")
    for block in REGISTRY:
        lines.append("")
        lines.append(f"# --- {block.title} " + "-" * max(0, 60 - len(block.title)))
        for k in block.keys:
            if k.klass == REQUIRED:
                tag = "[R]"
            elif k.klass == CAPABILITY:
                tag = f"[C:{k.capability}]"
            else:
                tag = f"[D={k.default}]" if k.default else "[D=пусто]"
            lines.append(f"# {tag} читает: {k.readers}; нужен: {k.when}; если пусто: {k.if_empty}")
            if k.comment:
                lines.append(f"#   {k.comment}")
            if k.secret:
                lines.append(f"{k.name}=")
            else:
                lines.append(f"{k.name}={k.default if k.default is not None else ''}")
    return "\n".join(lines) + "\n"


def preflight(services: tuple[str, ...] | None = None,
              env: dict[str, str] | None = None,
              exclude: tuple[str, ...] = ()) -> list[str]:
    """Проверяет required-explicit. Возвращает список ошибок.

    Именует КЛЮЧ (не значение) и говорит, где взять пример.
    services: если указан, проверяются только ключи, которые читает сервис
    (по подстроке в readers). Без него — все.
    exclude: ключи, которые этот сервис не читает (напр. ZOOM_PROFILE_DIR
    для api): они не должны блокировать его старт.
    """
    import os
    source = env if env is not None else dict(os.environ)
    errors: list[str] = []
    for block in REGISTRY:
        for k in block.keys:
            if exclude and k.name in exclude:
                continue
            if services and not any(s in k.readers for s in services):
                continue
            if k.klass == REQUIRED:
                if not source.get(k.name, "").strip():
                    errors.append(
                        f"set {k.name} (required-explicit), see .env.example: {k.if_empty}"
                    )
    return errors


def state_for(capability: str) -> dict:
    """Производное состояние capability: computed из env/UI, не healthprobe."""
    # Локальный импорт: settings импортирует registry (KEY_INDEX) на верхнем
    # уровне, поэтому обратный импорт здесь создал бы цикл.
    from . import settings
    if capability == "llm":
        url = settings.get("LLM_BASE_URL", "").strip()
        model = settings.get("LLM_MODEL", "").strip()
        if not url:
            return {"state": "not_configured", "backend": None, "model": None}
        return {"state": "configured", "backend": "openai-compatible",
                "model": model or None}
    if capability == "asr":
        url = settings.get("ASR_BASE_URL", "").strip()
        engine = settings.get("ASR_ENGINE", "gigastt").strip() or "gigastt"
        if not url:
            return {"state": "not_configured", "backend": engine,
                    "model": settings.get("ASR_MODEL", "").strip() or None}
        return {"state": "configured", "backend": engine,
                "model": settings.get("ASR_MODEL", "").strip() or None}
    if capability == "mail":
        # Почта — опциональная интеграция: без MAIL_SCAN=1 не трогаем ящик,
        # даже если SMTP_HOST/учётка заданы (иначе опрос включился бы сам).
        enabled = settings.get_bool("MAIL_SCAN")
        host = (settings.get("MAIL_IMAP_HOST", "").strip()
                or settings.get("SMTP_HOST", "").strip())
        mailbox = settings.get("MAIL_IMAP_MAILBOX", "INBOX").strip() or "INBOX"
        if not enabled or not host:
            return {"state": "not_configured", "backend": "imap",
                    "host": host or None, "enabled": enabled,
                    "mailbox": mailbox}
        return {"state": "configured", "backend": "imap", "host": host,
                "enabled": True, "mailbox": mailbox}
    raise ValueError(capability)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        errs = preflight()
        for e in errs:
            print(e, file=sys.stderr)
        sys.exit(1 if errs else 0)
    print(render_env_example(), end="")
