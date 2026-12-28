from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.exc import IntegrityError

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.shares import ShareStatus, plan_share_download, share_status
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.schema import share_links, user_files, users
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .query_plan import capture, explain, full_scans, matching
from .test_accounts_quota import HASH, create_user


async def file_id(database: SQLiteDatabase, user_id: int) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(kind="file", digest=HASH, size=100, storage_path="objects/share", now_ms=1)
        return await content.add_user_file(user_id=user_id, content_id=content_id, display_name="shared", now_ms=1)


async def test_share_owner_is_explicit_and_file_ownership_is_validated(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=2, now_ms=1)
        share = await shares.get_share(share_id)
        assert share.owner_id == owner
        assert share.user_file_id == owned_file
        assert share.file_name == "shared"
        assert share.file_size == 100
        assert share.file_kind == "file"
        assert share.content_key == "file:" + HASH
        assert share.as_domain().download_count == 0
        assert await shares.list_shares(owner) == [share]
        assert await shares.list_shares(other) == []
        with pytest.raises(DomainError) as caught:
            await shares.create_share(user_id=other, user_file_id=owned_file, code="other", password_hash=None, expires_at_ms=None, max_downloads=1, now_ms=1)
        assert caught.value.code is ErrorCode.NOT_FOUND
    assert "owner_id" in share_links.c


