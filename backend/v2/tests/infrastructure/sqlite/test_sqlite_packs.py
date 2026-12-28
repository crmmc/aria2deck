from __future__ import annotations

import asyncio
import hashlib

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from aria2deck.application.packs.models import ReusablePackOutput
from aria2deck.domain import packs as pack_domain
from aria2deck.domain.content import ContentDeletionState
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import PackSourceSnapshot, PackStatus, PackStep, PreparedOutput
from aria2deck.domain.quota import PhysicalPack, Quota
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .query_plan import capture, explain, full_scans, matching
from .test_accounts_quota import HASH, create_user

SNAPSHOT = PackSourceSnapshot(1, 1, "file:" + HASH, "source", 1, 100)


async def pack_id(database: SQLiteDatabase, owner_id: int) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await PackRepository(uow.connection).create_job(owner_id=owner_id, output_name="output.zip", pack_format="zip", source_size=100, reserved_bytes=120, physical_reserved_bytes=120, delete_source=True, now_ms=1)


async def test_pack_job_and_source_snapshot_survive_reopen(database: SQLiteDatabase) -> None:
    owner = await create_user(database, quota=1000)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        source_id = await packs.add_source(job_id, SNAPSHOT)
        prepared = PreparedOutput("prepared/output.zip", 120, "cd" * 32)
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing', step = 'verifying' WHERE id = :id"),
            {"id": job_id},
        )
        await packs.set_prepared(job_id, prepared, now_ms=2)
        assert source_id > 0
    await database.close()

    reopened = SQLiteDatabase(database.path)
    async with SQLiteUnitOfWork(reopened) as uow:
        packs = PackRepository(uow.connection)
        job = await packs.get_job(job_id)
        source = await packs.get_source(source_id)
        assert job.status is PackStatus.PACKING
        assert job.prepared == prepared
        assert source.snapshot == SNAPSHOT
    await reopened.close()


async def test_prepared_fields_are_all_or_none_at_database_boundary(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(IntegrityError):
            await uow.connection.execute(text("UPDATE pack_jobs SET prepared_path = 'prepared/a.zip' WHERE id = :id"), {"id": job_id})
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).set_prepared(job_id, PreparedOutput("../bad", 1, HASH), now_ms=1)
        assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_pack_source_snapshot_is_unique_and_does_not_follow_current_file(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        await packs.add_source(job_id, SNAPSHOT)
        with pytest.raises(DomainError):
            await packs.add_source(job_id, SNAPSHOT)


async def test_pack_job_rejects_invalid_format_and_owner(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).create_job(owner_id=999, output_name="bad.zip", pack_format="zip", source_size=1, reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1)
        assert caught.value.code is ErrorCode.NOT_FOUND
    owner = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(IntegrityError):
            await PackRepository(uow.connection).create_job(owner_id=owner, output_name="bad.7z", pack_format="7z", source_size=1, reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1)


async def test_user_file_identity_is_immutable(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    other = await create_user(database, "other", admin=False)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(kind="file", digest=HASH, size=1, storage_path="objects/a", now_ms=1)
        file_id = await content.add_user_file(user_id=owner, content_id=content_id, display_name="a", now_ms=1)
        with pytest.raises(IntegrityError):
            await uow.connection.execute(text("UPDATE user_files SET user_id = :other WHERE id = :id"), {"other": other, "id": file_id})


async def test_missing_pack_and_source_are_stable_errors(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        with pytest.raises(DomainError) as caught:
            await packs.get_job(1)
        assert caught.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(DomainError):
            await packs.get_source(1)


async def test_pack_repository_rejects_negative_sizes_and_missing_prepared_update(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        with pytest.raises(DomainError):
            await packs.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=-1, reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1)
        with pytest.raises(DomainError) as caught:
            await packs.set_prepared(999, PreparedOutput("prepared/a.zip", 1, HASH), now_ms=1)
        assert caught.value.code is ErrorCode.NOT_FOUND



@pytest.mark.parametrize("status", [PackStatus.PENDING, PackStatus.DONE, PackStatus.FAILED])
async def test_prepared_write_rejects_non_packing_jobs(
    database: SQLiteDatabase, status: PackStatus
) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        content_id = await ContentRepository(uow.connection).create_object(
            kind="file", digest=HASH, size=1, storage_path="objects/output", now_ms=1
        )
        await uow.connection.execute(
            text(
                "UPDATE pack_jobs SET status = :status, step = 'verifying', "
                "output_content_id = :output_id WHERE id = :id"
            ),
            {
                "status": status.value,
                "output_id": content_id if status is PackStatus.DONE else None,
                "id": job_id,
            },
        )
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).set_prepared(
                job_id, PreparedOutput("prepared/a.zip", 1, HASH), now_ms=2
            )
        assert caught.value.code is ErrorCode.INVALID_STATE


async def test_prepared_write_recovers_same_output_and_rejects_a_different_one(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    prepared = PreparedOutput("prepared/a.zip", 1, HASH)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing', step = 'verifying' WHERE id = :id"),
            {"id": job_id},
        )
        await packs.set_prepared(job_id, prepared, now_ms=2)
        await packs.set_prepared(job_id, prepared, now_ms=3)
        assert (await packs.get_job(job_id)).prepared == prepared
        with pytest.raises(DomainError) as caught:
            await packs.set_prepared(
                job_id, PreparedOutput("prepared/other.zip", 1, HASH), now_ms=4
            )
        assert caught.value.code is ErrorCode.INVALID_STATE



async def test_prepared_write_requires_the_verifying_step(database: SQLiteDatabase) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing', step = :step WHERE id = :id"),
            {"step": PackStep.COMPRESSING.value, "id": job_id},
        )
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).set_prepared(
                job_id, PreparedOutput("prepared/a.zip", 1, HASH), now_ms=2
            )
        assert caught.value.code is ErrorCode.INVALID_STATE



async def test_prepared_write_does_not_hide_an_ignored_database_update(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing', step = 'verifying' WHERE id = :id"),
            {"id": job_id},
        )
        await uow.connection.execute(
            text(
                "CREATE TRIGGER test_ignore_prepared_write "
                "BEFORE UPDATE OF prepared_path ON pack_jobs BEGIN SELECT RAISE(IGNORE); END"
            )
        )
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).set_prepared(
                job_id, PreparedOutput("prepared/a.zip", 1, HASH), now_ms=2
            )
        assert caught.value.code is ErrorCode.INVALID_STATE



