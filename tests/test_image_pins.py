"""Базовые образы Python/web-bot/CUDA закреплены по digest."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_python_and_node_images_are_digest_pinned():
    python = (ROOT / "docker" / "Dockerfile.python").read_text(encoding="utf-8")
    webbot = (ROOT / "docker" / "Dockerfile.webbot").read_text(encoding="utf-8")
    assert "@sha256:" in python
    assert "@sha256:" in webbot


def test_gpu_cuda_image_is_digest_pinned():
    gpu = (ROOT / "docker" / "Dockerfile.python.gpu").read_text(encoding="utf-8")
    froms = re.findall(r"^FROM\s+nvidia/cuda:(\S+)$", gpu, flags=re.MULTILINE)
    assert froms, "FROM nvidia/cuda не найден"
    for ref in froms:
        assert "@sha256:" in ref, ref
        assert len(ref.split("@sha256:", 1)[1]) == 64, ref
