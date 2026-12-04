#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${root_dir}"

docker compose "$@" restart gateway
docker compose "$@" restart app
docker compose "$@" up -d --wait gateway app
docker compose "$@" exec -T gateway nginx -t
