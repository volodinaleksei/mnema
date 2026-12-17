"""RQ worker: роли prep/asr/speaker/structure (6.4).

WORKER_QUEUES=prep,asr,speaker,structure (по умолчанию все).

P3-15: prep/VAD (run_orchestrate) вынесены в отдельную очередь prep:
раньше восход конвейера (распаковка+VAD, десятки минут) стоял в одной
очереди с тяжёлым ASR и блокировал его (head-of-line), а долгий ASR
держал slot и останавливал старт новых встреч. 'prep' подключается
всегда, даже если WORKER_QUEUES задан вручную без него (иначе job,
записанные в prep в старой конфигурации, никто не читал бы).
"""
from __future__ import annotations

import os
import sys

from redis import Redis

from ..core.log_setup import setup_logging
from ..core.queue import redis_url
from . import tasks

log = setup_logging("worker")


def _start_heartbeat() -> None:
    """Молоток живости worker на общем /data для docker-healthcheck:
    main-процесс (а не horse) трогает файл каждые 30 s. Если контейнер
    зыблится/прибит, молоток молчит и healthcheck переключает в unhealthy."""
    import threading
    import time

    path = os.environ.get("WORKER_HEARTBEAT_FILE", "/data/worker.heartbeat")

    def tick() -> None:
        while True:
            try:
                with open(path, "w") as f:
                    f.write(str(int(time.time())))
            except OSError as e:
                log.warning("worker heartbeat write failed: %s", e)
            time.sleep(30)

    threading.Thread(target=tick, name="worker-heartbeat", daemon=True).start()


def _queue_names() -> list[str]:
    names = [q.strip() for q in os.environ.get(
        "WORKER_QUEUES", "prep,asr,speaker,structure").split(",") if q.strip()]
    if "prep" not in names:  # P3-15: предохранение от старого .env
        names.append("prep")
    return names


def _concurrency() -> int:
    """WORKER_CONCURRENCY с дефолтом 2: мусор вместо числа не должен
    превращать старт воркера в crash-loop без диагностики (аудит 12.2026)."""
    raw = os.environ.get("WORKER_CONCURRENCY", "2")
    try:
        return max(1, int((raw or "").strip() or "2"))
    except ValueError:
        log.warning("WORKER_CONCURRENCY=%r не число — использую 2", raw)
        return 2


def run_worker() -> None:
    names = _queue_names()
    r = Redis.from_url(redis_url())
    conc = _concurrency()
    log.info("rq worker start: queues=%s procs=%s", names, conc)
    _start_heartbeat()
    import multiprocessing as mp
    kids = [mp.Process(target=_worker_loop, args=(names,), daemon=True)
            for _ in range(conc - 1)]
    for k in kids:
        k.start()
    _start_scheduler(r, names)
    _start_kid_supervisor(kids, names)
    try:
        _worker_loop(names)
    finally:
        for k in kids:
            k.terminate()


def _start_kid_supervisor(kids: list, names: list[str]) -> None:
    """M13: если один из horse'ов умер (OOM-killer, RQ-bug), то ещё тихо
    пропадает — очереди нарастают, но родитель об этом не знает. Следим и
    перезапускаем умерших; shutdown (терминация в finally) останавливает
    надзирателя, ибо он daemon."""
    import threading
    import time as _time

    def supervise() -> None:
        while True:
            _time.sleep(30)
            for i, k in enumerate(kids):
                if k.is_alive():
                    continue
                log.error("worker horse #%d died (exit=%s) — restarting",
                          i, k.exitcode)
                try:
                    new = type(k)(target=_worker_loop, args=(names,), daemon=True)
                    new.start()
                    kids[i] = new
                except Exception as e:  # noqa: BLE001 — не ронить надзирателя
                    log.error("restart horse #%d failed: %s", i, e)

    threading.Thread(target=supervise, name="rq-kid-supervisor",
                     daemon=True).start()


def _worker_loop(names: list[str]) -> None:
    from rq import Queue, Worker
    r = Redis.from_url(redis_url())
    queues = [Queue(n, connection=r, default_timeout=4 * 3600) for n in names]
    Worker(queues, connection=r).work()


def _start_scheduler(r, names: list[str]) -> None:
    """RedisScheduler в daemon-потоке: без него jobs с depends_on (join по
    обоим веткам) останутся Deferred навсегда."""
    import threading
    try:
        from rq.scheduler import RQScheduler
        sched = RQScheduler(names, connection=r, interval=1)
        threading.Thread(target=sched.start, name="rq-scheduler",
                         daemon=True).start()
        log.info("rq scheduler started")
    except Exception as e:  # noqa: BLE001
        log.error("rq scheduler unavailable (%s) — depends_on jobs will not run", e)


def run_worker_sync() -> None:
    """Single-shot: выполнить по одной задаче из каждой очереди (для тестов)."""
    from rq import Queue, SimpleWorker
    names = _queue_names()
    r = Redis.from_url(redis_url())
    queues = {n: Queue(n, connection=r) for n in names}
    done = 0
    while True:
        progressed = 0
        for q in queues.values():
            if len(q) == 0:
                continue
            worker = SimpleWorker([q], connection=r, job_timeout="4h")
            job, queue = worker.dequeue_job_and_maintain_ttl(0)
            if job is None:
                continue
            worker.perform_job(job, queue)
            progressed += 1
        if progressed == 0:
            break
        done += 1
        if done > 500:
            break
    return done


if __name__ == "__main__":
    if "--sync" in sys.argv:
        run_worker_sync()
    else:
        run_worker()
