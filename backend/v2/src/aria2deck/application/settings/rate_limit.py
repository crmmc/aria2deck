from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable

from ...domain.errors import DomainError, ErrorCode
from ...domain.settings import SystemSettings
from ...domain.shares import SHARE_PASSWORD_FAILURE_WINDOW_MS

logger = logging.getLogger(__name__)

_AUTHENTICATED_WINDOW_MS = 60_000
_LOGIN_WINDOW_MS = 300_000
_LOGIN_ACCOUNT_LIMIT_MULTIPLIER = 2
# 摊销清扫边界：每 64 次检查触发一轮、每轮至多处理 128 个键，
# 清扫摊销 ≤2 次桶读/请求（不含 _check 自身的 1 次 get），过期桶在 ⌈队列长度/128⌉×64 次检查内删除。
_SWEEP_INTERVAL = 64
_SWEEP_BATCH_SIZE = 128


class RateLimiter:
    def __init__(
        self, *, settings: Callable[[], SystemSettings], clock_ms: Callable[[], int]
    ) -> None:
        self.settings = settings
        self.clock_ms = clock_ms
        self._buckets: dict[tuple[str, ...], tuple[int, int, int]] = {}
        self._sweep_keys: deque[tuple[str, ...]] = deque()
        self._queued_keys: set[tuple[str, ...]] = set()
        self._operations_since_sweep = 0

    def check_login_ip(self, ip: str) -> None:
        """登录来源 IP 桶：每次尝试都计数，限制单 IP 的密码哈希算力消耗。"""
        self._check(
            ("login-ip", ip),
            self.settings().account_security_rate_limit,
            _LOGIN_WINDOW_MS,
        )

    def check_login_account(self, username: str) -> None:
        """账号失败桶达到上限时拒绝：不递增计数，只记脱敏 warning。"""
        now_ms = self.clock_ms()
        limit = self.settings().account_security_rate_limit * _LOGIN_ACCOUNT_LIMIT_MULTIPLIER
        active = self._active_window(
            self._buckets.get(self._login_account_key(username)), _LOGIN_WINDOW_MS, now_ms
        )
        if active is None or active[1] < limit:
            return
        window_started_ms, _ = active
        logger.warning("登录限流触发 bucket=login-user hit_at_ms=%s", now_ms)
        retry_ms = window_started_ms + _LOGIN_WINDOW_MS - now_ms
        raise DomainError(
            ErrorCode.RATE_LIMITED,
            "请求过于频繁，请稍后重试",
            retry_after_seconds=max(1, (retry_ms + 999) // 1000),
        )

    def login_account_failure_count(self, username: str) -> int:
        """仅读取账号桶当前窗口内的失败次数，不递增也不延长窗口。"""
        return self._current_count(self._login_account_key(username), _LOGIN_WINDOW_MS)

    def register_login_account_failure(self, username: str) -> int:
        """登记一次预期认证失败并返回递增后的计数（不因达上限抛错）。"""
        return self._increase_count(self._login_account_key(username), _LOGIN_WINDOW_MS)

    def _login_account_key(self, username: str) -> tuple[str, ...]:
        return ("login-user", username.strip().casefold())

    def check_create_user(self, ip: str) -> None:
        self._check(
            ("create-user-ip", ip),
            self.settings().account_security_rate_limit,
            _LOGIN_WINDOW_MS,
        )

    def check_password_change(self, *, user_id: int) -> None:
        """改密按用户尝试计数，成功、失败与初始密码分支共用账户安全额度。"""
        self._check(
            ("password-change", str(user_id)),
            self.settings().account_security_rate_limit,
            _LOGIN_WINDOW_MS,
        )

    def check_authenticated(self, *, user_id: int) -> None:
        self._check(
            ("authenticated-api", str(user_id)),
            self.settings().authenticated_api_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_public(self, ip: str) -> None:
        self._check(
            ("public-api", ip),
            self.settings().public_api_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_auth_failure(self, ip: str) -> None:
        # 认证失败按来源 IP 计数，上限沿用公共限流：有效凭证只走用户桶，不与匿名请求连坐。
        self._check(
            ("auth-fail", ip),
            self.settings().public_api_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_create_task(self, *, user_id: int) -> None:
        self._check(
            ("create-task", str(user_id)),
            self.settings().create_task_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_create_torrent(self, *, user_id: int) -> None:
        self._check(
            ("create-torrent", str(user_id)),
            self.settings().create_torrent_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_file_search(self, *, user_id: int) -> None:
        self._check(
            ("file-search", str(user_id)),
            self.settings().file_search_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_create_pack(self, *, user_id: int) -> None:
        self._check(
            ("create-pack", str(user_id)),
            self.settings().create_pack_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_create_share(self, *, user_id: int) -> None:
        self._check(
            ("create-share", str(user_id)),
            self.settings().create_share_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_aria2_test(self, *, user_id: int) -> None:
        self._check(
            ("aria2-test", str(user_id)),
            self.settings().aria2_connection_test_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_rpc(self, *, user_id: int) -> None:
        self._check(
            ("rpc-user", str(user_id)),
            self.settings().rpc_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_rpc_auth_failure(self, ip: str) -> None:
        self._check(
            ("rpc-auth-fail", ip),
            self.settings().rpc_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def check_share_access(self, ip: str) -> None:
        self._check(
            ("share-access", ip),
            self.settings().share_access_rate_limit,
            _AUTHENTICATED_WINDOW_MS,
        )

    def register_share_password_failure(self, code: str) -> int:
        """按分享码累计窗口内验密失败次数并返回递增后的计数（不因达上限抛错）。"""
        return self._increase_count(
            ("share-password-fail", code), SHARE_PASSWORD_FAILURE_WINDOW_MS
        )

    def share_password_failure_count(self, code: str) -> int:
        """仅读取分享码在当前窗口内的失败次数，不递增也不延长窗口。"""
        return self._current_count(
            ("share-password-fail", code), SHARE_PASSWORD_FAILURE_WINDOW_MS
        )

    def _record_operation(self, now_ms: int) -> None:
        self._operations_since_sweep += 1
        if self._operations_since_sweep >= _SWEEP_INTERVAL:
            self._operations_since_sweep = 0
            self._sweep(now_ms)

    def _active_window(
        self, bucket: tuple[int, int, int] | None, window_ms: int, now_ms: int
    ) -> tuple[int, int] | None:
        """读取未过期窗口的 (起点, 计数)；不存在或已过期返回 None。"""
        if bucket is None:
            return None
        window_started_ms, count, _ = bucket
        if now_ms >= window_started_ms + window_ms:
            return None
        return window_started_ms, count

    def _current_count(self, key: tuple[str, ...], window_ms: int) -> int:
        bucket = self._buckets.get(key)
        if bucket is None:
            return 0
        active = self._active_window(bucket, window_ms, self.clock_ms())
        return active[1] if active is not None else 0

    def _increase_count(self, key: tuple[str, ...], window_ms: int) -> int:
        """在 key 的当前窗口内递增计数并返回新值；窗口过期则从 1 重新开始。"""
        now_ms = self.clock_ms()
        self._record_operation(now_ms)
        active = self._active_window(self._buckets.get(key), window_ms, now_ms)
        if active is None:
            self._buckets[key] = (now_ms, 1, window_ms)
            self._queue_key(key)
            return 1
        window_started_ms, count = active
        self._buckets[key] = (window_started_ms, count + 1, window_ms)
        return count + 1

    def _queue_key(self, key: tuple[str, ...]) -> None:
        if key not in self._queued_keys:
            self._queued_keys.add(key)
            self._sweep_keys.append(key)

    def _sweep(self, now_ms: int) -> None:
        for _ in range(min(_SWEEP_BATCH_SIZE, len(self._sweep_keys))):
            key = self._sweep_keys.popleft()
            bucket = self._buckets.get(key)
            if bucket is None:
                self._queued_keys.discard(key)  # 桶已被外部移除，丢弃队列标记
                continue
            window_started_ms, _, window_ms = bucket
            if now_ms >= window_started_ms + window_ms:
                del self._buckets[key]
                self._queued_keys.discard(key)
            else:
                self._sweep_keys.append(key)  # 标记保留：键在队列中仍恰好出现一次

    def _check(self, key: tuple[str, ...], limit: int, window_ms: int) -> None:
        now_ms = self.clock_ms()
        self._record_operation(now_ms)
        bucket = self._buckets.get(key)
        if bucket is None:
            self._buckets[key] = (now_ms, 1, window_ms)
            self._queue_key(key)
            return
        window_started_ms, count, _ = bucket
        if now_ms >= window_started_ms + window_ms:
            self._buckets[key] = (now_ms, 1, window_ms)
            return
        if count >= limit:
            retry_ms = window_started_ms + window_ms - now_ms
            raise DomainError(
                ErrorCode.RATE_LIMITED,
                "请求过于频繁，请稍后重试",
                retry_after_seconds=max(1, (retry_ms + 999) // 1000),
            )
        self._buckets[key] = (window_started_ms, count + 1, window_ms)
