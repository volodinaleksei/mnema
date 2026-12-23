"""Диаризация: pyannote 3.1 если установлена; fallback — один 'unknown'.

pyannote выдаёт сегменты с SPEAKER_XX. Без неё (dev/CPU) все сегменты получают
один кластер 'SPEAKER_UNKNOWN' — система продолжает работать (холодный старт),
но уточнения идут в review. Переменная DIARIZER=off выключает pyannote.

Сбой загрузки pipeline больше не мемоизируется навсегда: причина всегда
логируется, а попытка загрузки повторяется через DIAR_RETRY_SEC
(по умолчанию 600 с), чтобы временно недоступный HF (gated-модели, сетевой
сбой) не отключал диаризацию в процессе воркера до самого рестарта.
"""
from __future__ import annotations

import logging
import os
import time
import warnings
from contextlib import contextmanager
from pathlib import Path

from . import settings

log = logging.getLogger("mnema.diarize")


@contextmanager
def quiet_warnings():
    """Подавление шума сторонних библиотек (torch/pyannote) на время загрузки
    и прогона pipeline.

    Аудит 12.2026: прежний `warnings.filterwarnings("ignore")` на уровне
    модуля глушил ВСЕ предупреждения процесса worker, включая diagnostics —
    «Model was trained with pyannote.audio 0.0.1, yours is 3.4.0»
    (канонический признак устаревшего кэша весов). Теперь подавление
    действует только внутри загрузки/прогона pyannote, а подсказку о
    несоответствии версий pyannote оставляем видимой (action=default)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        warnings.filterwarnings("default", message=r".*pyannote\.audio.*")
        yield


def _retry_sec() -> float:
    try:
        return max(0.0, float(settings.get("DIAR_RETRY_SEC", "600")))
    except ValueError:
        return 600.0


def _diar_batch() -> int:
    """segmentation/embedding batch. GPU-дефолт намеренно небольшой: на
    A4000/16 ГБ batch 32 с fp32 на 30-мин записи даёт OOM, после чего вся
    встреча схлопывалась в один кластер SPEAKER_UNKNOWN."""
    try:
        return max(1, int(settings.get("DIAR_BATCH_SIZE", "4")))
    except ValueError:
        return 4


def _set_batch(pipe, batch: int) -> None:
    """Выставить batch у segmentation и embedding; запомнить его на pipe."""
    try:
        pipe._segmentation.batch_size = batch
        pipe.embedding_batch_size = batch
    except Exception:  # noqa: BLE001 — у тестовых заглушек атрибутов нет
        pass
    try:
        pipe._mnema_batch = batch
    except Exception:  # noqa: BLE001
        pass


def _is_oom(e: BaseException) -> bool:
    """Похоже ли на нехватку памяти (CUDA/CPU), а не на другую ошибку."""
    if isinstance(e, MemoryError):
        return True
    txt = str(e).lower()
    return ("out of memory" in txt or "cuda oom" in txt
            or ("batch_size" in txt and "too large" in txt))


def _run_with_batch_retry(pipe, wav: Path, batch: int, **kwargs):
    """Запуск диаризации с уменьшением batch при OOM (32→16→…→1).

    Без этого один OOM возвращал всю встречу как один SPEAKER_UNKNOWN, а
    voiceprint затем приклеивал к нему одно имя (job 65)."""
    b = max(1, int(batch))
    while True:
        _set_batch(pipe, b)
        try:
            if kwargs:
                return _run_pipeline(pipe, wav, **kwargs)
            return _run_pipeline(pipe, wav)
        except TypeError as e:
            # старая/кастомная версия pipeline не знает max_speakers —
            # не роняем всю диаризацию в SPEAKER_UNKNOWN, повторяем без hint
            if kwargs and ("max_speakers" in str(e)
                           or "unexpected keyword" in str(e)):
                log.warning("pyannote speaker hint rejected (%s) — retry without", e)
                kwargs = {}
                continue
            if b <= 1 or not _is_oom(e):
                raise
        except Exception as e:  # noqa: BLE001
            if b <= 1 or not _is_oom(e):
                raise
            nb = max(1, b // 2)
            log.warning("pyannote OOM at batch=%s (%r) — retry batch=%s",
                        b, e, nb)
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:  # noqa: BLE001
                pass
            b = nb


def diarize(wav: Path, vad_segments: list[dict]) -> list[str]:
    labels, _turns, _ratios = diarize_with_turns(wav, vad_segments)
    return labels


def _pyannote_major() -> int:
    try:
        import pyannote.audio as pa
        return int(str(getattr(pa, "__version__", "3")).split(".")[0])
    except Exception:  # noqa: BLE001
        return 3


def _diar_model() -> str:
    """Модель диаризации: DIAR_MODEL или авто по версии pyannote.

    community-1 (pyannote 4.x) использует VBx-кластеризацию, лучше считает
    спикеров и умеет overlap/exclusive; на 3.x остаётся 3.1."""
    explicit = (settings.get("DIAR_MODEL", "") or "").strip()
    if explicit:
        return explicit
    if _pyannote_major() >= 4:
        return "pyannote/speaker-diarization-community-1"
    return "pyannote/speaker-diarization-3.1"


def _auth_kwargs(token: str) -> dict:
    if _pyannote_major() >= 4:
        return {"token": token or None}
    return {"use_auth_token": token}


def speaker_hint_for(attendees: list | None) -> dict | None:
    """Подсказка pyannote по составу участников (attendees_json).

    max_speakers = N_участников + 2 (запас на гостей/неучтённые входы).
    Срабатывает от 2 участников: одинокий organizer в письме не должен
    обрезать число реальных голосов. Больше 14 участников не подсказываем
    вовсе: потолок 16 стал бы ложной верхней границей и VBx схлопывал бы
    реальных говорящих — без hint кластеризация честнее."""
    try:
        if not settings.get_bool("DIAR_ATTENDEES_HINT", True):
            return None
    except Exception:  # noqa: BLE001
        return None
    if not attendees:
        return None
    keys: set[str] = set()
    for item in attendees:
        if isinstance(item, str):
            key = item.strip().lower()
        elif isinstance(item, dict):
            key = (str(item.get("email") or "").strip().lower()
                   or str(item.get("name") or "").strip().lower())
        else:
            continue
        if key:
            keys.add(key)
    if len(keys) < 2:
        return None
    max_speakers = len(keys) + 2
    if max_speakers > 16:
        return None
    return {"max_speakers": max_speakers}


def diarize_with_turns(wav: Path, vad_segments: list[dict],
                       speaker_hint: dict | None = None
                       ) -> tuple[list[str], list | None, list | None]:
    """(labels, turns, cov_ratios); turns — [[t_start, t_end, label], ...] по
    всей записи (None если диаризатор недоступен), cov_ratios — для каждого
    VAD-сегмента доля доминантного говорящего. Метка VAD-сегмента — по
    покрытию (доминантный), а не по середине: сегмент на стыке смены голоса
    попадает к кроющему его голосу, но low-coverage сегмент помечается как
    overlap."""
    backend = _get_pyannote()
    if backend is None:
        return ["SPEAKER_UNKNOWN"] * len(vad_segments), None, None
    try:
        if speaker_hint:
            res = _pyannote_labels(backend, wav, vad_segments,
                                   speaker_hint=speaker_hint)
        else:
            res = _pyannote_labels(backend, wav, vad_segments)
        if isinstance(res, tuple):
            return res
        return res, None, None  # тестовые заглушки, возвращающие только метки
    except Exception as e:  # noqa: BLE001
        log.warning("pyannote run failed (%r) — %s segments as SPEAKER_UNKNOWN",
                    e, len(vad_segments))
        return ["SPEAKER_UNKNOWN"] * len(vad_segments), None, None


# Состояние _pipe:
#   None    — ещё не пытались загрузить
#   False   — попытка сорвалась; повтор через DIAR_RETRY_SEC
#   "off"   — отключено через DIARIZER (повторов нет)
#   Pipeline — успешно загружен
_pipe = None
_failed_ts = 0.0


def _get_pyannote():
    global _pipe, _failed_ts
    if settings.get("DIARIZER", "").lower() in ("off", "none", "energy"):
        if _pipe is not False and _pipe != "off":
            log.info("pyannote disabled via DIARIZER — all segments SPEAKER_UNKNOWN")
        _pipe = "off"
        return None
    if _pipe == "off":
        return None
    if _pipe:
        return _pipe
    if _pipe is False and time.monotonic() - _failed_ts < _retry_sec():
        return None
    try:
        with quiet_warnings():
            from pyannote.audio import Pipeline
            import torch
            tok = settings.get("HF_TOKEN", "") or settings.get("HUGGINGFACE_TOKEN", "")
            if not tok:
                log.warning("pyannote: HF_TOKEN not set — loading gated model "
                            "%s may fail", _diar_model())
            use_gpu = (settings.get("ASR_DEVICE", "cpu").startswith("cuda")
                       and torch.cuda.is_available())
            model_name = _diar_model()
            pipe = Pipeline.from_pretrained(model_name, **_auth_kwargs(tok))
        if pipe is None:
            raise RuntimeError("Pipeline.from_pretrained вернул None "
                               "(нет HF_TOKEN / нет доступа к gated-модели)")
        # в pyannote 3.x batch-размеры не проходят через from_pretrained:
        # выставляем их после загрузки (segmentation — внутренний Inference,
        # embedding читается в execute() как самостоятельный атрибут).
        batch = _diar_batch()
        _set_batch(pipe, batch)
        step = _seg_step()
        if step:
            # chunk segmentation-3.0 фиксирован (10 с), но шаг скольжения можно
            # уменьшить (Inference.step читается в slide() в момент прогона):
            # мельче смена говорящего ловится точнее ценой ~dur/step чанков.
            try:
                dur = getattr(pipe._segmentation, "duration", 0.0) or 0.0
                if 0 < step < dur:
                    pipe._segmentation.step = step
                    log.info("pyannote: segmentation step %.2f s (was default)", step)
                else:
                    log.warning("DIAR_SEG_STEP=%s out of range (0; %.1f) — ignored",
                                step, dur)
            except Exception as e:  # noqa: BLE001
                log.warning("DIAR_SEG_STEP not applied: %r", e)
        if use_gpu:
            device = torch.device(settings.get("ASR_DEVICE", "cuda:0"))
            pipe.to(device)
            log.info("pyannote: model=%s device=%s fp16=%s batch=%s",
                     model_name, device, _fp16_enabled(), batch)
        _pipe = pipe
        return _pipe
    except Exception as e:  # noqa: BLE001
        log.warning("pyannote pipeline load failed (%r) — retrying in %.0fs; "
                    "segments are SPEAKER_UNKNOWN until then",
                    e, _retry_sec())
        _pipe = False
        _failed_ts = time.monotonic()
        return None


def _seg_step() -> float:
    """DIAR_SEG_STEP — шаг скольжения segmentation (с); 0/пусто = дефолт (1.0 с).
    Меньше — чувствительнее к коротким сменам голоса, больше вычислений."""
    try:
        return max(0.0, float(settings.get("DIAR_SEG_STEP", "0") or 0))
    except ValueError:
        return 0.0


def _fp16_enabled() -> bool:
    # get_bool: понимает и False/Off (без lower() раньше не распознавались)
    return (settings.get_bool("DIAR_FP16", True)
            and settings.get("ASR_DEVICE", "cpu").startswith("cuda"))


def _run_pipeline(pipe, wav: Path, **kwargs):
    """Запуск в fp16 через autocast (tensor cores): в pyannote 3.x вход всегда
    float32, поэтому half() на весах падает — autocast конвертит активации сам.

    kwargs (num_speakers/min_speakers/max_speakers) прокидываются в pipeline;
    None-значения отбрасываются, чтобы не передавать их в pyannote."""
    import torch
    call_kw = {k: v for k, v in kwargs.items() if v is not None}
    with quiet_warnings():
        if _fp16_enabled() and torch.cuda.is_available():
            try:
                with torch.autocast(device_type="cuda", dtype=torch.float16):
                    return pipe(str(wav), **call_kw)
            except Exception as e:  # noqa: BLE001
                log.warning("fp16 diarization failed (%s); falling back to fp32", e)
        return pipe(str(wav), **call_kw)


def _turns_from_output(result) -> list:
    """turns из результата pyannote 3.x (Annotation) или 4.x (DiarizeOutput).

    В 4.x community-1 возвращает объект с .speaker_diarization и
    .exclusive_speaker_diarization; для overlap-детекции и multi_voice
    берём обычную (не exclusive) разметку."""
    ann = getattr(result, "speaker_diarization", result)
    if not hasattr(ann, "itertracks"):
        return []
    return [[float(t.start), float(t.end), str(spk)]
            for t, _, spk in ann.itertracks(yield_label=True)]


def _pyannote_labels(pipe, wav: Path, vad_segments: list[dict],
                     speaker_hint: dict | None = None
                     ) -> tuple[list[str], list, list]:
    diar = _run_with_batch_retry(
        pipe, wav, getattr(pipe, "_mnema_batch", _diar_batch()),
        **(speaker_hint or {}))
    turns = _turns_from_output(diar)
    out: list[str] = []
    ratios: list[float] = []
    for seg in vad_segments:
        label, ratio = _dominant_label(turns, seg["t_start"], seg["t_end"])
        out.append(label or "SPEAKER_UNKNOWN")
        ratios.append(ratio)
    return out, turns, ratios


def coverage_by_label(turns: list, t0: float, t1: float) -> dict[str, float]:
    """Доля (с) покрытия каждого говорящего на отрезке [t0, t1]."""
    cov: dict[str, float] = {}
    for ts, te, spk in turns:
        ov = min(te, t1) - max(ts, t0)
        if ov > 0:
            cov[spk] = cov.get(spk, 0.0) + ov
    return cov


def _dominant_label(turns: list, t0: float, t1: float) -> tuple[str | None, float]:
    """(говорящий с наибольшим покрытием, доля покрытия сегмента).

    Раньше брался поворот, содержащий середину, — сегмент на стыке
    двух говорящих (а VAD режет и по 15 с принудительно) отдавался
    одному голосу целиком и портил эталон кластера. Доля < 1 сигнализирует
    на наложение (overlap) — такой фрагмент в embedding брать нельзя."""
    dur = max(1e-9, t1 - t0)
    cov = coverage_by_label(turns, t0, t1)
    if not cov:
        return None, 0.0
    best = max(cov, key=cov.get)
    return best, min(1.0, cov[best] / dur)


def label_at_turns(turns: list, t0: float, t1: float) -> tuple[str | None, float]:
    """Покрытие для внешних вызовов (сериализованные turns из БД)."""
    return _dominant_label(turns, t0, t1)


class TurnTimeline:
    """Индекс diar turns для быстрых запросов покрытия.

    coverage_by_label сканирует все turns линейно — на пословных запросах
    (десятки тысяч слов на встречу) это O(слова × turns) и недопустимо
    медленно при рендере. Здесь покрытие предсчитано по элементарным
    интервалам между границами turns (sweep line), запрос — bisect +
    прохождение нескольких интервалов. Семантика та же, что у
    _dominant_label: (доминантный говорящий, доля покрытия)."""

    def __init__(self, turns: list):
        import bisect
        import heapq
        self._bisect = bisect
        pts = sorted({float(t[0]) for t in turns} | {float(t[1]) for t in turns})
        self.pts = pts
        self.covs: list[dict[str, float]] = []
        if len(pts) < 2:
            return
        starts = sorted((float(t[0]), float(t[1]), str(t[2])) for t in turns)
        heap: list[tuple[float, str]] = []
        i = 0
        for a, b in zip(pts, pts[1:]):
            while i < len(starts) and starts[i][0] <= a:
                heapq.heappush(heap, (starts[i][1], starts[i][2]))
                i += 1
            while heap and heap[0][0] <= a:
                heapq.heappop(heap)
            cov: dict[str, float] = {}
            for te, lbl in heap:
                if te >= b:
                    cov[lbl] = cov.get(lbl, 0.0) + (b - a)
            self.covs.append(cov)

    def dominant(self, t0: float, t1: float) -> tuple[str | None, float]:
        dur = max(1e-9, t1 - t0)
        if not self.covs:
            return None, 0.0
        i0 = self._bisect.bisect_right(self.pts, t0) - 1
        i1 = self._bisect.bisect_left(self.pts, t1)
        cov: dict[str, float] = {}
        for i in range(max(0, i0), min(i1, len(self.covs))):
            a, b = self.pts[i], self.pts[i + 1]
            ov = min(b, t1) - max(a, t0)
            if ov <= 0:
                continue
            scale = ov / (b - a)
            for lbl, c in self.covs[i].items():
                cov[lbl] = cov.get(lbl, 0.0) + c * scale
        if not cov:
            return None, 0.0
        best = max(cov, key=cov.get)
        return best, min(1.0, cov[best] / dur)
