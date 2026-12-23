"""Fallback и ретраи загрузки pyannote в mnema/core/diarize.py.

Тестирует недоступную/сбойную диаризацию без реального pyannote/HF:
сбой логируется, `False` мемоизируется только на DIAR_RETRY_SEC,
после окна попытка повторяется, DIARIZER=off — без повторов вообще.
"""
import sys
import types

import pytest

from mnema.core import diarize as dz


def _fake_torch():
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    return torch


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.setattr(dz, "_pipe", None)
    monkeypatch.setattr(dz, "_failed_ts", 0.0)
    monkeypatch.delenv("DIARIZER", raising=False)
    monkeypatch.delenv("DIAR_RETRY_SEC", raising=False)
    monkeypatch.setitem(sys.modules, "pyannote", types.ModuleType("pyannote"))
    monkeypatch.setitem(sys.modules, "torch", _fake_torch())


class _Loader:
    """Заменяет Pipeline.from_pretrained счётчика попыток:
    до `fail_times` попыток падает, дальше вернёт маркер."""

    def __init__(self, monkeypatch, fail_times=1):
        self.calls = 0
        self.fail_times = fail_times
        mod = types.ModuleType("pyannote.audio")

        loader = self

        class Pipeline:
            @staticmethod
            def from_pretrained(*a, **k):
                loader.calls += 1
                if loader.calls <= loader.fail_times:
                    raise RuntimeError("HF unreachable")
                return "PIPE"

        mod.Pipeline = Pipeline
        monkeypatch.setitem(sys.modules, "pyannote.audio", mod)


SEGS = [{"t_start": 0.0, "t_end": 1.0}, {"t_start": 2.0, "t_end": 3.0}]


def test_load_failure_returns_unknown_and_logs(monkeypatch, caplog):
    loader = _Loader(monkeypatch, fail_times=99)
    with caplog.at_level("WARNING", logger="mnema.diarize"):
        assert dz.diarize("x.wav", SEGS) == ["SPEAKER_UNKNOWN"] * 2
    out = caplog.text
    assert "pyannote" in out and "HF unreachable" in out
    assert dz._pipe is False
    assert loader.calls == 1


def test_failure_not_retried_within_window(monkeypatch):
    loader = _Loader(monkeypatch, fail_times=99)
    monkeypatch.setenv("DIAR_RETRY_SEC", "600")
    dz.diarize("x.wav", SEGS)
    dz.diarize("x.wav", SEGS)
    assert loader.calls == 1, "в окне retry новых попыток быть не должно"


def test_retry_after_window_and_recovers(monkeypatch):
    loader = _Loader(monkeypatch, fail_times=1)
    monkeypatch.setenv("DIAR_RETRY_SEC", "0")
    assert dz.diarize("x.wav", SEGS) == ["SPEAKER_UNKNOWN"] * 2
    monkeypatch.setattr(dz, "_pyannote_labels",
                        lambda pipe, wav, segs: ["SPEAKER_00", "SPEAKER_01"])
    assert dz.diarize("x.wav", SEGS) == ["SPEAKER_00", "SPEAKER_01"]
    assert loader.calls == 2
    assert dz._pipe == "PIPE", "успех должен закешироваться и снять False"


def test_success_clears_failed_state(monkeypatch):
    _Loader(monkeypatch, fail_times=1)
    monkeypatch.setenv("DIAR_RETRY_SEC", "0")
    monkeypatch.setattr(dz, "_pyannote_labels",
                        lambda pipe, wav, segs: ["SPEAKER_00", "SPEAKER_00"])
    dz.diarize("x.wav", SEGS)
    dz.diarize("x.wav", SEGS)
    assert dz._pipe == "PIPE"


