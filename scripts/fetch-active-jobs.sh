#!/usr/bin/env bash
# Получить список активных job'ов для deploy-guard.
#
# Сначала пробуем /api/jobs/active (без лимита 200). На старом api такого
# маршрута нет (404) — откатываемся на /api/jobs, чтобы деплой нового кода
# не блокировался самим фактом обновления. Пустой вывод = состояние
# неизвестно (guard заблокирует deploy).
#
# Использование: fetch-active-jobs.sh BASE_URL [API_TOKEN]
set -euo pipefail

BASE="${1:?укажите базовый URL api, напр. http://localhost:8000}"
TOKEN="${2:-}"
AUTH=()
if [ -n "$TOKEN" ]; then AUTH=(-H "X-API-Key: $TOKEN"); fi
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

CODE="$(curl -s -o "$TMP" -w '%{http_code}' --max-time 10 \
    ${AUTH[@]+"${AUTH[@]}"} "$BASE/api/jobs/active" || true)"
if [ "$CODE" = "200" ]; then
    cat "$TMP"
    exit 0
fi
if [ "$CODE" != "404" ]; then
    # 401/5xx/сеть: не подменяем неизвестное состояние устаревшим списком
    exit 0
fi

curl -sf --max-time 10 ${AUTH[@]+"${AUTH[@]}"} "$BASE/api/jobs" || true
