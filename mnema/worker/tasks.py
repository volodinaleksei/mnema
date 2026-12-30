"""Задачи конвейера для RQ-worker (роли: asr/speaker/structure/archive).

Каждая задача идемпотентна (HT-2): повторный забег пересоздаёт результат с
нуля. Вне-зависимости (gigastt/ollama) — capability.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import shutil
from pathlib import Path

from sqlalchemy import delete, select

from ..core import settings
from ..core.db import get_session
from ..core.models import (AudioFile, Job, Protocol, ReviewRequest, Segment,
                           SessionEvent, VoiceProfile)

log = logging.getLogger("mnema.tasks")


class TaskFailure(RuntimeError):
    """Сбой конвейера с явным кодом причины (fail_reason).

    Прежняя классификация по подстрокам текста ошибки молча путала причины:
    тишина на VAD («0 сегментов») становилась безликим processing_error,
    а сбой постановки в очередь (redis) — asr_error. Теперь каждый известный
    сайт подъёма несёт код явно; текст больше не разбирается."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _fail_reason(e: Exception, fallback: str) -> str:
    """Причина сбоя: явный код TaskFailure, иначе код ветки (fallback)."""
    return e.code if isinstance(e, TaskFailure) else fallback


def _data_dir() -> Path:
    from ..core.paths import data_dir
    return data_dir()


def _job_paths(job_id: int) -> dict[str, Path]:
    from ..core.paths import job_paths
    return job_paths(job_id)


# ----------------------------------------------------------------------------- ASR
def run_orchestrate(job_id: int) -> None:
    """Точка входа конвейера: prep+VAD, затем параллельные ветки asr/speaker,
    затем join (steno+structure). В direct-режиме (без redis) — последовательно.

    Ветки пишут в разные колонки одних и тех же сегментов: asr — text/lang/
    engine/confidence, speaker — speaker_*/diar_label/needs_review. Join
    запускается через RQ depends_on после обоих веток (wait-all)."""
    settings.refresh_if_stale()
    try:
        run_prep(job_id)
        from ..core.queue import get_queue
        _, mode = get_queue("speaker")
        if mode == "rq":
            from ..core.queue import enqueue_job
            ja = enqueue_job("asr", "mnema.worker.tasks.run_asr_text", job_id)
            try:
                js = enqueue_job("speaker",
                                 "mnema.worker.tasks.run_speaker_id", job_id)
            except Exception:
                js = None
            if ja is not None and js is None:
                # частичная постановка: asr уже в очереди — снимаем её,
                # иначе сиротская ветка допишет text/asr_json в уже failed job
                _cancel_rq_job(ja)
            if js is not None and ja is None:
                # симметричный случай: speaker встал, asr не встал — снимаем
                # speaker, чтобы не гонять диаризацию для failed job
                # (статус-гард ветки подстрахует, если cancel не успел)
                _cancel_rq_job(js)
            if ja is None or js is None:
                raise TaskFailure(
                    "processing_error",
                    "не удалось поставить asr/speaker в очередь (redis?)")
            # H3: backfill phrase_resort после ОБЕИХ веток (см. комментарий
            # в run_speaker_id); если гонки не было — no-op по wait-событию.
            jb = enqueue_job("speaker",
                             "mnema.worker.tasks.run_phrase_backfill", job_id,
                             depends_on=[ja, js])
            deps = [ja, js] + ([jb] if jb is not None else [])
            if jb is None:
                # enqueue сорвался (redis недоступен): job пойдёт по старому
                # поведению, но факт должен быть виден в журнале (аудит 12.2026)
                _log_event(job_id, "phrase_backfill_enqueue_failed",
                           "run_phrase_backfill не поставлен в очередь")
            # dedupe: повторный run_orchestrate (retry/sweeper) не должен
            # ставить второй run_join поверх ожидания первого — двойной
            # join дважды гонял split/LLM по одной стенограмме
            enqueue_job("structure", "mnema.worker.tasks.run_join", job_id,
                        depends_on=deps, dedupe=True)
        else:
            run_asr_text(job_id)
            run_speaker_id(job_id)
            run_join(job_id)
    except Exception as e:  # noqa: BLE001
        # run_prep поднимает TaskFailure с явным кодом (тишина, потеря записи);
        # для прочего — код ветки processing_error
        _fail_branch(job_id, e, "processing_error")
        raise


# Аудит 12.2026: события этих прогонов — признак завершения ветки для
# гардов (_asr_committed проверяет asr_done; backfill — phrase_resort_wait).
# При повторном прогоне (failed->processing, done->processing) сегменты
# пересоздаются с нуля, а старые события делали бы гарды ложными: свежий
# resort молча пропускался бы по «уже готовому» asr_done. run_prep чистит
# их до пересоздания сегментов; пользовательские записи журнала не трогаем.
_STALE_PIPELINE_EVENTS = ("vad_start", "vad_done", "asr_start", "asr_done",
                          "asr_partial", "asr_unassigned", "diar_start",
                          "diar_done",
                          "diar_failed", "diar_merge", "voiceprint_start",
                          "voiceprint_done", "phrase_resort_wait",
                          "phrase_resort", "phrase_backfill_error",
                          "phrase_backfill_enqueue_failed",
                          "asr_error", "speaker_error", "structure_error",
                          "llm_error", "split_error", "silent_meeting",
                          "recording_lost", "processing_error",
                          "upload_failed")


def run_prep(job_id: int) -> list[dict]:
    """Распаковка (wav/mp3) + VAD + создание rows сегментов (идемпотентно)."""
    settings.refresh_if_stale()
    p = _job_paths(job_id)
    _prepare_wav(job_id, p)
    _maybe_drop_raw_source(job_id, p)
    with get_session() as s:
        s.execute(delete(SessionEvent).where(
            SessionEvent.job_id == job_id,
            SessionEvent.event.in_(_STALE_PIPELINE_EVENTS)))
        s.add(SessionEvent(job_id=job_id, event="vad_start"))
        s.commit()
    from ..core.vad import segment_speech
    wav = p["wav"]
    if not wav.exists() or wav.stat().st_size <= 44:
        with get_session() as s:
            job = s.get(Job, job_id)
        upload = job is not None and job.source == "upload"
        raise TaskFailure(
            "upload_failed" if upload else "recording_lost",
            (f"аудио архивной загрузки job {job_id} отсутствует: "
             "файл не принят или удалён"
             if upload else
             f"аудио для job {job_id} отсутствует: нет ни raw, ни wav"))
    raw_segs = segment_speech(wav)
    if not raw_segs:
        # Полная тишина: непустая запись, но VAD не нашёл ни одной реплики —
        # совещание прошло молча (микрофоны выключены или встречи не было).
        # Причина явная: оператор должен видеть «тишину», а не безликий
        # processing_error (job 86).
        raise TaskFailure(
            "silent_meeting",
            f"речи нет: VAD вернул 0 сегментов на непустом аудио (job {job_id})")
    with get_session() as s:
        s.execute(delete(Segment).where(Segment.job_id == job_id))
        for seg in raw_segs:
            s.add(Segment(job_id=job_id, raw_track="web-mix",
                          t_start=seg["t_start"], t_end=seg["t_end"], text="",
                          speaker_source="unresolved"))
        s.add(SessionEvent(job_id=job_id, event="vad_done",
                           detail=f"сегментов: {len(raw_segs)}"))
        s.commit()
    from ..core import export
    export.export_recording(job_id)  # зеркало samba: внутри try/except, не ронить конвейер
    return raw_segs


