"""Единый механизм ходовых уведомлений.

Канал: SMTP. Очередь писем переживает рестарт (таблица notifications
в БД — это SSOT; redis используется как триггер воркера).
Дедупликация: одинаковый сбой (один job + одна причина) — одно письмо;
повторный сбой категории — cooldown ALERT_COOLDOWN_MIN, остальное в digest.
Escalate: auth_session_missing — сразу, вне digest, копия NOTIFY_EMAIL_ADMIN.

Письма генерируются при отправке: структурированные данные лежат в
Notification.data_json, dispatch рендерит русский multipart/alternative
(core/email_render.py); для job_failed скриншот сбоя — inline cid: через
multipart/related.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import smtplib
import threading
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

from sqlalchemy import select

from . import settings
from .db import get_session
from .models import Notification
from .tz import app_tz_label, fmt_local
from . import vnc as vnc_svc
from .email_render import (RECOMMENDED_ACTION, action_ru, failure_copy,
                           reason_ru, render_email, subject_title)

log = logging.getLogger("mnema.notify")


def screenshot_root() -> Path:
    """Каталог скриншотов сбоев на общем volume api/worker/web-bot."""
    from .paths import screenshots_dir
    return screenshots_dir()


def safe_screenshot_path(value: str | None) -> str | None:
    """Принимаем только путь внутри DATA_DIR/failure_screenshots (защита от
    чтения произвольных файлов через API). Иначе None."""
    if not value:
        return None
    root = screenshot_root().resolve()
    try:
        p = Path(value).resolve()
    except OSError:
        return None
    return str(p) if p.is_relative_to(root) else None


def env(name: str, default: str = "") -> str:
    return settings.get(name, default).strip() or default


def parse_notify_events(spec: str | None = None) -> dict[str, str]:
    """'job_failed=email,protocol_ready=email' -> dict kind->channel."""
    raw = (spec if spec is not None else env("NOTIFY_EVENTS",
           "job_failed=email,protocol_ready=email,"
           "awaiting_llm=email,job_export_failed=email,confirm_end=email,"
           "alert=email"))
    out: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        kind, _, channel = part.partition("=")
        out[kind.strip()] = channel.strip() or "email"
    return out


def should_notify(kind: str) -> bool:
    return parse_notify_events().get(kind) == "email"


#: Ограничения темы письма. Notification.subject — String(512), поэтому
#: 200 символов гарантированно влезают в колонку даже с префиксом; байтовый
#: лимит страхует SMTP-заголовок RFC 5322 (рекомендуемые 78, жёсткие 998 байт).
SUBJECT_MAX_CHARS = 200
SUBJECT_MAX_BYTES = 900
_SUBJECT_ELLIPSIS = "…"


def sanitize_subject(value: str | None, *, max_chars: int = SUBJECT_MAX_CHARS,
                     max_bytes: int = SUBJECT_MAX_BYTES) -> str:
    """Безопасная тема письма: одна строка, без управляющих символов, с лимитом.

    ``EmailMessage()["Subject"]`` бросает ``ValueError`` на ``\\n``/``\\r``
    (P1-2), поэтому переводы строк из ``job.topic`` (escaped ICS SUMMARY, портал
    планёрок, веб-формы, rename) заменяются пробелом ещё до постановки в очередь.
    Управляющие/непечатаемые символы схлопываются, тема обрезается по числу
    символов (лимит колонки) и байтам UTF-8 (лимит SMTP-заголовка) с многоточием.
    """
    if not value:
        return ""
    cleaned = "".join(ch if (ch.isprintable() or ch == " ") else " "
                      for ch in str(value))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max(0, max_chars - 1)].rstrip() + _SUBJECT_ELLIPSIS
    if len(cleaned.encode("utf-8")) > max_bytes:
        budget = max(0, max_bytes - len(_SUBJECT_ELLIPSIS.encode("utf-8")))
        out: list[str] = []
        used = 0
        for ch in cleaned:
            size = len(ch.encode("utf-8"))
            if used + size > budget:
                break
            out.append(ch)
            used += size
        cleaned = "".join(out).rstrip() + _SUBJECT_ELLIPSIS
    return cleaned


def job_failed_subject(topic: str, fail_reason: str | None = None) -> str:
    """Тема письма о сбое: короткая категория причины вместо единого
    «не удалось подключиться» для сбоев уже состоявшейся записи."""
    return (f"[Mnema] {failure_copy(fail_reason)['subject']}: "
            f"{topic or 'встреча без темы'}")


def build_job_failed_body(*, topic: str, meeting_id: str, job_id: int,
                          attempted_at: dt.datetime | None, fail_reason: str,
                          attempts: int, job_url: str) -> str:
    """Пароль в письме НЕ указывается. Компактная русская plain-версия."""
    ts = fmt_local(attempted_at or dt.datetime.now(dt.timezone.utc),
                   "%d.%m.%Y %H:%M") + " (" + app_tz_label() + ")"
    lines = [
        f"Встреча: {topic or '(без темы)'}",
        f"meeting_id: {meeting_id}",
        f"Время попытки: {ts}",
        f"Причина отказа: {reason_ru(fail_reason)} ({fail_reason})",
        f"Попыток: {attempts}",
        f"Рекомендуемое действие: {action_ru(fail_reason)}",
        f"Задача: {job_id}",
        f"Ссылка: {job_url}",
    ]
    return "\n".join(lines) + "\n"


def job_failed_data(*, job_id: int, topic: str, meeting_id: str,
                    fail_reason: str, attempts: int,
                    attempted_at: dt.datetime | None,
                    job_url: str, vnc_url: str | None = None) -> dict:
    data = {
        "job_id": job_id, "topic": topic, "meeting_id": meeting_id,
        "fail_reason": fail_reason, "attempts": attempts,
        "attempted_at": (attempted_at or dt.datetime.now(dt.timezone.utc)).isoformat(),
        "job_url": job_url,
    }
    if vnc_url:
        data["vnc_url"] = vnc_url
    return data


_DISPATCH_LOCK = threading.Lock()


class NotifyService:
    """Enqueue с dedup/cooldown + dispatch по SMTP. Идемпотентен по dedup_key."""

    def __init__(self, sender: Callable[[EmailMessage], None] | None = None,
                 base_url: str | None = None):
        self._sender = sender
        self.base_url = (base_url or env("MNEMA_PUBLIC_URL", "http://localhost:8000")).rstrip("/")

    # --- enqueue -------------------------------------------------------
    def enqueue_job_failed(self, *, job_id: int, topic: str, meeting_id: str,
                           fail_reason: str, attempts: int,
                           attempted_at: dt.datetime | None = None,
                           screenshot_path: str | None = None) -> Notification | None:
        if not should_notify("job_failed"):
            return None
        dedup = f"job_failed:{job_id}:{fail_reason}"
        now = dt.datetime.now(dt.timezone.utc)
        cooldown_min = int(env("ALERT_COOLDOWN_MIN", "60") or 60)
        job_url = f"{self.base_url}/jobs/{job_id}"
        vnc_url = vnc_svc.email_link(job_id, self.base_url)
        # нужно вмешательство человека — ссылка на живой экранный слот;
        # при протухшем входе (сессия встречи уже освобождена) — на setup-экран
        if not vnc_url and fail_reason == "auth_session_missing":
            vnc_url = vnc_svc.setup_email_link(self.base_url)
        data = job_failed_data(job_id=job_id, topic=topic, meeting_id=meeting_id,
                               fail_reason=fail_reason, attempts=attempts,
                               attempted_at=attempted_at, job_url=job_url,
                               vnc_url=vnc_url)
        shot = safe_screenshot_path(screenshot_path)
        with get_session() as s:
            prev = s.scalars(select(Notification).where(
                Notification.dedup_key == dedup,
            ).order_by(Notification.created_ts.desc())).first()
            if prev is not None:
                # повторный сбой: cooldown; если прошел — новое письмо, иначе digest
                since_last = (now - prev.created_ts.replace(tzinfo=dt.timezone.utc)
                              if prev.created_ts.tzinfo is None
                              else now - prev.created_ts).total_seconds() / 60
                if since_last < cooldown_min:
                    n = Notification(
                        kind="job_failed", dedup_key=dedup,
                        subject=sanitize_subject(
                            f"[repeat] {job_failed_subject(topic, fail_reason)}"),
                        body="повтор сбоя в пределах cooldown — отнесён в digest",
                        data_json=json.dumps(data, ensure_ascii=False),
                        screenshot_path=shot,
                        to_addr="",
                        status="digest")
                    s.add(n)
                    s.commit()
                    return n
            body = build_job_failed_body(
                topic=topic, meeting_id=meeting_id, job_id=job_id,
                attempted_at=attempted_at, fail_reason=fail_reason,
                attempts=attempts, job_url=job_url)
            crit = fail_reason == "auth_session_missing"
            n = Notification(
                kind="job_failed", dedup_key=dedup,
                subject=sanitize_subject(job_failed_subject(topic, fail_reason)),
                body=body,
                data_json=json.dumps(data, ensure_ascii=False),
                screenshot_path=shot,
                to_addr=env("NOTIFY_EMAIL_TO"),
                cc_addr=(env("NOTIFY_EMAIL_ADMIN") if crit and env("NOTIFY_EMAIL_ADMIN") else None),
                status="pending")
            s.add(n)
            s.commit()
            s.refresh(n)
            return n

    def enqueue(self, kind: str, subject: str, body: str,
                dedup_key: str | None = None,
                data: dict | None = None,
                screenshot_path: str | None = None) -> Notification | None:
        if not should_notify(kind):
            return None
        with get_session() as s:
            if dedup_key and s.scalars(select(Notification).where(
                    Notification.dedup_key == dedup_key,
                    Notification.status.in_(("pending", "digest")))).first():
                return None
            n = Notification(kind=kind, dedup_key=dedup_key,
                             subject=sanitize_subject(subject),
                             body=body,
                             data_json=(json.dumps(data, ensure_ascii=False)
                                        if data else None),
                             screenshot_path=safe_screenshot_path(screenshot_path),
                             to_addr=env("NOTIFY_EMAIL_TO"), status="pending")
            s.add(n)
            s.commit()
            s.refresh(n)
            return n

    # --- dispatch ------------------------------------------------------
    def sender(self) -> Callable[[EmailMessage], None]:
        if self._sender is not None:
            return self._sender
        return _smtp_send

    def build_message(self, n: Notification) -> EmailMessage:
        """multipart/alternative (ru plain + html). job_failed/confirm_end +
        существующий скриншот -> related(alternative, image/png cid:failure_screenshot)."""
        subject, html, text = render_email(n)
        msg = EmailMessage()
        # последний рубеж: старые/битые pending-строки могли попасть в БД
        # с переводом строки в subject (см. P1-2)
        msg["Subject"] = sanitize_subject(subject) or "Уведомление Mnema"
        msg["From"] = env("NOTIFY_FROM", "Mnema <mnema@localhost>")
        msg["To"] = n.to_addr
        if n.cc_addr:
            msg["Cc"] = n.cc_addr
        shot_bytes = None
        if n.kind in ("job_failed", "confirm_end") and n.screenshot_path:
            if os.path.isfile(n.screenshot_path):
                try:
                    shot_bytes = Path(n.screenshot_path).read_bytes()
                except OSError as e:
                    log.warning("screenshot %s is unreadable (%s) — email %s "
                                "goes without image", n.screenshot_path, e, n.id)
            else:
                log.warning("screenshot %s not found — email %s goes without image",
                            n.screenshot_path, n.id)
        if shot_bytes:
            msg.make_related()
            alt = EmailMessage()
            alt.set_content(text)
            alt.add_alternative(html, subtype="html")
            msg.attach(alt)
            img = EmailMessage()
            img.set_content(shot_bytes, maintype="image", subtype="png")
            img["Content-ID"] = "<failure_screenshot>"
            img["Content-Disposition"] = 'inline; filename="failure_screenshot.png"'
            msg.attach(img)
            return msg
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        return msg

    def dispatch_pending(self, limit: int = 20) -> int:
        """Сериализует dispatch внутри процесса: maintenance и async-поток
        иначе могут выбрать одну pending-строку и отправить письмо дважды."""
        settings.refresh_if_stale()
        with _DISPATCH_LOCK:
            return self._dispatch_pending(limit)

    def _dispatch_pending(self, limit: int) -> int:
        """Отдаёт письма-pending с retry/backoff (повторный вызов отлагает).

        P2-9: лимит попыток настраиваем (NOTIFY_MAX_ATTEMPTS); после него письмо
        в status='error' но не «навсегда» — оператор может вернуть в pending
        (обновление) и maintenance повторит."""
        max_attempts = int(settings.get("NOTIFY_MAX_ATTEMPTS", "5") or 5)
        sent = 0
        with get_session() as s:
            rows = s.scalars(select(Notification).where(
                Notification.status == "pending").limit(limit)).all()
        for n in rows:
            try:
                msg = self.build_message(n)
            except Exception as e:  # noqa: BLE001
                # одна «отравленная» строка не должна блокировать очередь:
                # build_message вне per-row try оставлял её pending навсегда и
                # каждый maintenance-тик падал до отправки остальных (P1-2)
                log.warning("notification %s: cannot build message (%s) — "
                            "moved to error", n.id, e)
                with get_session() as s:
                    row = s.get(Notification, n.id)
                    row.attempts += 1
                    row.last_error = f"build_message: {e}"[:2000]
                    row.status = "error"
                    s.commit()
                continue
            try:
                self.sender()(msg)
            except Exception as e:  # noqa: BLE001
                with get_session() as s:
                    row = s.get(Notification, n.id)
                    row.attempts += 1
                    row.last_error = str(e)[:2000]
                    if row.attempts >= max_attempts:
                        row.status = "error"
                    s.commit()
                continue
            with get_session() as s:
                row = s.get(Notification, n.id)
                row.status = "sent"
                row.attempts += 1
                row.sent_ts = dt.datetime.now(dt.timezone.utc)
                s.commit()
            sent += 1
        return sent

    def dispatch_pending_async(self, limit: int = 5) -> None:
        """P2-9: SMTP в отдельном потоке, а не внутри HTTP-запроса. Раньше
        отказ relay (таймаут 30-60 s) держал worker занятым при каждом
        /api/alert и /confirm-end. Возврат сразу; письмо придёт когда придёт
        (maintenance_job всё равно дошлёт pending каждые 5 минут)."""
        import threading
        t = threading.Thread(target=self._safe_dispatch, args=(limit,),
                             name="notify-dispatch", daemon=True)
        t.start()

    def _safe_dispatch(self, limit: int) -> None:
        import logging
        try:
            self.dispatch_pending(limit=limit)
        except Exception:  # noqa: BLE001 — фон не ронится, но пишется
            logging.getLogger("mnema.notify").exception("async dispatch failed")

    def build_digest(self) -> Notification | None:
        """Пачка digest одним письмом; вызывается по ALERT_DIGEST_CRON."""
        with get_session() as s:
            rows = s.scalars(select(Notification).where(
                Notification.status == "digest").order_by(Notification.created_ts)).all()
            if not rows:
                return None
            items: list[dict] = []
            for r in rows:
                items.append({"subject": subject_title(r.subject),
                              "body": (r.body or "").strip()})
                r.status = "sent"
                r.sent_ts = dt.datetime.now(dt.timezone.utc)
            body_bits = ["Сводка событий Mnema:", ""]
            for it in items:
                body_bits.append(f"- {it['subject']}")
                if it["body"]:
                    body_bits.append(it["body"])
            digest = Notification(
                kind="digest", subject="[Mnema] Сводка событий",
                body="\n".join(body_bits) + "\n",
                data_json=json.dumps({"items": items}, ensure_ascii=False),
                to_addr=env("NOTIFY_EMAIL_TO"), status="pending")
            s.add(digest)
            s.commit()
            s.refresh(digest)
            return digest


def _env_flag(name: str, default: str = "0") -> bool:
    return env(name, default).lower() in ("1", "true", "yes", "on")


def _smtp_send(msg: EmailMessage) -> None:
    """Отправка через relay: implicit TLS (SMTPS) или STARTTLS.

    P3-1: порт 465 (или SMTP_SSL=1) — SMTP_SSL, шифрование с первого байта
    (RFC 8314); иначе — SMTP + STARTTLS. Креды никогда не уходят открытым
    текстом: если relay не предлагает STARTTLS, а SMTP_USER/SMTP_PASSWORD
    заданы, отправка отменяется (fail-closed). Осознанный обход —
    SMTP_ALLOW_PLAINTEXT=1."""
    host = env("SMTP_HOST")
    if not host:
        raise RuntimeError("SMTP_HOST не задан")
    port = int(env("SMTP_PORT", "587") or 587)
    user = env("SMTP_USER")
    password = _smtp_password()
    require_tls = _env_flag("SMTP_REQUIRE_TLS")
    allow_plaintext = _env_flag("SMTP_ALLOW_PLAINTEXT")
    use_ssl = _env_flag("SMTP_SSL") or port == 465
    context = ssl.create_default_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as c:
            if user and password:
                c.login(user, password)
            c.send_message(msg)
        return
    with smtplib.SMTP(host, port, timeout=30) as c:
        try:
            c.starttls(context=context)
        except smtplib.SMTPNotSupportedError:
            if require_tls:
                raise RuntimeError(
                    f"SMTP {host}:{port} не поддерживает STARTTLS "
                    "(SMTP_REQUIRE_TLS=1) — отправка запрещена")
            if user and password and not allow_plaintext:
                raise RuntimeError(
                    f"SMTP {host}:{port} не поддерживает STARTTLS, а заданы "
                    "SMTP_USER/SMTP_PASSWORD: AUTH открытым текстом запрещён — "
                    "включите TLS на relay, используйте SMTP_SSL=1 или "
                    "явно разрешите SMTP_ALLOW_PLAINTEXT=1")
            log.warning("SMTP %s:%s without STARTTLS: message and credentials are sent in "
                        "clear text; enable TLS on the relay or set SMTP_REQUIRE_TLS=1",
                        host, port)
        if user and password:
            c.login(user, password)
        c.send_message(msg)


def _smtp_password() -> str:
    """SMTP_PASSWORD (env или секрет, заданный через web-UI)."""
    return env("SMTP_PASSWORD")
