#!/usr/bin/env bash
# Deploy Mnema на GPU-сервер (user@mnema-gpu.internal) из локального HEAD через git-bundle.
#
# Способ: git-bundle (а не push в GitHub и не rsync дерева) —
#   - на этом хосте делается bundle текущей ветки,
#   - на сервере `git fetch <bundle>` + `git reset --hard FETCH_HEAD`,
#   - untracked-файлы сервера (.env, docker-compose.override.yml) не теряются,
#   - затем `docker compose build` + `up -d --force-recreate api worker web-bot`
#     с тремя -f (base + gpu + override).
#
# Использование:  ./scripts/deploy-gpu.sh
# Переменные:     DEST_SSH=user@mnema-gpu.internal  DEST_DIR=/srv/mnema
#                 FORCE_DEPLOY=1  — пропустить блокировку по активным записям
#                 API_CHECK_URL   — URL API для проверки (по умолч.: http://HOST:8000)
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
API_CHECK_URL="${API_CHECK_URL:-http://$(printf '%s' "$DEST_SSH" | sed 's/.*@//'):8000}"

if ! git -C "$REPO_DIR" diff --quiet -- || ! git -C "$REPO_DIR" diff --cached --quiet --; then
    echo "ERROR: в $REPO_DIR есть некоммиченные изменения отслеживаемых файлов." >&2
    echo "Deploy выкладывает HEAD; сначала сделайте commit." >&2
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
# (API_TOKEN в окружении / deploy-gpu.local.env).
JOBS_JSON="$(bash "$REPO_DIR/scripts/fetch-active-jobs.sh" "$API_CHECK_URL" \
    "${API_TOKEN:-}" || true)"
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
    echo "ВНИМАНИЕ: rc=$CHECK_RC (статус не подтверждён), но FORCE_DEPLOY=1 — продолжаем на свой страх:" >&2
    printf '%s\n' "$ACTIVE_LIST" >&2
else
    echo "==> Активных записей нет — продолжаем."
fi

BRANCH="$(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD)"
COMMIT="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
if [ "$BRANCH" = "HEAD" ]; then
    echo "ERROR: вы в detached HEAD, определите ветку." >&2
    exit 1
fi

echo "==> Deploy: ветка $BRANCH @ $COMMIT на $DEST_SSH:$DEST_DIR"

BUNDLE_NAME="mnema-deploy-$(date +%Y%m%d-%H%M%S).bundle"
LOCAL_BUNDLE="/tmp/$BUNDLE_NAME"
trap 'rm -f "$LOCAL_BUNDLE"' EXIT

# Аудит 12.2026: DEST_DIR, BRANCH, FORCE_DEPLOY и имя bundle ниже подставляются
# ЛОКАЛЬНО в текст heredoc (`ssh bash -s`), т.е. выполняются на сервере.
# git check-ref-format пропускает имена вида `$(id)`; проверяем строгий набор
# символов у всех четырёх значений до любых действий.
for _v in "$DEST_DIR" "$BRANCH" "${FORCE_DEPLOY:-0}" "$BUNDLE_NAME"; do
    if ! guard_valid_target "$_v"; then
        echo "ERROR: недопустимое значение '$_v' — разрешены только" \
             "символы [A-Za-z0-9._/-] (защита от инъекции в удалённый heredoc)." >&2
        exit 1
    fi
done
unset _v

echo "==> Bundle ветки $BRANCH @ $COMMIT..."
git -C "$REPO_DIR" bundle create "$LOCAL_BUNDLE" "$BRANCH"

echo "==> Копируем bundle на сервер..."
scp -q "$LOCAL_BUNDLE" "$DEST_SSH:/tmp/$BUNDLE_NAME"

