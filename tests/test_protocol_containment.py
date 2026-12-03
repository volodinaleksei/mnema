"""Containment путей протоколов: чтение/запись только внутри ARCHIVE_DIR/DATA_DIR.

Проверяем safe_protocol_path, refresh_protocol (не пишет вне корней) и выдачу
md через API/UI (запрещённый путь выглядит как отсутствующий файл).
"""
import os

import pytest
from sqlalchemy import create_engine, StaticPool

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401  регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    return tmp_path


@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mk_protocol(job_id: int, md_path: str | None = None,
                 docx_path: str | None = None) -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    with get_session() as s:
        p = Protocol(job_id=job_id, json_data={"topic": "Containment"},
                     md_path=md_path, docx_path=docx_path)
        s.add(p)
        s.commit()
        return p.id


def _mk_job(topic: str = "Containment") -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, status="done")
        s.add(j)
        s.commit()
        return j.id


# --------------------------------------------------------------- safe path
def test_safe_protocol_path_accepts_data_and_archive(env):
    from mnema.core.protocol_md import safe_protocol_path
    inside_data = env / "protocols" / "1" / "protocol.md"
    inside_archive = env / "archive" / "day" / "protocol.md"
    assert safe_protocol_path(inside_data) == inside_data.resolve()
    assert safe_protocol_path(str(inside_archive)) == inside_archive.resolve()


def test_safe_protocol_path_rejects_outside(env, tmp_path_factory):
    from mnema.core.protocol_md import safe_protocol_path
    outside = tmp_path_factory.mktemp("outside") / "protocol.md"
    assert safe_protocol_path(outside) is None
    assert safe_protocol_path("/etc/passwd") is None
    assert safe_protocol_path(env / ".." / "escape.md") is None
    assert safe_protocol_path(None) is None
    assert safe_protocol_path("") is None


def test_safe_protocol_path_rejects_symlink_escape(env, tmp_path_factory):
    from mnema.core.protocol_md import safe_protocol_path
    outside = tmp_path_factory.mktemp("outside") / "secret.md"
    outside.write_text("secret", encoding="utf-8")
    link = env / "link.md"
    link.symlink_to(outside)
    assert safe_protocol_path(link) is None


def test_safe_protocol_path_survives_symlink_loop(env):
    from mnema.core.protocol_md import safe_protocol_path
    a, b = env / "loop-a", env / "loop-b"
    a.symlink_to(b)
    b.symlink_to(a)
    assert safe_protocol_path(a) is None


# ---------------------------------------------------------- refresh/write
def test_refresh_protocol_does_not_write_outside(env, tmp_path_factory):
    from mnema.core.protocol_md import refresh_protocol
    outside = tmp_path_factory.mktemp("outside") / "protocol.md"
    jid = _mk_job()
    pid = _mk_protocol(jid, md_path=str(outside))
    assert refresh_protocol(pid) is False
    assert not outside.exists()
    assert not outside.with_name(outside.name + ".part").exists()


def test_refresh_protocol_keeps_existing_outside_file(env, tmp_path_factory):
    from mnema.core.protocol_md import refresh_protocol
    outside = tmp_path_factory.mktemp("outside") / "protocol.md"
    outside.write_text("ORIGINAL", encoding="utf-8")
    jid = _mk_job()
    pid = _mk_protocol(jid, md_path=str(outside))
    assert refresh_protocol(pid) is False
    assert outside.read_text(encoding="utf-8") == "ORIGINAL"


def test_refresh_protocol_writes_inside_data_dir(env):
    from mnema.core.protocol_md import refresh_protocol
    jid = _mk_job(topic="Inside")
    md = env / "protocols" / str(jid) / "protocol.md"
    pid = _mk_protocol(jid, md_path=str(md))
    assert refresh_protocol(pid) is True
    assert md.is_file()
    assert "# Протокол: Containment" in md.read_text(encoding="utf-8")


def test_refresh_protocol_skips_docx_outside_roots(env, tmp_path_factory):
    from mnema.core.protocol_md import refresh_protocol
    jid = _mk_job()
    md = env / "protocols" / str(jid) / "protocol.md"
    outside_docx = tmp_path_factory.mktemp("outside") / "protocol.docx"
    pid = _mk_protocol(jid, md_path=str(md), docx_path=str(outside_docx))
    assert refresh_protocol(pid) is True
    assert md.is_file()
    assert not outside_docx.exists()


def test_assemble_protocol_refuses_outside_dir(env, tmp_path_factory):
    from mnema.core.protocol_md import assemble_protocol
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
    outside = tmp_path_factory.mktemp("outside") / "protocols"
    with pytest.raises(ValueError):
        assemble_protocol(job, {"topic": "X"}, [], outside)
    assert not outside.exists()


# ---------------------------------------------------------------- api/ui
def test_api_md_outside_roots_is_404_without_disclosure(client, env,
                                                        tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "protocol.md"
    outside.write_text("TOP-SECRET", encoding="utf-8")
    pid = _mk_protocol(_mk_job(), md_path=str(outside))
    r = client.get(f"/api/protocols/{pid}?format=md")
    assert r.status_code == 404
    assert "TOP-SECRET" not in r.text
    assert "запрещ" not in r.text.lower()


def test_api_docx_outside_roots_is_404(client, env, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "protocol.docx"
    outside.write_bytes(b"PK TOP-SECRET")
    pid = _mk_protocol(_mk_job(), docx_path=str(outside))
    r = client.get(f"/api/protocols/{pid}?format=docx")
    assert r.status_code == 404
    assert "TOP-SECRET" not in r.text


def test_api_md_inside_data_dir_is_served(client, env):
    jid = _mk_job()
    md = env / "protocols" / str(jid) / "protocol.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text("# Протокол: OK\n", encoding="utf-8")
    pid = _mk_protocol(jid, md_path=str(md))
    r = client.get(f"/api/protocols/{pid}?format=md")
    assert r.status_code == 200
    assert "Протокол: OK" in r.text


def test_web_protocol_ignores_md_outside_roots(client, env, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "protocol.md"
    outside.write_text("TOP-SECRET", encoding="utf-8")
    pid = _mk_protocol(_mk_job(), md_path=str(outside))
    r = client.get(f"/protocols/{pid}")
    assert r.status_code == 200
    assert "TOP-SECRET" not in r.text