def _job_segments(job_id: int) -> list:
    with get_session() as s:
        return s.scalars(select(Segment).where(Segment.job_id == job_id)
                         .order_by(Segment.t_start, Segment.id)).all()


def _cancel_rq_job(j) -> None:
    """Снять поставленную в очередь RQ-задачу (best-effort): частичный
    сбой enqueue не должен оставлять сиротскую ветку над failed job'ом."""
    try:
        if j is not None:
            j.cancel()
    except Exception as e:  # noqa: BLE001 — отмена не удалась: статус-гард
        # веток всё равно не даст записи (job уже failed), логируем для
        # разбора вместо тихого проглатывания
        log.warning("cancel queued task failed: %s", e)


def _job_still_processing(job_id: int) -> bool:
    """Гард записи веток: job существует и в статусе processing.

    Ветки asr/speaker/join пишут в сегменты и протокол только живой
    обработки. Отмена (cancelled) или удаление job во время длинной
    транскрибации/диаризации/LLM не должны приводить к записи в
    терминальную встречу — повторный прогон пересоздаёт результат с нуля.
    """
    with get_session() as s:
        job = s.get(Job, job_id)
        return job is not None and job.status == "processing"


def _fail_branch(job_id: int, e: Exception, code: str) -> None:
    """Перевод встречи в failed с явной причиной: код TaskFailure важнее кода
    ветки (иначе тишина/потеря записи становились безликим code ветки)."""
    from ..core.pipeline import ALLOWED_TRANSITIONS, TransitionRace, transition
    from ..core.db import get_session as _gs
    with _gs() as s:
        job = s.get(Job, job_id)
        # Ветки конвейера работают только в processing. Устаревшая ветка не
        # должна ронять job, у которого стенограмма/протокол уже готовы
        # (awaiting_llm/awaiting_review/done).
        if job is None or job.status != "processing" \
                or "failed" not in ALLOWED_TRANSITIONS.get(job.status, set()):
            return
    reason = _fail_reason(e, code)
    try:
        transition(job_id, "failed", fail_reason=reason,
                   error=str(e)[:1000], event=reason)
    except (TransitionRace, ValueError):
        # параллельный writer уже сменил статус — не маскируем исходную ошибку
        pass


def _ensure_asr_text(results: list[dict]) -> None:
    """Полностью пустой ASR-результат — сбой, а не «успешная» стенограмма."""
    if results and not any((r.get("text") or "").strip() for r in results):
        raise TaskFailure(
            "asr_error",
            "ASR не распознал ни одной реплики: стенограмма пуста")


def run_asr_text(job_id: int) -> None:
    """Ветка транскрибирования: VAD-сегменты -> text (gigastt/faster-whisper)."""
    settings.refresh_if_stale()
    try:
        if not _job_still_processing(job_id):
            # отмена/удаление во время обработки: в терминальную встречу
            # результат ветки не пишем (повторный прогон пересоздаст всё)
            return
        p = _job_paths(job_id)
        wav = p["wav"]
        segs = _job_segments(job_id)
        if not segs:
            return
        if not wav.exists():
            raise RuntimeError(
                f"аудио для job {job_id} отсутствует на этапе ASR")
        from ..core.asr_client import transcribe_segments, engine_name
        engine = engine_name()
        with get_session() as s:
            s.add(SessionEvent(job_id=job_id, event="asr_start",
                               detail=f"движок: {engine}"))
            s.commit()
        vad = [{"t_start": s.t_start, "t_end": s.t_end} for s in segs]
        # (id, t_start, t_end), а не только id: на SQLite rowid segments
        # переиспользуется (AUTOINCREMENT есть только у jobs), и после rerun
        # prep с тем же числом VAD-окон новые строки получают те же id, что
        # старые. Сравнение по времени ловит такую подмену
        seg_keys = [(s.id, s.t_start, s.t_end) for s in segs]
        degraded: list[float] = []
        dropped: list[float] = []
        results = transcribe_segments(wav, vad, degraded, dropped)
        if not _job_still_processing(job_id):
            # отмена пришла, пока шла расшифровка: в терминальную встречу
            # текст не пишем (гард на входе длинной транскрибации недостаточен)
            return
        with get_session() as s:
            rows = s.scalars(select(Segment).where(Segment.job_id == job_id)
                             .order_by(Segment.t_start, Segment.id)).all()
            if [(r.id, r.t_start, r.t_end) for r in rows] != seg_keys:
                # набор сегментов изменился, пока шла транскрибация
                # (параллельный rerun prep пересоздал строки): zip молча
                # обрезал бы или смешал строки. Прежний raise валил job в
                # failed(asr_error), хотя живой прогон пересоздаёт результат
                # с нуля — устаревшая ветка просто уходит молча
                log.warning("job %s: сегменты изменились во время ASR — "
                            "результат ветки не привязывается к строкам",
                            job_id)
                return
            # пустой ASR-результат — сбой, но проверяем его ПОСЛЕ стража
            # сегментов: устаревшая ветка с пустым результатом не должна
            # валить живой rerun через _fail_branch
            _ensure_asr_text(results)
            for row, txt in zip(rows, results):
                row.text = txt.get("text", "")
                row.lang = txt.get("lang")
                # фактический движок строки (чанки gigastt деградируют на
                # локальный ASR поштучно); без метки — глобальный ASR_ENGINE
                row.engine = txt.get("engine") or engine
                row.confidence = txt.get("confidence")
                row.asr_json = txt.get("parts")
            if degraded:
                # частичная стенограмма: хвост записи не расшифрован —
                # оператор должен видеть неполноту, а не молча получить
                # обрезанный протокол в статусе done
                s.add(SessionEvent(
                    job_id=job_id, event="asr_partial",
                    detail=f"не расшифровано кусков: {len(degraded)}; "
                           f"с секунд: "
                           f"{', '.join(str(round(x)) for x in degraded[:8])}"))
            if dropped:
                # распознаваемая речь не попала ни в одно VAD-окно: текст
                # нигде не прочитан — молчаливая потеря реплик, теперь событие
                s.add(SessionEvent(
                    job_id=job_id, event="asr_unassigned",
                    detail=f"сегменты вне VAD-окон: {len(dropped)}; "
                           f"с секунд: "
                           f"{', '.join(str(round(x)) for x in dropped[:8])}"))
            s.add(SessionEvent(job_id=job_id, event="asr_done",
                               detail=f"движок: {engine}"))
            s.commit()
    except Exception as e:  # noqa: BLE001
        _fail_branch(job_id, e, "asr_error")
        raise


