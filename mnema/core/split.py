"""Разделение одной записи на несколько встреч (этап split).

Одна запись (непрерывный созвон) может содержать несколько совещаний подряд.
После стенограммы/уточнения голосов LLM ищет границы между совещаниями;
хвосты переезжают в дочерние Job'ы (parent_job_id), время сегментов
пересчитывается от 0, аудио режется ffmpeg-слайсами от полной копии
meeting-full.*. Дальше каждая часть обрабатывается независимо.

Идемпотентность rerun: решённый job имеет split_json (границы или skipped).
Ошибки аудио (ffmpeg) НЕ роняют job: событие split_audio_error, разделение
в БД выполняется без аудио-слайсов (протокол важнее).

Сбой применения границ (не детекции) — SplitApplyError: уже созданные потомки
передаются вызывающему (чтобы они не остались без run_structure), а в
split_json родителя фиксируется частичное решение (partial=True) и событие
split_error — rerun не создаст дубликатов.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import tempfile
from pathlib import Path

from sqlalchemy import select, update

from . import settings
from .db import get_session
from .fmt import fmt_ts as _fmt  # noqa: E402  (общий форматтер, core/fmt.py)
from .models import AudioFile, Job, ReviewRequest, Segment, SessionEvent


def split_enabled() -> bool:
    """kill-switch SPLIT_MEETINGS (по умолчанию включён)."""
    return settings.get_bool("SPLIT_MEETINGS", True)


def split_by_schedule_enabled() -> bool:
    """kill-switch SPLIT_BY_SCHEDULE (по умолчанию включён)."""
    return settings.get_bool("SPLIT_BY_SCHEDULE", True)


def _min_minutes() -> float:
    try:
        return float(settings.get("SPLIT_MIN_MINUTES", "20") or 20)
    except ValueError:
        return 20.0


def min_confidence() -> float:
    try:
        return float(settings.get("SPLIT_MIN_CONFIDENCE", "0.7") or 0.7)
    except ValueError:
        return 0.7


MIN_SEGMENTS = 10          # меньше реплик — делить нечего
MIN_TAIL_S = 120.0         # хвост короче двух минут — потомок не создаём
# Минимальный зазор между соседними границами: тот же, что у
# _dedupe_boundaries/merge_boundary_candidates. Уточнение по стенограмме
# не должно приводить к склейке (merge) или перестановке границ.
MIN_BOUNDARY_GAP_S = 60.0
# Окно, в котором уточнённая LLM граница сопоставляется плановому start_at:
# переработка/ранний конец сдвигают фактическую границу, но не на часы.
PLANNED_MATCH_WINDOW_S = 1800.0
# Статусы перезапущенной встречи, пока её релонч ещё не завершился: слот мог
# быть поглощён записью родителя, и /finished уже перевёл job в launching до
# того, как split родителя успел отработать. Границу не теряем.
_RETRY_ACTIVE_STATUSES = ("launching", "recording", "processing",
                          "awaiting_llm", "awaiting_review")


class SplitApplyError(Exception):
    """Границы приняты, но применение сорвалось на середине.

    child_ids — потомки, уже созданные и коммитнутые (их сегменты переехали):
    вызывающий обязан поставить им run_structure, иначе они зависнут в
    processing. split_json родителя помечен partial — rerun не повторит
    разделение и не создаст дубликатов."""

    def __init__(self, message: str, child_ids: list[int]):
        super().__init__(message)
        self.child_ids = list(child_ids)



def silence_gap_s() -> float:
    """Пауза между репликами (с), с которой в стенограмму для LLM вставляются
    метки тишины — длинная пауза сильный признак границы встреч."""
    try:
        return float(settings.get("SPLIT_SILENCE_GAP_S", "60") or 60)
    except ValueError:
        return 60.0


def _transient(reason: str) -> bool:
    """Причины, которые НЕ пишем в split_json: после перенастройки rerun
    должен получить шанс разделить (kill-switch, LLM не настроен)."""
    return reason in ("disabled", "llm_not_configured")


def _split_precheck(job, segs: list) -> str | None:
    """Дешёвые причины пропуска — до запроса плана и LLM."""
    if not split_enabled():
        return "disabled"
    if job.split_json is not None:
        # partial без детей — kill до первого коммита: безопасно начать заново.
        # partial с детьми — уже созданные встречи нельзя дублировать.
        if (job.split_json.get("partial")
                and not job.split_json.get("children")):
            return None
        return "already_decided"
    if job.parent_job_id is not None:
        return "child_job"
    if len(segs) < MIN_SEGMENTS:
        return "too_few_segments"
    return None


def _llm_configured() -> bool:
    try:
        from .capabilities import capability_status
        return capability_status()["llm"]["state"] == "configured"
    except Exception:  # noqa: BLE001 — недоступная проверка = LLM не настроен
        return False


def should_try_split(job, segs: list,
                     planned: list[dict] | None = None) -> str | None:
    """None — можно пробовать разделить; иначе — причина пропуска.

    planned — уже найденные границы по расписанию. Если они есть, LLM для
    детекции не нужен: план сам задаёт и границы, и темы частей.
    """
    reason = _split_precheck(job, segs)
    if reason is not None:
        return reason
    if planned:
        return None
    dur = max((s.t_end for s in segs), default=0.0)
    if dur < _min_minutes() * 60.0:
        return "too_short"
    if not _llm_configured():
        return "llm_not_configured"
    return None


def snap_boundary(segs: list, t: float, window_s: float = 120.0) -> float:
    """Граница «прищёлкивается» к паузе между сегментами VAD.

    Попадание в интервал [prev.t_end, next.t_start] — режем по t_start
    следующего сегмента. Внутри речи — сдвиг к максимуму gap'а вокруг
    кандидата (±window_s). Вне диапазона — ближайший край."""
    if not segs:
        return t
    ordered = sorted(segs, key=lambda s: s.t_start)
    for i in range(len(ordered) - 1):
        if ordered[i].t_end <= t <= ordered[i + 1].t_start:
            return ordered[i + 1].t_start
    if t <= ordered[0].t_start:
        return ordered[0].t_start
    if t >= ordered[-1].t_end:
        return ordered[-1].t_end
    best: tuple[float, int] | None = None
    for i in range(len(ordered) - 1):
        gap_mid = (ordered[i].t_end + ordered[i + 1].t_start) / 2
        if abs(gap_mid - t) > window_s:
            continue
        gap = max(0.0, ordered[i + 1].t_start - ordered[i].t_end)
        if best is None or gap > best[0]:
            best = (gap, i)
    if best is None:
        for i in range(len(ordered) - 1, -1, -1):
            if ordered[i].t_start <= t:
                return ordered[i].t_start
        return t
    return ordered[best[1] + 1].t_start


def snap_planned_boundary(segs: list, t: float,
                          window_s: float = 120.0) -> float:
    """Граница из расписания: не сдвигать её к далёкой паузе.

    Плановое время важнее эвристики; двигаем только если оно попало внутрь
    речи и рядом (в пределах window_s) есть пауза. В паузе оставляем ровно
    плановое время — иначе тишина между встречами уезжала в предыдущую часть.
    """
    if not segs:
        return t
    ordered = sorted(segs, key=lambda s: s.t_start)
    if t <= ordered[0].t_start:
        return ordered[0].t_start
    if t >= ordered[-1].t_end:
        return ordered[-1].t_end
    for i in range(len(ordered) - 1):
        if ordered[i].t_end <= t <= ordered[i + 1].t_start:
            return t
    best: tuple[float, int] | None = None
    for i in range(len(ordered) - 1):
        gap_start, gap_end = ordered[i].t_end, ordered[i + 1].t_start
        if gap_end < gap_start:
            gap_end = gap_start
        if gap_start <= t <= gap_end:
            dist = 0.0
        else:
            dist = min(abs(t - gap_start), abs(t - gap_end))
        if dist > window_s:
            continue
        if best is None or dist < best[0]:
            best = (dist, i)
    if best is None:
        return t
    return ordered[best[1] + 1].t_start


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def planned_boundaries(job, segs: list) -> list[dict]:
    """Границы по расписанию: следующие встречи той же комнаты вокруг записи.

    Берём только job'ы, созданные внешним расписанием (почта/планер/ICS), в
    том же Zoom-ID, которые ещё не стали частями split. Граница — плановый
    start_at относительно фактического начала записи (started_ts), а не
    относительно start_at: бот может войти в комнату ожидания заранее.
    Темы частей берутся из названий этих job'ов.
    """
    if not split_by_schedule_enabled():
        return []
    mid = (job.zoom_meeting_id or "").strip()
    if not mid:
        return []
    anchor = _as_utc(job.started_ts or job.start_at)
    if anchor is None:
        return []
    duration_s = max((s.t_end for s in segs), default=0.0)
    if duration_s <= 0:
        return []
    rec_end = anchor + dt.timedelta(seconds=duration_s)
    with get_session() as s:
        rows = s.scalars(select(Job).where(
            Job.zoom_meeting_id == mid,
            Job.id != job.id,
            Job.parent_job_id.is_(None),
            Job.source != "split",
            Job.created_by.in_(("mail", "planer", "ics")),
            Job.start_at >= anchor,
            Job.start_at <= rec_end,
        ).order_by(Job.start_at, Job.id)).all()
        # Встреча, погашенная room_busy и перезапущенная после освобождения
        # комнаты (relaunch после /finished или неудачного входа), могла
        # снова упасть уже с другим fail_reason или ещё идти в запуске к
        # моменту split: её слот всё равно покрыт записью родителя — статус
        # повторного запуска не должен терять границу и тему из расписания.
        retried: set[int] = set()
        row_ids = [r.id for r in rows]
        if row_ids:
            retried = set(s.scalars(select(SessionEvent.job_id).where(
                SessionEvent.event == "room_busy_retry",
                SessionEvent.job_id.in_(row_ids))).all())
    candidates: list[dict] = []
    for row in rows:
        if row.status == "scheduled":
            pass
        elif (row.id in retried
              and row.status in _RETRY_ACTIVE_STATUSES):
            pass
        elif (row.status == "failed"
              and (row.fail_reason in ("room_busy", "launch_missed")
                   or row.id in retried)):
            pass
        else:
            continue
        start = _as_utc(row.start_at)
        if start is None or start < anchor or start > rec_end:
            continue
        t = (start - anchor).total_seconds()
        if t < MIN_TAIL_S or duration_s - t < MIN_TAIL_S:
            continue
        candidates.append({
            "t": t,
            "confidence": 1.0,
            "topic_after": (row.topic or "").strip(),
            "planned_job_id": row.id,
            "planned_start_at": start,
        })
    candidates.sort(key=lambda b: b["t"])
    snapped: list[dict] = []
    for b in candidates:
        b["t"] = snap_planned_boundary(segs, float(b["t"]))
        if (b["t"] <= 0.0 or b["t"] < MIN_TAIL_S
                or duration_s - b["t"] < MIN_TAIL_S):
            continue
        snapped.append(b)
    return _dedupe_boundaries(snapped)


def _rebase_child_asr_json(s, child_id: int, b: float, hi: float) -> None:
    """Parts в asr_json потомка: родительские абсолютные `s`/`e` -> локальные
    шкалы child'а (минус b, обрезка к [0, hi-b]). Пустые после обрезки parts
    сбрасываем в None (тогда сегмент идет как целая реплика без разбивки)."""
    segs = s.scalars(select(Segment).where(
        Segment.job_id == child_id, Segment.asr_json.isnot(None))).all()
    lo_lim, hi_lim = 0.0, max(0.0, hi - b)
    for seg in segs:
        if not seg.asr_json:
            continue
        rebased = []
        for p in seg.asr_json:
            try:
                ps = float(p.get("s", 0)) - b
                pe = float(p.get("e", 0)) - b
            except (TypeError, ValueError):
                continue
            ps = max(lo_lim, ps)
            pe = min(hi_lim, pe)
            if pe - ps <= 0.01:
                continue
            q = dict(p)
            q["s"] = round(ps, 3)
            q["e"] = round(pe, 3)
            if p.get("w"):
                qw = []
                for w in p["w"]:
                    try:
                        ws0 = float(w.get("s", 0)) - b
                        we0 = float(w.get("e", 0)) - b
                    except (TypeError, ValueError):
                        continue
                    ws0 = max(lo_lim, ws0)
                    we0 = min(hi_lim, we0)
                    if we0 - ws0 <= 0.01:
                        continue
                    qw.append(dict(w, s=round(ws0, 3), e=round(we0, 3)))
                if qw:
                    q["w"] = qw
                else:
                    q.pop("w", None)
            rebased.append(q)
        seg.asr_json = rebased or None


def _clip_turns(turns: list | None, lo: float, hi: float) -> list | None:
    """Turns диаризации диапазона [lo, hi) с rebase в локальное время части."""
    if not turns:
        return None
    out = []
    for ts, te, label in turns:
        a, b = max(float(ts), lo), min(float(te), hi)
        if b - a > 0:
            out.append([a - lo, b - lo, label])
    return out


def _event(job_id: int, event: str, detail: str) -> None:
    from .events import log_event
    log_event(job_id, event, detail)


def _persist_skip(job_id: int, reason: str) -> None:
    """Разделять НЕ будем: причина в split_json + событие split_skipped.

    Преходящие причины (см. _transient) в split_json НЕ пишутся — иначе
    rerun после настройки LLM навсегда упрётся в «уже решено»."""
    if not _transient(reason):
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is not None and job.split_json is None:
                job.split_json = {
                    "skipped": reason,
                    "ts": dt.datetime.now(dt.timezone.utc).isoformat()}
            s.commit()
    _event(job_id, "split_skipped", reason)


def _dedupe_boundaries(boundaries: list[dict],
                       min_gap_s: float = MIN_BOUNDARY_GAP_S) -> list[dict]:
    from .llm_client import merge_boundary_candidates
    return merge_boundary_candidates(boundaries, min_gap_s)


def _boundary_records(accepted: list[dict], parent_topic: str) -> list[dict]:
    """Записи для split_json: topic_before — предыдущая часть, не всегда родитель."""
    out: list[dict] = []
    prev_topic = parent_topic
    for bb in accepted:
        rec = {
            "t": float(bb["t"]),
            "confidence": float(bb["confidence"]),
            "topic_before": prev_topic,
            "topic_after": bb.get("topic_after") or "",
        }
        if bb.get("planned_job_id"):
            rec["planned_job_id"] = int(bb["planned_job_id"])
        out.append(rec)
        prev_topic = rec["topic_after"] or prev_topic
    return out


def _abort_partial(job_id: int, accepted: list[dict],
                   child_ids: list[int], error: str) -> None:
    """Применение границ сорвалось: фиксируем состояние, чтобы rerun не создал
    дубликаты уже отделившихся хвостов. Ни один потомок не коммитнут —
    решение НЕ пишем: rerun получит чистый шанс. Committed хвосты — последние
    len(child_ids) границ (хвосты снимались справа налево)."""
    if child_ids:
        try:
            with get_session() as s:
                job = s.get(Job, job_id)
                if job is not None:
                    sj = dict(job.split_json or {})
                    records = _boundary_records(accepted, job.topic or "")
                    sj["boundaries"] = records[
                        len(records) - len(child_ids):]
                    sj["children"] = sorted(
                        set(list(sj.get("children") or []) + child_ids))
                    sj["partial"] = True
                    sj["error"] = error[:500]
                    sj.setdefault("ts", dt.datetime.now(
                        dt.timezone.utc).isoformat())
                    job.split_json = sj
                s.commit()
        except Exception:  # noqa: BLE001 — маркировка best effort
            pass
    try:
        _event(job_id, "split_error",
               f"применение границ сорвалось "
               f"(создано потомков: {len(child_ids)}): {error[:300]}")
    except Exception:  # noqa: BLE001 — событие не должно перекрывать причину
        pass



def _child_topic(boundary: dict, idx: int, parent_topic: str) -> str:
    """Тема потомка из LLM; fallback «<тема родителя> (часть N)» (N=2..)."""
    topic = (boundary.get("topic_after") or "").strip()
    if topic:
        return topic[:512]
    base = parent_topic.strip() or "Встреча"
    return f"{base} (часть {idx + 2})"[:512]


def _ensure_full_copy(p: dict) -> None:
    """Полная копия meeting-full.* — единственный шанс сохранить запись
    целиком при усечении (raw.* мог быть удалён KEEP_UPLOADED_SOURCE=0).

    Пишем через .part+os.replace: kill посередине не оставит усечённый
    meeting-full, который потом считался бы готовым."""
    for key, full_key in (("wav", "full_wav"), ("mp3", "full_mp3")):
        full: Path = p[full_key]
        src: Path = p[key]
        if not src.exists():
            continue
        if full.exists() and full.stat().st_size >= src.stat().st_size * 0.9:
            continue
        tmp = full.with_name(full.name + ".part")
        try:
            shutil.copyfile(str(src), str(tmp))
            os.replace(tmp, full)
        finally:
            tmp.unlink(missing_ok=True)


def _slice_audio(job_id: int, src: Path, dst: Path, lo: float, hi: float) -> bool:
    """Фрагмент [lo, hi) исходника в dst. Ошибка — событие, не исключение."""
    if not src.exists():
        return False
    from .audio import media_slice
    fd, tmp_name = tempfile.mkstemp(suffix=dst.suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        media_slice(src, lo, hi, tmp)
        if dst.suffix.lower() == ".wav":
            from .audio import wav_duration_s
            if wav_duration_s(tmp) <= 0:
                raise RuntimeError("пустой WAV-слайс (только заголовок)")
        shutil.move(str(tmp), str(dst))
        return True
    except Exception as e:  # noqa: BLE001 — аудио не роняет разделение
        tmp.unlink(missing_ok=True)
        dst.unlink(missing_ok=True)
        _event(job_id, "split_audio_error",
               f"{dst.name}: {str(e)[:300]}")
        return False


def _register_audio(job_id: int, p: dict, dur: float, kinds: tuple[str, ...]) -> None:
    with get_session() as s:
        for kind in kinds:
            path: Path = p[kind]
            if not path.exists():
                continue
            exists = s.scalars(select(AudioFile).where(
                AudioFile.job_id == job_id, AudioFile.kind == kind)).first()
            if exists is None:
                exists = AudioFile(job_id=job_id, kind=kind, path=str(path))
                s.add(exists)
            exists.bytes = path.stat().st_size
            exists.duration_s = dur
        s.commit()


def _model_name() -> str | None:
    from .llm_client import LLMError, llm_model
    try:
        return llm_model()
    except LLMError:
        return None


def _trim_straddlers(s, job_id: int, b: float) -> None:
    """Реплика, начатая до границы и окончившаяся после неё, остаётся
    предыдущей части, но обрезается по границу: текст не выходит за усечённое
    аудио части (хвост слышен потомку, текст — нет).

    2026: вместе с t_end обрезаем asr_json и text; иначе coalesce/плеер
    показывали начало следующей встречи в протоколе родителя.

    Пословные таймстампы части лежат под ключом "w" (writer: asr_client),
    а не "words": по "words" ветка резки слов никогда не срабатывала
    (аудит 12.2026), и текст straddling-части выходил за границу.
    """
    rows = s.scalars(select(Segment).where(
        Segment.job_id == job_id,
        Segment.t_start < b, Segment.t_end > b)).all()
    for seg in rows:
        seg.t_end = b
        parts = list(seg.asr_json or [])
        if not parts:
            continue
        kept = []
        trimmed = False
        for p in parts:
            try:
                start = float(p.get("s", 0))
                end = float(p.get("e", 0))
            except (TypeError, ValueError):
                continue
            if start >= b:
                continue
            if end > b:
                trimmed = True
                p = dict(p)
                p["e"] = b
                words = p.get("w")
                if words:
                    kw = []
                    for w in words:
                        try:
                            ws = float(w.get("s", 0))
                        except (TypeError, ValueError):
                            continue
                        if ws < b:
                            kw.append(w)
                    if kw:
                        p["w"] = kw
                        wt = " ".join(t for t in
                                      ((w.get("t") or "").strip() for w in kw)
                                      if t)
                        if wt:
                            p["t"] = wt
                    else:
                        # все слова после границы: текст части целиком
                        # принадлежит потомку
                        p.pop("w", None)
                        p["t"] = ""
                # без пословных таймстампов текст точно не обрезается —
                # оставляем как есть (лучше лишнее, чем потерянное)
            kept.append(p)
        seg.asr_json = kept
        if trimmed:
            # пустой new_text тоже записываем: если все слова/фразы части
            # за границей, в протоколе родителя не должен оставаться старый
            # полный текст (ровно содержимое следующей встречи)
            seg.text = " ".join(t for t in
                                ((p.get("t") or "").strip() for p in kept) if t)
        elif not kept:
            seg.text = ""
        else:
            texts = [(p.get("t") or "").strip() for p in kept]
            if texts and all(texts):
                seg.text = " ".join(texts)


def _detect_with_budget(transcript: str, topic: str,
                        duration_s: float,
                        planned: list[dict | float] | None = None) -> list[dict]:
    """Детекция границ под общим LLM-бюджетом (иначе каждое окно живёт
    отдельно и суммарно выходит за RQ-таймаут). planned — подсказка LLM
    о плановых встречах/временах границ (уточнение по стенограмме)."""
    from .llm_client import detect_meeting_boundaries, llm_budget
    try:
        seconds = float(settings.get("LLM_JOB_BUDGET_S", "10800") or 10800)
    except ValueError:
        seconds = 10800.0
    with llm_budget(seconds):
        if planned is not None:
            return detect_meeting_boundaries(
                transcript, topic=topic, duration_s=duration_s,
                planned=planned)
        return detect_meeting_boundaries(transcript, topic=topic,
                                        duration_s=duration_s)


def refine_planned_boundaries(planned: list[dict],
                              candidates: list[dict],
                              segs: list,
                              cutoff: float,
                              window_s: float = PLANNED_MATCH_WINDOW_S,
                              ) -> list[dict]:
    """Уточнить плановые границы фактическими кандидатами LLM.

    Кандидаты и плановые границы сопоставляются глобально по близости
    (ближайшая пара первой), чтобы пропущенная LLM граница не «увела»
    соседний кандидат. Кандидат уверенный (>= cutoff), в пределах window_s
    и «прищёлкивается» к паузе (snap_boundary). Кандидаты не переиспользуются.

    Кандидат применяется, только если не ломает монотонность и зазоры:
    первая граница не раньше MIN_TAIL_S, от предыдущей границы и до
    следующей плановой — не меньше MIN_BOUNDARY_GAP_S (иначе
    _dedupe_boundaries склеил бы соседние части), хвост не короче
    MIN_TAIL_S. Нарушивший ограничения кандидат отбрасывается — остаётся
    плановое время (с темой и planned_job_id из расписания).
    """
    if not planned:
        return []
    ordered = [dict(b) for b in sorted(planned, key=lambda b: float(b["t"]))]
    usable: list[tuple[int, float, float]] = []
    for i, c in enumerate(candidates):
        try:
            c_t = float(c.get("t"))
            conf = float(c.get("confidence", 0.0))
        except (TypeError, ValueError):
            continue
        if conf >= cutoff:
            usable.append((i, c_t, conf))
    # В паре едут время и confidence кандидата; исходный id нужен только
    # для used_c. Индексировать отфильтрованный usable исходным id нельзя:
    # кандидат ниже порога сдвигал индексы (IndexError/чужое время).
    pairs: list[tuple[float, int, int, float, float]] = []
    for pi, b in enumerate(ordered):
        p_t = float(b["t"])
        for ci, c_t, conf in usable:
            d = abs(c_t - p_t)
            if d <= window_s:
                pairs.append((d, pi, ci, c_t, conf))
    pairs.sort(key=lambda x: (x[0], x[1], x[2]))
    matched: dict[int, tuple[float, float]] = {}
    used_p: set[int] = set()
    used_c: set[int] = set()
    for _d, pi, ci, c_t, conf in pairs:
        if pi in used_p or ci in used_c:
            continue
        used_p.add(pi)
        used_c.add(ci)
        matched[pi] = (c_t, conf)
    duration_s = max((float(getattr(s, "t_end", 0.0)) for s in segs),
                     default=0.0)
    # плановые времена снапшотим ДО цикла: item["t"] мутируется внутри
    # (`ordered` и `out` держат одни dict), иначе prev_planned читал
    # уже уточнённое значение и гард «не пересекаем предыдущую плановую
    # границу» был мёртвым (аудит 12.2026)
    planned_ts = [float(b["t"]) for b in ordered]
    out: list[dict] = []
    prev_t = 0.0
    for pi, item in enumerate(ordered):
        if pi in matched:
            c_t, conf = matched[pi]
            new_t = snap_boundary(segs, c_t)
            prev_planned = (planned_ts[pi - 1] if pi > 0 else 0.0)
            next_planned = (planned_ts[pi + 1]
                            if pi + 1 < len(ordered) else None)
            if pi == 0:
                ok = new_t >= MIN_TAIL_S
            else:
                # не пересекаем предыдущую плановую границу и держим зазор
                # с уже принятой предыдущей границей
                ok = (new_t - prev_t >= MIN_BOUNDARY_GAP_S
                      and new_t >= prev_planned)
            if next_planned is not None:
                # до следующей плановой границы — тоже полный зазор
                # (та же разность, что проверяет merge_boundary_candidates)
                ok = ok and next_planned - new_t >= MIN_BOUNDARY_GAP_S
            if duration_s > 0.0:
                ok = ok and duration_s - new_t >= MIN_TAIL_S
            if ok:
                item["t"] = new_t
                # confidence кандидата (>= cutoff), а не max(1.0, conf):
                # качество уточнённой границы должно быть видно в split_json
                item["confidence"] = conf
        out.append(item)
        prev_t = float(item["t"])
    return out


def _migrate_reviews_for_child(s, job_id: int, child_id: int) -> int:
    """Перенести pending-уточнения родителя по меткам, ушедшим в потомка.

    ReviewRequest привязан к (job_id, cluster_label), а split переносит
    сегменты в дочерний job. Без миграции карточка /reviews показывала
    пустые «Эталонные фрагменты» (у родителя сегментов уже нет), и ответ
    оператора применялся к несуществующему кластеру. Если метка осталась
    и в родителе (кластер пересекает границу), в потомка добавляется
    копия pending-заявки; если ушла целиком — заявка переезжает.
    """
    labels = {lbl for lbl in s.scalars(select(Segment.speaker_id).where(
        Segment.job_id == child_id,
        Segment.speaker_id.is_not(None)).distinct()).all() if lbl}
    if not labels:
        return 0
    changed = 0
    rows = s.scalars(select(ReviewRequest).where(
        ReviewRequest.job_id == job_id,
        ReviewRequest.status == "pending",
        ReviewRequest.cluster_label.in_(labels),
    ).order_by(ReviewRequest.id)).all()
    for rv in rows:
        if not rv.cluster_label:
            continue
        dup = s.scalars(select(ReviewRequest.id).where(
            ReviewRequest.job_id == child_id,
            ReviewRequest.cluster_label == rv.cluster_label).limit(1)).first()
        left_parent = s.scalars(select(Segment.id).where(
            Segment.job_id == job_id,
            Segment.speaker_id == rv.cluster_label).limit(1)).first()
        if left_parent is None:
            if dup is None:
                rv.job_id = child_id
            else:
                rv.status = "superseded"
                rv.answered_by = "split"
                rv.answered_ts = dt.datetime.now(dt.timezone.utc)
            changed += 1
        elif dup is None:
            s.add(ReviewRequest(
                job_id=child_id, cluster_label=rv.cluster_label,
                candidate_profile_id=rv.candidate_profile_id,
                similarity=rv.similarity, status="pending"))
            changed += 1
    return changed


def repair_orphan_reviews(limit: int = 100) -> int:
    """Лечение pending-уточнений, оставшихся на родителе после split.

    До миграции в split заявки второй части оставались на родителе без
    сегментов/аудио. Ищем pending-заявки без сегментов на своём job'е и
    переносим/копируем их в дочерние job'ы, где есть сегменты кластера.
    Без потомков-сегментов (прочий случай потери меток) не трогаем.
    """
    now = dt.datetime.now(dt.timezone.utc)
    changed = 0
    parents: set[int] = set()
    with get_session() as s:
        rows = s.scalars(select(ReviewRequest).where(
            ReviewRequest.status == "pending"
        ).order_by(ReviewRequest.id).limit(limit)).all()
        for rv in rows:
            own = s.scalars(select(Segment.id).where(
                Segment.job_id == rv.job_id,
                Segment.speaker_id == rv.cluster_label).limit(1)).first()
            if own is not None:
                continue
            child_ids = list(s.scalars(select(Job.id).where(
                Job.parent_job_id == rv.job_id)).all())
            if not child_ids:
                continue
            targets: list[int] = []
            for cid in child_ids:
                has_seg = s.scalars(select(Segment.id).where(
                    Segment.job_id == cid,
                    Segment.speaker_id == rv.cluster_label).limit(1)).first()
                if has_seg is None:
                    continue
                dup = s.scalars(select(ReviewRequest.id).where(
                    ReviewRequest.job_id == cid,
                    ReviewRequest.cluster_label == rv.cluster_label).limit(1)).first()
                if dup is None:
                    targets.append(cid)
            if not targets:
                continue
            old_job = rv.job_id
            parents.add(old_job)
            rv.job_id = targets[0]
            changed += 1
            for cid in targets[1:]:
                s.add(ReviewRequest(
                    job_id=cid, cluster_label=rv.cluster_label,
                    candidate_profile_id=rv.candidate_profile_id,
                    similarity=rv.similarity, status="pending"))
                changed += 1
        s.commit()
    if not changed:
        return changed
    from .pipeline import resume_after_reviews, transition
    for jid in parents:
        with get_session() as s:
            job = s.get(Job, jid)
            if job is None or job.status != "awaiting_review":
                continue
            has_pending = s.scalars(select(ReviewRequest.id).where(
                ReviewRequest.job_id == jid,
                ReviewRequest.status == "pending").limit(1)).first()
            if has_pending is not None:
                continue
            proto = s.scalars(select(SessionEvent.id).where(
                SessionEvent.job_id == jid,
                SessionEvent.event == "llm_done").limit(1)).first()
        try:
            if proto is not None:
                transition(jid, "done", event="reviews_done")
            else:
                resume_after_reviews(jid)
        except Exception:  # noqa: BLE001 — repair не должен ронять maintenance
            import logging
            logging.getLogger("mnema.split").exception(
                "repair_orphan_reviews: не удалось возобновить job %s", jid)
    return changed


def _claim_child(s, job_id: int, part: dict, idx: int, parent_topic: str,
                 parent_start: dt.datetime | None) -> Job:
    """Потомок: переиспользованный job плана или новая split-job.

    Переиспользование сохраняет id, ICS-UID и плановые start_at/end_at
    вторых совещаний: они уже существуют в расписании и не должны оставаться
    failed(room_busy) дублями.
    """
    b = float(part["t"])
    planned_id = part.get("planned_job_id")
    child = s.get(Job, int(planned_id)) if planned_id else None
    if child is not None:
        claimed = s.execute(
            update(Job).where(
                Job.id == child.id,
                Job.parent_job_id.is_(None),
                Job.status.in_(("scheduled", "failed")),
            ).values(
                parent_job_id=job_id,
                source="split",
                status="processing",
                topic=_child_topic(part, idx, parent_topic),
                error=None,
                fail_reason=None,
                ended_ts=None,
                join_attempts=0,
                split_json={
                    "parent": job_id,
                    "boundary_t": b,
                    "planned_job_id": child.id,
                    "mode": "schedule",
                    "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
            ).execution_options(synchronize_session=False))
        if claimed.rowcount:
            s.refresh(child)
            return child
        s.refresh(child)
    planned_start = part.get("planned_start_at")
    child = Job(source="split", parent_job_id=job_id,
                topic=_child_topic(part, idx, parent_topic),
                status="processing", created_by="split",
                start_at=(planned_start or (
                    parent_start + dt.timedelta(seconds=b)
                    if parent_start else None)),
                split_json={"parent": job_id, "boundary_t": b,
                            "ts": dt.datetime.now(
                                dt.timezone.utc).isoformat()})
    s.add(child)
    s.flush()
    return child


def split_job(job_id: int) -> list[int]:
    """Главная функция этапа: детекция границ + разделение.

    Возвращает id созданных потомков (пусто — разделения нет/пропуск).
    LLMError из детекции — наружу (caller пишет split_skipped и не роняет
    job); всё после «граница принята» не откатывается."""
    from .paths import job_paths as _job_paths
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return []
        segs = s.scalars(select(Segment).where(
            Segment.job_id == job_id).order_by(Segment.t_start, Segment.id)).all()
        duration_s = max((s_.t_end for s_ in segs), default=0.0)
        job_topic = job.topic or ""
        parent_start = job.start_at
        parent_turns = job.diar_turns

    reason = _split_precheck(job, segs)
    if reason is not None:
        if reason != "already_decided":
            _persist_skip(job_id, reason)
        return []

    planned = planned_boundaries(job, segs)
    reason = should_try_split(job, segs, planned)
    if reason is not None:
        if reason != "already_decided":
            _persist_skip(job_id, reason)
        return []

    schedule_mode = bool(planned)
    detail = f"длительность: {duration_s:.0f} с"
    if schedule_mode:
        detail += f"; границ по расписанию: {len(planned)}"
    _event(job_id, "split_start", detail)
    if schedule_mode:
        found = [dict(b) for b in planned]
        # Расписание задаёт число частей, их темы и planned_job_id, но
        # фактический момент границы уточняется по стенограмме: встреча могла
        # переработать (12:00–13:00 -> разговор до 13:10) или закончиться
        # раньше. Любая ошибка уточнения (стенограмма, LLM, сопоставление,
        # dedupe) не должна ломать плановое разделение — остаётся план.
        if _llm_configured():
            try:
                transcript = _transcript_for_split(job_id)
                candidates = _detect_with_budget(
                    transcript, job_topic, duration_s,
                    planned=planned)
                found = _dedupe_boundaries(refine_planned_boundaries(
                    planned, candidates, segs, min_confidence()))
            except Exception as e:  # noqa: BLE001 — fallback на расписание
                found = [dict(b) for b in planned]
                _event(job_id, "split_llm_fallback",
                       f"уточнение границ по стенограмме недоступно: "
                       f"{str(e)[:300]}")
    else:
        transcript = _transcript_for_split(job_id)
        found = _detect_with_budget(transcript, job_topic, duration_s)
    cutoff = min_confidence()
    accepted = [b for b in found
                if b["confidence"] >= cutoff and b["t"] > 0
                and duration_s - b["t"] >= MIN_TAIL_S]
    if schedule_mode:
        accepted = [b for b in accepted
                    if 0 < b["t"] <= duration_s - MIN_TAIL_S]
    else:
        for b in accepted:
            b["t"] = snap_boundary(segs, float(b["t"]))
        accepted = _dedupe_boundaries(
            [b for b in accepted if 0 < b["t"] <= duration_s - MIN_TAIL_S])
    if not accepted:
        _persist_skip(job_id, "no_boundaries_found")
        return []

    p = _job_paths(job_id)
    _ensure_full_copy(p)

    # Маркер «разделение начато» пишем ДО первого потомка. Если процесс
    # убьют между коммитами, rerun увидит partial+children и не создаст
    # дубликатов (раньше marker писался только в конце/на исключении).
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is not None and job.split_json is None:
            job.split_json = {
                "partial": True,
                "planned_boundaries": _boundary_records(
                    accepted, job.topic or ""),
                "boundaries": [],
                "children": [],
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            s.commit()

    child_ids: list[int] = []
    # справа налево: сегменты переезжают ровно один раз (хвост уже снят с
    # родителя предыдущим шагом), пересчёт t=0 — один раз на хвост.
    # Сбой применения — SplitApplyError: уже созданные потомки не должны
    # остаться без run_structure, решение фиксируется partial (без дубликатов).
    try:
        for idx in range(len(accepted) - 1, -1, -1):
            b = float(accepted[idx]["t"])
            hi = float(accepted[idx + 1]["t"]) if idx + 1 < len(accepted) else duration_s
            with get_session() as s:
                _trim_straddlers(s, job_id, b)
                child = _claim_child(
                    s, job_id, accepted[idx], idx, job_topic, parent_start)
                cid = child.id
                s.execute(update(Segment)
                          .where(Segment.job_id == job_id, Segment.t_start >= b)
                          .values(job_id=cid,
                                  t_start=Segment.t_start - b,
                                  t_end=Segment.t_end - b))
                # H2: asr_json.parts хранят абсолютные таймстампы родителя;
                # их надо переставить на шкалы потомка (-b) и ограничить [0, hi-b].
                # Иначе coalesce/phrase-resort дают реплики за пределами diar turns
                # и неверные t_start при клике в плеере.
                _rebase_child_asr_json(s, cid, b, hi)
                _migrate_reviews_for_child(s, job_id, cid)
                s.commit()
            child_ids.append(cid)
            # Фиксируем прогресс сразу: kill после этой точки не должен
            # привести к повторному созданию этого же потомка.
            with get_session() as s:
                job = s.get(Job, job_id)
                if job is not None:
                    sj = dict(job.split_json or {})
                    sj["children"] = sorted(set(
                        list(sj.get("children") or []) + [cid]))
                    prev_topic = (job_topic if idx == 0
                                  else accepted[idx - 1].get("topic_after")
                                  or job_topic)
                    sj["boundaries"] = list(sj.get("boundaries") or []) + \
                        _boundary_records([accepted[idx]], prev_topic)
                    job.split_json = sj
                    s.commit()
            # 7b: пресет этапов-предков — иначе stages потомка вечно показывают
            # prep/asr/speaker «running» (ветки у потомка не запускаются)
            for ev in ("vad_done", "asr_done", "diar_done", "voiceprint_done",
                       "review_resolved"):
                _event(cid, ev, f"унаследовано от job {job_id}")
            cp = _job_paths(cid)
            got = tuple(
                kind for kind, src in (("wav", p["full_wav"]), ("mp3", p["full_mp3"]))
                if _slice_audio(cid, src, cp[kind], b, hi))
            dur = _slice_duration(cp, got)
            _register_audio(cid, cp, dur, got)
            with get_session() as s:
                child = s.get(Job, cid)
                if child is not None:
                    child.diar_turns = _clip_turns(parent_turns, b, hi)
                    s.commit()

        # решение 6: пустая тема родителя заполняется, когда разделение состоялось
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is not None and not (job.topic or "").strip():
                job.topic = f"Встреча {job_id} (часть 1)"[:512]
            s.commit()

        # родитель: усечение аудио [0, b1) (источник — полная копия) + diar + json
        b1 = float(accepted[0]["t"])
        parent_got = tuple(
            kind for kind, src in (("wav", p["full_wav"]), ("mp3", p["full_mp3"]))
            if _slice_audio(job_id, src, p[kind], 0.0, b1))
        if parent_got:
            _register_audio(job_id, p, _slice_duration(p, parent_got), parent_got)
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is not None:
                if parent_got:
                    base = job.started_ts or job.start_at
                    if base is not None:
                        if base.tzinfo is None:
                            base = base.replace(tzinfo=dt.timezone.utc)
                        job.ended_ts = base + dt.timedelta(seconds=b1)
                job.diar_turns = _clip_turns(parent_turns, 0.0, b1)
                job.split_json = {
                    "boundaries": _boundary_records(accepted, job_topic),
                    "children": sorted(child_ids),
                    "model": None if schedule_mode else _model_name(),
                    "mode": "schedule" if schedule_mode else "llm",
                    "skipped": None,
                    "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
            s.commit()
    except Exception as e:  # noqa: BLE001 — не бросать потомков без structure
        _abort_partial(job_id, accepted, child_ids, str(e))
        raise SplitApplyError(str(e), child_ids) from e
    from . import export
    if export.split_audio_enabled():
        for cid in child_ids:
            export.export_recording(cid)
    # EXPORT_SPLIT_AUDIO=0: родитель выгружается полной записью (meeting-full.*),
    # аудио потомков в шару не попадает — один файл на исходную встречу.
    export.export_recording(job_id)
    _event(job_id, "split_done",
           "границы: " + "; ".join(f"{_fmt(b['t'])} (c={b['confidence']:.2f})"
                                   for b in accepted)
           + f"; дочерние: {', '.join(str(c) for c in reversed(child_ids))}")
    return list(reversed(child_ids))


def _slice_duration(p: dict, kinds: tuple[str, ...]) -> float:
    if "wav" in kinds and p["wav"].exists():
        from .audio import wav_duration_s
        d = wav_duration_s(p["wav"])
        if d > 0:
            return d
    if "mp3" in kinds and p["mp3"].exists():
        from .audio import ffprobe_duration
        d = ffprobe_duration(p["mp3"])
        if d > 0:
            return d
    return 0.0


def _transcript_for_split(job_id: int) -> str:
    from .coalesce import coalesce_segments, expand_segments, speaker_display, transcript_lines
    from .fmt import fmt_ts as _fmt
    with get_session() as s:
        job = s.get(Job, job_id)
        turns = job.diar_turns if job is not None else None
        segs = s.scalars(select(Segment).where(
            Segment.job_id == job_id, Segment.excluded.is_(False)
        ).order_by(Segment.t_start, Segment.id)).all()
    gap = silence_gap_s()
    expanded = expand_segments(list(segs), turns)
    if gap <= 0:
        return transcript_lines(segs, turns)
    disp = coalesce_segments(expanded)
    out: list[str] = []
    prev_end: float | None = None
    for seg in disp:
        if prev_end is not None and seg.t_start - prev_end >= gap:
            out.append(f"[ТИШИНА {_fmt(prev_end)} — {_fmt(seg.t_start)} "
                       f"({seg.t_start - prev_end:.0f} c)]")
        out.append(f"{_fmt(seg.t_start)} {speaker_display(seg)}: {seg.text}")
        prev_end = max(prev_end or 0.0, seg.t_end)
    return "\n".join(out)
