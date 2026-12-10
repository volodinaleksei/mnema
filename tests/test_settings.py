"""Операторские настройки: resolver, валидация, секреты, аудит.

Изоляция: in-memory SQLite + StaticPool (как в test_api_integration),
DATA_DIR — tmp_path, поэтому секреты не трогают /data.
"""
import pathlib
import re
import stat

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from mnema.core import settings


@pytest.fixture()
def store(tmp_path, monkeypatch):
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц

    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SMTP_HOST", "smtp.example")
    monkeypatch.setenv("NOTIFY_EMAIL_TO", "ops@example")
    settings.clear_cache()
    yield
    settings.clear_cache()


def _audit_rows():
    from mnema.core.db import get_session
    from mnema.core.models import SettingsAudit
    with get_session() as s:
        return list(s.scalars(select(SettingsAudit).order_by(SettingsAudit.id)).all())


def test_specs_reference_registry_keys_and_groups():
    names = [s.name for s in settings.SPECS]
    assert len(names) == len(set(names))
    assert set(settings.SPEC_INDEX) <= set(settings.KEY_INDEX)
    group_ids = {g for g, _ in settings.GROUPS}
    assert all(s.group in group_ids for s in settings.SPECS)


def test_secret_specs_are_secret_in_registry():
    for spec in settings.SPECS:
        if spec.secret:
            assert settings.KEY_INDEX[spec.name].secret, spec.name


def test_get_uses_env(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "7")
    assert settings.get("MAIL_POLL_MIN") == "7"
    assert settings.effective("MAIL_POLL_MIN")[1] == "env"


def test_get_uses_registry_default(store, monkeypatch):
    monkeypatch.delenv("MAIL_POLL_MIN", raising=False)
    assert settings.get("MAIL_POLL_MIN") == "5"
    assert settings.effective("MAIL_POLL_MIN") == ("5", "default")


def test_typed_getters(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "7")
    monkeypatch.setenv("SPLIT_MIN_CONFIDENCE", "0.8")
    monkeypatch.setenv("MAIL_SCAN", "yes")
    assert settings.get_int("MAIL_POLL_MIN", 1) == 7
    assert settings.get_float("SPLIT_MIN_CONFIDENCE", 0.7) == 0.8
    assert settings.get_bool("MAIL_SCAN") is True


def test_apply_overrides_env_and_reset_restores_it(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "7")
    settings.apply(values={"MAIL_POLL_MIN": "9"}, actor="test")
    assert settings.get("MAIL_POLL_MIN") == "9"
    assert settings.effective("MAIL_POLL_MIN") == ("9", "ui")

    settings.reset(["MAIL_POLL_MIN"], actor="test")
    assert settings.get("MAIL_POLL_MIN") == "7"
    assert settings.effective("MAIL_POLL_MIN")[1] == "env"


def test_apply_validates_int_bounds(store):
    with pytest.raises(settings.SettingsError) as e:
        settings.apply(values={"MAIL_POLL_MIN": "0"}, actor="test")
    assert e.value.errors[0]["key"] == "MAIL_POLL_MIN"
    assert settings.effective("MAIL_POLL_MIN")[1] != "ui"


def test_apply_allows_empty_auto_port(store):
    settings.apply(values={"MAIL_IMAP_PORT": ""}, actor="test")
    assert settings.effective("MAIL_IMAP_PORT") == ("", "ui")


def test_apply_validates_enum(store):
    with pytest.raises(settings.SettingsError):
        settings.apply(values={"MAIL_IMAP_SECURITY": "plain"}, actor="test")


def test_apply_rejects_empty_required(store):
    with pytest.raises(settings.SettingsError):
        settings.apply(values={"SMTP_HOST": ""}, actor="test")


def test_apply_is_atomic_on_validation_error(store):
    with pytest.raises(settings.SettingsError):
        settings.apply(values={"MAIL_POLL_MIN": "10",
                               "SMTP_PORT": "not-a-number"}, actor="test")
    assert settings.effective("MAIL_POLL_MIN")[1] != "ui"


def test_unknown_key_rejected(store):
    with pytest.raises(settings.SettingsError):
        settings.apply(values={"NOT_A_KEY": "1"}, actor="test")


