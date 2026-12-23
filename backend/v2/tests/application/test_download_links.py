"""临时下载链接：摘要键 TTL 缓存、签发持久化、验证恢复、负缓存与过期清理。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import event, text

from aria2deck.application.library.download_links import (
    DownloadLinkService,
    DownloadLinkStore,
    LinkCheck,
    LinkIssued,
    LinkRejected,
    LinkRequest,
)
from aria2deck.application.library.link_janitor import DownloadLinkJanitor
from aria2deck.application.library.models import LINK_IDLE_MS, LINK_MAX_MS, LinkRecord
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.download_links import DownloadLinkRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

MINUTE = 60 * 1000
HOUR = 60 * MINUTE


class FakeClock:
    def __init__(self, now_ms: int = 1_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, milliseconds: int) -> None:
        self.now_ms += milliseconds


def _digest(token: str) -> str:
    """测试用摘要：只需稳定、与原始 token 不可互推，用途隔离由 CredentialManager 的用例覆盖。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _store(clock: FakeClock, **kwargs: int) -> DownloadLinkStore:
    return DownloadLinkStore(clock_ms=clock, digest=_digest, **kwargs)


@dataclass
class Harness:
    database: SQLiteDatabase
    path: Path
    clock: FakeClock
    store: DownloadLinkStore
    service: DownloadLinkService
    janitor: DownloadLinkJanitor

    def restarted(self) -> DownloadLinkService:
        """模拟进程重启：同一数据库、全新进程内缓存。"""
        self.store = _store(self.clock)
        return DownloadLinkService(
            uow_factory=lambda: SQLiteUnitOfWork(self.database),
            read_factory=lambda: SQLiteReadSession(self.database),
            repository_factory=lambda uow: ContentRepository(uow.connection),
            token_repository_factory=lambda uow: DownloadLinkRepository(uow.connection),
            store=self.store,
        )


async def _setup(tmp_path: Path) -> Harness:
    path = tmp_path / "v2.db"
    database = SQLiteDatabase(path)
    await initialize_database(database)
    clock = FakeClock()
    store = _store(clock)
    service = DownloadLinkService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        token_repository_factory=lambda uow: DownloadLinkRepository(uow.connection),
        store=store,
    )
    janitor = DownloadLinkJanitor(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        token_repository_factory=lambda uow: DownloadLinkRepository(uow.connection),
        store=store,
    )
    return Harness(database, path, clock, store, service, janitor)


async def _create_user(database: SQLiteDatabase, username: str = "admin") -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash="ab" * 32,
            is_admin=True,
            quota_bytes=1000,
            now_ms=1,
        )


async def _seed_file(database: SQLiteDatabase, user_id: int, index: int = 1) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        content_id = await repository.create_object(
            kind="file",
            digest=f"{index:064x}",
            size=10,
            storage_path=f"objects/file-{index}",
            now_ms=1,
        )
        return await repository.add_user_file(
            user_id=user_id,
            content_id=content_id,
            display_name=f"file-{index}",
            now_ms=1,
        )


async def _seed_directory(
    database: SQLiteDatabase, user_id: int, index: int = 5
) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        content_id = await repository.create_object(
            kind="directory",
            digest=f"{index:064x}",
            size=4,
            storage_path=f"objects/directory-{index}",
            now_ms=1,
        )
        await repository.add_entry(
            content_id=content_id, parent_path="", name="docs", entry_kind="directory", size=0, now_ms=1
        )
        await repository.add_entry(
            content_id=content_id,
            parent_path="docs",
            name="child.bin",
            entry_kind="file",
            size=4,
            now_ms=1,
        )
        return await repository.add_user_file(
            user_id=user_id, content_id=content_id, display_name=f"dir-{index}", now_ms=1
        )


async def _token_rows(database: SQLiteDatabase) -> list[tuple[object, ...]]:
    async with database.connection() as connection:
        return [
            tuple(row)
            for row in (
                await connection.execute(
                    text(
                        "SELECT token_digest, user_id, file_id, path, credential_generation, "
                        "issued_at_ms, last_used_ms, max_expires_at_ms FROM download_link_tokens "
                        "ORDER BY token_digest"
                    )
                )
            ).all()
        ]


async def _token_count(database: SQLiteDatabase) -> int:
    async with database.connection() as connection:
        return int(
            (
                await connection.execute(text("SELECT COUNT(*) FROM download_link_tokens"))
            ).scalar_one()
        )


