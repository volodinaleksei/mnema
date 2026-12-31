"""ASR-клиент. Внешний gigastt через OpenAI-совместимый endpoint.

GET /v1/audio/transcriptions (multipart WAV) -> verbose_json segment.
Faster-whisper fallback если ASR=not_configured/misconfigured.
"""
from __future__ import annotations

import io
import logging
import math
import os
import time
import wave
from bisect import bisect_left, bisect_right
from pathlib import Path

from . import settings
from .capabilities import capability_status
from .vad import _chunk_ranges

log = logging.getLogger("mnema.asr")

ASR_LOCAL_CHUNK_DEFAULT_S = 600.0
ASR_LOCAL_CHUNK_MIN_S = 30.0


def _fnum(v) -> float | None:
    """float только для конечного числа; None для NaN/Infinity/мусора.

    Ответ внешнего ASR — внешний ввод: json.loads принимает литералы
    NaN/Infinity, а сравнения с NaN всегда False (min/max молча портили
    confidence, таймстампы ломали резку)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _chunk_retries() -> int:
    return max(1, settings.get_int("ASR_CHUNK_RETRIES", 3))


def _local_chunk_s() -> float:
    """Длина куска локального faster-whisper: ASR_LOCAL_CHUNK_S (default 600 s,
    минимум 30 s). Полный transcribe(str(wav)) декодирует всю встречу в память;
    кусок держит пик O(chunk)."""
    try:
        return max(ASR_LOCAL_CHUNK_MIN_S,
                   float(settings.get("ASR_LOCAL_CHUNK_S", "600")))
    except (TypeError, ValueError):
        return ASR_LOCAL_CHUNK_DEFAULT_S


def engine_name() -> str:
    return settings.get("ASR_ENGINE", "gigastt").strip() or "gigastt"


def _max_upload_bytes() -> int:
    """LIMIT: gigastt отклоняет тело запроса свыше ~48 MB (HTTP 400
    invalid_multipart). По умолчанию 40 MB, OVERRIDE: ASR_MAX_UPLOAD_MB."""
    mb = settings.get("ASR_MAX_UPLOAD_MB", "40").strip() or "40"
    try:
        return max(1, int(float(mb))) * 1024 * 1024
    except ValueError:
        return 40 * 1024 * 1024


def transcribe_segments(wav: Path, vad_segments: list[dict],
                        degraded: list[float] | None = None,
                        dropped: list[float] | None = None) -> list[dict]:
    """Возвращает [{text, lang, confidence, engine}] параллельно vad_segments.

    degraded (optional, in-out): локальный движок дошёл до куска, который не
    расшифрован после всех повторов, — в список попадают начала пропущенных
    кусков; вызывающий обязан поднять asr_partial, иначе обрезанная
    стенограмма молча дойдёт до done.

    dropped (optional, in-out): распознанные сегменты, не пересёкшие ни одно
    VAD-окно (их текст нигде не будет прочитан) — вызывающий обязан поднять
    asr_unassigned: раньше такая речь терялась молча.

    engine у результата строки — ФАКТИЧЕСКИЙ движок (gigastt/faster-whisper,
    «a+b» при смешанных частях), а не глобальный ASR_ENGINE: чанки gigastt
    деградируют на локальный ASR поштучно, и оператор должен видеть, откуда
    взялся текст."""
    caps = capability_status()["asr"]
    use_remote = caps["state"] == "configured"
    if use_remote:
        try:
            return _gigastt_transcribe(wav, vad_segments, dropped)
        except Exception as e:  # noqa: BLE001
            log.warning("remote ASR failed (%s); falling back to faster-whisper", e)
    return _faster_whisper_transcribe(wav, vad_segments, degraded, dropped)


def _gigastt_transcribe(wav: Path, vad_segments: list[dict],
                        dropped: list[float] | None = None) -> list[dict]:
    payload = _gigastt_chunks(wav)
    return _map_verbose_to_segments(payload, vad_segments, dropped)


def _norm_word(w: str) -> str:
    """Буквенно-цифровой скелет слова для сравнения (без пунктуации и регистра)."""
    return "".join(ch for ch in w.lower() if ch.isalnum() or ch == "'")


def _trail_punct(t: str) -> str:
    """Хвостовая пунктуация токена (последние не-буквенно-цифровые символы)."""
    out: list[str] = []
    for ch in reversed(t):
        if ch.isalnum() or ch == "'":
            break
        out.append(ch)
    return "".join(reversed(out))


_ALIGN_WINDOW = 12


def _attach_top_level_words(payload: dict) -> dict:
    """Разложить top-level `words` по сегментам.

    OpenAI-совместимый verbose_json с `timestamp_granularities[]=word` отдаёт
    слова отдельно от сегментов (top-level `words`), а pipeline ждёт их внутри
    `segments[].words`. Слово попадает ровно в один сегмент по середине своего
    интервала (с уточнением по пересечению на границе), поэтому нет дублей
    и потерянных слов."""
    words = payload.get("words")
    segs = payload.get("segments")
    if not words or not segs:
        return payload
    import bisect

    valid: list[tuple[float, float, int]] = []
    for idx, s in enumerate(segs):
        if s.get("words"):
            continue  # уже вложены (faster-whisper / старый формат)
        a, b = _fnum(s.get("start", 0)), _fnum(s.get("end", 0))
        if a is None or b is None:
            continue
        valid.append((a, b, idx))
    if not valid:
        return payload
    valid.sort()
    starts = [a for a, _b, _i in valid]
    buckets: dict[int, list] = {}
    for w in words:
        if not isinstance(w, dict) or w.get("start") is None \
                or w.get("end") is None:
            continue
        ws, we = _fnum(w["start"]), _fnum(w["end"])
        if ws is None or we is None:
            continue
        mid = (ws + we) / 2.0
        j = bisect.bisect_right(starts, mid) - 1
        j = min(max(j, 0), len(valid) - 1)
        a, b, idx = valid[j]
        pick, best = idx, min(b, we) - max(a, ws)
        if j + 1 < len(valid):
            a2, b2, idx2 = valid[j + 1]
            ov2 = min(b2, we) - max(a2, ws)
            if ov2 > best:
                pick, best = idx2, ov2
        buckets.setdefault(pick, []).append(w)
    out_segs: list[dict] = []
    for idx, s in enumerate(segs):
        ns = dict(s)
        ws = buckets.get(idx)
        if ws:
            ns["words"] = ws
        out_segs.append(ns)
    out = dict(payload)
    out["segments"] = out_segs
    return out


def _retrofit_punctuation(payload: dict) -> dict:
    """gigastt v3-rnnt в verbose_json держит segments[].text сырым (без
    пунктуации и регистра) - переносом, ITN и пунктуация привьются только к
    top-level 'text' (docs/api.md gigastt). У v4/e2e-профилей наоборот: текст
    уже нормализован у источника, но verbose_json там не отдаётся вовсе
    (OpenAI-роут v4: только json/text/srt/vtt), поэтому retrofit жив только
    на v3-пути.

    Линейное двухточечное выравнивание сырых слов с токенами top-level
    text по скелетам (регистр/пунктуация не важны): совпавший токен
    переносится в сегмент (регистр и знаки), несовпавшие (ITN заменил слово
    цифрой) остаются сырыми, их пунктуация при режиме достаётся
    предыдущему слову. Окно поиска ограничено - difflib SequenceMatcher на
    повторяющемся легальном тексте 2-3 часов (одним POST при
    ASR_MAX_UPLOAD_MB>=1 GB) квадратичный и весит worker. Если совпадение
    хуже ~30% - сегменты не трогаю."""
    payload = _attach_top_level_words(payload)
    top = (payload.get("text") or "").strip()
    segs = payload.get("segments") or []
    if not top or not segs:
        return payload
    top_tokens = top.split()
    raw_words: list[str] = []
    counts: list[int] = []
    seg_words: list[tuple[str, list] | None] = []
    for s in segs:
        txt_words = (s.get("text") or "").split()
        ws = s.get("words") or []
        valid_ws = (len(ws) > 0
                    and all(isinstance(w, dict) and (w.get("word") or "").strip()
                            and w.get("start") is not None
                            and w.get("end") is not None for w in ws))
        if valid_ws and len(ws) == len(txt_words):
            words = [(w["word"] or "").strip() for w in ws]
            seg_words.append(("aligned", ws))
        elif valid_ws:
            # число слов не совпало с токенами текста (пунктуация/ITN):
            # текст выравниваем по токенам, а таймстампы слов сохраняем
            words = txt_words
            seg_words.append(("raw", ws))
        else:
            words = txt_words
            seg_words.append(None)
        counts.append(len(words))
        raw_words.extend(words)
    if not raw_words or not top_tokens:
        return payload
    skel_a = [_norm_word(w) for w in raw_words]
    skel_b = [_norm_word(w) for w in top_tokens]
    nt = len(top_tokens)
    mapped = list(raw_words)
    matched = 0
    i = 0
    tail_buf = ""
    for idx, s in enumerate(skel_a):
        if i >= nt:
            break
        if not s:
            continue
        j = -1
        for c in range(i, min(nt, i + _ALIGN_WINDOW)):
            if skel_b[c] == s:
                j = c
                break
        if j >= 0:
            tail = tail_buf
            buf_from_num = bool(tail_buf)
            if j > i and not buf_from_num:
                tail = _trail_punct(top_tokens[j - 1])
            if tail and idx > 0:
                mapped[idx - 1] = mapped[idx - 1] + tail
            tail_buf = ""
            mapped[idx] = top_tokens[j]
            matched += 1
            i = j + 1
        else:
            while i < nt and skel_b[i].isdigit():
                tail = _trail_punct(top_tokens[i])
                if tail:
                    tail_buf = tail
                i += 1
    if matched < max(1, int(0.3 * len(raw_words))):
        return payload
    out = dict(payload)
    new_segs: list[dict] = []
    pos = 0
    for s, n, entry in zip(segs, counts, seg_words):
        ns = dict(s)
        ns["text"] = " ".join(mapped[pos:pos + n])
        if entry is not None:
            mode, ws = entry
            if mode == "aligned":
                ns["words"] = [dict(w, word=mapped[pos + j])
                               for j, w in enumerate(ws)]
            else:
                ns["words"] = [dict(w) for w in ws]
        pos += n
        new_segs.append(ns)
    out["segments"] = new_segs
    return out


def _granularity_rejected(text: str) -> bool:
    """True если 400/422 похож на отказ от timestamp_granularities (аудит
    12.2026): ретрай без word-granularity оправдан только для этого случая.
    Пустой текст ответа — ретраим по-старому (причину различить нельзя),
    прочие 400 с текстом («тело слишком большое» и т.п.) остаются ошибкой."""
    t = (text or "").strip().lower()
    if not t:
        return True
    return any(marker in t for marker in
               ("granularit", "timestamp_granularities", "word"))


def _gigastt_post(base: str, headers: dict, model: str, body: bytes,
                  timeout: float = 600.0) -> dict:
    import httpx
    files = {"file": ("chunk.wav", io.BytesIO(body), "audio/wav")}
    data = {"model": model, "language": "auto",
            "response_format": "verbose_json",
            "timestamp_granularities[]": ["word", "segment"]}
    r = httpx.post(f"{base}/v1/audio/transcriptions", headers=headers,
                   files=files, data=data, timeout=timeout)
    if r.status_code in (400, 422) and _granularity_rejected(r.text):
        # сервер без поддержки word granularity: повторяем без неё,
        # иначе весь ASR упал бы в дорогой faster-whisper fallback.
        # Аудит 12.2026: раньше ретрай выполнялся при ЛЮБОЙ 400/422
        # (в т.ч. «тело слишком большое») — маскируя настоящую причину.
        data.pop("timestamp_granularities[]", None)
        r = httpx.post(f"{base}/v1/audio/transcriptions", headers=headers,
                       files={"file": ("chunk.wav", io.BytesIO(body), "audio/wav")},
                       data=data, timeout=timeout)
        if r.status_code < 400:
            log.warning("gigastt: word timestamps unsupported; "
                        "falling back to segment-only")
    if r.status_code >= 400:
        raise RuntimeError(f"gigastt HTTP {r.status_code}: {r.text[:200]}")
    return r.json()


def _gigastt_post_retry(base: str, headers: dict, model: str, body: bytes,
                        retries: int | None = None,
                        timeout: float = 600.0) -> dict:
    """POST чанка с backoff: падение одного чанка не должно сбрасывать весь
    прогресс — раньше исключение на чанке 9/10 вызывало полный
    faster-whisper-прогон всей встречи в том же job."""
    n = _chunk_retries() if retries is None else retries
    last: Exception | None = None
    for attempt in range(max(1, n)):
        try:
            return _gigastt_post(base, headers, model, body, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < n - 1:
                time.sleep(min(2 ** attempt * 2, 15))
    raise RuntimeError(f"gigastt chunk failed after {n} attempts: {last}")


def _shift_segment_time(s: dict, offset: float) -> dict | None:
    """Перенести сегмент чанка на абсолютное время встречи. None — у сегмента
    нет валидных конечных start/end (внешний ASR вернул мусор/NaN).

    Вложенные words тоже сдвигаются: они нужны для пословной резки по
    diar turns, а без сдвига второй и последующие чанки дают времена
    относительно начала чанка и резка попадает не в те реплики. Если хотя
    бы одно слово без валидных конечных start/end — words отбрасывается
    целиком (пословная резка остаётся пофразовой, но текст не теряется)."""
    a, b = _fnum(s.get("start", 0)), _fnum(s.get("end", 0))
    if a is None or b is None:
        return None
    out = dict(s)
    out["start"], out["end"] = round(a + offset, 3), round(b + offset, 3)
    ws = s.get("words")
    if ws:
        shifted: list[dict] = []
        ok = bool(ws)
        for w in ws:
            if not isinstance(w, dict) or w.get("start") is None \
                    or w.get("end") is None:
                ok = False
                break
            x1, x2 = _fnum(w["start"]), _fnum(w["end"])
            if x1 is None or x2 is None:
                ok = False
                break
            shifted.append(dict(w, start=round(x1 + offset, 3),
                                end=round(x2 + offset, 3)))
        if ok and shifted:
            out["words"] = shifted
        else:
            out.pop("words", None)
    return out


def _local_chunk_fallback(body: bytes, offset: float,
                          rate: int) -> tuple[list[dict], str | None] | None:
    """Расшифровать один chunk локально (faster-whisper) — (сегменты с
    абсолютным временем, язык). None если модель недоступна (тогда поднимем
    исключение). Каждый сегмент помечается фактическим движком: ветка
    gigastt деградирует на локальный ASR поштучно, и row.engine обязан это
    отражать, а не глобальный ASR_ENGINE."""
    raw = _whisper_raw_bytes(body)
    if raw is None:
        return None
    segs, lang = raw
    out: list[dict] = []
    for s in segs:
        shifted = _shift_segment_time(s, offset)
        if shifted is not None:
            shifted["engine"] = "faster-whisper"
            out.append(shifted)
    return out, lang


def _gigastt_chunks(wav: Path) -> dict:
    """POST WAV чанками: gigastt отклоняет большие multipart-тела (400).

    Чанки выровнены по кадрам PCM; сегменты совмещаются со смещением
    по времени. Если WAV не PCM (читается не через `wave`) — один запрос.
    """
    base = settings.get("ASR_BASE_URL", "").rstrip("/")
    key = settings.get("ASR_API_KEY", "").strip()
    model = settings.get("ASR_MODEL", "ml_ctc_large").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        budget = float(settings.get("ASR_TOTAL_BUDGET_S", "10800") or 10800)
    except ValueError:
        budget = 10800.0
    deadline = time.monotonic() + max(60.0, budget)

    with wave.open(str(wav), "rb") as w:
        nch, sw, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        nframes = w.getnframes()
        if nframes <= 0:
            raise RuntimeError("пустой WAV")
        max_bytes = _max_upload_bytes()
        chunk_frames = max(1, max_bytes // (nch * sw))
        if chunk_frames >= nframes:
            w.rewind()
            remaining = max(1.0, deadline - time.monotonic())
            payload = _retrofit_punctuation(
                _gigastt_post_retry(base, headers, model,
                                    _wav_bytes(w.readframes(nframes), nch, sw, rate),
                                    timeout=min(600.0, remaining)))
            eng = engine_name()
            return dict(payload,
                        segments=[dict(s, engine=eng)
                                  for s in (payload.get("segments") or [])])

        raw: list[dict] = []
        lang = None
        step_frames = max(1, chunk_frames - rate)  # перекрытие 1 с на границах
        pos = 0
        while pos < nframes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("ASR: исчерпан общий бюджет времени")
            take = min(chunk_frames, nframes - pos)
            w.setpos(pos)
            frames = w.readframes(take)
            offset = pos / rate
            body = _wav_bytes(frames, nch, sw, rate)
            try:
                payload = _retrofit_punctuation(
                    _gigastt_post_retry(base, headers, model, body,
                                        timeout=min(600.0, remaining)))
                eng = engine_name()
                for s in payload.get("segments") or []:
                    shifted = _shift_segment_time(s, offset)
                    if shifted is not None:
                        shifted["engine"] = eng
                        raw.append(shifted)
                lang = lang or payload.get("language")
            except Exception as e:  # noqa: BLE001
                # отказ этого чанка — транскрибируем локально, СОХРАНЯЯ
                # сделанную работу остальных чанков (не полный whisper-прогон)
                local = _local_chunk_fallback(body, offset, rate)
                if local is None:
                    raise
                log.warning("chunk at %.0fs: remote failed (%s); local fallback",
                            offset, e)
                raw.extend(local[0])
                lang = lang or local[1]
            if pos + take >= nframes:
                break
            pos = min(pos + step_frames, nframes - 1)
        return {"segments": _dedupe_segments(raw), "language": lang}


def _dedupe_segments(raw: list[dict]) -> list[dict]:
    """Убрать дубли в зоне перекрытия чанков: при сильном пересечении
    остаётся более длинный сегмент.

    Сравнение со ВСЕМИ уже оставленными пересекающимися сегментами (не
    только с последним): при разошедшихся границах фразы двух смежных
    чанков дубль мог стоять не рядом в порядке сортировки и молча
    удваивать текст у границы.

    Линейный скан сохранён сознательно: kept-список не обязан дизъюнктен
    (две части одной фразы живут перекрываясь) — бисекция по нему была бы
    неверна; удешевление — границы держатся параллельными числовыми
    массивами, внутренний цикл больше не парсит float заново."""
    out: list[dict] = []
    ks: list[float] = []
    ke: list[float] = []
    for s in sorted(raw, key=lambda x: (x.get("start", 0), x.get("end", 0))):
        st, en = _fnum(s.get("start", 0)), _fnum(s.get("end", 0))
        if st is None or en is None:
            continue
        dup_idx = None
        for i in range(len(ks)):
            ov = min(ke[i], en) - max(ks[i], st)
            dur_prev = max(ke[i] - ks[i], 1e-9)
            dur_s = max(en - st, 1e-9)
            if ov > 0 and ov >= 0.85 * min(dur_prev, dur_s):
                dup_idx = i
                break
        if dup_idx is not None:
            if (en - st) > (ke[dup_idx] - ks[dup_idx]):
                out[dup_idx] = s
                ks[dup_idx], ke[dup_idx] = st, en
            continue
        out.append(s)
        ks.append(st)
        ke.append(en)
    order = sorted(range(len(out)), key=lambda i: (ks[i], ke[i]))
    return [out[i] for i in order]


def _wav_bytes(frames: bytes, nch: int, sw: int, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(sw)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def _map_verbose_to_segments(payload: dict, vad_segments: list[dict],
                             dropped: list[float] | None = None) -> list[dict]:
    """Соотнести ASR-сегменты с VAD: каждый ASR-сегмент назначается одному
    VAD-сегменту (макс. пересечение), тексты в одном VAD склеиваются по
    времени. Раньше брался только 'лучший' пересек — слова губились, а
    один ASR-сегмент попадал в несколько VAD (дубли в стенограмме).

    Для каждого VAD-ряда сохраняется `parts` — входящие ASR-сегменты
    с их собственными таймстампами: границы говорящих (diar turns) лежат
    между ними, поэтому без них фраза второго голоса при склейке пропадает
    как одна реплика одного человека.

    `engine` ряда — движки всех назначенных сегментов, через '+' при смешанной
    фразе («faster-whisper+gigastt»): чанки gigastt деградируют на локальный
    ASR поштучно, и row.engine обязан отражать источник текста, а не
    глобальный ASR_ENGINE. Начало сегмента, не пересёкшего ни одно окно,
    кладётся в `dropped` (вызыватель пишет asr_unassigned) — раньше такая
    речь терялась молча."""
    raw = sorted(payload.get("segments") or [],
                 key=lambda r: (r.get("start", 0), r.get("end", 0)))
    lang = payload.get("language")
    order = sorted(range(len(vad_segments)),
                   key=lambda i: vad_segments[i]["t_start"])
    starts = [float(vad_segments[i]["t_start"]) for i in order]
    ends = [float(vad_segments[i]["t_end"]) for i in order]
    texts: list[list[str]] = [[] for _ in vad_segments]
    parts: list[list[dict]] = [[] for _ in vad_segments]
    logprobs: list[list[float]] = [[] for _ in vad_segments]
    engs: list[set[str]] = [set() for _ in vad_segments]
    for r in raw:
        rs, re = _fnum(r.get("start", 0)), _fnum(r.get("end", 0))
        if rs is None or re is None:
            continue  # не-число/NaN/Infinity: сегмент внешнего ASR отброшен
        r = dict(r, start=rs, end=re)
        raw_text = r.get("text")
        t = raw_text.strip() if isinstance(raw_text, str) else ""
        idx = _owner_vad(rs, re, starts, ends, order)
        if idx is None:
            # пустой сегмент вне окон — не потерянная речь: asr_unassigned
            # считает только сегменты, чей текст реально нигде не прочитан
            if dropped is not None and t:
                dropped.append(rs)
            continue
        if t:
            # движок пустого сегмента строку не красит: учитываем только
            # сегменты, чей текст попал в стенограмму
            eng = r.get("engine")
            if isinstance(eng, str) and eng:
                engs[idx].add(eng)
            texts[idx].append(t)
            part = {"s": round(rs, 3), "e": round(re, 3), "t": t}
            ws = r.get("words")
            wl: list[dict] = []
            if isinstance(ws, list) and len(ws) >= 2:
                okw = True
                for w in ws:
                    if not isinstance(w, dict):
                        okw = False
                        break
                    wnum_s, wnum_e = _fnum(w.get("start")), _fnum(w.get("end"))
                    wt = (w.get("word") or "").strip() if w.get("word") is not None else ""
                    if wnum_s is None or wnum_e is None or not wt:
                        okw = False
                        break
                    wl.append({"s": round(wnum_s, 3), "e": round(wnum_e, 3),
                               "t": wt})
                if okw:
                    part["w"] = wl
            parts[idx].append(part)
        if t:
            lp = r.get("avg_logprob")
            if lp is not None and _fnum(lp) is not None:
                # числовое значение, а не сырой lp: строка "-1.2" проходит
                # валидацию, но роняет sum() на всём payload (аудит 12.2026)
                # пустой сегмент не должен размывать confidence строки
                logprobs[idx].append(_fnum(lp))
    out: list[dict] = []
    for i, seg in enumerate(vad_segments):
        lp = logprobs[i]
        conf = _conf_from_logprob(sum(lp) / len(lp)) if lp else None
        out.append({"text": " ".join(texts[i]).strip(),
                    "lang": lang, "confidence": conf,
                    "parts": parts[i] or None,
                    "engine": "+".join(sorted(engs[i])) or None})
    return out


def _owner_vad(rs: float, re: float, starts: list[float], ends: list[float],
               order: list[int]) -> int | None:
    """Индекс VAD-окна с наибольшим пересечением с [rs, re] (overlap <= 0 ->
    None).

    VAD-окна дизъюнктны и идут по времени, поэтому вместе с start отсортированы
    и end, и кандидатов отсекают два бисекта: первые окна с end >= rs и start
    до re. Прежний скан всех окон на каждый ASR-сегмент был O(V*A) на встречу
    и на многочасовой записи съедал заметное время воркера."""
    lo = bisect_left(ends, rs)
    hi = bisect_right(starts, re)
    best_pos, best_ov = None, 0.0
    for p in range(lo, hi):
        ov = min(ends[p], re) - max(starts[p], rs)
        if ov > best_ov:
            best_pos, best_ov = p, ov
    return None if best_pos is None else order[best_pos]


def _conf_from_logprob(v: float) -> float | None:
    try:
        v = _fnum(v)
        if v is None:
            return None
        return max(0.0, min(1.0, math.exp(v)))
    except Exception:  # noqa: BLE001
        return None


_whisper = None


def _whisper_model():
    """Модель singleton (иначе грузим GGPT на каждый падающий chunk)."""
    global _whisper
    if _whisper is not None:
        return _whisper
    model_id = settings.get("ASR_MODEL", "large-v3")
    if model_id in ("ml_ctc_large", "ml_ctc"):
        model_id = settings.get("WHISPER_FALLBACK_MODEL", "large-v3")
    try:
        from faster_whisper import WhisperModel
        device = settings.get("ASR_DEVICE", "cpu")
        _whisper = WhisperModel(model_id, device=device,
                                compute_type=_whisper_compute_type(device))
    except Exception as e:  # noqa: BLE001
        log.error("faster-whisper unavailable (%s)", e)
        _whisper = None
    return _whisper


def _whisper_seg_dict(s) -> dict:
    """Сырой сегмент в формат gigastt + words (пословные таймстампы для
    резки фраз на границах смены говорящего). Words берутся только
    если все валидны: частичный список разорвал бы текст фразы."""
    d = {"start": s.start, "end": s.end, "text": s.text,
         "avg_logprob": getattr(s, "avg_logprob", None)}
    words = []
    ok = True
    for w in (getattr(s, "words", None) or []):
        if w.start is None or w.end is None or not (w.word or "").strip():
            ok = False
            break
        words.append({"start": float(w.start), "end": float(w.end),
                      "word": w.word.strip()})
    if ok and len(words) >= 2:
        d["words"] = words
    return d


def _whisper_raw_bytes(wav_bytes: bytes) -> tuple[list[dict], str | None] | None:
    """Транскрибировать WAV-байты локально в сырой формат gigastt;
    (сегменты, определённый моделью язык); None при недоступности модели."""
    model = _whisper_model()
    if model is None:
        return None
    try:
        seg_iter, info = model.transcribe(io.BytesIO(wav_bytes),
                                          vad_filter=False,
                                          word_timestamps=True)
        return ([_whisper_seg_dict(s) for s in seg_iter],
                getattr(info, "language", None))
    except Exception as e:  # noqa: BLE001
        log.error("faster-whisper chunk transcription failed: %s", e)
        return None


def _whisper_compute_type(device: str) -> str:
    """float16 на GPU, int8 на CPU; OVERRIDE: WHISPER_COMPUTE_TYPE."""
    override = settings.get("WHISPER_COMPUTE_TYPE", "").strip()
    if override:
        return override
    return "float16" if device.startswith("cuda") else "int8"


def _local_chunk_retry(body: bytes, offset: float,
                       rate: int) -> tuple[list[dict], str | None] | None:
    """Локальный chunk с повторами; None — кусок не расшифрован."""
    n = _chunk_retries()
    for attempt in range(n):
        res = _local_chunk_fallback(body, offset, rate)
        if res is not None:
            return res
        if attempt < n - 1:
            time.sleep(min(2 ** attempt, 5))
    return None


def _faster_whisper_transcribe(wav: Path, vad_segments: list[dict],
                               degraded: list[float] | None = None,
                               dropped: list[float] | None = None) -> list[dict]:
    """Локальный fallback по кускам: не декодирует всю встречу в память.

    Раньше model.transcribe(str(wav)) читал весь WAV, и длинная запись
    (3 ч ≈ 690 MB float32 + копии) роняла worker по OOM. Теперь файл режется
    по ASR_LOCAL_CHUNK_S, каждый кусок идёт через `_local_chunk_fallback`
    (absolute offset), а при сбое куска уже расшифрованные куски сохраняются
    и начало куска попадает в `degraded` (вызыватель пишет asr_partial —
    иначе обрезанная стенограмма молча доходила бы до done). Не-WAV/нечитаемый
    контейнер — старый путь целиком (файл не PCM). Каждый сегмент помечается
    движком «faster-whisper»: row.engine обязан отражать источник текста."""
    model = _whisper_model()
    if model is None:
        # Пустой список текстов раньше выглядел как успешный ASR и job
        # доходил до done с пустым протоколом. Это сбой, а не «речи нет».
        raise RuntimeError(
            "faster-whisper unavailable: модель не загрузилась")
    raw: list[dict] = []
    lang: str | None = None
    try:
        with wave.open(str(wav), "rb") as w:
            nch, sw, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            nframes = w.getnframes()
            if nframes <= 0:
                raise RuntimeError("faster-whisper: пустой WAV")
            for offset, take in _chunk_ranges(nframes, rate, _local_chunk_s()):
                w.setpos(round(offset * rate))
                body = _wav_bytes(w.readframes(take), nch, sw, rate)
                res = _local_chunk_retry(body, offset, rate)
                if res is None:
                    log.error("faster-whisper: кусок на %.0fs не расшифрован "
                              "после %d попыток; сохраняю %d сегментов "
                              "предыдущих кусков", offset, _chunk_retries(),
                              len(raw))
                    if degraded is not None:
                        degraded.append(float(offset))
                    break
                segs, chunk_lang = res
                raw.extend(segs)
                lang = lang or chunk_lang
    except RuntimeError:
        raise
    except Exception as e:  # noqa: BLE001 — не WAV: старый путь целиком
        log.warning("faster-whisper: нарезка WAV недоступна (%s); "
                    "транскрибирую файл целиком", e)
        try:
            seg_iter, info = model.transcribe(str(wav), vad_filter=False,
                                              word_timestamps=True)
            raw = [dict(_whisper_seg_dict(s), engine="faster-whisper")
                   for s in seg_iter]
            lang = getattr(info, "language", None)
        except Exception as e2:  # noqa: BLE001
            raise RuntimeError(
                f"faster-whisper transcription failed: {e2}") from e2
    return _map_verbose_to_segments({"segments": raw,
                                     "language": lang or "ru"},
                                    vad_segments, dropped)
