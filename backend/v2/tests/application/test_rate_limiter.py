from __future__ import annotations

import logging

import pytest

from aria2deck.application.settings.rate_limit import RateLimiter
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings


async def test_login_rate_limit_uses_ip_username_and_300_second_window() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=2)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    # 旧行为是 (login-user, ip, username) 桶、换 IP 即重置额度；现改为 IP 桶只按 IP 计数，
    # 账号维度改由后续 login_account_bucket 用例覆盖（同一归一化用户名跨 IP 共享失败额度）。
    limiter.check_login_ip("192.0.2.1")
    limiter.check_login_ip("192.0.2.1")
    with pytest.raises(DomainError) as caught:
        limiter.check_login_ip("192.0.2.1")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.retry_after_seconds == 300

    limiter.check_login_ip("192.0.2.2")  # 按 IP 隔离
    limiter.check_login_ip("192.0.2.2")
    now_ms = 299_999
    with pytest.raises(DomainError) as boundary:
        limiter.check_login_ip("192.0.2.2")
    assert boundary.value.retry_after_seconds == 1
    now_ms = 300_000
    limiter.check_login_ip("192.0.2.1")


async def test_login_account_bucket_accumulates_failures_across_ips_at_double_limit() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=2)  # 账号额度 2N = 4
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    ips = ("192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4")
    variants = ("Admin", "admin", " ADMIN ", "aDmIn")
    for ip, username in zip(ips, variants, strict=True):
        limiter.check_login_ip(ip)
        limiter.check_login_account(username)
        limiter.register_login_account_failure(username)
    assert limiter.login_account_failure_count("admin") == 4

    # 换一个从未用过的 IP 仍能通过 IP 检查，但账号桶已达 2N 必须拒绝。
    limiter.check_login_ip("198.51.100.9")
    with pytest.raises(DomainError) as caught:
        limiter.check_login_account(" admin ")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.retry_after_seconds == 300
    assert limiter.login_account_failure_count("admin") == 4  # 拒绝不递增

    now_ms = 299_999
    limiter.check_login_ip("198.51.100.10")
    with pytest.raises(DomainError) as boundary:
        limiter.check_login_account("admin")
    assert boundary.value.retry_after_seconds == 1
    now_ms = 300_000
    limiter.check_login_ip("198.51.100.11")
    limiter.check_login_account("admin")  # 窗口过期后放行
    assert limiter.login_account_failure_count("admin") == 0
    assert limiter.register_login_account_failure("admin") == 1  # 过期后重新计数
    assert limiter.login_account_failure_count("admin") == 1


async def test_login_account_bucket_counts_only_failures_and_success_keeps_history() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=2)  # 账号额度 2N = 4
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    for index in range(6):  # 只有尝试、没有失败登记：账号桶不计数
        limiter.check_login_ip(f"192.0.2.{index + 1}")
        limiter.check_login_account("admin")
    assert limiter.login_account_failure_count("admin") == 0

    for index in range(3):  # 2N - 1 = 3 次失败
        limiter.check_login_ip(f"198.51.100.{index + 1}")
        limiter.check_login_account("admin")
        limiter.register_login_account_failure("admin")
    assert limiter.login_account_failure_count("admin") == 3

    limiter.check_login_ip("198.51.100.10")  # 成功登录：只通过检查，不登记失败
    limiter.check_login_account("admin")
    assert limiter.login_account_failure_count("admin") == 3  # 成功不增加也不清零

    limiter.check_login_ip("198.51.100.11")
    limiter.check_login_account("admin")
    limiter.register_login_account_failure("admin")
    assert limiter.login_account_failure_count("admin") == 4  # 2N - 1 失败 + 成功 + 1 失败 = 2N

    limiter.check_login_ip("198.51.100.12")
    with pytest.raises(DomainError) as caught:
        limiter.check_login_account("admin")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert limiter.login_account_failure_count("admin") == 4  # 成功登录没有清零历史失败


