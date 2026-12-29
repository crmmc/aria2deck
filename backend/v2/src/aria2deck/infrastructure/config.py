from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..domain.errors import DomainError, ErrorCode
from ..domain.settings import DOWNLOAD_CONNECTION_LIMIT_KEYS, SystemSettings


def _initial_password(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    password = env.get("ARIA2DECK_INITIAL_ADMIN_PASSWORD")
    filename = env.get("ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE")
    if password:
        return password, None
    direct = (
        "直接变量 ARIA2DECK_INITIAL_ADMIN_PASSWORD="
        + ("为空" if password is not None else "未设置")
    )
    if not filename:
        return None, direct + "，FILE 变量 ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE=未设置"
    path = Path(filename)
    source = direct + f"，FILE 变量 ARIA2DECK_INITIAL_ADMIN_PASSWORD_FILE，实际路径={path}"
    reason = None
    if path.is_symlink():
        reason = "符号链接，拒绝读取"
    elif not path.exists():
        reason = "文件不存在"
    elif not path.is_file():
        reason = "不是普通文件"
    if reason is not None:
        return None, source + f"，读取原因={reason}"
    try:
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError) as error:
        raise DomainError(
            ErrorCode.CONFIGURATION_INVALID,
            "初始管理员密码文件读取失败，" + source + f"，读取原因={type(error).__name__}",
        ) from None
    if not value:
        return None, source + "，读取原因=文件内容为空"
    return value, None


def _nginx_connection_limits(env: Mapping[str, str]) -> dict[str, int]:
    limits: dict[str, int] = {}
    for key in DOWNLOAD_CONNECTION_LIMIT_KEYS:
        variable = f"ARIA2DECK_NGINX_{key.removesuffix('_connections').upper()}_CONNECTIONS"
        raw = env.get(variable)
        if raw is None:
            continue
        if not raw.isascii() or not raw.isdigit():
            raise DomainError(
                ErrorCode.CONFIGURATION_INVALID,
                f"{variable} 必须是 0 到 1000 的整数",
            )
        candidate = {key: int(raw)}
        try:
            SystemSettings(download_connection_limits=candidate)
        except DomainError:
            raise DomainError(
                ErrorCode.CONFIGURATION_INVALID,
                f"{variable} 必须是 0 到 1000 的整数",
            ) from None
        limits.update(candidate)
    return limits