async def test_user_cleanup_fails_if_pack_cancellation_is_not_persisted(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        await uow.connection.execute(
            text(
                "CREATE TRIGGER test_ignore_pack_cancellation "
                "BEFORE UPDATE OF status ON pack_jobs "
                "WHEN NEW.status = 'cancelled' BEGIN SELECT RAISE(IGNORE); END"
            )
        )
        with pytest.raises(DomainError) as caught:
            await packs.mark_user_jobs_cancelled(user_id=owner, now_ms=2)
        assert caught.value.code is ErrorCode.INVALID_STATE
        assert (await packs.get_job(job_id)).status is PackStatus.PENDING


async def test_user_cleanup_lists_every_undeleted_pack_and_latches_live_jobs(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database, quota=100_000)
    other = await create_user(database, username="other", quota=100_000)
    pending = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        packing = await packs.create_job(
            owner_id=owner, output_name="packing.zip", pack_format="zip",
            source_size=20, reserved_bytes=30, physical_reserved_bytes=30,
            delete_source=False, now_ms=1,
        )
        cancelled = await packs.create_job(
            owner_id=owner, output_name="cancelled.zip", pack_format="zip",
            source_size=20, reserved_bytes=30, physical_reserved_bytes=30,
            delete_source=False, now_ms=1,
        )
        failed = await packs.create_job(
            owner_id=owner, output_name="failed.zip", pack_format="zip",
            source_size=20, reserved_bytes=30, physical_reserved_bytes=30,
            delete_source=False, now_ms=1,
        )
        foreign = await packs.create_job(
            owner_id=other, output_name="foreign.zip", pack_format="zip",
            source_size=20, reserved_bytes=30, physical_reserved_bytes=30,
            delete_source=False, now_ms=1,
        )
        await uow.connection.execute(
            text(
                "UPDATE pack_jobs SET status = 'packing', step = 'compressing', "
                "step_started_at_ms = 2 WHERE id = :id"
            ),
            {"id": packing},
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'cancelled' WHERE id = :id"),
            {"id": cancelled},
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'failed' WHERE id = :id"),
            {"id": failed},
        )

        candidates = [pending, packing, cancelled, failed]
        assert await packs.list_user_job_ids(owner) == candidates
        assert foreign not in await packs.list_user_job_ids(owner)

        await packs.mark_user_jobs_cancelled(user_id=owner, now_ms=5)

        for job_id in (pending, packing):
            job = await packs.get_job(job_id)
            assert job.status is PackStatus.CANCELLED
            assert job.step is None and job.step_progress == 0
            assert job.reserved_bytes == 0
            assert job.physical_reserved_bytes == 0
            assert job.finished_at_ms == 5
        assert (await packs.get_job(cancelled)).status is PackStatus.CANCELLED
        assert (await packs.get_job(failed)).status is PackStatus.FAILED
        assert (await packs.get_job(foreign)).status is PackStatus.PENDING
        # cancelled 门闩提交后，剩余记录仍在但无法再被领取。
        assert await packs.list_user_job_ids(owner) == candidates
        assert await packs.claim_next_pending(now_ms=10) == foreign


async def test_delete_user_jobs_rolls_back_when_the_quota_rebuild_fails(
    database: SQLiteDatabase,
) -> None:
    owner = await create_user(database, quota=1000)
    job_id = await pack_id(database, owner)
    async with SQLiteUnitOfWork(database) as uow:
        await QuotaRepository(uow.connection).reserve(owner, 120)
        await uow.connection.execute(
            text(
                "CREATE TRIGGER test_block_quota_rebuild "
                "BEFORE UPDATE ON quota_accounts "
                "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
            )
        )

    with pytest.raises(IntegrityError):
        async with SQLiteUnitOfWork(database) as uow:
            await PackRepository(uow.connection).delete_user_jobs_and_rebuild_quota(
                user_id=owner
            )

    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        assert await packs.list_user_job_ids(owner) == [job_id], "删除必须随 rebuild 失败整体回滚"
        assert (await QuotaRepository(uow.connection).get(owner)).reserved_bytes == 120
        await uow.connection.execute(text("DROP TRIGGER test_block_quota_rebuild"))
        await packs.delete_user_jobs_and_rebuild_quota(user_id=owner)
        assert await packs.list_user_job_ids(owner) == []
        assert (await QuotaRepository(uow.connection).get(owner)).reserved_bytes == 0


async def _seed_user(database, username: str = "owner", *, quota: int = 10_000) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username, password_hash="ab" * 32, is_admin=True, quota_bytes=quota, now_ms=1
        )