def test_runtime_failure_logged_during_diarize(monkeypatch, caplog):
    _Loader(monkeypatch, fail_times=0)

    def boom(pipe, wav, segs):
        raise ValueError("cuda oom")

    monkeypatch.setattr(dz, "_pyannote_labels", boom)
    with caplog.at_level("WARNING", logger="mnema.diarize"):
        assert dz.diarize("x.wav", SEGS) == ["SPEAKER_UNKNOWN"] * 2
    out = caplog.text
    assert "cuda oom" in out and "2 segments" in out
    assert dz._pipe == "PIPE", "сбой выполнения не должен ломать кеш"


def test_diarizer_off_never_loads(monkeypatch):
    loader = _Loader(monkeypatch, fail_times=0)
    monkeypatch.setenv("DIARIZER", "off")
    monkeypatch.setenv("DIAR_RETRY_SEC", "0")
    assert dz.diarize("x.wav", SEGS) == ["SPEAKER_UNKNOWN"] * 2
    assert dz.diarize("x.wav", SEGS) == ["SPEAKER_UNKNOWN"] * 2
    assert loader.calls == 0
    assert dz._pipe == "off"


def test_bad_retry_env_falls_back_to_600(monkeypatch):
    monkeypatch.setenv("DIAR_RETRY_SEC", "ne-chislo")
    assert dz._retry_sec() == 600.0


# ---- OOM/batch: не терять всю встречу из-за одного MemoryError (job 65) ------
def test_diar_batch_default_is_safe(monkeypatch):
    monkeypatch.delenv("DIAR_BATCH_SIZE", raising=False)
    assert dz._diar_batch() == 4


def test_is_oom_detects_pyannote_and_cuda_messages():
    assert dz._is_oom(MemoryError("x")) is True
    assert dz._is_oom(RuntimeError("CUDA out of memory")) is True
    assert dz._is_oom(
        RuntimeError("batch_size ( 32) is probably too large")) is True
    assert dz._is_oom(ValueError("bad input")) is False


def test_run_with_batch_retry_halves_on_oom(monkeypatch):
    calls = []

    def fake_run(pipe, wav):
        calls.append(pipe._mnema_batch)
        if pipe._mnema_batch > 1:
            raise MemoryError("batch_size ( 32) is probably too large")
        return "OK"

    monkeypatch.setattr(dz, "_run_pipeline", fake_run)

    class Pipe:
        pass

    assert dz._run_with_batch_retry(Pipe(), "x.wav", 4) == "OK"
    assert calls == [4, 2, 1]


def test_run_with_batch_retry_propagates_non_oom(monkeypatch):
    def fake_run(pipe, wav):
        raise ValueError("bad input")

    monkeypatch.setattr(dz, "_run_pipeline", fake_run)
    with pytest.raises(ValueError):
        dz._run_with_batch_retry(object(), "x.wav", 4)


def test_fp16_flag_understands_false(monkeypatch):
    """Аудит 12.2026: _fp16_enabled сравнивал с ("0","off","false") без
    lower() — DIAR_FP16=False/Off не распознавались. Единый get_bool."""
    monkeypatch.setenv("ASR_DEVICE", "cuda:0")
    monkeypatch.delenv("DIAR_FP16", raising=False)
    assert dz._fp16_enabled() is True
    for value in ("0", "false", "off", "no", "False", "OFF"):
        monkeypatch.setenv("DIAR_FP16", value)
        assert dz._fp16_enabled() is False, value
    for value in ("1", "true", "yes", "on", "TRUE"):
        monkeypatch.setenv("DIAR_FP16", value)
        assert dz._fp16_enabled() is True, value
    # без CUDA fp16 не включается в любом случае
    monkeypatch.setenv("ASR_DEVICE", "cpu")
    monkeypatch.delenv("DIAR_FP16", raising=False)
    assert dz._fp16_enabled() is False


