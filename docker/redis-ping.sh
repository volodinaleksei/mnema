#!/bin/sh
# Healthcheck redis: с паролем (REDIS_PASSWORD задан) — authenticated ping.
set -e
if [ -n "$REDIS_PASSWORD" ]; then
    exec redis-cli -a "$REDIS_PASSWORD" ping
fi
exec redis-cli ping