async def _seed_file(database, user_id: int, index: int, *, size: int = 10) -> tuple[int, int]:
    async with SQLiteUnitOfWork(database) as uow:
        repo = ContentRepository(uow.connection)
        content_id = await repo.create_object(
            kind="file", digest=f"{index:064x}", size=size,
            storage_path=f"objects/file-{index}", now_ms=1,
        )
        file_id = await repo.add_user_file(
            user_id=user_id, content_id=content_id, display_name=f"src-{index}", now_ms=5
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    return content_id, file_id


async def test_admission_sources_resolve_ownership_and_snapshot_fields(database) -> None:
    owner = await _seed_user(database)
    other = await _seed_user(database, "other")
    _, own_file = await _seed_file(database, owner, 1)
    _, foreign_file = await _seed_file(database, other, 2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        rows = repo.list_admission_sources(user_id=owner, user_file_ids=[own_file, foreign_file, 999])
        rows = await rows
        empty = await repo.list_admission_sources(user_id=owner, user_file_ids=[])
    assert [row.user_file_id for row in rows] == [own_file]
    row = rows[0]
    assert (row.content_key, row.display_name, row.created_at_ms, row.size) == ("file:" + f"{1:064x}", "src-1", 5, 10)
    assert row.snapshot() == PackSourceSnapshot(own_file, row.content_id, row.content_key, "src-1", 5, 10)
    assert empty == []


async def test_claim_next_pending_is_globally_single_and_due_gated(database) -> None:
    owner = await _seed_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        first = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=1, reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1)
        second = await repo.create_job(owner_id=owner, output_name="b.zip", pack_format="zip", source_size=1, reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1)
        assert await repo.claim_next_pending(now_ms=10) == first
        job = await repo.get_job(first)
        assert (job.status, job.step, job.step_progress, job.step_started_at_ms) == (
            PackStatus.PACKING, PackStep.VALIDATING, 0, 10
        )
        assert await repo.claim_next_pending(now_ms=11) is None  # 已有 packing：不再领取。
        assert await repo.requeue_transient(first, delay_ms=100, now_ms=20)
        assert await repo.claim_next_pending(now_ms=50) == second  # first 未到期，second 可领。
        assert await repo.claim_next_pending(now_ms=51) is None  # second 正在 packing。
        assert await repo.fail_job(second, error_code="boom", now_ms=60)
        failed = await repo.get_job(second)
        assert (failed.status, failed.error_code, failed.reserved_bytes, failed.finished_at_ms) == (
            PackStatus.FAILED, "boom", 0, 60
        )
        assert await repo.claim_next_pending(now_ms=110) is None  # first 仍未到期。
        assert await repo.claim_next_pending(now_ms=120) == first


async def test_concurrent_claims_allow_exactly_one_winner(database) -> None:
    owner = await _seed_user(database)

    async def claim() -> int | None:
        async with SQLiteUnitOfWork(database) as uow:
            return await PackRepository(uow.connection).claim_next_pending(now_ms=1)

    async with SQLiteUnitOfWork(database) as uow:
        await PackRepository(uow.connection).create_job(
            owner_id=owner, output_name="a.zip", pack_format="zip", source_size=1,
            reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1,
        )
    results = await asyncio.gather(claim(), claim())
    assert sorted(result is not None for result in results) == [False, True]


async def test_step_updates_are_conditional_and_progress_validated(database) -> None:
    owner = await _seed_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=1, reserved_bytes=4, physical_reserved_bytes=4, delete_source=False, now_ms=1)
        await repo.claim_next_pending(now_ms=10)
        assert not await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=11)
        assert await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=12)
        assert await repo.update_step_progress(pack_id, step=PackStep.COMPRESSING, progress=40, now_ms=13)
        job = await repo.get_job(pack_id)
        assert (job.step, job.step_progress, job.step_started_at_ms) == (PackStep.COMPRESSING, 40, 12)
        assert not await repo.update_step_progress(pack_id, step=PackStep.VALIDATING, progress=10, now_ms=14)
        with pytest.raises(DomainError):
            await repo.update_step_progress(pack_id, step=PackStep.COMPRESSING, progress=101, now_ms=15)
        assert await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=16)
        with pytest.raises(DomainError):
            await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, "bad"), now_ms=17)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, f"{5:064x}"), now_ms=17)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, f"{5:064x}"), now_ms=18)  # 幂等
        with pytest.raises(DomainError):
            await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 5, f"{5:064x}"), now_ms=19)


async def test_complete_job_converts_reservation_and_installs_output(database) -> None:
    owner = await _seed_user(database)
    _, source_file = await _seed_file(database, owner, 1, size=10)
    digest = f"{7:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="out.zip", pack_format="zip", source_size=10, reserved_bytes=10, physical_reserved_bytes=10, delete_source=False, now_ms=1)
        await QuotaRepository(uow.connection).reserve(owner, 10)
        await repo.add_source(pack_id, PackSourceSnapshot(source_file, 1, "file:x", "src-1", 5, 10))
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 10, digest), now_ms=5)

        content_id = await repo.complete_job(pack_id, now_ms=6, storage_path=f"objects/file-{digest}")
        job = await repo.get_job(pack_id)
        quota = await QuotaRepository(uow.connection).get(owner)
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(user_id=owner, content_id=content_id)
        record = await content.get_object(content_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(owner)
    assert job.status is PackStatus.DONE
    assert (job.reserved_bytes, job.physical_reserved_bytes, job.finished_at_ms) == (0, 0, 6)
    assert job.output_content_id == content_id
    assert job.output_content_key == f"file:{digest}"
    assert quota == Quota(10_000, 20, 0)  # 来源 10 + 输出 10，预留已转 used。
    assert output_file is not None
    assert (record.storage_path, record.size) == (f"objects/file-{digest}", 10)
    assert rebuilt == quota  # 与权威 rebuild 口径一致。

    # 已完成或无 prepared 的任务不能再次完成。
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError):
            await PackRepository(uow.connection).complete_job(
                pack_id, now_ms=7, storage_path=f"objects/file-{digest}"
            )


async def test_complete_job_reuses_existing_output_identity(database) -> None:
    owner = await _seed_user(database)
    digest = f"{9:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        existing_id = await content.create_object(
            kind="file", digest=digest, size=8, storage_path=f"objects/file-{digest}", now_ms=1
        )
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="out.zip", pack_format="zip", source_size=8, reserved_bytes=8, physical_reserved_bytes=8, delete_source=False, now_ms=1)
        await QuotaRepository(uow.connection).reserve(owner, 8)
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 8, digest), now_ms=5)
        content_id = await repo.complete_job(pack_id, now_ms=6, storage_path=f"objects/file-{digest}")
        quota = await QuotaRepository(uow.connection).get(owner)
    assert content_id == existing_id  # 秒传：复用既有内容对象。
    assert quota == Quota(10_000, 8, 0)  # 仅输出引用（无既有文件）。


async def test_complete_job_creates_a_new_generation_alongside_a_retired_identity(database) -> None:
    """B5：产物身份命中删除态对象时不再等待：按传入的代际路径新建 ACTIVE 对象，旧行原样。"""
    owner = await _seed_user(database)
    digest = f"{11:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        retired_id = await content.create_object(
            kind="file", digest=digest, size=8, storage_path=f"objects/file-{digest}", now_ms=1
        )
        assert await content.claim_orphan_delete(
            retired_id, now_ms=2, lease_owner="content-deletion", lease_ttl_ms=300_000
        )
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(
            owner_id=owner, output_name="out.zip", pack_format="zip", source_size=8,
            reserved_bytes=8, physical_reserved_bytes=8, delete_source=False, now_ms=1,
        )
        await QuotaRepository(uow.connection).reserve(owner, 8)
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 8, digest), now_ms=5)
        generation = f"objects/file-{digest}-p{pack_id}"

        content_id = await repo.complete_job(pack_id, now_ms=6, storage_path=generation)
        job = await repo.get_job(pack_id)

    assert content_id != retired_id
    assert job.status is PackStatus.DONE
    assert job.output_content_id == content_id
    assert job.output_content_key == f"file:{digest}"
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        assert (await content.get_object(content_id)).storage_path == generation
        assert (await content.get_object(retired_id)).deletion_state is ContentDeletionState.PENDING_DELETE
        assert (await content.find_user_file(user_id=owner, content_id=content_id)) is not None


