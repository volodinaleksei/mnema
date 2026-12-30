"""Голосовая идентификация (4.6): эмбеддинги, матчинг с порогами, ответы оператора.

Тяжёлая часть (pyannote embedding) — lazy import: если модель не
установлена/используется CPU-only stub, система не упадает (холодный старт).
"""
from __future__ import annotations

import datetime as dt
import logging
import os
from pathlib import Path

from sqlalchemy import select

from . import settings
from .db import get_session
from .models import ReviewRequest, Segment, VoiceProfile
# Общий хелпер версии/токена pyannote: та же политика для диаризации и
# эмбеддингов, два определения разъехались бы молча
from .pyannote_compat import auth_kwargs as _auth_kwargs
from .pyannote_compat import pyannote_major as _pyannote_major
from .validation import (EMPLOYEE_NAME_MAX, SPEAKER_NAME_MAX, clip_str,
                        normalize_name)

log = logging.getLogger("mnema.speaker")

# ---- эмбеддинги --------------------------------------------------------------
_backend_cache: dict = {}

# Модель voiceprint-эмбеддингов. Раньше здесь был pyannote/embedding (старый
# x-vector SincNet, 512-D), хотя диаризация 3.1 уже использует WeSpeaker
# ResNet34; матчинг шёл в заведомо более слабом и отдельном пространстве.
DEFAULT_EMBEDDING_MODEL = "pyannote/wespeaker-voxceleb-resnet34-LM"
_EMBEDDING_DIMS = {
    "pyannote/wespeaker-voxceleb-resnet34-LM": 256,
    "pyannote/embedding": 512,
}


def embedding_model() -> str:
    """Текущая модель эмбеддингов (env/UI EMBEDDING_MODEL, иначе дефолт)."""
    return (settings.get("EMBEDDING_MODEL", "") or DEFAULT_EMBEDDING_MODEL).strip() \
        or DEFAULT_EMBEDDING_MODEL


def embedding_dim(model: str | None = None) -> int | None:
    """Известная размерность модели (None для неизвестной)."""
    return _EMBEDDING_DIMS.get(model or embedding_model())


def profile_embedding_model(v) -> str | None:
    """Модель, которой построены эталоны профиля (None — легаси без метки)."""
    stats = getattr(v, "match_stats", None) or {}
    val = stats.get("embedding_model")
    return str(val).strip() if val else None


def profile_embedding_vectors(v, model: str | None = None) -> list[list[float]]:
    """Совместимые с текущей моделью векторы профиля (embedding + refs).

    Размерность берётся из _EMBEDDING_DIMS (для известных моделей): легаси
    32-D и старые 512-D после перехода на WeSpeaker (256-D) отсекаются.
    Профиль с чужой/устаревшей меткой модели целиком считается несравнимым.
    """
    m = model or embedding_model()
    stored = profile_embedding_model(v)
    if stored and stored != m:
        return []
    dim = embedding_dim(m)
    out: list[list[float]] = []
    for vec in [getattr(v, "embedding", None)] + list(
            getattr(v, "ref_embeddings", None) or []):
        if not vec:
            continue
        if dim is not None and len(vec) != dim:
            continue
        out.append(vec)
    return out


def profile_reference_vectors(v, model: str | None = None) -> list[list[float]]:
    """Совместимые ref-эталоны профиля БЕЗ среднего вектора `embedding`.

    Для калибровки порогов: среднее коррелирует с каждым ref, и пары
    (среднее, ref) завышали бы «один человек»-распределение. Если ref-сета
    нет (легаси-профиль с одним вектором), отдаём `embedding` как единственный.
    """
    m = model or embedding_model()
    stored = profile_embedding_model(v)
    if stored and stored != m:
        return []
    dim = embedding_dim(m)
    refs = [vec for vec in (getattr(v, "ref_embeddings", None) or [])
            if vec and (dim is None or len(vec) == dim)]
    if refs:
        return refs
    single = getattr(v, "embedding", None)
    if single and (dim is None or len(single) == dim):
        return [single]
    return []


def profile_has_compatible_embedding(v) -> bool:
    return bool(profile_embedding_vectors(v))


def profile_needs_reembed(v) -> bool:
    """Профиль без совместимого эталона (пустой/легаси-размерность/старая модель)."""
    return not profile_has_compatible_embedding(v)


