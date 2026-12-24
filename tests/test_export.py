"""Выгрузка в samba-зеркало (mnema/core/export.py).

In-memory SQLite; EXPORT_DIR/DATA_DIR — через monkeypatch на tmp_path.
Реальной сети нет: обычная запись в локальный каталог (транспорт — хостовый
CIFS-маунт, не предмет этих тестов).
"""
import datetime as dt
import math
import os
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, StaticPool

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("APP_TZ", "Europe/Moscow")

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="нужен ffmpeg/ffprobe")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401  регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.delenv("EXPORT_DIR", raising=False)
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    return tmp_path


def _mkjob(topic="Planerka", ended_ts=None, status="done", export_json=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, status=status, ended_ts=ended_ts,
                export_json=export_json)
        s.add(j)
        s.commit()
        return j.id


def _mk_audio(job_id: int, kind: str = "mp3", content: bytes = b"ID3audio"):
    from mnema.worker.tasks import _job_paths
    p = _job_paths(job_id)[kind]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    return p


def _events(job_id: int):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == job_id)).all()


def _job_export(job_id: int):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return s.get(Job, job_id).export_json


DAY_UTC = dt.datetime(2026, 9, 30, 20, 30, tzinfo=dt.timezone.utc)  # 23:30 MSK


# ------------------------------------------------------------------ конфигурация
def test_export_disabled_without_env(env, monkeypatch):
    """EXPORT_DIR не задан → no-op: False, без событий, attempts нет."""
    from mnema.core import export
    jid = _mkjob(ended_ts=DAY_UTC)
    _mk_audio(jid)
    assert export.export_recording(jid) is False
    assert _events(jid) == []
    assert _job_export(jid) is None


def test_export_configured_requires_existing_writable_dir(env, monkeypatch,
                                                          tmp_path):
    from mnema.core import export
    assert export.export_configured() is False
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "ne-sushchestvuet"))
    assert export.export_configured() is False
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    assert export.export_configured() is True


# ------------------------------------------------------------------ sanitize
def test_sanitize_removes_forbidden_chars():
    from mnema.core.export import sanitize_topic
    out = sanitize_topic("Встреча / планирование: Q3 <v2>", 7)
    assert out == "Встреча - планирование- Q3 -v2-"
    for ch in '<>:"/\\|?*':
        assert ch not in out


def test_sanitize_empty_topic_falls_back_to_job_id():
    from mnema.core.export import sanitize_topic
    assert sanitize_topic("", 12) == "job12"
    assert sanitize_topic(None, 12) == "job12"
    assert sanitize_topic("///:::", 12) == "job12"


def test_sanitize_truncates_by_utf8_bytes():
    from mnema.core.export import MAX_STEM_BYTES, sanitize_topic
    out = sanitize_topic("Й" * 300, 1)   # 2 байта на букву
    assert len(out.encode("utf-8")) <= MAX_STEM_BYTES


# ------------------------------------------------------------------ папка дня
@pytest.mark.parametrize("utc,expected", [
    ((2026, 9, 30, 20, 30), "30.09.26"),   # 23:30 MSK того же дня
    ((2026, 9, 30, 21, 30), "01.10.26"),   # 00:30 MSK следующего дня
])
def test_day_dir_uses_local_tz(env, monkeypatch, tmp_path, utc, expected):
    from mnema.core.export import export_day_dir
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    d = export_day_dir(dt.datetime(*utc, tzinfo=dt.timezone.utc))
    assert d.name == expected