async def test_output_storage_path_three_states(database) -> None:
    """ACTIVE 同键 → 复用其路径；只有旧代际 → 本任务代际位；无同键行 → 无代际规范位。"""
    digest = f"{21:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        content = ContentRepository(uow.connection)
        assert await repo.output_storage_path(digest, 7) == f"objects/file-{digest}"
        retired_id = await content.create_object(
            kind="file", digest=digest, size=8, storage_path=f"objects/file-{digest}", now_ms=1
        )
        assert await repo.output_storage_path(digest, 7) == f"objects/file-{digest}", "ACTIVE 同键直接复用其路径"
        assert await content.claim_orphan_delete(
            retired_id, now_ms=2, lease_owner="worker", lease_ttl_ms=1000
        )
        assert await repo.output_storage_path(digest, 7) == f"objects/file-{digest}-p7"
        await content.create_object(
            kind="file", digest=digest, size=8, storage_path=f"objects/file-{digest}-a9", now_ms=3
        )
        assert await repo.output_storage_path(digest, 7) == f"objects/file-{digest}-a9", "新 ACTIVE 位于另一代际时按其路径复用"
        # content_registered_at：只看 ACTIVE 行是否引用该路径。
        assert await repo.content_registered_at(f"objects/file-{digest}-a9")
        assert not await repo.content_registered_at(f"objects/file-{digest}")
        assert not await repo.content_registered_at(f"objects/file-{digest}-p7")


async def test_mark_cancelled_clears_reservation_and_prepared(database) -> None:
    owner = await _seed_user(database)
    digest = f"{3:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=4, reserved_bytes=4, physical_reserved_bytes=4, delete_source=False, now_ms=1)
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, digest), now_ms=5)
        assert await repo.mark_cancelled(pack_id, now_ms=6)
        job = await repo.get_job(pack_id)
        assert not await repo.mark_cancelled(pack_id, now_ms=7)
    assert (job.status, job.prepared, job.reserved_bytes, job.finished_at_ms) == (
        PackStatus.CANCELLED, None, 0, 6
    )


async def test_source_cleanup_state_machine_converges(database) -> None:
    owner = await _seed_user(database, quota=100_000)
    _, first = await _seed_file(database, owner, 1)
    _, second = await _seed_file(database, owner, 2)
    digest = f"{4:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        # 合法预算：20 来源 + 2*(512+2*5) 元数据 + 65536 冗余。
        pack_id = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=20, reserved_bytes=66_600, physical_reserved_bytes=66_600, delete_source=True, now_ms=1)
        await QuotaRepository(uow.connection).reserve(owner, 66_600)
        await repo.add_source(pack_id, PackSourceSnapshot(first, 1, "file:a", "src-1", 5, 10))
        await repo.add_source(pack_id, PackSourceSnapshot(second, 2, "file:b", "src-2", 5, 10))
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 20, digest), now_ms=5)
        await repo.complete_job(pack_id, now_ms=6, storage_path=f"objects/file-{digest}")
        assert (await repo.get_job(pack_id)).cleanup_pending is True
        pending_jobs = await repo.list_cleanup_pending_jobs()
        assert pending_jobs[0].id == pack_id
        assert await repo.count_pending_sources(pack_id) == 2
        with pytest.raises(DomainError):
            await repo.finish_source_cleanup(pack_id, now_ms=7)

        sources = await repo.list_sources(pack_id)
        assert [source.cleanup_status for source in sources] == ["pending", "pending"]
        with pytest.raises(DomainError) as caught:  # 状态机只接受终态写入。
            await repo.set_source_cleanup(sources[0].id, status="pending")
        assert caught.value.code is ErrorCode.INVALID_INPUT
        assert await repo.set_source_cleanup(sources[0].id, status="deleted")
        assert await repo.set_source_cleanup(sources[1].id, status="kept", error_code="renamed")
        with pytest.raises(DomainError):
            await repo.set_source_cleanup(sources[1].id, status="failed")
        assert await repo.finish_source_cleanup(pack_id, now_ms=8)
        assert not await repo.finish_source_cleanup(pack_id, now_ms=9)
        assert await repo.delete_job(pack_id)
        assert not await repo.delete_job(pack_id)
        assert await repo.list_sources(pack_id) == []
    assert sources[1].snapshot.user_file_id == second


async def test_list_active_physical_reports_reservations(database) -> None:
    owner = await _seed_user(database)
    digest = f"{6:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=4, reserved_bytes=4, physical_reserved_bytes=4, delete_source=False, now_ms=1)
        assert [item.reserved_bytes for item in await repo.list_active_physical()] == [4]
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, digest), now_ms=5)
        active = await repo.list_active_physical()
        assert active == [PhysicalPack(PackStatus.PACKING, 4, 4)]
        await repo.fail_job(pack_id, error_code="x", now_ms=6)
        assert await repo.list_active_physical() == []


async def test_requeue_rejects_negative_delay_and_output_identity_conflict_fails(
    database,
) -> None:
    owner = await _seed_user(database)
    digest = f"{8:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(owner_id=owner, output_name="a.zip", pack_format="zip", source_size=4, reserved_bytes=4, physical_reserved_bytes=4, delete_source=False, now_ms=1)
        await repo.claim_next_pending(now_ms=2)
        with pytest.raises(DomainError) as caught:
            await repo.requeue_transient(pack_id, delay_ms=-1, now_ms=3)
        assert caught.value.code is ErrorCode.INVALID_INPUT

        # 同摘要但大小不一致的既有对象：输出身份冲突必须确定性失败。
        content = ContentRepository(uow.connection)
        await content.create_object(
            kind="file", digest=digest, size=99, storage_path=f"objects/file-{digest}", now_ms=1
        )
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=4)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=5)
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 4, digest), now_ms=6)
        with pytest.raises(DomainError) as caught:
            await repo.complete_job(pack_id, now_ms=7, storage_path=f"objects/file-{digest}")
        assert caught.value.code is ErrorCode.INVALID_STATE
        assert (await repo.get_job(pack_id)).status is PackStatus.PACKING