async def _issue(harness: Harness, user_id: int, file_id: int) -> LinkIssued:
    [item] = await harness.service.issue(
        user_id=user_id,
        credential_generation=1,
        requests=[LinkRequest(file_id)],
    )
    assert isinstance(item, LinkIssued), item
    return item


@contextmanager
def _record_sql(database: SQLiteDatabase) -> Iterator[list[str]]:
    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def _token_selects(statements: list[str]) -> list[str]:
    return [
        statement
        for statement in statements
        if "FROM download_link_tokens" in statement and statement.lstrip().upper().startswith("SELECT")
    ]


# ---------- 内存 TTL 缓存 ----------


def test_lookup_returns_grant_and_slides_idle_window_on_each_hit() -> None:
    clock = FakeClock()
    store = _store(clock)
    prepared = store.prepare(user_id=1, file_id=7, path="docs/a.pdf", credential_generation=3)
    assert store.cache(prepared.digest, prepared.record) is True

    for _ in range(20):  # 每次命中把静置窗口重新拉满 30 分钟；不滑动的话 30 分钟就失效了。
        clock.advance(29 * MINUTE)
        grant = store.lookup(prepared.token)
        assert grant is not None
        assert (grant.user_id, grant.file_id, grant.path) == (1, 7, "docs/a.pdf")
        assert grant.credential_generation == 3
        assert grant.token_digest == prepared.digest
        assert grant.verified_at_ms == clock.now_ms


def test_idle_expiry_hits_exact_boundary_and_removes_entry() -> None:
    clock = FakeClock()
    store = _store(clock)
    prepared = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    store.cache(prepared.digest, prepared.record)

    clock.advance(LINK_IDLE_MS - 1)
    assert store.lookup(prepared.token) is not None

    clock.advance(LINK_IDLE_MS)
    assert store.lookup(prepared.token) is None
    # 过期条目已被删除（含反向索引），而不是留在表里等容量清理。
    assert store.revoke_user(1) == 0


def test_max_lifetime_caps_even_with_continuous_use() -> None:
    clock = FakeClock()
    store = _store(clock)
    prepared = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    store.cache(prepared.digest, prepared.record)

    for _ in range(24):  # 24 × 29 分钟 = 11.6 小时，一直在滑动续期。
        clock.advance(29 * MINUTE)
        assert store.lookup(prepared.token) is not None

    clock.now_ms = 1_000 + LINK_MAX_MS
    assert store.lookup(prepared.token) is None


def test_max_lifetime_wins_when_idle_window_is_wider() -> None:
    clock = FakeClock()
    store = _store(clock, idle_ms=24 * HOUR, max_ms=HOUR)
    prepared = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    store.cache(prepared.digest, prepared.record)

    clock.advance(HOUR - 1)
    assert store.lookup(prepared.token) is not None
    clock.advance(1)
    assert store.lookup(prepared.token) is None


def test_capacity_bypass_never_invalidates_cached_or_uncached_links() -> None:
    """容量满只跳过缓存写入：既不能淘汰已有条目，也不影响未缓存链接的有效性。"""
    clock = FakeClock()
    store = _store(clock, capacity=2)
    first = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    second = store.prepare(user_id=1, file_id=2, path=None, credential_generation=1)
    third = store.prepare(user_id=1, file_id=3, path=None, credential_generation=1)

    assert store.cache(first.digest, first.record) is True
    assert store.cache(second.digest, second.record) is True
    assert store.cache(third.digest, third.record) is False

    assert store.lookup(first.token) is not None
    assert store.lookup(second.token) is not None
    assert store.lookup(third.token) is None  # 只是没进缓存，服务层会回查数据库
    # 同一个 token 重复入缓存是幂等的（数据库恢复后回填）。
    assert store.cache(second.digest, second.record) is True


def test_capacity_bypass_sweeps_expired_entries_first() -> None:
    clock = FakeClock()
    store = _store(clock, capacity=2, idle_ms=HOUR, max_ms=HOUR)
    stale = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    store.cache(stale.digest, stale.record)

    clock.advance(2 * HOUR)
    fresh = store.prepare(user_id=1, file_id=2, path=None, credential_generation=1)
    assert store.cache(fresh.digest, fresh.record) is True
    assert store.lookup(fresh.token) is not None
    assert store.lookup(stale.token) is None