async def test_login_account_bucket_isolates_accounts_and_normalizes_username() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=1)  # 账号额度 2N = 2
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.register_login_account_failure("alice")
    limiter.register_login_account_failure(" ALICE ")
    limiter.register_login_account_failure("bob")
    assert limiter.login_account_failure_count("Alice") == 2
    assert limiter.login_account_failure_count("bob") == 1
    assert limiter.login_account_failure_count("carol") == 0

    with pytest.raises(DomainError) as caught:
        limiter.check_login_account("Alice")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    limiter.check_login_account("bob")  # 未达上限的另一个账号不受影响
    limiter.register_login_account_failure("bob")
    with pytest.raises(DomainError):
        limiter.check_login_account("bob")
    limiter.check_login_account("carol")

    # IP 桶与账号桶彼此独立：IP 桶耗尽不改变账号桶计数，新 IP 也不能绕过账号桶上限。
    limiter.check_login_ip("192.0.2.50")
    with pytest.raises(DomainError):
        limiter.check_login_ip("192.0.2.50")
    assert limiter.login_account_failure_count("alice") == 2
    assert limiter.login_account_failure_count("dave") == 0
    limiter.check_login_ip("192.0.2.51")  # 全新 IP 桶
    with pytest.raises(DomainError):
        limiter.check_login_account("Alice")  # 账号桶仍独立生效


async def test_login_account_bucket_warning_contains_only_bucket_type_and_hit_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now_ms = 123_456
    settings = SystemSettings(account_security_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)
    limiter.register_login_account_failure("SecretUser")
    limiter.register_login_account_failure("SecretUser")

    with caplog.at_level(logging.WARNING, logger="aria2deck.application.settings.rate_limit"):
        with pytest.raises(DomainError):
            limiter.check_login_account("SecretUser")

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [
        f"登录限流触发 bucket=login-user hit_at_ms={now_ms}"
    ]
    assert "SecretUser" not in caplog.text
    assert "secretuser" not in caplog.text


async def test_login_account_bucket_is_reclaimed_by_amortized_sweep() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=10_000)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.register_login_account_failure("admin")
    key = ("login-user", "admin")
    assert key in limiter._buckets
    now_ms = 300_000
    for _ in range(64):
        limiter.check_public("198.51.100.1")

    assert key not in limiter._buckets
    assert key not in limiter._queued_keys
    assert key not in limiter._sweep_keys
    assert limiter.login_account_failure_count("admin") == 0


async def test_create_user_rate_limit_uses_independent_ip_bucket_and_300_second_window() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=2)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_create_user("192.0.2.1")
    limiter.check_create_user("192.0.2.1")
    with pytest.raises(DomainError) as caught:
        limiter.check_create_user("192.0.2.1")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.retry_after_seconds == 300

    limiter.check_login_ip("192.0.2.1")  # 与登录 IP 桶隔离
    limiter.check_create_user("192.0.2.2")  # 按 IP 隔离
    limiter.check_create_user("192.0.2.2")
    now_ms = 299_999
    with pytest.raises(DomainError) as boundary:
        limiter.check_create_user("192.0.2.2")
    assert boundary.value.retry_after_seconds == 1
    now_ms = 300_000
    limiter.check_create_user("192.0.2.1")