def test_quiet_warnings_scope():
    """Аудит 12.2026: прежний модульный filterwarnings("ignore") глушил все
    предупреждения процесса, в т.ч. diagnostics устаревших весов pyannote.
    Теперь подавление только внутри quiet_warnings(), а pyannote-сообщения
    о версиях остаются видимыми."""
    import warnings
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warnings.warn("torch deprecation noise", UserWarning)
        with dz.quiet_warnings():
            warnings.warn("suppressed noise", UserWarning)
            warnings.warn("Model was trained with pyannote.audio 0.0.1, "
                          "yours is 3.4.0", UserWarning)
        warnings.warn("visible outside", UserWarning)
    texts = [str(w.message) for w in caught]
    assert "suppressed noise" not in texts
    assert any("pyannote.audio" in t for t in texts)
    assert "visible outside" in texts
    assert "torch deprecation noise" in texts


# ---- pyannote 4 / speaker hint ------------------------------------------------
def test_turns_from_output_supports_pyannote4():
    class T:
        def __init__(self, a, b):
            self.start, self.end = a, b

    class Ann:
        def itertracks(self, yield_label=True):
            yield T(0.0, 1.5), None, "SPEAKER_01"
            yield T(2.0, 3.0), None, "SPEAKER_02"

    class Out:
        speaker_diarization = Ann()

    assert dz._turns_from_output(Out()) == [[0.0, 1.5, "SPEAKER_01"],
                                            [2.0, 3.0, "SPEAKER_02"]]
    assert dz._turns_from_output(Ann()) == [[0.0, 1.5, "SPEAKER_01"],
                                            [2.0, 3.0, "SPEAKER_02"]]
    assert dz._turns_from_output(object()) == []


def test_diar_model_auto_by_version_and_override(monkeypatch):
    monkeypatch.delenv("DIAR_MODEL", raising=False)
    monkeypatch.setattr(dz, "_pyannote_major", lambda: 4)
    assert dz._diar_model() == "pyannote/speaker-diarization-community-1"
    monkeypatch.setattr(dz, "_pyannote_major", lambda: 3)
    assert dz._diar_model() == "pyannote/speaker-diarization-3.1"
    monkeypatch.setenv("DIAR_MODEL", "custom/model")
    assert dz._diar_model() == "custom/model"


def test_auth_kwargs_by_major(monkeypatch):
    from mnema.core import pyannote_compat as pc
    monkeypatch.setattr(pc, "pyannote_major", lambda: 4)
    assert dz._auth_kwargs("tok") == {"token": "tok"}
    monkeypatch.setattr(pc, "pyannote_major", lambda: 3)
    assert dz._auth_kwargs("tok") == {"use_auth_token": "tok"}


def test_speaker_hint_for_attendees(monkeypatch):
    monkeypatch.delenv("DIAR_ATTENDEES_HINT", raising=False)
    assert dz.speaker_hint_for(None) is None
    assert dz.speaker_hint_for([{"email": "a@x.ru"}]) is None
    assert dz.speaker_hint_for([
        {"email": "a@x.ru"}, {"email": "b@x.ru"}]) == {"max_speakers": 4}
    # 14 участников -> потолок 16 ещё честный
    fourteen = [{"email": f"u{i}@x.ru"} for i in range(14)]
    assert dz.speaker_hint_for(fourteen) == {"max_speakers": 16}
    # больше 14 — clamp стал бы ложной верхней границей: без подсказки
    many = [{"email": f"u{i}@x.ru"} for i in range(30)]
    assert dz.speaker_hint_for(many) is None
    monkeypatch.setenv("DIAR_ATTENDEES_HINT", "0")
    assert dz.speaker_hint_for([
        {"email": "a@x.ru"}, {"email": "b@x.ru"}]) is None


def test_run_pipeline_forwards_speaker_kwargs(monkeypatch):
    seen = {}

    class Pipe:
        def __call__(self, wav, **kw):
            seen.update(kw)
            return "OK"

    monkeypatch.setattr(dz, "_fp16_enabled", lambda: False)
    assert dz._run_pipeline(Pipe(), "x.wav", max_speakers=4,
                            min_speakers=None) == "OK"
    assert seen == {"max_speakers": 4}