async def test_create_share_rejects_content_pending_delete(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET deletion_state = 'pending_delete' "
                "WHERE id = (SELECT content_id FROM user_files WHERE id = :id)"
            ),
            {"id": owned_file},
        )
        with pytest.raises(DomainError) as caught:
            await ShareRepository(uow.connection).create_share(
                user_id=owner, user_file_id=owned_file, code="deleted", password_hash=None,
                expires_at_ms=None, max_downloads=None, now_ms=1,
            )
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_only_ten_currently_active_shares_count_toward_capacity(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        for index in range(10):
            await shares.create_share(user_id=owner, user_file_id=owned_file, code=f"code-{index}", password_hash=None, expires_at_ms=1000, max_downloads=1, now_ms=1)
        with pytest.raises(DomainError) as caught:
            await shares.create_share(user_id=owner, user_file_id=owned_file, code="overflow", password_hash=None, expires_at_ms=1000, max_downloads=1, now_ms=1)
        assert caught.value.code is ErrorCode.SHARE_LIMIT_EXCEEDED
        await uow.connection.execute(text("UPDATE share_links SET revoked_at_ms = 2 WHERE code = 'code-0'"))
        await uow.connection.execute(text("UPDATE share_links SET expires_at_ms = 1 WHERE code = 'code-1'"))
        await uow.connection.execute(text("UPDATE share_links SET download_count = 1 WHERE code = 'code-2'"))
        replacement = await shares.create_share(user_id=owner, user_file_id=owned_file, code="replacement", password_hash=None, expires_at_ms=1000, max_downloads=1, now_ms=2)
        assert replacement > 0


async def test_full_and_partial_downloads_use_atomic_counting(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=2, now_ms=1)
        first = await shares.get_share(share_id)
        for expected_count, range_header in ((0, "bytes=0-49"), (1, "bytes=0-99")):
            decision = plan_share_download(
                first.as_domain(), now_ms=1, size=100, range_header=range_header
            )
            if decision.status_code in (200, 206):
                await shares.increment_download_count(
                    share_id, expected_count=expected_count, now_ms=1
                )
        exhausted = await shares.get_share(share_id)
        with pytest.raises(DomainError) as caught:
            plan_share_download(exhausted.as_domain(), now_ms=1, size=100, range_header=None)
        assert caught.value.code is ErrorCode.SHARE_EXHAUSTED
        with pytest.raises(DomainError):
            await shares.increment_download_count(share_id, expected_count=1, now_ms=1)


@pytest.mark.parametrize(
    "state,expected_code",
    [
        ("revoked", ErrorCode.SHARE_REVOKED),
        ("expired", ErrorCode.SHARE_EXPIRED),
        ("exhausted", ErrorCode.SHARE_EXHAUSTED),
        ("file_deleted", ErrorCode.SHARE_UNAVAILABLE),
        ("content_pending_delete", ErrorCode.SHARE_UNAVAILABLE),
    ],
)
async def test_increment_download_count_rejects_invalid_share_atomically(
    database: SQLiteDatabase, state: str, expected_code: ErrorCode
) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(
            user_id=owner,
            user_file_id=owned_file,
            code="code",
            password_hash=None,
            expires_at_ms=2 if state == "expired" else None,
            max_downloads=1,
            now_ms=1,
        )
        if state == "revoked":
            await uow.connection.execute(
                text("UPDATE share_links SET revoked_at_ms = 2 WHERE id = :id"),
                {"id": share_id},
            )
        elif state == "exhausted":
            await uow.connection.execute(
                text("UPDATE share_links SET download_count = 1 WHERE id = :id"),
                {"id": share_id},
            )
        elif state == "file_deleted":
            await uow.connection.execute(
                text("DELETE FROM user_files WHERE id = :id"), {"id": owned_file}
            )
        elif state == "content_pending_delete":
            await uow.connection.execute(
                text(
                    "UPDATE content_objects SET deletion_state = 'pending_delete' "
                    "WHERE id = (SELECT content_id FROM user_files WHERE id = :id)"
                ),
                {"id": owned_file},
            )

        with pytest.raises(DomainError) as caught:
            await shares.increment_download_count(share_id, expected_count=0, now_ms=2)
        assert caught.value.code is expected_code
        current = await shares.get_share(share_id)
    assert current.download_count == (1 if state == "exhausted" else 0)


async def test_concurrent_full_downloads_never_cross_the_limit(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        share_id = await ShareRepository(uow.connection).create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=5, now_ms=1)

    async def download() -> bool:
        try:
            async with SQLiteUnitOfWork(database) as uow:
                shares = ShareRepository(uow.connection)
                share = await shares.get_share(share_id)
                decision = plan_share_download(share.as_domain(), now_ms=1, size=100, range_header=None)
                if decision.status_code == 200:
                    await shares.increment_download_count(
                        share_id, expected_count=share.download_count, now_ms=1
                    )
            return True
        except DomainError:
            return False

    results = await asyncio.gather(*(download() for _ in range(20)))
    assert results.count(True) == 5
    async with SQLiteUnitOfWork(database) as uow:
        assert (await ShareRepository(uow.connection).get_share(share_id)).download_count == 5


async def test_share_count_trigger_rejects_decrease_and_over_limit(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        share_id = await ShareRepository(uow.connection).create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=2, now_ms=1)
        await uow.connection.execute(text("UPDATE share_links SET download_count = 1 WHERE id = :id"), {"id": share_id})
        with pytest.raises(IntegrityError):
            await uow.connection.execute(text("UPDATE share_links SET download_count = 0 WHERE id = :id"), {"id": share_id})


async def test_missing_share_is_not_found(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await ShareRepository(uow.connection).get_share(999)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_duplicate_share_code_and_stale_count_are_stable(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=2, now_ms=1)
        with pytest.raises(DomainError) as caught:
            await shares.create_share(user_id=owner, user_file_id=owned_file, code="code", password_hash=None, expires_at_ms=None, max_downloads=2, now_ms=1)
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
        with pytest.raises(DomainError) as caught:
            await shares.increment_download_count(share_id, expected_count=1, now_ms=1)
        assert caught.value.code is ErrorCode.INVALID_STATE


async def test_concurrent_share_creation_never_exceeds_active_limit(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)

    async def create(index: int) -> bool:
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await ShareRepository(uow.connection).create_share(user_id=owner, user_file_id=owned_file, code=f"concurrent-{index}", password_hash=None, expires_at_ms=None, max_downloads=1, now_ms=1)
            return True
        except DomainError as error:
            assert error.code is ErrorCode.SHARE_LIMIT_EXCEEDED
            return False

    results = await asyncio.gather(*(create(index) for index in range(20)))
    assert results.count(True) == 10



async def test_deleted_user_file_leaves_a_visible_snapshot_but_blocks_public_access(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(
            user_id=owner,
            user_file_id=owned_file,
            code="code",
            password_hash=None,
            expires_at_ms=None,
            max_downloads=2,
            now_ms=1,
        )
        await uow.connection.execute(
            text("DELETE FROM user_files WHERE id = :id"), {"id": owned_file}
        )

        share = await shares.get_share(share_id)
        assert share.user_file_id is None
        assert share.owner_id == owner
        assert (share.file_name, share.file_size, share.file_kind) == ("shared", 100, "file")
        assert share.content_key == "file:" + HASH
        assert await shares.list_shares(owner) == [share]
        with pytest.raises(DomainError) as caught:
            plan_share_download(share.as_domain(), now_ms=2, size=100, range_header=None)
        assert caught.value.code is ErrorCode.SHARE_UNAVAILABLE


async def test_user_delete_cascades_share_shells_after_file_cleanup(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(
            user_id=owner,
            user_file_id=owned_file,
            code="code",
            password_hash=None,
            expires_at_ms=None,
            max_downloads=2,
            now_ms=1,
        )
        await uow.connection.execute(delete(user_files).where(user_files.c.id == owned_file))
        assert (await shares.get_share(share_id)).user_file_id is None
        await uow.connection.execute(delete(users).where(users.c.id == owner))

        with pytest.raises(DomainError) as caught:
            await shares.get_share(share_id)
        assert caught.value.code is ErrorCode.NOT_FOUND
        assert await shares.list_shares(owner) == []


async def test_share_statuses_map_through_share_status_only(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    target = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        await shares.create_share(user_id=owner, user_file_id=target, code="live", password_hash=None, expires_at_ms=5000, max_downloads=None, now_ms=1)
        await shares.create_share(user_id=owner, user_file_id=target, code="gone", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        await shares.create_share(user_id=owner, user_file_id=target, code="spent", password_hash=None, expires_at_ms=None, max_downloads=1, now_ms=1)
        await shares.create_share(user_id=owner, user_file_id=target, code="dead", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        await uow.connection.execute(text("UPDATE share_links SET download_count = 1 WHERE code = 'spent'"))
        await uow.connection.execute(text("UPDATE share_links SET revoked_at_ms = 9 WHERE code = 'dead'"))
        statuses = await shares.get_share_statuses(user_file_id=target, now_ms=100)
    assert sorted(status.value for status in statuses) == ["active", "active", "exhausted", "revoked"]
    late = None
    async with SQLiteUnitOfWork(database) as uow:
        late = await ShareRepository(uow.connection).get_share_statuses(user_file_id=target, now_ms=6000)
    assert sorted(status.value for status in late) == ["active", "exhausted", "expired", "revoked"]


async def test_find_share_by_code_and_pending_delete_derivation(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    target = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_share(user_id=owner, user_file_id=target, code="by-code", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        record = await shares.find_share_by_code("by-code")
        assert record is not None and record.id == share_id
        assert await shares.find_share_by_code("missing") is None
        content_id = (
            await ContentRepository(uow.connection).find_object_by_key(record.content_key)
        ).id
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = :id"),
            {"id": content_id},
        )
    async with SQLiteUnitOfWork(database) as uow:
        pending = await ShareRepository(uow.connection).find_share_by_code("by-code")
    assert pending is not None
    assert pending.file_pending_delete is True


async def test_revoke_delete_and_revoke_all_semantics(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    own = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        foreign_content = await content.create_object(
            kind="file", digest="cd" * 32, size=5, storage_path="objects/foreign", now_ms=1
        )
        foreign_file = await content.add_user_file(
            user_id=other, content_id=foreign_content, display_name="foreign", now_ms=1
        )
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        first = await shares.create_share(user_id=owner, user_file_id=own, code="r1", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        second = await shares.create_share(user_id=owner, user_file_id=own, code="r2", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        foreign = await shares.create_share(user_id=other, user_file_id=foreign_file, code="r3", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        assert await shares.revoke_share(first, owner_id=owner, now_ms=10)
        assert not await shares.revoke_share(first, owner_id=owner, now_ms=11)  # 重复撤销。
        assert not await shares.revoke_share(second, owner_id=other, now_ms=12)  # 他人不可撤销。
        assert (await shares.get_share(first)).revoked_at_ms == 10
        assert await shares.revoke_all_shares(owner, now_ms=20) == 1  # first 已撤销，仅 second。
        assert (await shares.get_share(second)).revoked_at_ms == 20
        assert (await shares.get_share(foreign)).revoked_at_ms is None

        assert await shares.delete_share(first, owner_id=owner)
        assert not await shares.delete_share(first, owner_id=owner)
        assert not await shares.delete_share(foreign, owner_id=owner)
        assert await shares.count_shares(owner) == 1


async def test_revoke_share_for_attempts_records_reason_once_and_keeps_first_time(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    owned_file = await file_id(database, owner)
    reason = "password_attempts_exhausted"
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        auto = await shares.create_share(
            user_id=owner, user_file_id=owned_file, code="auto", password_hash=None,
            expires_at_ms=None, max_downloads=None, now_ms=1,
        )
        manual = await shares.create_share(
            user_id=owner, user_file_id=owned_file, code="manual", password_hash=None,
            expires_at_ms=None, max_downloads=None, now_ms=1,
        )
        created = await shares.get_share(auto)
        assert created.revoke_reason is None

        assert await shares.revoke_share_for_attempts(auto, reason=reason, now_ms=10) is True
        first = await shares.get_share(auto)
        assert (first.revoked_at_ms, first.revoke_reason) == (10, reason)
        # 重复触发保留首次撤销时间与原因，不报错。
        assert await shares.revoke_share_for_attempts(auto, reason="other", now_ms=20) is False
        repeated = await shares.get_share(auto)
        assert (repeated.revoked_at_ms, repeated.revoke_reason) == (10, reason)
        # 主动撤销不能覆盖已自动撤销的时间与原因；它自身不写原因。
        assert await shares.revoke_share(auto, owner_id=owner, now_ms=30) is False
        assert await shares.revoke_share_for_attempts(999_999, reason=reason, now_ms=30) is False
        assert await shares.revoke_share(manual, owner_id=owner, now_ms=5) is True
        manual_record = await shares.get_share(manual)
        assert (manual_record.revoked_at_ms, manual_record.revoke_reason) == (5, None)

        revoked, revoked_total = await shares.page_shares(owner, now_ms=30, status=ShareStatus.REVOKED)
        assert revoked_total == 2
        assert {record.code: record.revoke_reason for record in revoked} == {
            "auto": reason,
            "manual": None,
        }
        found = await shares.find_share_by_code("auto")
        assert found is not None and found.revoke_reason == reason


async def test_page_shares_filters_status_and_paginates(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    target = await file_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        await shares.create_share(user_id=owner, user_file_id=target, code="p1", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        await shares.create_share(user_id=owner, user_file_id=target, code="p2", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        await shares.create_share(user_id=owner, user_file_id=target, code="p3", password_hash=None, expires_at_ms=None, max_downloads=None, now_ms=1)
        await uow.connection.execute(text("UPDATE share_links SET revoked_at_ms = 5 WHERE code IN ('p2', 'p3')"))
        active, active_total = await shares.page_shares(owner, now_ms=10, status=ShareStatus.ACTIVE)
        revoked, revoked_total = await shares.page_shares(owner, now_ms=10, status=ShareStatus.REVOKED, offset=1, limit=1)
        everything, everything_total = await shares.page_shares(owner, now_ms=10)
        beyond, beyond_total = await shares.page_shares(owner, now_ms=10, offset=9, limit=5)
    assert [record.code for record in active] == ["p1"]
    assert active_total == 1
    assert [record.code for record in revoked] == ["p3"]
    assert revoked_total == 2
    assert everything_total == 3
    assert [record.code for record in everything] == ["p1", "p2", "p3"]
    assert beyond == []
    assert beyond_total == 3


# ---------- F05：分享列表筛选、total 与分页下推 SQL ----------

NOW_MS = 1_000
EXPLAIN_OUTPUT = Path(__file__).resolve().parents[5] / ".tmp" / "verification" / "f05" / "explain.txt"


async def seed_named_file(
    database: SQLiteDatabase, owner: int, index: int, name: str
) -> tuple[int, int]:
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(
            kind="file", digest=f"{index:064x}", size=100, storage_path=f"objects/share-{index}", now_ms=1
        )
        file_row = await content.add_user_file(
            user_id=owner, content_id=content_id, display_name=name, now_ms=1
        )
    return content_id, file_row


async def test_member_count_uses_the_same_active_members_as_public_list(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    first_content, first_file = await seed_named_file(database, owner, 1, "removed")
    _second_content, second_file = await seed_named_file(database, owner, 2, "kept")
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        share_id = await shares.create_group(
            user_id=owner, user_file_ids=[first_file, second_file], code="group", password_hash=None,
            expires_at_ms=None, now_ms=1,
        )
        await uow.connection.execute(
            text("UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = :id"),
            {"id": first_content},
        )

        owner_view = await shares.get_share(share_id)
        public_members = await shares.list_members(share_id)

    assert owner_view.member_count == 1
    assert [(member.member_id, member.name) for member in public_members] == [(2, "kept")]


async def create_share_row(
    database: SQLiteDatabase,
    owner: int,
    file_row: int,
    code: str,
    *,
    revoked_at_ms: int | None = None,
    expires_at_ms: int | None = None,
    max_downloads: int | None = None,
    download_count: int | None = None,
) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        share_id = await ShareRepository(uow.connection).create_share(
            user_id=owner, user_file_id=file_row, code=code, password_hash=None,
            expires_at_ms=None, max_downloads=None, now_ms=1,
        )
        await uow.connection.execute(
            update(share_links)
            .where(share_links.c.id == share_id)
            .values(
                revoked_at_ms=revoked_at_ms,
                expires_at_ms=expires_at_ms,
                max_downloads=max_downloads,
                download_count=download_count if download_count is not None else 0,
            )
        )
    return share_id


async def test_page_shares_status_filter_matches_the_domain_function(database: SQLiteDatabase) -> None:
    """五种状态及其优先级组合：SQL CASE 与 domain.share_status 逐条一致。"""
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    rows: list[tuple[str, dict[str, object]]] = [
        ("active", {}),
        ("revoked", {"revoked_at_ms": 5}),
        ("revoked-though-expired", {"revoked_at_ms": 5, "expires_at_ms": 10}),
        ("revoked-though-exhausted", {"revoked_at_ms": 5, "max_downloads": 1, "download_count": 1}),
        ("expired", {"expires_at_ms": NOW_MS}),
        ("expired-though-exhausted", {"expires_at_ms": NOW_MS, "max_downloads": 1, "download_count": 1}),
        ("exhausted", {"max_downloads": 1, "download_count": 1}),
        ("not-yet-expired", {"expires_at_ms": NOW_MS + 1}),
        ("not-yet-exhausted", {"max_downloads": 2, "download_count": 1}),
    ]
    codes: dict[str, int] = {}
    for index, (code, overrides) in enumerate(rows, start=1):
        _, file_row = await seed_named_file(database, owner, index, code)
        codes[code] = await create_share_row(database, owner, file_row, code, **overrides)
    # B5：任何非 active 内容都不可用，不只 pending_delete；引用行消失同样不可用。
    for index, (code, state) in enumerate(
        [("pending-delete", "pending_delete"), ("tombstoned", "tombstoned")], start=50
    ):
        content_id, file_row = await seed_named_file(database, owner, index, code)
        codes[code] = await create_share_row(database, owner, file_row, code, revoked_at_ms=5)
        async with SQLiteUnitOfWork(database) as uow:
            if state == "tombstoned":
                await uow.connection.execute(
                    text("UPDATE content_objects SET deletion_state = 'tombstoned', tombstone_path = storage_path WHERE id = :id"),
                    {"id": content_id},
                )
            else:
                await uow.connection.execute(
                    text("UPDATE content_objects SET deletion_state = :state WHERE id = :id"),
                    {"state": state, "id": content_id},
                )
    _, orphan_file = await seed_named_file(database, owner, 60, "reference-gone")
    codes["reference-gone"] = await create_share_row(database, owner, orphan_file, "reference-gone")
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(text("UPDATE share_links SET user_file_id = NULL WHERE code = 'reference-gone'"))
    # 文件组：有活跃成员才可用。
    group_source, group_file = await seed_named_file(database, owner, 70, "group-source")
    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        codes["group-active"] = await shares.create_group(
            user_id=owner, user_file_ids=[group_file], code="group-active", password_hash=None,
            expires_at_ms=None, now_ms=1,
        )
        codes["group-expired"] = await shares.create_group(
            user_id=owner, user_file_ids=[group_file], code="group-expired", password_hash=None,
            expires_at_ms=NOW_MS, now_ms=1,
        )
        await uow.connection.execute(text("UPDATE share_members SET user_file_id = NULL WHERE share_id = :id"), {"id": codes["group-expired"]})
    _, foreign_file = await seed_named_file(database, other, 80, "foreign")
    await create_share_row(database, other, foreign_file, "foreign")

    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        everything = await shares.list_shares(owner)
        for status in ShareStatus:
            expected = [record for record in everything if share_status(record.as_domain(), NOW_MS) is status]
            page, total = await shares.page_shares(owner, now_ms=NOW_MS, status=status)
            assert [record.code for record in page] == [record.code for record in expected], status
            assert total == len(expected), status
        page, total = await shares.page_shares(owner, now_ms=NOW_MS)
        assert [record.code for record in page] == [record.code for record in everything]
        assert total == len(everything) == len(codes)
        _, foreign_total = await shares.page_shares(other, now_ms=NOW_MS, status=ShareStatus.ACTIVE)
        assert foreign_total == 1, "owner 隔离：他人的分享不计入"
    assert {record.code for record in everything if share_status(record.as_domain(), NOW_MS) is ShareStatus.UNAVAILABLE} == {
        "pending-delete", "tombstoned", "reference-gone", "group-expired",
    }


@pytest.mark.parametrize(
    "term",
    ["report", " REPORT ", "%", "_", "straße", "STRASSE", "报告", "", "   ", "report pdf"],
)
async def test_page_shares_term_is_a_literal_casefold_substring(
    database: SQLiteDatabase, term: str
) -> None:
    """关键词是字面子串加 Unicode casefold：`%`、`_` 不是通配符，空白首尾忽略，空串不过滤。"""
    owner = await create_user(database)
    names = ["Report.PDF", "report pdf", "100%_done", "Straße", "中文 报告", "abc"]
    for index, name in enumerate(names, start=1):
        _, file_row = await seed_named_file(database, owner, index, name)
        await create_share_row(database, owner, file_row, f"s{index}")

    async with SQLiteUnitOfWork(database) as uow:
        shares = ShareRepository(uow.connection)
        needle = term.strip().casefold()
        expected = [record for record in await shares.list_shares(owner) if needle in record.file_name.casefold()]
        page, total = await shares.page_shares(owner, now_ms=NOW_MS, term=term)
    assert [record.file_name for record in page] == [record.file_name for record in expected], term
    assert total == len(expected)


async def test_page_shares_pushes_owner_term_status_and_paging_into_sql(
    database: SQLiteDatabase,
) -> None:
    """total 与当页共用同一组 SQL 谓词；当页记录只为筛出的 id 构造关联子查询。"""
    owner = await create_user(database)
    _, file_row = await seed_named_file(database, owner, 1, "Report")
    for index in range(5):
        await create_share_row(database, owner, file_row, f"r{index}", expires_at_ms=NOW_MS + 100 + index)

    async def run() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await ShareRepository(uow.connection).page_shares(
                owner, now_ms=NOW_MS, status=ShareStatus.ACTIVE, term="report", offset=1, limit=2
            )

    statements = await capture(database, run)
    share_statements = matching(statements, "share_links")
    async with database.connection() as connection:
        shares = ShareRepository(connection)
        page, total = await shares.page_shares(
            owner, now_ms=NOW_MS, status=ShareStatus.ACTIVE, term="report", offset=1, limit=2
        )
    assert [record.code for record in page] == ["r1", "r2"]
    assert total == 5
    assert len(share_statements) == 3, [statement[0] for statement in share_statements]
    count_sql, page_sql, records_sql = (statement[0] for statement in share_statements)
    assert "count(" in count_sql.lower() and "offset" not in count_sql.lower()
    assert "instr" in page_sql.lower() and "case" in page_sql.lower()
    assert "limit" in page_sql.lower() and "offset" in page_sql.lower()
    assert "member_count" in records_sql, "标量子查询只出现在当页记录查询里"
    assert all("member_count" not in statement[0] for statement in share_statements[:2])


async def test_page_shares_scales_to_all_expired_shares(database: SQLiteDatabase) -> None:
    """约 8.6 万条全过期分享：total、分页边界、巨大 OFFSET 钳制与 owner 隔离都准确。"""
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    _, owner_file = await seed_named_file(database, owner, 1, "expired")
    _, other_file = await seed_named_file(database, other, 2, "foreign")
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text(
                "INSERT INTO share_links (code, owner_id, user_file_id, file_name, file_size, file_kind, "
                "content_key, download_count, expires_at_ms, created_at_ms) "
                "WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total) "
                "SELECT 'exp-' || v, :owner, :file, 'expired-' || v, 100, 'file', :key, 0, 1, 1 FROM seq"
            ),
            {"total": 86_000, "owner": owner, "file": owner_file, "key": "file:" + f"{1:064x}"},
        )
        await uow.connection.execute(
            text(
                "INSERT INTO share_links (code, owner_id, user_file_id, file_name, file_size, file_kind, "
                "content_key, download_count, expires_at_ms, created_at_ms) "
                "WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total) "
                "SELECT 'oth-' || v, :owner, :file, 'foreign-' || v, 100, 'file', :key, 0, 1, 1 FROM seq"
            ),
            {"total": 500, "owner": other, "file": other_file, "key": "file:" + f"{2:064x}"},
        )
        shares = ShareRepository(uow.connection)
        first, total = await shares.page_shares(owner, now_ms=NOW_MS, status=ShareStatus.EXPIRED, offset=0, limit=20)
        tail, tail_total = await shares.page_shares(owner, now_ms=NOW_MS, status=ShareStatus.EXPIRED, offset=85_990, limit=20)
        active, active_total = await shares.page_shares(owner, now_ms=NOW_MS, status=ShareStatus.ACTIVE)
        foreign, foreign_total = await shares.page_shares(other, now_ms=NOW_MS, status=ShareStatus.EXPIRED, limit=10)
        beyond, beyond_total = await shares.page_shares(owner, now_ms=NOW_MS, offset=2**63, limit=20)
        named, named_total = await shares.page_shares(owner, now_ms=NOW_MS, term="expired-8599", limit=500)
    assert (len(first), total) == (20, 86_000)
    assert [record.code for record in first] == [f"exp-{index}" for index in range(1, 21)]
    assert (len(tail), tail_total) == (10, 86_000)
    assert tail[-1].code == "exp-86000"
    assert (active, active_total) == ([], 0)
    assert (len(foreign), foreign_total) == (10, 500)
    assert (beyond, beyond_total) == ([], 86_000), "超出 int64 的 OFFSET 不得溢出，越界页返回空 items 与正确 total"
    # 字面子串：expired-8599 本身加上 expired-85990 到 expired-85999。
    assert named_total == 11 and all("8599" in record.file_name for record in named)


async def test_page_shares_query_plan_explain(database: SQLiteDatabase) -> None:
    """对真实下发的语句与参数取 EXPLAIN，计划原文写入 .tmp/verification/f05/explain.txt。"""
    owner = await create_user(database)
    _, file_row = await seed_named_file(database, owner, 1, "Report")
    await create_share_row(database, owner, file_row, "s1", expires_at_ms=NOW_MS + 10)
    async with SQLiteUnitOfWork(database) as uow:
        await ShareRepository(uow.connection).create_group(
            user_id=owner, user_file_ids=[file_row], code="g1", password_hash=None, expires_at_ms=None, now_ms=1
        )

    async def run() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await ShareRepository(uow.connection).page_shares(
                owner, now_ms=NOW_MS, status=ShareStatus.ACTIVE, term="rep", offset=0, limit=20
            )

    statements = matching(await capture(database, run), "share_links")
    async with database.connection() as connection:
        plans = [await explain(connection, statement) for statement in statements]
    EXPLAIN_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    EXPLAIN_OUTPUT.write_text(
        "\n\n".join(
            f"-- 语句 {index}\n{sql}\n-- 参数 {parameters!r}\n" + "\n".join(plan)
            for index, ((sql, parameters), plan) in enumerate(zip(statements, plans, strict=True), start=1)
        )
        + "\n",
        encoding="utf-8",
    )

    assert len(statements) == 3, [statement[0] for statement in statements]
    assert EXPLAIN_OUTPUT.read_text(encoding="utf-8").count("-- 语句") == 3
    for plan in plans:
        joined = "\n".join(plan)
        assert "share_links" in joined
        assert not [line for line in full_scans(plan) if "user_files" in line or "content_objects" in line], (
            "可用性判定按主键回查 user_files / content_objects，不得整表扫描", plan
        )