async def _seed_directory(database, user_id: int, *, index: int) -> tuple[int, int]:
    """真实目录内容：UTF-8 路径、文件与目录行各一组。"""
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(
            kind="directory",
            digest=f"{index:064x}",
            size=10,
            storage_path=f"objects/directory-{index}",
            now_ms=1,
        )
        for parent_path, name, kind, size in (
            ("", "目录", "directory", 0),
            ("目录", "空文件.txt", "file", 0),
            ("目录", "数据.bin", "file", 10),
        ):
            await content.add_entry(
                content_id=content_id,
                parent_path=parent_path,
                name=name,
                entry_kind=kind,
                size=size,
                now_ms=1,
            )
        file_id = await content.add_user_file(
            user_id=user_id, content_id=content_id, display_name="dir-1", now_ms=5
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    return content_id, file_id


async def test_content_entry_aggregates_group_by_content_without_loading_rows(database) -> None:
    owner = await _seed_user(database)
    first_id, _ = await _seed_directory(database, owner, index=31)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        empty_id = await content.create_object(
            kind="directory", digest=f"{32:064x}", size=0,
            storage_path="objects/directory-32", now_ms=1,
        )
        other_id = await content.create_object(
            kind="directory", digest=f"{33:064x}", size=5,
            storage_path="objects/directory-33", now_ms=1,
        )
        await content.add_entry(
            content_id=other_id, parent_path="", name="x", entry_kind="file", size=5, now_ms=1
        )
        await content.add_entry(
            content_id=other_id, parent_path="", name="y", entry_kind="directory", size=0, now_ms=1
        )

    statements: list[str] = []

    def capture(_conn, _cursor, statement, *_args) -> None:
        if "content_entries" in statement.lower():
            statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            summaries = await PackRepository(uow.connection).list_content_summaries(
                content_ids=[first_id, empty_id, other_id, 999]
            )
            empty = await PackRepository(uow.connection).list_content_summaries(content_ids=[])
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", capture)

    summary_type = pack_domain.ArchiveEntrySummary
    assert summaries == {
        first_id: summary_type(
            entry_count=3, path_bytes=43, file_bytes=10, directory_count=1, max_path_bytes=20
        ),
        other_id: summary_type(
            entry_count=2, path_bytes=2, file_bytes=5, directory_count=1, max_path_bytes=2
        ),
    }, "缺失聚合表示空目录（零摘要），不返回原始条目"
    assert empty == {}
    assert len(statements) == 1, "只允许一条聚合查询，不加载原始条目"
    assert "group by" in " ".join(statements[0].lower().split())


async def test_create_job_rejects_pending_delete_owner_and_missing_user(database) -> None:
    owner = await _seed_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        accounts = AccountRepository(uow.connection)
        await accounts.mark_pending_delete(user_id=owner, now_ms=2)
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).create_job(
                owner_id=owner, output_name="late.zip", pack_format="zip",
                source_size=10, reserved_bytes=66_068, physical_reserved_bytes=66_068,
                delete_source=False, now_ms=3,
            )
        assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).create_job(
                owner_id=999, output_name="ghost.zip", pack_format="zip",
                source_size=10, reserved_bytes=66_068, physical_reserved_bytes=66_068,
                delete_source=False, now_ms=3,
            )
        assert caught.value.code is ErrorCode.NOT_FOUND
        count = (await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))).scalar_one()
    assert count == 0, "被拒绝的创建不得留下半任务"


async def test_prepared_and_complete_reject_an_output_over_the_frozen_budget(database) -> None:
    owner = await _seed_user(database)
    digest = f"{34:064x}"
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(
            owner_id=owner, output_name="over.zip", pack_format="zip",
            source_size=10, reserved_bytes=120, physical_reserved_bytes=120,
            delete_source=False, now_ms=1,
        )
        await repo.claim_next_pending(now_ms=2)
        await repo.update_step(pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=3)
        await repo.update_step(pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=4)

        with pytest.raises(DomainError) as caught:
            await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 121, digest), now_ms=5)
        assert caught.value.code is ErrorCode.TASK_TOO_LARGE
        assert (await repo.get_job(pack_id)).prepared is None
        await repo.set_prepared(pack_id, PreparedOutput("packs/prepared-1.part", 120, digest), now_ms=6)

        # 受控异常路径：模拟历史/漂移的已批准预算小于已登记输出。
        await uow.connection.execute(
            text("UPDATE pack_jobs SET reserved_bytes = 119 WHERE id = :id"), {"id": pack_id}
        )
        with pytest.raises(DomainError) as caught:
            await repo.complete_job(pack_id, now_ms=7, storage_path=f"objects/file-{digest}")
        assert caught.value.code is ErrorCode.TASK_TOO_LARGE
        job = await repo.get_job(pack_id)
        objects = (
            await uow.connection.execute(text("SELECT COUNT(*) FROM content_objects"))
        ).scalar_one()
    assert job.status is PackStatus.PACKING
    assert job.output_content_id is None
    assert objects == 0, "超预算结算不得创建内容对象"


# 规模要大到计划器确实会评估索引：行数太少时无论有没有部分索引都直接扫完全表。
_SCALED_PACKS = 2000


async def _seed_scaled_pack_jobs(database: SQLiteDatabase, *, packing: bool) -> None:
    """灌入混合状态的打包任务，pending 一律已到期。

    `packing` 决定库里是否存在正在打包的任务：忙检在两种情况下都会执行，
    计划必须走 `ix_pack_jobs_dispatch`。
    """
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.exec_driver_sql(
            "INSERT INTO pack_jobs (owner_id, status, step_progress, pack_format, output_name, "
            "source_size, reserved_bytes, physical_reserved_bytes, delete_source, "
            "cleanup_pending, retry_count, next_attempt_at_ms, created_at_ms, updated_at_ms) "
            "WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total) "
            "SELECT 1, CASE WHEN v % 2 = 0 THEN 'pending' "
            "WHEN :packing = 1 AND v % 97 = 1 THEN 'packing' ELSE 'failed' END, "
            "0, 'zip', 'job-' || v || '.zip', 1, 1, 1, 0, 0, 0, NULL, 1, 1 FROM seq",
            {"total": _SCALED_PACKS, "packing": 1 if packing else 0},
        )


