#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${root_dir}"

case "${ARIA2DECK_TLS_ENABLED:-false}" in
    true)
        export ARIA2DECK_GATEWAY_PORT="${ARIA2DECK_HTTPS_PORT:-443}"
        ;;
    *)
        export ARIA2DECK_GATEWAY_PORT="${ARIA2DECK_HTTP_PORT:-80}"
        ;;
esac

docker compose "$@" up -d --wait
