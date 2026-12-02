"""Каталог секретов 0700 и файлы 0600, включая legacy-файлы."""
import stat


def test_secret_stores_have_private_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from mnema.core import app_secrets, secrets_store
    app_secrets.set_secret("SMTP_PASSWORD", "x")
    secrets_store.store_pwd("job", "p")
    d = tmp_path / "secrets"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE((d / "app_secrets.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((d / "meeting_pwd.json").stat().st_mode) == 0o600


def test_legacy_secret_file_permissions_are_fixed_on_read(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from mnema.core import app_secrets
    path = app_secrets._store_path()
    path.parent.mkdir(parents=True)
    path.write_text('{"SMTP_PASSWORD": "x"}', encoding="utf-8")
    path.chmod(0o644)
    assert app_secrets.get_secret("SMTP_PASSWORD") == "x"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