def _embedding_backend():
    """pyannote-embedding / SpeechBrain; None если недоступен (CPU stub)."""
    if "backend" in _backend_cache:
        return _backend_cache["backend"]
    backend = None
    try:
        import torch  # noqa: F401
        from pyannote.audio import Inference, Model  # noqa: F401
        backend = "pyannote"
    except Exception:  # noqa: BLE001
        try:
            from speechbrain.pretrained import EncoderClassifier  # noqa: F401
            backend = "speechbrain"
        except Exception:  # noqa: BLE001
            backend = None
    _backend_cache["backend"] = backend
    return backend


def compute_embedding_for_file(path: Path) -> list[float] | None:
    """Живой embedding (pyannote); None при отказе модели.

    Hash-stub из живых путей убран: 32-D вектор-суррогат, записанный в
     профиль при pyannote, вечно сравнивается с 512-D эталонами (cosine ~0
    и профиль не узнаётся). None честно отправляет кластер в unresolved."""
    if _embedding_backend() != "pyannote":
        return None
    try:
        return _pyannote_embedding(path)
    except Exception as e:  # noqa: BLE001
        log.warning("embedding failed (%s): %s", path.name, e)
        return None


_inference_cache: dict = {}


def _get_inference(device_str: str):
    """Кеш Inference по (модель, устройство): загрузка модели ~20 s, повторная
    на каждый срез кластера — главный проигрыш по скорости speaker-шага."""
    model_name = embedding_model()
    key = f"{model_name}@{device_str}"
    if key in _inference_cache:
        return _inference_cache[key]
    from pyannote.audio import Inference, Model
    import torch
    tok = settings.get("HF_TOKEN", "") or settings.get("HUGGINGFACE_TOKEN", "")
    model = Model.from_pretrained(model_name, **_auth_kwargs(tok))
    inference = Inference(model, window="whole", device=torch.device(device_str))
    _inference_cache[key] = inference
    return inference


# Фильтр подготовки для эмбеддингов: highpass сбрасывает гудитель сети/кондиционера,
# loudnorm приводит разный тракт (browser-мик/зал/Zoom) к одному уровню — без него
# cosine систематически занижается между 'студийным' эталоном и записью встречи.
EMBED_AFILTER = "highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11"


def _pyannote_embedding(path: Path) -> list[float]:
    device_str = settings.get("ASR_DEVICE", "cpu")
    inference = _get_inference(device_str)
    import tempfile
    from .audio import run
    with tempfile.NamedTemporaryFile(suffix=".wav") as tf:
        r = run(["ffmpeg", "-y", "-i", str(path), "-af", EMBED_AFILTER,
                 "-ar", "16000", "-ac", "1", "-sample_fmt", "s16", tf.name])
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg embed-prep: {r.stderr[-300:]}")
        vec = inference(tf.name)
    import numpy as np
    arr = np.asarray(vec).flatten()
    norm = float(np.linalg.norm(arr)) or 1.0
    return (arr / norm).tolist()


def quality_gate(path: Path) -> tuple[bool, str]:
    """Длительность + SNR/уровень — иначе перезапись.

    'Мёртвый' микрофон (RMS ~0) и шум с SNR < ~3 dB отбрасываются:
    embedding с такой записи загрязняет профиль. Пороги env-тюнингуемые."""
    from .audio import ffprobe_duration, snr_db, speech_level, wav_duration_s
    p = Path(path)
    dur = wav_duration_s(p) if p.suffix == ".wav" else ffprobe_duration(p)
    if dur < 1.5:
        return False, f"слишком коротко ({dur:.1f} с < 1.5 с)"
    if dur > 120:
        return False, "слишком длинно (> 120 с)"
    try:
        min_snr = float(settings.get("ENROLL_MIN_SNR_DB", "3") or 3)
        min_level = float(settings.get("ENROLL_MIN_RMS", "50") or 50)
    except ValueError:
        min_snr, min_level = 3.0, 50.0
    level = speech_level(p)
    if level < min_level:
        return False, f"звук слишком тихий (RMS {level:.0f} < {min_level:.0f})"
    snr = snr_db(p)
    if snr < min_snr:
        return False, f"шумная запись (SNR ~{snr:.0f} дБ < {min_snr:.0f} дБ)"
    return True, "ok"


# ---- косинусное сходство и матчинг -----------------------------------------
def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    import math
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def thresholds() -> tuple[float, float]:
    # get_float, а не float(get(...)): мусорное значение порога в панели
    # настроек не должно ронять speaker-ветку ValueError на ровном месте
    t_conf = settings.get_float("SPEAKER_T_CONFIRM", 0.65)
    t_hint = settings.get_float("SPEAKER_T_HINT", 0.45)
    return t_conf, t_hint