async def test_password_change_rate_limit_uses_user_bucket_latest_settings_and_window() -> None:
    now_ms = 0
    settings = SystemSettings(account_security_rate_limit=2, authenticated_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_password_change(user_id=1)
    limiter.check_password_change(user_id=1)
    with pytest.raises(DomainError) as caught:
        limiter.check_password_change(user_id=1)
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert str(caught.value) == "请求过于频繁，请稍后重试"
    assert caught.value.retry_after_seconds == 300

    limiter.check_password_change(user_id=2)  # 不同用户有独立额度
    limiter.check_authenticated(user_id=1)  # 普通已登录桶与改密桶独立
    with pytest.raises(DomainError):
        limiter.check_authenticated(user_id=1)

    settings = SystemSettings(account_security_rate_limit=1, authenticated_api_rate_limit=1)
    with pytest.raises(DomainError):  # 调低设置立即作用于用户 2 的第二次尝试
        limiter.check_password_change(user_id=2)

    now_ms = 299_999
    with pytest.raises(DomainError) as boundary:
        limiter.check_password_change(user_id=1)
    assert boundary.value.retry_after_seconds == 1
    now_ms = 300_000
    limiter.check_password_change(user_id=1)  # 五分钟后开启新窗口


async def test_authenticated_rate_limit_shares_one_60_second_bucket_per_user() -> None:
    now_ms = 0
    settings = SystemSettings(authenticated_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_authenticated(user_id=1)
    with pytest.raises(DomainError):
        limiter.check_authenticated(user_id=1)
    limiter.check_authenticated(user_id=2)

    now_ms = 59_000
    with pytest.raises(DomainError) as caught:
        limiter.check_authenticated(user_id=2)
    assert caught.value.retry_after_seconds == 1
    now_ms = 60_000
    limiter.check_authenticated(user_id=1)


async def test_rate_limit_reads_the_latest_settings() -> None:
    settings = SystemSettings(authenticated_api_rate_limit=2)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: 0)
    limiter.check_authenticated(user_id=1)

    settings = SystemSettings(authenticated_api_rate_limit=1)
    with pytest.raises(DomainError):
        limiter.check_authenticated(user_id=1)


@pytest.mark.parametrize(
    "method_name,setting_name,kwargs,window_seconds",
    [
        ("check_login_ip", "account_security_rate_limit", {"ip": "192.0.2.1"}, 300),
        ("check_create_user", "account_security_rate_limit", {"ip": "192.0.2.1"}, 300),
        ("check_password_change", "account_security_rate_limit", {"user_id": 1}, 300),
        ("check_authenticated", "authenticated_api_rate_limit", {"user_id": 1}, 60),
        ("check_public", "public_api_rate_limit", {"ip": "192.0.2.1"}, 60),
        ("check_auth_failure", "public_api_rate_limit", {"ip": "192.0.2.1"}, 60),
        ("check_share_access", "share_access_rate_limit", {"ip": "192.0.2.1"}, 60),
        ("check_create_task", "create_task_rate_limit", {"user_id": 1}, 60),
        ("check_create_torrent", "create_torrent_rate_limit", {"user_id": 1}, 60),
        ("check_create_pack", "create_pack_rate_limit", {"user_id": 1}, 60),
        ("check_aria2_test", "aria2_connection_test_rate_limit", {"user_id": 1}, 60),
        ("check_rpc", "rpc_rate_limit", {"user_id": 1}, 60),
        ("check_rpc_auth_failure", "rpc_rate_limit", {"ip": "192.0.2.1"}, 60),
        ("check_file_search", "file_search_rate_limit", {"user_id": 1}, 60),
        ("check_create_share", "create_share_rate_limit", {"user_id": 1}, 60),
    ],
)
async def test_every_rate_limiter_method_enforces_its_non_default_setting(
    method_name: str,
    setting_name: str,
    kwargs: dict[str, object],
    window_seconds: int,
) -> None:
    settings = SystemSettings(**{setting_name: 1})
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: 0)
    check = getattr(limiter, method_name)

    check(**kwargs)
    with pytest.raises(DomainError) as caught:
        check(**kwargs)

    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.retry_after_seconds == window_seconds


async def test_public_and_share_access_limits_use_independent_ip_buckets() -> None:
    settings = SystemSettings(public_api_rate_limit=1, share_access_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: 0)

    limiter.check_public("192.0.2.1")
    limiter.check_share_access("192.0.2.1")

    with pytest.raises(DomainError):
        limiter.check_public("192.0.2.1")
    with pytest.raises(DomainError):
        limiter.check_share_access("192.0.2.1")


async def test_auth_failure_limit_uses_own_ip_bucket_at_the_public_limit() -> None:
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: 0)

    limiter.check_public("192.0.2.1")
    limiter.check_auth_failure("192.0.2.1")  # 与同 IP 的匿名公开桶隔离
    limiter.check_auth_failure("192.0.2.2")  # 按 IP 隔离

    with pytest.raises(DomainError) as caught:
        limiter.check_auth_failure("192.0.2.1")
    assert caught.value.code is ErrorCode.RATE_LIMITED
    assert caught.value.retry_after_seconds == 60
    limiter.check_authenticated(user_id=1)  # 认证失败桶不计入用户额度


