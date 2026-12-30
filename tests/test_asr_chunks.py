"""Тесты чанкования gigastt-upload'ов (HTTP 400 invalid_multipart на >~48 MB)."""
import io
import wave

import pytest


def _make_wav(path, seconds, rate=16000, nch=1, sw=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(sw)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * (rate * seconds * nch))


@pytest.fixture
def fake_post(monkeypatch):
    calls = []

    def fake(base, headers, model, body, **kw):
        with wave.open(io.BytesIO(body), "rb") as w:
            dur = w.getnframes() / w.getframerate()
        calls.append({"size": len(body), "dur": dur})
        seg = {"start": max(0.0, dur - 1.0), "end": dur, "text": "tst"}
        return {"segments": [seg], "language": "ru"}

    monkeypatch.setattr("mnema.core.asr_client._gigastt_post", fake)
    return calls


def test_small_file_single_request(tmp_path, monkeypatch, fake_post):
    from mnema.core.asr_client import _gigastt_chunks
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    wav = tmp_path / "a.wav"
    _make_wav(wav, 10)  # 10 s = 320 KB < 1 MB
    out = _gigastt_chunks(wav)
    assert len(fake_post) == 1
    assert out["language"] == "ru"


def test_big_file_chunked_and_shifted(tmp_path, monkeypatch, fake_post):
    from mnema.core.asr_client import _gigastt_chunks
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    wav = tmp_path / "b.wav"
    _make_wav(wav, 60)  # 60 s = 1.92 MB -> минимум 2 чанка
    out = _gigastt_chunks(wav)
    assert len(fake_post) >= 2
    assert all(c["size"] <= 1024 * 1024 + 1024 for c in fake_post)
    ends = [s["end"] for s in out["segments"]]
    assert max(ends) > 55  # сегмент конца файла сохранил абсолютное время


def test_large_limit_single_request_no_chunking(tmp_path, monkeypatch, fake_post):
    """gigastt 2.21 (GIGASTT_BODY_LIMIT_BYTES=1 GiB): снят 48 MB барьер,
    при ASR_MAX_UPLOAD_MB>=размеру файла upload идёт одним запросом."""
    from mnema.core.asr_client import _gigastt_chunks
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1024")
    wav = tmp_path / "big.wav"
    _make_wav(wav, 30 * 60)  # 30 min = 57.6 MB > устаревшие 48 MB
    out = _gigastt_chunks(wav)
    assert len(fake_post) == 1
    assert fake_post[0]["size"] > 48 * 1024 * 1024
    assert out["language"] == "ru"


def test_dedupe_segments_overlap():
    from mnema.core.asr_client import _dedupe_segments
    raw = [{"start": 0.0, "end": 4.0, "text": "a"},
           {"start": 4.9, "end": 5.5, "text": "granica"},
           {"start": 4.95, "end": 5.52, "text": "granica"},
           {"start": 10.0, "end": 12.0, "text": "b"}]
    out = _dedupe_segments(raw)
    assert [s["text"] for s in out] == ["a", "granica", "b"]


def test_dedupe_keeps_distinct_segments():
    from mnema.core.asr_client import _dedupe_segments
    raw = [{"start": 0.0, "end": 5.0, "text": "a"},
           {"start": 5.5, "end": 9.0, "text": "b"}]
    assert len(_dedupe_segments(raw)) == 2


def test_max_upload_env_default_and_override(monkeypatch):
    from mnema.core.asr_client import _max_upload_bytes
    monkeypatch.delenv("ASR_MAX_UPLOAD_MB", raising=False)
    assert _max_upload_bytes() == 40 * 1024 * 1024
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "10")
    assert _max_upload_bytes() == 10 * 1024 * 1024
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "abc")
    assert _max_upload_bytes() == 40 * 1024 * 1024


def test_empty_wav_raises(tmp_path):
    from mnema.core.asr_client import _gigastt_chunks
    wav = tmp_path / "e.wav"
    _make_wav(wav, 0)
    with pytest.raises(RuntimeError):
        _gigastt_chunks(wav)


