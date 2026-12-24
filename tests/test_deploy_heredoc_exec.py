"""Исполняемый тест SSH-heredoc из scripts/deploy-gpu.sh.

Аудит 12.2026: тело heredoc (git fetch/сверка SHA/guard/alembic/health)
раньше проверялось только статически (подстроки + bash -n) — правка в
кавычках могла сломать семантику при зелёных тестах. Здесь тело вырезается,
подстановки имитируют локальное раскрытие unquoted-heredoc, и скрипт
выполняется в песочнице: git/docker/curl/sleep — стабы на PATH,
scripts/deploy-guard-lib.sh, fetch-active-jobs.sh, check-active-jobs.sh —
настоящие из репозитория (в cwd песочницы).
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

DEST_URL = "https://github.com/example/mnema.git"
SHA = "a" * 40


def _remote_script(dest_dir: Path, branch: str = "main",
                   force: str = "0") -> str:
    """Тело heredoc с той же интерполяцией, что делает bash для
    unquoted-heredoc: backslash-dollar -> литеральный $, локальные $VAR ->
    значения (DEST_DIR/REMOTE_URL/LOCAL_SHA/BRANCH/FORCE_DEPLOY)."""
    src = (ROOT / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    marker = "bash -s <<EOF\n"
    start = src.index(marker) + len(marker)
    end = src.rindex("\nEOF")
    body = src[start:end]
    esc = "\x01DOLLAR\x01"
    body = body.replace("\\$", esc)
    for key, value in (("$DEST_DIR", str(dest_dir)),
                       ("$REMOTE_URL", DEST_URL),
                       ("$LOCAL_SHA", SHA),
                       ("$BRANCH", branch),
                       ("${FORCE_DEPLOY:-0}", force)):
        if key not in body:  # FORCE_DEPLOY может не попасть при других правках
            continue
        body = body.replace(key, value)
    body = body.replace(esc, "$")
    return body


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


GIT_STUB = """\
#!/usr/bin/env bash
case "$1" in
  rev-parse)
    if [ "$2" = "--git-dir" ]; then exit 0; fi
    if [ "$2" = "FETCH_HEAD" ]; then
      echo "${GIT_FETCHED_SHA:-$EXPECTED_SHA}"
      exit 0
    fi
    exit 1;;
  fetch) exit ${GIT_FETCH_RC:-0};;
  reset) exit 0;;
  log) echo "deadbee0 fake commit"; exit 0;;
  *) echo "git stub: unexpected: $*" >&2; exit 1;;
esac
"""

DOCKER_STUB = """\
#!/usr/bin/env bash
echo "docker $*" >> "${DOCKER_LOG:?}"
exit ${DOCKER_RC:-0}
"""

CURL_STUB = """\
#!/usr/bin/env bash
# Разбор флагов, как их использует deploy-конвейер: -f, -o FILE, -w FMT,
# -H @FILE (токен deploy-гарда), последний аргумент — URL.
has_f=0; out=""; hdr=""
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[$i]}" in
    -f) has_f=1;;
    -o) i=$((i+1)); out="${args[$i]}";;
    -w) i=$((i+1));;
    -H) i=$((i+1)); hdr="${args[$i]}";;
  esac
done
url="${args[${#args[@]}-1]}"
emit() {  # $1 = код, $2 = тело
  if [ -n "$out" ]; then printf '%s' "$2" > "$out"; fi
  printf '%s' "$1"
  if [ "$has_f" = 1 ] && [ "$1" -ge 400 ]; then exit 22; fi
  exit 0
}
if [ -n "$hdr" ]; then
  echo "curl -H $(cat "${hdr#@}")" >> "${CURL_LOG:?}"
fi
case "$url" in
  */health)
    if [ -n "${CURL_FAIL_FILE:-}" ] && [ -s "$CURL_FAIL_FILE" ]; then
      n="$(cat "$CURL_FAIL_FILE")"
      if [ "$n" -gt 0 ]; then
        echo $((n - 1)) > "$CURL_FAIL_FILE"
        exit 7
      fi
    fi
    echo '{"status":"ok"}'; exit 0;;
  */api/jobs/active)
    emit "${CURL_ACTIVE_CODE:-200}" "${CURL_ACTIVE_BODY:-[]}";;
  */api/jobs)
    emit "${CURL_LIST_CODE:-200}" "${CURL_LIST_BODY:-[]}";;
  *) exit 7;;
