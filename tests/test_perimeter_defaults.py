"""Безопасные дефолты публикации api/noVNC (loopback, не 0.0.0.0)."""
from pathlib import Path


def test_compose_publishes_api_and_vnc_on_loopback_by_default():
    compose = (Path(__file__).resolve().parent.parent
               / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${API_PUBLISH_BIND:-127.0.0.1:}8000:8000"' in compose
    assert '"${VNC_PUBLISH_BIND:-127.0.0.1:}8080-8100:6080-6100"' in compose


def test_registry_defaults_are_loopback():
    from mnema.core.registry import KEY_INDEX
    assert KEY_INDEX["API_PUBLISH_BIND"].default == "127.0.0.1:"
    assert KEY_INDEX["VNC_PUBLISH_BIND"].default == "127.0.0.1:"


def test_web_bot_cannot_read_database_or_secrets():
    compose = (Path(__file__).resolve().parent.parent
               / "docker-compose.yml").read_text(encoding="utf-8")
    for mount in (
        "./config/web-bot-empty:/data/secrets:ro",
        "./config/web-bot-empty:/data/voice_samples:ro",
        "./config/web-bot-empty:/data/archive:ro",
        "./config/web-bot-empty:/data/uploads:ro",
        "./config/web-bot-empty/db.sqlite:/data/db.sqlite:ro",
    ):
        assert mount in compose


def test_build_context_excludes_local_secrets_and_backups():
    root = Path(__file__).resolve().parent.parent
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    assert "scripts/deploy-gpu.local.env" in dockerignore
    assert "*.tar.gz" in dockerignore
    assert "*.sqlite" in gitignore


def test_worker_healthcheck_pings_redis():
    compose = (Path(__file__).resolve().parent.parent
               / "docker-compose.yml").read_text(encoding="utf-8")
    assert "r.ping()" in compose
