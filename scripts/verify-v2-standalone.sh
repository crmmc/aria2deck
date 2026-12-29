#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

for command_name in uv bun python3 make tar docker; do
    if ! command -v "${command_name}" >/dev/null 2>&1; then
        printf '缺少验收命令: %s\n' "${command_name}" >&2
        exit 1
    fi
done

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/aria2deck-v2-standalone.XXXXXX")"
COMPOSE_PROJECT="aria2deck-standalone-verify"
# host 覆盖文件只改网络与地址，必须叠在 docker-compose.yml 上，单独作为 -f 时 Compose 判定 aria2 无镜像与构建上下文。
COMPOSE_FILES=()
if [[ "${ARIA2DECK_VERIFY_HOST_NETWORK:-0}" == "1" ]]; then
    COMPOSE_FILES+=(-f docker-compose.yml -f deploy/nginx/host-network.compose.yaml)
fi
COMPOSE_STARTED=""

standalone_compose() {
    (
        cd "${WORK_DIR}"
        docker compose -p "${COMPOSE_PROJECT}" ${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"} "$@"
    )
}

cleanup() {
    local status=$?
    trap - EXIT
    if [[ -n "${COMPOSE_STARTED}" ]]; then
        if [[ "${status}" -ne 0 ]]; then
            printf '\nCompose 日志:\n' >&2
            (cd "${WORK_DIR}" && docker compose -p "${COMPOSE_PROJECT}" logs --no-color) >&2 || true
        fi
        # 只清理本次验收专用项目的容器与卷
        (cd "${WORK_DIR}" && docker compose -p "${COMPOSE_PROJECT}" ${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"} down -v --remove-orphans) >&2 || true
        # 容器以 uid 1000 写入 data/，Linux 宿主当前用户删不掉；先用一次性 root 容器归还属主
        docker run --rm --user 0:0 -v "${WORK_DIR}:/w" alpine:3.20 chown -R "$(id -u):$(id -g)" /w >/dev/null 2>&1 || true
    fi
    # 清理失败不改变验收退出码
    rm -rf -- "${WORK_DIR}" 2>/dev/null || printf '提示：%s 内有容器以其他 UID 写入的文件未能清理，可用 sudo rm -rf 删除\n' "${WORK_DIR}" >&2
    exit "${status}"
}
trap cleanup EXIT

printf '复制不包含 V1 的独立验收目录...\n'
mkdir -p "${WORK_DIR}/backend" "${WORK_DIR}/frontend"
tar -C "${SOURCE_ROOT}" \
    --exclude='backend/v2/.venv' \
    --exclude='backend/v2/.coverage' \
    --exclude='backend/v2/.mypy_cache' \
    --exclude='backend/v2/.pytest_cache' \
    --exclude='backend/v2/.ruff_cache' \
    --exclude='backend/v2/aria2/runtime' \
    --exclude='backend/v2/static' \
    --exclude='frontend/v2/node_modules' \
    --exclude='frontend/v2/coverage' \
    --exclude='frontend/v2/dist' \
    -cf - backend/v2 frontend/v2 | tar -C "${WORK_DIR}" -xf -

for root_file in Makefile Dockerfile docker-compose.yml .dockerignore pytest.ini README.md; do
    cp "${SOURCE_ROOT}/${root_file}" "${WORK_DIR}/${root_file}"
done

mkdir -p "${WORK_DIR}/scripts"
cp "${SOURCE_ROOT}/scripts/verify-v2-standalone.sh" "${WORK_DIR}/scripts/"
cp "${SOURCE_ROOT}/scripts/watch_task_dirs.sh" "${WORK_DIR}/scripts/"
cp -R "${SOURCE_ROOT}/deploy" "${WORK_DIR}/deploy"
# backend/v2/tests/tools/ 按仓库根相对路径加载 deploy/ 与 tools/ 下的脚本，两者都是 V2 自带的辅助工具
cp -R "${SOURCE_ROOT}/tools" "${WORK_DIR}/tools"
# 架构门禁读取发布工作流，验证发布包是 Compose 构建套件，并核对两个工作流的 checkout 凭据
mkdir -p "${WORK_DIR}/.github/workflows"
cp "${SOURCE_ROOT}/.github/workflows/release.yml" "${WORK_DIR}/.github/workflows/"
cp "${SOURCE_ROOT}/.github/workflows/manual-image-build.yml" "${WORK_DIR}/.github/workflows/"

[[ ! -e "${WORK_DIR}/backend/v1" ]]
[[ ! -e "${WORK_DIR}/frontend/v1" ]]
[[ ! -e "${WORK_DIR}/backend/v2/.venv" ]]
[[ ! -e "${WORK_DIR}/frontend/v2/node_modules" ]]

printf '安装并测试 V2 后端...\n'
(
    cd "${WORK_DIR}/backend/v2"
    uv sync --frozen
    uv run pytest -q
)

printf '安装并测试 V2 前端...\n'
(
    cd "${WORK_DIR}/frontend/v2"
    bun install --frozen-lockfile
    bun run test -- --runInBand
)

printf '构建 V2 前端并部署到 V2 后端...\n'
make -C "${WORK_DIR}" build

read -r GATEWAY_PORT TEST_CREDENTIAL_PEPPER TEST_INITIAL_PASSWORD TEST_ARIA2_SECRET < <(
    python3 - <<'PY'
import secrets
import socket

with socket.socket() as gateway:
    gateway.bind(("127.0.0.1", 0))
    print(
        gateway.getsockname()[1],
        secrets.token_urlsafe(48),
        secrets.token_urlsafe(24),
        secrets.token_urlsafe(32),
    )
PY
)

# 文件正文由 Nginx 代发：验收必须走 Compose 的完整部署，直连应用的 8001 只用于界面与 API 开发。
# 显式提供密钥与初始密码，deploy/nginx/compose.py 不会要求交互终端。
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT}"
export ARIA2DECK_HTTP_PORT="${GATEWAY_PORT}"
export ARIA2DECK_CREDENTIAL_PEPPER="${TEST_CREDENTIAL_PEPPER}"
export ARIA2DECK_INITIAL_ADMIN_PASSWORD="${TEST_INITIAL_PASSWORD}"
export ARIA2DECK_ARIA2_RPC_SECRET="${TEST_ARIA2_SECRET}"
export ARIA2DECK_GATEWAY_PORT="${GATEWAY_PORT}"
export ARIA2DECK_NGINX_TOTAL_CONNECTIONS=101
export ARIA2DECK_NGINX_PER_LINK_CONNECTIONS=7
export ARIA2DECK_NGINX_PER_IP_CONNECTIONS=15
export ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS=0
export ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS=3
export ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS=1

printf '以 Compose 启动完整部署（项目 %s，端口 %s）...\n' "${COMPOSE_PROJECT}" "${GATEWAY_PORT}"
COMPOSE_STARTED=1
if [[ "${ARIA2DECK_VERIFY_HOST_NETWORK:-0}" == "1" ]]; then
    bash "${WORK_DIR}/deploy/nginx/up.sh" "${COMPOSE_FILES[@]}"
else
    bash "${WORK_DIR}/deploy/nginx/up.sh"
fi

# 真实下载源：先在宿主机直接取一次内容作基准，再经被测系统下载并逐字节对照。
# 私网与回环地址会被应用的来源校验拒绝，所以必须用公网 HTTP 源；CI 用环境变量换成 GitHub raw 文件。
VERIFY_SOURCE_URL="${ARIA2DECK_VERIFY_SOURCE_URL:-https://mirrors.tuna.tsinghua.edu.cn/debian/README}"
export VERIFY_SOURCE_URL
export VERIFY_BASE_URL="http://127.0.0.1:${GATEWAY_PORT}"
export VERIFY_WORK_DIR="${WORK_DIR}"

printf '检查 health、首页、登录，并经 Nginx 下载非空文件核对内容...\n'
python3 - <<'PY'
import hashlib
import json
import os
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

base_url = os.environ["VERIFY_BASE_URL"]
source_url = os.environ["VERIFY_SOURCE_URL"]
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "expired"})
DOWNLOAD_TIMEOUT = 180.0


