from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RPC = "ARIA2DECK_ARIA2_RPC_SECRET"
PEPPER = "ARIA2DECK_CREDENTIAL_PEPPER"
PASSWORD = "ARIA2DECK_INITIAL_ADMIN_PASSWORD"
KEYS = (RPC, PEPPER)
STARTUP_RPC_ATTEMPTS = 40
STARTUP_RPC_RETRY_DELAY_SECONDS = 0.25
LEGACY_IGNORED = ("ARIA2DECK_SHARE_JWT_SECRET",)
SAVED = Path("data/.deploy/credentials.env")
PENDING = Path("data/app/.initial-admin-password")
CONTAINER_PENDING = f"/app/backend/data/{PENDING.name}"
DATABASE = Path("data/app/v2.db")
ENGINE = Path("data/aria2-config")


def configured_values(args: list[str]) -> dict[str, str]:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--env-file", action="append", default=[])
    options, _ = parser.parse_known_args(args)
    env_args = [arg for path in options.env_file for arg in ("--env-file", path)]
    names = [
        *KEYS, PASSWORD, "ARIA2DECK_TLS_ENABLED", "ARIA2DECK_HTTP_PORT", "ARIA2DECK_HTTPS_PORT"
    ]
    service = {"image": "scratch", "environment": names}
    result = subprocess.run(
        ["docker", "compose", *env_args, "-f", "-", "config", "--format", "json"],
        input=json.dumps({"services": {"variables": service}}),
        text=True,
        capture_output=True,
        check=True,
    )
    values = json.loads(result.stdout)["services"]["variables"]["environment"]
    return {name: value for name, value in values.items() if value is not None}


