"""VAD (FT-13): Silero если установлен; fallback — RMS порог по PCM.

Возвращает сегменты речи [{t_start, t_end}] с границами по паузе;
короткие (<0.5 s) отбрасываются; длина целей 3-15 s (разрез по максимуму).
"""
from __future__ import annotations

import logging
import os
import tempfile
import time
import wave
from pathlib import Path

from . import settings

log = logging.getLogger("mnema.vad")

TARGET_MAX_S = 15.0
MIN_SPEECH_S = 0.5

VAD_CHUNK_DEFAULT_S = 600.0
VAD_CHUNK_MIN_S = 30.0


def _retry_sec() -> float:
    try:
        return max(0.0, float(settings.get("VAD_RETRY_SEC", "600")))
    except ValueError:
        return 600.0


def _vad_chunk_s() -> float:
    """Длина куска Silero VAD: VAD_CHUNK_S (default 600 s, минимум 30 s).

    Полный read_audio длинной встречи — десятки GB PCM в RAM (OOM). Кусок
    ограничивает пик памяти размером chunk, а не всей записи."""
    try:
        return max(VAD_CHUNK_MIN_S,
                   float(settings.get("VAD_CHUNK_S", "600")))
    except (TypeError, ValueError):
        return VAD_CHUNK_DEFAULT_S


def _chunk_ranges(nframes: int, sr: int, chunk_s: float) -> list[tuple[float, int]]:
    """Разбиение WAV на куски без перекрытия: [(offset_s, n_frames)].

    Чистая функция (без I/O) — общая для Silero VAD и локального
    faster-whisper. Смещения абсолютные, в секундах, чтобы сегменты куска
    можно было сдвинуть на время встречи."""
    if nframes <= 0 or sr <= 0:
        return []
    per = max(1, int(max(0.0, chunk_s) * sr))
    return [(pos / sr, min(per, nframes - pos))
            for pos in range(0, nframes, per)]


def segment_speech(wav: Path) -> list[dict]:
    """VAD-согласованный; OVERRIDE: VAD=energy (tests/без модели), как DIARIZER=off."""
    if settings.get("VAD", "").lower() in ("energy", "off", "rms"):
        return _energy_segments(wav)
    backend = _get_silero()
    if backend is not None and wav.exists():
        try:
            return _silero_segments(backend, wav)
        except Exception as e:  # noqa: BLE001 — energy-fallback, но с логом
            log.warning("silero VAD failed (%s) — energy fallback", e)
    return _energy_segments(wav)


_silero = None
_silero_failed_ts = 0.0


def _get_silero():
    """Silero-модель: None если недоступна; повтор попытки через
    VAD_RETRY_SEC (прежний вечный `= False` кешировал слабость/дисковый
    глитч навсегда и все последующие job тратили качественный VAD)."""
    global _silero, _silero_failed_ts
    if _silero:
        return _silero
    if _silero is False and time.monotonic() - _silero_failed_ts < _retry_sec():
        return None
    try:
        import torch  # noqa: F401
        from silero_vad import load_silero_vad
        _silero = load_silero_vad()
        return _silero
    except Exception as e:  # noqa: BLE001
        log.warning("silero VAD unavailable (%s); retry in %ds",
                    e, int(_retry_sec()))
        _silero = False
        _silero_failed_ts = time.monotonic()
        return None


def _silero_segments(model, wav: Path) -> list[dict]:
    """Silero по кускам через временные WAV: память O(VAD_CHUNK_S), не O(встреча).

    read_audio на всей встрече держал PCM в RAM (3 ч ≈ 690 MB float32 и больше
    при копиях). Каждый кусок режется `_wav_slice_inproc` (PCM16 mono 16k),
    таймстемпы сдвигаются на offset и склеиваются; не-PCM → исключение, и
    `segment_speech` делает безопасный energy-fallback."""
    from silero_vad import get_speech_timestamps, read_audio
    sr = 16000
    try:
        with wave.open(str(wav), "rb") as w:
            rate = w.getframerate()
            nframes = w.getnframes()
            pcm_ok = (w.getnchannels() == 1 and w.getsampwidth() == 2
                      and rate == sr)
    except Exception as e:  # noqa: BLE001 — не WAV/битый файл → energy
        raise RuntimeError(f"Silero VAD: WAV не читается ({e})") from e
    if not pcm_ok:
        raise RuntimeError("Silero VAD: нужен PCM16 mono 16 kHz")
    if nframes <= 0:
        return []
    raw: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="mnema-vad-") as td:
        for offset, take in _chunk_ranges(nframes, rate, _vad_chunk_s()):
            dst = Path(td) / f"chunk_{int(round(offset * rate))}.wav"
            if not _wav_slice_inproc(wav, offset, take / rate, dst):
                raise RuntimeError("Silero VAD: не удалось нарезать WAV")
            chunk = read_audio(str(dst))
            for t in get_speech_timestamps(chunk, model, sampling_rate=sr):
                raw.append({"t_start": offset + t["start"] / sr,
                            "t_end": offset + t["end"] / sr})
    return _merge_and_split(_postprocess(raw), sr)