@pytest.mark.parametrize("packing", [False, True], ids=["no-packing", "with-packing"])
async def test_pack_dispatch_queries_use_the_dispatch_partial_index(
    database: SQLiteDatabase, packing: bool
) -> None:
    """候选查找（内含 NOT EXISTS 忙检）、认领与打包恢复扫描都走 `ix_pack_jobs_dispatch`，且不出现整表扫描。

    部分索引要求查询谓词与索引谓词精确匹配。`status IN (?, ?)` 这种绑定列表不匹配
    `status IN ('pending','packing')`，计划会退化为 `SCAN pack_jobs`；这里对仓储真正
    下发的语句与参数做 EXPLAIN，因此能发现只在编译期看起来对的写法。

    恢复扫描 `list_packing_jobs` 与认领查找同属每轮一次，漏掉合取项同样整表扫描。
    """
    await _seed_user(database)
    await _seed_scaled_pack_jobs(database, packing=packing)
    claimed: list[int | None] = []
    resumed: list[list[int]] = []

    async def claim() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            claimed.append(await PackRepository(uow.connection).claim_next_pending(now_ms=10_000))

    async def resume() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            jobs = await PackRepository(uow.connection).list_packing_jobs()
        resumed.append([job.id for job in jobs])

    claim_statements = matching(await capture(database, claim), "pack_jobs")
    resume_statements = matching(await capture(database, resume), "pack_jobs")
    async with database.connection() as connection:
        claim_plans = [await explain(connection, statement) for statement in claim_statements]
        resume_plans = [await explain(connection, statement) for statement in resume_statements]

    # 有 packing 时查找里的 NOT EXISTS 直接落空，只有一条语句；否则是候选查找 + 认领更新两条。
    assert len(claim_plans) == (1 if packing else 2), [plan[0] for plan in claim_plans]
    assert claimed == ([None] if packing else [2]), claimed
    # 恢复扫描每轮一条语句。
    assert len(resume_plans) == 1, [plan[0] for plan in resume_plans]
    for plan in claim_plans + resume_plans:
        assert any("ix_pack_jobs_dispatch" in line for line in plan), plan
        assert full_scans(plan) == [], plan
    # 恢复扫描带 LEFT JOIN，命中行按主键回查 content_objects 是正常的，不是整表扫描。
    assert any(
        "SEARCH content_objects USING INTEGER PRIMARY KEY" in line for line in resume_plans[0]
    ), resume_plans[0]
    if not packing:
        # 认领保留 ORDER BY id 以维持「最老到期任务优先」，代价是多一层临时排序。
        assert any("TEMP B-TREE FOR ORDER BY" in line for line in claim_plans[0]), claim_plans[0]
        # 忙检不再单发一条语句，而是候选查找里的相关子查询。
        assert any("SCALAR SUBQUERY" in line for line in claim_plans[0]), claim_plans[0]

    async with SQLiteUnitOfWork(database) as uow:
        expected = [
            int(row.id)
            for row in (
                await uow.connection.execute(
                    text("SELECT id FROM pack_jobs WHERE status = 'packing' ORDER BY id")
                )
            ).all()
        ]
    assert resumed == [expected], (resumed, expected)
    if packing:
        # 多个 packing 行才检验得到「按 id 升序」与 LEFT JOIN 的命中分支。
        assert len(expected) > 1, expected
    else:
        # 认领把 2 号 pending 转成 packing；下一轮恢复扫描仍必须看到它。
        assert expected == [2], expected


# 旧实现只按状态过滤。保留原文作为等价基准：补合取项不得改变候选集合与顺序。
_LEGACY_PACKING_JOBS = """
SELECT pack_jobs.id
FROM pack_jobs
WHERE pack_jobs.status = :status
ORDER BY pack_jobs.id
"""

# 覆盖全部五种打包状态；带输出内容对象与不带各一条，让 LEFT JOIN 两侧都被走到。
_PACK_STATUS_ROWS = (
    ("pending", PackStatus.PENDING, False),
    ("packing-linked", PackStatus.PACKING, True),
    ("packing-bare", PackStatus.PACKING, False),
    ("done", PackStatus.DONE, True),
    ("failed", PackStatus.FAILED, False),
    ("cancelled", PackStatus.CANCELLED, False),
)


async def _seed_pack_statuses(database: SQLiteDatabase, *, packing: bool) -> dict[str, int]:
    """按 `_PACK_STATUS_ROWS` 建行；`packing` 为假时把 packing 行降级为 failed。

    两种分布都要覆盖，且期望候选不依赖被测查询本身，避免两侧同时退化。
    """
    owner = await _seed_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        content_id = await ContentRepository(uow.connection).create_object(
            kind="file", digest="7" * 64, size=10, storage_path="objects/pack-output", now_ms=1
        )
        by_label: dict[str, int] = {}
        for label, status, linked in _PACK_STATUS_ROWS:
            job_id = await packs.create_job(
                owner_id=owner, output_name=f"{label}.zip", pack_format="zip", source_size=1,
                reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1,
            )
            final = status if packing or status is not PackStatus.PACKING else PackStatus.FAILED
            await uow.connection.execute(
                text(
                    "UPDATE pack_jobs SET status = :status, step = :step, "
                    "output_content_id = :content WHERE id = :id"
                ),
                {
                    "status": final.value,
                    "step": PackStep.COMPRESSING.value if final is PackStatus.PACKING else None,
                    "content": content_id if linked else None,
                    "id": job_id,
                },
            )
            by_label[label] = job_id
        return by_label


@pytest.mark.parametrize("packing", [False, True], ids=["no-packing", "with-packing"])
async def test_list_packing_jobs_matches_the_status_only_query(
    database: SQLiteDatabase, packing: bool
) -> None:
    """补部分索引合取项只改查询形状：候选、顺序与逐字段取值都必须与仅按状态过滤一致。"""
    by_label = await _seed_pack_statuses(database, packing=packing)
    async with SQLiteUnitOfWork(database) as uow:
        repository = PackRepository(uow.connection)
        actual = await repository.list_packing_jobs()
        legacy_rows = (
            await uow.connection.execute(
                text(_LEGACY_PACKING_JOBS), {"status": PackStatus.PACKING.value}
            )
        ).all()
        # 逐字段基准用按主键取单条：它不参与这次形状调整，两侧同时退化才会漏掉。
        independent = [await repository.get_job(job.id) for job in actual]

    expected = [by_label["packing-linked"], by_label["packing-bare"]] if packing else []
    assert [job.id for job in actual] == expected
    assert [job.id for job in actual] == [int(row.id) for row in legacy_rows]
    assert actual == independent
    if packing:
        # LEFT JOIN 两侧都要走到：带输出内容对象的取到 content_key，不带的整列为空。
        assert actual[0].output_content_key == "file:" + "7" * 64
        assert (actual[1].output_content_id, actual[1].output_content_key) == (None, None)


async def test_claim_next_pending_picks_the_oldest_due_id(database) -> None:
    """多个到期候选里认领 id 最小的那个，与到期时间无关。"""
    owner = await _seed_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        job_ids = [
            await repo.create_job(
                owner_id=owner, output_name=f"{name}.zip", pack_format="zip", source_size=1,
                reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1,
            )
            for name in ("a", "b", "c")
        ]
        for job_id, due in zip(job_ids, (900, 100, 500), strict=True):
            await uow.connection.execute(
                text("UPDATE pack_jobs SET next_attempt_at_ms = :due WHERE id = :id"),
                {"due": due, "id": job_id},
            )
        # 全部到期：id 最小者胜出，哪怕它不是最先到期的。
        assert await repo.claim_next_pending(now_ms=1_000) == job_ids[0]