def test_negative_cache_expires_and_is_bounded() -> None:
    clock = FakeClock()
    store = _store(clock, capacity=1, negative_ttl_ms=MINUTE)
    store.mark_missing("token-a")
    assert store.is_missing("token-a") is True
    assert store.is_missing("token-b") is False

    # 容量 1 且桶里仍是有效负条目：新 miss 只跳过写入，不淘汰仍在有效期内的记录。
    store.mark_missing("token-c")
    assert store.is_missing("token-a") is True
    assert store.is_missing("token-c") is False

    clock.advance(MINUTE)
    assert store.is_missing("token-a") is False
    # 过期后腾出位置，新条目可以写入。
    store.mark_missing("token-c")
    assert store.is_missing("token-c") is True


def test_sweep_drops_expired_positive_and_negative_entries() -> None:
    clock = FakeClock()
    store = _store(clock, negative_ttl_ms=MINUTE)
    prepared = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    store.cache(prepared.digest, prepared.record)
    store.mark_missing("token-x")

    clock.advance(2 * LINK_MAX_MS)
    assert store.sweep() == (1, 1)
    assert store.sweep() == (0, 0)


def test_prepare_issues_unique_tokens_with_digest_of_the_raw_token() -> None:
    store = _store(FakeClock())
    prepared = [store.prepare(user_id=1, file_id=index, path=None, credential_generation=1) for index in range(100)]

    assert len({item.token for item in prepared}) == 100
    assert all(item.digest == _digest(item.token) for item in prepared)
    assert all(item.record.issued_at_ms == item.record.last_used_ms == 1_000 for item in prepared)
    assert all(item.record.max_expires_at_ms == 1_000 + LINK_MAX_MS for item in prepared)


def test_revoke_user_removes_only_target_user_and_keeps_index_consistent() -> None:
    clock = FakeClock()
    store = _store(clock, capacity=3)
    mine_a = store.prepare(user_id=1, file_id=1, path=None, credential_generation=1)
    mine_b = store.prepare(user_id=1, file_id=2, path=None, credential_generation=1)
    theirs = store.prepare(user_id=2, file_id=3, path=None, credential_generation=1)
    for item in (mine_a, mine_b, theirs):
        assert store.cache(item.digest, item.record) is True

    assert store.revoke_user(1) == 2
    assert store.lookup(mine_a.token) is None
    assert store.lookup(mine_b.token) is None
    assert store.lookup(theirs.token) is not None

    third = store.prepare(user_id=3, file_id=4, path=None, credential_generation=1)
    assert store.cache(third.digest, third.record) is True
    assert store.lookup(theirs.token) is not None
    assert store.revoke_user(1) == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capacity": 0},
        {"idle_ms": 0},
        {"max_ms": 0},
        {"negative_ttl_ms": 0},
    ],
)
def test_constructor_rejects_non_positive_limits(kwargs: dict[str, int]) -> None:
    with pytest.raises(DomainError) as caught:
        _store(FakeClock(), **kwargs)
    assert caught.value.code is ErrorCode.INVALID_INPUT


# ---------- 签发：事务与持久化 ----------


async def test_issue_persists_digest_rows_and_backfills_cache(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)

    issued = await _issue(harness, user_id, file_id)

    rows = await _token_rows(harness.database)
    assert rows == [
        (
            _digest(issued.token),
            user_id,
            file_id,
            None,
            1,
            harness.clock.now_ms,
            harness.clock.now_ms,
            harness.clock.now_ms + LINK_MAX_MS,
        )
    ]
    # 缓存已回填：紧接着的验证不需要查库。
    with _record_sql(harness.database) as statements:
        check = await harness.service.verify(issued.token)
    assert check.grant is not None and check.database_miss is False
    assert _token_selects(statements) == []
    await harness.database.close()


