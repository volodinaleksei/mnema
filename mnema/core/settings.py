"""Операторские настройки: env/реестр + перекрытие из web-UI.

Приоритет: значение из UI (БД) > env > дефолт реестра. Секреты в БД не
хранятся — для них /data/secrets/app_secrets.json (см. app_secrets.py).
Bootstrap-ключи (DATABASE_URL, REDIS_URL, API_TOKEN, пути) в UI не входят:
их нельзя менять без риска потерять доступ к самому приложению.

Модуль намеренно повторяет API os.environ.get(name, default), чтобы
замена чтений в существующем коде была механической и не меняла семантику.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass

from sqlalchemy import select

from . import app_secrets
from .db import get_session
from .models import AppSetting, SettingsAudit
from .registry import KEY_INDEX, REQUIRED

CACHE_TTL_S = 2.0

# Значения из UI меняются редко; 2 с — компромисс между hot-reload и
# нагрузкой на SQLite. ВАЖНО: get() сам в БД не ходит (см. refresh_if_stale):
# иначе вложенная сессия посреди чужой транзакции ломает StaticPool в тестах
# и создаёт лишние блокировки на SQLite.
_overlay_cache: tuple[float, dict[str, str]] | None = None


@dataclass(frozen=True)
class Spec:
    """Метаданные ключа, который можно менять из web-UI."""
    name: str
    group: str
    kind: str = "str"          # str | int | float | bool | enum | cron | regex
    label: str = ""
    help: str = ""
    reload: str = "hot"        # hot | next_job | restart_worker | restart_api
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    secret: bool = False
    aliases: tuple[str, ...] = ()  # альтернативные env-имена (HF_TOKEN)
    allow_empty: bool = False      # пусто — валидное значение (auto/default)


GROUPS: tuple[tuple[str, str], ...] = (
    ("mail", "Почта (IMAP)"),
    ("notify", "Уведомления (SMTP)"),
    ("llm", "LLM и протокол"),
    ("asr", "ASR"),
    ("speaker", "Диаризация и голоса"),
    ("split", "Разделение встреч"),
    ("display", "Стенограмма"),
    ("storage", "Хранение и выгрузка"),
    ("core", "Ядро и watchdog"),
)


def _s(name: str, group: str, kind: str = "str", **kw) -> Spec:
    return Spec(name=name, group=group, kind=kind, **kw)


SPECS: tuple[Spec, ...] = (
    # --- почта ---------------------------------------------------------
    _s("MAIL_SCAN", "mail", "bool", label="Опрашивать почту",
       help="Включает разбор ICS-приглашений из ящика"),
    _s("MAIL_IMAP_HOST", "mail", label="IMAP-сервер",
       help="Пусто — используется SMTP_HOST"),
    _s("MAIL_IMAP_PORT", "mail", "int", label="Порт IMAP", minimum=1, maximum=65535,
       allow_empty=True, help="Пусто — 993 для ssl, иначе 143"),
    _s("MAIL_IMAP_SECURITY", "mail", "enum", label="Шифрование IMAP",
       choices=("ssl", "starttls", "none")),
    _s("MAIL_IMAP_USER", "mail", label="Учётка IMAP"),
    _s("MAIL_IMAP_PASSWORD", "mail", secret=True, label="Пароль IMAP"),
    _s("MAIL_IMAP_MAILBOX", "mail", label="Папка для опроса"),
    _s("MAIL_IMAP_SENDERS", "mail", label="Фильтр отправителей",
       help="Адреса целиком или домены вида @example.ru через запятую; "
            "пусто — никому не доверять"),
    _s("MAIL_TOPIC_MATCHES", "mail", "regex", label="Темы: создавать (MATCHES)",
       help="Regexp по теме встречи; пусто — не фильтровать. Непусто — "
            "создаём только совпавшее. Фильтры решают только импорт: "
            "обновления уже импортированной встречи они не глушат"),
    _s("MAIL_TOPIC_NOT_MATCHES", "mail", "regex", label="Темы: не создавать "
       "(NOT_MATCHES)",
       help="Regexp по теме встречи; пусто — ничего не исключать. Совпало — "
            "встреча не создаётся"),
    _s("MAIL_ROOM_MATCHES", "mail", "regex", label="Комнаты: создавать (MATCHES)",
       help="Regexp по комнате (LOCATION); пусто — не фильтровать. Непусто — "
            "создаём только совпавшее"),
    _s("MAIL_ROOM_NOT_MATCHES", "mail", "regex", label="Комнаты: не создавать "
       "(NOT_MATCHES)",
       help="Regexp по комнате (LOCATION); пусто — ничего не исключать. "
            "Совпало — встреча не создаётся"),
    _s("MAIL_POLL_MIN", "mail", "int", label="Интервал опроса, мин", minimum=1),
    _s("MAIL_INITIAL_DAYS", "mail", "int", label="Глубина первого скана, дней",
       minimum=0, help="0 — весь ящик (осторожно)"),
    _s("MAIL_MAX_PER_POLL", "mail", "int", label="Писем за один опрос", minimum=1),
    _s("MAIL_MARK_SEEN", "mail", "bool", label="Помечать письма прочитанными"),
    _s("MAIL_PAST_GRACE_MIN", "mail", "int", label="Не импортировать прошедшие, мин",
       minimum=0),

    # --- уведомления ---------------------------------------------------
    _s("SMTP_HOST", "notify", label="SMTP-сервер"),
    _s("SMTP_PORT", "notify", "int", label="Порт SMTP", minimum=1, maximum=65535),
    _s("SMTP_REQUIRE_TLS", "notify", "bool", label="Требовать STARTTLS"),
    _s("SMTP_SSL", "notify", "bool", label="Implicit TLS (SMTPS)",
       help="Шифрование с первого байта; порт 465 включает его автоматически"),
    _s("SMTP_ALLOW_PLAINTEXT", "notify", "bool", label="Разрешить AUTH без TLS",
       help="0 — при заданных SMTP_USER/SMTP_PASSWORD и отсутствии STARTTLS "
            "письмо не отправляется"),
    _s("SMTP_USER", "notify", label="Учётка SMTP"),
    _s("SMTP_PASSWORD", "notify", secret=True, label="Пароль SMTP"),
    _s("NOTIFY_EMAIL_TO", "notify", label="Получатели уведомлений",
       help="Адреса через запятую"),
    _s("NOTIFY_EMAIL_ADMIN", "notify", label="Копия администратору"),
    _s("NOTIFY_FROM", "notify", label="Отправитель"),
    _s("ALERT_COOLDOWN_MIN", "notify", "int", label="Cooldown алертов, мин",
       minimum=0),
    _s("NOTIFY_EVENTS", "notify", label="События и каналы",
       help="Формат: job_failed=email,protocol_ready=email"),
    _s("NOTIFY_MAX_ATTEMPTS", "notify", "int", label="Попыток отправки", minimum=1),
    _s("ALERT_DIGEST_CRON", "notify", "cron", label="Cron дайджеста",
       help="Пусто — дайджест выключен"),

    # --- LLM -----------------------------------------------------------
    _s("LLM_BASE_URL", "llm", label="Base URL",
       help="OpenAI-совместимый endpoint; пусто — LLM не настроен"),
    _s("LLM_API_KEY", "llm", secret=True, label="API-ключ"),
    _s("LLM_MODEL", "llm", label="Модель"),
    _s("LLM_MODEL_ALLOWLIST", "llm", label="Allowlist моделей",
       help="Через запятую; пусто — разрешены все"),
    _s("LLM_THINKING", "llm", "bool", label="Разрешить размышления модели"),
    _s("LLM_WINDOW_CHARS", "llm", "int", label="Окно стенограммы, символов",
       minimum=1000),
    _s("LLM_REQUEST_TIMEOUT_S", "llm", "float", label="Таймаут запроса, с",
       minimum=30),
    _s("LLM_MAX_TOKENS", "llm", "int", label="Потолок генерации, токенов",
       minimum=0, help="0 — не передавать max_tokens"),
    _s("LLM_JOB_BUDGET_S", "llm", "float", label="Бюджет протокола, с",
       minimum=120),
    _s("LLM_LOCK_WAIT_TIMEOUT_S", "llm", "float", label="Ожидание очереди LLM, с",
       minimum=0),
    _s("LLM_LOCK_LEASE_S", "llm", "int", label="Аренда LLM-замка, с", minimum=0),
    _s("LLM_LOCK_POLL_S", "llm", "float", label="Опрос LLM-замка, с",
       minimum=0.01),

    # --- AI-контроль браузера (web-bot) --------------------------------
    _s("UI_AI_FALLBACK", "llm", "bool",
       label="LLM-контроль кнопок в браузере (AI fallback)",
       help="Детерминированные правила остаются основными; LLM подключается "
            "при сбое поиска элемента или для визуальной проверки"),
    _s("UI_AI_VERIFY", "llm", "bool",
       label="Визуально проверять экраны (pre-join и вход)",
       help="Требует UI_AI_VISION=1; скриншоты уходят на LLM_BASE_URL"),
    _s("UI_AI_VISION", "llm", "bool",
       label="Передавать скриншоты vision-модели",
       help="Выключено — только DOM-кандидаты текстом (без скриншотов)"),
    _s("UI_AI_MODEL", "llm", label="Модель AI-контроля",
       allow_empty=True,
       help="Пусто — используется LLM_MODEL"),
    _s("UI_AI_VISION_MODEL", "llm", label="Vision-модель AI-контроля",
       allow_empty=True,
       help="Пусто — UI_AI_MODEL или LLM_MODEL"),
    _s("UI_AI_TIMEOUT_S", "llm", "float",
       label="Таймаут AI-решения, с", minimum=1, maximum=60),
    _s("UI_AI_MAX_ATTEMPTS", "llm", "int",
       label="Попыток AI-fallback на переход", minimum=0, maximum=10,
       help="0 — AI-fallback кликов выключен"),
    _s("UI_AI_MAX_IMAGES", "llm", "int",
       label="Скриншотов в одном запросе", minimum=0, maximum=8,
       help="Полный экран с рамками + увеличенные кропы кандидатов"),

    # --- ASR -----------------------------------------------------------
    _s("ASR_ENGINE", "asr", "enum", label="Движок ASR",
       choices=("gigastt", "faster-whisper")),
    _s("ASR_BASE_URL", "asr", label="Base URL ASR",
       help="Пусто — fallback faster-whisper"),
    _s("ASR_API_KEY", "asr", secret=True, label="API-ключ ASR"),
    _s("ASR_MODEL", "asr", label="Модель ASR", reload="restart_worker"),
    _s("ASR_MAX_UPLOAD_MB", "asr", "int", label="Максимум одного ASR-чанка, MB",
       minimum=1),
    _s("ASR_DEVICE", "asr", label="Устройство", reload="restart_worker",
       help="cpu или cuda:0"),
    _s("WHISPER_COMPUTE_TYPE", "asr", label="Compute type whisper",
       reload="restart_worker", help="Пусто — float16 на GPU, int8 на CPU"),
    _s("WHISPER_FALLBACK_MODEL", "asr", label="Fallback-модель whisper",
       reload="restart_worker"),
    _s("ASR_CHUNK_RETRIES", "asr", "int", label="Попыток ASR-чанка", minimum=1),
    _s("ASR_LOCAL_CHUNK_S", "asr", "float",
       label="Кусок локального whisper, с", minimum=30,
       help="Нарезка WAV для faster-whisper; меньше кусок — меньше пик RAM"),
    _s("ASR_TOTAL_BUDGET_S", "asr", "float", label="Бюджет транскрипции, с",
       minimum=60, help="Общий дедлайн на все чанки/повторы"),
    _s("HF_TOKEN", "asr", secret=True, label="HF token",
       aliases=("HUGGINGFACE_TOKEN",), reload="next_job"),

    # --- диаризация и голоса ------------------------------------------
    _s("DIARIZER", "speaker", label="Диаризатор", reload="restart_worker",
       help="off/none/energy — отключить pyannote"),
    _s("DIAR_MODEL", "speaker", label="Модель диаризации", reload="restart_worker",
       help="Пусто — авто (community-1 на pyannote 4.x, 3.1 на 3.x)"),
    _s("DIAR_ATTENDEES_HINT", "speaker", "bool",
       label="Подсказка числа спикеров по участникам",
       help="Передавать max_speakers из attendees_json (+2 запас); "
            "для комнат больше 14 участников не передаётся"),
    _s("DIAR_FP16", "speaker", "bool", label="FP16-диаризация на GPU",
       reload="restart_worker"),
    _s("DIAR_BATCH_SIZE", "speaker", "int", label="Batch диаризации",
       minimum=1, reload="restart_worker",
       help="На CPU обычно 4, на GPU 32"),
    _s("DIAR_SEG_STEP", "speaker", "float", label="Шаг segmentation, с",
       minimum=0, maximum=10, reload="restart_worker",
       help="0 — дефолт pyannote (1 с)"),
    _s("DIAR_WORD_SPLIT", "speaker", "bool", label="Пословная резка по говорящим"),
    _s("VAD", "speaker", label="VAD-движок",
       help="Пусто — silero; energy/off/rms — fallback"),
    _s("VAD_RETRY_SEC", "speaker", "float", label="Повтор загрузки VAD, с",
       minimum=0),
    _s("VAD_CHUNK_S", "speaker", "float", label="Кусок Silero VAD, с",
       minimum=30, help="Нарезка WAV для VAD; меньше кусок — меньше пик RAM"),
    _s("DIAR_RETRY_SEC", "speaker", "float", label="Повтор загрузки диаризации, с",
       minimum=0),
    _s("OVERLAP_MIN_COVERAGE", "speaker", "float", label="Порог смешанной речи",
       minimum=0, maximum=1),
    _s("ENROLL_MIN_RMS", "speaker", "float", label="Мин RMS при регистрации",
       minimum=0),
    _s("ENROLL_MIN_SNR_DB", "speaker", "float", label="Мин SNR при регистрации, dB"),
    _s("SPEAKER_T_CONFIRM", "speaker", "float", label="Порог подтверждения голоса",
       minimum=0, maximum=1),
    _s("SPEAKER_T_HINT", "speaker", "float", label="Порог подсказки голоса",
       minimum=0, maximum=1),
    _s("SPEAKER_MARGIN", "speaker", "float", label="Отрыв от второго кандидата",
       minimum=0, maximum=1,
       help="Меньше отрыва — hint вместо auto (0 — выключить)"),
    _s("EMBEDDING_MODEL", "speaker", label="Модель voiceprint-эмбеддингов",
       reload="restart_worker",
       help="Смена модели требует пересборки эталонов профилей"),
    _s("SPEAKER_REMATCH_PENDING", "speaker", "bool",
       label="Перематчивать уточнения после enroll",
       help="Фоновый rematch встреч с pending после нового эталона"),
    _s("SPEAKER_REMATCH_LIMIT", "speaker", "int",
       label="Лимит встреч за rematch", minimum=1),
    _s("VOICE_AUTO_REPAIR", "speaker", "bool",
       label="Авто-пересборка несовместимых эталонов",
       help="Maintenance сам ставит repair профилей с легаси/чужой моделью; "
            "профили без живых источников (записи удалены) не повторяются"),
    _s("VOICE_REPAIR_RETRY_HOURS", "speaker", "float",
       label="Пауза между авто-ремонтами, ч", minimum=0),
    _s("EMBED_MIN_S", "speaker", "float", label="Мин длительность эмбеддинга, с",
       minimum=0),
    _s("PHRASE_VERIFY", "speaker", "bool", label="Перепроверка фраз"),
    _s("PHRASE_VERIFY_MIN_S", "speaker", "float", label="Мин фраза для проверки, с",
       minimum=0),
    _s("PHRASE_KEEP_COS", "speaker", "float", label="Порог удержания фразы",
       minimum=0, maximum=1),
    _s("PHRASE_MATCH_COS", "speaker", "float", label="Порог переноса фразы",
       minimum=0, maximum=1),
    _s("PHRASE_NEW_COS", "speaker", "float", label="Порог создания нового кластера фразы",
       minimum=0, maximum=1),
    _s("REVIEW_TIMEOUT_HOURS", "speaker", "int", label="Таймаут уточнений, ч",
       minimum=0),
    _s("REVIEW_REMINDER_HOURS", "speaker", "float",
       label="Напоминание до тайм-аута, ч", minimum=0,
       help="0 — не присылать напоминание о pending-уточнениях"),
    _s("CONFIRM_END_TTL_HOURS", "speaker", "float", label="Срок ссылки «Завершить», ч",
       minimum=0, help="0 — без срока действия"),

    # --- разделение встреч --------------------------------------------
    _s("SPLIT_MEETINGS", "split", "bool", label="Разделять записи на встречи"),
    _s("SPLIT_MIN_MINUTES", "split", "float", label="Мин длина части, мин",
       minimum=0),
    _s("SPLIT_MIN_CONFIDENCE", "split", "float", label="Мин уверенность границы",
       minimum=0, maximum=1),
    _s("SPLIT_WINDOW_CHARS", "split", "int", label="Окно детекции, символов",
       minimum=1000),
    _s("SPLIT_SILENCE_GAP_S", "split", "float", label="Окно тишины у границы, с",
       minimum=0),

    # --- стенограмма ---------------------------------------------------
    _s("COALESCE_MAX_GAP_S", "display", "float", label="Склеивать реплики с зазором, с",
       minimum=0),
    _s("COALESCE_SPLIT_TURNS", "display", "bool", label="Резать реплики по turns"),
    _s("COALESCE_PART_MIN_COVERAGE", "display", "float",
       label="Порог отделения чужой части", minimum=0, maximum=1),

    # --- хранение и выгрузка -------------------------------------------
    _s("RETENTION_DAYS", "storage", "int", label="Хранить записи, дней", minimum=0,
       help="0 — не удалять"),
    _s("UPLOAD_MAX_GB", "storage", "float", label="Максимум загружаемого файла, GB",
       minimum=1),
    _s("UPLOAD_CHUNK_MB", "storage", "int", label="Chunk загрузки, MB", minimum=1),
    _s("KEEP_UPLOADED_SOURCE", "storage", "bool", label="Хранить исходник архива"),
    _s("EXPORT_DIR", "storage", label="Каталог выгрузки",
       help="Пусто — выгрузка выключена"),
    _s("EXPORT_RETRY_DAYS", "storage", "float", label="Окно ретраев выгрузки, дней",
       minimum=0),
    _s("EXPORT_TRIM_SILENCE", "storage", "bool", label="Обрезать тишину в выгрузке"),
    _s("EXPORT_TRIM_PAD_S", "storage", "float", label="Запас тишины, с", minimum=0),
    _s("EXPORT_TRIM_NOISE_DB", "storage", "float", label="Порог тишины, dBFS"),
    _s("EXPORT_TRIM_MIN_S", "storage", "float", label="Мин оставляемая часть, с",
       minimum=0),
    _s("EXPORT_SPLIT_AUDIO", "storage", "bool",
       label="Выгружать звук разделённых встреч",
       help="Выкл. — один файл исходной записи, без аудио дочерних встреч"),
    _s("SAMPLE_MAX_MB", "storage", "float", label="Максимум голосового образца, MB",
       minimum=1),

    # --- ядро ----------------------------------------------------------
    _s("MNEMA_PUBLIC_URL", "core", label="Публичный URL",
       help="Используется в ссылках писем"),
    _s("MAX_REQUEST_MB", "core", "int", label="Потолок запроса, MB", minimum=1),
    _s("FFMPEG_TIMEOUT_S", "core", "float", label="Таймаут ffmpeg, с", minimum=1),
    _s("DECODE_GUARD_S", "core", "float", label="Лимит полного PCM-декода, с",
       minimum=0, help="0 — без лимита"),
    _s("ROOM_BUSY_GATE", "core", "bool", label="Не запускать занятую комнату"),
    _s("QUEUE_CACHE_TTL_S", "core", "float", label="Кэш режима очереди, с",
       minimum=0),
    _s("LAUNCH_PUSH_RETRIES", "core", "int", label="Попыток launch, минимум",
       minimum=0),
    _s("PROCESSING_STALL_MIN", "core", "int", label="Зависание processing, мин",
       minimum=0),
    _s("PROCESSING_MAX_REQUEUES", "core", "int", label="Перестановок processing",
       minimum=0),
    _s("STALLED_RECORDING_MIN", "core", "int", label="Зависание recording, мин",
       minimum=0),
    _s("LAUNCHING_STALL_MIN", "core", "float", label="Зависание launching, мин",
       minimum=0),
    _s("LAUNCH_MAX_LATE_MIN", "core", "float",
       label="Не запускать просроченные, мин", minimum=0,
       help="Встреча старше окна не запускается после простоя/рестарта"),
    _s("UPLOAD_CONCURRENT_RESERVE", "core", "int", label="Запас места под загрузки",
       minimum=0),
    _s("UPLOAD_MAX_CONCURRENT", "core", "int", label="Одновременных загрузок",
       minimum=1),
    _s("BOT_PREJOIN_SECONDS", "core", "int", label="Вход за N секунд до старта",
       minimum=0, reload="restart_web_bot",
       help="Планировщик берёт сразу, web-bot — после рестарта"),
    _s("SESSION_HEALTHCRON", "core", "cron", label="Cron проверки Zoom-сессии",
       help="Пусто — проверка выключена"),
)

SPEC_INDEX: dict[str, Spec] = {s.name: s for s in SPECS}
if len(SPEC_INDEX) != len(SPECS):
    raise RuntimeError("settings: duplicate spec names")

_missing = [s.name for s in SPECS if s.name not in KEY_INDEX]
if _missing:
    raise RuntimeError(f"settings: keys missing in registry: {_missing}")


class SettingsError(ValueError):
    """Ошибка валидации/применения настроек; detail — список {key, error}."""

    def __init__(self, errors: list[dict[str, str]]):
        self.errors = errors
        super().__init__("; ".join(f"{e['key']}: {e['error']}" for e in errors))


def clear_cache() -> None:
    global _overlay_cache
    _overlay_cache = None


def refresh() -> dict[str, str]:
    """Читает UI-перекрытие из БД. Вызывается на границе запроса/задачи, а не
    из get(): внутри чужой транзакции вложенная сессия недопустима."""
    global _overlay_cache
    data: dict[str, str] = {}
    try:
        with get_session() as s:
            for row in s.scalars(select(AppSetting)).all():
                data[row.key] = row.value
    except Exception:  # noqa: BLE001 — нет таблицы/БД: работаем на env
        import logging
        logging.getLogger("mnema.settings").warning(
            "settings: DB overlay read failed; keeping last known values",
            exc_info=True)
        if _overlay_cache is not None:
            return _overlay_cache[1]
        data = {}
    _overlay_cache = (time.monotonic(), data)
    return data


def refresh_if_stale(ttl: float = CACHE_TTL_S) -> None:
    if _overlay_cache is None or time.monotonic() - _overlay_cache[0] > ttl:
        refresh()


def _overlay() -> dict[str, str]:
    return _overlay_cache[1] if _overlay_cache is not None else {}


def _registry_default(name: str) -> str:
    key = KEY_INDEX.get(name)
    return key.default if key and key.default is not None else ""


def effective(name: str) -> tuple[str, str]:
    """(значение, источник): ui | env | default. Секреты — из app_secrets."""
    spec = SPEC_INDEX.get(name)
    if spec and spec.secret:
        value = app_secrets.get_secret(name)
        if value is not None:
            return value, "ui"
        for alias in spec.aliases:
            if os.environ.get(alias):
                return os.environ[alias], "env"
        if name in os.environ:
            return os.environ[name], "env"
        return _registry_default(name), "default"

    overlay = _overlay()
    if name in overlay:
        return overlay[name], "ui"
    if name in os.environ:
        return os.environ[name], "env"
    return _registry_default(name), "default"


def get(name: str, default: str | None = None) -> str:
    """Совместимо с os.environ.get.

    Явный default сохраняет старое поведение модуля для контекстных ключей
    (например, DIAR_BATCH_SIZE: 4 на CPU / 32 на GPU). Без default берётся
    значение реестра — для ключей, где реестр является SSOT.
    """
    value, source = effective(name)
    if source == "default" and default is not None:
        return default
    return value


def get_int(name: str, default: int = 0) -> int:
    try:
        return int(float(get(name, str(default)) or default))
    except (TypeError, ValueError):
        return default


def get_float(name: str, default: float = 0.0) -> float:
    try:
        return float(get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def get_bool(name: str, default: bool = False) -> bool:
    # Семантика закреплена тестами (adc9960): "1/true/yes/on" = in,
    # "0/false/no/off/ПУСТО" = out; unset -> default (см. get/effective).
    raw = get(name, "1" if default else "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


# --------------------------------------------------------------- validation

_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off", ""}


def normalize(spec: Spec, raw: str) -> str:
    """Проверяет и нормализует значение. Бросает ValueError с текстом."""
    value = "" if raw is None else str(raw)
    if spec.kind == "str":
        if len(value) > 8192:
            raise ValueError("слишком длинное значение")
        if spec.name in KEY_INDEX and KEY_INDEX[spec.name].klass == REQUIRED \
                and not value.strip():
            raise ValueError("обязательный ключ не может быть пустым")
        return value
    if spec.kind == "bool":
        low = value.strip().lower()
        if low in _BOOL_TRUE:
            return "1"
        if low in _BOOL_FALSE:
            return "0"
        raise ValueError("ожидается 1/0, true/false, yes/no, on/off")
    if spec.kind == "int":
        if not value.strip() and spec.allow_empty:
            return ""
        try:
            number = int(value.strip())
        except (TypeError, ValueError):
            raise ValueError("ожидается целое число") from None
        _check_bounds(spec, number)
        return str(number)
    if spec.kind == "float":
        if not value.strip() and spec.allow_empty:
            return ""
        try:
            number = float(value.strip().replace(",", "."))
        except (TypeError, ValueError):
            raise ValueError("ожидается число") from None
        _check_bounds(spec, number)
        return str(number)
    if spec.kind == "enum":
        low = value.strip().lower()
        choices = {c.lower(): c for c in spec.choices}
        if low not in choices:
            raise ValueError("допустимо: " + ", ".join(spec.choices))
        return choices[low]
    if spec.kind == "cron":
        cron = value.strip()
        if not cron:
            return ""
        try:
            from apscheduler.triggers.cron import CronTrigger
            CronTrigger.from_crontab(cron)
        except Exception:  # noqa: BLE001
            raise ValueError("некорректный cron (5 полей)") from None
        return cron
    if spec.kind == "regex":
        pattern = value.strip()
        if not pattern:
            return ""
        try:
            re.compile(pattern)
        except re.error as e:
            raise ValueError(f"некорректный regexp: {e}") from None
        return pattern
    raise ValueError(f"неизвестный тип {spec.kind}")


def _check_bounds(spec: Spec, number: float) -> None:
    if spec.minimum is not None and number < spec.minimum:
        raise ValueError(f"минимум {spec.minimum:g}")
    if spec.maximum is not None and number > spec.maximum:
        raise ValueError(f"максимум {spec.maximum:g}")


def _mask(value: str | None, secret: bool) -> str | None:
    if value is None:
        return None
    return "***" if secret else value[:2000]


def _audit(s, key: str, old: str | None, new: str | None,
           actor: str, secret: bool) -> SettingsAudit:
    row = SettingsAudit(key=key, old_value=_mask(old, secret),
                        new_value=_mask(new, secret), actor=actor or "",
                        ts=dt.datetime.now(dt.timezone.utc))
    s.add(row)
    return row


def _snapshot(row: AppSetting | None) -> dict | None:
    if row is None:
        return None
    return {"value": row.value, "updated_by": row.updated_by,
            "updated_ts": row.updated_ts}


def _restore_settings(s, snapshots: dict[str, dict | None],
                      audits: list[SettingsAudit]) -> None:
    """Откат уже закоммиченных настроек, если запись секретов сорвалась.

    Настройки и секреты живут в двух хранилищах: без компенсации сбой
    os.replace оставил бы БД с новыми значениями, а файл секретов — со старыми.
    """
    try:
        s.rollback()
    except Exception:  # noqa: BLE001 — сессия могла упасть на commit
        pass
    try:
        for name, snap in snapshots.items():
            row = s.get(AppSetting, name)
            if snap is None:
                if row is not None:
                    s.delete(row)
            elif row is None:
                s.add(AppSetting(key=name, **snap))
            else:
                row.value = snap["value"]
                row.updated_by = snap["updated_by"]
                row.updated_ts = snap["updated_ts"]
        for audit in audits:
            s.delete(audit)
        s.commit()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "настройки: не удалось откатить изменения в БД после сбоя "
            "записи секретов; проверьте значения вручную") from exc


# Смена хоста внешнего сервиса не должна переиспользовать сохранённый
# секрет: иначе settings-write превращается в эксфильтрацию (сменить URL на
# свой и заставить probe/mail-test отправить туда старый ключ/пароль).
# key -> секрет(ы), которые нужно обновить/очистить вместе с хостом.
_HOST_SECRETS: dict[str, tuple[str, ...]] = {
    "LLM_BASE_URL": ("LLM_API_KEY",),
    "ASR_BASE_URL": ("ASR_API_KEY",),
    "MAIL_IMAP_HOST": ("MAIL_IMAP_PASSWORD",),
}


def _host_secret_errors(normalized: dict[str, str],
                        secrets: dict[str, str],
                        clear: list[str]) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    checks: list[tuple[str, tuple[str, ...]]] = list(_HOST_SECRETS.items())
    # SMTP_HOST — fallback-хост для IMAP, если MAIL_IMAP_HOST пуст.
    if not effective("MAIL_IMAP_HOST")[0].strip():
        checks.append(("SMTP_HOST", ("SMTP_PASSWORD", "MAIL_IMAP_PASSWORD")))
    else:
        checks.append(("SMTP_HOST", ("SMTP_PASSWORD",)))
    for host_key, secret_keys in checks:
        if host_key not in normalized:
            continue
        new_host = normalized[host_key].strip()
        if not new_host or new_host == effective(host_key)[0].strip():
            continue
        for secret_key in secret_keys:
            new_secret = secrets.get(secret_key)
            new_ok = new_secret is not None and str(new_secret).strip()
            # Секрет из .env нельзя «очистить» через UI: после удаления
            # UI-значения effective() снова возьмёт env. Поэтому смена хоста
            # без нового непустого секрета при env-секрете запрещена.
            if os.environ.get(secret_key, "").strip() and not new_ok:
                errors.append({
                    "key": host_key,
                    "error": (f"{secret_key} задан в .env; смените хост "
                              f"в .env вместе с секретом или передайте новый "
                              f"{secret_key} через UI"),
                })
                continue
            if not effective(secret_key)[0]:
                continue
            if new_ok or secret_key in clear:
                continue
            errors.append({
                "key": host_key,
                "error": (f"хост изменён без нового {secret_key}: передайте "
                          f"секрет заново или очистите его, иначе сохранённый "
                          f"секрет уйдёт на новый хост"),
            })
    return errors


def apply(values: dict[str, str] | None = None,
          secrets: dict[str, str] | None = None,
          clear_secrets: list[str] | None = None,
          actor: str = "") -> list[str]:
    """Атомарно (по валидации) применяет изменения. Возвращает имена ключей."""
    values = dict(values or {})
    secrets = dict(secrets or {})
    clear = list(clear_secrets or [])
    errors: list[dict[str, str]] = []
    normalized: dict[str, str] = {}

    for name, raw in values.items():
        spec = SPEC_INDEX.get(name)
        if spec is None:
            errors.append({"key": name, "error": "ключ не управляется из UI"})
            continue
        if spec.secret:
            errors.append({"key": name, "error": "секрет передавайте в secrets"})
            continue
        try:
            normalized[name] = normalize(spec, raw)
        except ValueError as e:
            errors.append({"key": name, "error": str(e)})
    for name, raw in secrets.items():
        spec = SPEC_INDEX.get(name)
        if spec is None or not spec.secret:
            errors.append({"key": name, "error": "ключ не является секретом UI"})
            continue
        if raw is not None and len(str(raw)) > 8192:
            errors.append({"key": name, "error": "слишком длинное значение"})
    for name in clear:
        spec = SPEC_INDEX.get(name)
        if spec is None or not spec.secret:
            errors.append({"key": name, "error": "ключ не является секретом UI"})
    errors.extend(_host_secret_errors(normalized, secrets, clear))
    if errors:
        raise SettingsError(errors)

    updated: list[str] = []
    if not normalized and not secrets and not clear:
        return updated

    # Старые значения читаем до write-сессии: после upsert effective() вернул
    # бы уже новое значение, а аудит должен хранить прежнее.
    changed = list(dict.fromkeys([*secrets, *clear, *normalized]))
    old_values = {name: effective(name)[0] for name in changed}

    with get_session() as s:
        snapshots = {name: _snapshot(s.get(AppSetting, name))
                     for name in normalized}
        audits: list[SettingsAudit] = []
        # Секреты — в файл (не в БД). Сначала только staging: рабочий файл
        # подменяется после успешного commit БД, иначе сбой БД оставил бы
        # заменённые секреты при неизменённых настройках.
        with (app_secrets.edit() if (secrets or clear)
              else nullcontext()) as tx:
            if tx is not None:
                for name, raw in secrets.items():
                    if raw is None or str(raw) == "":
                        tx.data.pop(name, None)
                    else:
                        tx.data[name] = str(raw)
                for name in clear:
                    tx.data.pop(name, None)
                tx.stage()

            for name, raw in secrets.items():
                old = old_values[name]
                changed_now = raw is not None and str(raw) != ""
                audits.append(_audit(s, name, old,
                                     "***" if changed_now else None,
                                     actor, secret=True))
                updated.append(name)
            for name in clear:
                old = old_values[name]
                audits.append(_audit(s, name, old, None, actor, secret=True))
                updated.append(name)

            for name, new in normalized.items():
                old = old_values[name]
                row = s.get(AppSetting, name)
                if row is None:
                    s.add(AppSetting(key=name, value=new,
                                     updated_by=actor or "",
                                     updated_ts=dt.datetime.now(dt.timezone.utc)))
                else:
                    row.value = new
                    row.updated_by = actor or ""
                    row.updated_ts = dt.datetime.now(dt.timezone.utc)
                audits.append(_audit(s, name, old, new, actor, secret=False))
                updated.append(name)

            s.commit()
            if tx is not None:
                try:
                    tx.commit()
                except Exception as exc:  # noqa: BLE001
                    _restore_settings(s, snapshots, audits)
                    raise RuntimeError(
                        "настройки не применены: не удалось записать "
                        "секреты; изменения в БД откатаны") from exc
    refresh()
    return updated


def reset(names: list[str], actor: str = "") -> list[str]:
    """Удаляет UI-перекрытие: значение снова берётся из env/реестра."""
    errors = []
    for name in names:
        spec = SPEC_INDEX.get(name)
        if spec is None:
            errors.append({"key": name, "error": "ключ не управляется из UI"})
    if errors:
        raise SettingsError(errors)
    removed: list[str] = []
    old_values = {name: effective(name)[0] for name in names}
    has_secrets = any(SPEC_INDEX[name].secret for name in names)
    with get_session() as s:
        snapshots = {name: _snapshot(s.get(AppSetting, name))
                     for name in names if not SPEC_INDEX[name].secret}
        audits: list[SettingsAudit] = []
        with (app_secrets.edit() if has_secrets else nullcontext()) as tx:
            if tx is not None:
                for name in names:
                    if SPEC_INDEX[name].secret:
                        tx.data.pop(name, None)
                tx.stage()

            for name in names:
                spec = SPEC_INDEX[name]
                old = old_values[name]
                if not spec.secret:
                    row = s.get(AppSetting, name)
                    if row is not None:
                        s.delete(row)
                audits.append(_audit(s, name, old, None, actor,
                                     secret=spec.secret))
                removed.append(name)

            s.commit()
            if tx is not None:
                try:
                    tx.commit()
                except Exception as exc:  # noqa: BLE001
                    _restore_settings(s, snapshots, audits)
                    raise RuntimeError(
                        "настройка не сброшена: не удалось записать "
                        "секреты; изменения в БД откатаны") from exc
    refresh()
    return removed


def _spec_help(spec: Spec) -> str:
    if spec.help:
        return spec.help
    key = KEY_INDEX.get(spec.name)
    if not key:
        return ""
    bits = [key.when, key.if_empty]
    return "; ".join(b for b in bits if b)


def describe() -> dict:
    """Данные для API/UI: группы и ключи без раскрытия секретов."""
    refresh_if_stale()
    groups: list[dict] = []
    by_group: dict[str, list[dict]] = {}
    for spec in SPECS:
        value, source = effective(spec.name)
        has_value = bool(value)
        item = {
            "name": spec.name,
            "label": spec.label or spec.name,
            "kind": spec.kind,
            "reload": spec.reload,
            "secret": spec.secret,
            "source": source,
            "has_value": has_value,
            "value": None if spec.secret else value,
            "default": _registry_default(spec.name),
            "help": _spec_help(spec),
            "min": spec.minimum,
            "max": spec.maximum,
            "choices": list(spec.choices),
            "editable": True,
        }
        by_group.setdefault(spec.group, []).append(item)
    for group_id, title in GROUPS:
        groups.append({"id": group_id, "title": title,
                       "keys": by_group.get(group_id, [])})
    return {"groups": groups, "count": len(SPECS)}