def run_speaker_id(job_id: int) -> None:
    """Ветка говорящих: диаризация (как говорил) + voiceprint-матчинг (кто)."""
    settings.refresh_if_stale()
    try:
        if not _job_still_processing(job_id):
            # отмена/удаление во время обработки: тяжёлую диаризацию для
            # терминальной встречи не запускаем и ничего не пишем
            return
        p = _job_paths(job_id)
        wav = p["wav"]
        segs = _job_segments(job_id)
        if not segs:
            return
        vad = [{"t_start": s.t_start, "t_end": s.t_end} for s in segs]
        # (id, t_start, t_end), не только id: rowid segments на SQLite
        # переиспользуется, и rerun prep может выдать те же id с новыми
        # временами окна (см. run_asr_text)
        seg_keys = [(s.id, s.t_start, s.t_end) for s in segs]
        from ..core.diarize import diarize_with_turns, speaker_hint_for
        with get_session() as s:
            s.add(SessionEvent(job_id=job_id, event="diar_start",
                               detail=f"сегментов: {len(segs)}"))
            s.commit()
            job_row = s.get(Job, job_id)
            hint = speaker_hint_for(job_row.attendees_json if job_row else None)
        try:
            if hint:
                labels, turns, ratios = diarize_with_turns(wav, vad,
                                                           speaker_hint=hint)
            else:
                labels, turns, ratios = diarize_with_turns(wav, vad)
        except Exception as e:  # noqa: BLE001
            log.warning("diarize failed (%s) — all segments SPEAKER_UNKNOWN", e)
            labels, turns, ratios = ["SPEAKER_UNKNOWN"] * len(segs), None, None
        # turns is None = диаризация недоступна/сорвалась (OOM, DIARIZER=off).
        # В этом случае нельзя отдавать всю встречу voiceprint'у: один общий
        # кластер матчится в одного человека и «схлопывает» все голоса (job 65).
        diar_failed = turns is None
        if not _job_still_processing(job_id):
            # отмена пришла, пока шла диаризация: в терминальную встречу
            # метки/turns не пишем (гард на входе недостаточен)
            return
        with get_session() as s:
            rows = s.scalars(select(Segment).where(Segment.job_id == job_id)
                             .order_by(Segment.t_start, Segment.id)).all()
            if [(r.id, r.t_start, r.t_end) for r in rows] != seg_keys:
                # набор сегментов изменился, пока шла диаризация (rerun prep
                # пересоздал строки): метки labels[i] разъехались бы с
                # строками по индексу. Как и в ASR-ветке, устаревшая ветка
                # уходит молча — живой прогон пересоздаёт результат с нуля
                log.warning("job %s: сегменты изменились во время диаризации — "
                            "метки ветки не привязываются к строкам", job_id)
                return
            for i, row in enumerate(rows):
                label = labels[i] if i < len(labels) else "SPEAKER_UNKNOWN"
                if row.speaker_source in ("voice_mix", "voice_skip"):
                    # операторская пометка микса/пропуска: перезаписывать её на
                    # multi_voice/не-озвученный при повторной диаризации нельзя
                    continue
                row.speaker_id = label
                row.diar_label = label
                ratio = ratios[i] if (ratios and i < len(ratios)) else None
                if turns and ratio is not None and ratio < _overlap_ratio_min():
                    # в сегменте два голоса: embedding из него взять нельзя,
                    # имя не присваиваем — только review. Без turns (CPU/диари
                    # отсутствует) coverage не известен — не клеим.
                    row.speaker_source = "multi_voice"
                    row.needs_review = True
                elif diar_failed:
                    # имена не проставляем и ждём ре-рана диаризации
                    row.speaker_name = None
                    row.needs_review = True
            job = s.get(Job, job_id)
            if job is not None:
                job.diar_turns = turns
            s.add(SessionEvent(job_id=job_id, event="diar_done",
                               detail=f"кластеров: {len(set(labels))}"))
            if diar_failed:
                # Без voiceprint'а имена взять негде: выносим кластеры
                # (обычно один SPEAKER_UNKNOWN) оператору, иначе run_join не
                # увидит pending review и опубликует «Голос SPEAKER_UNKNOWN».
                from ..core.speaker_match import ensure_diar_failed_reviews
                n_reviews = ensure_diar_failed_reviews(s, job_id)
                s.add(SessionEvent(
                    job_id=job_id, event="diar_failed",
                    detail="диаризация недоступна: имена не проставляем, "
                           "нужен повторный запуск после починки batch/GPU; "
                           f"review-заявок: {n_reviews}"))
            s.commit()
        # H3: гонка чтения asr_json устранена переносом resort в backfill:
        # если speaker-ветка дошла до phrase_resort раньше, чем asr-ветка
        # закоммитила asr_json, _resort_pass откладывает resort (событие
        # phrase_resort_wait), а задача run_phrase_backfill повторяет его
        # ПОСЛЕ asr_done и ДО run_join (зависимости ниже). Старое поведение
        # (молчаливый no-op resort) оставляло перебивания доминантному
        # говорящему. Смягчение-заглушка PHRASE_VERIFY=0 больше не нужна
        # для этой гонки.
        if not diar_failed:
            _run_speaker(job_id)
        # Повторная диаризация могла переименовать кластеры: pending-вопросы
        # про метки, которых больше нет, закрываем, иначе job висит до 48 ч.
        with get_session() as s:
            from ..core.speaker_match import supersede_empty_reviews
            supersede_empty_reviews(s, job_id, all_labels=True)
            s.commit()
    except Exception as e:  # noqa: BLE001
        _fail_branch(job_id, e, "speaker_error")
        raise


def run_phrase_backfill(job_id: int) -> None:
    """H3: повторный phrase_resort, когда speaker-ветка обогнала asr.

    Ставится run_orchestrate с depends_on=[asr, speaker] — к этому моменту
    asr_json записан гарантированно. resorts_backfill сам решает, была ли
    гонка (событие phrase_resort_wait от первого прохода), и сам не роняет
    job: resort — улучшение качества поверх уже записанных данных."""
    try:
        settings.refresh_if_stale()
        from ..core.speaker_match import resort_backfill
        resort_backfill(job_id)
    except Exception as e:  # noqa: BLE001 — backfill не роняет job
        from ..core.log_setup import setup_logging
        log = setup_logging("worker")
        log.exception("phrase backfill %s failed (non-fatal)", job_id)
        try:
            with get_session() as s:
                s.add(SessionEvent(
                    job_id=job_id, event="phrase_backfill_error",
                    detail=str(e)[:500]))
                s.commit()
        except Exception:  # noqa: BLE001
            pass


def run_join(job_id: int) -> None:
    """Слияние веток после обоих: steno.md, затем split+LLM — только когда все
    говорящие определены. При нераспознанных голосах stop в awaiting_review
    (анализ LLM идёт ПОСЛЕ уточнения людей, а не до него).

    Voiceprint-матчинг (_run_speaker) идёт в speaker-ветке (см. run_speaker_id),
    а НЕ здесь: RQ запускает этот join через depends_on после обоих веток."""
    settings.refresh_if_stale()
    try:
        # статус-гард до первой записи: отмена, пришедшая пока ветки
        # считались, не должна получить steno/export поверх cancelled
        # (cancelled терминален; см. также _structure_stopped ниже)
        if not _job_still_processing(job_id):
            return
        p = _job_paths(job_id)
        _write_steno(job_id, p)
        if _route_awaiting_review_if_unresolved(job_id):
            return
        _run_split_and_structure(job_id)
    except Exception as e:  # noqa: BLE001
        _fail_branch(job_id, e, "processing_error")
        raise


