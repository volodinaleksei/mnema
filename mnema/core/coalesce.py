"""Предварительный пробег стенограммы перед отображением/выгрузкой (FT-usability).

Устраняет артефакты распознавания в виде для пользователя:
  1. Реплики без текста (VAD выдал сегмент, ASR не распознал -> text="").
  2. Повторяющиеся одинаковые голоса: VAD режет речь по 15 с и по
     паузам, поэтому у одного говорящего идут несколько подряд строк
     "Голос 2 / Голос 2 / ...". Склеиваем соседние сегменты одного говорящего
     в одну реплику.

БД НЕ трогается: сырые сегменты нужны для ревизии оператором, отключения
сегментов и перемотки audio; чистка применяется только при рендеринге
(стенограмма, протокол md/docx, страница протокола, вход для LLM).
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass

from . import settings
from .diarize import TurnTimeline

DEFAULT_MAX_GAP_S = 20.0
DEFAULT_MIN_PART_COVERAGE = 0.35


def _num(v) -> float | None:
    """Конечное float из значения таймстампа части; None для мусора/NaN.

    Асимметрия с phrase_resort (аудит 12.2026): writer'ы пишут числа, но
    рендер не должен падать на битом asr_json — часть без валидных границ
    просто не участвует в резке."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


@dataclass
class DisplaySegment:
    """Сплошная реплика для рендера: t_start первого фрагмента, t_end последнего."""
    speaker_id: str | None
    speaker_name: str | None
    t_start: float
    t_end: float
    text: str
    needs_review: bool
    two_voices: bool = False
    pending_review: bool = False
    no_speaker: bool = False

    @property
    def display_name(self) -> str:
        return speaker_display(self)


def speaker_display(seg) -> str:
    """Отображаемое имя говорящего: имя из профиля или фолбэк "Голос N".

    Фрагмент, пропущенный оператором («Пропустить»), показывается как
    «Нет говорящего»: реплика остаётся в стено/протоколе, но кластерная
    метка («Голос SPEAKER_03-p15884») под ней — мусор для читателя."""
    if getattr(seg, "no_speaker", False) or \
            getattr(seg, "speaker_source", None) == "voice_skip":
        return "Нет говорящего"
    return seg.speaker_name or f"Голос {seg.speaker_id or '?'}"


def _speaker_key(seg) -> tuple:
    """Ключ говорящего для группировки: имя важнее кластера (после
    уточнения имени разные кластеры могут стать одним человеком); без имени —
    кластер диаризации. Пропущенный фрагмент («Нет говорящего») не склеивается
    ни с кем, кроме такого же пропущенного: подписывать его чужим кластером
    нельзя."""
    if _no_speaker(seg):
        return ("skip",)
    name = (seg.speaker_name or "").strip().lower()
    return ("name", name) if name else ("cluster", seg.speaker_id)


def max_gap_s() -> float:
    """Максимальный зазор между фрагментами для слияния (с)."""
    raw = settings.get("COALESCE_MAX_GAP_S", "").strip()
    try:
        return float(raw) if raw else DEFAULT_MAX_GAP_S
    except ValueError:
        return DEFAULT_MAX_GAP_S


def split_turns_enabled() -> bool:
    """Разбивать VAD-строку на реплики по границам говорящих (diar turns)."""
    # get_bool: честный false/off/no, а не только "0" (аудит 12.2026)
    return settings.get_bool("COALESCE_SPLIT_TURNS", True)


def word_split_enabled() -> bool:
    """Резать ASR-фразы по словам на границах смены говорящего (diar turns).

    При частых перебиваниях смена голоса происходит внутри одной ASR-фразы;
    пословные таймстампы (asr_json[].w) позволяют разделить её на реплики
    разных говорящих. 0 = выключить (остаётся пофразовая резка)."""
    return settings.get_bool("DIAR_WORD_SPLIT", True)


