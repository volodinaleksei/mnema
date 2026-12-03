#!/usr/bin/env bash
# Получить список активных job'ов для deploy-guard.
#
# Сначала пробуем /api/jobs/active (без лимита 200). На старом api такого
# маршрута нет (404) — откатываемся на /api/jobs, чтобы деплой нового кода
# не блокировался самим фактом обновления. Пустой вывод = состояние
# неизвестно (guard заблокирует deploy).
#
# Использование: MNEMA_API_TOKEN=... fetch-active-jobs.sh BASE_URL
#
# Токен читается из окружения, а не из argv: аргументы процесса видны всем
# пользователям хоста через `ps`, окружение — только тому же uid/root.
# Второй позиционный аргумент поддержан для совместимости со старыми
# вызовами, но deploy-gpu.sh передаёт токен только через окружение.
# Для curl токен тоже не попадает в argv: заголовок кладётся во временный
# файл 0600 и передаётся как `-H @file`.
set -euo pipefail

BASE="${1:?укажите базовый URL api, напр. http://localhost:8000}"
TOKEN="${MNEMA_API_TOKEN:-${2:-}}"
TMP="$(mktemp)"
HDR=""
cleanup() {
    rm -f "$TMP"
    if [ -n "$HDR" ]; then rm -f "$HDR"; fi
}
trap cleanup EXIT

AUTH=()
if [ -n "$TOKEN" ]; then
    HDR="$(mktemp)"
    printf 'X-API-Key: %s\n' "$TOKEN" > "$HDR"
    AUTH=(-H "@$HDR")
fi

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
