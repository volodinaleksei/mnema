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


def _serve(paths: dict[str, tuple[int, str]], seen: list | None = None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if seen is not None:
                seen.append(self.headers.get("X-API-Key"))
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
    # Аудит 12.2026: fallback лимитирован 200 — предупреждение обязательно
    assert "ПРЕДУПРЕЖДЕНИЕ" in res.stderr


def test_fetch_active_jobs_fallback_empty_is_silent():
    if shutil.which("curl") is None:
        return
    srv = _serve({
        "/api/jobs/active": (404, '{"detail": "Not Found"}'),
        "/api/jobs": (200, "[]"),
    })
    try:
        res = _fetch(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
    assert res.returncode == 0
    assert res.stdout.strip() == "[]"
    assert "ПРЕДУПРЕЖДЕНИЕ" not in res.stderr


def test_fetch_active_jobs_reads_token_from_environment():
    # Токен в argv виден соседям по хосту через ps — передаём его окружением,
    # а curl — заголовком из временного файла (`-H @file`).
    if shutil.which("curl") is None:
        return
    seen: list = []
    srv = _serve({"/api/jobs/active": (200, "[]")}, seen)
    try:
        env = dict(os.environ, MNEMA_API_TOKEN="s3cret-token")
        res = subprocess.run(
            ["bash", str(FETCH_SH), f"http://127.0.0.1:{srv.server_port}"],
            capture_output=True, text=True, env=env,
        )
    finally:
        srv.shutdown()
    assert res.returncode == 0
    assert res.stdout.strip() == "[]"
    assert seen == ["s3cret-token"]


def test_fetch_active_jobs_keeps_token_out_of_curl_argv(tmp_path):
    # Подменяем curl: он падает, если токен попал в его argv, и проверяет,
    # что заголовок пришёл через файл `-H @file`.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "want=\"$FAKE_WANT\"\n"
        "out=\"\"; prev=\"\"\n"
        "for a in \"$@\"; do\n"
        "  if [[ \"$a\" == *\"$want\"* ]]; then\n"
        "    echo token-in-argv > \"$FAKE_REPORT\"; exit 9\n"
        "  fi\n"
        "  if [[ \"$prev\" == \"-o\" ]]; then out=\"$a\"; fi\n"
        "  if [[ \"$a\" == @* ]]; then\n"
        "    if ! grep -q \"X-API-Key: $want\" \"${a#@}\"; then\n"
        "      echo token-not-in-header-file > \"$FAKE_REPORT\"; exit 8\n"
        "    fi\n"
        "    echo header-file-ok > \"$FAKE_REPORT\"\n"
        "  fi\n"
        "  prev=\"$a\"\n"
        "done\n"
        "if [[ -n \"$out\" ]]; then printf '[]' > \"$out\"; fi\n"
        "printf '200'\n",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)
    report = tmp_path / "report"
    env = dict(
        os.environ,
        PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
        MNEMA_API_TOKEN="s3cret-token",
        FAKE_WANT="s3cret-token",
        FAKE_REPORT=str(report),
    )
    res = subprocess.run(
        ["bash", str(FETCH_SH), "http://127.0.0.1:1"],
        capture_output=True, text=True, env=env,
    )
    assert res.returncode == 0, res.stderr
    assert report.read_text(encoding="utf-8").strip() == "header-file-ok"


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
    for v in ("/srv/mnema", "main", "feat/x",
              "0", "1", "v1.2-beta_3"):
        assert valid_target(v) is True, v


def test_guard_valid_target_rejects_injection_vectors():
    for v in ("$(id)", "`id`", "a;b", "/data; rm -rf /", "x y", "a'b", 'a"b',
              "$DEST_DIR", "", "main\nextra"):
        assert valid_target(v) is False, v


def valid_sha(value: str) -> bool:
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_valid_sha "$1"' % GUARD_LIB, "--", value],
        capture_output=True, text=True,
    )
    assert res.returncode in (0, 1), res.stderr
    return res.returncode == 0


def test_guard_valid_sha_accepts_full_hex():
    assert valid_sha("0" * 40) is True
    assert valid_sha("a1b2c3d4e5" * 4) is True


def test_guard_valid_sha_rejects_short_and_non_hex():
    for v in ("", "abc1234", "A" * 40, "g" * 40, "a" * 39, "a" * 41,
              "a" * 40 + " $(id)"):
        assert valid_sha(v) is False, v


def valid_git_url(value: str) -> bool:
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_valid_git_url "$1"' % GUARD_LIB, "--", value],
        capture_output=True, text=True,
    )
    assert res.returncode in (0, 1), res.stderr
    return res.returncode == 0


def test_guard_valid_git_url_accepts_public_https():
    for v in ("https://github.com/volodinaleksei/mnema.git",
              "https://github.com/volodinaleksei/mnema",
              "https://git.example/mirror/mnema.git"):
        assert valid_git_url(v) is True, v


