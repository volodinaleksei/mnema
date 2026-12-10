"""Тесты dedupe-enqueue (mnema.core.queue): повторный запуск run_structure
для того же job не накапливает дублей в очереди (старая попытка из
прошлого прогона держала LLM-замок, и новая падала с LLMGateTimeout).

Живой redis-server; skip, если недоступен."""
import os
import shutil
import subprocess
import time

import pytest

os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-dedupe")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-dedupe")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-dedupe.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет

REDIS_BIN = shutil.which("redis-server")
DEDUPE_PORT = 6397

FUNC = "mnema.worker.tasks.run_structure"


@pytest.fixture()
def rq_env(monkeypatch):
    if REDIS_BIN is None:
        pytest.skip("redis-server недоступен")
    proc = subprocess.Popen(
        [REDIS_BIN, "--port", str(DEDUPE_PORT), "--save", "",
         "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        from redis import Redis
        r = Redis(port=DEDUPE_PORT)
        for _ in range(100):
            try:
                r.ping()
                break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.skip("redis-server не поднялся")
        r.flushdb()
        monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{DEDUPE_PORT}/0")
        import mnema.core.queue as qmod
        qmod._queues.clear()
        yield r
        qmod._queues.clear()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_direct_mode_returns_none(rq_env, monkeypatch):
    from mnema.core.queue import enqueue_job
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6501/0")  # заведомо нет
    assert enqueue_job("structure", FUNC, 26, dedupe=True) is None


def test_dedupe_returns_existing_queued_job(rq_env):
    from mnema.core.queue import enqueue_job
    first = enqueue_job("structure", FUNC, 26, dedupe=True)
    second = enqueue_job("structure", FUNC, 26, dedupe=True)
    assert first is not None and second is not None
    assert first.id == second.id, "второй rerun должен вернуть существующую"
    job = first
    assert job.get_status() in ("queued", "deferred")


def test_dedupe_does_not_merge_other_jobs(rq_env):
    from mnema.core.queue import enqueue_job
    first = enqueue_job("structure", FUNC, 26, dedupe=True)
    other = enqueue_job("structure", FUNC, 23, dedupe=True)
    assert first.id != other.id


def test_without_dedupe_duplicates_stay(rq_env):
    """Ключ dedupe=True поднимает дубли; без него — старый behavior."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    enqueue_job("structure", FUNC, 26)
    enqueue_job("structure", FUNC, 26)
    q = Queue("structure", connection=rq_env)
    assert q.count == 2


def test_dedupe_ignores_deferred_dependencies(rq_env):
    """Deferred (depends_on) живёт в отдельном реестре — обычный rerun
    его не найдёт и создаст свою queued-задачу (разные смыслы)."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    parent = enqueue_job("asr", "mnema.worker.tasks.run_asr_text", 26)
    joining = enqueue_job("structure", FUNC, 26, depends_on=parent)
    assert joining.get_status() == "deferred"
    rerun = enqueue_job("structure", FUNC, 26, dedupe=True)
    assert rerun is not None
    assert rerun.id != joining.id
    assert rerun.get_status() == "queued"
    assert Queue("structure", connection=rq_env).count == 1


def test_dedupe_second_rerun_after_first_picked_up(rq_env):
    """Когда задача снята с очереди (worker взял в работу) — dedupe не
    мешает поставить новую попытку: started не убить и не заменить."""
    from mnema.core.queue import enqueue_job
    first = enqueue_job("structure", FUNC, 26, dedupe=True)
    # эмулируем взятие worker-ом: СНЯТЬ с очереди (как RQ worker)
    assert rq_env.lrem("rq:queue:structure", 0, first.id) == 1
    second = enqueue_job("structure", FUNC, 26, dedupe=True)
    assert second is not None
    assert second.id != first.id


def _simulate_worker_pickup(r, queue_name: str, job) -> None:
    """Как RQ worker: задача ушла из очереди в промежуточную и в started."""
    from rq import Queue
    from rq.registry import StartedJobRegistry
    q = Queue(queue_name, connection=r)
    r.lrem(q.key, 0, job.id)
    r.rpush(q.intermediate_queue.key, job.id)
    # RQ 2.12 добавляет started-записи через Execution (add() не реализован);
    # для проверки dedupe достаточно членства job.id в zset реестра
    # (ключ RQ — composite job_id:execution_id).
    entry = f"{job.id}:test-exec"
    r.zadd(StartedJobRegistry(queue_name, connection=r).key,
           {entry: time.time() + 600})


def _simulate_job_done(r, queue_name: str, job) -> None:
    from rq import Queue
    from rq.registry import StartedJobRegistry
    r.zrem(StartedJobRegistry(queue_name, connection=r).key,
           f"{job.id}:test-exec")
    Queue(queue_name, connection=r).intermediate_queue.remove(job.id)


def test_dedupe_started_returns_running_job(rq_env):
    """P2-6: задача уже выполняется -> dedupe_started возвращает её же
    и не ставит второй прогон (повторный /finished после потери ответа)."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    first = enqueue_job("structure", FUNC, 26, dedupe=True,
                        dedupe_started=True)
    _simulate_worker_pickup(rq_env, "structure", first)
    second = enqueue_job("structure", FUNC, 26, dedupe=True,
                         dedupe_started=True)
    assert second is not None
    assert second.id == first.id
    assert Queue("structure", connection=rq_env).count == 0


def test_dedupe_started_covers_intermediate_queue(rq_env):
    """Окно между LMOVE и StartedJobRegistry: задача ещё в intermediate."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    from rq.registry import StartedJobRegistry
    first = enqueue_job("structure", FUNC, 26, dedupe=True,
                        dedupe_started=True)
    q = Queue("structure", connection=rq_env)
    rq_env.lrem(q.key, 0, first.id)             # снята с очереди
    rq_env.rpush(q.intermediate_queue.key, first.id)  # но ещё не started
    assert StartedJobRegistry("structure", connection=rq_env).get_job_ids() == []
    second = enqueue_job("structure", FUNC, 26, dedupe=True,
                         dedupe_started=True)
    assert second.id == first.id
    assert q.count == 0


def test_dedupe_started_ignores_stale_finished_tail(rq_env):
    """Незачищенный intermediate-хвост завершённой задачи не считается
    дублем: иначе retry /finished на минуту остался бы без конвейера."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    first = enqueue_job("structure", FUNC, 26, dedupe=True,
                        dedupe_started=True)
    q = Queue("structure", connection=rq_env)
    rq_env.lrem(q.key, 0, first.id)
    rq_env.rpush(q.intermediate_queue.key, first.id)
    first.set_status("finished")
    second = enqueue_job("structure", FUNC, 26, dedupe=True,
                         dedupe_started=True)
    assert second.id != first.id
    assert q.count == 1


def test_dedupe_started_off_by_default(rq_env):
    """Старое поведение dedupe (rerun run_structure) не меняем: без флага
    started-задача не считается дублем."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    first = enqueue_job("structure", FUNC, 26, dedupe=True)
    _simulate_worker_pickup(rq_env, "structure", first)
    second = enqueue_job("structure", FUNC, 26, dedupe=True)
    assert second.id != first.id
    assert Queue("structure", connection=rq_env).count == 1


def test_dedupe_started_enqueues_after_completion(rq_env):
    """Задача завершилась — реестр пуст, новая попытка ставится."""
    from mnema.core.queue import enqueue_job
    from rq import Queue
    first = enqueue_job("structure", FUNC, 26, dedupe=True,
                        dedupe_started=True)
    _simulate_worker_pickup(rq_env, "structure", first)
    _simulate_job_done(rq_env, "structure", first)
    second = enqueue_job("structure", FUNC, 26, dedupe=True,
                         dedupe_started=True)
    assert second.id != first.id
    assert Queue("structure", connection=rq_env).count == 1