async def test_expired_buckets_are_reclaimed_after_sweep() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=5)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    for index in range(300):
        limiter.check_public(f"192.0.2.{index}")
    assert len(limiter._buckets) == 300

    now_ms = 60_000  # 300 个窗口全部过期
    for _ in range(192):  # ≥ ⌈301/128⌉ × 64 次检查，保证 3 轮完整清扫
        try:
            limiter.check_public("198.51.100.1")
        except DomainError:
            pass  # limit=5，拒绝路径也必须驱动清扫

    assert len(limiter._buckets) == 1  # 修复前此处为 301：过期桶永久驻留
    assert ("public-api", "198.51.100.1") in limiter._buckets


async def test_semantic_anchor_rejection_keeps_window_start_and_retry() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_public("192.0.2.1")
    for advance_ms, expected_retry in ((30_000, 30), (59_000, 1), (59_999, 1)):
        now_ms = advance_ms
        with pytest.raises(DomainError) as caught:
            limiter.check_public("192.0.2.1")
        assert caught.value.retry_after_seconds == expected_retry
    now_ms = 60_000  # 恰好在窗口边界 → 新窗口放行
    limiter.check_public("192.0.2.1")


async def test_semantic_anchor_expired_key_reappears_as_new_window() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_public("192.0.2.1")
    with pytest.raises(DomainError):
        limiter.check_public("192.0.2.1")
    now_ms = 60_000
    limiter.check_public("192.0.2.1")  # 过期后重新出现的键按新窗口处理
    with pytest.raises(DomainError) as caught:
        limiter.check_public("192.0.2.1")
    assert caught.value.retry_after_seconds == 60


async def test_semantic_anchor_interleaved_keys_do_not_share_windows() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=2)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_public("192.0.2.1")
    limiter.check_public("192.0.2.1")
    for index in range(500):  # 500 个旁路键（修复后会触发多轮清扫）不得影响受害键
        limiter.check_public(f"198.51.100.{index % 250}.{index // 250}")
    with pytest.raises(DomainError) as caught:
        limiter.check_public("192.0.2.1")
    assert caught.value.retry_after_seconds == 60  # 窗口起点未被旁路键或拒绝移动
    now_ms = 60_000
    limiter.check_public("192.0.2.1")


SCOPE_SWEEP_CASES = [
    ("check_login_ip", {"ip": "192.0.2.1"}, 300),
    ("check_create_user", {"ip": "192.0.2.1"}, 300),
    ("check_password_change", {"user_id": 1}, 300),
    ("check_authenticated", {"user_id": 1}, 60),
    ("check_public", {"ip": "192.0.2.1"}, 60),
    ("check_auth_failure", {"ip": "192.0.2.1"}, 60),
    ("check_create_task", {"user_id": 1}, 60),
    ("check_create_torrent", {"user_id": 1}, 60),
    ("check_create_pack", {"user_id": 1}, 60),
    ("check_create_share", {"user_id": 1}, 60),
    ("check_file_search", {"user_id": 1}, 60),
    ("check_aria2_test", {"user_id": 1}, 60),
    ("check_rpc", {"user_id": 1}, 60),
    ("check_rpc_auth_failure", {"ip": "192.0.2.1"}, 60),
    ("check_share_access", {"ip": "192.0.2.1"}, 60),
]


@pytest.mark.parametrize("method_name,kwargs,window_seconds", SCOPE_SWEEP_CASES)
async def test_sweep_lifecycle_covers_every_rate_limit_scope(
    method_name: str,
    kwargs: dict[str, object],
    window_seconds: int,
) -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1, account_security_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)
    check = getattr(limiter, method_name)

    check(**kwargs)  # 造一个该 scope 的活跃桶
    now_ms = window_seconds * 1000  # 推进越过该 scope 的窗口
    pump_key = "198.51.100.1"
    for _ in range(256):  # 4 轮清扫，足以清空任意小队列
        try:
            limiter.check_public(pump_key)
        except DomainError:
            pass
    scope_keys = [key for key in limiter._buckets if key != ("public-api", pump_key)]
    assert scope_keys == []  # 该 scope 的过期桶已被清理
    assert list(limiter._buckets) == [("public-api", pump_key)]


