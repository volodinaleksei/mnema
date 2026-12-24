#!/usr/bin/env bash
# Deploy Mnema на GPU-сервер (user@mnema-gpu.internal) из публичного GitHub.
#
# Схема: сервер сам забирает ветку из публичного origin по HTTPS —
#   - bundle/scp не используются; деплоится только запушенный HEAD,
#   - на сервере `git fetch <origin-url> refs/heads/<branch>`, проверка, что
#     приехал ровно локальный HEAD, и `git reset --hard`,
#   - untracked-файлы сервера (.env, docker-compose.override.yml) не теряются,
#   - затем `docker compose build` + `up -d --force-recreate api worker web-bot`
#     с тремя -f (base + gpu + override).
# Требования: у сервера есть исходящий HTTPS-доступ к github.com, а ветка
# запушена. Незапушенный HEAD останавливает деплой — сервер не выкатит старый
# код молча.
#
# Использование:  ./scripts/deploy-gpu.sh
# Переменные:     DEST_SSH=user@mnema-gpu.internal  DEST_DIR=/srv/mnema
#                 DEPLOY_GIT_URL  — переопределить URL (по умолчанию HTTPS из origin)
#                 FORCE_DEPLOY=1  — пропустить блокировку по активным записям
#                                 (факт обхода пишется в syslog/journal — аудит)
#                 API_CHECK_URL   — URL API для проверки (по умолч.: http://HOST:8000)
#                 API_CHECK_HOST  — хост для URL выше (по умолч.: из DEST_SSH;
#                                   нужен, если DEST_SSH содержит порт/IPv6)
#
# Перед деплоем скрипт проверяет, нет ли живых записей (launching/recording/
# uploading): `up -d --force-recreate web-bot` убивает живой браузер посреди
# встречи (обрыв записи посреди встречи). При активных
# встречах deploy останавливается; FORCE_DEPLOY=1 перемыкает блокировку.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Реальный адрес сервера (dev-машина): scripts/deploy-gpu.local.env (untracked, в git не пишется)
[ -f "$REPO_DIR/scripts/deploy-gpu.local.env" ] && . "$REPO_DIR/scripts/deploy-gpu.local.env"

DEST_SSH="${DEST_SSH:-user@mnema-gpu.internal}"
DEST_DIR="${DEST_DIR:-/srv/mnema}"
# Хост для локальной проверки активных записей: по умолчанию — из DEST_SSH.
# Для нестандартных DEST_SSH (порт через ':', IPv6 без скобок) задайте
# API_CHECK_HOST явно — иначе sed вырежет мусор и проверка деградирует
# в «API недоступен» (окончательная проверка на сервере остаётся).
DEST_HOST="${API_CHECK_HOST:-$(printf '%s' "$DEST_SSH" | sed 's/.*@//')}"
API_CHECK_URL="${API_CHECK_URL:-http://${DEST_HOST}:8000}"

if ! git -C "$REPO_DIR" diff --quiet -- || ! git -C "$REPO_DIR" diff --cached --quiet --; then
    echo "ERROR: в $REPO_DIR есть некоммиченные изменения отслеживаемых файлов." >&2
    echo "Deploy выкладывает HEAD; сначала сделайте commit." >&2
    exit 1
fi

BRANCH="$(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD)"
COMMIT="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
if [ "$BRANCH" = "HEAD" ]; then
    echo "ERROR: вы в detached HEAD, определите ветку." >&2
    exit 1
fi

# --- блокировка по активным записям -----------------------------------------
# web-bot переживает `up -d --force-recreate` с умершим браузером: запись
# обрывается посреди встречи. Спрашиваем API сервера о текущих job;
# записи в ходу (launching/recording/uploading) — останавливаемся.
# Проверка идёт ДО каких-либо изменений на сервере (fetch/reset ещё нигде) и
# ПОВТОРЯЕТСЯ на сервере непосредственно перед force-recreate (ниже в heredoc):
# между этой точкой и `up -d` лежат build и alembic — минуты, за которые
# scheduler успевает поднять встречу.
# Неизвестное состояние (API не отвечал / garbage / нет парсера) блокирует
# так же, как активные записи; политика — scripts/deploy-guard-lib.sh,
# единственный escape-hatch FORCE_DEPLOY=1.
. "$REPO_DIR/scripts/deploy-guard-lib.sh"
# P1-4: если на сервере включён API_TOKEN, без заголовка /api/ возвращает 401
# (неизвестное состояние). Передаём token, если он известен локально
# (API_TOKEN в окружении / deploy-gpu.local.env). Токен идёт через окружение,
# а не аргументом: argv процесса виден соседям по хосту через `ps`.
JOBS_JSON="$(MNEMA_API_TOKEN="${API_TOKEN:-}" \
    bash "$REPO_DIR/scripts/fetch-active-jobs.sh" "$API_CHECK_URL" || true)"
