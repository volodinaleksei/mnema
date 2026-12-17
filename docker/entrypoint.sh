#!/bin/sh
# Единый entrypoint образов mnema (api/worker/web-bot).
#
# Аудит 12.2026: контейнеры работали под root. Здесь: если запущены как root
# (дефолт) — один раз выравниваем владельца общего volume /data на
# непривилегированного пользователя mnema (uid 10001, один и тот же во всех
# трёх образах — чтобы api/worker/web-bot писали в одни каталоги) и падаем
# на него через gosu. Проверка владелеца — O(1): полный chown идёт только на
# первом запуске после перехода (или после ручного chown root на /data).
# Если образ запущен с user: (compose override) — chown пропускается.
set -e

UID_MNEMA=10001
if [ "$(id -u)" = "0" ]; then
    owner="$(stat -c '%u' /data 2>/dev/null || echo 0)"
    if [ "$owner" != "$UID_MNEMA" ]; then
        echo "entrypoint: chown -R mnema:mnema /data (one-time, $owner -> $UID_MNEMA)"
        # fail-fast (аудит 12.2026): при молчаливом WARN сервисы работали бы с
        # чужой владельностью /data и падали на первой записи — лучше падать
        # на старте (restart: unless-stopped повторит, оператор увидит причину)
        chown -R mnema:mnema /data
    fi
    # Именованный volume на /home/mnema/.cache/huggingface создаётся Docker'ом
    # root-owned; без chown pyannote/faster-whisper не могут писать кэш и
    # диаризация/ASR молча деградируют. chown только верхних каталогов —
    # кэш моделей может быть большим, полный -R на каждом старте не нужен.
    for d in /home/mnema/.cache /home/mnema/.cache/huggingface \
             /home/mnema/.cache/torch; do
        mkdir -p "$d"
        owner="$(stat -c '%u' "$d" 2>/dev/null || echo 0)"
        if [ "$owner" != "$UID_MNEMA" ]; then
            chown mnema:mnema "$d"
        fi
    done
    exec gosu mnema "$@"
fi
exec "$@"
