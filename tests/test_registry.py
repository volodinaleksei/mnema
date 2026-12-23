import re
import subprocess
import sys
from pathlib import Path

import pytest

from mnema.core import registry

ROOT = Path(__file__).resolve().parents[1]

_COMPOSE_INTERP = re.compile(r"^\$\{([A-Z][A-Z0-9_]*):-([^}]*)\}$")
_MEM_LIMIT_KEYS = ("API_MEM_LIMIT", "WORKER_MEM_LIMIT", "RECORD_MEM_LIMIT",
                   "LLM_PROXY_MEM_LIMIT")
_CPU_KEYS = ("API_CPUS", "WORKER_CPUS", "RECORD_CPUS", "LLM_PROXY_CPUS")
_PUBLISH_BIND_KEYS = ("API_PUBLISH_BIND", "VNC_PUBLISH_BIND",
                      "LLM_PROXY_PUBLISH_BIND")


def _compose_text() -> str:
    return (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def _compose_resource_defaults() -> dict[str, str]:
    """Ресурсные ключи compose -> дефолт из `${KEY:-default}`.

    PyYAML не входит в requirements, а строки compose простые — разбираем
    текст построчно (как test_perimeter_defaults).
    """
    defaults: dict[str, str] = {}
    for line in _compose_text().splitlines():
        stripped = line.strip()
        for field in ("mem_limit:", "cpus:"):
            if not stripped.startswith(field):
                continue
            m = _COMPOSE_INTERP.match(stripped[len(field):].strip())
            assert m, f"неожиданный формат {field}: {stripped}"
            defaults[m.group(1)] = m.group(2)
    return defaults


def _compose_publish_bind_defaults() -> dict[str, str]:
    return dict(re.findall(
        r"\$\{((?:API|VNC|LLM_PROXY)_PUBLISH_BIND):-([^}]*)\}",
        _compose_text()))


def test_registry_names_unique():
    names = [k.name for b in registry.REGISTRY for k in b.keys]
    assert len(names) == len(set(names))


def test_registry_index_consistent():
    assert set(registry.KEY_INDEX) == {k.name for b in registry.REGISTRY for k in b.keys}


def test_required_keys_per_tz():
    required = {k.name for b in registry.REGISTRY for k in b.keys
                if k.klass == registry.REQUIRED}
    assert required == {"ZOOM_PROFILE_DIR", "SMTP_HOST", "NOTIFY_EMAIL_TO", "ARCHIVE_DIR"}


def test_preflight_empty_config_fails_with_key_names():
    errs = registry.preflight(env={})
    assert len(errs) == 4
    for e in errs:
        key = e.split(" ", 2)[1]
        assert key in registry.KEY_INDEX
        assert ".env.example" in e
        # ошибка именует КЛЮЧ, не значение
        assert "changeme" not in e


def test_preflight_full_config_passes():
    env = {k.name: "x" for k in registry.KEY_INDEX.values()}
    assert registry.preflight(env=env) == []


def test_capability_service_starts_without_keys():
    env = {k.name: "x" for k in registry.KEY_INDEX.values()}
    env["LLM_BASE_URL"] = ""
    env["ASR_BASE_URL"] = ""
    assert registry.preflight(env=env) == []


def test_capability_state(llm_env_clean):
    import os
    for var in ("LLM_BASE_URL", "LLM_MODEL", "ASR_BASE_URL"):
        os.environ.pop(var, None)
    assert registry.state_for("llm")["state"] == "not_configured"
    assert registry.state_for("asr")["state"] == "not_configured"
    os.environ["LLM_BASE_URL"] = "http://ai:11434/v1"
    os.environ["LLM_MODEL"] = "m1"
    st = registry.state_for("llm")
    assert st["state"] == "configured" and st["model"] == "m1"


def test_env_example_drift_test():
    """.env.example в репозитории = генерация реестра."""
    expected = registry.render_env_example()
    actual = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert actual == expected, (
        ".env.example устарел - переделать: python -m mnema.core.registry > .env.example")


def test_env_example_no_battle_placeholders():
    for b in registry.REGISTRY:
        for k in b.keys:
            if k.secret:
                assert not (k.default or ""), f"{k.name} secret не должен иметь bootstrap-значение"
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for bad in ("changeme", "CHANGEME", "secret123"):
        assert bad not in text


def test_no_declared_but_unread_keys():
    """P2-12: реестр не обещает настроек, которые код нигде не читает.

    RELOGIN_DUE_DAYS/DND_CRON/SMTP_PASSWORD_REF попадали в .env.example, но
    ни один модуль их не читал, а README обещал relogin-напоминания. Проверка
    держит реестр и документацию синхронными с кодом.
    """
    names = {k.name for b in registry.REGISTRY for k in b.keys}
    assert names.isdisjoint({"RELOGIN_DUE_DAYS", "DND_CRON",
                             "SMTP_PASSWORD_REF"})
    # рабочий аналог остаётся: ежедневный health-check Zoom-сессии
    assert "SESSION_HEALTHCRON" in names
    # мёртвый вид уведомления не должен быть дефолтом NOTIFY_EVENTS
    assert "session_relogin_due" not in registry.KEY_INDEX[
        "NOTIFY_EVENTS"].default


def test_preflight_exclude_skips_foreign_key():
    errs = registry.preflight(env={}, exclude=("ZOOM_PROFILE_DIR",))
    assert len(errs) == 3
    assert all("ZOOM_PROFILE_DIR" not in e for e in errs)


def test_resource_limits_match_compose():
    """P2-3: дефолты registry = `${VAR:-дефолт}` в docker-compose.yml.

    Реестр — SSOT для .env.example; если registry пишет «без лимита», а
    compose подставляет 4g/16g, документация врёт.
    """
    compose_defaults = _compose_resource_defaults()
    for name in _MEM_LIMIT_KEYS + _CPU_KEYS:
        assert name in compose_defaults, f"{name} не найден в compose"
        assert registry.KEY_INDEX[name].default == compose_defaults[name], (
            f"{name}: registry {registry.KEY_INDEX[name].default!r} != "
            f"compose {compose_defaults[name]!r}")


def test_mem_limit_if_empty_matches_compose_default():
    """P2-3: описание «если пусто» не должно противоречить compose.

    Пустое значение = `:-` в compose, т.е. дефолт; «без лимита» — неверно.
    """
    compose_defaults = _compose_resource_defaults()
    for name in _MEM_LIMIT_KEYS:
        key = registry.KEY_INDEX[name]
        assert compose_defaults[name] in key.if_empty
        assert "без лимита" not in key.if_empty


def test_publish_bind_defaults_match_compose():
    """P2-3: loopback-дефолт registry совпадает с compose-интерполяцией."""
    compose_defaults = _compose_publish_bind_defaults()
    for name in _PUBLISH_BIND_KEYS:
        assert registry.KEY_INDEX[name].default == "127.0.0.1:"
        assert compose_defaults[name] == registry.KEY_INDEX[name].default


def test_publish_bind_empty_value_is_loopback_in_docs():
    """P2-3: пустое значение = 127.0.0.1 (а не «все интерфейсы»).

    Внешний доступ — только явный `0.0.0.0:`/IP с завершающим двоеточием.
    """
    for name in _PUBLISH_BIND_KEYS:
        key = registry.KEY_INDEX[name]
        assert "127.0.0.1" in key.if_empty
        assert "все интерфейсы" not in key.if_empty
        assert "0.0.0.0" in key.comment