CHECK_SH="$REPO_DIR/scripts/check-active-jobs.sh"
ACTIVE_LIST=""
CHECK_RC=3
if [ -z "$JOBS_JSON" ]; then
    # Локальная проверка — best-effort: при loopback-бинде (дефолт) API
    # с рабочей машины не виден. Окончательная проверка идёт на сервере
    # непосредственно перед force-recreate; неизвестное состояние там
    # по-прежнему блокирует деплой.
    echo "ВНИМАНИЕ: API $API_CHECK_URL/api/jobs локально недоступен (loopback bind?) —" \
         "окончательная проверка будет на сервере." >&2
    CHECK_RC=0
elif [ ! -f "$CHECK_SH" ]; then
    echo "ВНИМАНИЕ: нет $CHECK_SH — состояние записей НЕИЗВЕСТНО." >&2
else
    set +e
    ACTIVE_LIST="$(printf '%s' "$JOBS_JSON" | bash "$CHECK_SH" -)"
    CHECK_RC=$?
    set -e
fi
if guard_should_stop "$CHECK_RC" "${FORCE_DEPLOY:-0}"; then
    if [ "$CHECK_RC" = "1" ]; then
        echo "ERROR: идут активные записи — deploy остановлен, чтобы не убить браузер web-bot:" >&2
    else
        echo "ERROR: не удалось проверить активные записи (rc=$CHECK_RC) — неизвестное" \
             "состояние блокирует deploy так же, как активные записи." >&2
    fi
    printf '%s\n' "$ACTIVE_LIST" >&2
    echo "Доканчивайте/отмените встречи (или чините API/парсер), и повторите с FORCE_DEPLOY=1." >&2
    exit 1
fi
if [ "$CHECK_RC" != "0" ]; then
    # FORCE_DEPLOY=1 и проверка не прошла — персистентный аудит-лог обхода
    # (аудит 12.2026): постфактум видно, когда и мимо чего проходил деплой
    guard_audit "local check rc=$CHECK_RC branch=$BRANCH sha=$COMMIT active=[$(printf '%s' "$ACTIVE_LIST" | tr '\n' ' ')]"
    echo "ВНИМАНИЕ: rc=$CHECK_RC (статус не подтверждён), но FORCE_DEPLOY=1 — продолжаем на свой страх:" >&2
    printf '%s\n' "$ACTIVE_LIST" >&2
else
    echo "==> Активных записей нет — продолжаем."
fi

echo "==> Deploy: ветка $BRANCH @ $COMMIT на $DEST_SSH:$DEST_DIR"

# Аудит 12.2026: DEST_DIR, BRANCH и FORCE_DEPLOY ниже подставляются
# ЛОКАЛЬНО в текст heredoc (`ssh bash -s`), т.е. выполняются на сервере.
# git check-ref-format пропускает имена вида `$(id)`; проверяем строгий набор
# символов у всех значений до любых действий.
for _v in "$DEST_DIR" "$BRANCH" "${FORCE_DEPLOY:-0}"; do
    if ! guard_valid_target "$_v"; then
        echo "ERROR: недопустимое значение '$_v' — разрешены только" \
             "символы [A-Za-z0-9._/-] (защита от инъекции в удалённый heredoc)." >&2
        exit 1
    fi
done
unset _v

# Публичный origin сервер забирает сам по HTTPS. GitHub SSH-remote приводим
# к HTTPS: серверу не нужны ключи, а в URL нет секретов. DEPLOY_GIT_URL
# позволяет явно указать форк/зеркало.
ORIGIN_URL="$(git -C "$REPO_DIR" remote get-url origin 2>/dev/null || true)"
REMOTE_URL="${DEPLOY_GIT_URL:-$(guard_git_url_from_origin "$ORIGIN_URL")}"
LOCAL_SHA="$(git -C "$REPO_DIR" rev-parse HEAD)"

if ! guard_valid_git_url "$REMOTE_URL"; then
    echo "ERROR: не удалось определить HTTPS-URL публичного репозитория" \
         "(origin='$ORIGIN_URL'). Задайте DEPLOY_GIT_URL=https://github.com/.../mnema.git." >&2
    exit 1