def test_retrofit_moves_punctuation_into_segments():
    """gigastt verbose_text: segments[].text сырые, пунктуация/регистр в top-level text."""
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {
        "text": "Привет, как дела? Потом продолжим.",
        "segments": [
            {"start": 0.0, "end": 2.0, "text": " привет как"},
            {"start": 2.5, "end": 4.0, "text": " дела"},
            {"start": 5.0, "end": 7.0, "text": " потом продолжим"},
        ],
    }
    out = _retrofit_punctuation(payload)
    assert [s["text"].strip() for s in out["segments"]] == [
        "Привет, как", "дела?", "Потом продолжим."]


def test_retrofit_no_top_text_keeps_raw():
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {"segments": [{"start": 0.0, "end": 1.0, "text": " teskt"}]}
    out = _retrofit_punctuation(payload)
    assert out["segments"][0]["text"] == " teskt"


def test_retrofit_poor_match_keeps_raw():
    """Если top-level text совсем не про это (сбой выравнивания) — не портим сегменты."""
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {
        "text": "sovershenno drugoy tekst sovsem",
        "segments": [{"start": 0.0, "end": 1.0, "text": " a b c d e f g h"}],
    }
    out = _retrofit_punctuation(payload)
    assert out["segments"][0]["text"] == " a b c d e f g h"


def test_retrofit_partial_itn_word_insertion():
    """ITN меняет слова (цифрами): несовпавшие сырые слова остаются,
    пунктуация переносится там, где слово совпадало."""
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {
        "text": "24, хорошо.",
        "segments": [
            {"start": 0.0, "end": 2.0, "text": " двадцать четыре"},
            {"start": 2.5, "end": 4.0, "text": " хорошо"},
        ],
    }
    out = _retrofit_punctuation(payload)
    assert out["segments"][0]["text"].strip() == "двадцать четыре,"
    assert out["segments"][1]["text"].strip() == "хорошо."


def test_retrofit_empty_segment_keeps_empty_text():
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {
        "text": "Odin dva.",
        "segments": [
            {"start": 0.0, "end": 1.0, "text": "odin"},
            {"start": 1.0, "end": 1.0, "text": ""},
            {"start": 1.0, "end": 2.0, "text": "dva"},
        ],
    }
    out = _retrofit_punctuation(payload)
    assert out["segments"][1]["text"] == ""


def test_gigastt_transcribe_applies_retrofit(tmp_path, monkeypatch):
    """Регрессия: стенограмма получает пунктуацию из top-level text gigastt."""
    from mnema.core import asr_client

    def fake_post(base, headers, model, body, **kw):
        return {"text": "Zaprotokoliruem vstrechu.",
                "segments": [{"start": 0.0, "end": 2.0, "text": " zaprotokoliruem vstrechu"}],
                "language": "ru"}

    monkeypatch.setattr(asr_client, "_gigastt_post", fake_post)
    wav = tmp_path / "x.wav"
    _make_wav(wav, 5)
    out = asr_client._gigastt_transcribe(wav, [{"t_start": 0.0, "t_end": 5.0}])
    assert out[0]["text"] == "Zaprotokoliruem vstrechu."


def test_chunked_path_retrofits_each_chunk(tmp_path, monkeypatch):
    """Пунктуация не теряется при чанковании большого файла."""
    from mnema.core import asr_client

    def fake_post(base, headers, model, body, **kw):
        return {"text": "Predlozhenie.",
                "segments": [{"start": 0.0, "end": 2.0, "text": " predlozhenie"}],
                "language": "ru"}

    monkeypatch.setattr(asr_client, "_gigastt_post", fake_post)
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    wav = tmp_path / "c.wav"
    _make_wav(wav, 60)
    out = asr_client._gigastt_chunks(wav)
    assert all(s["text"].strip() == "Predlozhenie." for s in out["segments"])


def test_shift_segment_time_shifts_segment_and_words():
    from mnema.core.asr_client import _shift_segment_time
    seg = {"start": 1.0, "end": 3.0, "text": "a b",
           "words": [{"word": "a", "start": 1.0, "end": 2.0},
                     {"word": "b", "start": 2.0, "end": 3.0}]}
    out = _shift_segment_time(seg, 30.0)
    assert (out["start"], out["end"]) == (31.0, 33.0)
    assert out["words"] == [{"word": "a", "start": 31.0, "end": 32.0},
                            {"word": "b", "start": 32.0, "end": 33.0}]


