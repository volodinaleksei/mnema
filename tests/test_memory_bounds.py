"""Память VAD/ASR: длинная встреча не декодируется в RAM целиком.

Silero VAD и локальный faster-whisper режут WAV на куски (VAD_CHUNK_S /
ASR_LOCAL_CHUNK_S), сдвигают таймстемпы на absolute offset и не вызывают
`read_audio`/`model.transcribe` на всём файле.
"""
import sys
import types
import wave
from pathlib import Path


def _make_wav(path: Path, seconds: float, rate: int = 16000,
              nch: int = 1, sw: int = 2) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(sw)
        w.setframerate(rate)
        w.writeframes(b"\x00" * (rate * int(seconds) * nch * sw))


def _install_fake_silero(monkeypatch, clip_s: float = 0.5):
    """Подменить silero_vad: read_audio считает длительность куска."""
    calls = []
    mod = types.ModuleType("silero_vad")

    def read_audio(path):
        with wave.open(path, "rb") as w:
            dur = w.getnframes() / w.getframerate()
        calls.append({"path": path, "dur": dur})
        return object()

    def get_speech_timestamps(w, model, sampling_rate=16000):
        return [{"start": 0, "end": int(sampling_rate * clip_s)}]

    mod.read_audio = read_audio
    mod.get_speech_timestamps = get_speech_timestamps
    monkeypatch.setitem(sys.modules, "silero_vad", mod)
    return calls


# ---- чистый helper нарезки --------------------------------------------------

def test_chunk_ranges_splits_without_overlap():
    from mnema.core.vad import _chunk_ranges
    ranges = _chunk_ranges(65 * 16000, 16000, 30)
    assert ranges == [(0.0, 480000), (30.0, 480000), (60.0, 80000)]
    assert sum(take for _off, take in ranges) == 65 * 16000


def test_chunk_ranges_empty_and_degenerate():
    from mnema.core.vad import _chunk_ranges
    assert _chunk_ranges(0, 16000, 30) == []
    assert _chunk_ranges(100, 0, 30) == []
    # нулевой/отрицательный chunk не зацикливает нарезку
    degenerate = _chunk_ranges(100, 100, 0)
    assert len(degenerate) == 100
    assert sum(take for _off, take in degenerate) == 100


# ---- настройки --------------------------------------------------------------

def test_chunk_settings_have_default_and_minimum():
    from mnema.core import asr_client, settings, vad
    from mnema.core.registry import KEY_INDEX
    assert settings.SPEC_INDEX["VAD_CHUNK_S"].minimum == 30
    assert settings.SPEC_INDEX["ASR_LOCAL_CHUNK_S"].minimum == 30
    assert KEY_INDEX["VAD_CHUNK_S"].default == "600"
    assert KEY_INDEX["ASR_LOCAL_CHUNK_S"].default == "600"
    assert vad.VAD_CHUNK_MIN_S == 30.0
    assert asr_client.ASR_LOCAL_CHUNK_MIN_S == 30.0


def test_chunk_settings_clamp_min_and_bad_values(monkeypatch):
    from mnema.core import asr_client, vad
    monkeypatch.setenv("VAD_CHUNK_S", "5")
    assert vad._vad_chunk_s() == 30.0
    monkeypatch.setenv("VAD_CHUNK_S", "abc")
    assert vad._vad_chunk_s() == 600.0
    monkeypatch.setenv("ASR_LOCAL_CHUNK_S", "5")
    assert asr_client._local_chunk_s() == 30.0
    monkeypatch.setenv("ASR_LOCAL_CHUNK_S", "abc")
    assert asr_client._local_chunk_s() == 600.0


# ---- Silero VAD -------------------------------------------------------------

def test_silero_reads_chunk_files_not_whole_meeting(tmp_path, monkeypatch):
    from mnema.core import vad
    wav = tmp_path / "long.wav"
    _make_wav(wav, 65)
    calls = _install_fake_silero(monkeypatch)
    monkeypatch.setenv("VAD_CHUNK_S", "30")

    segs = vad._silero_segments(object(), wav)

    assert len(calls) == 3
    assert all(c["path"] != str(wav) for c in calls)
    assert all(c["dur"] <= 30.0001 for c in calls)
    assert [round(s["t_start"], 3) for s in segs] == [0.0, 30.0, 60.0]


