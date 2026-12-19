#!/bin/sh
# Старт redis с опциональным паролем (аудит 12.2026).
# REDIS_PASSWORD приходит из compose environment. Если пароль задан —
# .env должен содержать REDIS_URL=redis://:<пароль>@redis:6379/0
# (иначе api/worker/web-bot потеряют очередь).
#
# Пароль НЕ передаём в argv (он виден в ps): пишем временный конфиг 0600.
# appendonly yes + appendfsync always — очередь launch/LLM-gate переживает
# аварийное завершение и потерю питания без окна потери ~1 с (аудит 12.2026;
# операций в очереди мало, write-through here не узкое место).
# maxmemory + noeviction (аудит 12.2026): без лимита разросшаяся очередь
# (долгий простой worker) давила бы на память хоста; noeviction — очередь
# НЕ должна молча терять задачи, при переполнении enqueue упадёт явно.
#
# Права: контейнер работает от пользователя redis через `user: redis`
# в docker-compose.yml (аудит 12.2026 H1: раньше redis-server стартовал
# от root, т.к. штатный ENTRYPOINT образа понижает права только при
# $1 == redis-server, а gosu в образ redis:7 не входит). Здесь понижать
# нечего: /tmp и /data доступны пользователю redis.
set -e
if [ -n "$REDIS_PASSWORD" ]; then
    umask 077
    CONF=/tmp/redis.$$.conf
    {
        echo "requirepass $REDIS_PASSWORD"
        echo "appendonly yes"
        echo "appendfsync always"
        echo "maxmemory 512mb"
        echo "maxmemory-policy noeviction"
    } > "$CONF"
    # Конфиг с паролем не должен жить дольше необходимого: redis читает
    # конфиг целиком на старте — через 2 с файл можно удалить. Очистку
    # делает фоновый дочерний процесс, exec сохраняет PID 1/SIGTERM-семантику.
    ( sleep 2; rm -f "$CONF" ) &
    exec redis-server "$CONF"
fi
exec redis-server --appendonly yes --appendfsync always \
    --maxmemory 512mb --maxmemory-policy noeviction