def test_shift_segment_time_drops_invalid_words_keeps_segment():
    from mnema.core.asr_client import _shift_segment_time
    seg = {"start": 1.0, "end": 3.0, "text": "a b",
           "words": [{"word": "a", "start": None, "end": 2.0},
                     {"word": "b", "start": 2.0, "end": 3.0}]}
    out = _shift_segment_time(seg, 30.0)
    assert (out["start"], out["end"]) == (31.0, 33.0)
    assert "words" not in out


def test_chunked_words_get_absolute_times(tmp_path, monkeypatch):
    """Пословные таймстампы чанка сдвигаются вместе с сегментом: иначе
    diar turns сравниваются с относительными временами и резка по голосам
    попадает не в те реплики."""
    from mnema.core import asr_client

    def fake_post(base, headers, model, body, **kw):
        return {"segments": [{"start": 0.0, "end": 2.0, "text": "a b",
                              "words": [{"word": "a", "start": 0.0, "end": 1.0},
                                        {"word": "b", "start": 1.0, "end": 2.0}]}],
                "language": "ru"}

    monkeypatch.setattr(asr_client, "_gigastt_post", fake_post)
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    wav = tmp_path / "words.wav"
    _make_wav(wav, 60)
    out = asr_client._gigastt_chunks(wav)
    segs = out["segments"]
    assert len(segs) >= 2
    for s in segs:
        starts = [w["start"] for w in s["words"]]
        assert starts[0] == pytest.approx(s["start"])
        assert starts[1] == pytest.approx(s["start"] + 1.0)
    assert segs[-1]["words"][0]["start"] > 20.0


def test_gigastt_chunks_mark_remote_engine(tmp_path, monkeypatch, fake_post):
    """Фактический движок сегментов remote-ASR (single и chunked пути):
    строка segment.engine берётся из метки сегмента, а не из глобального
    ASR_ENGINE (смешение бывает при локальном fallback отдельного чанка)."""
    from mnema.core.asr_client import _gigastt_chunks
    monkeypatch.setenv("ASR_ENGINE", "gigastt")
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    small = tmp_path / "single.wav"
    _make_wav(small, 10)
    out = _gigastt_chunks(small)
    assert len(fake_post) == 1
    assert out["segments"]
    assert all(s["engine"] == "gigastt" for s in out["segments"])
    fake_post.clear()
    big = tmp_path / "chunked.wav"
    _make_wav(big, 60)
    out = _gigastt_chunks(big)
    assert len(fake_post) >= 2
    assert all(s["engine"] == "gigastt" for s in out["segments"])


def test_faster_whisper_legacy_path_marks_engine(tmp_path, monkeypatch):
    """Не-WAV (legacy whole-file путь) тоже помечает сегменты движком
    «faster-whisper»: без метки строка получала бы глобальный ASR_ENGINE."""
    from types import SimpleNamespace
    from mnema.core import asr_client
    wav = tmp_path / "not_pcm.wav"
    wav.write_bytes(b"not-a-wav")
    seg = SimpleNamespace(
        start=0.0, end=1.0, text="slovo", avg_logprob=-0.2,
        words=[SimpleNamespace(word="slovo", start=0.0, end=1.0)])

    class _Model:
        def transcribe(self, path, **kw):
            return iter([seg]), SimpleNamespace(language="ru")

    monkeypatch.setattr(asr_client, "_whisper_model", lambda: _Model())
    out = asr_client._faster_whisper_transcribe(
        wav, [{"t_start": 0.0, "t_end": 2.0}])
    assert out[0]["text"] == "slovo"
    assert out[0]["engine"] == "faster-whisper"


