"""Сборка протокола (FT-18/FT-19): Markdown + DOCX.

DOCX по шаблону templates/protocol.docx если есть; иначе базовый документ.
"""
from __future__ import annotations

import os
from pathlib import Path

from .coalesce import coalesce_segments, expand_segments, speaker_display
from .fmt import fmt_ts as _fmt


def _protocol_roots() -> list[Path]:
    """Разрешённые корни для файлов протокола: ARCHIVE_DIR и DATA_DIR."""
    roots: list[Path] = []
    for name, default in (("ARCHIVE_DIR", "/data/archive"), ("DATA_DIR", "/data")):
        raw = os.environ.get(name) or default
        try:
            roots.append(Path(raw).resolve())
        except (OSError, RuntimeError):  # битый путь/симлинк-петля — корень пропускаем
            continue
    return roots


def safe_protocol_path(value: str | Path | None) -> Path | None:
    """Принимаем только путь внутри ARCHIVE_DIR или DATA_DIR (защита от чтения
    и записи произвольных файлов через API/БД). Иначе None.

    resolve() снимает `..` и симлинки; петля симлинков не роняет вызов.
    """
    if not value:
        return None
    try:
        p = Path(value).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    for root in _protocol_roots():
        if p.is_relative_to(root):
            return p
    return None


