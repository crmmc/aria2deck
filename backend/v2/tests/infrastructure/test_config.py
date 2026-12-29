from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aria2deck.bootstrap import create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.security import CredentialManager
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.settings import SettingsRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

RPC_SECRET = "rpc-" + "test-" * 5
INITIAL_PASSWORD = "test-ldtcbe-" + "p" * 20  # noqa: S105  # 测试伪值
NGINX_LIMIT_ENVIRONMENT = {
    "ARIA2DECK_NGINX_TOTAL_CONNECTIONS": "101",
    "ARIA2DECK_NGINX_PER_LINK_CONNECTIONS": "7",
    "ARIA2DECK_NGINX_PER_IP_CONNECTIONS": "15",
    "ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS": "0",
    "ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS": "3",
    "ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS": "1",
}
NGINX_LIMIT_VALUES = {
    "total_connections": 101,
    "per_link_connections": 7,
    "per_ip_connections": 15,
    "anonymous_total_connections": 0,
    "anonymous_per_ip_connections": 3,
    "anonymous_per_file_connections": 1,
}


def environment(tmp_path: Path) -> dict[str, str]:
    return {
        "ARIA2DECK_DATABASE_PATH": str(tmp_path / "data" / "v2.db"),
        "ARIA2DECK_DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "ARIA2DECK_STATIC_DIR": str(tmp_path / "static"),
        "ARIA2DECK_DEBUG": "true",
    }


def production_environment(tmp_path: Path) -> dict[str, str]:
    """非 DEBUG 启动的最小合法配置：凭证密钥与 Nginx 下载 location 配置文件。"""
    return environment(tmp_path) | {
        "ARIA2DECK_DEBUG": "false",
        "ARIA2DECK_CREDENTIAL_PEPPER": "test-pepper-key-" + "p" * 24,
        "ARIA2DECK_NGINX_LOCATIONS_FILE": str(tmp_path / "nginx" / "download-locations.conf"),
    }


def test_shutdown_timeout_defaults_to_thirty_seconds(tmp_path: Path) -> None:
    settings = Settings.from_env(environment(tmp_path))

    assert settings.shutdown_timeout_seconds == 30.0


def test_shutdown_timeout_accepts_a_custom_positive_value(tmp_path: Path) -> None:
    settings = Settings.from_env(
        environment(tmp_path) | {"ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS": "1"}
    )

    assert settings.shutdown_timeout_seconds == 1.0


@pytest.mark.parametrize("value", ["not-a-number", "inf", "-inf", "nan", "0", "-1", ""])
def test_shutdown_timeout_rejects_non_finite_or_non_positive_values(
    tmp_path: Path, value: str
) -> None:
    with pytest.raises(DomainError) as caught:
        Settings.from_env(
            environment(tmp_path) | {"ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS": value}
        )

    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    assert "ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS" in str(caught.value)


def test_debug_configuration_is_independent_and_creates_only_v2_directories(tmp_path: Path) -> None:
    settings = Settings.from_env(environment(tmp_path))
    assert settings.database_path == tmp_path / "data" / "v2.db"
    assert settings.database_path.name == "v2.db"
    assert settings.debug
    assert settings.nginx_locations_file is None
    settings.ensure_directories()
    assert settings.database_path.parent.is_dir()
    assert settings.download_directory.is_dir()
    assert not settings.static_directory.exists()


@pytest.mark.parametrize(
    ("file_kind", "expected_reason"),
    [
        ("missing", "文件不存在"),
        ("symlink", "符号链接"),
        ("directory", "不是普通文件"),
        ("empty", "文件内容为空"),
    ],
)
def test_empty_database_initial_password_error_identifies_the_configured_source(
    tmp_path: Path, file_kind: str, expected_reason: str
) -> None:
    path = tmp_path / "delivery" / "initial-password"
    if file_kind == "symlink":
        path.parent.mkdir()
        path.symlink_to(tmp_path / "elsewhere")
    elif file_kind == "directory":
        path.mkdir(parents=True)
    elif file_kind == "empty":
        path.parent.mkdir()
        path.write_text("")
    env = production_environment(tmp_path) | {
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD": "",
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE": str(path),
    }

    with pytest.raises(DomainError) as caught:
        with TestClient(create_app(settings=Settings.from_env(env))):
            pass

    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    message = str(caught.value)
    assert "ARIA2DECK_INITIAL_ADMIN_PASSWORD" in message
    assert "ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE" in message
    assert str(path) in message
    assert expected_reason in message