async def test_raw_tokens_never_reach_the_database(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    issued = await _issue(harness, user_id, file_id)
    await harness.database.close()

    raw = issued.token.encode("utf-8")
    for suffix in ("", "-wal", "-shm"):
        candidate = harness.path.with_name(harness.path.name + suffix)
        if candidate.exists():
            assert raw not in candidate.read_bytes()
    stored = harness.path.read_bytes()
    assert _digest(issued.token).encode("ascii") in stored  # 摘要本身确实落盘


async def test_issue_reports_item_failures_and_persists_only_accepted_links(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    other_id = await _create_user(harness.database, "other")
    file_id = await _seed_file(harness.database, user_id, 1)
    foreign = await _seed_file(harness.database, other_id, 2)

    results = await harness.service.issue(
        user_id=user_id,
        credential_generation=1,
        requests=[
            LinkRequest(999_999),
            LinkRequest(foreign),
            LinkRequest(file_id),
        ],
    )

    assert [type(item).__name__ for item in results] == ["LinkRejected", "LinkRejected", "LinkIssued"]
    rejected = [item for item in results if isinstance(item, LinkRejected)]
    assert [item.error_code for item in rejected] == ["not_found", "not_found"]
    assert await _token_count(harness.database) == 1
    await harness.database.close()


async def test_issue_resolves_directory_entries_and_rejects_invalid_targets(
    tmp_path: Path,
) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id, 1)
    directory_id = await _seed_directory(harness.database, user_id)

    results = await harness.service.issue(
        user_id=user_id,
        credential_generation=1,
        requests=[
            LinkRequest(directory_id),
            LinkRequest(file_id, "docs"),
            LinkRequest(directory_id, "docs"),
            LinkRequest(directory_id, "missing.bin"),
            LinkRequest(directory_id, "docs/child.bin"),
        ],
    )

    assert [type(item).__name__ for item in results] == [
        "LinkRejected",
        "LinkRejected",
        "LinkRejected",
        "LinkRejected",
        "LinkIssued",
    ]
    messages = [str(item.message) for item in results if isinstance(item, LinkRejected)]
    assert messages == [
        "目录不能整体下载",
        "文件不包含子路径",
        "目录条目不能整体下载",
        "目录条目不存在",
    ]
    accepted = results[4]
    assert isinstance(accepted, LinkIssued)
    assert accepted.filename == "child.bin"
    rows = await _token_rows(harness.database)
    assert [row[3] for row in rows] == ["docs/child.bin"]
    await harness.database.close()


async def test_issue_rolls_back_and_leaves_no_cached_token_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    first = await _seed_file(harness.database, user_id, 1)
    second = await _seed_file(harness.database, user_id, 2)
    original = DownloadLinkRepository.insert_token
    calls = {"count": 0}

    async def flaky(self: DownloadLinkRepository, *, digest: str, record: LinkRecord) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("模拟签发写入失败")
        await original(self, digest=digest, record=record)

    monkeypatch.setattr(DownloadLinkRepository, "insert_token", flaky)

    with pytest.raises(RuntimeError):
        await harness.service.issue(
            user_id=user_id,
            credential_generation=1,
            requests=[LinkRequest(first), LinkRequest(second)],
        )

    assert await _token_count(harness.database) == 0
    # 事务失败时缓存里不能留下任何「可用但没落库」的 token。
    assert len(harness.store._tokens) == 0
    await harness.database.close()


# ---------- 验证：缓存旁路与重启恢复 ----------


async def test_verify_recovers_from_database_after_restart(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    issued = await _issue(harness, user_id, file_id)

    restarted = harness.restarted()
    with _record_sql(harness.database) as statements:
        first = await restarted.verify(issued.token)
    assert first.database_miss is False
    assert first.grant is not None
    assert (first.grant.user_id, first.grant.file_id, first.grant.path) == (user_id, file_id, None)
    assert first.grant.token_digest == _digest(issued.token)
    assert len(_token_selects(statements)) == 1

    # 恢复后已按容量回填：后续验证不再查库。
    with _record_sql(harness.database) as statements:
        second = await restarted.verify(issued.token)
    assert second.grant is not None
    assert _token_selects(statements) == []
    await harness.database.close()


async def test_unknown_tokens_are_negative_cached_after_one_database_lookup(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    forged = "x" * 43

    with _record_sql(harness.database) as statements:
        first = await harness.service.verify(forged)
        second = await harness.service.verify(forged)
    assert first == LinkCheck(None, database_miss=True)
    assert second == LinkCheck(None, database_miss=False)
    assert len(_token_selects(statements)) == 1

    # 负缓存过期后重新查库一次，仍然判定无效。
    harness.clock.advance(61 * 1000)
    with _record_sql(harness.database) as statements:
        third = await harness.service.verify(forged)
    assert third.database_miss is True
    assert len(_token_selects(statements)) == 1
    await harness.database.close()


async def test_expired_database_row_is_reported_invalid_and_negative_cached(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    issued = await _issue(harness, user_id, file_id)

    harness.clock.advance(LINK_IDLE_MS)
    restarted = harness.restarted()
    check = await restarted.verify(issued.token)

    assert check == LinkCheck(None, database_miss=True)
    assert harness.store.is_missing(issued.token) is True
    # 清理前记录仍在库里（由 janitor 负责删除），但已经不被接受。
    assert await _token_count(harness.database) == 1
    await harness.database.close()


async def test_mark_used_slides_persistence_and_ignores_missing_rows(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    issued = await _issue(harness, user_id, file_id)
    check = await harness.service.verify(issued.token)
    assert check.grant is not None

    harness.clock.advance(29 * MINUTE)
    grant = check.grant.__class__(
        check.grant.user_id,
        check.grant.file_id,
        check.grant.path,
        check.grant.credential_generation,
        check.grant.token_digest,
        harness.clock.now_ms,
    )
    await harness.service.mark_used(grant)
    assert (await _token_rows(harness.database))[0][6] == harness.clock.now_ms

    # 记录被撤销后补偿不写回，也不抛错（原错误保持不变）。
    async with SQLiteUnitOfWork(harness.database) as uow:
        await uow.connection.execute(text("DELETE FROM download_link_tokens"))
    await harness.service.mark_used(grant)
    assert await _token_count(harness.database) == 0
    await harness.database.close()


async def test_frozen_user_row_removal_blocks_database_recovery(tmp_path: Path) -> None:
    """冻结/改密走用户状态触发器：重启后数据库里没有可恢复的行。"""
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    issued = await _issue(harness, user_id, file_id)
    async with SQLiteUnitOfWork(harness.database) as uow:
        await uow.connection.execute(
            text("UPDATE users SET status = 'frozen' WHERE id = :id"), {"id": user_id}
        )
    assert await _token_count(harness.database) == 0

    restarted = harness.restarted()
    assert await restarted.verify(issued.token) == LinkCheck(None, database_miss=True)
    await harness.database.close()


# ---------- 过期清理 ----------


async def test_janitor_purges_expired_memory_entries_and_database_rows(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    live_file = await _seed_file(harness.database, user_id, 1)
    stale_file = await _seed_file(harness.database, user_id, 2)
    live = await _issue(harness, user_id, live_file)
    stale = await _issue(harness, user_id, stale_file)

    # live 在到期前最后一次命中并完成一次真实准入（验证 + 写回 last_used），
    # 窗口重新拉满；stale 停在 30 分钟静置边界。
    harness.clock.advance(LINK_IDLE_MS - 1)
    live_check = await harness.service.verify(live.token)
    assert live_check.grant is not None
    await harness.service.mark_used(live_check.grant)
    harness.clock.advance(1)
    harness.store.mark_missing("token-x")
    assert (await harness.service.verify(stale.token)) == LinkCheck(None, database_miss=True)

    # 内存过期项已由 verify 摘除，数据库里只有 stale 满足静置过期。
    assert await harness.janitor.step_once() == (0, 0, 1)
    assert await _token_count(harness.database) == 1
    assert [row[0] for row in await _token_rows(harness.database)] == [_digest(live.token)]

    # 负缓存 TTL(60s) 到期后被清扫（无效 token 与 stale 两条），活着的链接记录继续保留。
    harness.clock.advance(61 * 1000)
    assert await harness.janitor.step_once() == (0, 2, 0)
    assert await _token_count(harness.database) == 1
    await harness.database.close()


async def test_janitor_keeps_rows_when_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    harness = await _setup(tmp_path)
    user_id = await _create_user(harness.database)
    file_id = await _seed_file(harness.database, user_id)
    await _issue(harness, user_id, file_id)

    async def broken(self: DownloadLinkRepository, *, now_ms: int, idle_ms: int) -> int:
        raise RuntimeError("模拟清理失败")

    monkeypatch.setattr(DownloadLinkRepository, "purge_expired", broken)
    harness.clock.advance(LINK_MAX_MS)
    with caplog.at_level("WARNING"):
        assert await harness.janitor.step_once() == (1, 0, 0)
    assert "下载链接过期清理失败" in caplog.text
    assert await _token_count(harness.database) == 1
    await harness.database.close()


async def test_janitor_polls_with_the_configured_interval(tmp_path: Path) -> None:
    harness = await _setup(tmp_path)
    sleeps: list[float] = []

    class StopLoop(Exception):
        pass

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise StopLoop

    harness.janitor.sleep = sleeper
    with pytest.raises(StopLoop):
        await harness.janitor.run_worker()
    assert sleeps == [60.0, 60.0]

    def immediate_cancel(seconds: float) -> object:
        raise asyncio.CancelledError

    harness.janitor.sleep = immediate_cancel  # type: ignore[assignment]
    with pytest.raises(asyncio.CancelledError):
        await harness.janitor.run_worker()
    await harness.database.close()