fi
if ! guard_valid_sha "$LOCAL_SHA"; then
    echo "ERROR: git rev-parse HEAD вернул неожиданное значение '$LOCAL_SHA'." >&2
    exit 1
fi

echo "==> На сервере: git fetch $REMOTE_URL ($BRANCH) + reset --hard + compose up -d --build..."
ssh "$DEST_SSH" bash -s <<EOF
set -euo pipefail
cd "$DEST_DIR"
# передать DEST_DIR в удалённую оболочку: основные строки heredoc развёрнуты
# локально, но \`check-active-jobs\` в guard-проверке ссылается на \$DEST_DIR
# ПРИ ВЫПОЛНЕНИИ на сервере — без этой привязки там включён set -u и
# 'unbound variable' ловит SRV_RC, а guard блокирует deploy по ложной тревоге.
DEST_DIR="$DEST_DIR"
REMOTE_URL="$REMOTE_URL"
EXPECTED_SHA="$LOCAL_SHA"

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "ERROR: \$DEST_DIR — не git-репозиторий; склонируйте публичный репозиторий." >&2
    exit 1
fi

if ! git fetch --quiet "\$REMOTE_URL" "refs/heads/$BRANCH"; then
    echo "ERROR: не удалось получить $BRANCH из \$REMOTE_URL (нет сети/доступа к GitHub?)." >&2
    exit 1
fi
FETCHED_SHA="\$(git rev-parse FETCH_HEAD)"
if [ "\$FETCHED_SHA" != "\$EXPECTED_SHA" ]; then
    echo "ERROR: локальный HEAD \$EXPECTED_SHA не совпадает с origin/$BRANCH (\$FETCHED_SHA)." >&2
    echo "Запушьте ветку (git push origin $BRANCH) или подтяните изменения и повторите deploy." >&2
    exit 1
fi
git reset --hard --quiet "\$EXPECTED_SHA"
echo "    коммит на сервере: \$(git log -1 --oneline)"

COMPOSE="docker compose -f docker-compose.yml -f docker-compose.gpu.yml -f docker-compose.override.yml"
if [ ! -f docker-compose.override.yml ]; then
    echo "    ВНИМАНИЕ: нет docker-compose.override.yml, без GPU-override" >&2
    COMPOSE="docker compose -f docker-compose.yml -f docker-compose.gpu.yml"
fi

# если изменены requirements/docker — соберёт заново; иначе кэш и nothing to do
\$COMPOSE build

# --force-recreate: без него \`up -d\` может оставить сервисы на СТАРОМ образе,
# когда изменены только код/слои, а конфигурация compose не менялась
# (проверялось на сервере: образы пересобраны, а контейнеры — 2-недельной давности).
# redis не пересоздаём — он триггер, не SSOT; пересоздание сбросит очередь.

# ПОВТОРНАЯ блокировка: между локальной проверкой и этой точкой лежат
# git fetch/build/alembic (минуты) — scheduler за это время мог поднять
# встречу (prejoin 7 мин). Спрашиваем API снова, уже на сервере; скрипты
# берём из working tree после \`reset --hard\`. Политика та же: активные или
# неизвестное — stop; FORCE_DEPLOY раскрыт здесь локально в текст heredoc.
. "$DEST_DIR/scripts/deploy-guard-lib.sh"
# P1-4: token берём из серверного .env (untracked), если он там задан;
# опциональные кавычки значения снимаем — иначе заголовок уносил
# "значение" вместе с кавычками и деплой ложноблокировался 401.
# Одинарные кавычки в sed-выражении — конкатенацией '"'"' (внутри heredoc
# они литеральны, интерпретирует их уже удалённая оболочка)
SRV_TOKEN="\$(grep -E '^API_TOKEN=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r' | sed -e 's/^"//' -e 's/"\$//' -e 's/^'"'"'//' -e 's/'"'"'\$//' || true)"
SRV_JSON="\$(MNEMA_API_TOKEN="\$SRV_TOKEN" bash "\$DEST_DIR/scripts/fetch-active-jobs.sh" "http://localhost:8000" || true)"
SRV_LIST=""
SRV_RC=3
if [ -n "\$SRV_JSON" ]; then
    set +e
    SRV_LIST="\$(printf '%s' "\$SRV_JSON" | bash "\$DEST_DIR/scripts/check-active-jobs.sh" -)"
    SRV_RC=\$?
    set -e
