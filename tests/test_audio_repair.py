"""Тесты ремонта повреждённой записи (регрессия job 17).

Ключевой паттерн: MediaRecorder-без-cues (Streamed) webm — ffprobe даёт
N/A/0, но полный декод считывает весь payload. mkvmerge такого «чинит» до
72 с из 3980 с (34 MB -> 973 KB), поэтому repair сравнивает варианты по полному
декоду. Тестам нужны ffmpeg/ffprobe; mkvmerge опционален.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="нужен ffmpeg/ffprobe")


def _streamed_webm(path: Path, seconds: int = 6) -> Path:
    """webm без cues/duration (как у Chrome MediaRecorder): pipe-вывод,
    probe даёт N/A, декодер считывает до конца."""
    data = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}",
         "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", "-f", "webm",
         "pipe:1"], capture_output=True)
    data.check_returncode()
    path.write_bytes(data.stdout)
    return path


def _cluster_offsets(data: bytes) -> list[int]:
    return [m.start() for m in re.finditer(re.escape(b"\x1f\x43\xb6\x75"), data)]


def _probe_duration(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                        "-show_format", str(path)], capture_output=True, text=True)
    import json
    try:
        return float(json.loads(r.stdout)["format"]["duration"])
    except (ValueError, KeyError):
        return 0.0


@needs_ffmpeg
def test_decoded_duration_chitaet_stream_bez_probe(tmp_path):
    """Streamed webm: probe=0, но decoded_duration_s даёт реальную длительность."""
    from mnema.core.audio import decoded_duration_s
    p = tmp_path / "s.webm"
    _streamed_webm(p, 6)
    assert _probe_duration(p) == 0.0        # контейнер без Duration
    d = decoded_duration_s(p)
    assert 4.5 <= d <= 7.5                  # декод всё видит


@needs_ffmpeg
def test_decoded_duration_garbage_i_otsutstviye_dayut_nol(tmp_path):
    from mnema.core.audio import decoded_duration_s
    bad = tmp_path / "bad.webm"
    bad.write_bytes(b"garbage" * 200)
    assert decoded_duration_s(bad) == 0.0
    assert decoded_duration_s(tmp_path / "net.webm") == 0.0


@needs_ffmpeg
def test_repair_ne_syedaet_payload_streama(tmp_path):
    """Регрессия job 17: repair не должен съедать payload. Подогрев:
    streamed webm (probe=0) — после repair probe работает и длительность
    сохранена, а не скорректирована до обрыва."""
    from mnema.core.audio import repair_webm, decoded_duration_s
    p = tmp_path / "raw.webm"
    _streamed_webm(p, 6)
    src_dec = decoded_duration_s(p)
    assert repair_webm(p) is True
    assert decoded_duration_s(p) >= src_dec - 0.5
    # после ремонта probe обязан работать (чистый контейнер с индексом)
    assert _probe_duration(p) >= src_dec - 1.0


@needs_ffmpeg
def test_repair_garbage_ne_lonit_fayl(tmp_path):
    """Нечитаемый файл: repair возвращает False, сырьё на месте, null-
    плитки (fffix/fixed) не рвутся."""
    from mnema.core.audio import repair_webm
    p = tmp_path / "raw.webm"
    p.write_bytes(os.urandom(4096))
    repair_webm(p)
    assert p.exists()
    leftovers = [f.name for f in tmp_path.iterdir() if f != p]
    assert leftovers == []


@needs_ffmpeg
def test_repaired_pick_regessiya_mkvmerge_kanibal():
    """Unit: сырьё 3980 с против mkvmerge-«починенного» 72 с — выигрывает
    сырьё; fix в пределах slack выгорает бонусом, дефицит > slack — нет."""
    from pathlib import Path as P
    from mnema.core.audio import repaired_pick
    assert repaired_pick([(P("raw"), 3980.0, False), (P("mkv"), 72.0, True)])[0] == P("raw")
    assert repaired_pick([(P("raw"), 100.0, False), (P("fix"), 99.9, True)])[0] == P("fix")
    assert repaired_pick([(P("raw"), 200.0, False), (P("fix"), 139.9, True)])[0] == P("raw")
    assert repaired_pick([(P("raw"), 0.0, False), (P("fix"), 72.0, True)])[0] == P("fix")
    assert repaired_pick([(P("a"), 0.0, False), (P("b"), 0.0, True)]) is None
    assert repaired_pick([]) is None


@needs_ffmpeg
def test_repair_obryv_posle_poloviny_sochnyaet_dekodiruyemoe(tmp_path):
    """Оборванный streamed-webm: полный декод съедает до обрыва; repair сохраняет
    это декодируемое (не сжимает до одного кластера)."""
    from mnema.core.audio import repair_webm, decoded_duration_s
    full = tmp_path / "full.webm"
    _streamed_webm(full, 6)
    data = full.read_bytes()
    offs = _cluster_offsets(data)
    assert len(offs) >= 4
    cut = tmp_path / "cut.webm"
    cut.write_bytes(data[:offs[len(offs) // 2]])
    cut_dec = decoded_duration_s(cut)
    assert cut_dec > 0  # декод до обрыва работает
    assert repair_webm(cut) is True
    assert decoded_duration_s(cut) >= cut_dec - 0.5