def test_secret_is_write_only_and_not_in_db(store):
    from mnema.core.db import get_session
    from mnema.core.models import AppSetting

    settings.apply(secrets={"SMTP_PASSWORD": "s3cret"}, actor="test")
    assert settings.get("SMTP_PASSWORD") == "s3cret"
    assert settings.effective("SMTP_PASSWORD") == ("s3cret", "ui")

    item = next(i for g in settings.describe()["groups"]
                for i in g["keys"] if i["name"] == "SMTP_PASSWORD")
    assert item["value"] is None
    assert item["has_value"] is True

    with get_session() as s:
        assert s.get(AppSetting, "SMTP_PASSWORD") is None

    path = pathlib.Path(store_path := settings.app_secrets._store_path())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, store_path

    audit = [r for r in _audit_rows() if r.key == "SMTP_PASSWORD"]
    assert audit[-1].new_value == "***"
    assert "s3cret" not in (audit[-1].new_value or "")


def test_secret_clear_returns_to_env(store, monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "from-env")
    settings.apply(secrets={"SMTP_PASSWORD": "from-ui"}, actor="test")
    assert settings.get("SMTP_PASSWORD") == "from-ui"
    settings.reset(["SMTP_PASSWORD"], actor="test")
    assert settings.get("SMTP_PASSWORD") == "from-env"


