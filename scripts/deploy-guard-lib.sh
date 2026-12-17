#!/usr/bin/env bash
# Политика блокировки deploy по результату проверки активных записей.
#
# Неизвестное состояние (API не отвечал / ответ не разобран / нет парсера)
# блокирует deploy наравне с активными записями: именно при упавшем API
# всего более вероятна живая встреча, которую `--force-recreate web-bot`
# убьёт. Escape-hatch единственный: FORCE_DEPLOY=1 продолжает при любом rc.

# guard_should_stop <rc> <force>
#   rc    — код выхода проверки: 0 нет активных, 1 есть, >1 неизвестно
#   force — "1" если FORCE_DEPLOY=1
# Возврат: 0 — остановить deploy, 1 — продолжить.
guard_should_stop() {
    local rc="$1" force="$2"
    [ "$rc" = "0" ] && return 1
    [ "$force" = "1" ] && return 1
    return 0
}

# guard_audit <message...>
#   Персистентная запись обхода FORCE_DEPLOY=1 (аудит 12.2026): раньше обход
#   жил только в консоли оператора, и post-fact нельзя было разобрать,
#   сколько деплоев прошло мимо гарда и в какой момент. logger — в syslog/
#   journal (best-effort: нет утилиты/прав — тихо пропускаем, stdout обязателен).
guard_audit() {
    local msg="deploy-guard bypass: $*"
    if command -v logger >/dev/null 2>&1; then
        logger -p user.warning -t mnema-deploy -- "$msg" 2>/dev/null || true
    fi
    echo "AUDIT: $msg" >&2
}

# guard_valid_target <value>
#   Строгая валидация значений, которые deploy-gpu.sh подставляет ЛОКАЛЬНО
#   в текст heredoc, исполняемого по `ssh bash -s` (DEST_DIR, BRANCH,
#   FORCE_DEPLOY). git check-ref-format пропускает имена веток
#   вида `$(id)` — без этой проверки конструкция выполнится на сервере.
#   Разрешены только [A-Za-z0-9._/-]; всё остальное (в т.ч. пустое) — нет.
#   Возврат: 0 — допустимо, 1 — нет.
guard_valid_target() {
    case "$1" in
        ''|*[!A-Za-z0-9._/-]*) return 1 ;;
        *) return 0 ;;
    esac
}

# guard_valid_sha <sha>
#   40-символьный hex, который git rev-parse HEAD подставляет в heredoc.
#   Возврат: 0 — допустимо, 1 — нет.
guard_valid_sha() {
    [[ "${1:-}" =~ ^[0-9a-f]{40}$ ]]
}

# guard_valid_git_url <url>
#   URL, который сервер получает в heredoc и передаёт в `git fetch`.
#   Публичный origin забирается по HTTPS; http, ssh и file отклоняем, как и
#   любые символы, позволяющие выйти из кавычек/подставить команду.
#   Возврат: 0 — допустимо, 1 — нет.
guard_valid_git_url() {
    [[ "${1:-}" =~ ^https://[A-Za-z0-9._~:/%+-]+$ ]]
}

# guard_git_url_from_origin <origin-url>
#   Приводит GitHub-remote к HTTPS, чтобы серверу не нужны были SSH-ключи
#   для публичного репозитория. Не-GitHub URL возвращается как есть, после
#   чего его проверит guard_valid_git_url.
guard_git_url_from_origin() {
    case "${1:-}" in
        git@github.com:*) printf 'https://github.com/%s\n' "${1#git@github.com:}" ;;
        ssh://git@github.com/*) printf 'https://github.com/%s\n' "${1#ssh://git@github.com/}" ;;
        *) printf '%s\n' "${1:-}" ;;
    esac
}
