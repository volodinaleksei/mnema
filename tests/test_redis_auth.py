"""Redis: пароль не должен попадать в argv, очередь — в AOF."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_redis_password_not_passed_in_argv():
    entry = (ROOT / "docker" / "redis-entry.sh").read_text(encoding="utf-8")
    ping = (ROOT / "docker" / "redis-ping.sh").read_text(encoding="utf-8")
    assert "--requirepass" not in entry
    # конфиг-файл с паролем уникален на запуск и удаляется после старта
    # (аудит 12.2026: файл с паролем не должен жить в /tmp вечно)
    assert "redis-server \"$CONF\"" in entry
    assert "rm -f \"$CONF\"" in entry
    assert "-a " not in ping
    assert "REDISCLI_AUTH" in ping


def test_redis_enables_append_only():
    entry = (ROOT / "docker" / "redis-entry.sh").read_text(encoding="utf-8")
    assert "appendonly yes" in entry


def test_redis_service_does_not_run_as_root():
    """Аудит 12.2026 (H1): штатный ENTRYPOINT образа redis:7 понижает права
    только при $1 == redis-server; наша command — ["sh", redis-entry.sh],
    поэтому redis-server стартовал от root. Единственный способ в этом
    образе (gosu отсутствует) — `user:` в compose."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    lines = compose.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln == "  redis:")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if ln and not ln.startswith("    ") and not ln.startswith("  #"):
            end = i
            break
    block = "\n".join(lines[start:end])
    assert "user: redis" in block, "redis-сервис должен работать от пользователя redis"