def test_host_change_requires_new_secret(store, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    settings.apply(secrets={"LLM_API_KEY": "k1"}, actor="test")
    with pytest.raises(settings.SettingsError) as exc:
        settings.apply(values={"LLM_BASE_URL": "http://attacker.example"},
                       actor="test")
    assert any(e["key"] == "LLM_BASE_URL" for e in exc.value.errors)
    settings.apply(values={"LLM_BASE_URL": "http://attacker.example"},
                   secrets={"LLM_API_KEY": "k2"}, actor="test")
    assert settings.effective("LLM_BASE_URL")[0] == "http://attacker.example"
    assert settings.get("LLM_API_KEY") == "k2"


def test_host_change_allows_clearing_secret(store, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    settings.apply(secrets={"LLM_API_KEY": "k1"}, actor="test")
    settings.apply(values={"LLM_BASE_URL": "http://other.example"},
                   clear_secrets=["LLM_API_KEY"], actor="test")
    assert settings.get("LLM_API_KEY") == ""


def test_audit_records_old_and_new(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "7")
    settings.apply(values={"MAIL_POLL_MIN": "9"}, actor="alice")
    row = [r for r in _audit_rows() if r.key == "MAIL_POLL_MIN"][-1]
    assert (row.old_value, row.new_value, row.actor) == ("7", "9", "alice")


def test_cache_is_invalidated_immediately(store, monkeypatch):
    monkeypatch.delenv("MAIL_POLL_MIN", raising=False)
    assert settings.get("MAIL_POLL_MIN") == "5"
    settings.apply(values={"MAIL_POLL_MIN": "11"}, actor="test")
    assert settings.get("MAIL_POLL_MIN") == "11"


def test_db_error_falls_back_to_env(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "8")

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(settings, "get_session", boom)
    settings.clear_cache()
    settings.refresh()  # сбой БД не должен ронять чтение env
    assert settings.get("MAIL_POLL_MIN") == "8"


def test_describe_masks_all_secrets(store):
    settings.apply(secrets={"LLM_API_KEY": "key-123"}, actor="test")
    described = settings.describe()
    assert described["count"] == len(settings.SPECS)
    secrets = [i for g in described["groups"] for i in g["keys"] if i["secret"]]
    assert secrets
    assert all(i["value"] is None for i in secrets)
    assert not any("key-123" in str(i) for i in secrets)


def test_no_spec_key_is_still_read_via_os_environ():
    """После интеграции UI-ключи должны читаться через settings.get, иначе
    изменение в UI не подействует. Bootstrap-ключи в SPECS не входят."""
    root = pathlib.Path(__file__).resolve().parents[1] / "mnema"
    for spec in settings.SPECS:
        pattern = re.compile(r'os\.environ(?:\.get)?[\[(]\s*["\']'
                             + re.escape(spec.name) + r'["\']')
        for path in root.rglob("*.py"):
            if path.name in ("registry.py", "settings.py"):
                continue
            assert not pattern.search(path.read_text(encoding="utf-8")), (
                f"{path}: {spec.name} читается мимо settings")


def test_refresh_keeps_last_overlay_when_db_fails(store, monkeypatch):
    settings.apply(values={"MAIL_POLL_MIN": "9"}, actor="test")

    def broken():
        raise RuntimeError("db locked")

    monkeypatch.setattr(settings, "get_session", broken)
    settings.refresh()
    assert settings._overlay().get("MAIL_POLL_MIN") == "9"


def test_host_change_rejected_when_secret_is_in_env(store, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "env-key")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    with pytest.raises(settings.SettingsError) as exc:
        settings.apply(values={"LLM_BASE_URL": "http://attacker.example"},
                       actor="test")
    assert "в .env" in exc.value.errors[0]["error"]
    settings.apply(values={"LLM_BASE_URL": "http://attacker.example"},
                   secrets={"LLM_API_KEY": "new-key"}, actor="test")
    assert settings.get("LLM_API_KEY") == "new-key"


# ------------------------------------------- консистентность БД и секретов


def _store_dir() -> pathlib.Path:
    return pathlib.Path(settings.app_secrets._store_path()).parent


def test_db_commit_failure_keeps_secret_untouched(store, monkeypatch):
    settings.apply(secrets={"SMTP_PASSWORD": "old"}, actor="test")
    audit_before = [(r.id, r.new_value) for r in _audit_rows()
                    if r.key == "SMTP_PASSWORD"]

    from sqlalchemy.orm import Session

    def failing_commit(self):
        raise RuntimeError("db commit failed")

    monkeypatch.setattr(Session, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="db commit failed"):
        settings.apply(secrets={"SMTP_PASSWORD": "new"}, actor="test")

    assert settings.app_secrets.get_secret("SMTP_PASSWORD") == "old"
    assert not list(_store_dir().glob("*.tmp.*"))
    monkeypatch.undo()
    # сбой коммита не оставил ни аудита, ни нового значения
    assert [(r.id, r.new_value) for r in _audit_rows()
            if r.key == "SMTP_PASSWORD"] == audit_before


def test_secret_write_failure_rolls_back_settings(store, monkeypatch):
    settings.apply(values={"MAIL_POLL_MIN": "9"},
                   secrets={"SMTP_PASSWORD": "old"}, actor="test")

    def failing_commit(self):
        raise OSError("disk full")

    monkeypatch.setattr(settings.app_secrets.Edit, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="изменения в БД откатаны"):
        settings.apply(values={"MAIL_POLL_MIN": "12"},
                       secrets={"SMTP_PASSWORD": "new"}, actor="test")

    assert settings.app_secrets.get_secret("SMTP_PASSWORD") == "old"
    from mnema.core.db import get_session
    from mnema.core.models import AppSetting

    with get_session() as s:
        assert s.get(AppSetting, "MAIL_POLL_MIN").value == "9"
    audit = [r for r in _audit_rows() if r.key == "MAIL_POLL_MIN"]
    assert audit[-1].new_value == "9"
    assert not any(r.new_value == "12" for r in audit)
    assert not list(_store_dir().glob("*.tmp.*"))


def test_reset_rolls_back_when_secret_write_fails(store, monkeypatch):
    settings.apply(values={"MAIL_POLL_MIN": "9"},
                   secrets={"SMTP_PASSWORD": "pw"}, actor="test")

    def failing_commit(self):
        raise OSError("disk full")

    monkeypatch.setattr(settings.app_secrets.Edit, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="изменения в БД откатаны"):
        settings.reset(["SMTP_PASSWORD", "MAIL_POLL_MIN"], actor="test")

    assert settings.app_secrets.get_secret("SMTP_PASSWORD") == "pw"
    from mnema.core.db import get_session
    from mnema.core.models import AppSetting

    with get_session() as s:
        assert s.get(AppSetting, "MAIL_POLL_MIN").value == "9"
    assert not list(_store_dir().glob("*.tmp.*"))


def test_apply_writes_settings_and_secrets_atomically(store, monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "7")
    settings.apply(values={"MAIL_POLL_MIN": "17"},
                   secrets={"SMTP_PASSWORD": "pw"}, actor="test")
    assert settings.effective("MAIL_POLL_MIN") == ("17", "ui")
    assert settings.effective("SMTP_PASSWORD") == ("pw", "ui")
    assert not list(_store_dir().glob("*.tmp.*"))