def read_private(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise SystemExit(f"请检查 {path}，应为权限 0600 的普通文件")
    return path.read_text(encoding="utf-8")


def save_private(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def prepare(operation: str, configured: dict[str, str]) -> dict[str, str]:
    if SAVED.parent.is_symlink() or (SAVED.parent.exists() and SAVED.parent.stat().st_mode & 0o077):
        raise SystemExit(f"请检查 {SAVED.parent}，应为权限 0700 的配置目录")
    saved = {}
    if SAVED.exists() or SAVED.is_symlink():
        for line in read_private(SAVED).splitlines():
            name, _, value = line.partition("=")
            if name in LEGACY_IGNORED:
                continue
            if name not in KEYS or name in saved or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise SystemExit(f"自动配置无效，请从备份恢复 {SAVED}")
            saved[name] = value
    keys = {name: configured.get(name) or saved.get(name, "") for name in KEYS}
    missing = [name for name in KEYS if not keys[name].strip()]
    try:
        pending = PENDING.exists() or PENDING.is_symlink()
        database = DATABASE.exists()
    except PermissionError:
        # aria2-init 把 data/app 递归迁移为 1000:1000 且保持 0700，宿主 uid 非 1000 时进不去：
        # 说明已部署过，不再自动生成密码，待交付密码改由容器内读取
        pending = False
        database = True
    installed = database or (ENGINE.exists() and any(ENGINE.iterdir()))
    if missing and (operation != "up" or installed or SAVED.exists() or pending):
        raise SystemExit(
            f"缺少 {', '.join(missing)}，请恢复原环境变量、.env 或 {SAVED} 后重试"
        )
    generated = {name: secrets.token_hex(32) for name in missing}
    keys.update(generated)
    if len(keys[PEPPER]) < 32:
        raise SystemExit("凭证密钥须至少 32 位")
    if len(keys[RPC]) > 4096:
        raise SystemExit("aria2 RPC 密钥长度无效")
    tls = configured.get("ARIA2DECK_TLS_ENABLED") == "true"
    port = configured.get("ARIA2DECK_HTTPS_PORT" if tls else "ARIA2DECK_HTTP_PORT")
    keys["ARIA2DECK_GATEWAY_PORT"] = port or ("443" if tls else "80")
    if operation != "up":
        return keys
    password = configured.get(PASSWORD)
    if pending and password:
        raise SystemExit(f"上次自动初始密码尚未交付，请移除 {PASSWORD} 后重试")
    if not database and password and len(password) < 16:
        raise SystemExit("初始管理员密码至少需要 16 位")
    automatic = pending or (not database and not password)
    if automatic and not sys.stdout.isatty():
        raise SystemExit(f"请在交互终端启动，或首次部署前显式设置 {PASSWORD}")
    if pending and not re.fullmatch(r"[0-9a-f]{32}", read_private(PENDING)):
        raise SystemExit(f"初始密码文件无效，请恢复 {PENDING}")
    if generated:
        save_private(SAVED, "".join(f"{name}={value}\n" for name, value in generated.items()))
    if automatic and not pending:
        save_private(PENDING, secrets.token_hex(16))
    return keys


def pending_password(command: list[str], environment: dict[str, str]) -> str:
    # 宿主 uid 非 1000 时进不了 data/app，待交付密码只能在容器内读
    result = subprocess.run(
        [
            *command, "exec", "-T", "app", ".venv/bin/python", "-c",
            "import sys;from pathlib import Path;p=Path(sys.argv[1]);"
            "sys.stdout.write(p.read_text(encoding='utf-8') if p.is_file() else '')",
            CONTAINER_PENDING,
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def deploy(operation: str, args: list[str]) -> None:
    environment = {**os.environ, **prepare(operation, configured_values(args))}
    command = ["docker", "compose", *args]
    if operation == "logs":
        os.execvpe("docker", [*command, "logs", "-f"], environment)
    if operation == "down":
        subprocess.run([*command, "down"], env=environment, check=True)
        return
    if operation == "restart":
        for service in ("gateway", "app"):
            subprocess.run([*command, "restart", service], env=environment, check=True)
        subprocess.run([*command, "up", "-d", "--wait", "gateway", "app"], env=environment, check=True)
        subprocess.run([*command, "exec", "-T", "gateway", "nginx", "-t"], env=environment, check=True)
        return
    subprocess.run([*command, "up", "--build", "-d", "--wait"], env=environment, check=True)
    for attempt in range(STARTUP_RPC_ATTEMPTS):
        result = subprocess.run(
            [
                *command, "exec", "-T", "app", ".venv/bin/python", "-m",
                "aria2deck.infrastructure.deployment_check",
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        delivery, status = result.stdout.split()
        if status != "offline" or attempt + 1 == STARTUP_RPC_ATTEMPTS:
            break
        time.sleep(STARTUP_RPC_RETRY_DELAY_SECONDS)
    password = pending_password(command, environment)
    if password:
        if delivery != "verified":
            raise SystemExit("初始密码与管理员账号不匹配，请检查原部署数据")
        if not re.fullmatch(r"[0-9a-f]{32}", password):
            raise SystemExit(f"初始密码文件无效，请恢复 {PENDING}")
        print(f"初始管理员 admin 密码：{password}", flush=True)
        subprocess.run(
            [*command, "exec", "-T", "app", "rm", CONTAINER_PENDING], env=environment, check=True
        )
    if status == "rejected":
        raise SystemExit("aria2 拒绝认证，请核对系统设置与引擎的 RPC 密钥")
    if status != "ok":
        raise SystemExit("aria2 暂时不可用，请检查下载引擎状态和系统设置中的地址")
    print("aria2 版本查询成功")


def main(operation: str, args: list[str]) -> None:
    directory = os.open(".", os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        deploy(operation, args)
    finally:
        os.close(directory)


if __name__ == "__main__":
    try:
        main(sys.argv[1], sys.argv[2:])
    except subprocess.CalledProcessError as error:
        sys.exit(f"Compose 操作失败（退出码 {error.returncode}），请检查部署配置与服务状态")
    except (OSError, ValueError):
        sys.exit("部署配置读取或写入失败，请检查 Docker Compose、数据目录和文件权限")
