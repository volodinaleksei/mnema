"""Render HTML/text-альтернатив писем уведомлений (русские, Outlook-совместимые).

Стиль — карточка max-width 600px на таблицах с inline-стилями: цветная шапка
статуса, таблица полей, подвал «Автоматическое уведомление системы Mnema».
Шаблоны встроены строками (Jinja2 DictLoader): к путям файлов контейнеров не
привязываемся. autoescape ON.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re

from jinja2 import DictLoader, Environment
from markupsafe import Markup

FOOTER = "Автоматическое уведомление системы Mnema"

#: http(s)-адрес в тексте письма -> ссылка (Outlook plain-URL не линкует)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")

#: Категории сбоев: у прежнего единственного шаблона («не удалось
#: подключиться — запись не началась») вводный абзац врал для сбоев
#: обработки УЖЕ записанной встречи (job 86). Заголовок/вступление/цвет
#: выбираются по категории fail_reason.
FAIL_CATEGORIES = {
    "join": {
        "color": "#c0392b",
        "subject": "Не удалось подключиться",
        "title": "Не удалось подключиться к совещанию",
        "intro": "Mnema не смогла подключиться к совещанию — запись не началась.",
    },
    "lost": {
        "color": "#c0392b",
        "subject": "Запись потеряна",
        "title": "Аудиозапись совещания потеряна",
        "intro": "Совещание началось, но аудио записи не дошло до обработки — "
                 "протокол не сформирован.",
    },
    "processing": {
        "color": "#c0392b",
        "subject": "Не удалось обработать запись",
        "title": "Ошибка обработки записанного совещания",
        "intro": "Mnema записала совещание, но не смогла его обработать — "
                 "протокол не сформирован.",
    },
    "upload": {
        "color": "#c0392b",
        "subject": "Не удалось загрузить запись",
        "title": "Ошибка загрузки архивной записи",
        "intro": "Mnema не смогла принять или обработать загруженный архив — "
                 "протокол не сформирован.",
    },
    "silent": {
        "color": "#e67e22",
        "subject": "Совещание без речи",
        "title": "В совещании никто не говорил",
        "intro": "Mnema записала совещание, но ни одной реплики не распознано "
                 "— встреча прошла молча.",
    },
}

#: fail_reason -> категория; неизвестный код = join (запись не начиналась)
FAIL_CATEGORY = {
    "silent_meeting": "silent",
    "recording_lost": "lost", "page_crash": "lost", "no_output": "lost",
    "salvage_error": "lost",
    "asr_error": "processing", "speaker_error": "processing",
    "split_error": "processing", "llm_invalid_json": "processing",
    "stalled_processing": "processing", "processing_error": "processing",
    "upload_failed": "upload",
}

#: Известные коды fail_reason -> русская причина (сырой код в письме/панели
#: показывать нельзя — job 86 показывал «processing_error (processing_error)»).
FAIL_REASON_RU = {
    "zoom_requires_rtms": "Хозяин встречи разрешает вход только из приложения "
                          "(вход из браузера заблокирован)",
    "auth_session_missing": "Сессия Zoom в профиле web-bot истекла — "
                            "нужен повторный вход",
    "waiting_room_stuck": "Хозяин не впустил в зал ожидания",
    "not_started": "Встреча не началась к дедлайну входа",
    "wrong_password": "Zoom отклонил пароль встречи "
                      "(passcode неверный или не передан)",
    "page_crash": "Страница или браузер упали во время записи",
    "launch_failed": "Не удалось подтвердить запуск: API не принял статус "
                     "launching за отведённое окно повторов (web-bot не "
                     "начал запись, чтобы не писать вслепую)",
    "launch_timeout": "Вход в Zoom не подтвердился за отведённое окно "
                      "повторов",
    "launch_missed": "Встреча не запущена: время старта вышло, пока сервис "
                     "был недоступен",
    "timeout": "Тайм-аут входа / недоступность Zoom",
    "cancelled": "Запись остановлена вручную",
    "silent_meeting": "В совещании не прозвучало ни одной реплики — полная "
                      "тишина",
    "asr_error": "ASR не расшифровал речь: стенограмма пуста или недоступна",
    "speaker_error": "Не удалось определить говорящих (диаризация)",
    "split_error": "Не удалось разделить запись на отдельные встречи",
    "processing_error": "Внутренняя ошибка обработки — детали в журнале "
                        "задачи",
    "llm_invalid_json": "LLM вернул некорректный JSON протокола",
    "recording_lost": "Аудиозапись потеряна: на диске нет ни сырых сегментов, "
                      "ни финального файла (web-bot не успел записать)",
    "no_output": "Итоговый аудиофайл не собран: запись пуста или повреждена",
    "salvage_error": "Не удалось восстановить запись из сырых сегментов",
    "room_busy": "Комната занята: в этом же Zoom-ID уже идёт запись другой "
                 "встречи (второй агент в созвон не заходит)",
    "stalled_processing": "Обработка встречи зависла и не завершилась "
                          "за отведённое время",
    "llm_screen_mismatch": "LLM/VLM не подтвердил по скриншоту окно "
                           "идущей встречи Zoom после входа",
    "profile_copy_failed": "Не удалось подготовить профиль браузера web-bot",
    "meta_unavailable": "Мета встречи недоступна: web-bot не получил данные "
                        "встречи из API",
    "upload_failed": "Файл архивной записи не принят (загрузка не удалась)",
}

RECOMMENDED_ACTION = {
    "zoom_requires_rtms": "попросите администратора аккаунта-хозяина разрешить "
                          "вход из браузера (не только из приложения)",
    "auth_session_missing": "перелогиньте Zoom-сессию в профиле web-bot "
                            "(headful login) — под угрозой все будущие встречи",
    "waiting_room_stuck": "договоритесь с хозяином о ручном впуске или "
                          "автопропуске из зала ожидания",
    "not_started": "проверьте ссылку и время начала встречи",
    "wrong_password": "укажите корректный passcode в задаче или в приглашении "
                      "и перезапустите запись",
    "page_crash": "проверьте логи контейнера web-bot",
    "launch_failed": "проверьте доступность api (рестарт/перегрузка/прокси), "
                     "затем перезапустите запись встречи из панели",
    "launch_timeout": "проверьте ссылку встречи и доступность Zoom, затем "
                      "перезапустите запись",
    "launch_missed": "перезапустите запись вручную, если совещание ещё идёт",
    "timeout": "проверьте сетевую доступность Zoom",
    "cancelled": "если встреча ещё нужна — запустите запись заново из панели",
    "silent_meeting": "проверьте, проводилось ли совещание и включены ли "
                      "микрофоны участников — записывать было нечего",
    "asr_error": "проверьте доступность ASR-сервиса (ASR_BASE_URL) и "
                 "перезапустите обработку задачи",
    "speaker_error": "перезапустите обработку встречи; если повторяется — "
                     "смотрите логи worker (диаризация/pyannote)",
    "split_error": "разметьте границу встреч вручную или перезапустите "
                   "обработку",
    "processing_error": "смотрите журнал задачи в панели Mnema; при "
                        "необходимости перезапустите обработку",
    "recording_lost": "проверьте логи web-bot и доступность Zoom; если "
                      "совещание ещё идёт — перезапустите запись вручную",
    "llm_invalid_json": "перезапустите обработку; если повторяется — проверьте "
                        "LLM-сервис",
    "stalled_processing": "повторите обработку встречи (перезапуск задачи) — "
                          "если повторяется, проверьте доступность ASR/LLM-сервисов",
    "llm_screen_mismatch": "Проверьте настройки UI_AI/LLM/vision и логи "
                           "web-bot; при нестабильной проверке отключите "
                           "UI_AI_VERIFY или включите только проверенный VLM",
    "room_busy": "предыдущая запись в этой комнате ещё идёт (бот ждёт тишину). "
                 "Дождитесь её завершения и перезапустите встречу, либо "
                 "завершите предыдущую вручную, если созвон на самом деле кончился",
    "no_output": "проверьте логи web-bot: аудио не было записано",
    "salvage_error": "проверьте логи web-bot; при живой встрече перезапустите "
                     "запись вручную",
    "profile_copy_failed": "проверьте каталог профилей Zoom, права на volume "
                           "и логи web-bot",
    "meta_unavailable": "проверьте доступность API из web-bot (API_URL) и "
                        "перезапустите встречу",
    "upload_failed": "перезалейте файл записи",
}


def failure_category(code: str | None) -> str:
    """Категория сбоя по коду причины; неизвестный код — join."""
    return FAIL_CATEGORY.get(code or "", "join")


def failure_copy(code: str | None) -> dict:
    """Цвет/заголовок/вступление/тема для карточки сбоя."""
    return FAIL_CATEGORIES[failure_category(code)]

_MACROS = """
{% macro page(color, title) -%}
<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mnema: {{ title }}</title>
</head>
<body style="margin:0;padding:0;background-color:#eef1f5;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background-color:#eef1f5;padding:24px 12px;">
<tr><td align="center">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="600" style="max-width:600px;width:100%;background-color:#ffffff;border-radius:8px;overflow:hidden;font-family:Arial,Helvetica,sans-serif;">
<tr><td style="background-color:{{ color }};padding:20px 28px;">
<div style="color:#ffffff;font-size:12px;letter-spacing:1px;text-transform:uppercase;">Mnema</div>
<div style="color:#ffffff;font-size:18px;font-weight:bold;margin-top:4px;">{{ title }}</div>
</td></tr>
<tr><td style="padding:24px 28px;color:#2c3e50;font-size:14px;line-height:1.55;">
{{ caller() }}
</td></tr>
<tr><td style="padding:16px 28px;border-top:1px solid #e5e9ef;color:#8a95a5;font-size:12px;">""" + FOOTER + """</td></tr>
</table>
</td></tr>
</table>
</body>
</html>
{%- endmacro %}