def _route_awaiting_review_if_unresolved(job_id: int) -> bool:
    """True если есть pending review-request: status -> awaiting_review с дедлайном."""
    from ..core.pipeline import review_requests_resolved, transition
    if review_requests_resolved(job_id):
        return False
    import datetime as dt
    # get_int, а не int(get(...)): мусорное значение в панели настроек не
    # должно ронять ветку ValueError на ровном месте
    hours = settings.get_int("REVIEW_TIMEOUT_HOURS", 48)
    with get_session() as s:
        job = s.get(Job, job_id)
        job.review_deadline = (dt.datetime.now(dt.timezone.utc)
                               + dt.timedelta(hours=hours))
        s.commit()
    transition(job_id, "awaiting_review")
    try:
        from ..core.pipeline import notify_review_pending
        notify_review_pending(job_id, reminder=False)
    except Exception as e:  # noqa: BLE001 — письмо не рушит конвейер
        log.warning("review pending notify failed (job %s): %s", job_id, e)
    return True


def run_asr_pipeline(job_id: int) -> None:
    """Последовательный режим (dev/tests/без redis): ветки в таком порядке."""
    settings.refresh_if_stale()
    try:
        run_prep(job_id)
        run_asr_text(job_id)
        run_speaker_id(job_id)
        run_join(job_id)
    except Exception as e:  # noqa: BLE001
        _fail_branch(job_id, e, "asr_error")
        raise


def _maybe_drop_raw_source(job_id: int, p: dict) -> None:
    """KEEP_UPLOADED_SOURCE=0: удалить исходный архив (и его AudioFile-row)
    после успешного извлечения meeting.wav/mp3. Только для source=upload.

    Удаление по пути (не по kind), чтобы не задеть дистрибутивные row
    meeting.wav/meeting.mp3."""
    from sqlalchemy import select as _select
    from ..core.models import Upload
    from ..core.uploads import keep_source
    if keep_source():
        return
    if not p["wav"].exists() or not p["mp3"].exists():
        return
    raw = _find_raw(p["dir"])
    if raw is None:
        return
    if str(raw) == str(p["wav"]) or str(raw) == str(p["mp3"]):
        return  # raw и есть дистрибутив — не удаляем
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None or job.source != "upload":
            return
        s.execute(delete(AudioFile).where(AudioFile.job_id == job_id,
                                          AudioFile.path == str(raw)))
        for up in s.scalars(_select(Upload).where(Upload.job_id == job_id)).all():
            if up.status == "complete" and up.path == str(raw):
                up.path = ""
        s.commit()
    raw.unlink(missing_ok=True)


def _link_or_copy(src: Path, dst: Path) -> None:
    """Hardlink вместо копии (обычно тот же volume /data): экономия в GB.
    При невозможности hardlink'а (разные FS) — copyfile."""
    if dst.exists():
        dst.unlink()
    try:
        os.link(str(src), str(dst))
    except OSError:
        shutil.copyfile(str(src), str(dst))


def _find_raw(job_dir: Path) -> Path | None:
    """Найти исходный файл конвейера: raw.webm (запись) или raw.<ext> (архив-загрузка).

    Производные файлы конвейера называются meeting.*, тогда как raw.* создаёт
    только finalize загрузки (или web-bot) — любой raw.<ext> это источник."""
    from ..core.audio import MEDIA_EXTENSIONS
    cand = job_dir / "raw.webm"
    if cand.exists():
        return cand
    for f in sorted(job_dir.glob("raw.*")):
        if f.suffix.lower() in MEDIA_EXTENSIONS:
            return f
    return None


def _wav_looks_complete(wav: Path, raw_dur_s: float) -> bool:
    """H4: wav от убитого процесса (RQ SIGKILL / deploy --force-recreate / OOM)
    бывает обрезанным и проходит проверку `size>44` вечно, после чего VAD/ASR
    молча обрабатывают голову, а хвост теряется. Сравниваем длительность
    wav с источником; большой дефицит — читаем неполным."""
    from ..core.audio import wav_duration_s
    if not wav.exists() or wav.stat().st_size <= 44:
        return False
    if raw_dur_s <= 0:
        return True  # источник не измерим — не пересобираем вслепую
    got = wav_duration_s(wav)
    if got <= 0:
        return False
    # допуск 20%: дифференты метаданных/decoding, но не половинная запись
    return got >= raw_dur_s * 0.8


def _is_split_parent(job) -> bool:
    """Родитель уже разделённой записи: его wav намеренно усечён.

    Повторный prep не должен восстанавливать полную запись из raw: иначе
    протокол «части 1» снова получит текст всех потомков."""
    return bool(job is not None and job.parent_job_id is None
                and isinstance(job.split_json, dict)
                and job.split_json.get("boundaries"))


def _ensure_mp3(p: dict, raw: Path) -> None:
    """Досоздать отсутствующий/обрезанный mp3 при уже готовом wav.

    Раньше ранний return «wav полный» не проверял mp3: после kill посреди
    кодирования оставался усечённый meeting.mp3, и ссылка в письме вела на
    битый файл."""
    mp3 = p["mp3"]
    from ..core.audio import (ffprobe_duration, media_to_mp3, wav_duration_s,
                              webm_to_mp3)
    if mp3.exists() and mp3.stat().st_size > 0:
        want = wav_duration_s(p["wav"])
        got = ffprobe_duration(mp3)
        if want <= 0 or got >= want * 0.8:
            return
        log.warning("job mp3 truncated (%.0f s vs %.0f s) — rebuilding",
                    got, want)
        mp3.unlink(missing_ok=True)
    if raw.suffix.lower() == ".webm":
        ok = webm_to_mp3(raw, mp3) or _wav_to_mp3(p)
    else:
        ok = media_to_mp3(raw, mp3) or _wav_to_mp3(p)
    if not ok:
        log.warning("mp3 encoder unavailable — serving wav/webm instead")


