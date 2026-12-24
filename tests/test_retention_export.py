"""Retention vs. выгрузка в самба-шару (P1-1): fail-closed.

retention_purge удаляет исходники старого terminal-job'а только когда:
- EXPORT_DIR не задан (выгрузка выключена) либо цель выгрузки подтверждена
  маркером `.mnema-export` (каталог существует и writable);
- на цели лежат ВСЕ артефакты job'а: аудио и протокол (md/docx), если они есть
  в БД. Любая неподтверждённая часть блокирует удаление.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine, select

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("APP_TZ", "Europe/Moscow")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.delenv("EXPORT_DIR", raising=False)
    monkeypatch.setenv("RETENTION_DAYS", "1")
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    return tmp_path


def _share(tmp_path, marker=True):
    d = tmp_path / "share"
    d.mkdir(parents=True, exist_ok=True)
    if marker:
        (d / ".mnema-export").write_text("")
    return d


def _old_job(status="done"):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    with get_session() as s:
        j = Job(topic="Planerka", status=status, ended_ts=old,
                created_ts=old)
        s.add(j)
        s.commit()
        return j.id


def _mk_audio(job_id: int) -> "object":
    from mnema.core.paths import job_paths
    p = job_paths(job_id)["mp3"]
    p.write_bytes(b"ID3audio")
    return p


def _job_exists(job_id: int) -> bool:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return s.get(Job, job_id) is not None


def test_retention_keeps_job_when_export_dir_missing(env, monkeypatch, tmp_path):
    """EXPORT_DIR задан, но каталога нет -> цель небезопасна, ничего не удаляем."""
    from mnema.core.pipeline import retention_purge
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "net-sammby"))
    jid = _old_job()
    _mk_audio(jid)
    assert retention_purge() == 0
    assert _job_exists(jid)


def test_retention_keeps_job_without_export_marker(env, monkeypatch, tmp_path):
    """Каталог writable, но маркера нет -> выгрузка не подтверждена."""
    from mnema.core.pipeline import retention_purge
    share = _share(tmp_path, marker=False)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _old_job()
    _mk_audio(jid)
    assert retention_purge() == 0
    assert _job_exists(jid)


def test_retention_deletes_job_when_audio_and_protocol_exported(
        env, monkeypatch, tmp_path):
    """Аудио и протокол (md/docx) есть на подтверждённой цели -> удаляем."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol
    from mnema.core.paths import job_paths
    from mnema.core.pipeline import retention_purge

    share = _share(tmp_path)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _old_job()
    src_audio = _mk_audio(jid)
    data = job_paths(jid)
    md = data["steno"].with_name("protocol.md")
    docx = data["steno"].with_name("protocol.docx")
    md.write_text("# Протокол")
    docx.write_bytes(b"PKdocx")
    exported_audio = share / "30.09.26" / "Planerka.mp3"
    exported_audio.parent.mkdir()
    exported_audio.write_bytes(b"ID3audio")
    exported_md = share / "30.09.26" / "Planerka - протокол.md"
    exported_docx = share / "30.09.26" / "Planerka - протокол.docx"
    exported_md.write_text("# Протокол")
    exported_docx.write_bytes(b"PKdocx")
    with get_session() as s:
        s.add(Protocol(job_id=jid, md_path=str(md), docx_path=str(docx)))
        s.get(Job, jid).export_json = {
            "audio": str(exported_audio),
            "protocol_md": str(exported_md),
            "protocol_docx": str(exported_docx),
        }
        s.commit()
    assert retention_purge() == 1
    assert not _job_exists(jid)
    assert not src_audio.exists()


def test_retention_keeps_job_when_protocol_not_exported(
        env, monkeypatch, tmp_path):
    """Выгружено только аудио, а протокол в БД есть -> исходники не трогаем."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol
    from mnema.core.paths import job_paths
    from mnema.core.pipeline import retention_purge

    share = _share(tmp_path)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _old_job()
    _mk_audio(jid)
    md = job_paths(jid)["steno"].with_name("protocol.md")
    md.write_text("# Протокол")
    exported_audio = share / "30.09.26" / "Planerka.mp3"
    exported_audio.parent.mkdir()
    exported_audio.write_bytes(b"ID3audio")
    with get_session() as s:
        s.add(Protocol(job_id=jid, md_path=str(md)))
        s.get(Job, jid).export_json = {"audio": str(exported_audio)}
        s.commit()
    assert retention_purge() == 0
    assert _job_exists(jid)


def test_retention_keeps_job_when_stenogram_not_exported(
        env, monkeypatch, tmp_path):
    """Стенограмма есть на диске, но не выгружена -> исходники не удаляем."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.paths import job_paths
    from mnema.core.pipeline import retention_purge

    share = _share(tmp_path)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _old_job()
    _mk_audio(jid)
    steno = job_paths(jid)["steno"]
    steno.write_text("# Стенограмма", encoding="utf-8")
    exported_audio = share / "30.09.26" / "Planerka.mp3"
    exported_audio.parent.mkdir()
    exported_audio.write_bytes(b"ID3audio")
    with get_session() as s:
        s.get(Job, jid).export_json = {"audio": str(exported_audio)}
        s.commit()
    assert retention_purge() == 0
    assert _job_exists(jid)