def test_existing_database_restart_ignores_deleted_password_delivery_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_nginx_reload(self: object, limits: object) -> None:
        return None

    monkeypatch.setattr(
        "aria2deck.infrastructure.nginx.NginxConfigReloader.apply", no_nginx_reload
    )
    initial_env = production_environment(tmp_path) | {
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD": INITIAL_PASSWORD
    }
    with TestClient(create_app(settings=Settings.from_env(initial_env))) as client:
        assert client.get("/api/health/live").status_code == 200

    missing_path = tmp_path / "delivery" / "initial-password"
    restart_env = production_environment(tmp_path) | {
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD": "",
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE": str(missing_path),
    }
    with TestClient(create_app(settings=Settings.from_env(restart_env))) as client:
        assert client.get("/api/health/live").status_code == 200


def test_nginx_connection_limits_read_all_six_environment_values(tmp_path: Path) -> None:
    settings = Settings.from_env(environment(tmp_path) | NGINX_LIMIT_ENVIRONMENT)

    assert settings.download_connection_limits == NGINX_LIMIT_VALUES


def test_nginx_connection_limits_preserve_zero_for_every_key(tmp_path: Path) -> None:
    settings = Settings.from_env(
        environment(tmp_path) | {name: "0" for name in NGINX_LIMIT_ENVIRONMENT}
    )

    assert settings.download_connection_limits == {
        key: 0 for key in NGINX_LIMIT_VALUES
    }


def test_nginx_connection_limits_keep_the_existing_empty_default(tmp_path: Path) -> None:
    settings = Settings.from_env(environment(tmp_path))

    assert settings.download_connection_limits == {}


@pytest.mark.parametrize("name", NGINX_LIMIT_ENVIRONMENT)
@pytest.mark.parametrize("value", ["", " ", "-1", "1001", "1.5", "1_0"])
def test_nginx_connection_limits_reject_invalid_environment_values(
    tmp_path: Path, name: str, value: str
) -> None:
    with pytest.raises(DomainError) as caught:
        Settings.from_env(environment(tmp_path) | {name: value})

    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    assert name in str(caught.value)


def test_nginx_locations_file_is_an_internal_deployment_setting(tmp_path: Path) -> None:
    path = tmp_path / "nginx" / "download-locations.conf"
    settings = Settings.from_env(
        environment(tmp_path) | {"ARIA2DECK_NGINX_LOCATIONS_FILE": str(path)}
    )
    assert settings.nginx_locations_file == path


def test_production_starts_with_pepper_and_nginx_locations_file(tmp_path: Path) -> None:
    settings = Settings.from_env(
        production_environment(tmp_path)
        | {"ARIA2DECK_INITIAL_ADMIN_PASSWORD": "test-initial-admin-password"}
    )
    assert not settings.debug
    assert settings.credential_pepper == "test-pepper-key-" + "p" * 24
    assert settings.nginx_locations_file == tmp_path / "nginx" / "download-locations.conf"
    assert settings.credential_pepper not in repr(settings)
    assert "test-initial" not in repr(settings)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_production_requires_nginx_locations_file(tmp_path: Path, value: str | None) -> None:
    """非 DEBUG 缺少网关配置时拒绝启动：文件正文由 Nginx 代发，没有网关只会得到 200 空正文。"""
    env = production_environment(tmp_path)
    if value is None:
        del env["ARIA2DECK_NGINX_LOCATIONS_FILE"]
    else:
        env["ARIA2DECK_NGINX_LOCATIONS_FILE"] = value
    with pytest.raises(DomainError) as caught:
        Settings.from_env(env)
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    assert "ARIA2DECK_NGINX_LOCATIONS_FILE" in str(caught.value)
    assert "文件下载依赖 Nginx 网关" in str(caught.value)