def _write_text_atomic(path: Path, text: str) -> None:
    """md не должен оставаться половинным после kill посреди записи."""
    import os
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_docx_atomic(job, data: dict, segments: list, path: Path) -> None:
    """docx тоже пишем через .part: читатель не должен увидеть половину файла."""
    import os
    tmp = path.with_name(path.name + ".part")
    try:
        write_docx(job, data, segments, tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _humanize_duration(sec: float) -> str:
    sec = int(sec or 0)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин {s} с" if s else f"{m} мин"
    return f"{s} с"


def _changes_lines(data: dict) -> list[str]:
    """Строки блока 'Изменения относительно предыдущей встречи'."""
    ch = data.get("changes") or {}
    if not isinstance(ch, dict):
        return []
    titles = (("progress", "Продвижение"), ("new", "Новое"),
              ("continuing", "Продолжение"), ("unconfirmed", "Не подтверждено"))
    entries = [(t, ch.get(k) or []) for k, t in titles]
    if not any(items for _, items in entries):
        return []
    rel = (ch.get("relative_to") or "").strip()
    head = "Изменения относительно предыдущей встречи"
    if rel:
        head += f" от {rel}"
    out = [f"## {head}", ""]
    for title, items in entries:
        if not items:
            continue
        out.append(f"**{title}.**")
        for it in items:
            out.append(f"- {it}")
        out.append("")
    return out


def render_markdown(job, data: dict, segments: list,
                    turns: list | None = None) -> str:
    turns = turns if turns is not None else getattr(job, "diar_turns", None)
    segments = coalesce_segments(expand_segments(list(segments), turns))
    lines: list[str] = []
    topic = (data.get("topic") or job.topic)
    lines.append(f"# Протокол: {topic}")
    lines.append("")
    lines.append(f"- **Дата:** {data.get('date', '')}")
    if data.get("duration"):
        lines.append(f"- **Длительность:** {_humanize_duration(data['duration'])}")
    att = data.get("attendees") or []
    if att:
        lines.append("- **Говорящие (по голосу):** " + ", ".join(
            a.get("name", "?") for a in att))
    lines.append("")
    if data.get("agenda"):
        lines.append("## Повестка")
        for a in data["agenda"]:
            lines.append(f"- {a}")
        lines.append("")
    summaries = data.get("topic_summaries") or []
    if summaries:
        lines.append("## Сводка по темам")
        lines.append("")
        for ts_item in summaries:
            if not isinstance(ts_item, dict):
                lines.append(f"- {ts_item}")
                continue
            title = (ts_item.get("topic") or "").strip()
            text = (ts_item.get("summary") or "").strip()
            src = (ts_item.get("source_ts") or "").strip()
            head = f"**{title}.**" if title else ""
            tail = f" [{src}]" if src else ""
            body = " ".join(p for p in (head, text) if p)
            lines.append(f"- {body}{tail}")
            lines.append("")
    if data.get("decisions"):
        lines.append("## Принятые решения")
        for d in data["decisions"]:
            lines.append(f"- {d}")
        lines.append("")
    items = data.get("action_items") or []
    if items:
        lines.append("## Поручения")
        lines.append("| Поручение | Ответственный | Срок | Основание |")
        lines.append("|---|---|---|---|")
        for ai in items:
            lines.append(f"| {ai.get('task', '')} | {ai.get('owner') or '—'} | "
                         f"{ai.get('due') or '—'} | {ai.get('source_ts') or ''} |")
        lines.append("")
    if data.get("open_questions"):
        lines.append("## Требует решения / уточнения и проверки")
        for q in data["open_questions"]:
            lines.append(f"- {q}")
        lines.append("")
    lines.extend(_changes_lines(data))
    lines.append("## Стенограмма")
    lines.append("")
    for seg in segments:
        name = speaker_display(seg)
        flag = (" [два голоса]" if getattr(seg, "two_voices", False) else "") + \
            (" [треб.уточнения]" if getattr(
                seg, "pending_review",
                bool(seg.needs_review) and not getattr(seg, "two_voices", False))
             else "")
        lines.append(f"`{_fmt(seg.t_start)}` **{name}**{flag}: {seg.text}")
    lines.append("")
    return "\n".join(lines)


def write_docx(job, data: dict, segments: list, path: Path,
               turns: list | None = None) -> None:
    from docx import Document
    turns = turns if turns is not None else getattr(job, "diar_turns", None)
    segments = coalesce_segments(expand_segments(list(segments), turns))
    template = Path(__file__).resolve().parents[2] / "templates" / "protocol.docx"
    doc = Document(str(template)) if template.exists() else Document()
    topic = data.get("topic") or job.topic
    doc.add_heading(f"Протокол: {topic}", level=0)
    doc.add_paragraph(f"Дата: {data.get('date', '')}")
    if data.get("agenda"):
        doc.add_heading("Повестка", level=1)
        for a in data["agenda"]:
            doc.add_paragraph(a, style="List Bullet")
    summaries = data.get("topic_summaries") or []
    if summaries:
        doc.add_heading("Сводка по темам", level=1)
        for ts_item in summaries:
            if isinstance(ts_item, dict):
                title = (ts_item.get("topic") or "").strip()
                text = (ts_item.get("summary") or "").strip()
                src = (ts_item.get("source_ts") or "").strip()
                p = doc.add_paragraph()
                if title:
                    p.add_run(f"{title}. ").bold = True
                p.add_run(text)
                if src:
                    p.add_run(f" [{src}]")
            else:
                doc.add_paragraph(str(ts_item), style="List Bullet")
    if data.get("decisions"):
        doc.add_heading("Принятые решения", level=1)
        for d in data["decisions"]:
            doc.add_paragraph(d, style="List Bullet")
    items = data.get("action_items") or []
    if items:
        doc.add_heading("Поручения", level=1)
        table = doc.add_table(rows=1, cols=4)
        hdr = table.rows[0].cells
        hdr[0].text, hdr[1].text, hdr[2].text, hdr[3].text = "Поручение", "Ответственный", "Срок", "Основание"
        for ai in items:
            row = table.add_row().cells
            row[0].text = ai.get("task", "")
            row[1].text = ai.get("owner") or "—"
            row[2].text = ai.get("due") or "—"
            row[3].text = ai.get("source_ts") or ""
    if data.get("open_questions"):
        doc.add_heading("Требует решения / уточнения и проверки", level=1)
        for q in data["open_questions"]:
            doc.add_paragraph(q, style="List Bullet")
    ch = data.get("changes") or {}
    if isinstance(ch, dict):
        rel = (ch.get("relative_to") or "").strip()
        titles = (("progress", "Продвижение"), ("new", "Новое"),
                  ("continuing", "Продолжение"), ("unconfirmed", "Не подтверждено"))
        entries = [(t, ch.get(k) or []) for k, t in titles]
        if any(items for _, items in entries):
            head = "Изменения относительно предыдущей встречи"
            if rel:
                head += f" от {rel}"
            doc.add_heading(head, level=1)
            for title, its in entries:
                if not its:
                    continue
                doc.add_paragraph(f"{title}:", style="Intense Quote")
                for it in its:
                    doc.add_paragraph(it, style="List Bullet")
    doc.add_heading("Стенограмма", level=1)
    for seg in segments:
        doc.add_paragraph(f"{_fmt(seg.t_start)} {speaker_display(seg)}: {seg.text}")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


def assemble_protocol(job, data: dict, segments: list, out_dir: Path) -> tuple[str, str]:
    """Пиши md и docx в архив; возвращает пути."""
    safe_dir = safe_protocol_path(out_dir)
    if safe_dir is None:
        raise ValueError("protocol output dir outside ARCHIVE_DIR/DATA_DIR")
    out_dir = safe_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / "protocol.md"
    _write_text_atomic(md, render_markdown(job, data, segments))
    docx = out_dir / "protocol.docx"
    try:
        _write_docx_atomic(job, data, segments, docx)
        docx_path = str(docx)
    except Exception:  # noqa: BLE001 — docx не критичен (md главный)
        docx_path = None
    return str(md), docx_path


def refresh_protocol(pid: int) -> bool:
    """Перепиши md/docx протокола по текущим данным БД (имена говорящих,
    source_ts). Fix: файлы генерировались однократно в `_build_protocol` и оставались
    с 'Голос SPEAKER_XX' после уточнения имён оператором."""
    from sqlalchemy import select

    from .db import get_session
    from .models import Job, Protocol, Segment
    with get_session() as s:
        p = s.get(Protocol, pid)
        if p is None or not p.md_path:
            return False
        job = s.get(Job, p.job_id)
        segs = list(s.scalars(select(Segment).where(
            Segment.job_id == p.job_id, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all())
        data = dict(p.json_data or {})
        md_path = safe_protocol_path(p.md_path)
        docx_path = safe_protocol_path(p.docx_path)
        docx_path_str = str(docx_path) if docx_path is not None else None
        job_id = p.job_id
    if job is None or md_path is None:
        return False
    md_path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(md_path, render_markdown(job, data, segs))
    if docx_path_str:
        try:
            _write_docx_atomic(job, data, segs, Path(docx_path_str))
        except Exception:  # noqa: BLE001 — docx не критичен (md главный)
            pass
    from . import export
    export.export_protocol_files(job_id)  # зеркало: внутри try/except
    return True
