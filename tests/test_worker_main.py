"""worker --sync должен выполнять задачи, а не только снимать их с очереди."""
import os

os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")


def test_run_worker_sync_performs_job(monkeypatch):
    performed = []

    class FakeQueue:
        remaining = 1

        def __init__(self, name, connection=None):
            self.name = name

        def __len__(self):
            return type(self).remaining

    class FakeWorker:
        def __init__(self, *a, **kw):
            pass

        def dequeue_job_and_maintain_ttl(self, timeout):
            q = FakeQueue("prep")
            if FakeQueue.remaining:
                FakeQueue.remaining = 0
                return ("job-1", q)
            return None, q

        def perform_job(self, job, queue):
            performed.append((job, queue.name))

    import rq
    import redis
    monkeypatch.setattr(rq, "Queue", FakeQueue)
    monkeypatch.setattr(rq, "SimpleWorker", FakeWorker)
    monkeypatch.setattr(redis.Redis, "from_url", classmethod(
        lambda cls, *a, **kw: object()))

    from mnema.worker.main import run_worker_sync
    assert run_worker_sync() == 1
    assert performed == [("job-1", "prep")]
