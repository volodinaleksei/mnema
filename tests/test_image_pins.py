"""Базовые образы Python/web-bot закреплены по digest."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_python_and_node_images_are_digest_pinned():
    python = (ROOT / "docker" / "Dockerfile.python").read_text(encoding="utf-8")
    webbot = (ROOT / "docker" / "Dockerfile.webbot").read_text(encoding="utf-8")
    assert "@sha256:" in python
    assert "@sha256:" in webbot
