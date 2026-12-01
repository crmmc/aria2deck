from __future__ import annotations

import pytest

from aria2deck.application.library.download_links import DownloadLinkStore
from aria2deck.domain.errors import DomainError, ErrorCode

MINUTE = 60 * 1000
HOUR = 60 * MINUTE


class FakeClock:
    def __init__(self, now_ms: int = 1_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, milliseconds: int) -> None:
        self.now_ms += milliseconds


def _issue(
    store: DownloadLinkStore,
    *,
    user_id: int = 1,
    file_id: int = 1,
    path: str | None = None,
    credential_generation: int = 0,
) -> str:
    return store.issue(
        user_id=user_id,
        file_id=file_id,
        path=path,
        credential_generation=credential_generation,
    )


def test_verify_returns_grant_and_slides_idle_window_on_each_hit() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock)
    token = _issue(store, file_id=7, path="docs/a.pdf", credential_generation=3)

    # 连续命中：每次都把静置窗口重新拉满 30 分钟；若不滑动，58 分钟处早已失效。
    for _ in range(20):
        clock.advance(29 * MINUTE)
        grant = store.verify(token)
        assert grant is not None
        assert (grant.user_id, grant.file_id, grant.path) == (1, 7, "docs/a.pdf")
        assert grant.credential_generation == 3


def test_idle_expiry_hits_exact_boundary_and_removes_entry() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock)
    token = _issue(store)

    clock.advance(30 * MINUTE - 1)
    assert store.verify(token) is not None

    clock.advance(30 * MINUTE)
    assert store.verify(token) is None
    # 过期条目已被删除（含反向索引），而不是留在表里等容量淘汰。
    assert store.revoke_user(1) == 0


def test_max_lifetime_caps_even_with_continuous_use() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock)
    token = _issue(store)

    for _ in range(24):  # 24 × 29 分钟 = 11.6 小时，一直在滑动续期。
        clock.advance(29 * MINUTE)
        assert store.verify(token) is not None

    clock.advance(12 * HOUR - clock.now_ms + 1_000)
    assert store.verify(token) is None


def test_max_lifetime_wins_when_idle_window_is_wider() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock, idle_ms=24 * HOUR, max_ms=HOUR)
    token = _issue(store)

    clock.advance(HOUR - 1)
    assert store.verify(token) is not None
    clock.advance(1)
    assert store.verify(token) is None


def test_capacity_evicts_least_recently_used_entry() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock, capacity=2)
    first = _issue(store, file_id=1)
    second = _issue(store, file_id=2)

    assert store.verify(first) is not None  # first 变成最近使用，second 成为 LRU。
    third = _issue(store, file_id=3)

    assert store.verify(second) is None
    assert store.verify(first) is not None
    assert store.verify(third) is not None


def test_capacity_evicts_oldest_when_nothing_was_touched() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock, capacity=2)
    first = _issue(store, file_id=1)
    second = _issue(store, file_id=2)
    third = _issue(store, file_id=3)

    assert store.verify(first) is None
    assert store.verify(second) is not None
    assert store.verify(third) is not None


def test_issue_sweeps_expired_entries_before_lru_eviction() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock, capacity=2, idle_ms=HOUR, max_ms=HOUR)
    stale = _issue(store, file_id=1)
    clock.advance(31 * MINUTE)
    fresh = _issue(store, file_id=2)
    clock.advance(19 * MINUTE)
    assert store.verify(stale) is not None  # stale 成为最近使用；若按 LRU 淘汰会误删 fresh。

    clock.advance(11 * MINUTE)  # stale 到达 60 分钟最大存活 → 过期；fresh 30 分钟 → 仍有效。
    third = _issue(store, file_id=3)  # 容量打满：先清扫过期条目，再考虑 LRU。

    assert store.verify(stale) is None
    assert store.verify(fresh) is not None
    assert store.verify(third) is not None


def test_issued_tokens_are_unique() -> None:
    store = DownloadLinkStore(clock_ms=FakeClock())
    tokens = {_issue(store, file_id=index) for index in range(100)}
    assert len(tokens) == 100


def test_revoke_user_removes_only_target_user_and_keeps_index_consistent() -> None:
    clock = FakeClock()
    store = DownloadLinkStore(clock_ms=clock, capacity=3)
    mine_a = _issue(store, user_id=1, file_id=1)
    mine_b = _issue(store, user_id=1, file_id=2)
    theirs = _issue(store, user_id=2, file_id=3)

    assert store.verify(mine_a) is not None
    assert store.revoke_user(1) == 2
    assert store.verify(mine_a) is None
    assert store.verify(mine_b) is None
    assert store.verify(theirs) is not None

    # 反向索引与主表一致：只剩 1 条时再签发不应触发 LRU 淘汰。
    third = _issue(store, user_id=3, file_id=4)
    assert store.verify(theirs) is not None
    assert store.verify(third) is not None
    assert store.revoke_user(1) == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capacity": 0},
        {"idle_ms": 0},
        {"max_ms": 0},
    ],
)
def test_constructor_rejects_non_positive_limits(kwargs: dict[str, int]) -> None:
    with pytest.raises(DomainError) as caught:
        DownloadLinkStore(clock_ms=FakeClock(), **kwargs)
    assert caught.value.code is ErrorCode.INVALID_INPUT
