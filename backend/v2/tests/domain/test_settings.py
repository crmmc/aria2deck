from __future__ import annotations

from dataclasses import replace

import pytest

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import (
    DEFAULT_SITE_TITLE,
    DOWNLOAD_CONNECTION_LIMIT_KEYS,
    PACK_COMPRESSION_THREADS_MAX,
    PACK_COMPRESSION_THREADS_MIN,
    SECRET_MASK,
    SystemSettings,
    apply_settings_patch,
    normalize_site_title,
    normalize_string_list,
    resolve_pack_compression_threads,
)

RPC_TEST_VALUE = "test-rpc-value"


@pytest.mark.parametrize(
    "field,value",
    [
        ("site_title", ""),
        ("site_title", "x" * 101),
        ("site_title", "bad\x00title"),
        ("max_task_size", -1),
        ("max_task_size", 2**63),
        ("min_free_disk", -1),
        ("min_free_disk", 2**63),
        ("aria2_rpc_secret", ""),
        ("aria2_rpc_secret", "x" * 4097),
        ("aria2_bt_stop_timeout_seconds", 0),
        ("aria2_bt_stop_timeout_seconds", 604801),
        ("pack_format", "7z"),
        ("pack_compression_level", -1),
        ("pack_compression_level", 23),
        ("pack_compression_threads", -1025),
        ("pack_compression_threads", 257),
        ("ws_reconnect_max_delay_seconds", 0),
        ("ws_reconnect_max_delay_seconds", 301),
        ("ws_reconnect_jitter_seconds", -1),
        ("ws_reconnect_jitter_seconds", 31),
        ("ws_reconnect_factor", 0),
        ("ws_reconnect_factor", 11),
        ("history_retention_days", 0),
        ("history_retention_days", 3651),
        ("tracker_refresh_interval_minutes", 1),
        ("tracker_refresh_interval_minutes", 10081),
        ("updated_at_ms", -1),
    ],
)
def test_settings_reject_each_invalid_scalar(field: str, value: object) -> None:
    with pytest.raises(DomainError) as caught:
        replace(SystemSettings(), **{field: value})
    assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/jsonrpc",
        "http:///jsonrpc",
        "http://user@example.com/jsonrpc",
        "http://:password@example.com/jsonrpc",
        "http://example.com/jsonrpc?secret=value",
        "http://example.com/jsonrpc#fragment",
        "http://example.com:invalid/jsonrpc",
        "http://[::1",
    ],
)
def test_rpc_url_rejects_ambiguous_or_unsafe_forms(url: str) -> None:
    with pytest.raises(DomainError) as caught:
        replace(SystemSettings(), aria2_rpc_url=url)
    assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "field,value",
    [
        ("tracker_fixed_list", ["udp://tracker.example"] * 5001),
        ("tracker_fixed_list", [""]),
        ("tracker_fixed_list", ["udp://tracker.example/path with space"]),
        ("tracker_fixed_list", ["ftp://tracker.example"]),
        ("tracker_fixed_list", ["udp:///missing-host"]),
        ("tracker_fixed_list", ["udp://[::1"]),
        ("tracker_remote_urls", ["ftp://example.com/list"]),
        ("download_connection_limits", {"total_connections": -1}),
        ("download_connection_limits", {"total_connections": 1001}),
        ("download_connection_limits", {"unknown_key": 1}),
    ],
)
def test_settings_reject_invalid_collections(field: str, value: object) -> None:
    with pytest.raises(DomainError) as caught:
        replace(SystemSettings(), **{field: value})
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_download_connection_limits_accept_zero_as_disabled() -> None:
    """0 值语义对齐旧版：所有档位允许 0（总量/分档=不限，匿名池=全面拒绝）。"""
    limits = {key: 0 for key in DOWNLOAD_CONNECTION_LIMIT_KEYS}
    settings = SystemSettings(download_connection_limits=limits)
    assert settings.download_connection_limits == limits


@pytest.mark.parametrize(
    "legacy_key",
    ["authenticated_per_user_connections", "authenticated_per_file_connections"],
)
def test_runtime_rejects_legacy_connection_limit_keys(legacy_key: str) -> None:
    """旧连接键已不属于运行时契约：它们只能由 schema 5 迁移转换，运行期必须按未知字段拒绝。"""
    with pytest.raises(DomainError) as caught:
        SystemSettings(download_connection_limits={legacy_key: 7})
    assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "field",
    [
        "account_security_rate_limit",
        "authenticated_api_rate_limit",
        "public_api_rate_limit",
        "share_access_rate_limit",
        "create_task_rate_limit",
        "create_torrent_rate_limit",
        "create_pack_rate_limit",
        "aria2_connection_test_rate_limit",
        "rpc_rate_limit",
        "file_search_rate_limit",
        "create_share_rate_limit",
    ],
)
def test_every_rate_limit_has_the_same_lower_boundary(field: str) -> None:
    with pytest.raises(DomainError):
        replace(SystemSettings(), **{field: 0})
    assert getattr(replace(SystemSettings(), **{field: 1_000_000}), field) == 1_000_000
    with pytest.raises(DomainError):
        replace(SystemSettings(), **{field: 1_000_001})


