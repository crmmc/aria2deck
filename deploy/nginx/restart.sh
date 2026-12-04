#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${root_dir}"

docker compose "$@" restart gateway
for _attempt in {1..30}; do
    if docker compose "$@" exec -T gateway nginx -t; then
        break
    fi
done
docker compose "$@" exec -T gateway nginx -t
docker compose "$@" restart app
