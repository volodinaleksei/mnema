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

# Аудит 12.2026: fallback на общий /api/jobs (лимит 200 по start_at desc)
# мог молча НЕ увидеть активную встречу среди большого архива — до появления
# /api/jobs/active. Пустой/короткий ответ устаревшего api допустим (у старого
# сервера просто нет старых активных записей за пределами окна), но
# непустой fallback обязан сопровождаться предупреждением: состояние
# проверено только частичным списком.
FALLBACK="$(curl -sf --max-time 10 ${AUTH[@]+"${AUTH[@]}"} "$BASE/api/jobs" || true)"
# пустой/мусорный («[]») ответ — нечего предупреждать; предупреждаем только
# когда fallback действительно вернул список job'ов
if [ "$FALLBACK" != "[]" ] && [ -n "$FALLBACK" ]; then
    echo "ПРЕДУПРЕЖДЕНИЕ: api без /api/jobs/active — использован fallback" \
         "/api/jobs (лимит 200); активные записи вне окна могли не попасть в список." >&2
fi
printf '%s' "$FALLBACK"