@pytest.mark.parametrize(
    "pack_format,level",
    [("zip", 10), ("zip", 22), ("tar.zst", 23), ("tar.zst", -1)],
)
def test_compression_level_upper_bound_follows_the_pack_format(
    pack_format: str, level: int
) -> None:
    with pytest.raises(DomainError) as caught:
        SystemSettings(pack_format=pack_format, pack_compression_level=level)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    expected_max = 9 if pack_format == "zip" else 22
    assert str(caught.value) == f"{pack_format} 打包压缩级别必须在 0 到 {expected_max} 之间"


@pytest.mark.parametrize("pack_format,level", [("zip", 0), ("zip", 9), ("tar.zst", 0), ("tar.zst", 22)])
def test_compression_level_boundaries_are_accepted(pack_format: str, level: int) -> None:
    assert SystemSettings(pack_format=pack_format, pack_compression_level=level).pack_compression_level == level


def test_compression_defaults_are_level_three_and_all_cores() -> None:
    settings = SystemSettings()
    assert settings.pack_compression_level == 3
    assert settings.pack_compression_threads == 0


@pytest.mark.parametrize(
    "value,cpu_count,expected",
    [
        (4, 8, 4),
        (PACK_COMPRESSION_THREADS_MAX, 8, 256),
        (0, 8, 8),
        (0, 1, 1),
        (0, None, 1),
        (-2, 8, 6),
        (-8, 8, 1),
        (-100, 8, 1),
        (PACK_COMPRESSION_THREADS_MIN, 8, 1),
        (-1, None, 1),
        (-5, 2, 1),
    ],
)
def test_pack_compression_threads_resolution(
    value: int, cpu_count: int | None, expected: int
) -> None:
    """正值原样；0 等于核数；负数为核数减 N；结果至少 1；核数未知按 1。"""
    assert resolve_pack_compression_threads(value, cpu_count) == expected


@pytest.mark.parametrize("threads", [PACK_COMPRESSION_THREADS_MIN, 0, PACK_COMPRESSION_THREADS_MAX])
def test_thread_setting_boundaries_are_accepted(threads: int) -> None:
    assert SystemSettings(pack_compression_threads=threads).pack_compression_threads == threads


def test_bt_stop_timeout_defaults_to_two_days() -> None:
    """默认值是两天：300 秒会让慢种子在停滞 5 分钟后被误判为失败。"""
    assert SystemSettings().aria2_bt_stop_timeout_seconds == 172800


def test_valid_boundaries_and_urls_are_accepted() -> None:
    settings = SystemSettings(
        max_task_size=2**63 - 1,
        min_free_disk=2**63 - 1,
        aria2_rpc_url="https://[::1]:65535/jsonrpc",
        aria2_rpc_secret=RPC_TEST_VALUE,
        aria2_bt_stop_timeout_seconds=604800,
        tracker_fixed_list=("http://tracker.example:80", "https://tracker.example/announce"),
        tracker_remote_urls=("https://example.com/list",),
        tracker_refresh_interval_minutes=10080,
        download_connection_limits={"total_connections": 100},
        updated_at_ms=1,
    )
    assert settings.tracker_refresh_interval_minutes == 10080
    assert replace(settings, tracker_refresh_interval_minutes=0).tracker_refresh_interval_minutes == 0
    assert replace(settings, tracker_refresh_interval_minutes=5).tracker_refresh_interval_minutes == 5


def test_normalizers_are_deterministic_and_preserve_order() -> None:
    assert normalize_site_title("  ") == DEFAULT_SITE_TITLE
    assert normalize_site_title("  Title  ") == "Title"
    assert normalize_string_list([" first ", "", "second", "first"]) == ("first", "second")
    assert normalize_string_list(("second", "first")) == ("second", "first")


def test_hidden_file_extensions_no_longer_exist_in_the_runtime_contract() -> None:
    """没有消费者的隐藏扩展名已从领域模型删除：任何入口都不能再接受它。"""
    assert "hidden_file_extensions" not in SystemSettings.__dataclass_fields__
    with pytest.raises(DomainError) as caught:
        apply_settings_patch(SystemSettings(), {"hidden_file_extensions": [".tmp"]})
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_patch_normalizes_values_and_preserves_masked_secret() -> None:
    current = replace(SystemSettings(), aria2_rpc_secret=RPC_TEST_VALUE)

    updated = apply_settings_patch(
        current,
        {
            "site_title": "  ",
            "aria2_rpc_secret": SECRET_MASK,
            "tracker_fixed_list": [
                "udp://one.example",
                "udp://one.example",
                "udp://two.example",
            ],
            "tracker_remote_urls": [],
            "max_task_size": None,
        },
    )

    assert updated.site_title == DEFAULT_SITE_TITLE
    assert updated.aria2_rpc_secret == RPC_TEST_VALUE
    assert updated.tracker_fixed_list == ("udp://one.example", "udp://two.example")
    assert updated.max_task_size == current.max_task_size
    assert apply_settings_patch(current, {}) == current


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown": 1},
        {"hidden_file_extensions": [".tmp"]},
        {"tracker_fixed_list": "udp://tracker.example"},
        {"tracker_remote_urls": "https://example.com/list"},
    ],
)
def test_patch_rejects_unknown_fields_and_ambiguous_collection_types(
    changes: dict[str, object],
) -> None:
    with pytest.raises(DomainError) as caught:
        apply_settings_patch(SystemSettings(), changes)
    assert caught.value.code is ErrorCode.INVALID_INPUT