async def test_sweep_lifecycle_active_bucket_survives_high_churn() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=10_000)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    victim_checks = 0
    for index in range(500):
        limiter.check_public(f"198.51.100.{index % 250}.{index // 250}")
        if index % 10 == 0:
            limiter.check_public("192.0.2.1")
            victim_checks += 1

    victim = limiter._buckets[("public-api", "192.0.2.1")]
    assert victim == (0, victim_checks, 60_000)  # 计数与窗口起点精确不变
    assert len(limiter._buckets) == 501
    assert len(limiter._sweep_keys) == 501  # 不变量 I1：字典/队列/集合三方一致
    assert len(limiter._queued_keys) == 501


@pytest.mark.parametrize("stale_count", [1, 127, 128, 129, 300])
async def test_sweep_lifecycle_expired_bucket_deleted_within_bounded_ops(
    stale_count: int,
) -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    for index in range(stale_count):
        limiter.check_public(f"192.0.2.{index}")
    now_ms = 60_000
    pump_ops = -(-(stale_count + 1) // 128) * 64  # ⌈队列/128⌉ × 64 次检查
    for _ in range(pump_ops):
        try:
            limiter.check_public("198.51.100.1")
        except DomainError:
            pass
    remaining_stale = [
        key for key in limiter._buckets if key != ("public-api", "198.51.100.1")
    ]
    assert remaining_stale == []  # 过期桶在声明的上界内全部删除
    assert list(limiter._buckets) == [("public-api", "198.51.100.1")]


async def test_sweep_lifecycle_stray_bucket_removed_externally_is_tolerated() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_public("192.0.2.1")  # 入队后被外部移除（模拟不变量被破坏）
    limiter.check_public("192.0.2.2")  # 过期键，正常等待清扫
    del limiter._buckets[("public-api", "192.0.2.1")]
    now_ms = 60_000
    for _ in range(64):  # 触发一轮清扫：stray 键走防御分支，过期键被删除
        try:
            limiter.check_public("198.51.100.1")
        except DomainError:
            pass
    assert ("public-api", "192.0.2.2") not in limiter._buckets  # 正常过期键被清理
    assert ("public-api", "192.0.2.1") not in limiter._queued_keys  # stray 标记已丢弃
    limiter.check_public("192.0.2.1")  # 重建：标记重新加入，队列中恰好出现一次
    assert sum(1 for queued in limiter._sweep_keys if queued == ("public-api", "192.0.2.1")) == 1
    for _ in range(64):
        try:
            limiter.check_public("198.51.100.2")
        except DomainError:
            pass
    assert len(limiter._queued_keys) == len(limiter._sweep_keys) == len(limiter._buckets)


async def test_sweep_lifecycle_recreated_key_does_not_duplicate_queue_entry() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_public("192.0.2.1")  # 创建并入队
    del limiter._buckets[("public-api", "192.0.2.1")]  # 外部移除，队列标记仍在
    limiter.check_public("192.0.2.1")  # 重建：标记仍在 → 不重复入队
    assert len(limiter._buckets) == 1
    assert len(limiter._sweep_keys) == 1
    assert len(limiter._queued_keys) == 1


async def test_sweep_lifecycle_window_reuse_keeps_single_queue_entry() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    key = ("public-api", "192.0.2.1")
    for _ in range(4):  # 同一键跨 4 个窗口原地复用
        limiter.check_public("192.0.2.1")
        now_ms += 60_000
    assert len(limiter._sweep_keys) == 1  # 原地重置不重复入队
    for _ in range(64):  # 触发清扫：过期键删除、标记出队
        try:
            limiter.check_public("198.51.100.1")
        except DomainError:
            pass
    assert key not in limiter._buckets
    assert len(limiter._queued_keys) == len(limiter._sweep_keys)


async def test_sweep_bounds_high_cardinality_full_reclaim() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    churn_keys = [f"203.0.113.{index % 256}.{index // 256}" for index in range(10_000)]
    for ip in churn_keys:
        limiter.check_public(ip)
    assert len(limiter._buckets) == 10_000

    now_ms = 60_000
    pump_ops = -(-10_001 // 128) * 64  # 上界内必清空：79 × 64 次检查
    for _ in range(pump_ops):
        try:
            limiter.check_public("198.51.100.1")
        except DomainError:
            pass
    assert len(limiter._buckets) == 1  # 10 万级以内同公式：内存随活跃键数收敛
    assert len(limiter._sweep_keys) == len(limiter._queued_keys) == 1


async def test_sweep_bounds_interleaved_active_and_expired_keys() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=10_000)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    for index in range(2_000):
        limiter.check_public(f"203.0.113.{index % 256}.{index // 256}")
    now_ms = 60_000  # B 集合（2000 键）全部过期，A 集合仍活跃
    pump_ops = -(-2_004 // 128) * 64
    for index in range(pump_ops):
        limiter.check_public(f"192.0.2.{index % 3 + 1}")  # 3 个活跃键持续访问
    assert len(limiter._buckets) == 3  # 过期键清空后只剩活跃集合，计数精确
    for suffix in (1, 2, 3):
        bucket = limiter._buckets[("public-api", f"192.0.2.{suffix}")]
        assert bucket[1] == pump_ops // 3 + (1 if suffix <= pump_ops % 3 else 0)


async def test_sweep_bounds_empty_and_tiny_limiter_unaffected() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=1)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    for _ in range(192):  # 空队列上触发 3 轮清扫，不得出错也不得产生状态
        try:
            limiter.check_public("192.0.2.1")
        except DomainError:
            pass
    assert len(limiter._buckets) == 1
    assert len(limiter._sweep_keys) == len(limiter._queued_keys) == 1


async def test_share_lockout_failure_counter_accumulates_per_code_and_resets_after_one_hour() -> None:
    now_ms = 0
    limiter = RateLimiter(settings=lambda: SystemSettings(), clock_ms=lambda: now_ms)

    assert limiter.share_password_failure_count("code-a") == 0
    assert [limiter.register_share_password_failure("code-a") for _ in range(50)] == list(range(1, 51))
    assert limiter.register_share_password_failure("code-b") == 1
    assert limiter.share_password_failure_count("code-a") == 50
    # 读取失败次数不递增、不延长窗口：反复读取保持原值。
    assert limiter.share_password_failure_count("code-a") == 50

    now_ms = 3_599_999
    assert limiter.share_password_failure_count("code-a") == 50
    assert limiter.register_share_password_failure("code-a") == 51
    now_ms = 3_600_000
    assert limiter.share_password_failure_count("code-a") == 0
    assert limiter.register_share_password_failure("code-a") == 1
    assert limiter.share_password_failure_count("code-b") == 0


async def test_share_lockout_counter_keeps_ip_buckets_independent() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=10, share_access_rate_limit=10)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.check_share_access("192.0.2.1")
    assert limiter.register_share_password_failure("code-a") == 1
    limiter.check_share_access("192.0.2.2")
    assert limiter.register_share_password_failure("code-a") == 2
    limiter.check_public("192.0.2.1")
    assert limiter.register_share_password_failure("code-a") == 3
    assert ("share-password-fail", "code-a") in limiter._buckets
    assert ("share-password-fail", "code-a") not in {
        ("share-access", "192.0.2.1"),
        ("share-access", "192.0.2.2"),
        ("public-api", "192.0.2.1"),
    }
    for _ in range(5):
        limiter.check_share_access("192.0.2.1")
    assert limiter.share_password_failure_count("code-a") == 3


async def test_share_lockout_failure_bucket_is_reclaimed_by_amortized_sweep() -> None:
    now_ms = 0
    settings = SystemSettings(public_api_rate_limit=10_000)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: now_ms)

    limiter.register_share_password_failure("code-a")
    key = ("share-password-fail", "code-a")
    assert key in limiter._buckets
    now_ms = 3_600_000
    for _ in range(64):
        limiter.check_public("198.51.100.1")

    assert key not in limiter._buckets
    assert key not in limiter._queued_keys
    assert key not in limiter._sweep_keys
    assert limiter.share_password_failure_count("code-a") == 0
