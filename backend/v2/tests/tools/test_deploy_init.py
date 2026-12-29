from __future__ import annotations

import importlib.util
import json
import runpy
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from aria2deck.bootstrap import create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import DOWNLOAD_CONNECTION_LIMIT_KEYS
from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.deployment_check import check_deployment
from aria2deck.infrastructure.nginx import NginxConfigReloader

SCRIPT = Path(__file__).resolve().parents[4] / "deploy/nginx/compose.py"
spec = importlib.util.spec_from_file_location("deploy_compose", SCRIPT)
assert spec and spec.loader
compose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compose)


@pytest.fixture(autouse=True)
def deployment_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_automatic_credentials_survive_concurrent_up_and_restart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    attempts = []
    passwords = []

    def run(command: list[str], *, env: dict[str, str], **kwargs: object) -> Mock:
        if "up" in command:
            attempts.append([env[name] for name in compose.KEYS])
            if not compose.DATABASE.exists():
                password = compose.PENDING.read_text()
                passwords.append(password)
                assert stat.S_IMODE(compose.PENDING.stat().st_mode) == 0o600
                assert password not in str(env) and password not in str(command)
                compose.DATABASE.touch()
            return Mock()
        if command[-1] == "aria2deck.infrastructure.deployment_check":
            return Mock(stdout="verified ok" if compose.PENDING.exists() else "existing ok")
        if "rm" in command:
            compose.PENDING.unlink()
            return Mock()
        assert command[-1] == compose.CONTAINER_PENDING
        return Mock(stdout=compose.PENDING.read_text() if compose.PENDING.exists() else "")

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(compose, "configured_values", lambda args: {})
    monkeypatch.setattr(subprocess, "run", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: compose.main("up", []), range(2)))
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(set(attempts[0])) == 2
    assert all(len(value) == 64 for value in attempts[0])
    assert len(passwords) == 1 and len(passwords[0]) >= 24
    assert stat.S_IMODE(compose.SAVED.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(compose.SAVED.stat().st_mode) == 0o600
    assert passwords[0] not in compose.SAVED.read_text()
    assert not compose.PENDING.exists()
    output = capsys.readouterr().out
    assert output.count(passwords[0]) == 1
    assert all(value not in output for value in attempts[0])


def test_interruption_before_delivery_preserves_password_and_keys(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(compose, "configured_values", lambda args: {})
    probe = ["existing"]

    def run(command: list[str], *, env: dict[str, str], **kwargs: object) -> object:
        if "up" in command:
            if not compose.DATABASE.exists():
                raise subprocess.CalledProcessError(1, "compose")
            return None
        if command[-1] == "aria2deck.infrastructure.deployment_check":
            return Mock(stdout=f"{probe[0]} ok")
        if "rm" in command:
            compose.PENDING.unlink()
            return None
        assert command[-1] == compose.CONTAINER_PENDING
        return Mock(stdout=compose.PENDING.read_text() if compose.PENDING.exists() else "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        compose.main("up", [])
    password = compose.PENDING.read_text()
    keys = compose.SAVED.read_bytes()
    compose.DATABASE.touch()
    with pytest.raises(SystemExit, match="不匹配"):
        compose.main("up", [])
    assert password not in capsys.readouterr().out
    assert compose.PENDING.read_text() == password
    with pytest.raises(SystemExit, match="尚未交付"):
        compose.prepare("up", {compose.PASSWORD: "manual" * 4})
    probe[0] = "verified"
    compose.main("up", [])
    assert capsys.readouterr().out.count(password) == 1
    assert not compose.PENDING.exists()
    assert compose.SAVED.read_bytes() == keys


@pytest.mark.parametrize("path", [compose.DATABASE, compose.ENGINE / "aria2.conf"])
@pytest.mark.parametrize("name", compose.KEYS)
def test_missing_legacy_key_preserves_existing_files(
    path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old deployment")
    provided = {key: key * 2 for key in compose.KEYS if key != name}
    monkeypatch.setattr(compose, "configured_values", lambda args: provided)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match=name):
        compose.main("up", [])
    run.assert_not_called()
    assert path.read_bytes() == b"old deployment"
    assert not compose.SAVED.exists()
    assert not compose.PENDING.exists()


@pytest.mark.parametrize("operation", ["restart", "down", "logs"])
def test_non_starting_commands_only_reuse_saved_keys(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit, match="缺少"):
        compose.prepare(operation, {})
    assert not compose.SAVED.exists()
    assert not compose.PENDING.exists()
    env = compose.prepare("up", {compose.PASSWORD: "initial" * 3})
    monkeypatch.setattr(compose, "configured_values", lambda args: {})
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    execute = Mock(side_effect=SystemExit(0))
    monkeypatch.setattr(compose.os, "execvpe", execute)
    if operation == "logs":
        with pytest.raises(SystemExit, match="0"):
            compose.main(operation, [])
        assert execute.call_args.args[1][-2:] == ["logs", "-f"]
        assert env.items() <= execute.call_args.args[2].items()
        return
    compose.main(operation, ["-f", "docker-compose.yml"])
    commands = [call.args[0][4:] for call in run.call_args_list]
    assert all(env.items() <= call.kwargs["env"].items() for call in run.call_args_list)
    if operation == "down":
        assert commands == [["down"]]
        return
    assert commands == [
        ["restart", "gateway"], ["restart", "app"], ["up", "-d", "--wait", "gateway", "app"],
        ["exec", "-T", "gateway", "nginx", "-t"],
    ]


def test_compose_env_files_and_manual_override_are_not_persisted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    password = "manual" * 4
    rpc = "external" * 5
    manual = {
        compose.RPC: rpc,
        compose.PASSWORD: password,
        compose.PEPPER: None,
        "ARIA2DECK_TLS_ENABLED": "true",
        "ARIA2DECK_HTTPS_PORT": "8443",
    }
    config = json.dumps({"services": {"variables": {"environment": manual}}})
    run = Mock(
        side_effect=[Mock(stdout=config), None, Mock(stdout="existing ok"), Mock(stdout="")]
    )
    monkeypatch.setattr(subprocess, "run", run)
    args = ["--env-file", "first", "--env-file=second", "-f", "docker-compose.yml"]
    compose.main("up", args)
    config_call, up_call = run.call_args_list[:2]
    assert config_call.args[0][2:6] == ["--env-file", "first", "--env-file", "second"]
    assert up_call.args[0] == ["docker", "compose", *args, "up", "--build", "-d", "--wait"]
    env = up_call.kwargs["env"]
    assert env["ARIA2DECK_GATEWAY_PORT"] == "8443"
    assert env[compose.RPC] == rpc
    saved = compose.SAVED.read_text()
    assert rpc not in saved and password not in saved
    assert not compose.PENDING.exists()
    output = capsys.readouterr().out
    assert password not in output and rpc not in output
    override = {compose.RPC: rpc, compose.PEPPER: "explicit" * 5}
    assert compose.prepare("down", override)[compose.PEPPER] == override[compose.PEPPER]
    assert compose.SAVED.read_text() == saved
    with pytest.raises(SystemExit, match=compose.RPC):
        compose.prepare("up", {})


@pytest.mark.parametrize(
    "environment, reason",
    [
        ({}, "交互终端"),
        ({compose.PASSWORD: "short"}, "16 位"),
        ({compose.PEPPER: "short"}, "32 位"),
        ({compose.RPC: "x" * 4097}, "长度无效"),
    ],
)
def test_invalid_initialization_writes_nothing(
    environment: dict[str, str], reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    with pytest.raises(SystemExit, match=reason):
        compose.prepare("up", environment)
    assert not Path("data").exists()


def test_private_files_must_be_safe_and_well_formed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    compose.prepare("up", {})
    compose.PENDING.write_text("invalid")
    with pytest.raises(SystemExit, match="密码文件无效"):
        compose.prepare("up", {})
    compose.SAVED.write_text("invalid")
    with pytest.raises(SystemExit, match="自动配置无效"):
        compose.prepare("up", {})
    compose.SAVED.unlink()
    compose.SAVED.symlink_to(compose.PENDING.absolute())
    with pytest.raises(SystemExit, match="0600"):
        compose.prepare("up", {})
    compose.SAVED.parent.chmod(0o750)
    with pytest.raises(SystemExit, match="0700"):
        compose.prepare("up", {})


def test_legacy_share_line_is_ignored_and_file_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    rpc, pepper = "a" * 64, "b" * 64
    compose.save_private(
        compose.SAVED,
        f"{compose.RPC}={rpc}\n{compose.LEGACY_IGNORED[0]}={'c' * 64}\n{compose.PEPPER}={pepper}\n",
    )
    before = compose.SAVED.read_bytes()
    keys = compose.prepare("up", {})
    assert compose.SAVED.read_bytes() == before
    assert keys == {compose.RPC: rpc, compose.PEPPER: pepper, "ARIA2DECK_GATEWAY_PORT": "80"}


def test_first_deploy_writes_only_generated_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    keys = compose.prepare("up", {})
    assert compose.SAVED.read_text() == "".join(f"{name}={keys[name]}\n" for name in compose.KEYS)


def test_unknown_saved_field_is_rejected() -> None:
    content = (
        f"{compose.RPC}={'a' * 64}\n"
        f"{compose.LEGACY_IGNORED[0]}={'b' * 64}\n"
        f"ARIA2DECK_UNKNOWN={'c' * 64}\n"
    )
    compose.save_private(compose.SAVED, content)
    with pytest.raises(SystemExit, match="自动配置无效"):
        compose.prepare("up", {})
    assert compose.SAVED.read_text() == content


def test_empty_env_reuses_previously_generated_keys() -> None:
    configured = {name: "" for name in compose.KEYS}
    configured[compose.PASSWORD] = "initial" * 4
    original = compose.prepare("up", configured)
    assert compose.prepare("up", configured) == original
    assert all(original[name] for name in compose.KEYS)


@pytest.mark.parametrize(
    "failure, expected",
    [
        (subprocess.CalledProcessError(7, "private-command"), "退出码 7"),
        (OSError("private-path"), "数据目录"),
    ],
)
def test_cli_hides_private_process_errors(
    failure: Exception, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "up"])
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))
    with pytest.raises(SystemExit, match=expected) as caught:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert "private" not in str(caught.value)


def test_startup_probe_retries_offline_until_rpc_is_ready(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    compose.DATABASE.parent.mkdir(parents=True)
    compose.DATABASE.touch()
    configured = {key: key * 2 for key in compose.KEYS}
    monkeypatch.setattr(compose, "configured_values", lambda args: configured)
    monkeypatch.setattr(time, "sleep", Mock())
    responses = iter(["existing offline", "existing offline", "existing ok"])

    def run(command: list[str], **kwargs: object) -> Mock:
        if "up" in command:
            return Mock()
        if command[-1] == "aria2deck.infrastructure.deployment_check":
            return Mock(stdout=next(responses))
        assert command[-1] == compose.CONTAINER_PENDING
        return Mock(stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    compose.main("up", [])

    assert "aria2 版本查询成功" in capsys.readouterr().out
    assert next(responses, None) is None


@pytest.mark.parametrize("status, message", [("rejected", "拒绝认证"), ("offline", "暂时不可用")])
def test_failed_probe_reports_only_the_category(
    status: str, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    compose.DATABASE.parent.mkdir(parents=True)
    compose.DATABASE.touch()
    configured = {key: key * 2 for key in compose.KEYS}
    monkeypatch.setattr(compose, "configured_values", lambda args: configured)
    monkeypatch.setattr(time, "sleep", Mock())
    probe_calls = 0

    def run(command: list[str], **kwargs: object) -> Mock:
        nonlocal probe_calls
        if "up" in command:
            return Mock()
        if command[-1] == "aria2deck.infrastructure.deployment_check":
            probe_calls += 1
            return Mock(stdout=f"existing {status}")
        assert command[-1] == compose.CONTAINER_PENDING
        return Mock(stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match=message) as error:
        compose.main("up", [])
    assert all(value not in str(error.value) for value in configured.values())
    assert probe_calls == (40 if status == "offline" else 1)


@pytest.mark.parametrize("delivery, delivered", [("verified", True), ("existing", False)])
def test_inaccessible_data_directory_delivers_password_in_container(
    delivery: str,
    delivered: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """aria2-init 把 data/app 递归迁移为 1000:1000 且保持 0700，宿主 uid 非 1000 时进不去。

    测试机不能切换 uid，用 chmod 000 等价模拟宿主无权进入；待交付密码只能由容器内读取与删除。
    """
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    password = "a" * 32
    compose.save_private(compose.PENDING, password)
    compose.DATABASE.touch()
    compose.PENDING.parent.chmod(0o000)
    configured = {key: key * 2 for key in compose.KEYS}
    monkeypatch.setattr(compose, "configured_values", lambda args: configured)
    commands: list[list[str]] = []

    def run(command: list[str], *, env: dict[str, str], **kwargs: object) -> Mock:
        commands.append(command)
        if "up" in command:
            return Mock()
        if command[-1] == "aria2deck.infrastructure.deployment_check":
            return Mock(stdout=f"{delivery} ok")
        if "rm" in command:
            compose.PENDING.parent.chmod(0o700)
            compose.PENDING.unlink()
            return Mock()
        assert command[-1] == compose.CONTAINER_PENDING
        return Mock(stdout=password)

    monkeypatch.setattr(subprocess, "run", run)
    try:
        if delivered:
            compose.main("up", [])
        else:
            with pytest.raises(SystemExit, match="不匹配"):
                compose.main("up", [])
    finally:
        # 用例失败时也恢复权限，否则 pytest 清不掉临时目录
        compose.PENDING.parent.chmod(0o700)
    output = capsys.readouterr().out
    assert (password in output) is delivered
    assert any("rm" in c for c in commands) is delivered
    assert compose.PENDING.exists() is not delivered


def test_missing_or_invalid_password_file_and_manual_precedence(tmp_path: Path) -> None:
    path = tmp_path / "initial"
    env = {"ARIA2DECK_DEBUG": "true", "ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE": str(path)}
    assert Settings.from_env(env).initial_admin_password is None
    path.symlink_to(tmp_path / "elsewhere")
    assert Settings.from_env(env).initial_admin_password is None
    path.unlink()
    path.write_bytes(b"\xff")
    with pytest.raises(DomainError, match="密码文件读取失败"):
        Settings.from_env(env)
    manual = "manual" * 4
    assert Settings.from_env({**env, compose.PASSWORD: manual}).initial_admin_password == manual


async def test_probe_verifies_actual_account_and_persisted_remote_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    # 容器里 Nginx 热重载依赖 /proc 与 PID 1 信号，测试机没有；热重载本身由 test_nginx.py 覆盖。
    monkeypatch.setattr(NginxConfigReloader, "apply", AsyncMock())
    remote_url = "http://remote.example:1234/jsonrpc"
    env = compose.prepare("up", {})
    config = Settings.from_env({
        **env,
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE": str(compose.PENDING),
        "ARIA2DECK_DATABASE_PATH": str(compose.DATABASE),
        "ARIA2DECK_DOWNLOAD_DIR": "data/downloads",
        "ARIA2DECK_ARIA2_RPC_URL": remote_url,
        "ARIA2DECK_NGINX_LOCATIONS_FILE": "/etc/nginx/aria2deck/download-locations.conf",
    })
    with TestClient(create_app(settings=config)):
        pass
    # 启动期必须用六个连接限制键渲染 locations 文件；热重载的进程信号部分由 test_nginx.py 覆盖。
    apply_mock = NginxConfigReloader.apply
    assert isinstance(apply_mock, AsyncMock)
    assert apply_mock.await_count >= 1
    assert set(apply_mock.call_args.args[0]) == set(DOWNLOAD_CONNECTION_LIMIT_KEYS)
    restarted = replace(config, aria2_rpc_url="http://aria2:6800/jsonrpc")
    failure: DomainError | None = None

    async def version(client: Aria2SubmissionClient) -> tuple[str, list[str]]:
        assert client.settings().aria2_rpc_url == remote_url
        assert client.settings().aria2_rpc_secret == env[compose.RPC]
        if failure:
            raise failure
        return "1.37.0", []

    monkeypatch.setattr(Aria2SubmissionClient, "version", version)
    assert await check_deployment(restarted) == "verified ok"
    wrong = replace(restarted, initial_admin_password="wrong" * 4)
    assert await check_deployment(wrong) == "existing ok"
    failure = DomainError(ErrorCode.INVALID_CREDENTIALS, "aria2 拒绝了 RPC Secret（连接测试请求被拒绝）")
    assert await check_deployment(restarted) == "verified rejected"
    failure = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "aria2 连接失败")
    assert await check_deployment(replace(restarted, initial_admin_password=None)) == "existing offline"


@pytest.mark.parametrize(
    "error, status",
    [
        pytest.param(DomainError(ErrorCode.INVALID_CREDENTIALS, "RPC Secret 不正确"), "rejected", id="invalid-credentials"),
        pytest.param(DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "连接测试请求被拒绝"), "offline", id="uncertain-with-rejected-wording"),
    ],
)
async def test_probe_category_follows_error_code(
    error: DomainError, status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """归类只看错误码：文案不含「请求被拒绝」的 INVALID_CREDENTIALS 仍是 rejected，含该子串的其它错误码是 offline。"""
    config = Settings(
        database_path=compose.DATABASE,
        download_directory=Path("downloads"),
        static_directory=Path("static"),
        debug=True,
    )
    with TestClient(create_app(settings=config)):
        pass

    async def version(client: Aria2SubmissionClient) -> tuple[str, list[str]]:
        raise error

    monkeypatch.setattr(Aria2SubmissionClient, "version", version)
    assert await check_deployment(config) == f"existing {status}"


def test_probe_cli_ignores_pending_password_after_account_rename(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = Settings(
        database_path=compose.DATABASE,
        download_directory=Path("downloads"),
        static_directory=Path("static"),
        debug=True,
        initial_admin_password="initial" * 4,
    )
    with TestClient(create_app(settings=config)):
        pass

    async def version(client: Aria2SubmissionClient) -> tuple[str, list[str]]:
        return "1.37.0", []

    async def no_admin(repository: object, username: str) -> None:
        assert username == "admin"

    module = "aria2deck.infrastructure.deployment_check"
    monkeypatch.delitem(sys.modules, module)
    monkeypatch.setattr(Settings, "from_env", lambda: config)
    monkeypatch.setattr(Aria2SubmissionClient, "version", version)
    monkeypatch.setattr(
        "aria2deck.infrastructure.sqlite.repositories.accounts.AccountRepository.find_user_by_username",
        no_admin,
    )
    runpy.run_module(module, run_name="__main__")
    assert capsys.readouterr().out.strip() == "existing ok"