def _energy_segments(wav: Path) -> list[dict]:
    """Гистерезисный RMS VAD без dependency: 30 мс шкалы, порог от noise-floor.

    Median*3 лагала на длинных записях с плотной речью (median сама
    оказывалась речевой). Noise floor = p10, уровень речи = p90; high/low
    пороги дают устойчивый start/stop на шуме.
    """
    try:
        with wave.open(str(wav), "rb") as w:
            sr = w.getframerate()
            n = w.getnframes()
    except Exception:  # noqa: BLE001
        return []
    struct_mod = __import__("struct")
    frame = max(1, int(sr * 0.03))
    energies: list[float] = []
    # По-токенное чтение (не всего файла в RAM): 3-часовая запись — ~330 MB
    # сырых байтов; при memory-limit контейнера это OOM.
    step_frames = frame * 50
    with wave.open(str(wav), "rb") as w:
        for base in range(0, n, step_frames):
            chunk = w.readframes(min(step_frames, n - base))
            cnt = len(chunk) // 2
            for i in range(0, cnt, frame):
                sub = chunk[i * 2:(i + frame) * 2]
                m = len(sub) // 2
                if m == 0:
                    break
                samples = struct_mod.unpack(f"<{m}h", sub[: 2 * m])
                if not samples:
                    break
                energies.append((sum(s * s for s in samples) / m) ** 0.5)
    if not energies:
        return []
    hi, lo = energy_thresholds(energies)
    voice = _hysteresis_flags(energies, hi, lo)
    segs: list[dict] = []
    start = None
    for i, v in enumerate(voice):
        t = i * 0.03
        if v and start is None:
            start = t
        elif not v and start is not None:
            if t - start >= MIN_SPEECH_S / 2:
                segs.append({"t_start": start, "t_end": t})
            start = None
    if start is not None:
        segs.append({"t_start": start, "t_end": len(energies) * 0.03})
    return _merge_and_split(_postprocess(segs), sr)


def energy_thresholds(energies: list[float]) -> tuple[float, float]:
    """(high, low) по noise-floor/речевому уровню: p10/шум, p90/речь.

    high открывает речевой фрагмент, low замыкает (гистерези — без дрожачка
    на межсловных паузах). Вырожденный случай (тишина всю длину) —
    0.5*max с подом.
    """
    import statistics
    med = statistics.median(energies) or 1
    srt = sorted(energies)
    noise = srt[max(0, int(len(srt) * 0.10))]
    loud = srt[min(len(srt) - 1, int(len(srt) * 0.90))]
    top = srt[-1]
    if loud <= noise * 2:
        high = max(top / 3, med * 2, 200)
    else:
        high = max(loud / 3, noise * 6, 300)
    lo = max(min(high / 3, med), noise * 3, 120)
    return high, lo


def _hysteresis_flags(energies: list[float], hi: float, lo: float) -> list[bool]:
    out: list[bool] = []
    on = False
    for e in energies:
        if not on and e >= hi:
            on = True
        elif on and e < lo:
            on = False
        out.append(on)
    return out


def _merge_and_split(segs: list[dict], sr: int) -> list[dict]:
    """Склейка сегментов с малым зазором (<0.3 s) и разрез слишком длинных."""
    out: list[dict] = []
    for s in segs:
        if out and s["t_start"] - out[-1]["t_end"] < 0.3:
            out[-1]["t_end"] = s["t_end"]
        else:
            out.append(dict(s))
    final: list[dict] = []
    for s in out:
        cur = s["t_start"]
        while s["t_end"] - cur > TARGET_MAX_S:
            final.append({"t_start": cur, "t_end": cur + TARGET_MAX_S})
            cur += TARGET_MAX_S
        if s["t_end"] - cur >= MIN_SPEECH_S:
            final.append({"t_start": cur, "t_end": s["t_end"]})
    return final


def _postprocess(segs: list[dict]) -> list[dict]:
    return [s for s in segs if s["t_end"] - s["t_start"] >= MIN_SPEECH_S]


def _wav_slice_inproc(src: Path, t0: float, dur: float, dst: Path) -> bool:
    """Fast path для extract_wav_slice: PCM16 mono 16 kHz читается напрямую
    через wave — без subprocess'а ffmpeg на каждую фразу. Meeting.wav всегда
    именно такой (-ar 16000 -ac 1 в finalize); фразовых эмбеддингов тысячи
    на встречу, и каждый subprocess — главный проигрыш speaker-этапа."""
    try:
        with wave.open(str(src), "rb") as w:
            if (w.getnchannels() != 1 or w.getsampwidth() != 2
                    or w.getframerate() != 16000):
                return False
            i0 = max(0, min(int(round(t0 * 16000)), w.getnframes()))
            n = max(1, min(int(round(dur * 16000)), w.getnframes() - i0))
            if n < 1:
                return False
            w.setpos(i0)
            frames = w.readframes(n)
        with wave.open(str(dst), "wb") as o:
            o.setnchannels(1)
            o.setsampwidth(2)
            o.setframerate(16000)
            o.writeframes(frames)
        return True
    except Exception:  # noqa: BLE001 — не wav/PCM → пускай ffmpeg
        return False


def extract_wav_slice(src: Path, t0: float, t1: float, dst: Path) -> None:
    """Вырезает фрагмент WAV (для эмбеддингов): PCM16 mono 16k — в процессе,
    иначе через ffmpeg (точные шкалы для прочих форматов)."""
    from .audio import run
    dur = max(0.1, t1 - t0)
    if _wav_slice_inproc(src, t0, dur, dst):
        return
    r = run(["ffmpeg", "-y", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}",
             "-i", str(src), "-ar", "16000", "-ac", "1", str(dst)])
    if r.returncode != 0:
        # fallback: прямая начитка через wave
        with wave.open(str(src), "rb") as w:
            sr = w.getframerate()
            w.setpos(int(t0 * sr))
            frames = w.readframes(int(dur * sr))
        with wave.open(str(dst), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(frames)
