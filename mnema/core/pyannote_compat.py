"""Совместимость с pyannote.audio 3.x/4.x — ОДИН источник для диаризации
(`diarize.py`) и voiceprint-эмбеддингов (`speaker.py`).

pyannote 4 переименовал `use_auth_token` -> `token` (breaking change);
версия определяется по `pyannote.audio.__version__` (мусор/нет модуля -> 3).
Дублирование этой политики в двух модулях дало бы асимметричную деградацию
(одна загрузка модели уехала бы на новый API, другая нет) — отсюда общий
хелпер; идентичность ссылок закрепляет tests/test_voice_improvements.py.
"""
from __future__ import annotations


def pyannote_major() -> int:
    try:
        import pyannote.audio as pa
        return int(str(getattr(pa, "__version__", "3")).split(".")[0])
    except Exception:  # noqa: BLE001 — нет модуля/битая версия -> считаем 3
        return 3


def auth_kwargs(token: str) -> dict:
    """Параметр HF-токена для from_pretrained по версии pyannote."""
    if pyannote_major() >= 4:
        return {"token": token or None}
    return {"use_auth_token": token}