def speaker_margin() -> float:
    """Минимальный отрыв лучшего профиля от второго для auto-вердикта.

    Иначе при сниженном пороге два похожих голоса в реестре дают ложное
    автоматическое имя; при недостаточном отрыве остаёмся в hint (оператор
    видит обоих кандидатов). 0 — выключить проверку отрыва.
    """
    try:
        return max(0.0, float(settings.get("SPEAKER_MARGIN", "0.05") or 0.05))
    except ValueError:
        return 0.05


def profile_similarity(embedding: list[float], v: VoiceProfile) -> float:
    """Max cosine по всем эталонам профиля (среднее + ref_embeddings).

    Относительно усреднённого вектора max-по-сету сохраняет различимость
    похожих голосов (усреднение размывает вариации) и терпирует 'режим'
    записи (доклад/разговор) между эталоном и встречей.
    Размерности несовпадающие с запросом отбрасываются: cosine с zip
    даёт 'наугад' случайное значение, а легаси 32-D hash-stub'ы из БД
    (старого api) с 512-D эталонами сравниваться вовсе не должны.
    Профили, помеченные другой моделью эмбеддингов, несравнимы целиком."""
    model = embedding_model()
    stored = profile_embedding_model(v)
    if stored and stored != model:
        return 0.0
    dim = len(embedding)
    best = 0.0
    if v.embedding and len(v.embedding) == dim:
        best = cosine(embedding, v.embedding)
    for ref in (v.ref_embeddings or []):
        if len(ref) != dim:
            continue
        s = cosine(embedding, ref)
        if s > best:
            best = s
    return best


def match_cluster(embedding: list[float]) -> tuple[str, VoiceProfile | None, float]:
    """Возвр. ('auto'|'hint'|'unresolved', профиль|None, similarity).

    auto требует не только порога, но и отрыва от второго профиля
    (SPEAKER_MARGIN): при неоднозначности отдаём hint — оператор выберет.
    """
    t_conf, t_hint = thresholds()
    margin = speaker_margin()
    scored: list[tuple[float, VoiceProfile]] = []
    with get_session() as s:
        for v in s.scalars(select(VoiceProfile)).all():
            if not v.embedding and not v.ref_embeddings:
                continue
            sim = profile_similarity(embedding, v)
            if sim > 0.0:
                scored.append((sim, v))
    if not scored:
        return "unresolved", None, 0.0
    scored.sort(key=lambda x: x[0], reverse=True)
    best_sim, best_profile = scored[0]
    second_sim = scored[1][0] if len(scored) > 1 else 0.0
    clear = (best_sim - second_sim) >= margin
    if best_sim >= t_conf and clear:
        return "auto", best_profile, best_sim
    if best_sim >= t_hint:
        return "hint", best_profile, best_sim
    return "unresolved", None, best_sim


def _cluster_embedding_for(s, job_id: int, cluster_label: str) -> list[float] | None:
    """Embedding кластера из записи встречи, чтобы новый профиль матчился.

    Только живой backend: hash-stub 32-D, полученный в api-контейнере без
    pyannote, загрязнит профиль мусором несовместимой размерности (косинус всегда
    ~0 vs 512-D эталонов) — лучше оставить профиль без embedding.
    """
    if _embedding_backend() != "pyannote":
        return None
    try:
        from .embedding import cluster_embedding as _cluster_embedding
        from .paths import job_paths as _job_paths
        from .models import Job
        wav = _job_paths(job_id)["wav"]
        if not wav.exists():
            return None
        job = s.get(Job, job_id)
        turns = job.diar_turns if job is not None else None
        segs = list(s.scalars(select(Segment).where(
            Segment.job_id == job_id, Segment.speaker_id == cluster_label,
            Segment.excluded.is_(False))).all())
        return _cluster_embedding(wav, segs, turns=turns)
    except Exception:  # noqa: BLE001
        return None


def answered_cluster_name(s, review) -> str | None:
    """Имя, назначенное кластеру оператором: профиль реестра (выбран по id
    или создан ответом) либо имя гостя, сохранённое в answered_name."""
    if review.candidate_profile_id:
        profile = s.get(VoiceProfile, review.candidate_profile_id)
        if profile is not None and profile.employee_name:
            return profile.employee_name
    return review.answered_name or None