def test_guard_valid_git_url_rejects_ssh_credentials_and_injection():
    for v in ("", "http://github.com/x/y.git", "git@github.com:x/y.git",
              "ssh://git@github.com/x/y.git", "file:///tmp/repo",
              "https://user:pass@github.com/x/y.git", "https://github.com/x/y $(id)",
              "https://github.com/x/y'; id; '", "https://github.com/x/y\nrm -rf /"):
        assert valid_git_url(v) is False, v


def git_url_from_origin(value: str) -> str:
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_git_url_from_origin "$1"' % GUARD_LIB, "--", value],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def test_guard_git_url_from_origin_converts_github_ssh():
    assert git_url_from_origin(
        "git@github.com:volodinaleksei/mnema.git") == \
        "https://github.com/volodinaleksei/mnema.git"
    assert git_url_from_origin(
        "ssh://git@github.com/volodinaleksei/mnema.git") == \
        "https://github.com/volodinaleksei/mnema.git"


def test_guard_git_url_from_origin_keeps_https():
    assert git_url_from_origin(
        "https://github.com/volodinaleksei/mnema.git") == \
        "https://github.com/volodinaleksei/mnema.git"


def test_guard_git_url_from_origin_leaves_other_remotes_unchanged():
    assert git_url_from_origin("/srv/git/mnema.git") == "/srv/git/mnema.git"


def test_deploy_gpu_script_validates_heredoc_values():
    # все значения, подставляемые локально в удалённый heredoc, проходят guard'ы
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "deploy-gpu.sh"
    text = script.read_text(encoding="utf-8")
    assert "guard_valid_target" in text
    for var in ("$DEST_DIR", "$BRANCH", "${FORCE_DEPLOY:-0}"):
        assert var in text.split("guard_valid_target", 1)[1], var
    # URL и SHA тоже уходят в heredoc — у них отдельные строгие проверки
    assert 'guard_valid_git_url "$REMOTE_URL"' in text
    assert 'guard_valid_sha "$LOCAL_SHA"' in text


def test_deploy_gpu_aborts_when_remote_tip_differs_from_head():
    # Сервер не должен молча выкатить старый origin, если локальный HEAD
    # ещё не запушен: fetch сверяется с EXPECTED_SHA до reset --hard.
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    assert '"\\$FETCHED_SHA" != "\\$EXPECTED_SHA"' in text
    assert "Запушьте ветку" in text
    reset = 'git reset --hard --quiet "\\$EXPECTED_SHA"'
    assert text.index("git rev-parse FETCH_HEAD") < text.index(reset)


def test_deploy_gpu_passes_api_token_via_environment():
    # Токен не должен попадать в argv процессов (виден через ps).
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    assert 'MNEMA_API_TOKEN="${API_TOKEN:-}"' in text
    assert 'MNEMA_API_TOKEN="\\$SRV_TOKEN" bash' in text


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
    # Аудит 12.2026: health-проверка с ретраями (5 попыток) — одиночный
    # curl после sleep 8 давал ложные «упавшие» деплои при долгом alembic.
    assert "for i in 1 2 3 4 5" in text
    assert 'curl -fsS --max-time 10 localhost:8000/health' in text
    assert "api /health не поднялся" in text


def test_migrations_run_after_the_first_deploy_guard():
    # Первый серверный гард (до build/alembic) — до миграций.
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    assert text.index("guard_should_stop") < text.index("alembic upgrade head")


def test_deploy_guard_repeats_after_alembic_before_recreate():
    # Аудит 12.2026: тяжёлая миграция занимает минуты — окно между гардом
    # и `up --force-recreate` открывалось заново. Серверный гард обязан
    # повториться ПОСЛЕ alembic и НЕПОСРЕДСТВЕННО ПЕРЕД up.
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    alembic = text.index("alembic upgrade head")
    up = text.index("up -d --force-recreate --no-deps api worker web-bot")
    post_alembic_guard = text.rindex("guard_should_stop")
    assert alembic < post_alembic_guard < up
    # повторный гард использует тот же API/парсер и FORCE_DEPLOY-обход
    assert "SRV2_JSON" in text and "SRV2_RC" in text
    assert 'guard_audit "post-alembic check' in text


# --- аудит-лог обхода FORCE_DEPLOY (аудит 12.2026) ---------------------------

def test_guard_audit_writes_persistent_line():
    res = subprocess.run(
        ["bash", "-c",
         '. "%s"; guard_audit "local check rc=2 branch=main sha=deadbeef"'
         % GUARD_LIB],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "AUDIT: deploy-guard bypass:" in res.stderr
    assert "rc=2" in res.stderr


def test_deploy_goes_through_guard_audit_on_bypass():
    text = (Path(__file__).resolve().parent.parent
            / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    # локальная и серверная ветки обхода пишут персистентный аудит
    assert text.count("guard_audit") >= 2
