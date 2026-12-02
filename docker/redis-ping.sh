#!/bin/sh
# Healthcheck redis: с паролем (REDIS_PASSWORD задан) — authenticated ping.
# REDISCLI_AUTH (env), а не -a: пароль не виден в ps.
set -e
if [ -n "$REDIS_PASSWORD" ]; then
    REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli ping
fi
exec redis-cli ping
