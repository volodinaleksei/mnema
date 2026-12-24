#!/bin/sh
# Entrypoint sidecar-сервиса llm-proxy: рендерит config-шаблон CLIProxyAPI
# (подставляет клиентский LLM_API_KEY) и либо запускает переданную команду
# (напр. -codex-device-login), либо сам прокси.
#
# Аудит 12.2026: fallback-ключ «mnema-local» — публичное знание; если прокси
# слушает не loopback, запускать с ним нельзя (любой в сети получит доступ к
# OAuth-сессии ChatGPT). Config с ключом пишется с режимом 0600.
set -eu

TPL="${LLM_PROXY_TEMPLATE:-/CLIProxyAPI/config.template.yaml}"
OUT="${LLM_PROXY_OUT:-/tmp/config.yaml}"
KEY="${LLM_API_KEY:-}"

# bind, который увидит прокси: только для решения «loopback или нет».
# Значение задаёт оператор (LLM_PROXY_BIND, напр. 0.0.0.0:8317); по умолчанию
# compose публикует 127.0.0.1 (см. docker-compose.yml).
BIND="${LLM_PROXY_BIND:-}"

is_loopback_bind() {
    case "$1" in
        ""|127.0.0.1:*|127.0.0.1|localhost:*|localhost) return 0 ;;
        *) return 1 ;;
    esac
}

if [ -z "$KEY" ]; then
    if is_loopback_bind "$BIND"; then
        # локальная отладка на loopback: публичный fallback-ключ приемлем
        KEY="mnema-local"
    else
        echo "llm-proxy: LLM_API_KEY пуст, а bind не loopback ('$BIND')." >&2
        echo "Задайте LLM_API_KEY (и LLM_BASE_URL/LLM_API_KEY в .env Mnema)." >&2
        exit 1
    fi
fi

umask 077
mkdir -p "$(dirname "$OUT")"
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
        *__LLM_API_KEY__*)
            rest="$line"
            prefix=""
            while :; do
                case "$rest" in
                    *__LLM_API_KEY__*)
                        prefix="${prefix}${rest%%__LLM_API_KEY__*}${KEY}"
                        rest="${rest#*__LLM_API_KEY__}"
                        ;;
                    *)
                        printf '%s%s\n' "$prefix" "$rest"
                        break
                        ;;
                esac
            done
            ;;
        *) printf '%s\n' "$line" ;;
    esac
done < "$TPL" > "$OUT"
chmod 600 "$OUT" 2>/dev/null || true

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
exec /CLIProxyAPI/CLIProxyAPI -config "$OUT"
