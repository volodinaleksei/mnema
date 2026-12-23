#!/bin/sh
# Entrypoint sidecar-сервиса llm-proxy: рендерит config-шаблон CLIProxyAPI
# (подставляет клиентский LLM_API_KEY) и либо запускает переданную команду
# (напр. -codex-device-login), либо сам прокси.
set -eu

TPL="${LLM_PROXY_TEMPLATE:-/CLIProxyAPI/config.template.yaml}"
OUT="${LLM_PROXY_OUT:-/tmp/config.yaml}"
KEY="${LLM_API_KEY:-mnema-local}"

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

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
exec /CLIProxyAPI/CLIProxyAPI -config "$OUT"
