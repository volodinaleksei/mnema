"""Запуск RQ (redis) или локальный "direct" режим для тестов без redis."""
from __future__ import annotations

import logging
import os
import time

from . import settings

log = logging.getLogger("mnema.queue")


def redis_url() -> str:
    return os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()


# P2-13: кеш без инвалидации "приклеивал" direct-mode навсегда если redis был
# недоступен при первом запросе (или наоборот): живых worker'ов не было, а api
# уже решил что мы в direct. Кешируем на короткий TTL (0 = кеши навсегда,
# как раньше).
_queues: dict[str, tuple] = {}
_queues_ts: dict[str, float] = {}


def _queues_ttl() -> float:
    try:
        return float(settings.get("QUEUE_CACHE_TTL_S", "30") or 30)
    except ValueError:
        return 30.0


def reset_queue_cache() -> None:
    _queues.clear()
    _queues_ts.clear()


def get_queue(name: str):
    """Возвращает (queue, mode); mode='rq'|'direct'. В direct вызывается inline."""
    ttl = _queues_ttl()
    now = time.monotonic()
    if name in _queues and (ttl <= 0 or now - _queues_ts.get(name, 0.0) < ttl):
        return _queues[name]
    try:
        from redis import Redis
        from rq import Queue
        r = Redis.from_url(redis_url(), socket_connect_timeout=1)
        r.ping()
        q = Queue(name, connection=r, default_timeout=4 * 3600)
        _queues[name] = (q, "rq")
    except Exception:
        _queues[name] = (None, "direct")
    _queues_ts[name] = now
    return _queues[name]


def _same_task(j, func_name: str, args) -> bool:
    """Задача — ровно этот func+args без kwargs (иначе это другая работа)."""
    return (j.func_name == func_name
            and list(j.args or []) == list(args)
            and not (j.kwargs or {}))


def _find_queued(r, name: str, func_name: str, args):
    """Pending/RDP-задача той же func+args в очереди name -> RQ Job, else None.

    Перебираем deferred+queued (маленькие): started job здесь не найдётся,
    что верно — убивать работающий анализ нельзя (см. _find_started)."""
    from rq import Queue
    from rq.job import Job
    q = Queue(name, connection=r)
    for jid in list(q.get_job_ids()):
        try:
            j = Job.fetch(jid, connection=r)
        except Exception:  # noqa: BLE001 — гонка с RQ: считаем что нет
            continue
        if _same_task(j, func_name, args):
            return j
    return None


def _find_started(r, name: str, func_name: str, args):
    """Задача func+args, которую worker уже взял в работу -> RQ Job, else None.

    P2-6: dedupe смотрел только queued, поэтому повторный /finished (retry
    после потери ответа) ставил второй run_orchestrate поверх выполняющегося.
    Смотрим StartedJobRegistry + intermediate queue: RQ сначала снимает
    задачу с очереди (LMOVE) и лишь потом регистрирует started, поэтому
    между этими шагами job не виден ни в очереди, ни в реестре."""
    from rq import Queue
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    ids: list[str] = []
    try:
        ids += list(Queue(name, connection=r).intermediate_queue.get_job_ids())
    except Exception as e:  # noqa: BLE001 — реестр недоступен: не блокируем enqueue
        log.warning("intermediate queue scan failed (%s): %s", name, e)
    try:
        ids += list(StartedJobRegistry(name, connection=r).get_job_ids())
    except Exception as e:  # noqa: BLE001
        log.warning("started-registry scan failed (%s): %s", name, e)
    for jid in ids:
        try:
            j = Job.fetch(jid, connection=r)
        except Exception:  # noqa: BLE001 — задача исчезла: считаем что нет
            continue
        try:
            finished = j.get_status() in ("finished", "failed", "stopped",
                                         "canceled")
        except Exception:  # noqa: BLE001 — статус не читается: считаем живой
            finished = False
        if not finished and _same_task(j, func_name, args):
            return j
    return None


def enqueue_job(name: str, func, *args, depends_on=None, dedupe=False,
                dedupe_started=False, **kwargs):
    """Enqueue в RQ (можно depends_on=Job|list); в direct mode — None.

    dedupe=True: если в очереди уже стоит задача func+args (не выполняется,
    а ждёт), найденная СТАРЫМ прогоном — новая просто переназначает её
    `dedupe`-миной (задача выполнится один раз, когда дойдёт очередь,
    а не накапливает duplicates, которые держат LLM-замок). Starting/started
    не трогаем.

    dedupe_started=True (P2-6): дополнительно считаем дублем задачу, которую
    worker уже взял в работу (StartedJobRegistry/intermediate queue). Нужно
    идемпотентным вызовам вроде повторного /finished: второй прогон
    run_orchestrate поверх живой обработки не ставим. Когда задача
    завершится (реестр пуст), следующая попытка поставится как обычно.

    Возврат: RQ Job в rq-режиме, иначе None (вызыватель решает сам; direct —
    это тесты/redis-down, задача НЕ выполняется inline)."""
    q, mode = get_queue(name)
    if mode != "rq":
        log.warning("queue %s unavailable: task %s%s not enqueued",
                    name, getattr(func, "__name__", func), tuple(args))
        return None
    if dedupe:
        try:
            existing = _find_queued(q.connection, name, func, args)
            if existing is None and dedupe_started:
                existing = _find_started(q.connection, name, func, args)
            if existing is not None:
                return existing
        except Exception:  # noqa: BLE001 — dedup best-effort: не ломать enqueue
            pass
    return q.enqueue(func, *args, depends_on=depends_on, **kwargs)
