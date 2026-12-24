"""Выгрузка записей и протоколов в самба-зеркало (SMB/CIFS, bind-mount /export).

Самба — дополнительное зеркало: копия в /data остаётся, отказ сети не ломает
конвейер (ошибка -> SessionEvent export_error, job не падает). Транспорт —
обычная файловая запись в CIFS-маунт; SMB-библиотек нет.

Структура: <EXPORT_DIR>/дд.мм.гг/<Топик>.mp3
(+ <Топик> - стенограмма.md, <Топик> - протокол.md/.docx).
Выгрузка включена только если EXPORT_DIR задан и каталог доступен на запись.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import shutil
import uuid
from pathlib import Path

from sqlalchemy import select

from . import settings
from .db import get_session
from .models import Job, Protocol, SessionEvent
from .tz import to_local

log = logging.getLogger("mnema.export")

MAX_STEM_BYTES = 120          # запас до лимита 255 байт UTF-8 на имя файла
DAY_FMT = "%d.%m.%y"
EXPORT_RETRY_STATUSES = ("processing", "awaiting_llm", "awaiting_review", "done")
MAX_ATTEMPTS = 6
RETRY_BATCH = 5
_PROTOCOL_SUFFIXES = {".md": " - протокол.md", ".docx": " - протокол.docx"}
_STENO_SUFFIX = " - стенограмма.md"
# Маркер настоящей цели выгрузки: создаётся только при успешной записи в
# смонтированную шару. Если EXPORT_DIR задан, а каталог перестал быть
# CIFS-маунтом (точка монтирования — обычный локальный каталог), маркера в нём
# нет — retention по нему понимает, что выгрузка не подтверждена (fail-closed).
EXPORT_MARKER = ".mnema-export"


def export_dir() -> Path | None:
    raw = (settings.get("EXPORT_DIR", "") or "").strip()
    return Path(raw) if raw else None


def trim_silence_enabled() -> bool:
    """kill-switch EXPORT_TRIM_SILENCE (по умолчанию включён): обрезка ведущей
    и хвостовой тишины в копии шарами (оригиналы в /data не трогаются)."""
    return settings.get_bool("EXPORT_TRIM_SILENCE", True)


def split_audio_enabled() -> bool:
    """kill-switch EXPORT_SPLIT_AUDIO (по умолчанию включён): выгружать звук
    каждой части разделённой встречи отдельным файлом. Выключено — в шару
    попадает один файл исходной записи, аудио дочерних встреч не выгружается."""
    return settings.get_bool("EXPORT_SPLIT_AUDIO", True)


def _env_float(name: str, default: float) -> float:
    try:
        return float(settings.get(name, "") or default)
    except ValueError:
        return default


def _trim_key() -> str:
    """Ключ идемпотентности выгрузки: смена параметров trim должна
    перевыгрузить копию, а не оставить старую обрезку."""
    if not trim_silence_enabled():
        return "off"
    return (f"pad={_env_float('EXPORT_TRIM_PAD_S', 0.5):g};"
            f"noise={_env_float('EXPORT_TRIM_NOISE_DB', -30.0):g};"
            f"min={_env_float('EXPORT_TRIM_MIN_S', 0.5):g}")


def export_configured() -> bool:
    """EXPORT_DIR задан, каталог существует и доступен на запись.

    Решает «запускать ли выгрузку». Не путать с export_target_safe(): здесь
    недостаточно маркера — при первом запуске его ещё нет, а выгрузку надо
    выполнить, чтобы маркер появиться смог."""
    d = export_dir()
    if d is None:
        return False
    return d.is_dir() and os.access(str(d), os.W_OK | os.X_OK)


def export_marker_path() -> Path | None:
    d = export_dir()
    return d / EXPORT_MARKER if d is not None else None


def export_target_safe() -> bool:
    """Безопасна ли цель выгрузки для удаления исходников (fail-closed).

    EXPORT_DIR не задан -> выгрузка выключена, удалять можно (True).
    Задан, но каталога нет / он не writable -> False (цель недоступна; раньше
    это молча трактовалось как «выгрузка выключена» и retention удалял job'ы).
    Задан и writable, но нет маркера EXPORT_MARKER -> False: либо выгрузки ещё
    не было, либо CIFS-маунт отвалился, а точка монтирования осталась локальным
    каталогом (туда нельзя молча писать «выгрузку»).

    Маркер кладётся только на настоящую шару при успешной записи
    (_ensure_export_marker после копирования / scripts/smb-mount.sh)."""
    d = export_dir()
    if d is None:
        return True
    if not (d.is_dir() and os.access(str(d), os.W_OK | os.X_OK)):
        return False
    return (d / EXPORT_MARKER).is_file()


def _ensure_export_marker() -> None:
    """Создать маркер цели после успешной записи (идемпотентно, best-effort)."""
    marker = export_marker_path()
    if marker is None:
        return
    try:
        marker.touch(exist_ok=True)
    except OSError as e:
        # Выгрузка уже состоялась; отсутствие маркера лишь отложит retention.
        log.warning("export marker write failed (%s): %s", marker, e)


def _sanitize_char(c: str) -> str:
    if c in '<>:"/\\|?*' or ord(c) < 32 or ord(c) == 127:
        return "-"
    return c


def sanitize_topic(topic: str | None, job_id: int) -> str:
    """Имя файла из топика: запрещённые символы -> '-', схлопнуть пробелы,
    обрезка до MAX_STEM_BYTES по БАЙТАМ UTF-8 (не символам). Пусто -> job{N}."""
    text = "".join(_sanitize_char(c) for c in (topic or ""))
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    while len(text.encode("utf-8")) > MAX_STEM_BYTES:
        text = text[:-1]
    text = text.strip().strip(".")
    if not text or set(text) <= set("- "):
        return f"job{job_id}"
    return text


def export_day_dir(dt_value: dt.datetime | None) -> Path:
    """Папка дня по локальному поясу (дд.мм.гг)."""
    d = export_dir()
    assert d is not None
    local = to_local(dt_value or dt.datetime.now(dt.timezone.utc))
    return d / local.strftime(DAY_FMT)


def _exported_paths(job: Job) -> set[str]:
    ej = job.export_json or {}
    return {str(v) for v in ej.values() if isinstance(v, str)}


def _occupied_audio_stems(day_dir: Path, own_paths: set[str],
                          own_stem: str = "") -> set[str]:
    """Базы имён файлов в папке дня, НЕ принадлежащие этому job'у.

    Протокольные файлы (' - протокол.*') не учитываются: они всегда идут за
    своим аудио-stem, иначе собственный протокол считался бы занявшим stem.
    Claim-плейсхолдеры '.claim-<stem>.<uuid>' (атомарная резервация stem'а,
    _claim_stem) учитываются, КРОМЕ плейсхолдеров собственного stem job'а
    (own_stem): иначе повторная выгрузка считала бы свой же claim занятым
    чужим stem'ом. Остальные dotfiles (.part-*, .trim-*) — служебные, не
    учитываются."""
    stems: set[str] = set()
    if not day_dir.is_dir():
        return stems
    for f in day_dir.iterdir():
        if not f.is_file():
            continue
        name = f.name
        if name.startswith("."):
            if name.startswith(".claim-"):
                head = name[len(".claim-"):].rsplit(".", 1)[0]
                if head and head != own_stem and str(f) not in own_paths:
                    stems.add(head)
            continue
        if (" - протокол" in name or " - стенограмма" in name):
            continue
        if str(f) in own_paths:
            continue
        stem = name
        for suf in (".mp3", ".wav"):
            if stem.endswith(suf):
                stem = stem[: -len(suf)]
                break
        stems.add(stem)
    return stems


def unique_stem(job: Job, day_dir: Path, base_stem: str) -> str:
    """Свободная база имени: коллизия с другим job'ом -> ' (2)', ' (3)'…
    Свой job (path уже в export_json) — тот же stem (перезапись)."""
    ej = job.export_json or {}
    own = _exported_paths(job)
    own_stem = str(ej.get("stem") or "")
    taken = _occupied_audio_stems(day_dir, own, own_stem)
    if base_stem not in taken:
        return base_stem
    n = 2
    while f"{base_stem} ({n})" in taken:
        n += 1
    return f"{base_stem} ({n})"


def _fail(job_id: int, exc: Exception) -> None:
    """Единственная точка записи ошибки: событие + инкремент attempts."""
    try:
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is None:
                return
            ej = dict(job.export_json or {})
            ej["attempts"] = int(ej.get("attempts") or 0) + 1
            job.export_json = ej
            s.add(SessionEvent(job_id=job_id, event="export_error",
                               detail=str(exc)[:500]))
            s.commit()
    except Exception as e:
        # noqa: BLE001 — ошибка выгрузки не должна ломать maintenance, но
        # тихо глотать её тоже нельзя: экспорт молча перестанет обновляться
        # (аудит 12.2026: раньше здесь была копипаст «marker write failed»
        # при ЛЮБОЙ ошибке — вводила в заблуждение при разборе инцидентов)
        log.warning("export failure record failed (job %s): %s", job_id, e)


def _event(job_id: int, event: str, detail: str) -> None:
    from .events import log_event
    log_event(job_id, event, detail)


def _update_export_json(job_id: int, **fields: str) -> None:
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return
        ej = dict(job.export_json or {})
        ej.update(fields)
        job.export_json = ej
        s.commit()


def _day_dt(job: Job) -> dt.datetime | None:
    return job.ended_ts or job.start_at


def _ensure_day_and_stem(job: Job, day_dir: Path) -> str:
    """Создать папку дня и выбрать/зафиксировать stem (первый успех — в
    export_json, повтор — тот же stem)."""
    ej = job.export_json or {}
    stem = str(ej.get("stem") or "")
    if stem and ej.get("dir") == str(day_dir):
        return stem
    day_dir.mkdir(parents=True, exist_ok=True)
    stem = unique_stem(job, day_dir, sanitize_topic(job.topic, job.id))
    _update_export_json(job.id, stem=stem, dir=str(day_dir))
    return stem


def _atomic_copy(src: Path, dst: Path, job_id: int) -> None:
    """Копия через temp + os.replace: читатели никогда не видят полфайла.
    Повтор unique_stem перед replace — mitigation редкой гонки на «(2)»."""
    tmp = dst.parent / f".{dst.name}.part-{job_id}-{uuid.uuid4().hex}"
    try:
        shutil.copyfile(str(src), str(tmp))
        os.replace(str(tmp), str(dst))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _claim_stem(job: Job, day_dir: Path, base_stem: str,
                suffix: str) -> tuple[str, Path, Path | None]:
    """Атомарная резервация stem перед долгой подготовкой payload.

    Гонка (аудит 12.2026): две одновременные выгрузки одного топика/дня
    выбирали один stem (проверка dst.exists() до долгого _trimmed_payload(),
    затем os.replace Затирает уже готовый чужой файл; retention потом
    удалял исходники обеих встреч). Коллизию решают атомарно на ФС:
    O_CREAT|O_EXCL-плейсхолдер «.claim-<stem>.<uuid>» в папке дня;
    проигравший гонки видит занятый stem и перерегистрирует его через
    unique_stem (« (2)», « (3)»…). Плейсхолдер — dotfile (не учитывается
    _occupied_audio_stems) и живёт только окно подготовки payload:
    _atomic_copy пишет через свой temp + replace, поэтому placeholder
    удаляется сразу после успешного copy и при любом сбое до copy.

    Возвращает (stem, dst, placeholder); placeholder=None — stem уже
    зафиксирован за этим job'ом (идемпотентный повтор, ничего не резервируем).
    Placeholder удаляется вызывающей стороной при ЛЮБОМ сбое до _atomic_copy.
    """
    day_dir.mkdir(parents=True, exist_ok=True)
    own_stem = str((job.export_json or {}).get("stem") or "")
    # job перечитывается на каждой итерации: конкурент мог уже зафиксировать
    # свой stem/dir в БД, и «свой» повтор должен сверяться со СВЕЖИМ состоянием
    stem = base_stem
    for _attempt in range(10):
        fresh = _reload(job.id)
        if fresh is None:
            raise RuntimeError(f"job {job.id} исчез во время резервации stem'а")
        ej = fresh.export_json or {}
        own = _exported_paths(fresh)
        own_stem = str(ej.get("stem") or "")
        # свой зафиксированный stem (идемпотентный повтор): перезапись своего
        # пути, ничего не резервируем
        if stem == own_stem and str(day_dir) == str(ej.get("dir") or ""):
            return stem, day_dir / f"{stem}{suffix}", None
        candidate = day_dir / f"{stem}{suffix}"
        # ВАЖНО: candidate НЕ добавляем в own_paths — иначе только что
        # записанный чужой файл «Sinhr.mp3» считался бы своим и stem не
        # считался бы занятым (проверка own_paths идёт по полному пути).
        taken = _occupied_audio_stems(day_dir, own, own_stem)
        if stem in taken:
            # чужой живой файл или claim-плейсхолдер заняли stem —
            # суффикс «(2)», « (3)»…
            stem = unique_stem(fresh, day_dir, stem)
            continue
        # атомарная резервация stem'а: конкурент с тем же stem увидит наш
        # плейсхолдер в _occupied_audio_stems и уйдёт на следующий stem —
        # уникальность обеспечивается ФС (O_CREAT|O_EXCL), а не памятью
        ph = day_dir / f".claim-{stem}.{uuid.uuid4().hex}"
        try:
            fd = os.open(str(ph), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue  # гонка за claim-имя (uuid) — практически невозможна
        os.close(fd)
        # stem фиксируем за job'ом (идемпотентный повтор и протоколы
        # продолжают его использовать). Перечитываем job перед записью:
        # конкурент мог уже зафиксировать СВОЙ stem/dir в БД — не затираем
        # его состояние вслепую
        _update_export_json(job.id, stem=stem, dir=str(day_dir))
        return stem, candidate, ph
    raise RuntimeError(f"не удалось зарезервировать stem {base_stem!r} "
                       f"в {day_dir}")


def _remove_stem_claims(day_dir: Path, stem: str) -> None:
    """Удалить ВСЕ claim-плейсхолдеры '.claim-<stem>.*' этого stem'а.

    Вызывается после успешной записи файла. Помимо плейсхолдера текущей
    попытки убирает левовер краха между _claim_stem и _atomic_copy:
    идемпотентный повтор (claim=None) раньше оставлял его навсегда, а после
    удаления job ретеншеном он продолжал занимать stem для будущих встреч.

    Безопасно: живой конкурент не может держать claim этого stem'а, пока
    наш job им владеет (наш плейсхолдер/файл считаются занятыми для чужих
    _claim_stem), а параллельная попытка того же job'а пишет в тот же dst
    и чистит за собой сама."""
    if not day_dir.is_dir():
        return
    prefix = f".claim-{stem}."
    for f in day_dir.iterdir():
        if f.name.startswith(prefix) and f.is_file():
            try:
                f.unlink()
            except OSError:
                pass


def _is_split_parent(job: Job) -> bool:
    """Исходная запись уже разделена: её meeting.* намеренно усечён."""
    return bool(job.parent_job_id is None
                and isinstance(job.split_json, dict)
                and job.split_json.get("boundaries"))


def _audio_mode(job: Job) -> str:
    """Что выгружать для этого job'а.

    default — обычная встреча;
    split   — часть разделённой встречи (отдельный файл);
    full    — родитель при EXPORT_SPLIT_AUDIO=0: один файл исходной записи;
    none    — дочерняя встреча при EXPORT_SPLIT_AUDIO=0 (аудио не выгружаем).
    """
    if _is_split_parent(job):
        return "split" if split_audio_enabled() else "full"
    if job.parent_job_id is not None:
        return "split" if split_audio_enabled() else "none"
    return "default"


def _find_source_audio(job_id: int, mode: str = "default") -> Path | None:
    """Источник для выгрузки: у split-родителя при выключенной выгрузке
    частей — полная копия meeting-full.*, иначе обычный meeting.mp3/wav."""
    from .paths import job_paths
    p = job_paths(job_id)
    keys = ("full_mp3", "full_wav") if mode == "full" else ("mp3", "wav")
    for key in keys:
        path = p[key]
        if path.exists() and path.stat().st_size > 0:
            return path
    if mode == "full":
        # Старый split без полной копии: лучше усечённый файл, чем ничего.
        for key in ("mp3", "wav"):
            path = p[key]
            if path.exists() and path.stat().st_size > 0:
                return path
    return None


def _trimmed_payload(src: Path, job_id: int) -> Path | None:
    """Локальная (в каталоге job'а) копия src с обрезанной ведущей/хвостовой
    тишиной; None — резать нечего либо ffmpeg не смог (тогда выгружаем
    оригинал как есть). Писать ffmpeg сразу на шару нельзя: читатели увидят
    полфайла, а _atomic_copy гарантирует целый только при copy-in."""
    if not trim_silence_enabled():
        return None
    from .audio import trim_silence
    tmp = src.parent / f".trim.{job_id}.{uuid.uuid4().hex}{src.suffix.lower()}"
    try:
        ok = trim_silence(src, tmp,
                          pad_s=max(0.0, _env_float("EXPORT_TRIM_PAD_S", 0.5)),
                          noise_db=_env_float("EXPORT_TRIM_NOISE_DB", -30.0),
                          min_dur_s=max(0.05, _env_float("EXPORT_TRIM_MIN_S", 0.5)))
    except Exception:  # noqa: BLE001 — обрезка не должна ломать выгрузку
        ok = False
    if not ok:
        tmp.unlink(missing_ok=True)
        return None
    return tmp


def export_recording(job_id: int) -> bool:
    """Копия meeting.mp3 (fallback meeting.wav) в <шара>/дд.мм.гг/<stem>.<ext>.

    Копия — с обрезкой тишины по краям (оригинал в /data не трогаем); при
    недоступности ffmpeg/отсутствии тишины — обычный copy. Идемпотентность ПО
    РАЗМЕРУ ИСТОЧНИКА (export_json.src_size), не копии: обрезанная копия
    заведомо меньше источника, а split-перезапись усечённым меняет источник.

    Никак не бросает наружу: True/False; при ошибке — событие export_error
    и инкремент export_json.attempts."""
    try:
        if not export_configured():
            d = export_dir()
            if d is not None:
                # EXPORT_DIR задан, но маунт недоступен/не writable: это
                # ошибка, а не «выгрузка выключена». Иначе размонтирование
                # шары навсегда оставалось бы незамеченным.
                _fail(job_id, RuntimeError(
                    f"EXPORT_DIR {d} недоступен или не writable"))
            return False
        with get_session() as s:
            job = s.get(Job, job_id)
        if job is None:
            return False
        mode = _audio_mode(job)
        if mode == "none":
            return False
        src = _find_source_audio(job_id, mode)
        if src is None:
            return False
        ej = job.export_json or {}
        old = str(ej.get("audio") or "")
        src_size = src.stat().st_size
        trim = _trim_key()
        try:
            done_size = int(ej.get("src_size") or 0)
        except (TypeError, ValueError):
            done_size = -1
        # audio_mode пуст у старых выгрузок — считаем совместимым с любым
        # режимом: размер источника и trim_key уже сверены.
        done_mode = str(ej.get("audio_mode") or "")
        if (old and Path(old).is_file() and done_size == src_size
                and str(ej.get("trim_key") or "") == trim
                and (not done_mode or done_mode == mode)):
            # уже выгружено, идемпотентно (источник/trim не менялись); заодно
            # чистим маркеры, если протоколы тоже уже на шаре. Маркер цели
            # восстанавливаем: файл на шаре найден, значит запись работала
            # (например, деплой с этой проверкой состоялся после первой
            # выгрузки — иначе retention заблокировался бы навсегда).
            _ensure_export_marker()
            _clear_attempts_if_complete(job_id)
            return True
        day_dir = export_day_dir(_day_dt(job))
        stem, dst, claim = _claim_stem(job, day_dir,
                                       sanitize_topic(job.topic, job.id),
                                       src.suffix.lower())
        payload = _trimmed_payload(src, job_id)
        try:
            _atomic_copy(payload or src, dst, job_id)
            # replace() уже занял место плейсхолдера; заодно чистим левоверы
            # краха прошлой попытки этого stem'а (идемпотентный повтор
            # возвращает claim=None — раньше они оставались навсегда)
            _remove_stem_claims(day_dir, stem)
        except BaseException:
            if claim is not None:
                try:
                    claim.unlink()
                except OSError:
                    pass
            raise
        finally:
            if payload is not None:
                try:
                    payload.unlink()
                except OSError:
                    pass
        _update_export_json(job_id, audio=str(dst), src_size=str(src_size),
                            trim_key=trim, audio_mode=mode)
        _ensure_export_marker()
        _event(job_id, "audio_exported",
               f"{dst} (тишина по краям обрезана)" if payload else str(dst))
        _clear_attempts_if_complete(job_id)
        return True
    except Exception as e:  # noqa: BLE001 — зеркало не должно ронять конвейер
        _fail(job_id, e)
        return False


def _steno_source(job_id: int, proto: Protocol | None) -> Path | None:
    """Файл стенограммы job'а: путь из protocol.steno_md_path либо
    стандартный data/jobs/<id>/steno.md (стенограмма пишется до протокола
    и без Protocol-строки в awaiting_review/awaiting_llm)."""
    candidates: list[Path] = []
    if proto is not None and proto.steno_md_path:
        candidates.append(Path(proto.steno_md_path))
    from .paths import job_paths
    candidates.append(job_paths(job_id, ensure=False)["steno"])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _document_sources(proto: Protocol | None, steno: Path | None
                      ) -> dict[str, tuple[str, Path]]:
    """key export_json -> (суффикс имени, исходник) для стенограммы и
    протокола (md/docx), которые реально существуют на диске."""
    sources: dict[str, tuple[str, Path]] = {}
    if proto is not None:
        for ext, key, src in ((".md", "protocol_md", proto.md_path),
                              (".docx", "protocol_docx", proto.docx_path)):
            if src and Path(src).is_file():
                sources[key] = (_PROTOCOL_SUFFIXES[ext], Path(src))
    if steno is not None:
        sources["steno_md"] = (_STENO_SUFFIX, steno)
    return sources


def export_protocol_files(job_id: int) -> bool:
    """Копии стенограммы и протокола в ту же папку: '<stem> - стенограмма.md',
    '<stem> - протокол.md/.docx' (stem из export_json, он же — у аудио).
    Повтор/refresh — перезапись того же пути. Протокола может ещё не быть
    (awaiting_review/awaiting_llm) — тогда выгружается только стенограмма.
    Никак не бросает наружу."""
    try:
        if not export_configured():
            return False
        with get_session() as s:
            job = s.get(Job, job_id)
            proto = s.scalars(select(Protocol).where(
                Protocol.job_id == job_id)).first()
        if job is None:
            return False
        steno = _steno_source(job_id, proto)
        sources = _document_sources(proto, steno)
        if not sources:
            return False
        # документы всегда идут в папку дня аудио; если аудио ещё не выгружено —
        # заводим stem/dir сами по той же дате
        ej = job.export_json or {}
        audio = str(ej.get("audio") or "")
        day_dir = Path(audio).parent if audio else export_day_dir(_day_dt(job))
        stem = _ensure_day_and_stem(job, day_dir)
        exported: list[str] = []
        for key, (suffix, src_path) in sources.items():
            dst = day_dir / f"{stem}{suffix}"
            if not dst.exists():
                # редкая гонка: stem могли занять позже — перепроверка
                fresh = unique_stem(_reload(job_id), day_dir, stem)
                if fresh != stem:
                    stem = fresh
                    _update_export_json(job_id, stem=stem)
                    dst = day_dir / f"{stem}{suffix}"
            job_row = _reload(job_id)
            _stem, dst, claim = _claim_stem(job_row, day_dir, stem, suffix)
            try:
                _atomic_copy(src_path, dst, job_id)
                _remove_stem_claims(day_dir, stem)
            except BaseException:
                if claim is not None:
                    try:
                        claim.unlink()
                    except OSError:
                        pass
                raise
            _update_export_json(job_id, **{key: str(dst)})
            exported.append(str(dst))
        if exported:
            _ensure_export_marker()
            _event(job_id, "export_ok", ", ".join(exported))
        _clear_attempts_if_complete(job_id)
        return True
    except Exception as e:  # noqa: BLE001
        _fail(job_id, e)
        return False


def _reload(job_id: int) -> Job:
    """Проверка существования сделана раньше; при гонке с delete_job может
    вернуть None — вызов ниже под unique_stem() отбрасывает его так же, как
    отсутствующий job (аудит 12.2026: аннотация не обещает not-None)."""
    with get_session() as s:
        return s.get(Job, job_id)


def _needs_audio(job: Job) -> bool:
    """Нужна ли (пере)выгрузка аудио.

    Одного наличия export_json.audio мало: после split источник родителя
    усечён, а смена EXPORT_SPLIT_AUDIO/EXPORT_TRIM_* меняет ожидаемый файл.
    Сверяем размер источника, trim-ключ и режим, иначе неудачная выгрузка
    после разделения навсегда оставалась бы «уже выгруженной» (в шаре —
    один полный файл вместо частей)."""
    mode = _audio_mode(job)
    if mode == "none":
        return False
    src = _find_source_audio(job.id, mode)
    if src is None:
        return False
    ej = job.export_json or {}
    if not ej.get("audio"):
        return True
    # Старый маркер без метаданных: не перевыгружаем вслепую.
    if (ej.get("src_size") is None and ej.get("trim_key") is None
            and ej.get("audio_mode") is None):
        return False
    try:
        done_size = int(ej.get("src_size") or 0)
    except (TypeError, ValueError):
        return True
    if done_size != src.stat().st_size:
        return True
    if str(ej.get("trim_key") or "") != _trim_key():
        return True
    done_mode = str(ej.get("audio_mode") or "")
    return bool(done_mode) and done_mode != mode


def _needs_protocols(job: Job, proto: Protocol | None) -> bool:
    """Нужна ли (пере)выгрузка документов: протокол md/docx и стенограмма."""
    ej = job.export_json or {}
    if proto is not None:
        for key, src in (("protocol_md", proto.md_path),
                         ("protocol_docx", proto.docx_path)):
            if src and Path(src).is_file() and not ej.get(key):
                return True
    if _steno_source(job.id, proto) is not None and not ej.get("steno_md"):
        return True
    return False


def _export_incomplete(job: Job, proto: Protocol | None) -> bool:
    """Есть ли что выгружать (аудио или протоколы) для этого job'а."""
    return _needs_audio(job) or _needs_protocols(job, proto)


def export_complete_for_retention(job: Job, proto: Protocol | None) -> bool:
    """Подтверждена ли выгрузка ВСЕХ требуемых артефактов job'а.

    Retention вызывает это перед удалением исходников (fail-closed):
    - аудио: нужно, если есть источник (кроме режима none — дочерние встречи
      при EXPORT_SPLIT_AUDIO=0), и файл по export_json.audio должен лежать на
      цели; если источника уже нет и копии нет — сохранять нечего;
    - протокол: для существующих md/docx-файлов нужны реальные ключи
      export_json protocol_md/protocol_docx и существующие файлы на шаре;
    - стенограмма: для существующего steno.md (у выгружаемых статусов
      EXPORT_RETRY_STATUSES) нужен ключ export_json steno_md и существующий
      файл на шаре (выгружается отдельным '<stem> - стенограмма.md').

    Любая неподтверждённая часть -> False."""
    ej = job.export_json or {}
    mode = _audio_mode(job)
    if mode != "none" and _find_source_audio(job.id, mode) is not None:
        # Источник ещё в /data: без подтверждённой копии на шаре удалять нельзя.
        audio = str(ej.get("audio") or "")
        if not audio or not Path(audio).is_file():
            return False
    if proto is not None:
        for key, src in (("protocol_md", proto.md_path),
                         ("protocol_docx", proto.docx_path)):
            if not (src and Path(src).is_file()):
                continue
            exported = str(ej.get(key) or "")
            if not exported or not Path(exported).is_file():
                return False
    # Стенограмма обязательна для выгружаемых статусов (done и обработка
    # в ходу): у failed/cancelled протокола/стенограммы может не быть, и
    # требование вечного ретрая заблокировало бы retention навсегда.
    if job.status in EXPORT_RETRY_STATUSES:
        steno = _steno_source(job.id, proto)
        if steno is not None:
            exported = str(ej.get("steno_md") or "")
            if not exported or not Path(exported).is_file():
                return False
    return True


def _clear_attempts_if_complete(job_id: int) -> bool:
    """Сбросить attempts/forgotten, только если выгружать больше нечего.

    Частичный успех (аудио уже на шаре, протокол ещё не готов) НЕ обнуляет
    счётчик: иначе MAX_ATTEMPTS не наступит и maintenance будет вечно долбить
    шару. Возврат True — маркеры сброшены (job полностью выгружен)."""
    try:
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is None:
                return False
            proto = s.scalars(select(Protocol).where(
                Protocol.job_id == job_id)).first()
            if _export_incomplete(job, proto):
                return False
            ej = dict(job.export_json or {})
            changed = False
            if int(ej.get("attempts") or 0) != 0:
                ej["attempts"] = 0
                changed = True
            if ej.pop("forgotten", None) is not None:
                changed = True
            if changed:
                job.export_json = ej
                s.commit()
            return True
    except Exception as e:  # noqa: BLE001 — сброс маркера не должен ронять выгрузку
        log.warning("export marker reset failed (job %s): %s", job_id, e)
        return False


def _retry_window_days() -> float:
    try:
        return float(settings.get("EXPORT_RETRY_DAYS", "60") or 60)
    except ValueError:
        return 60.0


def _retry_window_cutoff() -> dt.datetime:
    """Окно ретраев по created_ts: не смешивать тысячи архивных `done` job
    каждые 5 минут (DB-scan + CIFS stat в каждом `_needs_audio`). Задачники
    со сбоем SMB вышибают MAX_ATTEMPTS быстро; старше окна считаем
    заброшенными (повернуть выгрузку можно ручным export). OVERRIDE:
    EXPORT_RETRY_DAYS (0 = без окна)."""
    days = _retry_window_days()
    if days <= 0:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)


def _mark_newly_forgotten(cutoff: dt.datetime, limit: int) -> int:
    """Пометить job'ы, только что вышедшие за окно ретраев.

    Выборка ограничена limit и идёт по id desc (PK-индекс, без сортировки
    архива): id монотонен по created_ts, поэтому под cutoff это самые свежие
    job'ы — именно они только что пересекли границу. Уже помеченные не трогаем
    повторно. Метка + SessionEvent export_forgotten; ручная успешная выгрузка
    снимает метку."""
    if cutoff == dt.datetime.min.replace(tzinfo=dt.timezone.utc):
        return 0  # окно выключено (EXPORT_RETRY_DAYS=0) — забытых нет
    if limit <= 0:
        return 0
    marked = 0
    try:
        with get_session() as s:
            rows = s.scalars(select(Job).where(
                Job.status.in_(EXPORT_RETRY_STATUSES),
                Job.created_ts < cutoff,
            ).order_by(Job.id.desc()).limit(limit)).all()
            for job in rows:
                ej = dict(job.export_json or {})
                if ej.get("forgotten"):
                    continue
                if not _export_incomplete(job, job.protocol):
                    continue
                ej["forgotten"] = True
                job.export_json = ej
                s.add(SessionEvent(
                    job_id=job.id, event="export_forgotten",
                    detail=(f"created_ts вне окна ретраев "
                            f"({_retry_window_days():g} дн.) — выгрузка "
                            "больше не повторяется автоматически")))
                marked += 1
            if marked:
                s.commit()
    except Exception as e:  # noqa: BLE001 — маркировка не должна ронять maintenance
        log.warning("export forgotten marking failed: %s", e)
        return 0
    return marked


def retry_pending_exports(limit: int = RETRY_BATCH) -> int:
    """Maintenance-ретраи: недовыгруженные job (attempts < MAX_ATTEMPTS).

    При достижении лимита попыток — уведомление job_export_failed (один раз,
    по dedup_key). Job'ы, только что вышедшие за окно EXPORT_RETRY_DAYS,
    помечаются forgotten (событие export_forgotten). Возвращает число
    успешных выгрузок за проход."""
    if not export_configured():
        return 0
    cutoff = _retry_window_cutoff()
    _mark_newly_forgotten(cutoff, limit)
    candidates: list[tuple[int, bool, bool]] = []
    exhausted: list[Job] = []
    with get_session() as s:
        for job in s.scalars(select(Job).where(
                Job.status.in_(EXPORT_RETRY_STATUSES),
                Job.created_ts >= cutoff)).all():
            ej = job.export_json or {}
            if int(ej.get("attempts") or 0) >= MAX_ATTEMPTS:
                exhausted.append(job)
                continue
            na = _needs_audio(job)
            np_ = _needs_protocols(job, job.protocol)
            if na or np_:
                candidates.append((job.id, na, np_))
        candidates = candidates[:limit]
    for job in exhausted:
        _notify_export_failed(job)
    done = 0
    for job_id, na, np_ in candidates:
        ok = True
        if na:
            ok = export_recording(job_id) and ok
        if np_:
            ok = export_protocol_files(job_id) and ok
        if ok:
            done += 1
    return done


def _notify_export_failed(job: Job) -> None:
    dedup = f"export_failed:{job.id}"
    try:
        from .notify import NotifyService
        # Одно письмо на job навсегда, а не на каждый maintenance-тик:
        # enqueue() дедупит только pending/digest, а sent-написание после
        # первой отправки уже не блокирует новое (было: спам каждые 5 мин).
        from .db import get_session
        from .models import Notification
        with get_session() as s:
            if s.scalars(select(Notification).where(
                    Notification.dedup_key == dedup)).first():
                return
        NotifyService().enqueue(
            kind="job_export_failed",
            dedup_key=dedup,
            subject=f"[Mnema] Не выгружено в сетевую папку: {job.topic or job.id}",
            body=(f"Встреча: {job.topic or '(без темы)'}\n"
                  f"Задача: {job.id}\n"
                  f"Попыток выгрузки: {MAX_ATTEMPTS} — дальнейшие повторы остановлены.\n"
                  f"Проверьте доступность самба-шары (/export) и параметры CIFS-маунта."),
            data={"job_id": job.id, "topic": job.topic,
                  "message": (f"Файлы задачи не выгружены в сетевую папку. "
                              f"Попыток: {MAX_ATTEMPTS} — дальнейшие повторы "
                              "остановлены. Проверьте доступность самба-шары "
                              "(/export) и параметры CIFS-маунта.")})
    except Exception:  # noqa: BLE001 — уведомление не должно ронять maintenance
        pass
