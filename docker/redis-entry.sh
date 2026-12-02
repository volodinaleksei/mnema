#!/bin/sh
# Старт redis с опциональным паролем (аудит 12.2026).
# REDIS_PASSWORD приходит из compose environment. Если пароль задан —
# .env должен содержать REDIS_URL=redis://:<пароль>@redis:6379/0
# (иначе api/worker/web-bot потеряют очередь).
set -e
if [ -n "$REDIS_PASSWORD" ]; then
    exec redis-server --requirepass "$REDIS_PASSWORD"
fi
exec redis-server