def _shutdown_timeout_seconds(env: Mapping[str, str]) -> float:
    variable = "ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS"
    try:
        value = float(env.get(variable, "30"))
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise DomainError(
            ErrorCode.CONFIGURATION_INVALID,
            f"{variable} 必须是有限正数（秒）",
        )
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    database_path: Path
    download_directory: Path
    static_directory: Path
    debug: bool
    aria2_rpc_url: str = "http://127.0.0.1:6800/jsonrpc"
    nginx_locations_file: Path | None = None
    download_connection_limits: dict[str, int] = field(default_factory=dict)
    aria2_rpc_secret: str | None = field(default=None, repr=False)
    credential_pepper: str | None = field(default=None, repr=False)
    initial_admin_password: str | None = field(default=None, repr=False)
    initial_admin_password_diagnostic: str | None = field(default=None, repr=False)
    session_ttl_seconds: int = 43200
    shutdown_timeout_seconds: float = 30.0
    # CORS 来源：无 settings 列可用（不改 schema），取环境变量。
    # ARIA2C_RPC_ALLOW_ALL_ORIGINS=true → 任意来源模式（*，无 credentials）；
    # ARIA2C_RPC_ALLOWED_ORIGINS=逗号分隔精确白名单；默认空 = 仅同源（不附 CORS 头）。
    rpc_allow_all_origins: bool = False
    rpc_allowed_origins: frozenset[str] = frozenset()
    # 后台循环节拍覆盖：None = 各循环用自身生产默认；测试注入小值让收敛确定化。
    background_poll_interval_seconds: float | None = None

    @property
    def instance_lock_path(self) -> Path:
        return self.database_path.with_name(self.database_path.name + ".lock")

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environment is None else environment
        configured_data_directory = env.get("ARIA2DECK_DATA_DIR")
        if configured_data_directory is not None and not configured_data_directory.strip():
            raise DomainError(ErrorCode.CONFIGURATION_INVALID, "V2 数据目录不能为空")
        data_directory = (
            Path(configured_data_directory).expanduser()
            if configured_data_directory
            else Path.home() / ".local" / "share" / "aria2deck"
        ).resolve()
        database_value = env.get("ARIA2DECK_DATABASE_PATH")
        if database_value is not None and not database_value.strip():
            raise DomainError(ErrorCode.CONFIGURATION_INVALID, "V2 数据库路径不能为空")
        download_value = env.get("ARIA2DECK_DOWNLOAD_DIR")
        if download_value is not None and not download_value.strip():
            raise DomainError(ErrorCode.CONFIGURATION_INVALID, "下载目录不能为空")
        static_value = env.get("ARIA2DECK_STATIC_DIR")
        if static_value is not None and not static_value.strip():
            raise DomainError(ErrorCode.CONFIGURATION_INVALID, "静态站点目录不能为空")
        debug = env.get("ARIA2DECK_DEBUG", "false").lower() == "true"
        pepper = env.get("ARIA2DECK_CREDENTIAL_PEPPER")
        if not debug and (pepper is None or len(pepper) < 32):
            raise DomainError(
                ErrorCode.CONFIGURATION_INVALID,
                "生产环境必须配置至少 32 字节的凭证密钥",
            )
        nginx_locations = env.get("ARIA2DECK_NGINX_LOCATIONS_FILE", "").strip()
        # 文件由 gateway 入口脚本写入共享卷，depends_on 不保证先于应用启动，这里只校验变量。
        if not debug and not nginx_locations:
            raise DomainError(
                ErrorCode.CONFIGURATION_INVALID,
                "非调试模式必须配置 ARIA2DECK_NGINX_LOCATIONS_FILE"
                "（Nginx 下载 location 配置文件），文件下载依赖 Nginx 网关",
            )
        aria2_rpc_url = env.get(
            "ARIA2DECK_ARIA2_RPC_URL", "http://127.0.0.1:6800/jsonrpc"
        )
        aria2_rpc_secret = env.get("ARIA2DECK_ARIA2_RPC_SECRET")
        try:
            SystemSettings(
                aria2_rpc_url=aria2_rpc_url, aria2_rpc_secret=aria2_rpc_secret
            )
        except DomainError:
            raise DomainError(
                ErrorCode.CONFIGURATION_INVALID, "aria2 RPC 地址或密钥配置无效"
            ) from None
        initial_password, initial_diagnostic = _initial_password(env)
        return cls(
            database_path=(
                Path(database_value).expanduser()
                if database_value is not None
                else data_directory / "v2.db"
            ),
            download_directory=Path(
                download_value if download_value is not None else data_directory / "downloads"
            ).expanduser(),
            static_directory=Path(static_value if static_value is not None else "static"),
            debug=debug,
            aria2_rpc_url=aria2_rpc_url,
            nginx_locations_file=Path(nginx_locations).expanduser() if nginx_locations else None,
            download_connection_limits=_nginx_connection_limits(env),
            aria2_rpc_secret=aria2_rpc_secret,
            credential_pepper=pepper,
            initial_admin_password=initial_password,
            initial_admin_password_diagnostic=initial_diagnostic,
            shutdown_timeout_seconds=_shutdown_timeout_seconds(env),
            rpc_allow_all_origins=env.get("ARIA2C_RPC_ALLOW_ALL_ORIGINS", "").strip().lower()
            in {"1", "true", "yes"},
            rpc_allowed_origins=frozenset(
                origin.strip()
                for origin in env.get("ARIA2C_RPC_ALLOWED_ORIGINS", "").split(",")
                if origin.strip()
            ),
        )

    def ensure_directories(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.download_directory.mkdir(parents=True, exist_ok=True)