def test_blank_nginx_locations_file_is_treated_as_unset_in_debug(tmp_path: Path) -> None:
    settings = Settings.from_env(
        environment(tmp_path) | {"ARIA2DECK_NGINX_LOCATIONS_FILE": "  "}
    )
    assert settings.nginx_locations_file is None


@pytest.mark.parametrize("mode", ["missing", "short"])
def test_missing_or_short_pepper_is_rejected_in_production(tmp_path: Path, mode: str) -> None:
    env = production_environment(tmp_path)
    if mode == "short":
        env["ARIA2DECK_CREDENTIAL_PEPPER"] = "short"
    else:
        del env["ARIA2DECK_CREDENTIAL_PEPPER"]
        env["SHARE_JWT_SECRET"] = "legacy-secret-must-not-be-used" + "s" * 16
        env["CREDENTIAL_PEPPER"] = "legacy-pepper-must-not-be-used" + "p" * 16
    with pytest.raises(DomainError) as caught:
        Settings.from_env(env)
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    assert "凭证密钥" in str(caught.value)


@pytest.mark.parametrize("leftover", ["short", "test-pepper-key-" + "p" * 24])
def test_share_secret_env_is_ignored(tmp_path: Path, leftover: str) -> None:
    """旧部署残留的分享密钥变量不参与校验：过短或与 pepper 相同都不报错，也不会被读进 Settings。"""
    pepper = "test-pepper-key-" + "p" * 24
    env = production_environment(tmp_path) | {
        "ARIA2DECK_CREDENTIAL_PEPPER": pepper,
        "ARIA2DECK_SHARE_JWT_SECRET": leftover,
    }
    settings = Settings.from_env(env)
    assert settings.credential_pepper == pepper
    assert not hasattr(settings, "share_jwt_secret")


@pytest.mark.parametrize("value", ["", "   "])
@pytest.mark.parametrize(
    ("name", "label"),
    [("ARIA2DECK_DOWNLOAD_DIR", "下载目录"), ("ARIA2DECK_STATIC_DIR", "静态站点目录")],
)
def test_v49_blank_directory_variables_are_rejected(
    tmp_path: Path, name: str, label: str, value: str
) -> None:
    with pytest.raises(DomainError) as caught:
        Settings.from_env(environment(tmp_path) | {name: value})
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    assert label in str(caught.value)


def test_empty_database_path_is_rejected(tmp_path: Path) -> None:
    env = environment(tmp_path) | {"ARIA2DECK_DATABASE_PATH": " "}
    with pytest.raises(DomainError):
        Settings.from_env(env)


def test_default_runtime_paths_are_absolute_and_under_the_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    settings = Settings.from_env({"ARIA2DECK_DEBUG": "true"})

    expected_root = home / ".local" / "share" / "aria2deck"
    assert settings.database_path == expected_root / "v2.db"
    assert settings.download_directory == expected_root / "downloads"
    assert settings.database_path.is_absolute()
    assert settings.download_directory.is_absolute()


def test_configured_data_directory_supplies_defaults_and_ignores_legacy_aliases(
    tmp_path: Path,
) -> None:
    data_directory = tmp_path / "persistent"
    settings = Settings.from_env(
        {
            "ARIA2DECK_DEBUG": "true",
            "ARIA2DECK_DATA_DIR": str(data_directory),
            "ARIA2DECK_V2_DATABASE_PATH": str(tmp_path / "legacy.db"),
            "ARIA2C_DOWNLOAD_DIR": str(tmp_path / "legacy-downloads"),
        }
    )

    assert settings.database_path == data_directory / "v2.db"
    assert settings.download_directory == data_directory / "downloads"
    assert settings.initial_admin_password is None


def test_aria2_environment_is_read_without_exposing_the_secret(tmp_path: Path) -> None:
    settings = Settings.from_env(
        environment(tmp_path)
        | {
            "ARIA2DECK_ARIA2_RPC_URL": "http://aria2:6800/jsonrpc",
            "ARIA2DECK_ARIA2_RPC_SECRET": RPC_SECRET,
        }
    )

    assert settings.aria2_rpc_url == "http://aria2:6800/jsonrpc"
    assert settings.aria2_rpc_secret == RPC_SECRET
    assert RPC_SECRET not in repr(settings)


