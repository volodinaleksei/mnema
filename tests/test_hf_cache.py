"""HF/torch-кэш должен принадлежать uid контейнера (10001)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_entrypoint_chowns_hf_and_torch_cache():
    text = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "/home/mnema/.cache/huggingface" in text
    assert "/home/mnema/.cache/torch" in text
    assert "chown mnema:mnema" in text


def test_python_images_create_cache_dirs_for_mnema():
    for name in ("Dockerfile.python", "Dockerfile.python.gpu"):
        text = (ROOT / "docker" / name).read_text(encoding="utf-8")
        assert "/home/mnema/.cache/huggingface" in text, name
        assert "/home/mnema/.cache/torch" in text, name
