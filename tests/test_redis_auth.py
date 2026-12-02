"""Redis: пароль не должен попадать в argv, очередь — в AOF."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_redis_password_not_passed_in_argv():
    entry = (ROOT / "docker" / "redis-entry.sh").read_text(encoding="utf-8")
    ping = (ROOT / "docker" / "redis-ping.sh").read_text(encoding="utf-8")
    assert "--requirepass" not in entry
    assert "redis-server /tmp/redis.conf" in entry
    assert "-a " not in ping
    assert "REDISCLI_AUTH" in ping


def test_redis_enables_append_only():
    entry = (ROOT / "docker" / "redis-entry.sh").read_text(encoding="utf-8")
    assert "appendonly yes" in entry