esac
"""

SLEEP_STUB = "#!/usr/bin/env bash\nexit 0\n"


@pytest.fixture()
def sandbox(tmp_path):
    dest = tmp_path / "srv"
    dest.mkdir()
    shutil.copytree(ROOT / "scripts", dest / "scripts")
    (dest / ".env").write_text("API_TOKEN=testtoken\n", encoding="utf-8")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    _write_exec(stubs / "git", GIT_STUB)
    _write_exec(stubs / "docker", DOCKER_STUB)
    _write_exec(stubs / "curl", CURL_STUB)
    _write_exec(stubs / "sleep", SLEEP_STUB)
    log = tmp_path / "docker.log"
    curl_log = tmp_path / "curl.log"
    failfile = tmp_path / "curl_health_fails"
    failfile.write_text("0", encoding="utf-8")
    script = tmp_path / "remote.sh"
    script.write_text(_remote_script(dest), encoding="utf-8")
    return {"script": script, "stubs": stubs, "log": log, "curl_log": curl_log,
            "failfile": failfile, "dest": dest}


def _run(sandbox, **extra_env):
    import os
    env = dict(os.environ)
    env.update({
        "PATH": f"{sandbox['stubs']}:{env['PATH']}",
        "DOCKER_LOG": str(sandbox["log"]),
        "CURL_LOG": str(sandbox["curl_log"]),
        "CURL_FAIL_FILE": str(sandbox["failfile"]),
        "EXPECTED_SHA": SHA,
    })
    env.update({k: str(v) for k, v in extra_env.items()})
    return subprocess.run(["bash", str(sandbox["script"])],
                          capture_output=True, text=True, env=env,
                          timeout=120)


def _calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_heredoc_happy_path(sandbox):
    r = _run(sandbox)
    assert r.returncode == 0, r.stderr
    calls = _calls(sandbox["log"])
    assert any("alembic upgrade head" in c for c in calls), calls
    assert any("up -d --force-recreate --no-deps api worker web-bot" in c
               for c in calls), calls
    # миграции строго перед recreate (после финального guard)
    assert calls.index(next(c for c in calls if "alembic" in c)) < calls.index(
        next(c for c in calls if "up -d --force-recreate" in c))


def test_heredoc_health_retries_then_succeeds(sandbox):
    """Аудит 12.2026: 3 первых пробы /health падают, 4-я проходит — деплой
    должен пройти (старый одиночный curl после sleep 8 падал бы)."""
    sandbox["failfile"].write_text("3", encoding="utf-8")
    r = _run(sandbox)
    assert r.returncode == 0, r.stderr
    assert "health attempt 3/5: ещё не готов" in r.stdout


def test_heredoc_sha_mismatch_stops_before_build(sandbox):
    r = _run(sandbox, GIT_FETCHED_SHA="b" * 40)
    assert r.returncode != 0
    assert "не совпадает" in r.stderr
    assert _calls(sandbox["log"]) == []  # build/alembic/up не начинались


def test_heredoc_fetch_failure_stops(sandbox):
    r = _run(sandbox, GIT_FETCH_RC=128)
    assert r.returncode != 0
    assert "не удалось получить" in r.stderr
    assert _calls(sandbox["log"]) == []


def test_heredoc_guard_stops_on_active_jobs(sandbox):
    body = '[{"id": 5, "status": "recording", "topic": "T", "start_at": null}]'
    r = _run(sandbox, CURL_ACTIVE_BODY=body)
    assert r.returncode != 0
    assert "записи начались во время сборки" in r.stderr
    calls = _calls(sandbox["log"])
    assert not any("up -d --force-recreate" in c for c in calls)
    assert not any("alembic" in c for c in calls)


def test_heredoc_force_deploy_overrides_guard(sandbox):
    body = '[{"id": 5, "status": "recording", "topic": "T", "start_at": null}]'
    # FORCE_DEPLOY раскрывается локально в текст heredoc —_env-переменной
    # внутри удалённого скрипта нет (аудит-тест 12.2026)
    sandbox["script"].write_text(_remote_script(sandbox["dest"], force="1"),
                                 encoding="utf-8")
    r = _run(sandbox, CURL_ACTIVE_BODY=body)
    assert r.returncode == 0, r.stderr
    assert any("up -d --force-recreate" in c for c in _calls(sandbox["log"]))


def test_heredoc_health_never_ups_fails(sandbox):
    sandbox["failfile"].write_text("99", encoding="utf-8")
    r = _run(sandbox)
    assert r.returncode != 0
    assert "не поднялся" in r.stderr
    # recreate уже выполнен — направление fail-safe (ошибка, не тишина)
    assert any("up -d --force-recreate" in c for c in _calls(sandbox["log"]))


def test_heredoc_passes_api_token_via_header_file(sandbox):
    """P1-4: токен серверного .env должен уйти в fetch-active-jobs через
    X-API-Key (в CURL_LOG пишет содержимое заголовочного файла стаб)."""
    _run(sandbox)
    curl_log = sandbox["curl_log"].read_text(encoding="utf-8")
    assert "X-API-Key: testtoken" in curl_log


def test_heredoc_post_alembic_guard_stops_on_active_jobs(sandbox):
    """Аудит 12.2026: гард ПОВТОРЯЕТСЯ после alembic, перед force-recreate.
    Первый гард (до build/alembic) проходит чисто, но после миграций
    «началась запись» — deploy обязан остановиться ДО up -d."""
    import re as _re
    src = sandbox["script"].read_text(encoding="utf-8")
    # второй fetch-active-jobs (после alembic) должен отдать recording:
    # эмулируем через счётчик вызовов curl-стаба — проще подменить ответ
    # по номеру обращения к /api/jobs/active
    body = '[{"id": 9, "status": "recording", "topic": "T", "start_at": null}]'
    # первый вызов (до build) — пусто; ставим тело в CURL_ACTIVE_BODY и
    # включаем его только после alembic через CURL_ACTIVE_BODY_SECOND
    stubs = sandbox["stubs"]
    curl = (stubs / "curl").read_text(encoding="utf-8")
    patched = curl.replace(
        '*/api/jobs/active)\n    emit "${CURL_ACTIVE_CODE:-200}" "${CURL_ACTIVE_BODY:-[]}";;'.replace('*/api/jobs/active)', '  */api/jobs/active)'),
        '  */api/jobs/active)\n'
        '    n_file="${CURL_ACTIVE_SEQ_FILE:-/dev/null}"; n=0\n'
        '    if [ -f "$n_file" ]; then n="$(cat "$n_file")"; fi\n'
        '    echo $((n + 1)) > "$n_file"\n'
        '    if [ "$n" -ge 1 ] && [ -n "${CURL_ACTIVE_BODY_SECOND:-}" ]; then\n'
        '      emit "${CURL_ACTIVE_CODE:-200}" "${CURL_ACTIVE_BODY_SECOND}";\n'
        '    else\n'
        '      emit "${CURL_ACTIVE_CODE:-200}" "${CURL_ACTIVE_BODY:-[]}";\n'
        '    fi;;')
    assert patched != curl, "curl-стаб не найден для патча"
    (stubs / "curl").write_text(patched, encoding="utf-8")
    seq = sandbox["dest"].parent / "active_seq"
    seq.write_text("0", encoding="utf-8")
    r = _run(sandbox, CURL_ACTIVE_BODY_SECOND=body,
             CURL_ACTIVE_SEQ_FILE=str(seq))
    assert r.returncode != 0
    assert "во время миграций" in r.stderr
    calls = _calls(sandbox["log"])
    # миграции уже прошли (схема обновлена), а recreate — нет
    assert any("alembic" in c for c in calls), calls
    assert not any("up -d --force-recreate" in c for c in calls), calls


def test_srv_token_strips_optional_quotes(tmp_path):
    """Аудит 12.2026: API_TOKEN="tok" в серверном .env уносил кавычки в
    заголовок -> 401 -> ложный блок деплоя. Извлечение снимает кавычки
    (sed-цепочка исполняется удалённой оболочкой после рендера heredoc)."""
    import re
    import subprocess
    src = (Path(__file__).resolve().parent.parent / "scripts" /
           "deploy-gpu.sh").read_text(encoding="utf-8")
    m = re.search(r'SRV_TOKEN=".*\|\| true\)"', src)
    assert m, "SRV_TOKEN extraction pipeline must stay in deploy-gpu.sh"
    # рендер heredoc: \$ -> $ (как это делает удалённая оболочка)
    rendered = m.group(0).replace("\\$", "$")
    for raw, want in [('API_TOKEN="tok"', "tok"),
                      ("API_TOKEN='tok'", "tok"),
                      ("API_TOKEN=tok", "tok"),
                      ('API_TOKEN=to"k', 'to"k')]:
        (tmp_path / ".env").write_text(raw + "\n", encoding="utf-8")
        cmd = rendered.replace(".env ", f"{tmp_path}/.env ")
        r = subprocess.run(
            ["bash", "-c", cmd + "; printf '%s' \"$SRV_TOKEN\""],
            capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert r.stdout == want, (raw, r.stdout, r.stderr)


def test_heredoc_has_no_unescaped_backticks_or_command_subs():
    """Регресс: комментарий `up -d --force-recreate` с незакавыченными
    backticks внутри unquoted-heredoc исполнялся ЛОКАЛЬНО при раскрытии
    (deploy-лог: 'up: command not found'). Подстановка в комментариях
    бессмысленна, но исполняема — в теле heredoc допускаются только
    экранированные \\` и \\$( (раскрытие — делом локальных $VAR)."""
    import re
    src = (ROOT / "scripts" / "deploy-gpu.sh").read_text(encoding="utf-8")
    marker = "bash -s <<EOF\n"
    start = src.index(marker) + len(marker)
    end = src.rindex("\nEOF")
    body = src[start:end]
    offenders = []
    for i, line in enumerate(body.splitlines(), start=src[:start].count("\n") + 1):
        # выкидываем экранированные последовательности и валидные
        # локальные $VAR/${VAR[:−def]}; запрещены только \\` и \\$(
        scrubbed = re.sub(r"\\.", "", line)
        scrubbed = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*(:-[^}]*)?\}", "", scrubbed)
        scrubbed = re.sub(r"\$[A-Za-z_][A-Za-z0-9_]*", "", scrubbed)
        if "`" in scrubbed or "$(" in scrubbed:
            offenders.append((i, line))
    assert offenders == [], offenders
