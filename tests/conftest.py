import os
import threading

import pytest


@pytest.fixture(autouse=True)
def llm_env_clean():
    saved = {k: os.environ.get(k) for k in
             ("LLM_BASE_URL", "LLM_MODEL", "ASR_BASE_URL", "ASR_MODEL")}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def bg_thread_isolation(request, monkeypatch):
    """In-memory SQLite + StaticPool — odno soedinenie na vse sessii i potoki.
    Daemon-potok notify-dispatch (iz POST /confirm-end, /api/alert) i
    launch-retry APScheduler otkryvayut svoi sessii na tom zhe soedinenii;
    ih close/rollback otkatyvaet obshchuyu transakciyu i teryaet eshche ne
    zakommitnennye UPDATE testa (flaky test_confirm_link_expires).

    V API-testah (fikshtura client) fonovaya otpravka pisem otklyuchena —
    pisma ostayutsya pending, testy proveryayut samu ochered'. Posle kazhdogo
    testa ostanavlivaem scheduler-singlton so vsemi ego jobami: launch-retry
    proshlyh testov ne dolzhny strelyat' v BDD sleduyushchego testa.
    """
    if "client" in request.fixturenames:
        from mnema.core.notify import NotifyService
        monkeypatch.setattr(NotifyService, "dispatch_pending_async",
                            lambda self, limit=5: None)
    yield
    for t in threading.enumerate():
        if t.name == "notify-dispatch" and t.is_alive():
            t.join(timeout=5)
    from mnema.core import scheduler
    sch = scheduler._scheduler
    if sch is not None:
        try:
            sch.remove_all_jobs()
        except Exception:  # noqa: BLE001 — teardown ne dolzhon padat'
            pass
        if sch.running:
            sch.shutdown(wait=True)