@pytest.mark.parametrize(
    "name,value",
    [
        ("ARIA2DECK_ARIA2_RPC_URL", "ftp://aria2/jsonrpc"),
        ("ARIA2DECK_ARIA2_RPC_URL", ""),
        ("ARIA2DECK_ARIA2_RPC_SECRET", ""),
        ("ARIA2DECK_ARIA2_RPC_SECRET", "x" * 4097),
        ("ARIA2DECK_DATA_DIR", " "),
    ],
)
def test_invalid_aria2_and_data_directory_configuration_fails_closed(
    tmp_path: Path, name: str, value: str
) -> None:
    with pytest.raises(DomainError) as caught:
        Settings.from_env(environment(tmp_path) | {name: value})
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID


def test_compose_aria2_configuration_seeds_and_is_read_from_a_new_database(
    tmp_path: Path,
) -> None:
    settings = Settings.from_env(
        environment(tmp_path)
        | {
            "ARIA2DECK_ARIA2_RPC_URL": "http://aria2:6800/jsonrpc",
            "ARIA2DECK_ARIA2_RPC_SECRET": RPC_SECRET,
        }
        | NGINX_LIMIT_ENVIRONMENT
    )

    with TestClient(create_app(settings=settings)):
        pass

    async def read_persisted_settings() -> SystemSettings:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = SettingsRepository(
                    uow.connection,
                    CredentialManager(
                        pepper=settings.credential_pepper, debug=settings.debug
                    ),
                )
                return await repository.get_settings()
        finally:
            await database.close()

    persisted = asyncio.run(read_persisted_settings())
    assert persisted.aria2_rpc_url == "http://aria2:6800/jsonrpc"
    assert persisted.aria2_rpc_secret == RPC_SECRET
    assert persisted.download_connection_limits == NGINX_LIMIT_VALUES


def test_leftover_internal_base_url_env_is_ignored() -> None:
    """A3 删除了内部网关：环境里残留该变量时不读取、不报错，Settings 上也没有这个字段。"""
    settings = Settings.from_env(
        {"ARIA2DECK_DEBUG": "true", "ARIA2DECK_INTERNAL_BASE_URL": "not a url"}
    )
    assert not hasattr(settings, "internal_base_url")


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes "])
def test_rpc_allow_all_origins_accepts_truthy_values(tmp_path: Path, value: str) -> None:
    """A7 契约：ARIA2C_RPC_ALLOW_ALL_ORIGINS 布尔读取（1/true/yes，忽略大小写与空白）。"""
    settings = Settings.from_env(
        environment(tmp_path) | {"ARIA2C_RPC_ALLOW_ALL_ORIGINS": value}
    )
    assert settings.rpc_allow_all_origins is True


@pytest.mark.parametrize("value", ["", "false", "0", "no", "off", "enabled"])
def test_rpc_allow_all_origins_fails_closed_on_other_values(
    tmp_path: Path, value: str
) -> None:
    """A7 契约：非法/未识别取值一律不开启任意来源（fail closed）。"""
    settings = Settings.from_env(
        environment(tmp_path) | {"ARIA2C_RPC_ALLOW_ALL_ORIGINS": value}
    )
    assert settings.rpc_allow_all_origins is False


def test_rpc_allowed_origins_parses_comma_separated_values(tmp_path: Path) -> None:
    """A7 契约：ARIA2C_RPC_ALLOWED_ORIGINS 逗号分隔→frozenset，空白与空段剔除。

    非法条目不做 URL 校验：白名单是精确匹配，垃圾条目永不命中任何 Origin，
    等效于不存在（fail safe）。
    """
    settings = Settings.from_env(
        environment(tmp_path)
        | {"ARIA2C_RPC_ALLOWED_ORIGINS": " https://a.example , junk ,, http://b.example "}
    )
    assert settings.rpc_allowed_origins == frozenset(
        {"https://a.example", "junk", "http://b.example"}
    )


def test_rpc_allowed_origins_default_to_empty_set(tmp_path: Path) -> None:
    settings = Settings.from_env(environment(tmp_path))
    assert settings.rpc_allowed_origins == frozenset()
