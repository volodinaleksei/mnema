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

# guard_valid_target <value>
#   Строгая валидация значений, которые deploy-gpu.sh подставляет ЛОКАЛЬНО
#   в текст heredoc, исполняемого по `ssh bash -s` (DEST_DIR, BRANCH,
#   FORCE_DEPLOY, имя bundle). git check-ref-format пропускает имена веток
#   вида `$(id)` — без этой проверки конструкция выполнится на сервере.
#   Разрешены только [A-Za-z0-9._/-]; всё остальное (в т.ч. пустое) — нет.
#   Возврат: 0 — допустимо, 1 — нет.
guard_valid_target() {
    case "$1" in
        ''|*[!A-Za-z0-9._/-]*) return 1 ;;
        *) return 0 ;;
    esac
}
