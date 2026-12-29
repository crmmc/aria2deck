from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess  # noqa: S404  # 固定当前 Python 可执行文件，仅用于隔离启动测试
import sys
import tomllib
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parents[1]
FRONTEND_ROOT = REPO_ROOT / "frontend" / "v2"


def _is_forbidden_module(module: str) -> bool:
    normalized = module.replace("\\", "/").strip(".")
    segments = set(normalized.split("/"))
    dotted = normalized.replace("/", ".")
    return (
        "v1" in segments
        or "v1" in dotted.split(".")
        or dotted == "app"
        or dotted.startswith("app.")
    )


def _runtime_files() -> list[Path]:
    backend_files = list((BACKEND_ROOT / "src").rglob("*.py"))
    frontend_files = [
        path
        for extension in ("*.ts", "*.tsx", "*.js", "*.css")
        for path in (FRONTEND_ROOT / "src").rglob(extension)
    ]
    config_files = [
        BACKEND_ROOT / "pyproject.toml",
        FRONTEND_ROOT / "package.json",
        FRONTEND_ROOT / "tsconfig.json",
        FRONTEND_ROOT / "vite.config.ts",
        FRONTEND_ROOT / "jest.config.cjs",
        FRONTEND_ROOT / "eslint.config.js",
    ]
    return [*backend_files, *frontend_files, *config_files]


def test_python_static_and_dynamic_imports_do_not_use_v1() -> None:
    violations: list[str] = []
    for path in (BACKEND_ROOT / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                modules = [node.module]
            elif isinstance(node, ast.Call) and node.args:
                is_dynamic_import = (
                    isinstance(node.func, ast.Name) and node.func.id == "__import__"
                ) or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                )
                if is_dynamic_import and isinstance(node.args[0], ast.Constant):
                    value = node.args[0].value
                    if isinstance(value, str):
                        modules = [value]
            for module in modules:
                if _is_forbidden_module(module):
                    violations.append(f"{path}:{node.lineno}:{module}")
    assert violations == []


def test_frontend_imports_and_aliases_do_not_use_v1() -> None:
    import_pattern = re.compile(
        r"(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)[\"']([^\"']+)[\"']"
    )
    for path in (FRONTEND_ROOT / "src").rglob("*"):
        if path.suffix not in {".ts", ".tsx", ".js"}:
            continue
        for module in import_pattern.findall(path.read_text(encoding="utf-8")):
            assert not _is_forbidden_module(module), f"{path}: {module}"

    tsconfig = json.loads((FRONTEND_ROOT / "tsconfig.json").read_text(encoding="utf-8"))
    aliases = tsconfig["compilerOptions"]["paths"]
    assert all(not _is_forbidden_module(target) for values in aliases.values() for target in values)


def test_runtime_and_project_configs_have_no_archive_path_reference() -> None:
    archive_token = re.compile(r"(?<![a-z0-9])v1(?![a-z0-9])", re.IGNORECASE)
    violations = [
        str(path)
        for path in _runtime_files()
        # BitTorrent v1 的资源键前缀 bt:v1:<hash>、函数名 bt_v1_* 与文档术语 BT v1（B3），
        # 都是 BT 协议版本，不是归档 V1 实现的引用；其余独立 v1 仍照常检出。
        if archive_token.search(
            path.read_text(encoding="utf-8")
            .replace("bt:v1:", "bt:")
            .replace("bt_v1", "bt")
            .replace("BT v1", "BT")
        )
    ]
    assert violations == []


def test_active_build_and_release_entries_only_use_v2() -> None:
    active_files = [
        REPO_ROOT / "Makefile",
        REPO_ROOT / "Dockerfile",
        REPO_ROOT / "docker-compose.yml",
        *(REPO_ROOT / ".github" / "workflows").glob("*.yml"),
    ]
    forbidden = (
        "backend/app",
        "backend/tests",
        "backend/v1",
        "frontend/app",
        "frontend/components",
        "frontend/__tests__",
        "frontend/v1",
        "frontend/out",
        "app.main:app",
        "NEXT_PUBLIC",
    )
    violations = [
        f"{path}:{token}"
        for path in active_files
        for token in forbidden
        if token in path.read_text(encoding="utf-8")
    ]
    assert violations == []