fi
if guard_should_stop "\$SRV_RC" "${FORCE_DEPLOY:-0}"; then
    if [ "\$SRV_RC" = "1" ]; then
        echo "ERROR: записи начались во время сборки — останавливаемся перед force-recreate:" >&2
    else
        echo "ERROR: перед force-recreate не удалось проверить записи (rc=\$SRV_RC) — stop." >&2
    fi
    printf '%s\n' "\$SRV_LIST" >&2
    echo "ВНИМАНИЕ: репозиторий на сервере уже обновлён (git reset --hard)," >&2
    echo "но миграции и recreate не выполнялись — контейнеры работают на СТАРОМ образе." >&2
    echo "Доканчивайте записи и повторите deploy." >&2
    echo "сборки и up -d (или FORCE_DEPLOY=1, если уверены, что живых записей нет)." >&2
    exit 1
fi
if [ "${FORCE_DEPLOY:-0}" = "1" ] && [ "\$SRV_RC" != "0" ]; then
    # серверная сторона обхода — тоже в персистентный аудит (журнал сервера)
    guard_audit "server-side check rc=\$SRV_RC branch=$BRANCH sha=\$EXPECTED_SHA active=[\$(printf '%s' "\$SRV_LIST" | tr '\n' ' ')]"
fi

# Миграции — между финальным deploy-гардом и recreate. Аудит 12.2026:
# тяжёлая миграция (AUTOINCREMENT и т.п.) идёт минуты — окно между гардом и
# \`up -d --force-recreate\` открывалось заново (scheduler успевал поднять
# встречу, а force-recreate убивал бы её браузер). Поэтому гард
# ПОВТОРЯЕТСЯ после alembic и непосредственно перед up.
echo "    alembic upgrade head..."
\$COMPOSE run --rm --no-deps api python -m alembic upgrade head </dev/null

# ПОВТОРНЫЙ гард после миграций, перед force-recreate (та же политика:
# активные записи или неизвестное состояние — stop; FORCE_DEPLOY — обход
# с аудитом).
SRV2_TOKEN="\$(grep -E '^API_TOKEN=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r' | sed -e 's/^"//' -e 's/"\$//' -e 's/^'"'"'//' -e 's/'"'"'\$//' || true)"
SRV2_JSON="\$(MNEMA_API_TOKEN="\$SRV2_TOKEN" bash "\$DEST_DIR/scripts/fetch-active-jobs.sh" "http://localhost:8000" || true)"
SRV2_LIST=""
SRV2_RC=3
if [ -n "\$SRV2_JSON" ]; then
    set +e
    SRV2_LIST="\$(printf '%s' "\$SRV2_JSON" | bash "\$DEST_DIR/scripts/check-active-jobs.sh" -)"
    SRV2_RC=\$?
    set -e
fi
if guard_should_stop "\$SRV2_RC" "${FORCE_DEPLOY:-0}"; then
    echo "ERROR: записи начались во время миграций — останавливаемся перед" >&2
    echo "force-recreate (схема уже обновлена, контейнеры на СТАРОМ образе):" >&2
    printf '%s\n' "\$SRV2_LIST" >&2
    echo "Доканчивайте/отмените встречи и повторите deploy." >&2
    exit 1
fi
if [ "${FORCE_DEPLOY:-0}" = "1" ] && [ "\$SRV2_RC" != "0" ]; then
    guard_audit "post-alembic check rc=\$SRV2_RC branch=$BRANCH sha=\$EXPECTED_SHA active=[\$(printf '%s' "\$SRV2_LIST" | tr '\n' ' ')]"
fi

\$COMPOSE up -d --force-recreate --no-deps api worker web-bot
# ^ --no-deps обязательно: без него \`up\` пересоздаёт ИЗМЕНЁННЫЕ зависимости
# (напр. добавление healthcheck'а к redis пересоздало бы redis и сбросило
# очередь), когда мы просим обновить только api/worker/web-bot.

echo "    проверка запуска:"
\$COMPOSE ps --format "{{.Name}} {{.Status}}"
# Аудит 12.2026: одиночный curl после sleep 8 ловил ложные «упавшие»
# деплои при долгом alembic/старте uvicorn (start_period у api — 30 с).
# 5 попыток по 6 с ≈ 30 с запаса, направление fail-safe сохранено.
HEALTH=""
for i in 1 2 3 4 5; do
    sleep 6
    if HEALTH="\$(curl -fsS --max-time 10 localhost:8000/health)"; then
        break
    fi
    HEALTH=""
    echo "    health attempt \$i/5: ещё не готов"
done
if [ -z "\$HEALTH" ]; then
    echo "ERROR: api /health не поднялся после deploy — контейнеры могут быть в crash-loop" >&2
    exit 1
fi
echo "    health: \$HEALTH"
EOF

echo "==> Готово."
