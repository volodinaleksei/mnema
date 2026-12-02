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