def test_legacy_external_download_data_plane_stays_removed() -> None:
    forbidden = (
        "aiohttp.web",
        "aiohttp_downloads",
        "LeaseStreamingResponse",
        "LeaseSendfileResponse",
        "ReadLeaseManager",
        "download_data_host",
        "8002",
    )
    paths = [
        *list((BACKEND_ROOT / "src").rglob("*.py")),
        REPO_ROOT / "docker-compose.yml",
    ]
    violations = [
        f"{path}:{token}"
        for path in paths
        for token in forbidden
        if token in path.read_text(encoding="utf-8")
    ]
    assert violations == []
    assert "X-Accel-Redirect" in (
        BACKEND_ROOT / "src" / "aria2deck" / "api" / "download_headers.py"
    ).read_text(encoding="utf-8")
    assert "location /_aria2deck_content/" in (
        REPO_ROOT / "deploy" / "nginx" / "templates" / "locations" / "aria2deck-locations.conf.template"
    ).read_text(encoding="utf-8")


def test_nginx_preserves_request_body_and_file_error_contracts() -> None:
    proxy = (
        REPO_ROOT / "deploy" / "nginx" / "templates" / "locations" / "proxy.conf.template"
    ).read_text(encoding="utf-8")
    nginx = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    locations = (
        REPO_ROOT / "deploy" / "nginx" / "templates" / "locations" / "aria2deck-locations.conf.template"
    ).read_text(encoding="utf-8")

    assert "client_max_body_size 16m;" in proxy
    assert "error_page" not in proxy
    assert "error_page 413 = @request_too_large;" in nginx
    assert "error_page 429 = @download_limited;" in nginx
    assert "error_page 413" not in locations
    assert '"code":"task_too_large"' in locations
    assert "请求体过大，最大支持 16 MiB" in locations
    assert "error_page 500 = @content_internal_error;" in locations
    assert '"code":"internal_error"' in locations


def test_proxy_forwards_original_host_and_whitelists_forwarded_proto() -> None:
    """WebSocket 同源判断依赖代理头：Host 必须带浏览器实际端口，XFP 只透传 http/https，其他值回退本层协议。"""
    proxy = (
        REPO_ROOT / "deploy" / "nginx" / "templates" / "locations" / "proxy.conf.template"
    ).read_text(encoding="utf-8")
    assert "proxy_set_header Host $http_host;" in proxy
    assert "proxy_set_header Host $host;" not in proxy
    assert "proxy_set_header X-Forwarded-Proto $aria2deck_forwarded_proto;" in proxy
    assert "proxy_set_header X-Forwarded-Proto $scheme;" not in proxy
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in proxy
    assert "proxy_set_header Upgrade $http_upgrade;" in proxy
    assert "proxy_set_header Connection $connection_upgrade;" in proxy

    nginx = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    forwarded_proto = nginx.split("map $http_x_forwarded_proto $aria2deck_forwarded_proto {", 1)
    assert len(forwarded_proto) == 2
    body, rest = forwarded_proto[1].split("}", 1)
    assert [line.strip() for line in body.strip().splitlines()] == [
        "default $scheme;",
        "http http;",
        "https https;",
    ]
    # map 必须先于 conf.d 的 server 块定义，否则 include 时变量不存在
    assert "include /etc/nginx/conf.d/*.conf;" in rest


def _gateway_service(compose: str) -> str:
    return compose.split("\n  gateway:\n", 1)[1].split("\n  app:\n", 1)[0]


def _gateway_published_ports(compose: str) -> list[str]:
    block = _gateway_service(compose).split("\n    ports:\n", 1)[1]
    block = block.split("\n    healthcheck:", 1)[0]
    return [
        line.strip().removeprefix("- ").strip('"')
        for line in block.splitlines()
        if line.strip()
    ]


def test_https_entry_serves_http3_alongside_http2_on_same_port() -> None:
    https_template = (
        REPO_ROOT / "deploy" / "nginx" / "templates" / "https.conf.template"
    ).read_text(encoding="utf-8")
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    host_compose = (
        REPO_ROOT / "deploy" / "nginx" / "host-network.compose.yaml"
    ).read_text(encoding="utf-8")
    port = "${ARIA2DECK_LISTEN_PORT}"

    assert f"listen {port} ssl;" in https_template
    assert f"listen {port} quic reuseport;" in https_template
    assert "http2 on;" in https_template
    alt_svc = f'''add_header Alt-Svc 'h3=":{port}"; ma=86400' always;'''
    assert alt_svc in https_template
    assert "ssl_early_data" not in https_template

    gateway = _gateway_service(compose)
    image_digest = "sha256:caf4e1e032a20f9c3c5e28fc7f25ffd768ad8677b4975c54193075997b3a97e3"
    # 网关镜像由 deploy/nginx/Dockerfile 基于固定版本构建（非 root 运行），Compose 只指向该构建
    gateway_dockerfile = (REPO_ROOT / "deploy" / "nginx" / "Dockerfile").read_text()
    assert f"FROM nginx:1.30.7-alpine@{image_digest}\n" in gateway_dockerfile
    assert "    build:\n      context: .\n      dockerfile: deploy/nginx/Dockerfile\n" in gateway
    listen_port_source = re.search(r"^      ARIA2DECK_LISTEN_PORT: (.+)$", gateway, re.MULTILINE)
    assert listen_port_source is not None
    assert listen_port_source.group(1) == '"${ARIA2DECK_GATEWAY_PORT:-80}"'

    published = _gateway_published_ports(compose)
    tcp_ports = [entry for entry in published if not entry.endswith("/udp")]
    udp_ports = [entry for entry in published if entry.endswith("/udp")]
    assert len(tcp_ports) == 1
    assert len(udp_ports) == 1
    assert udp_ports[0].removesuffix("/udp") == tcp_ports[0]
    assert "${ARIA2DECK_GATEWAY_PORT:-80}" in tcp_ports[0]

    gateway_override = host_compose.split("\n  gateway:\n", 1)[1].split("\n  app:\n", 1)[0]
    assert "    network_mode: host" in gateway_override
    assert "    ports: !reset []" in gateway_override