def test_retention_deletes_job_when_stenogram_and_all_exported(
        env, monkeypatch, tmp_path):
    """Аудио, стенограмма и протокол на подтверждённой цели -> удаляем."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol
    from mnema.core.paths import job_paths
    from mnema.core.pipeline import retention_purge

    share = _share(tmp_path)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _old_job()
    src_audio = _mk_audio(jid)
    data = job_paths(jid)
    steno = data["steno"]
    steno.write_text("# Стенограмма", encoding="utf-8")
    md = data["steno"].with_name("protocol.md")
    docx = data["steno"].with_name("protocol.docx")
    md.write_text("# Протокол")
    docx.write_bytes(b"PKdocx")
    day = share / "30.09.26"
    day.mkdir()
    exported_audio = day / "Planerka.mp3"
    exported_audio.write_bytes(b"ID3audio")
    exported_steno = day / "Planerka - стенограмма.md"
    exported_steno.write_text("# Стенограмма", encoding="utf-8")
    exported_md = day / "Planerka - протокол.md"
    exported_md.write_text("# Протокол")
    exported_docx = day / "Planerka - протокол.docx"
    exported_docx.write_bytes(b"PKdocx")
    with get_session() as s:
        s.add(Protocol(job_id=jid, md_path=str(md), docx_path=str(docx),
                       steno_md_path=str(steno)))
        s.get(Job, jid).export_json = {
            "audio": str(exported_audio),
            "steno_md": str(exported_steno),
            "protocol_md": str(exported_md),
            "protocol_docx": str(exported_docx),
        }
        s.commit()
    assert retention_purge() == 1
    assert not _job_exists(jid)
    assert not src_audio.exists()


def test_export_target_safe_semantics(env, monkeypatch, tmp_path):
    """Не задан -> безопасно (удалять можно); нет каталога/маркера -> нет."""
    from mnema.core import export
    assert export.export_target_safe() is True  # EXPORT_DIR не задан
    missing = tmp_path / "net"
    monkeypatch.setenv("EXPORT_DIR", str(missing))
    assert export.export_target_safe() is False
    share = _share(tmp_path, marker=False)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    assert export.export_target_safe() is False
    (share / ".mnema-export").write_text("")
    assert export.export_target_safe() is True


def test_export_recording_creates_target_marker(env, monkeypatch, tmp_path):
    """Первая успешная запись выгрузки создаёт маркер цели."""
    from mnema.core import export
    share = _share(tmp_path, marker=False)
    monkeypatch.setenv("EXPORT_DIR", str(share))
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    jid = _old_job()
    _mk_audio(jid)
    assert export.export_recording(jid) is True
    assert (share / export.EXPORT_MARKER).is_file()
    assert export.export_target_safe() is True


def test_retention_alert_is_deduplicated(env, monkeypatch, tmp_path):
    """Небезопасная цель -> alert job_export_failed один раз, без падений."""
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    from mnema.core.pipeline import retention_purge
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "net-sammby"))
    monkeypatch.setenv("NOTIFY_EMAIL_TO", "ops@example.ru")
    monkeypatch.setenv("ALERT_CHANNELS",
                       "job_failed=email,protocol_ready=email,"
                       "job_completed=email,awaiting_llm=email,"
                       "job_export_failed=email,confirm_end=email,"
                       "alert=email")
    _old_job()
    assert retention_purge() == 0
    assert retention_purge() == 0
    with get_session() as s:
        rows = list(s.scalars(select(Notification).where(
            Notification.dedup_key == "retention_export_unsafe")))
    assert len(rows) == 1
    assert rows[0].kind == "job_export_failed"


def test_retention_deletes_pwd_ref(env, monkeypatch, tmp_path):
    """Аудит 12.2026: retention удаляет пароль встречи из secrets-store
    вместе с job (иначе pwd_ref утекает навсегда); delete_job это делал,
    retention — нет."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.pipeline import retention_purge
    from mnema.core.secrets_store import get_pwd, store_pwd
    ref = store_pwd("123456789", "secret-pwd")
    jid = _old_job()
    with get_session() as s:
        s.get(Job, jid).pwd_ref = ref
        s.commit()
    assert retention_purge() == 1
    assert not _job_exists(jid)
    assert get_pwd(ref) is None


def test_retention_pwd_ref_null_is_safe(env, monkeypatch, tmp_path):
    """Job без pwd_ref удаляется штатно (null/empty — no-op)."""
    from mnema.core.pipeline import retention_purge
    jid = _old_job()
    assert retention_purge() == 1
    assert not _job_exists(jid)