def test_local_chunk_fallback_shifts_words(monkeypatch):
    from mnema.core import asr_client
    raw = [{"start": 0.0, "end": 1.0, "text": "a",
            "words": [{"word": "a", "start": 0.0, "end": 1.0}]}]
    monkeypatch.setattr(asr_client, "_whisper_raw_bytes",
                        lambda body: ([dict(raw[0], words=[dict(raw[0]["words"][0])])],
                                      "en"))
    out, lang = asr_client._local_chunk_fallback(b"", 30.0, 16000)
    assert (out[0]["start"], out[0]["end"]) == (30.0, 31.0)
    assert out[0]["words"][0]["start"] == 30.0
    assert out[0]["engine"] == "faster-whisper"
    assert lang == "en"


def test_attach_top_level_words_distributes_without_loss():
    from mnema.core import asr_client
    payload = {"segments": [{"start": 0.0, "end": 2.0},
                            {"start": 3.0, "end": 5.0}],
               "words": [{"word": "a", "start": 0.1, "end": 0.4},
                         {"word": "b", "start": 2.5, "end": 2.7},
                         {"word": "c", "start": 4.6, "end": 4.9}]}
    out = asr_client._attach_top_level_words(payload)
    counts = [len(s.get("words") or []) for s in out["segments"]]
    assert sum(counts) == 3
    assert counts[0] >= 1 and counts[1] >= 1


def test_attach_top_level_words_keeps_nested_words():
    from mnema.core import asr_client
    nested = [{"word": "a", "start": 0.0, "end": 1.0}]
    payload = {"segments": [{"start": 0.0, "end": 2.0, "words": nested}],
               "words": [{"word": "x", "start": 0.5, "end": 1.5}]}
    out = asr_client._attach_top_level_words(payload)
    assert out["segments"][0]["words"] == nested


def test_retrofit_keeps_raw_words_when_token_counts_differ():
    """Число words и токенов сегмента может не совпадать (пунктуация/ITN);
    таймстампы слов для резки по говорящим нужно сохранить."""
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {"text": "Privet, mir, segodnya.",
               "segments": [{"start": 0.0, "end": 3.0,
                             "text": "privet mir segodnya",
                             "words": [{"word": "privet", "start": 0.0, "end": 1.0},
                                       {"word": "mir", "start": 1.0, "end": 2.0}]}]}
    out = _retrofit_punctuation(payload)
    seg = out["segments"][0]
    assert seg["text"] == "Privet, mir, segodnya."
    assert seg["words"] == [{"word": "privet", "start": 0.0, "end": 1.0},
                            {"word": "mir", "start": 1.0, "end": 2.0}]


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def test_gigastt_post_requests_word_granularities(monkeypatch):
    import httpx
    from mnema.core import asr_client
    seen = []

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        seen.append(dict(data or {}))
        return _Resp(200, {"segments": [], "text": ""})

    monkeypatch.setattr(httpx, "post", fake_post)
    assert asr_client._gigastt_post("http://x", {}, "m", b"wav") == \
        {"segments": [], "text": ""}
    assert seen and "timestamp_granularities[]" in seen[0]
    assert "word" in seen[0]["timestamp_granularities[]"]


def test_gigastt_post_falls_back_without_word_granularities(monkeypatch):
    import httpx
    from mnema.core import asr_client
    seen = []

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        seen.append(dict(data or {}))
        if len(seen) == 1:
            return _Resp(422, {})
        return _Resp(200, {"segments": [], "text": ""})

    monkeypatch.setattr(httpx, "post", fake_post)
    asr_client._gigastt_post("http://x", {}, "m", b"wav")
    assert len(seen) == 2
    assert "timestamp_granularities[]" not in seen[1]


def test_gigastt_post_no_retry_on_other_400(monkeypatch):
    """Аудит 12.2026: ретрай без granularity — только для отказа от неё.
    Прочие 400 (напр. «тело слишком большое») не маскируются повтором."""
    import httpx
    from mnema.core import asr_client
    seen = []

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        seen.append(dict(data or {}))
        resp = _Resp(400, {"error": "request body too large"})
        resp.text = '{"error": "request body too large"}'
        return resp

    monkeypatch.setattr(httpx, "post", fake_post)
    try:
        asr_client._gigastt_post("http://x", {}, "m", b"wav")
    except RuntimeError:
        pass
    assert len(seen) == 1
    assert "timestamp_granularities[]" in seen[0]


