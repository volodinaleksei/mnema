"""Повреждённый файл секретов не должен молча затираться."""
import pytest


def test_app_secrets_corrupt_file_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from mnema.core import app_secrets
    path = app_secrets._store_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not-json", encoding="utf-8")
    assert app_secrets.get_secret("SMTP_PASSWORD") is None
    with pytest.raises(RuntimeError, match="повреждён"):
        app_secrets.set_secret("SMTP_PASSWORD", "new")
    assert path.read_text(encoding="utf-8") == "{not-json"


def test_meeting_pwd_store_corrupt_file_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from mnema.core import secrets_store
    path = secrets_store._store_path()
    path.write_text("[not-an-object]", encoding="utf-8")
    assert secrets_store.get_pwd("pwdref:x") is None
    with pytest.raises(RuntimeError, match="повреждён"):
        secrets_store.store_pwd("job", "secret")
    assert path.read_text(encoding="utf-8") == "[not-an-object]"


def test_secrets_write_fsyncs(tmp_path, monkeypatch):
    """Аудит 12.2026: temp+rename без fsync — после потери питания рабочий
    файл мог остаться переименованным, но пустым. Проверяем, что содержимое
    и каталог сбрасываются на носитель до/после подмены."""
    import os as _os
    from mnema.core import secrets_store
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    fsynced: list[int] = []
    real_fsync = _os.fsync

    def spy(fd):
        fsynced.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(_os, "fsync", spy)
    secrets_store.store_pwd("pwdref-1", "secret-pwd")
    # temp-файл (содержимое) + каталог до подмены + каталог после rename
    assert len(fsynced) >= 3
    path = secrets_store._store_path()
    assert "secret-pwd" in path.read_text(encoding="utf-8")
    # app_secrets (настройки-секреты) — тот же путь записи
    from mnema.core import app_secrets
    calls: list[int] = []

    def spy2(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(_os, "fsync", spy2)
    app_secrets.set_secret("SMTP_PASSWORD", "smtp-secret")
    assert len(calls) >= 2  # file + dir до replace + dir после (min 2 вызова)