def split_parts_by_turns(parts: list[dict], tl, min_cov: float) -> list[dict]:
    """Разрезать ASR-части по словам там, где меняется доминантный говорящий.

    Части без слов (старые job'ы / ASR без word timestamps) остаются как есть.
    Слово с покрытием ниже min_cov (или без покрытия) остаётся за доминантным
    голосом всей части — мелкое наложение не режем. Смежные слова одного
    голоса склеиваются обратно, чтобы не дробить реплику по словам."""
    out: list[dict] = []
    for p in parts:
        ws: list[dict] = []
        ok = True
        for w in (p.get("w") or []):
            if not (w.get("t") or "").strip():
                continue
            try:
                float(w["s"])
                float(w["e"])
            except (KeyError, TypeError, ValueError):
                ok = False
                break
            ws.append(w)
        if not ok or len(ws) < 2:
            out.append(p)
            continue
        try:
            base, _ = tl.dominant(float(p["s"]), float(p["e"]))
        except (KeyError, TypeError, ValueError):
            out.append(p)
            continue
        labels: list[str | None] = []
        for w in ws:
            w0, w1 = float(w["s"]), float(w["e"])
            if w1 - w0 <= 1e-6:
                # пунктуация / пустой ток с нулевой длительностью: coverage
                # в точке равен нулю, поэтому метку наследуем у соседа
                # (иначе он распался бы в отдельную реплику base-голоса)
                labels.append(None)
                continue
            lbl, ratio = tl.dominant(w0, w1)
            labels.append(lbl if (lbl and ratio >= min_cov) else base)
        last = None
        for i, lbl in enumerate(labels):
            if lbl is None:
                labels[i] = last
            else:
                last = lbl
        nxt = None
        for i in range(len(labels) - 1, -1, -1):
            if labels[i] is None:
                labels[i] = nxt
            else:
                nxt = labels[i]
        labels = [lbl if lbl is not None else base for lbl in labels]
        if len(set(labels)) <= 1:
            out.append(p)
            continue
        grouped: list[tuple[str | None, list[dict]]] = []
        cur_lbl, cur = None, []
        for w, lbl in zip(ws, labels):
            if cur_lbl is None:
                cur_lbl = lbl
            if lbl == cur_lbl:
                cur.append(w)
            else:
                grouped.append((cur_lbl, cur))
                cur_lbl, cur = lbl, [w]
        if cur:
            grouped.append((cur_lbl, cur))
        for _lbl, grp in grouped:
            out.append({"s": float(grp[0]["s"]), "e": float(grp[-1]["e"]),
                        "t": " ".join((w["t"] or "").strip()
                                      for w in grp).strip()})
    return out


def min_part_coverage() -> float:
    """Доля покрытия чужим голосом ASR-части, при которой она отделяется."""
    raw = settings.get("COALESCE_PART_MIN_COVERAGE", "").strip()
    try:
        return float(raw) if raw else DEFAULT_MIN_PART_COVERAGE
    except ValueError:
        return DEFAULT_MIN_PART_COVERAGE


def _two_voices(seg) -> bool:
    """Фрагмент с наложением двух голосов (multi_voice / operator-marked voice_mix)
    либо часть такой VAD-строки."""
    return bool(getattr(seg, "two_voices", False)) or \
        getattr(seg, "speaker_source", None) in ("multi_voice", "voice_mix")


def _pending_review(seg) -> bool:
    """Нужно уточнение НЕ из-за наложения голосов: multi_voice needs_review
    ложится на весь фрагмент и уточняется не оператором, а диаризацией."""
    return bool(seg.needs_review) and not _two_voices(seg)


def _no_speaker(seg) -> bool:
    """Фрагмент, пропущенный оператором: реплика без указания говорящего."""
    return bool(getattr(seg, "no_speaker", False)) or \
        getattr(seg, "speaker_source", None) == "voice_skip"


def expand_segments(segments: list, turns: list | None = None) -> list:
    """Резать VAD-строки, в которых два голоса, на отдельные реплики.

    Механизм ошибки: VAD режет речь по паузам, а не по говорящим, поэтому
    смена голоса без паузы попадает внутрь одного VAD-сегмента, и вся строка
    получала метку доминантного голоса (фразы второго человека писались от
    первого). Здесь строка разбивается по своим ASR-частям (segments.asr_json
    — точные таймстампы фраз), голос каждой части определяется по turns
    диаризации, имя берётся из сегментов-резидентов того же кластера.

    Без turns / без asr_json / при одном голосе на всех частях — без изменений."""
    if not turns or not split_turns_enabled():
        return [s for s in segments if (s.text or "").strip()]
    min_cov = min_part_coverage()
    tl = TurnTimeline(turns)
    words_on = word_split_enabled()
    names: dict[str, str | None] = {}
    for seg in segments:
        lbl = getattr(seg, "diar_label", None) or seg.speaker_id
        if lbl and seg.speaker_name and not names.get(lbl):
            names[lbl] = seg.speaker_name
    out: list = []
    for seg in segments:
        if not (seg.text or "").strip():
            continue
        if getattr(seg, "speaker_source", None) in ("voice_mix", "voice_skip"):
            # оператор подтвердил микс двух голосов или пропустил говорящего:
            # строку не режем и не переатрибуируем по turns — отдаём целиком
            # (с пометкой двух голосов / без имени)
            out.append(seg)
            continue
        parts = [p for p in (getattr(seg, "asr_json", None) or [])
                 if (p.get("t") or "").strip()
                 and _num(p.get("s", 0)) is not None
                 and _num(p.get("e", 0)) is not None]
        if words_on:
            parts = split_parts_by_turns(parts, tl, min_cov)
        if len(parts) < 2:
            out.append(seg)
            continue
        base = getattr(seg, "diar_label", None) or seg.speaker_id
        labels = []
        for p in parts:
            label, ratio = tl.dominant(float(p.get("s", 0)), float(p.get("e", 0)))
            labels.append(label if (label and ratio >= min_cov) else base)
        if len(set(labels)) <= 1:
            out.append(seg)
            continue
        grouped: list[tuple[str | None, list[dict]]] = []
        cur_lbl, cur = None, []
        for p, lbl in zip(parts, labels):
            if cur_lbl is None:
                cur_lbl = lbl
            if lbl == cur_lbl:
                cur.append(p)
            else:
                grouped.append((cur_lbl, cur))
                cur_lbl, cur = lbl, [p]
        if cur:
            grouped.append((cur_lbl, cur))
        for lbl, grp in grouped:
            out.append(_piece(seg, grp, lbl, base, names))
    return out