echo "==> На сервере: fetch bundle + reset --hard + compose up -d --build..."
ssh "$DEST_SSH" bash -s <<EOF
set -euo pipefail
cd "$DEST_DIR"
# передать DEST_DIR в удалённую оболочку: основные строки heredoc развёрнуты
# локально, но \`check-active-jobs\` в guard-проверке ссылается на \$DEST_DIR
# ПРИ ВЫПОЛНЕНИИ на сервере — без этой привязки там включён set -u и
# 'unbound variable' ловит SRV_RC, а guard блокирует deploy по ложной тревоге.
DEST_DIR="$DEST_DIR"
# Убирать bundle с сервера при ЛЮБОМ исходе, а не только при успехе: раньше
# `rm -f` стоял в конце и при падении build/alembic/guard-отказе
# /tmp/mnema-deploy-*.bundle накапливались на сервере (на диск 6 GB/5000 встреч).
trap 'rm -f "/tmp/$BUNDLE_NAME"' EXIT

git fetch --quiet "/tmp/$BUNDLE_NAME" "refs/heads/$BRANCH"
git reset --hard --quiet FETCH_HEAD
echo "    коммит на сервере: \$(git log -1 --oneline)"

COMPOSE="docker compose -f docker-compose.yml -f docker-compose.gpu.yml -f docker-compose.override.yml"
if [ ! -f docker-compose.override.yml ]; then
    echo "    ВНИМАНИЕ: нет docker-compose.override.yml, без GPU-override" >&2
    COMPOSE="docker compose -f docker-compose.yml -f docker-compose.gpu.yml"
fi

# если изменены requirements/docker — соберёт заново; иначе кэш и nothing to do
\$COMPOSE build

# миграции БД до запуска: create_all добавляет только таблицы, но не колонки
# в существующих (если забыть шаг — Pydantic/SQLAlchemy падают на
# "no such column" при первом же чтении Job/VoiceProfile)
echo "    alembic upgrade head..."
# </dev/null: без него `compose run` съедает оставшийся heredoc из stdin
# (ssh bash -s) — шаги после него ловятся как "up: command not found"
\$COMPOSE run --rm --no-deps api python -m alembic upgrade head </dev/null

# --force-recreate: без него `up -d` может оставить сервисы на СТАРОМ образе,
# когда изменены только код/слои, а конфигурация compose не менялась
# (проверялось на сервере: образы пересобраны, а контейнеры — 2-недельной давности).
# redis не пересоздаём — он триггер, не SSOT; пересоздание сбросит очередь.

# ПОВТОРНАЯ блокировка: между локальной проверкой и этой точкой лежат
# bundle/scp/build/alembic (минуты) — scheduler за это время мог поднять
# встречу (prejoin 2 мин). Спрашиваем API снова, уже на сервере; скрипты
# берём из working tree после `reset --hard`. Политика та же: активные или
# неизвестное — stop; FORCE_DEPLOY раскрыт здесь локально в текст heredoc.
. "$DEST_DIR/scripts/deploy-guard-lib.sh"
# P1-4: token берём из серверного .env (untracked), если он там задан
SRV_TOKEN="\$(grep -E '^API_TOKEN=' .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r' || true)"
SRV_JSON="\$(bash "\$DEST_DIR/scripts/fetch-active-jobs.sh" "http://localhost:8000" "\$SRV_TOKEN" || true)"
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
    echo "ВНИМАНИЕ: репозиторий на сервере уже обновлён (git reset --hard) и alembic" >&2
    echo "уже поднят — контейнеры пока работают на СТАРОМ образе, это безопасно." >&2
    echo "Доканчивайте записи и повторите deploy: новый reset не нужен, достаточно" >&2
    echo "сборки и up -d (или FORCE_DEPLOY=1, если уверены, что живых записей нет)." >&2
    exit 1
fi

\$COMPOSE up -d --force-recreate --no-deps api worker web-bot
# ^ --no-deps обязательно: без него `up` пересоздаёт ИЗМЕНЁННЫЕ зависимости
# (напр. добавление healthcheck'а к redis пересоздало бы redis и сбросило
# очередь), когда мы просим обновить только api/worker/web-bot.

echo "    проверка запуска:"
\$COMPOSE ps --format "{{.Name}} {{.Status}}"
sleep 8
if ! HEALTH="\$(curl -fsS --max-time 10 localhost:8000/health)"; then
    echo "ERROR: api /health не поднялся после deploy — контейнеры могут быть в crash-loop" >&2
    exit 1
fi
echo "    health: \$HEALTH"
rm -f "/tmp/$BUNDLE_NAME"
EOF

echo "==> Готово."