def apply_cluster_name(s, job_id: int, cluster: str, name: str | None) -> None:
    """Перемечает сегменты кластера именем ответа оператора. multi_voice
    (два голоса в фрагменте) имени не получает — в нём второй человек, его
    фразы не должны писаться под подтверждённым именем; voice_mix/voice_skip
    (оператор сказал «микс» или «пропустить») — тоже без имени, снято с review."""
    for seg in s.scalars(select(Segment).where(
            Segment.job_id == job_id, Segment.speaker_id == cluster)).all():
        if seg.speaker_source in ("voice_mix", "voice_skip"):
            seg.needs_review = False
            seg.speaker_name = None  # под миксом два человека — имя не держим
            continue
        if seg.speaker_source == "multi_voice":
            seg.needs_review = True
            continue
        if name:
            seg.speaker_name = name
            seg.speaker_source = "voiceprint"
        seg.needs_review = False


def apply_review_answer(rid: int, employee_id: int | None, employee_name: str | None,
                        create_new: bool, answered_by: str) -> str | None:
    """Ответ применяется ко всему кластеру + доклеивает профиль."""
    # Имя из ответа оператора: trim, длинное режем до VARCHAR(255)
    # профиля/сегмента (P2-1). Пустое имя недопустимо, когда профиль создаётся
    # или подбирается по имени (P3-9): иначе в реестре и стенограмме появлялся
    # человек без ФИО. Когда профиль выбран по id, имя необязательно.
    if create_new or not employee_id:
        employee_name = normalize_name(employee_name, EMPLOYEE_NAME_MAX,
                                       field="voice_profile.employee_name")
    else:
        employee_name = clip_str((employee_name or "").strip(), EMPLOYEE_NAME_MAX,
                                 field="voice_profile.employee_name") or None
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        if r is None:
            return None
        job_id, cluster = r.job_id, r.cluster_label
        if create_new and employee_name:
            v = s.scalars(select(VoiceProfile).where(
                VoiceProfile.employee_name == employee_name)).first()
            reused = v is not None
            if v is None:
                v = VoiceProfile(employee_name=employee_name,
                                 consent_ts=dt.datetime.now(dt.timezone.utc))
                s.add(v)
                s.flush()
            name = employee_name
            r.candidate_profile_id = v.id
            if not reused and v.embedding is None:
                emb = _cluster_embedding_for(s, job_id, cluster)
                if emb:
                    v.embedding = emb
                    # embedding эталона из уточнённого кластера — сразу в сеть
                    # ref'ов, чтобы max-cosine матчинг учитывал его сразу
                    v.ref_embeddings = [emb]
                    stats = dict(v.match_stats or {})
                    stats["ref_sources"] = [f"job:{job_id}:{cluster}"]
                    stats["embedding_model"] = embedding_model()
                    v.match_stats = stats
        elif employee_id:
            v = s.get(VoiceProfile, employee_id)
            if v is None:
                # несуществующий профиль: иначе dangling FK и 500 на commit
                raise ValueError(f"профиль голоса {employee_id} не найден")
            name = v.employee_name
            r.candidate_profile_id = employee_id
        else:
            # гость/не из реестра: имя кластеру — без профиля и без enroll.
            # Обязано погасить подсказанного кандидата, иначе run_voice_enroll
            # доклеет голос гостя в сетку эталонов подсказанного сотрудника
            name = employee_name
            r.candidate_profile_id = None
            r.similarity = None
        name = clip_str(name, SPEAKER_NAME_MAX, field="segment.speaker_name")
        r.status = "confirmed"
        r.answered_name = name or None
        r.answered_by = answered_by
        r.answered_ts = dt.datetime.now(dt.timezone.utc)
        # перемечать сегменты кластера; multi_voice (два голоса в фрагменте)
        # имени не присваивается — в фрагменте второй человек, его фразы не
        # должны писаться под подтверждённым именем (как и в _run_speaker);
        # voice_mix (оператор подтвердил микс) — то же, но снято с review
        apply_cluster_name(s, job_id, cluster, name)
        # update match_stats
        if r.candidate_profile_id:
            v = s.get(VoiceProfile, r.candidate_profile_id)
            if v:
                stats = dict(v.match_stats or {})
                stats["confirmed"] = stats.get("confirmed", 0) + 1
                v.match_stats = stats
        s.commit()
    try:
        from .protocol_md import refresh_protocol
        from .models import Protocol
        with get_session() as s:
            proto = s.scalars(select(Protocol).where(Protocol.job_id == job_id)).first()
            pid = proto.id if proto else None
        if pid:
            refresh_protocol(pid)
    except Exception:  # noqa: BLE001 — выгрузки не критичны для ответа review
        pass
    return name