def _prepare_wav(job_id: int, p: dict) -> None:
    """Исходник (webm-запись или архивный видео/audio) -> wav/mp3.

    wav пишется в .part и перемещается атомарно (os.replace): если
    процесс убили посередине ffmpeg, на месте не остаётся выглядящий
    полным обрезанный файл (H4)."""
    from ..core.audio import webm_to_wav16k, webm_to_mp3, repair_webm, wav_duration_s
    from ..core.audio import media_to_wav16k, media_to_mp3
    raw = _find_raw(p["dir"])
    if raw is None:
        return
    with get_session() as s:
        split_parent = _is_split_parent(s.get(Job, job_id))
    if split_parent:
        if p["wav"].exists() and p["wav"].stat().st_size > 44:
            _ensure_mp3(p, raw)
            return
        raise RuntimeError(
            f"job {job_id}: wav разделённой встречи отсутствует; "
            "полную запись из raw не восстанавливаем")
    if p["wav"].exists() and p["wav"].stat().st_size > 44:
        from ..core.audio import decoded_duration_s, ffprobe_duration
        raw_dur = (ffprobe_duration(raw) if raw.suffix.lower() != ".webm"
                   else decoded_duration_s(raw))
        if _wav_looks_complete(p["wav"], raw_dur):
            _ensure_mp3(p, raw)
            return
        log.warning("job %s: wav truncated (%.0f s vs ~%.0f s) — rebuilding",
                    job_id, wav_duration_s(p["wav"]), raw_dur)
        p["wav"].unlink(missing_ok=True)
    is_webm = raw.suffix.lower() == ".webm"
    tmp_wav = p["wav"].with_name(p["wav"].name + ".part")
    try:
        dur = 0.0
        if is_webm:
            if not _webm_ok(raw):
                repair_webm(raw)
            webm_to_wav16k(raw, tmp_wav)
            dur = wav_duration_s(tmp_wav)
            if not p["mp3"].exists():
                ok = webm_to_mp3(raw, p["mp3"]) or _wav_to_mp3(p)
                if not ok:
                    pass  # mp3 enc недоступен — выдаём wav как дистрибутив
        elif raw.suffix.lower() == ".wav":
            # архивный wav любого формата: пересэмплируем в canonical 16k mono
            media_to_wav16k(raw, tmp_wav)
            dur = wav_duration_s(tmp_wav)
            if not p["mp3"].exists():
                ok = media_to_mp3(raw, p["mp3"]) or _wav_to_mp3(p)
                if not ok:
                    # mp3 enc недоступен — выдаём wav как дистрибутив
                    log.warning("mp3 encode failed for %s (archived wav) — "
                                "serving wav as distribution", raw)
        elif raw.suffix.lower() == ".mp3":
            from ..core.audio import ffprobe_duration
            if raw != p["mp3"]:
                _link_or_copy(raw, p["mp3"])  # готовая дорожка для выдачи
            dur = ffprobe_duration(raw)
            media_to_wav16k(raw, tmp_wav)
        else:
            # video/контейнер: извлекаем первую audio-дорожку
            media_to_wav16k(raw, tmp_wav)
            dur = wav_duration_s(tmp_wav)
            if not p["mp3"].exists():
                media_to_mp3(raw, p["mp3"])
        os.replace(tmp_wav, p["wav"])  # только полный wav занимает финальный путь
    finally:
        tmp_wav.unlink(missing_ok=True)
    _register_audio_files(job_id, p, dur)


def _wav_to_mp3(p: dict) -> bool:
    from ..core.audio import wav16k_to_mp3
    return wav16k_to_mp3(p["wav"], p["mp3"])


def _webm_ok(webm: Path) -> bool:
    from ..core.audio import ffprobe_duration
    return ffprobe_duration(webm) > 0


def _register_audio_files(job_id: int, p: dict, dur: float) -> None:
    with get_session() as s:
        for kind, path in (("wav", p["wav"]), ("mp3", p["mp3"])):
            if path.exists():
                exists = s.scalars(select(AudioFile).where(
                    AudioFile.job_id == job_id, AudioFile.kind == kind)).first()
                if exists is None:
                    s.add(AudioFile(job_id=job_id, kind=kind, path=str(path),
                                    bytes=path.stat().st_size, duration_s=dur))
        s.commit()


def run_structure(job_id: int) -> None:
    """Возврат после уточнения спикеров: steno.md с итоговыми именами + LLM.
    Тот же путь для resume/review-timeout/rerun: попытка разделения внутри."""
    settings.refresh_if_stale()
    try:
        # статус-гард до первой записи: отмена, пришедшая после постановки
        # run_structure в очередь, не должна получить steno/export
        if not _job_still_processing(job_id):
            return
        _write_steno(job_id, _job_paths(job_id))
        _run_split_and_structure(job_id)
    except Exception as e:  # noqa: BLE001
        _fail_branch(job_id, e, "processing_error")
        raise


def _run_split_and_structure(job_id: int) -> None:
    """Этап split (попытка разделения записи на несколько встреч) перед LLM.

    Ошибка детекции (LLMError и иная) не роняет job: событие split_skipped,
    дальше — обычный _run_structure по полной записи. Сбой применения границ
    (SplitApplyError) — событие split_error, но частично созданные потомки
    всё равно получают run_structure (иначе зависнут в processing). Падение
    потомка не трогает родителя."""
    from ..core import split as split_core
    if _structure_stopped(job_id, "до split"):
        return
    apply_failed = False
    try:
        child_ids = split_core.split_job(job_id)
    except split_core.SplitApplyError as e:
        _log_event(job_id, "split_error",
                   f"сбой применения границ: {str(e)[:300]}")
        child_ids = e.child_ids
        apply_failed = True
    except Exception as e:  # noqa: BLE001 — split не причина топить job
        _log_event(job_id, "split_skipped", f"ошибка детекции: {str(e)[:300]}")
        child_ids = []
    if child_ids:
        # родительский steno устарел (содержит хвост второй встречи) —
        # перезаписываем до _run_structure (он переиспользует файл)
        _write_steno(job_id, _job_paths(job_id))
        from ..core.queue import enqueue_job
        for cid in child_ids:
            if enqueue_job("structure", "mnema.worker.tasks.run_structure",
                           cid, dedupe=True) is None:
                try:
                    run_structure(cid)  # direct-режим: inline
                except Exception as ce:  # noqa: BLE001 — падение потомка не трогает родителя
                    # run_structure уже проводит потомка через _fail_branch;
                    # но тихий pass в этой ветке терял след (напр. если
                    # _fail_branch сам упал). Фиксируем в log.
                    log.warning("split child %s structure failed: %r", cid, ce)
    if apply_failed:
        raise TaskFailure(
            "split_error",
            "split: применение границ не завершено, "
            "родительская стенограмма может быть неполной")
    _run_structure(job_id)


def _log_event(job_id: int, event: str, detail: str) -> None:
    from ..core.events import log_event
    log_event(job_id, event, detail)