def test_silero_non_pcm_falls_back_to_energy(tmp_path, monkeypatch):
    from mnema.core import vad
    wav = tmp_path / "stereo.wav"
    _make_wav(wav, 2, rate=44100, nch=2)
    calls = _install_fake_silero(monkeypatch)
    monkeypatch.setenv("VAD", "silero")
    monkeypatch.setattr(vad, "_get_silero", lambda: object())
    monkeypatch.setattr(vad, "_energy_segments",
                        lambda p: [{"t_start": 0.0, "t_end": 1.0}])

    out = vad.segment_speech(wav)

    assert out == [{"t_start": 0.0, "t_end": 1.0}]
    assert calls == []  # до read_audio дело не дошло


# ---- локальный faster-whisper ----------------------------------------------

def _fake_model(fail_on_whole: bool = True):
    class Model:
        def transcribe(self, *args, **kwargs):
            if fail_on_whole:
                raise AssertionError("model.transcribe получил весь файл")
            return iter(()), None
    return Model()


def test_faster_whisper_chunks_with_absolute_offsets(tmp_path, monkeypatch):
    from mnema.core import asr_client
    wav = tmp_path / "long.wav"
    _make_wav(wav, 65)
    monkeypatch.setenv("ASR_LOCAL_CHUNK_S", "30")
    monkeypatch.setenv("ASR_CHUNK_RETRIES", "1")
    monkeypatch.setattr(asr_client, "_whisper_model", lambda: _fake_model())
    calls = []

    def fake_fallback(body, offset, rate):
        calls.append((offset, len(body)))
        return ([{"start": offset, "end": offset + 1.0,
                  "text": f"c{int(offset)}"}], None)

    monkeypatch.setattr(asr_client, "_local_chunk_fallback", fake_fallback)

    out = asr_client._faster_whisper_transcribe(
        wav, [{"t_start": 0.0, "t_end": 65.0}], [])

    assert [off for off, _size in calls] == [0.0, 30.0, 60.0]
    full = wav.stat().st_size
    assert all(size < full for _off, size in calls)
    assert out[0]["text"] == "c0 c30 c60"


def test_faster_whisper_keeps_previous_chunks_on_failure(tmp_path, monkeypatch):
    from mnema.core import asr_client
    wav = tmp_path / "long.wav"
    _make_wav(wav, 65)
    monkeypatch.setenv("ASR_LOCAL_CHUNK_S", "30")
    monkeypatch.setenv("ASR_CHUNK_RETRIES", "1")
    monkeypatch.setattr(asr_client, "_whisper_model", lambda: _fake_model())
    calls = []

    def fake_fallback(body, offset, rate):
        calls.append(offset)
        if offset == 0.0:
            return ([{"start": 0.0, "end": 1.0, "text": "pervyi"}], None)
        return None

    monkeypatch.setattr(asr_client, "_local_chunk_fallback", fake_fallback)

    degraded: list[float] = []
    out = asr_client._faster_whisper_transcribe(
        wav, [{"t_start": 0.0, "t_end": 65.0}], degraded)

    assert calls == [0.0, 30.0]  # после сбоя дальше не идём
    assert out[0]["text"] == "pervyi"
    # частичная стенограмма сигнализирована: вызывающий пишет asr_partial
    assert degraded == [30.0]


def test_local_chunk_retry_retries_before_success(monkeypatch):
    from mnema.core import asr_client
    monkeypatch.setenv("ASR_CHUNK_RETRIES", "3")
    monkeypatch.setattr(asr_client.time, "sleep", lambda s: None)
    calls = []

    def fake_fallback(body, offset, rate):
        calls.append(offset)
        if len(calls) < 2:
            return None
        return ([{"start": 0.0, "end": 1.0, "text": "ok"}], "ru")

    monkeypatch.setattr(asr_client, "_local_chunk_fallback", fake_fallback)

    segs, lang = asr_client._local_chunk_retry(b"", 0.0, 16000)

    assert segs[0]["text"] == "ok"
    assert lang == "ru"
    assert len(calls) == 2