# ---------- B8：签名查找与完成后挂接 ----------

SIGNATURE_A = "a" * 64
SIGNATURE_B = "b" * 64


async def _seed_done_job(
    database: SQLiteDatabase, owner: int, *, signature: str | None, output_name: str = "out.zip"
) -> tuple[int, int]:
    """造一条带输出的 DONE 记录：输出内容对象真实存在，供挂接查找命中。

    产物摘要取输出名的 SHA-256：同一次测试里的输出名各异，产物身份互不相同。
    """
    digest = hashlib.sha256(output_name.encode()).hexdigest()
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_id = await content.create_object(
            kind="file", digest=digest, size=8, storage_path=f"objects/file-{digest}", now_ms=1
        )
        repo = PackRepository(uow.connection)
        pack_id = await repo.create_job(
            owner_id=owner, output_name=output_name, pack_format="zip", source_size=8,
            reserved_bytes=8, physical_reserved_bytes=8, delete_source=False, now_ms=1,
            signature=signature,
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'done', step_progress = 100, output_content_id = :out, "
                 "reserved_bytes = 0, physical_reserved_bytes = 0, finished_at_ms = 2 WHERE id = :id"),
            {"out": output_id, "id": pack_id},
        )
    return pack_id, output_id


async def test_find_active_job_id_by_signature_matches_only_live_jobs_of_the_owner(
    database,
) -> None:
    owner = await _seed_user(database)
    other = await _seed_user(database, "other")
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)

        async def job(user: int, signature: str | None, name: str) -> int:
            return await repo.create_job(
                owner_id=user, output_name=name, pack_format="zip", source_size=1,
                reserved_bytes=1, physical_reserved_bytes=1, delete_source=False, now_ms=1,
                signature=signature,
            )

        pending = await job(owner, SIGNATURE_A, "pending.zip")
        packing = await job(owner, SIGNATURE_A, "packing.zip")
        failed = await job(owner, SIGNATURE_A, "failed.zip")
        cancelled = await job(owner, SIGNATURE_A, "cancelled.zip")
        unsigned = await job(owner, None, "legacy.zip")
        foreign = await job(other, SIGNATURE_A, "foreign.zip")
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing' WHERE id = :id"), {"id": packing}
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'failed' WHERE id = :failed"),
            {"failed": failed},
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'cancelled' WHERE id = :cancelled"),
            {"cancelled": cancelled},
        )

        assert await repo.find_active_job_id_by_signature(owner_id=owner, signature=SIGNATURE_A) == pending
        assert await repo.find_active_job_id_by_signature(owner_id=other, signature=SIGNATURE_A) == foreign
        assert await repo.find_active_job_id_by_signature(owner_id=owner, signature=SIGNATURE_B) is None
        await uow.connection.execute(text("UPDATE pack_jobs SET status = 'cancelled' WHERE id = :id"), {"id": pending})
        assert await repo.find_active_job_id_by_signature(owner_id=owner, signature=SIGNATURE_A) == packing
        # 旧记录没有签名：不猜测、不挂接。
        assert (await repo.get_job(unsigned)).signature is None
        assert (await repo.get_job(packing)).signature == SIGNATURE_A


async def test_find_reusable_output_skips_retired_outputs_and_unsigned_jobs(database) -> None:
    owner = await _seed_user(database)
    _, retired_output = await _seed_done_job(database, owner, signature=SIGNATURE_A, output_name="retired.zip")
    _, active_output = await _seed_done_job(database, owner, signature=SIGNATURE_A, output_name="active.zip")
    await _seed_done_job(database, owner, signature=None, output_name="legacy.zip")
    await _seed_done_job(database, owner, signature=SIGNATURE_B, output_name="other.zip")
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        assert await ContentRepository(uow.connection).claim_orphan_delete(
            retired_output, now_ms=3, lease_owner="t", lease_ttl_ms=1
        ), "第一个输出的引用要先删掉才能标记删除"

        assert await repo.find_reusable_output(SIGNATURE_A) == ReusablePackOutput(active_output, 8)
        assert await repo.find_reusable_output(SIGNATURE_B) is not None
        assert await repo.find_reusable_output("") is None
        assert await repo.find_active_job_id_by_signature(owner_id=owner, signature=SIGNATURE_A) is None, "DONE 不算活跃"
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'failed' WHERE output_content_id = :out"),
            {"out": active_output},
        )
        assert await repo.find_reusable_output(SIGNATURE_A) is None