{% macro fields(rows) -%}
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
{% for label, value in rows %}<tr>
<td style="padding:5px 14px 5px 0;color:#8a95a5;font-size:13px;white-space:nowrap;vertical-align:top;">{{ label }}</td>
<td style="padding:5px 0;color:#2c3e50;font-size:14px;">{{ value }}</td>
</tr>
{% endfor %}</table>
{%- endmacro %}

{% macro button_cell(label, url, color) -%}
<td align="center" bgcolor="{{ color }}" style="border-radius:6px;">
<!--[if mso]><a href="{{ url }}" style="text-decoration:none;"><![endif]-->
<a href="{{ url }}" style="display:inline-block;background-color:{{ color }};color:#ffffff;font-family:Arial,Helvetica,sans-serif;font-size:14px;font-weight:bold;text-decoration:none;padding:12px 24px;border-radius:6px;mso-padding-alt:0;" bgcolor="{{ color }}">{{ label }}</a>
<!--[if mso]></a><![endif]-->
</td>
{%- endmacro %}

{% macro button(label, url, color='#2e6fd8') -%}
{% if url %}<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:18px;">
<tr>{{ button_cell(label, url, color) }}</tr>
</table>{% endif %}
{%- endmacro %}

{% macro button_row(items) -%}
{% set shown = [] %}
{% for it in items %}{% if it[1] %}{% set _ = shown.append(it) %}{% endif %}{% endfor %}
{% if shown %}<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:24px;">
<tr>
{% for label, url, color in shown %}{{ button_cell(label, url, color) }}{% if not loop.last %}<td style="width:12px;font-size:0;line-height:0;">&nbsp;</td>{% endif %}{% endfor %}
</tr>
</table>{% endif %}
{%- endmacro %}
"""

_JOB_FAILED_HTML = """
{% from "_macros.html" import page, fields, button_row %}
{% call page(color, title) %}
<p style="margin:0 0 14px;">{{ intro }}</p>
{{ fields(rows) }}
<div style="margin-top:18px;background-color:#fdf3f2;border:1px solid #f0c8c4;border-radius:6px;padding:12px 14px;color:#2c3e50;">
<span style="color:#c0392b;font-weight:bold;">Рекомендуемое действие:</span> {{ action }}
</div>
{{ button_row([
  ('Открыть задачу', job_url, '#2e6fd8'),
  ('Посмотреть экран совещания (noVNC)', vnc_url, '#c0392b')
]) }}
{% if screenshot_ok %}
<div style="margin-top:20px;">
<div style="color:#8a95a5;font-size:12px;margin-bottom:6px;">Скриншот страницы в момент сбоя:</div>
<img src="cid:failure_screenshot" alt="Скриншот страницы в момент сбоя" width="544" style="max-width:100%;border:1px solid #d8dee7;border-radius:6px;display:block;">
</div>
{% endif %}
{% endcall %}
"""

_JOB_FAILED_TXT = """Mnema: {{ title }}.

