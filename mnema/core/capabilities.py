"""Состояние capabilities (FT-39): computed + лёгкий health-probe с cooldown.

not_configured: URL пуст; configured: URL задан;
misconfigured: URL задан, но probe не отвечает.
probe: GET /models (llm), GET /models или /health (asr) — дёшево.
"""
from __future__ import annotations

import datetime as dt
import time

import httpx

from . import settings
from .registry import state_for

_cooldowns: dict[str, tuple[float, dict]] = {}
PROBE_COOLDOWN_S = 30


def _probe(base_url: str, api_key: str | None, probe_path: str = "/models") -> tuple[bool, str]:
    url = base_url.rstrip("/") + probe_path
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = httpx.get(url, headers=headers, timeout=5.0)
        if 200 <= r.status_code < 400:
            return True, f"HTTP {r.status_code}"
        return False, f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__


def capability_status(force: bool = False, probe: bool = True) -> dict:
    """probe=False — без сети (аудит 12.2026): /health и дашборд не должны
    синхронно ходить в LLM/ASR (probe 2×5 s на каждый healthcheck → api
    уходил в unhealthy при живой БД и очереди). Состояние при этом
    computed из env/UI, а если probe уже делался — показываем последний
    результат из кэша. Свежий probe — через /api/capabilities или force."""
    out: dict[str, dict] = {}
    for cap in ("llm", "asr", "mail"):
        base = state_for(cap)
        if cap == "mail":
            # IMAP-опрос не дёргаем из /health: состояние computed из env/UI,
            # результат последней проверки — в mail_sync.status()/journal.
            out[cap] = base
            continue
        if cap == "llm":
            url = settings.get("LLM_BASE_URL", "").strip()
            key = settings.get("LLM_API_KEY", "").strip()
        else:
            url = settings.get("ASR_BASE_URL", "").strip()
            key = settings.get("ASR_API_KEY", "").strip()
        if base["state"] == "configured" and url:
            probe_path = "/models" if cap == "llm" else "/v1/models"
            now = time.monotonic()
            last = _cooldowns.get(cap)
            if last is not None:
                # прошлый результат живёт, пока не истёк cooldown
                base["probe"] = last[1].get("probe")
                base["state"] = last[1]["state"]
            if probe and (force or last is None
                          or (now - last[0]) > PROBE_COOLDOWN_S):
                ok, detail = _probe(url, key, probe_path)
                base["probe"] = {
                    "ok": ok, "detail": detail,
                    "checked_ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                base["state"] = "configured" if ok else "misconfigured"
                _cooldowns[cap] = (now, dict(base))
            out[cap] = base
            continue
        out[cap] = base
    return out