def call(method, path, *, body=None, headers=None, timeout=60):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(f"{base_url}{path}", data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    with urlopen(request, timeout=timeout) as response:
        return response.status, response.headers, response.read()


# 就绪：经 Nginx 入口的健康检查返回 ok，首页返回 SPA 壳。端口可通不算就绪。
for _ in range(60):
    try:
        status, _, payload = call("GET", "/api/health/ready", timeout=5)
        if status == 200 and json.loads(payload) == {"ok": True}:
            break
    except (OSError, ValueError):
        pass
    time.sleep(0.5)
else:
    raise SystemExit("经 Nginx 的健康检查未在 30 秒内就绪")

status, _, payload = call("GET", "/", timeout=5)
assert status == 200, status
html = payload.decode("utf-8")
assert '<html lang="zh-CN">' in html
assert '<div id="root"></div>' in html
assert "/assets/" in html

# 登录：与 infrastructure/security.py 相同的客户端摘要派生。
salt = hashlib.sha256(b"admin").hexdigest().encode("ascii")
password_hash = hashlib.pbkdf2_hmac(
    "sha256", os.environ["ARIA2DECK_INITIAL_ADMIN_PASSWORD"].encode("utf-8"), salt, 10_000
).hex()
status, headers, payload = call(
    "POST", "/api/v2/auth/login", body={"username": "admin", "password": password_hash}
)
assert status == 200, (status, payload)
user = json.loads(payload)
assert user["is_admin"] is True
assert user["is_initial_password"] is True
jar = SimpleCookie()
jar.load(headers.get("Set-Cookie", ""))
cookie = next((f"{name}={morsel.value}" for name, morsel in jar.items()), "")
assert cookie, "登录响应没有下发会话 Cookie"
auth = {"Cookie": cookie}

# 基准内容直接来自源站，不经过被测系统。
with urlopen(source_url, timeout=60) as response:
    expected = response.read()
assert expected, "源文件为空，无法作为非空下载基准"
expected_digest = hashlib.sha256(expected).hexdigest()

status, _, payload = call("POST", "/api/v2/tasks", body={"tasks": [{"uri": source_url}]}, headers=auth)
assert status == 200, (status, payload)
items = json.loads(payload)["items"]
assert items and items[0]["accepted"], payload
task_id = int(items[0]["task"]["id"])

deadline = time.monotonic() + DOWNLOAD_TIMEOUT
final = None
while time.monotonic() < deadline:
    status, _, payload = call("GET", "/api/v2/tasks?page=1&page_size=100", headers=auth)
    assert status == 200, status
    final = next((item for item in json.loads(payload)["items"] if item["id"] == task_id), None)
    if final is not None and final["status"] in TERMINAL_STATUSES:
        break
    time.sleep(0.5)
if final is None or final["status"] != "completed":
    raise SystemExit(
        f"下载任务未完成：status={final and final['status']} "
        f"error_code={final and final['error_code']} error_message={final and final['error_message']}"
    )

file_name = urlsplit(source_url).path.rsplit("/", 1)[-1]
status, _, payload = call("GET", "/api/v2/files?page=1&page_size=100", headers=auth)
assert status == 200, status
match = next((item for item in json.loads(payload)["items"] if item["display_name"] == file_name), None)
assert match is not None, f"文件列表里没有 {file_name}"

status, _, payload = call(
    "POST", "/api/v2/files/download-links", body={"entries": [{"file_id": match["id"]}]}, headers=auth
)
assert status == 200, (status, payload)
link = json.loads(payload)["links"][0]
assert link.get("url"), link
download_url = link["url"]
assert download_url.startswith("/api/v2/dl/"), download_url

# 下载链接 token 即凭证，不带 Cookie；正文与文件头由 Nginx 生成。
status, headers, body = call("GET", download_url, timeout=120)
assert status == 200, status
assert int(headers["Content-Length"]) == len(expected), headers["Content-Length"]
assert hashlib.sha256(body).hexdigest() == expected_digest, "下载内容与源站不一致"
assert f"attachment" in headers.get("Content-Disposition", ""), headers.get("Content-Disposition")

status, _, payload = call(
    "POST", "/api/v2/shares", body={"user_file_id": match["id"]}, headers=auth
)
assert status == 201, (status, payload)
share = json.loads(payload)
public_download_path = f"/api/s/{share['code']}/download"
Path(os.environ["VERIFY_WORK_DIR"], "public-download-path").write_text(
    public_download_path, encoding="utf-8"
)

status, headers, body = call("GET", download_url, headers={"Range": "bytes=0-15"}, timeout=60)
assert status == 206, status
assert body == expected[:16], body
assert headers["Content-Range"] == f"bytes 0-15/{len(expected)}", headers["Content-Range"]

status, headers, body = call("HEAD", download_url, timeout=60)
assert status == 200, status
assert body == b"", body
assert int(headers["Content-Length"]) == len(expected), headers["Content-Length"]

print(f"下载核对通过：{len(expected)} 字节，SHA-256 {expected_digest[:12]}，Range 与 HEAD 契约一致")
PY

wait_ready() {
    python3 - <<'PY'
import json
import os
import time
from urllib.request import urlopen

for _ in range(120):
    try:
        with urlopen(f"{os.environ['VERIFY_BASE_URL']}/api/health/ready", timeout=5) as response:
            if response.status == 200 and json.loads(response.read()) == {"ok": True}:
                break
    except (OSError, ValueError):
        pass
    time.sleep(0.5)
else:
    raise SystemExit("完整部署未在 60 秒内恢复就绪")
PY
}

check_connection_limits() {
    local phase="$1"
    wait_ready
    standalone_compose exec -T app .venv/bin/python -c \
        'import json,sqlite3;c=sqlite3.connect("file:/app/backend/data/v2.db?mode=ro",uri=True);r=c.execute("SELECT download_connection_limits_json, updated_at_ms FROM app_settings WHERE id=1").fetchone();print(json.dumps({"download_connection_limits":json.loads(r[0]),"updated_at_ms":r[1]},sort_keys=True,separators=(",",":")))' \
        > "${WORK_DIR}/${phase}-settings.json"
    standalone_compose exec -T gateway cat /etc/nginx/aria2deck/download-locations.conf \
        > "${WORK_DIR}/${phase}-locations.conf"
    VERIFY_PHASE="${phase}" VERIFY_PUBLIC_DOWNLOAD_PATH="${PUBLIC_DOWNLOAD_PATH}" python3 - <<'PY'
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

phase = os.environ["VERIFY_PHASE"]
work_dir = Path(os.environ["VERIFY_WORK_DIR"])
settings = json.loads((work_dir / f"{phase}-settings.json").read_text(encoding="utf-8"))
locations = (work_dir / f"{phase}-locations.conf").read_text(encoding="utf-8")
stored_limits = settings["download_connection_limits"]
zones = {
    "total_connections": ("download_total", 2),
    "per_link_connections": ("download_user", 1),
    "per_ip_connections": ("download_ip", 1),
    "anonymous_per_ip_connections": ("anonymous_ip", 1),
    "anonymous_per_file_connections": ("anonymous_file", 1),
}
assert set(stored_limits) == {*zones, "anonymous_total_connections"}, stored_limits
actual = {}
for key, (zone, expected_count) in zones.items():
    values = re.findall(rf"limit_conn {zone} ([0-9]+);", locations)
    assert len(values) in {0, expected_count}, (phase, key, values)
    assert len(set(values)) <= 1, (phase, key, values)
    actual[key] = int(values[0]) if values else 0
if "return 429;" in locations:
    assert locations.count("return 429;") == 1
    assert "limit_conn anonymous_total " not in locations
    actual["anonymous_total_connections"] = 0
else:
    values = re.findall(r"limit_conn anonymous_total ([0-9]+);", locations)
    assert len(values) == 1, (phase, values)
    actual["anonymous_total_connections"] = int(values[0])
assert actual == stored_limits, (phase, actual, stored_limits)

try:
    with urlopen(
        Request(f"{os.environ['VERIFY_BASE_URL']}{os.environ['VERIFY_PUBLIC_DOWNLOAD_PATH']}"),
        timeout=30,
    ) as response:
        status = response.status
        payload = response.read()
except HTTPError as error:
    status = error.code
    payload = error.read()
assert status == 429, (phase, status, payload)
assert json.loads(payload) == {
    "error": {"code": "rate_limited", "message": "下载连接数已达上限，请稍后再试"}
}, payload
print(
    f"phase={phase} limits={json.dumps(actual, sort_keys=True, separators=(',', ':'))} "
    f"updated_at_ms={settings['updated_at_ms']} "
    f"config_sha256={hashlib.sha256(locations.encode()).hexdigest()}"
)
print(f"phase={phase} anonymous_download status={status}")
PY
}

PUBLIC_DOWNLOAD_PATH="$(<"${WORK_DIR}/public-download-path")"
check_connection_limits initial

printf '按 app→gateway 顺序重跑共享配置生成并验证匿名 429...\n'
standalone_compose exec -T gateway /bin/sh /docker-entrypoint.d/40-aria2deck-gateway.sh
standalone_compose exec -T gateway nginx -s reload
check_connection_limits app_gateway

printf '按 gateway→app 顺序重启应用并验证匿名 429...\n'
standalone_compose restart app
check_connection_limits gateway_app

python3 - <<'PY'
import os
from pathlib import Path

work_dir = Path(os.environ["VERIFY_WORK_DIR"])
assert (work_dir / "app_gateway-settings.json").read_bytes() == (
    work_dir / "gateway_app-settings.json"
).read_bytes()
assert (work_dir / "app_gateway-locations.conf").read_bytes() == (
    work_dir / "gateway_app-locations.conf"
).read_bytes()
print("startup_order=consistent")
PY

printf '用不同环境值重建 gateway 与 app，验证已有库设置优先...\n'
export ARIA2DECK_NGINX_TOTAL_CONNECTIONS=202
export ARIA2DECK_NGINX_PER_LINK_CONNECTIONS=9
export ARIA2DECK_NGINX_PER_IP_CONNECTIONS=18
export ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS=2
export ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS=5
export ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS=2
standalone_compose up -d --wait --no-build --force-recreate gateway app
check_connection_limits existing_restart

python3 - <<'PY'
import os
from pathlib import Path

work_dir = Path(os.environ["VERIFY_WORK_DIR"])
assert (work_dir / "initial-settings.json").read_bytes() == (
    work_dir / "existing_restart-settings.json"
).read_bytes()
assert (work_dir / "initial-locations.conf").read_bytes() == (
    work_dir / "existing_restart-locations.conf"
).read_bytes()
print("existing_settings=unchanged")
print("environment_override_count=0")
PY

printf '独立验收通过：真实下载、匿名 429、配置生成顺序互换与已有库重启均符合预期。\n'