Встреча: {{ topic }}
meeting_id: {{ meeting_id }}
Время попытки: {{ attempted_ts }}
Причина отказа: {{ reason_ru }} ({{ code }})
Попыток: {{ attempts }}
Рекомендуемое действие: {{ action }}
Задача: {{ job_id }}
Ссылка: {{ job_url }}{% if vnc_url %}
Экран совещания (noVNC): {{ vnc_url }}{% endif %}{% if screenshot_ok %}
Скриншот страницы в момент сбоя — во вложении.{% endif %}
"""

_PROTOCOL_READY_HTML = """
{% from "_macros.html" import page, fields, button_row %}
{% call page('#27ae60', 'Протокол готов') %}
<p style="margin:0 0 18px;">Mnema записала совещание и сформировала протокол.</p>
{{ fields([('Встреча', topic)]) }}
{{ button_row([
  ('Открыть протокол', protocol_url, '#27ae60'),
  ('Скачать аудио', audio_url, '#5d7290'),
  ('Задача в Mnema', job_url, '#2e6fd8')
]) }}
{% endcall %}
"""

_AWAITING_LLM_HTML = """
{% from "_macros.html" import page, fields, button %}
{% call page('#e67e22', 'Стенограмма готова, LLM недоступен') %}
<p style="margin:0 0 14px;">Стенограмма совещания сформирована, но структурирование
LLM отложено: LLM не настроен или недоступен.</p>
{{ fields([('Встреча', topic)]) }}
<div style="margin-top:18px;background-color:#fdf6ee;border:1px solid #eed9bd;border-radius:6px;padding:12px 14px;color:#2c3e50;">
<span style="color:#b3661a;font-weight:bold;">Что сделать:</span>
 донастройте LLM и запустите повторную обработку задачи.