async def test_attach_completed_job_shapes_the_record_sources_reference_and_quota(database) -> None:
    owner = await _seed_user(database)
    other = await _seed_user(database, "other")
    _, source_file = await _seed_file(database, owner, 1, size=10)
    _, taken_file = await _seed_file(database, other, 2, size=3)
    _, output_id = await _seed_done_job(database, owner, signature=SIGNATURE_A, output_name="first.zip")
    snapshot = PackSourceSnapshot(source_file, 1, "file:" + f"{1:064x}", "src-1", 5, 10)
    foreign_snapshot = PackSourceSnapshot(taken_file, 2, "file:" + f"{2:064x}", "src-2", 5, 3)

    async def attach(user: int, name: str, *, delete_source: bool, sources: list[PackSourceSnapshot], now_ms: int) -> int:
        async with SQLiteUnitOfWork(database) as uow:
            occupied = await DownloadRepository(uow.connection).list_occupied_display_names(user)
            return await PackRepository(uow.connection).attach_completed_job(
                owner_id=user, output_name=name, pack_format="zip", signature=SIGNATURE_A,
                delete_source=delete_source, source_size=sum(s.size for s in sources), sources=sources,
                output=ReusablePackOutput(output_id, 8), now_ms=now_ms, occupied_names=occupied,
            )

    attached = await attach(owner, "again.zip", delete_source=True, sources=[snapshot], now_ms=10)
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(attached)
        sources = await PackRepository(uow.connection).list_sources(attached)
        quota = await QuotaRepository(uow.connection).get(owner)
        rebuilt = await QuotaRepository(uow.connection).rebuild(owner)
        output_names = (
            await uow.connection.execute(
                text("SELECT display_name FROM user_files WHERE user_id = :u AND content_id = :c"),
                {"u": owner, "c": output_id},
            )
        ).scalars().all()
    assert (job.status, job.step, job.step_progress, job.finished_at_ms) == (PackStatus.DONE, None, 100, 10)
    assert (job.reserved_bytes, job.physical_reserved_bytes, job.output_content_id) == (0, 0, output_id)
    assert (job.cleanup_pending, job.delete_source, job.signature, job.output_name) == (True, True, SIGNATURE_A, "again.zip")
    assert [(s.snapshot, s.cleanup_status) for s in sources] == [(snapshot, "pending")]
    assert output_names == ["again.zip"], "请求者此前不拥有输出：按本次请求名建立引用"
    assert quota == rebuilt == Quota(10_000, 18, 0), "来源 10 + 本次挂接的输出 8"

    # 已拥有同内容：不新建引用、不重复计费；记录里的输出名沿用既有引用名。
    again = await attach(owner, "third.zip", delete_source=False, sources=[snapshot], now_ms=11)
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(again)
        quota = await QuotaRepository(uow.connection).get(owner)
        output_names = (
            await uow.connection.execute(
                text("SELECT display_name FROM user_files WHERE user_id = :u AND content_id = :c"),
                {"u": owner, "c": output_id},
            )
        ).scalars().all()
    assert (job.output_name, job.cleanup_pending) == ("again.zip", False)
    assert output_names == ["again.zip"]
    assert quota == Quota(10_000, 18, 0)

    # 另一个用户：独立的引用、输出名与配额；delete_source 按自己的记录决定。
    foreign = await attach(other, "theirs.zip", delete_source=False, sources=[foreign_snapshot], now_ms=12)
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(foreign)
        quota = await QuotaRepository(uow.connection).get(other)
        rebuilt = await QuotaRepository(uow.connection).rebuild(other)
        foreign_sources = await PackRepository(uow.connection).list_sources(foreign)
    assert (job.cleanup_pending, job.delete_source, job.owner_id) == (False, False, other)
    assert [source.cleanup_status for source in foreign_sources] == ["kept"], (
        "不删源的挂接与 complete_job 一致：来源不得停在 pending 永久占用文件删除"
    )
    assert quota == rebuilt == Quota(10_000, 11, 0), "自己的来源 3 + 本次挂接的输出 8"

    # 请求者已有同名文件且尚未拥有该内容：分配 src-3 (2) 并完成挂接，不再迟到失败。
    third = await _seed_user(database, "third")
    _, third_source = await _seed_file(database, third, 3, size=4)
    conflicted = await attach(
        third, "src-3", delete_source=False,
        sources=[PackSourceSnapshot(third_source, 3, "file:" + f"{3:064x}", "src-3", 5, 4)],
        now_ms=13,
    )
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(conflicted)
        count = (await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))).scalar_one()
        quota = await QuotaRepository(uow.connection).get(third)
    assert (job.output_name, job.status) == ("src-3 (2)", PackStatus.DONE)
    assert count == 5, "首条 DONE、两次本人挂接、一次他人挂接、一次冲突分配挂接"
    assert quota == Quota(10_000, 12, 0), "来源 4 + 挂接输出 8"


async def test_attach_completed_job_requires_quota_headroom(database) -> None:
    owner = await _seed_user(database, quota=12)
    _, source_file = await _seed_file(database, owner, 1, size=10)
    _, output_id = await _seed_done_job(database, owner, signature=SIGNATURE_A)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(text("DELETE FROM user_files WHERE content_id = :c"), {"c": output_id})
        await QuotaRepository(uow.connection).rebuild(owner)
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).attach_completed_job(
                owner_id=owner, output_name="tight.zip", pack_format="zip", signature=SIGNATURE_A,
                delete_source=False, source_size=10,
                sources=[PackSourceSnapshot(source_file, 1, "file:" + f"{1:064x}", "src-1", 5, 10)],
                output=ReusablePackOutput(output_id, 8), now_ms=10, occupied_names=set(),
            )
        assert caught.value.code is ErrorCode.QUOTA_EXCEEDED
        count = (await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))).scalar_one()
    assert count == 1, "配额不足时整体回滚，不留半条记录"


async def test_attach_completed_job_rejects_pending_delete_owner_and_missing_user(database) -> None:
    """挂接是第二条创建路径：与 create_job 同口径拒绝正在删除或不存在的账号，不留引用与配额变动。"""
    owner = await _seed_user(database)
    _, source_file = await _seed_file(database, owner, 1, size=10)
    _, output_id = await _seed_done_job(database, owner, signature=SIGNATURE_A)
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).mark_pending_delete(user_id=owner, now_ms=2)
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        with pytest.raises(DomainError) as caught:
            await repo.attach_completed_job(
                owner_id=owner, output_name="late.zip", pack_format="zip", signature=SIGNATURE_A,
                delete_source=False, source_size=10,
                sources=[PackSourceSnapshot(source_file, 1, "file:" + f"{1:064x}", "src-1", 5, 10)],
                output=ReusablePackOutput(output_id, 8), now_ms=10, occupied_names=set(),
            )
        assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
        with pytest.raises(DomainError) as caught:
            await repo.attach_completed_job(
                owner_id=999, output_name="ghost.zip", pack_format="zip", signature=SIGNATURE_A,
                delete_source=False, source_size=10,
                sources=[PackSourceSnapshot(source_file, 1, "file:" + f"{1:064x}", "src-1", 5, 10)],
                output=ReusablePackOutput(output_id, 8), now_ms=10, occupied_names=set(),
            )
        assert caught.value.code is ErrorCode.NOT_FOUND
        count = (await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))).scalar_one()
        references = (
            await uow.connection.execute(
                text("SELECT COUNT(*) FROM user_files WHERE content_id = :c"), {"c": output_id}
            )
        ).scalar_one()
    assert (count, references) == (1, 0), "被拒的挂接不新增记录与引用"


async def test_signature_lookups_use_persistent_indexes(database: SQLiteDatabase) -> None:
    """owner+签名与纯签名查找都直接按签名定位，不被 owner 索引带偏。"""
    owner = await _seed_user(database)
    await _seed_done_job(database, owner, signature=SIGNATURE_A)
    await _seed_scaled_pack_jobs(database, packing=False)

    async def lookups() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            repo = PackRepository(uow.connection)
            await repo.find_active_job_id_by_signature(owner_id=owner, signature=SIGNATURE_A)
            await repo.find_reusable_output(SIGNATURE_A)

    statements = matching(await capture(database, lookups), "pack_jobs")
    async with database.connection() as connection:
        plans = [await explain(connection, statement) for statement in statements]
    assert len(plans) == 2, [plan[0] for plan in plans]
    active_plan, reusable_plan = plans
    assert any("ix_pack_jobs_signature_owner_id" in line for line in active_plan), active_plan
    assert any("ix_pack_jobs_signature" in line for line in reusable_plan), reusable_plan
    assert full_scans(active_plan + reusable_plan) == []
