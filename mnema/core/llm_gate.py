"""Глобальный эксклюзивный замок для запросов к LLM (одновременно — один анализ).

Токен-замок с FIFO-очередью на redis: держатель — ключ с TTL-арендой
(умерший процесс отпустит не более аренды), ожидающие — список билетов;
билеты мёртвых ожидающих выметаются по heartbeat (TTL).
При отсутствии redis (direct-режим тестов) — no-op: single-процессу
замок не нужен.

Владение — на один HTTP-запрос (не на всю job): окна map-reduce и split
передают токен друг другу, чтобы долгая стенограмма не занимала LLM
навсегда, но с сохранением порядка FIFO между задачами.
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
import uuid

from . import settings

log = logging.getLogger("mnema.llm_gate")

CURRENT_KEY = "mnema:llm:current"   # id билета текущего владельца
QUEUE_KEY = "mnema:llm:queue"       # FIFO очередь билетов (head — след.)
HB_PREFIX = "mnema:llm:hb:"         # heartbeat живого ожидающего
HB_TTL_S = 30                       # базовый TTL живого ожидающего


def _hb_ttl_s() -> int:
    """TTL heartbeat не меньше 3× интервала опроса: иначе при poll>30 с
    билет вычищается чужим prune и ожидающий висит до таймаута."""
    import math
    return max(HB_TTL_S, int(math.ceil(_poll_s() * 3)))

# атомарные Lua: без гонок между get/set
_LUA_CLAIM = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if redis.call('LINDEX', KEYS[2], 0) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
redis.call('LPOP', KEYS[2])
redis.call('DEL', ARGV[3] .. ARGV[1])
return 1
"""
_LUA_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
end
redis.call('LREM', KEYS[2], 0, ARGV[1])
redis.call('DEL', ARGV[2] .. ARGV[1])
return 1
"""
_LUA_PRUNE = """
for _, id in ipairs(redis.call('LRANGE', KEYS[1], 0, -1)) do
  if id ~= ARGV[1] and redis.call('EXISTS', KEYS[2] .. id) == 0 then
    redis.call('LREM', KEYS[1], 0, id)
  end
end
return 1
"""


class LLMGateTimeout(TimeoutError):
    """Ожидание своей очереди превысило LLM_LOCK_WAIT_TIMEOUT_S."""


def _wait_timeout_s() -> float:
    try:
        return float(settings.get("LLM_LOCK_WAIT_TIMEOUT_S", "3600") or 3600)
    except ValueError:
        return 3600.0


def _lease_s() -> int:
    """Аренда токена: больше максимального запроса (LLM_REQUEST_TIMEOUT_S)
    с запасом — живой держатель успевает закончить запрос до истечения."""
    try:
        req = float(settings.get("LLM_REQUEST_TIMEOUT_S", "900") or 900)
    except ValueError:
        req = 900.0
    try:
        return max(int(req) + 60, int(settings.get("LLM_LOCK_LEASE_S", "720") or 720))
    except ValueError:
        return 960


def _poll_s() -> float:
    try:
        return max(0.01, float(settings.get("LLM_LOCK_POLL_S", "2") or 2))
    except ValueError:
        return 2.0


@contextlib.contextmanager
def llm_turn():
    """Блокирует LLM для запросов внутри блока: ждёт своей очереди (FIFO),
    при выходе отпускает токен. Без redis — просто вход в блок (no-op)."""
    try:
        from .queue import redis_url
        from redis import Redis
        r = Redis.from_url(redis_url(), socket_connect_timeout=2)
        r.ping()
    except Exception as e:  # noqa: BLE001 — нет redis: direct-режим, без замка
        log.debug("llm gate disabled (no redis: %s)", e)
        yield
        return

    ticket = uuid.uuid4().hex
    lease = _lease_s()
    deadline = time.monotonic() + _wait_timeout_s()
    acquired = False
    unlocked = False
    r.set(HB_PREFIX + ticket, "1", ex=_hb_ttl_s())  # до rpush: чтобы нас не выпрунили
    r.rpush(QUEUE_KEY, ticket)
    while True:
        r.set(HB_PREFIX + ticket, "1", ex=_hb_ttl_s())  # heartbeat живого ожидания
        try:
            if r.eval(_LUA_CLAIM, 2, CURRENT_KEY, QUEUE_KEY,
                      ticket, lease, HB_PREFIX) == 1:
                acquired = True
                break
            # Аудит 12.2026: пока ожидающий приостановлен дольше heartbeat
            # TTL, чужой prune выметает его билет из очереди — CLAIM уже
            # никогда не пройдёт и ожидающий висит до таймаута. Возвращаем
            # билет в хвост (FIFO-порядок для приостановленного и так
            # нарушен); не более одного rpush за итерацию, цикл ограничен
            # дедлайном — бесконечного роста очереди нет. (lrange отдаёт
            # bytes — сравниваем с ticket.encode().)
            if ticket.encode() not in r.lrange(QUEUE_KEY, 0, -1):
                r.rpush(QUEUE_KEY, ticket)
            r.eval(_LUA_PRUNE, 2, QUEUE_KEY, HB_PREFIX, ticket)
        except Exception as e:  # noqa: BLE001 — redis отказал: пускай без замка
            log.warning("llm gate redis error (%s) — proceeding unlocked", e)
            unlocked = True
            break
        if time.monotonic() > deadline:
            break
        time.sleep(_poll_s())
    try:
        if not acquired and not unlocked:
            raise LLMGateTimeout(
                f"LLM занят: ожидание очереди > {_wait_timeout_s():.0f} s")
        yield
    finally:
        if not unlocked:
            try:
                if acquired:
                    r.eval(_LUA_RELEASE, 2, CURRENT_KEY, QUEUE_KEY,
                           ticket, HB_PREFIX)
                r.lrem(QUEUE_KEY, 0, ticket)
                r.delete(HB_PREFIX + ticket)
            except Exception as e:  # noqa: BLE001 — аренда истечёт сама
                log.warning("llm gate release failed: %s", e)