def test_gateway_healthcheck_probes_slowly_once_steady() -> None:
    """稳态每 30 秒探测一次，nginx 不再每 2 秒做一次 TLS 握手；启动期仍每 2 秒探测，`--wait` 不变慢。"""
    gateway = _gateway_service((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    healthcheck = gateway.split("    healthcheck:\n", 1)[1].split("    logging:\n", 1)[0]
    assert "      interval: 30s\n" in healthcheck
    assert "      timeout: 5s\n" in healthcheck
    assert "      retries: 3\n" in healthcheck
    assert "      start_period: 30s\n" in healthcheck
    assert "      start_interval: 2s\n" in healthcheck


def test_aria2_stays_unprivileged_and_keeps_legacy_download_mount() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "  aria2-init:" in compose
    init = compose.split("  aria2-init:\n", 1)[1].split("\n  aria2:\n", 1)[0]
    assert "    tmpfs:\n      - /config\n      - /downloads" in init
    assert "      - PUID=1000" in compose
    assert "      - PGID=1000" in compose
    assert "      - PUID=0" not in compose
    assert "      - PGID=0" not in compose
    assert "      - ./data/downloads:/app/backend/downloads" in compose
    assert "      - ./data/downloads:/downloads" in compose


@pytest.mark.parametrize(
    ("rpc_listen_all", "extra_arguments"),
    [
        pytest.param(None, [], id="unset"),
        pytest.param("", [], id="empty"),
        pytest.param("true", [], id="true"),
        pytest.param("FALSE", [], id="custom-non-false"),
        pytest.param("false", ["--rpc-listen-all=false"], id="exact-false"),
    ],
)
def test_deploy_aria2_rpc_listen_all_switch(
    tmp_path: Path, rpc_listen_all: str | None, extra_arguments: list[str]
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_s6 = fake_bin / "s6-setuidgid"
    fake_s6.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = \"p3terx\" ] || exit 64\n"
        "shift\n"
        "exec \"$@\"\n",
        encoding="utf-8",
    )
    fake_s6.chmod(0o700)
    arguments_file = tmp_path / "aria2-arguments.txt"
    fake_aria2 = fake_bin / "aria2c"
    fake_aria2.write_text(
        "#!/bin/sh\n" "printf '%s\\n' \"$@\" > \"${ARIA2_ARGS_FILE}\"\n",
        encoding="utf-8",
    )
    fake_aria2.chmod(0o700)
    environment = os.environ.copy()
    environment.update(
        {
            "ARIA2_ARGS_FILE": str(arguments_file),
            "PATH": f"{fake_bin}:{environment['PATH']}",
        }
    )
    environment.pop("RPC_LISTEN_ALL", None)
    if rpc_listen_all is not None:
        environment["RPC_LISTEN_ALL"] = rpc_listen_all

    result = subprocess.run(  # noqa: S603  # 固定部署脚本，fake aria2c 只记录位置参数
        ["/bin/sh", str(REPO_ROOT / "deploy" / "aria2" / "run")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    arguments = arguments_file.read_text(encoding="utf-8").splitlines()
    assert arguments == [
        "--conf-path=/config/aria2.conf",
        "--console-log-level=warn",
        "--enable-color=false",
        "--summary-interval=0",
        "--download-result=hide",
        *extra_arguments,
    ]


def test_host_network_aria2_rpc_listen_all_environment() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    host_compose = (
        REPO_ROOT / "deploy" / "nginx" / "host-network.compose.yaml"
    ).read_text(encoding="utf-8")
    app_override = host_compose.split("\n  app:\n", 1)[1].split("\n  aria2:\n", 1)[0]
    aria2_override = host_compose.split("\n  aria2:\n", 1)[1]

    assert '      RPC_LISTEN_ALL: "false"\n' in aria2_override
    assert "RPC_LISTEN_ALL" not in compose
    assert '      ARIA2DECK_ARIA2_RPC_URL: "http://127.0.0.1:6800/jsonrpc"\n' in app_override
    assert "      - ARIA2DECK_ARIA2_RPC_URL=http://aria2:6800/jsonrpc\n" in compose


def test_application_and_gateway_share_non_root_uid_without_kill() -> None:
    """应用与网关同 UID/GID 1000：同 UID 的 SIGHUP 保持热重载，不授予 CAP_KILL，root 只出现在一次性初始化。"""
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    engine, services = compose.split("\n  gateway:\n")
    gateway, app = services.split("\n  app:\n")

    for name, block in (("gateway", gateway), ("app", app)):
        assert '    user: "1000:1000"\n' in block, name
        assert "    cap_drop:\n      - ALL\n" in block, name
        assert "KILL" not in block, name
    assert "    cap_add:\n      - NET_BIND_SERVICE\n" in gateway
    assert "cap_add" not in app
    assert "    pid: service:gateway\n" in app
    assert "    network_mode: service:gateway\n" in app

    assert '    user: "0:0"\n' in engine
    assert '    restart: "no"\n' in engine
    assert "KILL" not in engine
    # 一次性所有权迁移：应用数据、网关共享配置与网关日志目录在非 root 写入前归 1000
    assert (
        "chown -R 1000:1000 /app/backend/data /etc/nginx/aria2deck /var/log/monitoring/nginx\n"
        in engine
    )
    for mount in (
        "./data/app:/app/backend/data",
        "gateway-config:/etc/nginx/aria2deck",
        "./data/logs/nginx:/var/log/monitoring/nginx",
    ):
        assert f"      - {mount}\n" in engine
    # 网关的 chmod 依赖迁移完成，必须等初始化服务成功退出
    assert "    depends_on:\n      aria2-init:\n        condition: service_completed_successfully\n" in gateway

    for dockerfile in (REPO_ROOT / "Dockerfile", REPO_ROOT / "deploy" / "nginx" / "Dockerfile"):
        assert "USER 1000:1000\n" in dockerfile.read_text(encoding="utf-8"), dockerfile
    assert "COPY --chown=1000:1000 backend/v2/src ./src/\n" in (REPO_ROOT / "Dockerfile").read_text()
    assert "HOME=/tmp" in (REPO_ROOT / "Dockerfile").read_text()

    nginx = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert "user nginx;" not in nginx
    assert all(not line.startswith("user ") for line in nginx.splitlines())
    entrypoint = (REPO_ROOT / "deploy" / "nginx" / "40-aria2deck-gateway.sh").read_text(
        encoding="utf-8"
    )
    assert "su -s" not in entrypoint
    assert "syslogd" not in entrypoint


def test_monitor_log_rotation_does_not_need_dev_log() -> None:
    """busybox syslogd 必须绑定 /dev/log，非 root 网关改为 Nginx 直写文件 + logrotate 轮转。"""
    nginx = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert "/dev/log" not in nginx
    assert "access_log /var/log/monitoring/nginx/current monitor if=$monitor_error;" in nginx

    rotate = (REPO_ROOT / "deploy" / "nginx" / "logrotate.conf").read_text(encoding="utf-8")
    block = rotate.split("/var/log/monitoring/nginx/current {", 1)[1]
    # rotate 3 的稳态是 current.0、current.1、current.2 三份归档，与 monitoring_logs._filenames 对 nginx 源的枚举一致
    for directive in ("size 10M", "start 0", "rotate 3", "copytruncate", "missingok"):
        assert f"    {directive}\n" in block, directive

    entrypoint = (REPO_ROOT / "deploy" / "nginx" / "40-aria2deck-gateway.sh").read_text(
        encoding="utf-8"
    )
    assert "/usr/sbin/logrotate -s /tmp/logrotate.status /etc/logrotate.d/monitoring.conf" in entrypoint
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    gateway = _gateway_service(compose)
    assert "      - ./deploy/nginx/logrotate.conf:/etc/logrotate.d/monitoring.conf:ro\n" in gateway
    gateway_dockerfile = (REPO_ROOT / "deploy" / "nginx" / "Dockerfile").read_text()
    assert "apk add --no-cache logrotate" in gateway_dockerfile


def test_monitoring_log_mounts_isolate_writers_and_limit_gateway_fields() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    engine, services = compose.split("\n  gateway:\n")
    gateway, app = services.split("\n  app:\n")
    assert 'entrypoint: ["/bin/sh", "-ec"]' in engine
    for source, writer in (("aria2", engine), ("nginx", gateway)):
        mount = f"./data/logs/{source}:/var/log/monitoring/{source}"
        assert f"{mount}\n" in writer
        assert f"{mount}:ro\n" in app
    assert "docker.sock" not in compose
    nginx = (REPO_ROOT / "deploy/nginx/nginx.conf").read_text(encoding="utf-8")
    assert "monitor if=$monitor_error;" in nginx
    assert nginx.split("log_format monitor ", 1)[1].split(";", 1)[0] == (
        "'$time_iso8601 status=$status duration=$request_time method=$request_method'"
    )


def test_package_discovery_and_test_collection_are_scoped_to_v2() -> None:
    config = tomllib.loads((BACKEND_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/aria2deck"
    ]
    assert config["tool"]["pytest"]["ini_options"]["testpaths"] == ["tests"]
    assert not (REPO_ROOT / "pyproject.toml").exists()
    root_pytest = (REPO_ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "testpaths = backend/v2/tests" in root_pytest
    assert "norecursedirs" in root_pytest
    assert "backend/v1" not in root_pytest

    package = json.loads((FRONTEND_ROOT / "package.json").read_text(encoding="utf-8"))
    dependencies = {**package["dependencies"], **package["devDependencies"]}
    assert "next" not in dependencies
    jest_config = (FRONTEND_ROOT / "jest.config.cjs").read_text(encoding="utf-8")
    assert "roots: ['<rootDir>/tests']" in jest_config


def test_docker_context_excludes_runtime_data_and_tests() -> None:
    ignored = set((REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    assert {
        "backend/data",
        "backend/downloads",
        "backend/v2/aria2/runtime",
        "backend/v2/tests",
        "frontend/v2/tests",
    } <= ignored



def _matches_dockerignore_rule(path: str, rule: str) -> bool:
    rule = rule.strip("/")
    prefix = ""
    if rule.startswith("**/"):
        prefix = "(?:.*/)?"
        rule = rule[3:]
    expression = prefix + re.escape(rule).replace(r"\*", "[^/]*")
    parts = path.split("/")
    candidates = ("/".join(parts[:end]) for end in range(1, len(parts) + 1))
    return any(re.fullmatch(expression, candidate) for candidate in candidates)


def _is_dockerignored(path: str) -> bool:
    ignored = False
    rules = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for raw_rule in rules:
        rule = raw_rule.strip()
        if not rule or rule.startswith("#"):
            continue
        negated = rule.startswith("!")
        if negated:
            rule = rule[1:]
        if _matches_dockerignore_rule(path, rule):
            ignored = not negated
    return ignored


def test_compose_uses_project_scoped_container_names_and_service_commands() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*container_name:", compose, re.MULTILINE) is None

    tools_readme = (REPO_ROOT / "tools" / "README.md").read_text(encoding="utf-8")
    assert "docker compose exec -it app" in tools_readme
    assert "docker compose cp tools/scan_unmanaged_download_dir.py app:/tmp/" in tools_readme
    assert "docker exec" not in tools_readme
    assert "<container>" not in tools_readme


@pytest.mark.parametrize(
    "path",
    [
        ".venv/bin/python",
        "backend/v2/.venv/bin/python",
        "frontend/v2/node_modules/react/index.js",
        "frontend/v2/tests/helper/node_modules/fake/index.js",
        "aria2.log",
        "backend/v2/aria2/runtime/aria2.log",
        "backend/v2/aria2/runtime/aria2.session",
        "data/app/v2.db",
        "data/downloads/file.bin",
        "e2e_test_temp/output.bin",
        ".worktrees/feature/output.bin",
        "docs/screenshots/tasks.png",
        "demo/output.bin",
        "goods/output.bin",
        "frontend/prototype/index.html",
    ],
)
def test_docker_context_excludes_concrete_runtime_paths(path: str) -> None:
    assert _is_dockerignored(path)


@pytest.mark.parametrize(
    "path",
    [
        "backend/v2/aria2/start.sh",
        "backend/v2/pyproject.toml",
        "backend/v2/src/aria2deck/main.py",
        "backend/v2/uv.lock",
        "frontend/v2/bun.lock",
        "frontend/v2/package.json",
        "frontend/v2/src/main.tsx",
    ],
)
def test_docker_context_keeps_concrete_v2_inputs(path: str) -> None:
    assert not _is_dockerignored(path)


def test_docker_context_keeps_every_dockerfile_copy_source() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    copy_lines = re.findall(r"^COPY (?!--from)(.+?) \S+\s*$", dockerfile, re.MULTILINE)
    copied = {
        source.rstrip("/")
        for line in copy_lines
        for source in line.split()
        if not source.startswith("--")
    }
    assert copied
    assert all(not _is_dockerignored(source) for source in copied)


def test_v2_aria2_script_runs_in_foreground_with_scoped_paths(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    arguments_file = tmp_path / "arguments.txt"
    fake_aria2 = fake_bin / "aria2c"
    fake_aria2.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$@\" > \"${ARIA2_ARGS_FILE}\"\n",
        encoding="utf-8",
    )
    fake_aria2.chmod(0o700)
    download_dir = tmp_path / "downloads"
    runtime_dir = tmp_path / "runtime"
    rpc_secret = "-".join(("test", "y1", "mpzw9", "fkl", "olqfhk"))
    environment = os.environ.copy()
    environment.update(
        {
            "ARIA2DECK_ARIA2_RUNTIME_DIR": str(runtime_dir),
            "ARIA2DECK_ARIA2_RPC_PORT": "6899",
            "ARIA2DECK_ARIA2_RPC_SECRET": rpc_secret,
            "ARIA2DECK_DOWNLOAD_DIR": str(download_dir),
            "ARIA2_ARGS_FILE": str(arguments_file),
            "PATH": f"{fake_bin}:{environment['PATH']}",
        }
    )

    result = subprocess.run(  # noqa: S603  # 固定调用 V2 脚本，fake aria2c 不执行下载
        ["/bin/bash", str(BACKEND_ROOT / "aria2" / "start.sh")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    arguments = arguments_file.read_text(encoding="utf-8").splitlines()
    assert "--enable-rpc=true" in arguments
    assert "--rpc-listen-all=false" in arguments
    assert "--rpc-listen-port=6899" in arguments
    assert f"--dir={download_dir}" in arguments
    assert f"--log={runtime_dir / 'aria2.log'}" in arguments
    assert f"--dht-file-path={runtime_dir / 'DHT.dat'}" in arguments
    assert (runtime_dir / "aria2.session").is_file()

    runtime_config = runtime_dir / "aria2.conf"
    conf_arguments = [argument for argument in arguments if argument.startswith("--conf-path=")]
    assert conf_arguments == [f"--conf-path={runtime_config}"]
    assert not any(rpc_secret in argument for argument in arguments)
    assert not any(argument.startswith("--rpc-secret=") for argument in arguments)
    assert stat.S_IMODE(runtime_config.stat().st_mode) == 0o600
    assert hashlib.sha256(runtime_config.read_bytes()).digest() == hashlib.sha256(
        f"rpc-secret={rpc_secret}\n".encode()
    ).digest()


def test_v2_aria2_script_requires_secret_before_creating_directories(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_aria2 = fake_bin / "aria2c"
    fake_aria2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_aria2.chmod(0o700)
    download_dir = tmp_path / "downloads"
    runtime_dir = tmp_path / "runtime"
    environment = os.environ.copy()
    environment.update(
        {
            "ARIA2DECK_ARIA2_RUNTIME_DIR": str(runtime_dir),
            "ARIA2DECK_DOWNLOAD_DIR": str(download_dir),
            "PATH": f"{fake_bin}:{environment['PATH']}",
        }
    )
    environment.pop("ARIA2DECK_ARIA2_RPC_SECRET", None)

    result = subprocess.run(  # noqa: S603  # 固定调用 V2 脚本，fake aria2c 不执行下载
        ["/bin/bash", str(BACKEND_ROOT / "aria2" / "start.sh")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "ARIA2DECK_ARIA2_RPC_SECRET" in result.stderr
    assert "未设置" in result.stderr
    assert not download_dir.exists()
    assert not runtime_dir.exists()


def test_v2_aria2_script_reports_missing_binary(tmp_path: Path) -> None:
    environment = os.environ.copy()
    environment["PATH"] = str(tmp_path)

    result = subprocess.run(  # noqa: S603  # 固定调用 V2 脚本并隔离 PATH
        ["/bin/bash", str(BACKEND_ROOT / "aria2" / "start.sh")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "aria2c 未安装" in result.stderr


def test_application_boots_with_legacy_imports_blocked(tmp_path: Path) -> None:
    program = """
import builtins

original_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    if name == "app" or name.startswith(("app.", "v1", "backend.v1")):
        raise AssertionError(f"forbidden legacy import: {name}")
    return original_import(name, *args, **kwargs)

builtins.__import__ = guarded_import
from fastapi.testclient import TestClient
from aria2deck.bootstrap import create_app

with TestClient(create_app()) as client:
    response = client.get("/api/health/ready")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
"""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(BACKEND_ROOT / "src")
    environment["ARIA2DECK_DEBUG"] = "true"
    environment["ARIA2DECK_DATABASE_PATH"] = str(tmp_path / "v2.db")
    environment["ARIA2DECK_DOWNLOAD_DIR"] = str(tmp_path / "downloads")
    environment["ARIA2DECK_STATIC_DIR"] = str(tmp_path / "static")
    result = subprocess.run(  # noqa: S603  # 参数固定，无 shell 或外部输入
        [sys.executable, "-c", program],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_dev_backend_target_explicitly_enables_debug_configuration() -> None:
    makefile = (REPO_ROOT / "Makefile").read_text()
    target = makefile.split("dev-back:\n", 1)[1].split("\n\n", 1)[0]
    assert "cd $(BACKEND_DIR) && ARIA2DECK_DEBUG=true uv run uvicorn" in target


@pytest.mark.parametrize("target", ["run", "dev-back"])
@pytest.mark.parametrize(
    ("configured_host", "expected_host"),
    [(None, "127.0.0.1"), ("0.0.0.0", "0.0.0.0")],  # noqa: S104  # 验证显式开放局域网调试
    ids=["default-loopback", "explicit-lan"],
)
def test_dev_backend_targets_use_configurable_host(
    target: str, configured_host: str | None, expected_host: str
) -> None:
    environment = os.environ.copy()
    environment.pop("ARIA2DECK_DEV_HOST", None)
    if configured_host is not None:
        environment["ARIA2DECK_DEV_HOST"] = configured_host

    make_executable = shutil.which("make")
    assert make_executable is not None
    result = subprocess.run(  # noqa: S603  # 固定 Make 目标，-n 只打印命令
        [make_executable, "-n", target],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"--host {expected_host} " in result.stdout


def test_readme_documents_explicit_lan_development_host() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "make dev-back ARIA2DECK_DEV_HOST=0.0.0.0" in readme
    assert "make run ARIA2DECK_DEV_HOST=0.0.0.0" in readme


def test_readme_describes_only_v2_source_directories() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "代码位于 `backend/v2`（后端）与 `frontend/v2`（前端），仓库仅保留 V2。" in readme
    assert "v1 目录是旧版实现" not in readme


def test_ops_documentation_uses_application_download_dir() -> None:
    tools_readme = (REPO_ROOT / "tools" / "README.md").read_text(encoding="utf-8")
    assert "export ARIA2DECK_DOWNLOAD_DIR=/app/backend/downloads" in tools_readme
    assert "export ARIA2C_DOWNLOAD_DIR=/app/backend/downloads" not in tools_readme
    assert "docker compose exec -it app \\\n  python3 /tmp/scan_unmanaged_download_dir.py\n" in tools_readme


def test_watch_task_dirs_observes_v2_layout_with_portable_timestamps(tmp_path: Path) -> None:
    base_dir = tmp_path / "downloads"
    for name in ("42", "objects", ".ingest", "packs"):
        (base_dir / name).mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_sleep = fake_bin / "sleep"
    fake_sleep.write_text(
        "#!/bin/sh\n"
        "kill -TERM \"$PPID\"\n",
        encoding="utf-8",
    )
    fake_sleep.chmod(0o700)
    output_file = tmp_path / "watch.log"
    environment = os.environ.copy()
    environment["PATH"] = f"{fake_bin}:{environment['PATH']}"

    result = subprocess.run(  # noqa: S603  # 固定观察脚本，fake sleep 在首轮采样后终止父进程
        [
            "/bin/bash",
            str(REPO_ROOT / "scripts" / "watch_task_dirs.sh"),
            "42",
            str(output_file),
            str(base_dir),
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    output = output_file.read_text(encoding="utf-8")
    assert f"[dir] {base_dir}" in output
    assert f"[task-dir] {base_dir / '42'}" in output
    for name in ("objects", ".ingest", "packs"):
        assert f"[dir] {base_dir / name}" in output
    assert "downloading/" not in output
    assert "store/" not in output
    assert "%3N" not in output


def test_run_target_explicitly_enables_debug_configuration() -> None:
    """`make run` 必须显式进入开发模式：直连 8001 没有文件正文，不能伪装成非 DEBUG 的完整服务。"""
    makefile = (REPO_ROOT / "Makefile").read_text()
    target = makefile.split("\nrun:\n", 1)[1].split("\n\n", 1)[0]
    assert "cd $(BACKEND_DIR) && ARIA2DECK_DEBUG=true uv run uvicorn" in target
    assert "不含文件下载验收" in target


@pytest.mark.parametrize("gateway_configured", [False, True], ids=["missing", "configured"])
def test_application_refuses_to_start_without_gateway_in_production(
    tmp_path: Path, gateway_configured: bool
) -> None:
    """非 DEBUG 缺网关配置时在导入期退出，端口未绑定、健康接口不会开始服务；补上即可启动。"""
    program = "import aria2deck.main"
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(BACKEND_ROOT / "src"),
            "ARIA2DECK_DEBUG": "false",
            "ARIA2DECK_CREDENTIAL_PEPPER": "test-pepper-" + "p" * 24,
            "ARIA2DECK_DATABASE_PATH": str(tmp_path / "v2.db"),
            "ARIA2DECK_DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "ARIA2DECK_STATIC_DIR": str(tmp_path / "static"),
        }
    )
    environment.pop("ARIA2DECK_NGINX_LOCATIONS_FILE", None)
    if gateway_configured:
        environment["ARIA2DECK_NGINX_LOCATIONS_FILE"] = str(tmp_path / "download-locations.conf")
    result = subprocess.run(  # noqa: S603  # 参数固定，无 shell 或外部输入
        [sys.executable, "-c", program],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if gateway_configured:
        assert result.returncode == 0, result.stderr
        return
    assert result.returncode != 0
    assert "ARIA2DECK_NGINX_LOCATIONS_FILE" in result.stderr
    assert "文件下载依赖 Nginx 网关" in result.stderr
    assert not (tmp_path / "downloads").exists()


def _checkout_blocks(workflow: str) -> list[str]:
    return re.findall(
        r"(?ms)^      - uses: actions/checkout@[^\n]+\n.*?(?=^      - |^  [a-zA-Z]|\Z)",
        workflow,
    )


def test_release_workflow_has_minimal_default_and_job_write_permissions() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "permissions:\n  contents: read\n\njobs:" in workflow
    build_docker = workflow.split("  build-docker:\n", 1)[1].split(
        "\n  build-standalone:\n", 1
    )[0]
    assert "    permissions:\n      contents: read\n      packages: write\n" in build_docker
    create_release = workflow.split("  create-release:\n", 1)[1]
    assert "    permissions:\n      contents: write\n" in create_release


def test_release_checkouts_do_not_persist_credentials() -> None:
    workflows = [
        (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"),
        (REPO_ROOT / ".github" / "workflows" / "manual-image-build.yml").read_text(
            encoding="utf-8"
        ),
    ]
    checkouts = [block for workflow in workflows for block in _checkout_blocks(workflow)]
    assert len(checkouts) == 4
    disabled = sum("persist-credentials: false" in block for block in checkouts)
    assert disabled == 4


def test_release_package_is_a_compose_build_kit() -> None:
    """发布包复用根 Dockerfile 与 Compose，不再附带只会返回空正文的纯 uvicorn 启动脚本。"""
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text()
    job = workflow.split("  build-standalone:\n", 1)[1].split("\n  create-release:\n", 1)[0]

    for forbidden in (
        "start.sh <<",
        "uv run --no-sync uvicorn",
        "uv sync",
        "bun install",
        "bun run build",
    ):
        assert forbidden not in job, forbidden

    archive = re.search(r"git archive HEAD (?P<paths>.+?) \|\s*tar -x -C dist/aria2deck", job, re.DOTALL)
    assert archive is not None
    packed = archive.group("paths").replace("\\\n", " ").split()
    assert packed == [
        "Dockerfile",
        ".dockerignore",
        "docker-compose.yml",
        "README.md",
        "deploy",
        "backend/v2/pyproject.toml",
        "backend/v2/uv.lock",
        "backend/v2/src",
        "frontend/v2",
    ]

    # 包内清单必须覆盖根 Dockerfile 的每个 COPY 源路径
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    copy_lines = re.findall(r"^COPY (?!--from)(.+?) \S+\s*$", dockerfile, re.MULTILINE)
    copied = {
        source.rstrip("/")
        for line in copy_lines
        for source in line.split()
        if not source.startswith("--")
    }
    assert copied == {
        "frontend/v2/package.json",
        "frontend/v2/bun.lock",
        "frontend/v2",
        "backend/v2/pyproject.toml",
        "backend/v2/uv.lock",
        "backend/v2/src",
    }
    assert all(
        any(source == path or source.startswith(f"{path}/") for path in packed) for source in copied
    )

    assert "test ! -e start.sh" in job
    assert "docker compose -p aria2deck-release-check --env-file ../compose.env config" in job
    assert "docker compose -p aria2deck-release-check --env-file ../compose.env build" in job
    assert "path: dist/aria2deck-${{ github.ref_name }}.tar.gz" in job