</div>
{{ button('Открыть задачу', job_url) }}
{% endcall %}
"""

_CONFIRM_END_HTML = """
{% from "_macros.html" import page, fields, button_row %}
{% call page('#e67e22', 'Завершить запись встречи?') %}
<p style="margin:0 0 14px;">{{ message | nl2br }}</p>
{% if rows %}{{ fields(rows) }}{% endif %}
{{ button_row([
  ('Завершить запись', confirm_url, '#c0392b'),
  ('Посмотреть экран совещания', vnc_url, '#2e6fd8')
]) }}
<div style="margin-top:18px;background-color:#fdf6ee;border:1px solid #eed9bd;border-radius:6px;padding:12px 14px;color:#2c3e50;">
<span style="color:#b3661a;font-weight:bold;">Важно:</span>
запись продолжается, пока вы не нажмёте «Завершить». Если звук в совещании есть —
просто закройте письмо.
</div>
{% if screenshot_ok %}
<div style="margin-top:20px;">
<div style="color:#8a95a5;font-size:12px;margin-bottom:6px;">Скриншот экрана в момент вопроса:</div>
<img src="cid:failure_screenshot" alt="Скриншот экрана в момент вопроса" width="544" style="max-width:100%;border:1px solid #d8dee7;border-radius:6px;display:block;">
</div>
{% endif %}
{% endcall %}
"""

_ALERT_HTML = """
{% from "_macros.html" import page, fields, button_row %}
{% call page('#5d7290', 'Внимание') %}
<p style="margin:0 0 14px;">{{ message | nl2br }}</p>
{% if rows %}{{ fields(rows) }}{% endif %}
{{ button_row([
  ('Открыть задачу', job_url, '#2e6fd8'),
  ('Посмотреть экран совещания (noVNC)', vnc_url, '#c0392b')
]) }}
{% endcall %}
"""

_DIGEST_HTML = """
{% from "_macros.html" import page %}
{% call page('#4a5b6e', 'Сводка событий Mnema') %}
{% for item in items %}
<div style="{% if not loop.first %}margin-top:16px;padding-top:16px;border-top:1px solid #e5e9ef;{% endif %}">
<div style="font-weight:bold;color:#2c3e50;font-size:14px;margin-bottom:4px;">{{ item.subject }}</div>
{% if item.body %}<div style="color:#5a6675;font-size:13px;">{{ item.body | nl2br }}</div>{% endif %}
</div>
{% endfor %}
{% endcall %}
"""

_FALLBACK_HTML = """
{% from "_macros.html" import page %}
{% call page('#5d7290', title) %}
<p style="margin:0;">{{ body | nl2br }}</p>
{% endcall %}
"""

_GENERIC_TXT = """{{ title }}