def _piece(seg, parts: list[dict], label: str | None, base: str | None,
           names: dict[str, str | None]):
    """Одна реплика из части VAD-строки: своё время, текст, говорящий."""
    from types import SimpleNamespace
    text = " ".join((p.get("t") or "").strip() for p in parts).strip()
    is_base = (label == base)
    name = names.get(label) or (seg.speaker_name if is_base else None)
    return SimpleNamespace(
        speaker_id=label or seg.speaker_id,
        speaker_name=name,
        diar_label=label,
        speaker_source=(getattr(seg, "speaker_source", None) or "unresolved")
        if is_base else ("voiceprint" if name else "unresolved"),
        t_start=float(parts[0].get("s", seg.t_start)),
        t_end=float(parts[-1].get("e", seg.t_end)),
        text=text,
        needs_review=bool(seg.needs_review) if is_base else not bool(name),
        two_voices=_two_voices(seg) if is_base else False,
    )


def coalesce_segments(segments: list) -> list[DisplaySegment]:
    """Убирает пустые реплики и склеивает соседние сегменты одного говорящего.

    Сегменты должны быть отсортированы по t_start (как во всех вызывающих
    местах). Порядок и время первой реплики сохраняются; при слиянии
    t_end берётся из последнего фрагмента, needs_review — ЕСЛИ хотя бы у
    одного. Слияние только при зазоре не более max_gap_s: реплику одного
    говорящего спустя большую паузу оставляем отдельной репликой.
    """
    gap_limit = max_gap_s()
    out: list[DisplaySegment] = []
    last_end: float | None = None  # t_end предыдущего сырого сегмента (с текстом)
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        prev = out[-1] if out else None
        gap = (seg.t_start - last_end) if last_end is not None else 0.0
        if (prev is not None and _speaker_key(prev) == _speaker_key(seg)
                and gap <= gap_limit):
            prev.text = f"{prev.text} {text}"
            prev.t_end = max(prev.t_end, seg.t_end or 0.0)
            prev.needs_review = prev.needs_review or bool(seg.needs_review)
            prev.two_voices = prev.two_voices or _two_voices(seg)
            prev.pending_review = prev.pending_review or _pending_review(seg)
            prev.no_speaker = prev.no_speaker or _no_speaker(seg)
        else:
            out.append(DisplaySegment(
                speaker_id=seg.speaker_id,
                speaker_name=seg.speaker_name,
                t_start=seg.t_start,
                t_end=seg.t_end if seg.t_end is not None else seg.t_start,
                text=text,
                needs_review=bool(seg.needs_review),
                two_voices=_two_voices(seg),
                pending_review=_pending_review(seg),
                no_speaker=_no_speaker(seg),
            ))
        last_end = seg.t_end if seg.t_end is not None else seg.t_start
    return out


def transcript_lines(segs: list, turns: list | None = None) -> str:
    """Стенограмма как текст: "ЧЧ:ММ:СС Имя: реплика" (аудит 12.2026 —
    раньше `_transcript_lines` жил в worker.tasks и импортировался из core)."""
    from .fmt import fmt_ts
    out = []
    for seg in coalesce_segments(expand_segments(list(segs), turns)):
        mix = " [два голоса]" if getattr(seg, "two_voices", False) else ""
        out.append(f"{fmt_ts(seg.t_start)} {speaker_display(seg)}{mix}: {seg.text}")
    return "\n".join(out)
