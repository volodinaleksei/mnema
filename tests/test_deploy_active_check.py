"""Тесты скрипта check-active-jobs.sh (блокировка deploy при активных записях).

Инцидент: deploy `--force-recreate web-bot` урвал живой браузер
посередине записи. Скрипт проверяет ответ GET /api/jobs и сигналит об активных
встречах кодами выхода: 0 — нет, 1 — есть, 2 — ввод не читается.
"""
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

CHECK_SH = Path(__file__).resolve().parent.parent / "scripts" / "check-active-jobs.sh"


def run_check(stdin: str):
    return subprocess.run(
        ["bash", str(CHECK_SH), "-"],
        input=stdin, capture_output=True, text=True,
    )


def job(jid, status, topic="Vstrecha"):
    return ('{"id": %d, "status": "%s", "topic": "%s", "start_at": "2026-11-06T09:30:00"}'
            % (jid, status, topic))


def test_no_active_returns_zero():
    res = run_check("[%s,%s,%s]" % (job(1, "done"), job(2, "scheduled"), job(3, "cancelled")))
    assert res.returncode == 0
    assert res.stdout.strip() == ""


def test_recording_returns_one_and_lists_it():
    res = run_check("[%s,%s]" % (job(32, "recording", "Ohrana truda"), job(33, "done")))
    assert res.returncode == 1
    assert "#32 recording" in res.stdout
    assert "Ohrana truda" in res.stdout


def test_launching_counts_as_active():
    res = run_check("[%s]" % job(5, "launching"))
    assert res.returncode == 1
    assert "#5 launching" in res.stdout


def test_uploading_counts_as_active():
    res = run_check("[%s]" % job(6, "uploading"))
    assert res.returncode == 1


def test_processing_counts_as_active():
    # P1-2: deploy force-recreate'ит worker — урвает ASR-на-GPU посреди конвейера
    res = run_check("[%s,%s,%s]" % (job(7, "processing"), job(8, "awaiting_review"), job(9, "awaiting_llm")))
    assert res.returncode == 1
    assert "#7 processing" in res.stdout


def test_empty_list_returns_zero():
    assert run_check("[]").returncode == 0


def test_garbage_input_returns_two():
    res = run_check("<html>502 Bad Gateway</html>")
    assert res.returncode == 2


def test_json_object_instead_of_list_returns_two():
    res = run_check('{"detail": "Method Not Allowed"}')
    assert res.returncode == 2


def test_non_dict_items_are_ignored():
    res = run_check('[1, null, "recording", %s]' % job(10, "done"))
    assert res.returncode == 0


# --- fetch-active-jobs.sh: /active без лимита + fallback на старый api -------

FETCH_SH = Path(__file__).resolve().parent.parent / "scripts" / "fetch-active-jobs.sh"


def _serve(paths: dict[str, tuple[int, str]]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, body = paths.get(self.path, (404, "{}"))
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _fetch(base: str):
    return subprocess.run(["bash", str(FETCH_SH), base],
                          capture_output=True, text=True)


def test_fetch_active_jobs_prefers_active_endpoint():
    if shutil.which("curl") is None:
        return
    srv = _serve({
        "/api/jobs/active": (200, '[{"id": 7, "status": "recording"}]'),
        "/api/jobs": (200, "[]"),
    })
    try:
        res = _fetch(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
    assert res.returncode == 0
    assert '"recording"' in res.stdout


def test_fetch_active_jobs_falls_back_for_old_api():
    if shutil.which("curl") is None:
        return
    srv = _serve({
        "/api/jobs/active": (404, '{"detail": "Not Found"}'),
        "/api/jobs": (200, '[{"id": 8, "status": "processing"}]'),
    })
    try:
        res = _fetch(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
    assert res.returncode == 0
    assert '"processing"' in res.stdout


# --- политика блокировки deploy-guard-lib.sh -------------------------------

GUARD_LIB = Path(__file__).resolve().parent.parent / "scripts" / "deploy-guard-lib.sh"


def should_stop(rc: str, force: str) -> bool:
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_should_stop "%s" "%s"; echo $?' % (GUARD_LIB, rc, force)],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip().endswith("0")


def test_guard_no_active_allows_deploy():
    assert should_stop("0", "0") is False
    assert should_stop("0", "1") is False


def test_guard_active_blocks_deploy():
    assert should_stop("1", "0") is True


def test_guard_active_allowed_with_force():
    assert should_stop("1", "1") is False


def test_guard_unknown_state_blocks_deploy():
    # неизвестное состояние (нет ответа / garbage / нет pythona) — stop
    for rc in ("2", "3", "127", "x"):
        assert should_stop(rc, "0") is True, rc


def test_guard_unknown_state_allowed_only_with_force():
    for rc in ("2", "3", "127"):
        assert should_stop(rc, "1") is False, rc


# --- валидация значений для удалённого heredoc deploy-gpu.sh ----------------

def valid_target(value: str) -> bool:
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_valid_target "$1"' % GUARD_LIB, "--", value],
        capture_output=True, text=True,
    )
    assert res.returncode in (0, 1), res.stderr
    return res.returncode == 0


def test_guard_valid_target_accepts_safe_values():
    for v in ("/srv/mnema", "main", "feat/x", "mnema-deploy-20261202-120000.bundle",
              "0", "1", "v1.2-beta_3"):
        assert valid_target(v) is True, v


def test_guard_valid_target_rejects_injection_vectors():
    for v in ("$(id)", "`id`", "a;b", "/data; rm -rf /", "x y", "a'b", 'a"b',
              "$DEST_DIR", "", "main\nextra"):
        assert valid_target(v) is False, v


def test_deploy_gpu_script_validates_heredoc_values():
    # все значения, подставляемые локально в удалённый heredoc, проходят guard_valid_target
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "deploy-gpu.sh"
    text = script.read_text(encoding="utf-8")
    assert "guard_valid_target" in text
    for var in ("$DEST_DIR", "$BRANCH", "${FORCE_DEPLOY:-0}", "$BUNDLE_NAME"):
        assert var in text.split("guard_valid_target", 1)[1], var


def test_deploy_scripts_are_valid_bash():
    # bash -n: синтаксис обоих скриптов не сломался после правок
    root = Path(__file__).resolve().parent.parent
    for name in ("deploy-gpu.sh", "deploy-guard-lib.sh", "check-active-jobs.sh",
                 "fetch-active-jobs.sh"):
        res = subprocess.run(
            ["bash", "-n", str(root / "scripts" / name)],
            capture_output=True, text=True,
        )
        assert res.returncode == 0, "%s: %s" % (name, res.stderr)


def test_deploy_fails_when_health_does_not_come_up():
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    assert 'if ! HEALTH="\\$(curl -fsS' in text
    assert "api /health не поднялся" in text


def test_migrations_run_after_the_final_deploy_guard():
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    assert text.rindex("guard_should_stop") < text.index("alembic upgrade head")