{{ message }}
"""


def _nl2br(value) -> Markup:
    """Экранирует текст, делает http(s)-URL ссылками и \\n -> <br>.

    Экранирование и разметка делаются здесь, результат помечается Markup:
    Markup.replace экранирует свои аргументы, поэтому подмешивать теги в
    уже-Markup было нельзя (баг рассылки 12.2026: письма показывали
    &lt;br&gt; текстом). Хвостовая пунктуация URL остаётся текстом."""
    from markupsafe import escape
    raw = str(value)
    out: list[str] = []
    pos = 0
    for m in _URL_RE.finditer(raw):
        url = m.group(0)
        trail = ""
        while url and url[-1] in ".,;:!?»”":
            trail = url[-1] + trail
            url = url[:-1]
        esc = str(escape(url))
        out.append(str(escape(raw[pos:m.start()])))
        out.append(f'<a href="{esc}" style="color:#2e6fd8;'
                   f'text-decoration:underline;">{esc}</a>')
        if trail:
            out.append(str(escape(trail)))
        pos = m.end()
    out.append(str(escape(raw[pos:])))
    return Markup("".join(out).replace("\n", "<br>"))


def subject_title(subject: str | None) -> str:
    """Тема письма -> заголовок карточки: без служебных префиксов."""
    return (str(subject or "").replace("[Mnema] ", "", 1)
            .replace("[repeat] ", "", 1).strip())


_env = Environment(
    loader=DictLoader({
        "_macros.html": _MACROS,
        "job_failed.html": _JOB_FAILED_HTML,
        "protocol_ready.html": _PROTOCOL_READY_HTML,
        "awaiting_llm.html": _AWAITING_LLM_HTML,
        "confirm_end.html": _CONFIRM_END_HTML,
        "alert.html": _ALERT_HTML,
        "digest.html": _DIGEST_HTML,
        "fallback.html": _FALLBACK_HTML,
        "job_failed.txt": _JOB_FAILED_TXT,
        "generic.txt": _GENERIC_TXT,
    }),
    autoescape=lambda name: bool(name) and name.endswith(".html"),
)
_env.filters["nl2br"] = _nl2br


def parse_notification_data(n) -> dict | None:
    """Notification-like -> dict из data_json; None/битый JSON -> None."""
    raw = getattr(n, "data_json", None)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def screenshot_exists(n) -> bool:
    """job_failed/confirm_end + screenshot_path указывает на существующий файл."""
    p = getattr(n, "screenshot_path", None)
    return bool(p) and getattr(n, "kind", "") in ("job_failed", "confirm_end") \
        and os.path.isfile(p)


def fmt_attempt_ts(value) -> str:
    from .tz import app_tz_label, fmt_local
    if isinstance(value, str) and value:
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return value
    if value is None:
        return "—"
    return f"{fmt_local(value, '%d.%m.%Y %H:%M')} ({app_tz_label()})"


def reason_ru(code: str | None) -> str:
    return FAIL_REASON_RU.get(code or "", code or "неизвестная причина")


def action_ru(code: str | None) -> str:
    return RECOMMENDED_ACTION.get(code or "",
                                  "смотрите детали задачи в системе Mnema")


def _topic(data: dict) -> str:
    return data.get("topic") or "(без темы)"


def render_email(n) -> tuple[str, str, str]:
    """Notification-like -> (subject, html, text_alt).

    Старые строки без data_json / битый JSON / неизвестный kind — фолбэк:
    нейтральная карточка по body (риск из плана: dispatch не падает).
    """
    kind = getattr(n, "kind", "") or ""
    subject = getattr(n, "subject", "") or "Уведомление Mnema"
    body = getattr(n, "body", "") or ""
    data = parse_notification_data(n) or {}
    title = subject_title(subject) or "Уведомление Mnema"
    try:
        if kind == "job_failed" and data:
            code = data.get("fail_reason") or ""
            copy = failure_copy(code)
            ctx = dict(
                topic=_topic(data),
                meeting_id=data.get("meeting_id") or "—",
                attempted_ts=fmt_attempt_ts(data.get("attempted_at")),
                reason_ru=reason_ru(code),
                code=code or "—",
                attempts=data.get("attempts", "—"),
                action=action_ru(code),
                job_id=data.get("job_id", ""),
                job_url=data.get("job_url") or "",
                vnc_url=data.get("vnc_url") or "",
                screenshot_ok=screenshot_exists(n),
                color=copy["color"],
                title=copy["title"],
                intro=copy["intro"],
            )
            html = _env.get_template("job_failed.html").render(
                rows=[
                    ("Встреча", ctx["topic"]),
                    ("meeting_id", ctx["meeting_id"]),
                    ("Время попытки", ctx["attempted_ts"]),
                    ("Причина отказа", f"{ctx['reason_ru']} ({ctx['code']})"),
                    ("Попыток", str(ctx["attempts"])),
                ],
                action=ctx["action"], job_url=ctx["job_url"],
                vnc_url=ctx["vnc_url"],
                screenshot_ok=ctx["screenshot_ok"],
                color=ctx["color"], title=ctx["title"], intro=ctx["intro"])
            text = _env.get_template("job_failed.txt").render(**ctx)
            return subject, html, text
        if kind == "protocol_ready":
            job_url = data.get("job_url") or ""
            protocol_url = data.get("protocol_url") or ""
            if not protocol_url and data.get("protocol_id"):
                base = re.sub(r"/jobs/\d+$", "", job_url)
                protocol_url = f"{base}/protocols/{data['protocol_id']}"
            protocol_url = protocol_url or job_url
            html = _env.get_template("protocol_ready.html").render(
                topic=_topic(data),
                job_url=job_url,
                protocol_url=protocol_url,
                audio_url=data.get("audio_url") or "")
            msg = (f"Встреча: {_topic(data)}\n"
                   f"Протокол: {protocol_url or '—'}")
            if data.get("audio_url"):
                msg += f"\nАудиозапись: {data['audio_url']}"
            text = _env.get_template("generic.txt").render(title="Протокол готов",
                                                           message=msg)
            return subject, html, text
        if kind == "awaiting_llm":
            html = _env.get_template("awaiting_llm.html").render(
                topic=_topic(data), job_url=data.get("job_url") or "")
            text = _env.get_template("generic.txt").render(
                title="Стенограмма готова, LLM недоступен",
                message=f"Встреча: {_topic(data)}\n"
                        "Стенограмма сформирована, структурирование отложено.\n"
                        "Донастройте LLM и запустите повторную обработку: "
                        f"{data.get('job_url') or '—'}")
            return subject, html, text
        if kind == "confirm_end":
            message = (data.get("message")
                       or "Плановое время окончания встречи прошло, а уровень звука "
                          "измерить не удалось — непонятно, идёт ли совещание. "
                          "Запись продолжается.")
            rows = [("Встреча", _topic(data))]
            if data.get("reason"):
                rows.append(("Почему спрашиваем", data.get("reason")))
            html = _env.get_template("confirm_end.html").render(
                message=message, rows=rows,
                confirm_url=data.get("confirm_url") or "",
                vnc_url=data.get("vnc_url") or "",
                screenshot_ok=screenshot_exists(n))
            text_bits = [f"Встреча: {_topic(data)}", message]
            if data.get("reason"):
                text_bits.append(f"Причина: {data['reason']}")
            if data.get("confirm_url"):
                text_bits.append(f"Завершить запись: {data['confirm_url']}")
            if data.get("vnc_url"):
                text_bits.append(f"Экран совещания: {data['vnc_url']}")
            text_bits.append("Запись продолжается, пока вы не подтвердите завершение.")
            if screenshot_exists(n):
                text_bits.append("Скриншот экрана — во вложении.")
            return subject, html, "\n".join(text_bits) + "\n"
        if kind in ("alert", "job_export_failed"):
            message = data.get("message") or body
            rows = []
            if data.get("topic"):
                rows.append(("Встреча", data.get("topic")))
            if data.get("job_id"):
                rows.append(("Задача", str(data.get("job_id"))))
            html = _env.get_template("alert.html").render(
                message=message, rows=rows, job_url=data.get("job_url") or "",
                vnc_url=data.get("vnc_url") or "")
            text = f"{title}\n\n{message}\n"
            if data.get("job_url"):
                text += f"Ссылка: {data['job_url']}\n"
            if data.get("vnc_url"):
                text += f"Экран совещания (noVNC): {data['vnc_url']}\n"
            return subject, html, text
        if kind == "digest":
            items = data.get("items") or []
            if items:
                html = _env.get_template("digest.html").render(items=items)
                bits = ["Сводка событий Mnema", ""]
                for it in items:
                    bits.append(f"- {it.get('subject', '')}")
                    if it.get("body"):
                        bits.append(str(it["body"]).rstrip())
                return subject, html, "\n".join(bits) + "\n"
    except Exception:  # noqa: BLE001 — письмо должно уйти даже битым шаблоном
        pass
    html = _env.get_template("fallback.html").render(title=title, body=body)
    return subject, html, f"{title}\n\n{body}\n"