def test_gigastt_post_retries_on_granularity_error_text(monkeypatch):
    import httpx
    from mnema.core import asr_client
    seen = []

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        seen.append(dict(data or {}))
        if len(seen) == 1:
            return _Resp(422, {"error": "unknown field "
                                        "'timestamp_granularities[]'"})
        return _Resp(200, {"segments": [], "text": ""})

    monkeypatch.setattr(httpx, "post", fake_post)
    asr_client._gigastt_post("http://x", {}, "m", b"wav")
    assert len(seen) == 2
    assert "timestamp_granularities[]" not in seen[1]


def test_gigastt_transcribe_uses_top_level_words(tmp_path, monkeypatch):
    from mnema.core import asr_client
    payload = {"text": "a b c d",
               "segments": [{"start": 0.0, "end": 4.0, "text": "a b c d"}],
               "words": [{"word": "a", "start": 0.1, "end": 0.5},
                         {"word": "b", "start": 1.0, "end": 1.5},
                         {"word": "c", "start": 2.0, "end": 2.5},
                         {"word": "d", "start": 3.0, "end": 3.5}]}
    monkeypatch.setattr(asr_client, "_gigastt_post", lambda *a, **kw: payload)
    wav = tmp_path / "top.wav"
    _make_wav(wav, 5)
    out = asr_client._gigastt_transcribe(wav, [{"t_start": 0.0, "t_end": 5.0}])
    part = out[0]["parts"][0]
    assert [w["t"] for w in part["w"]] == ["a", "b", "c", "d"]
    assert part["w"][0] == {"s": 0.1, "e": 0.5, "t": "a"}


def test_gigastt_transcribe_keeps_words_on_token_mismatch(tmp_path, monkeypatch):
    from mnema.core import asr_client
    payload = {"text": "a b c d e",
               "segments": [{"start": 0.0, "end": 5.0, "text": "a b c d e"}],
               "words": [{"word": "a", "start": 0.1, "end": 0.5},
                         {"word": "b", "start": 1.0, "end": 1.5},
                         {"word": "c", "start": 2.0, "end": 2.5},
                         {"word": "d", "start": 3.0, "end": 3.5}]}
    monkeypatch.setattr(asr_client, "_gigastt_post", lambda *a, **kw: payload)
    wav = tmp_path / "mismatch.wav"
    _make_wav(wav, 5)
    out = asr_client._gigastt_transcribe(wav, [{"t_start": 0.0, "t_end": 5.0}])
    part = out[0]["parts"][0]
    assert len(part["w"]) == 4


def test_chunked_top_level_words_get_absolute_times(tmp_path, monkeypatch):
    from mnema.core import asr_client

    def fake_post(base, headers, model, body, **kw):
        return {"segments": [{"start": 0.0, "end": 2.0, "text": "a b"}],
                "words": [{"word": "a", "start": 0.0, "end": 1.0},
                          {"word": "b", "start": 1.0, "end": 2.0}],
                "language": "ru"}

    monkeypatch.setattr(asr_client, "_gigastt_post", fake_post)
    monkeypatch.setenv("ASR_MAX_UPLOAD_MB", "1")
    wav = tmp_path / "topchunk.wav"
    _make_wav(wav, 60)
    out = asr_client._gigastt_chunks(wav)
    segs = out["segments"]
    assert len(segs) >= 2
    for s in segs:
        starts = [w["start"] for w in s["words"]]
        assert starts[0] == pytest.approx(s["start"])
        assert starts[1] == pytest.approx(s["start"] + 1.0)
    assert segs[-1]["words"][0]["start"] > 20.0


def test_gigastt_post_passes_remaining_timeout(monkeypatch):
    import httpx
    import mnema.core.asr_client as asr
    seen = {}

    class R:
        status_code = 200

        def json(self):
            return {"segments": []}

    def fake_post(*a, **kw):
        seen.update(kw)
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    asr._gigastt_post("http://x", {}, "m", b"wav", timeout=12)
    assert seen["timeout"] == 12


# ---- гарды внешних данных (аудит 12.2026) ---------------------------------

