#!/bin/sh
# Старт redis с опциональным паролем (аудит 12.2026).
# REDIS_PASSWORD приходит из compose environment. Если пароль задан —
# .env должен содержать REDIS_URL=redis://:<пароль>@redis:6379/0
# (иначе api/worker/web-bot потеряют очередь).
#
# Пароль НЕ передаём в argv (он виден в ps): пишем временный конфиг 0600.
# appendonly yes — очередь launch/LLM-gate переживает аварийное завершение.
#
# Права: контейнер работает от пользователя redis через `user: redis`
# в docker-compose.yml (аудит 12.2026 H1: раньше redis-server стартовал
# от root, т.к. штатный ENTRYPOINT образа понижает права только при
# $1 == redis-server, а gosu в образ redis:7 не входит). Здесь понижать
# нечего: /tmp и /data доступны пользователю redis.
set -e
if [ -n "$REDIS_PASSWORD" ]; then
    umask 077
    {
        echo "requirepass $REDIS_PASSWORD"
        echo "appendonly yes"
    } > /tmp/redis.conf
    exec redis-server /tmp/redis.conf
fi
exec redis-server --appendonly yes