def _structure_stopped(job_id: int, when: str) -> bool:
    """True, если job отменён или удалён — протокол строить нельзя (P2-8).

    Отмена из API может прийти, пока worker уже в processing (LLM-вызов идёт
    минутами). Писать md/docx/json отменённой встречи и переводить её обратно
    в done/awaiting_llm нельзя: статус cancelled терминальный."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            reason = "deleted"
        elif job.status == "cancelled":
            reason = "cancelled"
        else:
            return False
    if reason == "cancelled":
        _log_event(job_id, "llm_cancelled",
                   f"{when}: встреча отменена — протокол не построен")
    log.info("structure job %s: %s — job %s, протокол не строится",
             job_id, when, "удалён" if reason == "deleted" else "отменён")
    return True


def run_voice_enroll(job_id: int, cluster_label: str) -> None:
    """Реестр голоса: уточнение кластера оператором (или тайм-автом) докачивает
    профиль новым эталоном-эмбом кластера. Только в worker (есть pyannote);
    в api с backends=None выход без hash-мусора. Авто-ответы voiceprint
    исключены, чтобы не усиливать обратную связи. Синтетический фрагмент
    (`-p`/`-x`) не докачивается: кусок чужой строки — шумный эталон.

    Ref-set вместо EMA: каждый источник — отдельный эталон (ref_embeddings),
    матчинг идёт по max cosine; среднее embedding — продюсировано кеш.
    EMA, перемешивающий всех в один вектор, размывал похожие голоса."""
    settings.refresh_if_stale()
    from ..core.speaker import _embedding_backend
    if _embedding_backend() != "pyannote":
        return
    from ..core.speaker_backfill import is_fragment_cluster_label
    if is_fragment_cluster_label(cluster_label):
        _log_event(job_id, "voice_enroll_skipped",
                   f"фрагмент {cluster_label}: не источник эталона")
        return
    with get_session() as s:
        r = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.cluster_label == cluster_label,
            ReviewRequest.status == "confirmed")).first()
        if r is None or not r.candidate_profile_id or r.answered_by == "voiceprint":
            return
        if profile_absent(s, r.candidate_profile_id):
            return
        profile_id = r.candidate_profile_id
    try:
        from ..core.speaker_backfill import cluster_embedding_for
        emb = cluster_embedding_for(job_id, cluster_label)
    except Exception as e:  # noqa: BLE001 — enroll не ронит уточнение
        log.warning("voice_enroll failed (job %s): %s", job_id, e)
        return
    if not emb:
        return
    from ..core.speaker_backfill import append_ref
    with get_session() as s:
        profile = s.get(VoiceProfile, profile_id)
        if profile is None:
            return
        if not append_ref(profile, emb, _cluster_source_key(job_id, cluster_label)):
            stats = dict(profile.match_stats or {})
            stats["enroll_skipped_dup"] = stats.get("enroll_skipped_dup", 0) + 1
            profile.match_stats = stats
            s.commit()
            return
        stats = dict(profile.match_stats or {})
        stats["enrollments"] = stats.get("enrollments", 0) + 1
        profile.match_stats = stats
        s.commit()
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="voice_enroll",
                           detail=f"кластер {cluster_label} -> профиль {profile_id}"))
        s.commit()
    _enqueue_rematch_pending()


def _enqueue_rematch_pending() -> None:
    """После нового эталона перематчить встречи с pending-уточнениями.

    Фоновая задача speaker с dedupe: массовые enroll не плодят N одинаковых
    проходов; при выключенном SPEAKER_REMATCH_PENDING или недоступном redis —
    no-op (ручной rematch остаётся доступен)."""
    try:
        if not settings.get_bool("SPEAKER_REMATCH_PENDING", True):
            return
        from ..core.queue import enqueue_job
        enqueue_job("speaker", "mnema.worker.tasks.run_rematch_pending",
                    dedupe=True, dedupe_started=True)
    except Exception as e:  # noqa: BLE001 — rematch не ронит enroll
        log.warning("rematch pending enqueue failed: %s", e)


def run_rematch_pending() -> None:
    """Пере-матчинг встреч с pending-уточнениями по текущим эталонам."""
    settings.refresh_if_stale()
    from ..core.speaker_backfill import rematch_pending_jobs
    limit = settings.get_int("SPEAKER_REMATCH_LIMIT", 20) or 20
    try:
        done = rematch_pending_jobs(limit=limit)
    except Exception as e:  # noqa: BLE001 — фоновый улучшатель не ронит очередь
        log.warning("rematch pending failed: %s", e)
        return
    log.info("rematch pending: обработано встреч %s", len(done))


# Профилей за один проход run_repair_profiles: смена модели эмбеддингов
# устаревает все профили разом, а rematch каждого — тяжёлый GPU-труд;
# остаток дозаходится продолжением, а не одной многочасовой задачей
_REPAIR_BATCH = 5


def run_repair_profiles() -> None:
    """Пересобрать эталоны несовместимых/пустых профилей (пачкой) + rematch.

    Лечит легаси 32-D/512-D после смены модели эмбеддингов; выполняется в
    worker (нужен pyannote + wav встреч). Ошибка одного профиля не роняет
    остальные. Смена модели делает устаревшими СРАЗУ все профили, а rematch в
    run_reverify_profile тяжёлый — за проход берётся не более _REPAIR_BATCH
    профилей; если кандидаты остались, задача переставляется в очередь для
    следующей пачки.

    repair_attempt_ts ставится ДО пересборки профиля: при kill по timeout
    задачи уже обработанные профили не повторяются. Если после попытки эталон
    всё ещё несовместим, в match_stats ложится снимок живых источников
    (repair_failed_keys): авто-repair больше не ставит задачу для профиля,
    пока источники не изменятся."""
    settings.refresh_if_stale()
    from ..core.speaker import _embedding_backend, profile_needs_reembed
    if _embedding_backend() != "pyannote":
        return
    from ..core.speaker_backfill import profile_repair_source_keys
    with get_session() as s:
        candidates = [v.id for v in s.scalars(select(VoiceProfile)).all()
                      if profile_needs_reembed(v)
                      and profile_repair_source_keys(s, v)]
    ids = candidates[:_REPAIR_BATCH]
    for pid in ids:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with get_session() as s:
            v = s.get(VoiceProfile, pid)
            if v is not None:
                stats = dict(v.match_stats or {})
                stats["repair_attempt_ts"] = now
                v.match_stats = stats
                s.commit()
        try:
            run_reverify_profile(pid)
        except Exception as e:  # noqa: BLE001
            log.warning("repair profile %s failed: %s", pid, e)
        with get_session() as s:
            v = s.get(VoiceProfile, pid)
            if v is not None and profile_needs_reembed(v):
                # пересборка не дала совместимого эталона — фиксируем, на каких
                # источниках уже пытались (повтор — только при новых источниках)
                stats = dict(v.match_stats or {})
                stats["repair_failed_keys"] = profile_repair_source_keys(s, v)
                v.match_stats = stats
                s.commit()
    if ids:
        _enqueue_rematch_pending()
    if len(candidates) > len(ids):
        from ..core.queue import enqueue_job
        try:
            # dedupe БЕЗ dedupe_started: выполняющаяся копия (она в
            # StartedJobRegistry) нашлась бы сама — продолжение не встало
            # бы, и остаток ждал бы debounce VOICE_REPAIR_RETRY_HOURS (6 ч).
            # Голый dedupe ловит только стоящую в очереди копию (кнопка/
            # автозапрос), а они сами смотрят started и не плодят дублей
            enqueue_job("speaker", "mnema.worker.tasks.run_repair_profiles",
                        dedupe=True)
        except Exception as e:  # noqa: BLE001 — остаток подхватит maintenance
            log.warning("repair continuation enqueue failed: %s", e)
    log.info("repair profiles: обработано %s, осталось %s",
             len(ids), max(0, len(candidates) - len(ids)))


def _cluster_source_key(job_id: int, cluster_label: str) -> str:
    return f"job:{job_id}:{cluster_label}"


def profile_absent(s, profile_id: int) -> bool:
    return s.get(VoiceProfile, profile_id) is None


def run_profile_sample_enroll(profile_id: int, sample_path: str) -> None:
    """Embedding новой записи с микрофона (K1): api без ASR-склада только файл,
    живой вектор строит worker и докачивает в сеть эталонов. Идемпотентно по
    пути в ref_sources."""
    settings.refresh_if_stale()
    from ..core.speaker import _embedding_backend, compute_embedding_for_file
    if _embedding_backend() != "pyannote":
        return
    p = Path(sample_path)
    if not p.is_file():
        log.warning("profile_sample_enroll: file not found: %s", sample_path)
        return
    emb = compute_embedding_for_file(p)
    if not emb:
        log.warning("profile_sample_enroll: no embedding produced (%s)", sample_path)
        return
    from ..core.speaker_backfill import append_ref
    with get_session() as s:
        v = s.get(VoiceProfile, profile_id)
        if v is None:
            return
        if not append_ref(v, emb, f"path:{sample_path}"):
            return
        stats = dict(v.match_stats or {})
        stats["enrollments"] = stats.get("enrollments", 0) + 1
        v.match_stats = stats
        s.commit()
    _profile_event(profile_id, "sample_enrolled", sample_path)
    _enqueue_rematch_pending()


def run_profile_reembed(profile_id: int) -> None:
    """ Удаление/обнуление эталона: пересчитать embedding профиля по
    оставшимся источникам. Только в worker (есть pyannote)."""
    settings.refresh_if_stale()
    from ..core.speaker import _embedding_backend
    if _embedding_backend() != "pyannote":
        return
    try:
        from ..core.speaker_backfill import recompute_profile_embedding
        detail = recompute_profile_embedding(profile_id)
    except Exception as e:  # noqa: BLE001 — reembed не ронит удаление эталона
        log.warning("profile_reembed failed (profile %s): %s", profile_id, e)
        return
    _profile_event(profile_id, "profile_reembed", detail)


def run_reverify_profile(profile_id: int) -> None:
    """Ручная перепроверка человека: заново собрать эталон и пере-матчнуть
    все встречи, где он подтверждён. Открывают новые уточнения,
    закрываются совпавшие; трудных вкладов в match_stats не делается."""
    settings.refresh_if_stale()
    from ..core.speaker import _embedding_backend
    if _embedding_backend() != "pyannote":
        return
    try:
        from ..core.speaker_backfill import (profile_review_jobs,
                                             recompute_profile_embedding)
        detail = recompute_profile_embedding(profile_id)
    except Exception as e:  # noqa: BLE001
        log.warning("reverify failed (profile %s): %s", profile_id, e)
        _profile_event(profile_id, "reverify_failed", str(e)[:500])
        return
    jobs = profile_review_jobs(profile_id)
    rematched = 0
    from ..core.speaker_backfill import rematch_job
    for job_id in jobs:
        try:
            rematch_job(job_id)
            rematched += 1
        except Exception as e:  # noqa: BLE001 — один плотный job не ронит перепроверку
            log.warning("reverify rematch failed (job %s): %s", job_id, e)
    _profile_event(profile_id, "reverify_done",
                   f"{detail}; пере-матчено встреч: {rematched}/{len(jobs)}")
    _enqueue_rematch_pending()


def _profile_event(profile_id: int, event: str, detail: str) -> None:
    """Событие в match_stats профиля (последние статусы перепроверок для UI):
    SessionEvent привязан к job, а процесс profile-level."""
    with get_session() as s:
        v = s.get(VoiceProfile, profile_id)
        if v is None:
            return
        stats = dict(v.match_stats or {})
        stats[event] = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "detail": detail}
        v.match_stats = stats
        s.commit()




# Аудит 12.2026: voiceprint-матчинг переехал в core/speaker_match.py
# (core не должен зависеть от worker); алиасы — для вызовов в этом модуле.
from ..core.speaker_match import (apply_turn_edits as _apply_turn_edits,  # noqa: E402,F401
                                  overlap_ratio_min as _overlap_ratio_min,  # noqa: F401
                                  phrase_keep_cos as _phrase_keep_cos,  # noqa: F401
                                  phrase_match_cos as _phrase_match_cos,  # noqa: F401
                                  phrase_resort as _phrase_resort,  # noqa: F401
                                  phrase_verify_min_s as _phrase_verify_min_s,  # noqa: F401
                                  run_speaker as _run_speaker,  # noqa: F401
                                  supersede_empty_reviews as _supersede_empty_reviews)  # noqa: F401


# Аудит 12.2026: логика переехала в core/embedding.py (core не должен
# зависеть от worker); алиасы — для существующих вызовов в этом модуле.
from ..core.embedding import (EMBED_MAX_SEGS, cluster_embedding as _cluster_embedding,  # noqa: E402,F401
                              embed_min_s as _embed_min_s,  # noqa: F401
                              turn_subrange as _turn_subrange)  # noqa: F401


def _write_steno(job_id: int, p: dict) -> Path:
    with get_session() as s:
        segs = s.scalars(select(Segment).where(
            Segment.job_id == job_id, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
        job = s.get(Job, job_id)
    if job is None:  # задача удалена во время обработки: пишет steno некуда
        raise LookupError(f"job {job_id} не существует (удалён?)")
    lines = [f"# Протокол (транскрипт): {job.topic}", ""]
    from ..core.coalesce import coalesce_segments, expand_segments, speaker_display
    for seg in coalesce_segments(expand_segments(list(segs),
                                                 job.diar_turns if job else None)):
        tag = (" [два голоса]" if getattr(seg, "two_voices", False) else "") + \
            (" [треб.уточнения]" if getattr(
                seg, "pending_review",
                bool(seg.needs_review) and not getattr(seg, "two_voices", False))
             else "")
        lines.append(f"{_fmt(seg.t_start)} {speaker_display(seg)}{tag}: {seg.text}")
    # атомарно (.part + rename): kill воркера посреди записи не оставит
    # обрезанный steno.md, который export зеркалит в шару как готовый
    tmp = p["steno"].with_name(p["steno"].name + ".part")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, p["steno"])
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="steno_done",
                           detail=str(p["steno"])))
        s.commit()
    from ..core import export
    export.export_protocol_files(job_id)  # зеркало samba: стенограмма (+ протокол)
    return p["steno"]


from ..core.fmt import fmt_ts as _fmt  # noqa: E402  (общий форматтер, core/fmt.py)


def _archive_day(date_value: dt.datetime | None) -> str:
    """Каталог архива по дню локального пояса: date из БД — наивный
    UTC, вечерняя встреча (23:xx MSK) иначе попадает в предыдущий день.
    """
    if date_value is None:
        return "unknown"
    from ..core.tz import to_local
    return to_local(date_value).strftime("%Y-%m-%d")


def _run_structure(job_id: int) -> None:
    """LLM protocol. При llm=not_configured/misconfigured -> awaiting_llm."""
    from ..core.capabilities import capability_status
    from ..core.pipeline import transition
    if _structure_stopped(job_id, "до структурирования"):
        return
    p = _job_paths(job_id)
    steno = p["steno"] if p["steno"].exists() else _write_steno(job_id, p)
    caps = capability_status()
    if caps["llm"]["state"] != "configured":
        with get_session() as s:
            proto = s.scalars(select(Protocol).where(Protocol.job_id == job_id)).first()
            if proto is None:
                proto = Protocol(job_id=job_id, json_data={"transcript_only": True},
                                 steno_md_path=str(steno))
                s.add(proto)
            else:
                proto.steno_md_path = str(steno)
            s.commit()
        transition(job_id, "awaiting_llm")
        return
    try:
        _build_protocol(job_id)
    except Exception as e:  # noqa: BLE001
        # LLM вернул невалидный JSON / ответ не дошёл: стенограмма уже на
        # диске — не топим job, а досылаем в awaiting_llm (донастраиваемый shut).
        from ..core.llm_client import LLMError
        if _structure_stopped(job_id, "во время LLM"):
            return  # отменённая встреча не должна получить даже transcript-only
        if not isinstance(e, LLMError):
            # не ошибка LLM (диск, шаблоны, сборка протокола): честный
            # processing_error вместо вводящего в заблуждение llm_invalid_json
            transition(job_id, "failed", fail_reason="processing_error",
                       error=str(e)[:1000], event="structure_error")
            raise
        _log_event(job_id, "llm_error", f"LLM не вернул протокол: {str(e)[:300]}")
        with get_session() as s:
            proto = s.scalars(select(Protocol).where(Protocol.job_id == job_id)).first()
            if proto is None:
                proto = Protocol(job_id=job_id, json_data={"transcript_only": True},
                                 steno_md_path=str(steno))
                s.add(proto)
            else:
                proto.steno_md_path = str(steno)
            s.commit()
        transition(job_id, "awaiting_llm")


def _llm_roster(s, segs: list) -> str:
    """Справка 'ФИО — должность' по участникам встречи (для LLM-контекста).

    Только те, кого опознали в сегментах и у кого заполнена должность.
    В протоколе/отчете не отражается."""
    from ..core.models import VoiceProfile
    names = {seg.speaker_name for seg in segs if seg.speaker_name}
    if not names:
        return ""
    rows = s.scalars(select(VoiceProfile).where(
        VoiceProfile.employee_name.in_(names))).all()
    return "; ".join(f"{v.employee_name} — {v.position}"
                     for v in sorted(rows, key=lambda v: v.employee_name)
                     if v.position)


def _prev_protocol_digest(s, job_id: int, topic: str) -> tuple[str, str]:
    """Краткое содержание протокола предыдущей встречи с той же темой.

    Возвращает (digest, дата DD.MM.YYYY); ('', '') если предка нет.
    Digest: дата + решения + задачи + открытые вопросы + темы сводок
    предыдущего протокола — базы LLM для блока changes."""
    from ..core.models import Protocol
    from ..core.tz import to_local
    from sqlalchemy import func
    like = (topic or "").strip()
    if not like:
        return "", ""
    cur = s.get(Job, job_id)
    cur_when = func.coalesce(cur.ended_ts, cur.start_at, cur.created_ts) if cur \
        else None
    q = (select(Protocol)
         .join(Job, Protocol.job_id == Job.id)
         .where(Job.id != job_id, Job.topic == like))
    if cur_when is not None:
        q = q.where(func.coalesce(Job.ended_ts, Job.start_at, Job.created_ts)
                    < cur_when)
    prev = s.execute(q.order_by(
        func.coalesce(Job.ended_ts, Job.start_at, Job.created_ts).desc()
    ).limit(1)).scalar_one_or_none()
    if prev is None or not prev.json_data:
        return "", ""
    d = prev.json_data
    prev_job = s.get(Job, prev.job_id)
    when = (prev_job.ended_ts or prev_job.start_at) if prev_job else None
    prev_date = to_local(when).strftime("%d.%m.%Y") if when else (d.get("date") or "")
    parts: list[str] = []
    for x in (d.get("decisions") or [])[:20]:
        parts.append(f"РЕШЕНО: {x}")
    for ai in (d.get("action_items") or [])[:30]:
        if isinstance(ai, dict):
            owner = ai.get("owner") or "—"
            due = ai.get("due") or "—"
            parts.append(f"ЗАДАЧА: {ai.get('task', '')} ({owner}, {due})")
    for q in (d.get("open_questions") or [])[:20]:
        parts.append(f"ОТКРЫТЫЙ ВОПРОС: {q}")
    digest = "\n".join(parts)
    return digest[:6000], prev_date


def _real_duration(segs: list) -> float:
    """Длительность по фактическим сегментам (конец последней реплики).

    LLM периодически возвращает duration в минутах ('36') вместо секунд —
    фактические данные точные."""
    if not segs:
        return 0.0
    return round(max(float(getattr(s, "t_end", 0) or 0) for s in segs))


def _protocol_out_dir(job) -> Path:
    """Каталог протокола: ARCHIVE_DIR/<день>/<slug>-job<id>.

    job_id обязателен: две встречи с одинаковой темой в один день иначе
    писали бы protocol.md/docx в один файл и затирали друг друга.
    """
    from ..core.paths import archive_dir
    archive_root = archive_dir()
    day = _archive_day(job.ended_ts or job.start_at)
    slug = "".join(c if c.isalnum() else "-" for c in (job.topic or ""))[:40]
    slug = slug or "meeting"
    return archive_root / day / f"{slug}-job{job.id}"


def _build_protocol(job_id: int) -> None:
    from ..core.llm_client import structure_transcript, llm_model
    from ..core.protocol_md import assemble_protocol
    from ..core.pipeline import transition
    from ..core.models import VoiceProfile
    if _structure_stopped(job_id, "до LLM"):
        return
    p = _job_paths(job_id)
    with get_session() as s:
        segs = s.scalars(select(Segment).where(
            Segment.job_id == job_id, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
        job = s.get(Job, job_id)
        roster = _llm_roster(s, segs)
        prev_digest, prev_date = _prev_protocol_digest(s, job_id, job.topic)
    transcript = _transcript_lines(segs, job.diar_turns if job else None)
    from ..core.tz import to_local
    meeting_when = job.ended_ts or job.start_at if job else None
    meeting_date = (to_local(meeting_when).strftime("%d.%m.%Y")
                    if meeting_when else "")
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="llm_start",
                           detail=f"сегментов: {len(segs)}"))
        s.commit()
    data = structure_transcript(transcript, topic=job.topic, roster=roster,
                                meeting_date=meeting_date,
                                prev_digest=prev_digest)
    if prev_digest and prev_date:
        ch = data.setdefault("changes", {"relative_to": "", "continuing": [],
                                         "progress": [], "new": [],
                                         "unconfirmed": []})
        if not (ch.get("relative_to") or "").strip():
            ch["relative_to"] = prev_date
    real_dur = _real_duration(list(segs))
    if real_dur:
        data["duration"] = real_dur
    # Отмена могла прийти, пока worker ждал LLM: проверяем статус повторно
    # непосредственно перед записью — иначе протокол отменённой встречи лёг
    # бы на диск, а статус вернулся бы в done/awaiting_*.
    if _structure_stopped(job_id, "во время LLM"):
        return
    out = _protocol_out_dir(job)
    md, docx = assemble_protocol(job, data, segs, out)
    with get_session() as s:
        proto = s.scalars(select(Protocol).where(Protocol.job_id == job_id)).first()
        if proto is None:
            proto = Protocol(job_id=job_id)
            s.add(proto)
        proto.json_data = data
        proto.md_path = md
        proto.docx_path = docx
        proto.steno_md_path = str(p["steno"])
        proto.llm_model = llm_model()
        s.add(SessionEvent(job_id=job_id, event="llm_done",
                           detail=f"модель: {llm_model()}"))
        s.commit()
    from ..core import export
    export.export_protocol_files(job_id)  # зеркало: внутри try/except
    # уточнения (4.6) или done
    _route_after_structure(job_id)


def _route_after_structure(job_id: int) -> None:
    from ..core.pipeline import transition
    if not _route_awaiting_review_if_unresolved(job_id):
        transition(job_id, "done")


def _transcript_lines(segs: list, turns: list | None = None) -> str:
    from ..core.coalesce import transcript_lines
    return transcript_lines(segs, turns)