def test_map_verbose_skips_non_finite_segment_and_words():
    """NaN/Infinity из внешнего ASR (json.loads принимает литералы) раньше
    отравляли confidence и таймстампы; теперь сегмент/слово отбрасываются."""
    from mnema.core import asr_client
    payload = {"language": "ru", "segments": [
        {"start": float("nan"), "end": 5.0, "text": "nan-seg"},
        {"start": 100.0, "end": 105.0, "text": "vneshniy"},
        {"start": 0.0, "end": 5.0, "text": "sloi",
         "words": [{"word": "a", "start": float("nan"), "end": 1.0},
                   {"word": "b", "start": 1.0, "end": 2.0}]},
    ]}
    out = asr_client._map_verbose_to_segments(
        payload, [{"t_start": 0.0, "t_end": 10.0}])
    # нан-сегмент отброшен, «vneshniy» не принадлежит единственному окну VAD;
    # «sloi» — без пословных таймстампов (битое слово обнуляет весь w,
    # текст остаётся)
    assert len(out) == 1
    assert out[0]["text"] == "sloi"
    parts = out[0]["parts"]
    assert parts and "w" not in parts[0]


def test_map_verbose_nan_logprob_no_confidence():
    from mnema.core import asr_client
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 5.0, "text": "slovo",
         "avg_logprob": float("nan")}]}
    out = asr_client._map_verbose_to_segments(
        payload, [{"t_start": 0.0, "t_end": 10.0}])
    assert out[0]["confidence"] is None


def test_map_verbose_string_logprob_no_crash():
    """Аудит 12.2026: строковый avg_logprob ("-1.2") проходил валидацию
    _fnum, но ронял sum() при сборке confidence всего payload."""
    from mnema.core import asr_client
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 5.0, "text": "slovo",
         "avg_logprob": "-1.2"}]}
    out = asr_client._map_verbose_to_segments(
        payload, [{"t_start": 0.0, "t_end": 10.0}])
    assert out[0]["text"] == "slovo"
    assert out[0]["confidence"] is not None


def test_map_verbose_non_dict_word_no_fallback_loss():
    """Словарь с НЕ-dict элементом раньше ронял весь удалённый результат
    (AttributeError → fallback на локальный whisper, потеря внешней ASR-
    расшифровки); теперь просто нет word-таймстампов."""
    from mnema.core import asr_client
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 5.0, "text": "in shii",
         "words": ["bogus", {"word": "x", "start": 0.5, "end": 1.0}]}]}
    out = asr_client._map_verbose_to_segments(
        payload, [{"t_start": 0.0, "t_end": 10.0}])
    assert out[0]["text"] == "in shii"
    assert "w" not in (out[0]["parts"] or [{}])[0]


def test_shift_segment_time_invalid_bounds_skipped():
    from mnema.core import asr_client
    assert asr_client._shift_segment_time(
        {"start": float("nan"), "end": 3.0, "text": "x"}, 10.0) is None
    assert asr_client._shift_segment_time(
        {"start": "abc", "end": 3.0}, 0.0) is None


def test_dedupe_drops_segments_with_bad_bounds():
    from mnema.core import asr_client
    raw = [{"start": float("nan"), "end": 5.0, "text": "nan"},
           {"start": 1.0, "end": 5.0, "text": "good"}]
    out = asr_client._dedupe_segments(raw)
    assert [s["text"] for s in out] == ["good"]


def test_local_transcribe_uses_detected_language(tmp_path, monkeypatch):
    """Раньше lang в результат всегда шёл хардкодом "ru"; теперь язык,
    определённый моделью (per-chunk), доезжает до строк стенограммы."""
    from mnema.core import asr_client
    wav = tmp_path / "meeting.wav"
    _make_wav(wav, 1)
    monkeypatch.setenv("ASR_CHUNK_RETRIES", "1")

    def fake_raw(body):
        return ([{"start": 0.0, "end": 0.5, "text": "slovo"}], "en")

    monkeypatch.setattr(asr_client, "_whisper_model", lambda: object())
    monkeypatch.setattr(asr_client, "_whisper_raw_bytes", fake_raw)
    out = asr_client._faster_whisper_transcribe(
        wav, [{"t_start": 0.0, "t_end": 1.0}], [])
    assert out[0]["lang"] == "en"