# ------------------------------------------------------------------ happy path
def test_export_recording_happy_path(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Planerka", ended_ts=DAY_UTC)
    src = _mk_audio(jid)
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Planerka.mp3"
    assert dst.is_file() and dst.read_bytes() == src.read_bytes()
    ej = _job_export(jid)
    assert ej["audio"] == str(dst) and ej["stem"] == "Planerka"
    assert any(e.event == "audio_exported" for e in _events(jid))


def test_export_fallback_to_wav(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Bez mp3", ended_ts=DAY_UTC)
    _mk_audio(jid, kind="wav")
    assert export.export_recording(jid) is True
    assert (tmp_path / "share" / "30.09.26" / "Bez mp3.wav").is_file()


def test_export_collision_second_job_gets_suffix(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    j1 = _mkjob(topic="Sinhr", ended_ts=DAY_UTC)
    j2 = _mkjob(topic="Sinhr", ended_ts=DAY_UTC)
    _mk_audio(j1)
    _mk_audio(j2)
    assert export.export_recording(j1) is True
    assert export.export_recording(j2) is True
    d = tmp_path / "share" / "30.09.26"
    assert (d / "Sinhr.mp3").is_file() and (d / "Sinhr (2).mp3").is_file()


def test_export_collision_third_job_gets_next_suffix(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    ids = [_mkjob(topic="Sinhr", ended_ts=DAY_UTC) for _ in range(3)]
    for jid in ids:
        _mk_audio(jid)
    for jid in ids:
        assert export.export_recording(jid) is True
    d = tmp_path / "share" / "30.09.26"
    names = sorted(f.name for f in d.iterdir())
    assert names == ["Sinhr (2).mp3", "Sinhr (3).mp3", "Sinhr.mp3"]


def test_export_idempotent_same_path_no_suffix(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Povtor", ended_ts=DAY_UTC)
    _mk_audio(jid)
    assert export.export_recording(jid) is True
    first = _job_export(jid)["audio"]
    assert export.export_recording(jid) is True
    assert _job_export(jid)["audio"] == first
    d = tmp_path / "share" / "30.09.26"
    assert sorted(f.name for f in d.iterdir()) == ["Povtor.mp3"]


def test_claim_stem_reserves_atomically(env, monkeypatch, tmp_path):
    """Аудит 12.2026: stem резервируется O_CREAT|O_EXCL-плейсхолдером —
    конкурент, заставший плейсхолдер, перерегистрирует stem (« (2)»)."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    day = tmp_path / "share" / "30.09.26"
    day.mkdir(parents=True)
    j1 = _mkjob(topic="Sinhr", ended_ts=DAY_UTC)
    j2 = _mkjob(topic="Sinhr", ended_ts=DAY_UTC)
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job1 = s.get(Job, j1)
        job2 = s.get(Job, j2)
        stem1, dst1, claim1 = export._claim_stem(job1, day, "Sinhr", ".mp3")
        assert stem1 == "Sinhr" and claim1 is not None
        # конкурент видит плейсхолдер j1 и уходит на следующий stem
        stem2, dst2, claim2 = export._claim_stem(job2, day, "Sinhr", ".mp3")
        assert stem2 == "Sinhr (2)" and dst2 != dst1
    assert claim1.is_file() and claim2.is_file()
    assert sorted(f.name for f in day.iterdir()) == sorted(
        [claim1.name, claim2.name])


def test_claim_stem_collides_for_stem_with_dots(env, monkeypatch, tmp_path):
    """Стем с точкой: claim-плейсхолдер парсится по последней точке (uuid),
    иначе коллизия «Topic.v1» не защищена."""
    from mnema.core import export
    from mnema.core.db import get_session
    from mnema.core.models import Job
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    day = tmp_path / "share" / "30.09.26"
    day.mkdir(parents=True)
    j1 = _mkjob(topic="Topic v1", ended_ts=DAY_UTC)
    j2 = _mkjob(topic="Topic v1", ended_ts=DAY_UTC)
    with get_session() as s:
        job1 = s.get(Job, j1)
        job2 = s.get(Job, j2)
        stem1, _dst1, claim1 = export._claim_stem(job1, day, "Topic.v1", ".mp3")
        assert stem1 == "Topic.v1" and claim1 is not None
        stem2, _dst2, claim2 = export._claim_stem(job2, day, "Topic.v1", ".mp3")
        assert stem2 != "Topic.v1" and claim2 is not None
        claim1.unlink()
        claim2.unlink()


def test_claim_stem_reuses_own_fixed_stem(env, monkeypatch, tmp_path):
    # повторный вызов для того же job (уже зафиксированный stem) — без
    # нового плейсхолдера: идемпотентная перезапись своего пути
    from mnema.core import export
    from mnema.core.db import get_session
    from mnema.core.models import Job
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    day = tmp_path / "share" / "30.09.26"
    day.mkdir(parents=True)
    jid = _mkjob(topic="Sinhr", ended_ts=DAY_UTC)
    with get_session() as s:
        job = s.get(Job, jid)
        stem, dst, claim = export._claim_stem(job, day, "Sinhr", ".mp3")
        assert claim is not None
    with get_session() as s:
        job = s.get(Job, jid)
        stem2, dst2, claim2 = export._claim_stem(job, day, "Sinhr", ".mp3")
    assert stem2 == "Sinhr" and claim2 is None and dst2 == dst


def test_export_failure_removes_claim_placeholder(env, monkeypatch, tmp_path):
    """Сбой до _atomic_copy (здесь — копирование бросает) не оставляет
    плейсхолдер: stem не блокируется вечно."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Padenie", ended_ts=DAY_UTC)
    src = _mk_audio(jid)
    real_copy = export.shutil.copyfile

    def boom(a, b, *args, **kw):
        raise OSError("disk off")

    monkeypatch.setattr(export.shutil, "copyfile", boom)
    assert export.export_recording(jid) is False
    day = tmp_path / "share" / "30.09.26"
    leftovers = [f.name for f in day.iterdir()
                 if f.name.startswith(".claim-")]
    assert leftovers == []
    # после починки выгрузка проходит и stem остаётся тем же
    # (real_copy снят ДО установки boom: после — это сам boom)
    monkeypatch.setattr(export.shutil, "copyfile", real_copy)
    assert export.export_recording(jid) is True
    assert (day / "Padenie.mp3").is_file()
    assert src.is_file()


def test_leftover_claim_cleaned_on_idempotent_retry(env, monkeypatch,
                                                    tmp_path):
    """Крах между _claim_stem и _atomic_copy оставляет плейсхолдер:
    идемпотентный повтор (claim=None) обязан записать файл и убрать
    левовер — иначе dotfile остаётся на шаре навсегда, а после удаления
    job ретеншеном продолжал занимать stem для будущих встреч."""
    from mnema.core import export
    from mnema.core.db import get_session
    from mnema.core.models import Job
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Padenie", ended_ts=DAY_UTC)
    src = _mk_audio(jid)
    day = tmp_path / "share" / "30.09.26"
    with get_session() as s:
        job = s.get(Job, jid)
        stem, dst, claim = export._claim_stem(job, day, "Padenie", ".mp3")
        assert stem == "Padenie" and claim is not None
    # эмуляция краха: процесс умер после claim, до copy — плейсхолдер остался
    assert claim.is_file()
    assert export.export_recording(jid) is True
    assert [f.name for f in day.iterdir()] == ["Padenie.mp3"]
    assert (day / "Padenie.mp3").is_file() and src.is_file()


def test_remove_stem_claims_only_matching_prefix(tmp_path):
    """Хелпер чистит только '.claim-<stem>.*' ровно этого stem'а: чужие
    claims (другой stem, префикс-совпадение) не трогаются."""
    from mnema.core import export
    day = tmp_path / "d"
    day.mkdir()
    (day / ".claim-Sinhr.aa").write_bytes(b"")
    (day / ".claim-Sinhr2.bb").write_bytes(b"")
    (day / ".claim-Drugo.cc").write_bytes(b"")
    (day / "Sinhr.mp3").write_bytes(b"x")
    export._remove_stem_claims(day, "Sinhr")
    assert sorted(f.name for f in day.iterdir()) == [
        ".claim-Drugo.cc", ".claim-Sinhr2.bb", "Sinhr.mp3"]


# ------------------------------------------------------------------ протоколы
def _mk_protocol(job_id: int, tmp_path, body="# Prot\n"):
    from pathlib import Path
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    md = tmp_path / "archive" / "protocol.md"
    docx = tmp_path / "archive" / "protocol.docx"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(body, encoding="utf-8")
    docx.write_bytes(b"PK fake docx")
    with get_session() as s:
        s.add(Protocol(job_id=job_id, md_path=str(md), docx_path=str(docx),
                       json_data={}))
        s.commit()
    return md, docx


def test_export_protocol_files_written_and_overwritten(env, monkeypatch,
                                                       tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Soveshchaniye", ended_ts=DAY_UTC)
    _mk_audio(jid)
    export.export_recording(jid)
    md, _ = _mk_protocol(jid, tmp_path)
    assert export.export_protocol_files(jid) is True
    d = tmp_path / "share" / "30.09.26"
    out_md = d / "Soveshchaniye - протокол.md"
    out_docx = d / "Soveshchaniye - протокол.docx"
    assert out_md.is_file() and out_docx.is_file()
    assert _job_export(jid)["protocol_md"] == str(out_md)
    md.write_text("# Prot v2\n", encoding="utf-8")
    assert export.export_protocol_files(jid) is True
    assert out_md.read_text(encoding="utf-8") == "# Prot v2\n"
    assert _job_export(jid)["protocol_md"] == str(out_md)  # тот же путь
    assert sorted(f.name for f in d.iterdir()
                  if "протокол" in f.name) == ["Soveshchaniye - протокол.docx",
                                               "Soveshchaniye - протокол.md"]


def test_export_protocol_files_includes_stenogram(env, monkeypatch, tmp_path):
    """В ту же папку выгружается стенограмма: '<stem> - стенограмма.md'."""
    from mnema.core import export
    from mnema.worker.tasks import _job_paths
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Dokumenty", ended_ts=DAY_UTC)
    _mk_audio(jid)
    steno = _job_paths(jid)["steno"]
    steno.write_text("# Стенограмма\nИван: привет\n", encoding="utf-8")
    _mk_protocol(jid, tmp_path)
    assert export.export_protocol_files(jid) is True
    d = tmp_path / "share" / "30.09.26"
    out_steno = d / "Dokumenty - стенограмма.md"
    assert out_steno.is_file()
    assert out_steno.read_text(encoding="utf-8") == steno.read_text(encoding="utf-8")
    ej = _job_export(jid)
    assert ej["steno_md"] == str(out_steno)
    assert ej["protocol_md"] == str(d / "Dokumenty - протокол.md")
    assert ej["protocol_docx"] == str(d / "Dokumenty - протокол.docx")


def test_export_protocol_files_stenogram_without_protocol(env, monkeypatch,
                                                           tmp_path):
    """Стенограмма выгружается и до появления протокола (awaiting_review/llm)."""
    from mnema.core import export
    from mnema.worker.tasks import _job_paths
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Bez protokola", ended_ts=DAY_UTC)
    steno = _job_paths(jid)["steno"]
    steno.write_text("# Только стенограмма\n", encoding="utf-8")
    assert export.export_protocol_files(jid) is True
    out = tmp_path / "share" / "30.09.26" / "Bez protokola - стенограмма.md"
    ej = _job_export(jid)
    assert out.is_file()
    assert ej["steno_md"] == str(out)
    assert not ej.get("protocol_md")


def test_write_steno_mirrors_stenogram_to_share(env, monkeypatch, tmp_path):
    """Запись/обновление steno.md в worker сразу зеркалируется в шару."""
    from mnema.worker.tasks import _job_paths, _write_steno
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Vivod steno", ended_ts=DAY_UTC)
    p = _job_paths(jid)
    _write_steno(jid, p)
    out = tmp_path / "share" / "30.09.26" / "Vivod steno - стенограмма.md"
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == p["steno"].read_text(encoding="utf-8")
    assert _job_export(jid)["steno_md"] == str(out)


def test_retry_exports_missing_stenogram_and_resets_attempts(env, monkeypatch,
                                                             tmp_path):
    """Старый job: аудио выгружено, стенограммы нет -> maintenance досылает."""
    from mnema.core import export
    from mnema.worker.tasks import _job_paths
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Retry steno", ended_ts=DAY_UTC, status="done",
                 export_json={"attempts": 2})
    _mk_audio(jid)
    steno = _job_paths(jid)["steno"]
    steno.write_text("# Стенограмма после аудио\n", encoding="utf-8")
    assert export.export_recording(jid) is True
    assert _job_export(jid)["attempts"] == 2  # стенограмма ещё не выгружена
    assert export.retry_pending_exports() == 1
    ej = _job_export(jid)
    assert ej["attempts"] == 0
    assert (tmp_path / "share" / "30.09.26"
            / "Retry steno - стенограмма.md").is_file()


def test_refresh_protocol_calls_export(env, monkeypatch, tmp_path):
    """refresh_protocol (переписывает md/docx) за собой шлёт в зеркало."""
    from mnema.core import export
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    from mnema.core.protocol_md import refresh_protocol
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Refresh", ended_ts=DAY_UTC)
    _mk_audio(jid)
    export.export_recording(jid)
    md, _ = _mk_protocol(jid, tmp_path)
    with get_session() as s:
        pid = s.scalars(select(Protocol).where(
            Protocol.job_id == jid)).first().id
    md.write_text("# Refreshed\n", encoding="utf-8")
    assert refresh_protocol(pid) is True
    out_md = tmp_path / "share" / "30.09.26" / "Refresh - протокол.md"
    assert out_md.is_file()
    # refresh_protocol переписывает md локально по данным БД (render_markdown),
    # зеркало должно содержать ту же свежую копию
    assert out_md.read_text(encoding="utf-8") == md.read_text(encoding="utf-8")
    assert "# Протокол: Refresh" in out_md.read_text(encoding="utf-8")
    assert out_md.read_text(encoding="utf-8") != "# Prot\n"  # не старый файл


# ------------------------------------------------------------------ ошибки
def test_export_error_sets_event_attempts_and_no_raise(env, monkeypatch,
                                                       tmp_path):
    """День-каталог невозможно создать (файл на пути) → False + export_error +
    attempts++, исключение наружу не летит."""
    from mnema.core import export
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("EXPORT_DIR", str(share))
    jid = _mkjob(topic="Bol'", ended_ts=DAY_UTC)
    _mk_audio(jid)
    (share / "30.09.26").write_text("ne katalog")  # блокирует mkdir
    assert export.export_recording(jid) is False
    assert any(e.event == "export_error" for e in _events(jid))
    assert _job_export(jid)["attempts"] == 1


# ------------------------------------------------------------------ ретраи
def test_retry_fixes_underexported_job(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Dovygrunt", ended_ts=DAY_UTC, status="done")
    _mk_audio(jid)
    assert export.retry_pending_exports() == 1
    assert (tmp_path / "share" / "30.09.26" / "Dovygrunt.mp3").is_file()
    assert export.retry_pending_exports() == 0  # уже полно — ничего делать


def test_retry_covers_protocols(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Proty", ended_ts=DAY_UTC, status="awaiting_review")
    _mk_protocol(jid, tmp_path)
    assert export.retry_pending_exports() == 1
    d = tmp_path / "share" / "30.09.26"
    assert (d / "Proty - протокол.md").is_file()
    assert (d / "Proty - протокол.docx").is_file()


def test_retry_skips_exhausted_and_notifies(env, monkeypatch, tmp_path):
    from mnema.core import export, notify
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Otbros", ended_ts=DAY_UTC, status="processing",
                 export_json={"attempts": 6})
    _mk_audio(jid)
    enqueued: list[str] = []
    monkeypatch.setattr(notify.NotifyService, "enqueue",
                        lambda self, kind, subject, body, dedup_key=None, data=None:
                        enqueued.append(dedup_key))
    assert export.retry_pending_exports() == 0
    assert _job_export(jid)["attempts"] == 6  # попыток не было
    assert enqueued == [f"export_failed:{jid}"]
    assert not (tmp_path / "share" / "30.09.26").exists()


def test_retry_notifies_exhausted_only_once(env, monkeypatch, tmp_path):
    """После отправки (status=sent) следующие maintenance-тики не должны
    создавать новое письмо каждые 5 минут."""
    from mnema.core import export
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    monkeypatch.setenv("NOTIFY_EMAIL_TO", "ops@example.ru")
    monkeypatch.setenv("NOTIFY_EVENTS", "job_export_failed=email")
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Spam", ended_ts=DAY_UTC, status="processing",
                 export_json={"attempts": 6})
    _mk_audio(jid)
    assert export.retry_pending_exports() == 0
    with get_session() as s:
        rows = s.scalars(select(Notification)).all()
        assert len(rows) == 1
        rows[0].status = "sent"
        s.commit()
    assert export.retry_pending_exports() == 0
    with get_session() as s:
        assert len(s.scalars(select(Notification)).all()) == 1


def test_retry_noop_when_disabled(env, monkeypatch, tmp_path):
    from mnema.core import export
    jid = _mkjob(ended_ts=DAY_UTC)
    _mk_audio(jid)
    assert export.retry_pending_exports() == 0


# ------------------------------------------------------------------_trim_silence
def _mk_real_audio(job_id: int, seconds: float = 8.0, lead_s: float = 2.0,
                   tail_s: float = 2.0, kind: str = "wav") -> Path:
    """Реальный audio: lead/tail тишина + тон посередине (для ffmpeg)."""
    from pathlib import Path as P
    from mnema.worker.tasks import _job_paths
    p = _job_paths(job_id)[kind]
    p.parent.mkdir(parents=True, exist_ok=True)
    sr = 16000

    def sil(n):
        return [0] * int(sr * max(0.0, n))

    def tone(n):
        amp, f = 12000, 440.0
        m = int(sr * max(0.0, n))
        return [int(amp * math.sin(2 * math.pi * f * i / sr)) for i in range(m)]

    data = sil(lead_s) + tone(max(0.0, seconds - lead_s - tail_s)) + sil(tail_s)
    raw = P(str(p) + ".wav")
    with wave.open(str(raw), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(data)}h", *data))
    if kind == "wav":
        raw.rename(p)
    else:
        r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error",
                            "-i", str(raw), "-ar", "44100", "-ac", "1",
                            "-b:a", "64k", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        raw.unlink(missing_ok=True)
    return p


def _dur(path) -> float:
    from pathlib import Path
    from mnema.core.audio import ffprobe_duration
    return ffprobe_duration(Path(str(path)))


@needs_ffmpeg
def test_audio_trim_silence_trims_head_and_tail(env, tmp_path):
    from pathlib import Path
    from mnema.core.audio import trim_silence
    src = tmp_path / "src.wav"
    sr = 16000
    data = [0] * (sr * 2)
    amp, f = 12000, 440.0
    data += [int(amp * math.sin(2 * math.pi * f * i / sr)) for i in range(sr * 4)]
    data += [0] * (sr * 2)
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(data)}h", *data))
    dst = tmp_path / "dst.wav"
    assert trim_silence(src, dst, pad_s=0.0) is True
    d = _dur(dst)
    assert 3.8 <= d <= 4.4  # 4 s речи, ±кадр


@needs_ffmpeg
def test_audio_trim_silence_no_silence_returns_false(env, tmp_path):
    from pathlib import Path
    from mnema.core.audio import trim_silence
    src = tmp_path / "src.wav"
    sr = 16000
    amp, f = 12000, 440.0
    data = [int(amp * math.sin(2 * math.pi * f * i / sr)) for i in range(sr * 6)]
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(data)}h", *data))
    dst = tmp_path / "dst.wav"
    assert trim_silence(src, dst, pad_s=0.0) is False
    assert not dst.exists()


@needs_ffmpeg
def test_audio_trim_silence_all_silence_returns_false(env, tmp_path):
    from pathlib import Path
    from mnema.core.audio import trim_silence
    src = tmp_path / "src.wav"
    sr = 16000
    data = [0] * (sr * 5)
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(data)}h", *data))
    dst = tmp_path / "dst.wav"
    assert trim_silence(src, dst) is False
    assert not dst.exists()


@needs_ffmpeg
def test_export_recording_trims_silence(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_PAD_S", "0")
    jid = _mkjob(topic="Tishina", ended_ts=DAY_UTC)
    _mk_real_audio(jid, seconds=8.0, lead_s=2.0, tail_s=2.0, kind="wav")
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Tishina.wav"
    assert dst.is_file()
    assert 3.8 <= _dur(dst) <= 4.4
    assert any(e.event == "audio_exported" and "обрезана" in (e.detail or "")
               for e in _events(jid))


@needs_ffmpeg
def test_export_recording_trims_silence_mp3(env, monkeypatch, tmp_path):
    """То же для mp3 (основной выгрузной формат): проверка mp3-этапов ffmpeg."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_PAD_S", "0")
    jid = _mkjob(topic="Mp3 tishina", ended_ts=DAY_UTC)
    _mk_real_audio(jid, seconds=8.0, lead_s=2.0, tail_s=2.0, kind="mp3")
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Mp3 tishina.mp3"
    assert dst.is_file()
    assert 3.8 <= _dur(dst) <= 4.8


@needs_ffmpeg
def test_export_recording_no_silence_copies_bytes(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Bez tishiny", ended_ts=DAY_UTC)
    src = _mk_real_audio(jid, seconds=6.0, lead_s=0.0, tail_s=0.0, kind="wav")
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Bez tishiny.wav"
    assert dst.read_bytes() == src.read_bytes()
    assert any(e.event == "audio_exported"
               and "обрезана" not in (e.detail or "")
               for e in _events(jid))


@needs_ffmpeg
def test_export_trim_killswitch(env, monkeypatch, tmp_path):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    jid = _mkjob(topic="Ne rezh'", ended_ts=DAY_UTC)
    src = _mk_real_audio(jid, seconds=8.0, lead_s=2.0, tail_s=2.0, kind="wav")
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Ne rezh'.wav"
    assert dst.read_bytes() == src.read_bytes()
    assert abs(_dur(dst) - 8.0) < 0.3


@needs_ffmpeg
def test_export_trim_failure_falls_back_to_copy(env, monkeypatch, tmp_path):
    """Trim даёт исключение → выгружаем оригинал как есть, без error'а."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    jid = _mkjob(topic="Oshibka trim", ended_ts=DAY_UTC)
    src = _mk_real_audio(jid, seconds=8.0, kind="wav")

    def boom(*a, **kw):
        raise RuntimeError("ffmpeg upal")
    monkeypatch.setattr("mnema.core.audio.trim_silence", boom)
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Oshibka trim.wav"
    assert dst.read_bytes() == src.read_bytes()
    assert not any(e.event == "export_error" for e in _events(jid))


@needs_ffmpeg
def test_export_trimmpotent_and_retrims_on_source_change(env, monkeypatch,
                                                         tmp_path):
    """Повтор без изменения источника — тот же путь и файлы; новый источник
    (split-перезапись) — перевыгрузка с новым размером."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_PAD_S", "0")
    jid = _mkjob(topic="Repriz", ended_ts=DAY_UTC)
    src = _mk_real_audio(jid, seconds=8.0, kind="wav")
    assert export.export_recording(jid) is True
    first = _job_export(jid)["audio"]
    assert export.export_recording(jid) is True
    assert _job_export(jid)["audio"] == first
    d = tmp_path / "share" / "30.09.26"
    assert sorted(f.name for f in d.iterdir()) == ["Repriz.wav"]
    src.write_bytes(b"")  # идём новый (пустой) источник → не выгружаемся
    assert export.export_recording(jid) is False
    _mk_real_audio(jid, seconds=12.0, lead_s=3.0, tail_s=3.0, kind="wav")
    assert export.export_recording(jid) is True
    assert _job_export(jid)["audio"] == first  # тот же stem/перезапись
    assert 5.8 <= _dur(d / "Repriz.wav") <= 6.4



def test_export_unavailable_dir_records_error(env, monkeypatch, tmp_path):
    from mnema.core import export
    # EXPORT_DIR задан, но это файл, а не каталог -> export_configured False
    bad = tmp_path / "not-a-dir"
    bad.write_text("x")
    monkeypatch.setenv("EXPORT_DIR", str(bad))
    jid = _mkjob(ended_ts=DAY_UTC)
    _mk_audio(jid)
    assert export.export_recording(jid) is False
    evs = [e.event for e in _events(jid)]
    assert "export_error" in evs
    assert (_job_export(jid) or {}).get("attempts") == 1


def test_atomic_copy_uses_unique_temp_names(env, monkeypatch, tmp_path):
    from mnema.core import export
    src = tmp_path / "src.mp3"
    dst = tmp_path / "dst.mp3"
    src.write_bytes(b"data")
    temp_names = []
    real_copy = export.shutil.copyfile

    def spy(a, b):
        temp_names.append(Path(b).name)
        return real_copy(a, b)

    monkeypatch.setattr(export.shutil, "copyfile", spy)
    export._atomic_copy(src, dst, 1)
    export._atomic_copy(src, dst, 1)
    assert len(temp_names) == 2
    assert temp_names[0] != temp_names[1]
    assert not list(tmp_path.glob(".dst.mp3.part-*"))


def test_retention_keeps_unexported_job(env, monkeypatch, tmp_path):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.pipeline import retention_purge

    share = tmp_path / "share"
    share.mkdir()
    (share / ".mnema-export").write_text("")  # подтверждённая цель выгрузки
    exported = share / "x.mp3"
    exported.write_bytes(b"ID3audio")
    monkeypatch.setenv("EXPORT_DIR", str(share))
    monkeypatch.setenv("RETENTION_DAYS", "1")
    jid = _mkjob(ended_ts=DAY_UTC, status="done")
    _mk_audio(jid)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    with get_session() as s:
        s.get(Job, jid).created_ts = old
        s.commit()
    assert retention_purge() == 0
    with get_session() as s:
        s.get(Job, jid).export_json = {"audio": str(exported)}
        s.commit()
    assert retention_purge() == 1


def test_trim_key_changes_with_trim_settings(env, monkeypatch):
    from mnema.core import export
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "1")
    monkeypatch.setenv("EXPORT_TRIM_PAD_S", "0.5")
    first = export._trim_key()
    monkeypatch.setenv("EXPORT_TRIM_PAD_S", "1.0")
    assert export._trim_key() != first
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    assert export._trim_key() == "off"


# ------------------------------------------------------- звук разделённых встреч
def _mark_split_parent(job_id: int, boundary: float = 10.0) -> None:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = s.get(Job, job_id)
        job.split_json = {"boundaries": [
            {"t": boundary, "confidence": 0.9,
             "topic_before": job.topic or "", "topic_after": "Part 2"}]}
        s.commit()


def _set_parent(job_id: int, parent_id: int) -> None:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        s.get(Job, job_id).parent_job_id = parent_id
        s.commit()


def test_split_audio_disabled_exports_full_parent_and_skips_child(env,
                                                                  monkeypatch,
                                                                  tmp_path):
    """EXPORT_SPLIT_AUDIO=0: родитель — полная запись, аудио потомка не выгружается."""
    from mnema.core import export
    from mnema.worker.tasks import _job_paths
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    monkeypatch.setenv("EXPORT_SPLIT_AUDIO", "0")
    jid = _mkjob(topic="Split parent", ended_ts=DAY_UTC)
    p = _job_paths(jid)
    p["mp3"].write_bytes(b"TRUNCATED-PART-1")
    p["full_mp3"].write_bytes(b"FULL-ORIGINAL-RECORDING")
    _mark_split_parent(jid)
    cid = _mkjob(topic="Split child", ended_ts=DAY_UTC)
    _mk_audio(cid, content=b"CHILD-AUDIO")
    _set_parent(cid, jid)

    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Split parent.mp3"
    assert dst.read_bytes() == b"FULL-ORIGINAL-RECORDING"
    assert _job_export(jid)["audio_mode"] == "full"
    assert export.export_recording(cid) is False
    assert not (tmp_path / "share" / "30.09.26" / "Split child.mp3").exists()


def test_split_audio_enabled_exports_each_part(env, monkeypatch, tmp_path):
    """EXPORT_SPLIT_AUDIO=1 (по умолчанию): у каждой части свой файл."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    monkeypatch.delenv("EXPORT_SPLIT_AUDIO", raising=False)
    jid = _mkjob(topic="Split parent", ended_ts=DAY_UTC)
    _mk_audio(jid, content=b"PART-1")
    _mark_split_parent(jid)
    cid = _mkjob(topic="Split child", ended_ts=DAY_UTC)
    _mk_audio(cid, content=b"PART-2")
    _set_parent(cid, jid)

    assert export.export_recording(jid) is True
    assert export.export_recording(cid) is True
    d = tmp_path / "share" / "30.09.26"
    assert (d / "Split parent.mp3").read_bytes() == b"PART-1"
    assert (d / "Split child.mp3").read_bytes() == b"PART-2"
    assert _job_export(cid)["audio_mode"] == "split"


def test_retry_reexports_parent_after_split_truncates_source(env, monkeypatch,
                                                             tmp_path):
    """Неудачная выгрузка после split не должна застревать: изменившийся
    источник родителя (полный -> часть 1) снова попадает в ретраи."""
    from mnema.core import export
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()
    monkeypatch.setenv("EXPORT_TRIM_SILENCE", "0")
    monkeypatch.delenv("EXPORT_SPLIT_AUDIO", raising=False)
    jid = _mkjob(topic="Split retry", ended_ts=DAY_UTC, status="done")
    src = _mk_audio(jid, content=b"FULL" * 8)
    assert export.export_recording(jid) is True
    dst = tmp_path / "share" / "30.09.26" / "Split retry.mp3"
    assert dst.read_bytes() == b"FULL" * 8

    src.write_bytes(b"PART" * 4)          # split усек meeting.mp3
    _mark_split_parent(jid)
    assert export.retry_pending_exports() == 1
    assert dst.read_bytes() == b"PART" * 4
    assert _job_export(jid)["audio_mode"] == "split"


def test_export_kill_switches_understand_false(monkeypatch):
    """Аудит 12.2026: раньше отключало только "0"; "false"/"off"/"no"/""
    молча оставались включёнными. Теперь — единый settings.get_bool."""
    from mnema.core import export
    for key, fn in (("EXPORT_TRIM_SILENCE", export.trim_silence_enabled),
                    ("EXPORT_SPLIT_AUDIO", export.split_audio_enabled)):
        monkeypatch.delenv(key, raising=False)
        assert fn() is True, key
        for value in ("0", "false", "off", "no", "", "FALSE", "Off"):
            monkeypatch.setenv(key, value)
            assert fn() is False, (key, value)
        for value in ("1", "true", "yes", "on"):
            monkeypatch.setenv(key, value)
            assert fn() is True, (key, value)
