"""6000 行数据上的真实仓储 SQL 执行计划回归。

运行 `pytest -s` 时，每条证据包含 SQL、绑定参数、完整计划、统计模式和目标行数。
D7 候选索引只在临时库中实验；最终是否纳入由两种统计模式下的 MULTI-INDEX OR 计划决定。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path

import pytest
from sqlalchemy import Table, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.dml import Delete

from aria2deck.domain.downloads import AttemptStatus, SubscriptionStatus
from aria2deck.domain.packs import PackStatus
from aria2deck.domain.quota import Quota
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.download_links import DownloadLinkRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.schema import (
    content_objects,
    download_attempts,
    download_link_tokens,
    download_sources,
    index_statement,
    pack_jobs,
    quota_accounts,
    share_links,
    task_subscriptions,
    user_files,
    users,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .query_plan import Statement, capture, explain, full_scans, matching

ROW_COUNT = 6000
D7_MAX_INDEX = "ix_download_link_tokens_max_expires"
D7_IDLE_INDEX = "ix_download_link_tokens_last_used"
D7_NOW_MS = 100_000
D7_IDLE_MS = 1_000
# D7 最终决定：纳入 (13,2)。两种统计模式下均为 MULTI-INDEX OR，分别命中两列索引。
QUERY_INDEX_NAMES = (
    "ix_download_attempts_completed_content_pending",
    "ix_download_attempts_source",
    "ix_download_attempts_unconsumed_status",
    "ix_download_attempts_resource_status_id",
    "ix_pack_jobs_owner_id",
    "ix_pack_jobs_signature_owner_id",
    "ix_share_links_owner_id",
    "ix_task_subscriptions_status_finished",
    D7_MAX_INDEX,
    D7_IDLE_INDEX,
)
DROP_QUERY_INDEX_STATEMENTS = (
    "DROP INDEX ix_download_attempts_completed_content_pending",
    "DROP INDEX ix_download_attempts_source",
    "DROP INDEX ix_download_attempts_unconsumed_status",
    "DROP INDEX ix_download_attempts_resource_status_id",
    "DROP INDEX ix_pack_jobs_owner_id",
    "DROP INDEX ix_pack_jobs_signature_owner_id",
    "DROP INDEX ix_share_links_owner_id",
    "DROP INDEX ix_task_subscriptions_status_finished",
    "DROP INDEX ix_download_link_tokens_max_expires",
    "DROP INDEX ix_download_link_tokens_last_used",
)


@pytest.fixture(params=["without_stats", "analyzed"])
async def plan_database(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[SQLiteDatabase, str]]:
    database = SQLiteDatabase(tmp_path / f"{request.param}.db")
    await initialize_database(database)
    yield database, str(request.param)
    await database.close()


async def _prepare_plan_database(database: SQLiteDatabase, stats_mode: str) -> None:
    if stats_mode == "analyzed":
        async with database.connection() as connection:
            await connection.exec_driver_sql("ANALYZE")
            await connection.commit()


async def _drop_query_indexes(connection: AsyncConnection) -> None:
    for statement in DROP_QUERY_INDEX_STATEMENTS:
        await connection.exec_driver_sql(statement)


async def _restore_query_indexes(database: SQLiteDatabase, stats_mode: str) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        for name in QUERY_INDEX_NAMES:
            await uow.connection.exec_driver_sql(index_statement(name))
    await _prepare_plan_database(database, stats_mode)


BusinessAction = Callable[[AsyncConnection], Awaitable[object]]


async def _capture_business(
    database: SQLiteDatabase, action: BusinessAction
) -> tuple[object, list[Statement]]:
    observed: object = None

    async def invoke() -> None:
        nonlocal observed
        async with database.connection() as connection:
            try:
                observed = await action(connection)
            finally:
                await connection.rollback()

    statements = await capture(database, invoke)
    return observed, statements


def _assert_same_business(
    lane: str, stats_mode: str, before: object, after: object
) -> None:
    identical = before == after
    print(f"BUSINESS lane={lane} stats={stats_mode} identical={identical}")
    assert identical, (lane, before, after)


async def _row_count(connection: AsyncConnection, table: Table) -> int:
    return int(
        (await connection.execute(select(func.count()).select_from(table))).scalar_one()
    )


async def _explain_with_evidence(
    database: SQLiteDatabase,
    *,
    lane: str,
    stats_mode: str,
    table: Table,
    statement: Statement,
) -> list[str]:
    async with database.connection() as connection:
        await connection.exec_driver_sql("PRAGMA automatic_index = OFF")
        automatic_index = (
            await connection.exec_driver_sql("PRAGMA automatic_index")
        ).scalar_one()
        sqlite_version = (
            await connection.exec_driver_sql("SELECT sqlite_version()")
        ).scalar_one()
        has_stat1 = (
            await connection.exec_driver_sql(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
            )
        ).scalar_one()
        rows = await _row_count(connection, table)
        plan = await explain(connection, statement)
    sql, parameters = statement
    print(
        f"\nPLAN lane={lane} stats={stats_mode} sqlite={sqlite_version} "
        f"sqlite_stat1={has_stat1} automatic_index={automatic_index} "
        f"table={table.name} rows={rows}\nSQL={sql}\nPARAMETERS={parameters!r}\n"
        + "\n".join(f"PLAN_ROW={line}" for line in plan)
    )
    assert automatic_index == 0
    assert rows == ROW_COUNT
    return plan


async def _assert_index_plan(
    database: SQLiteDatabase,
    *,
    lane: str,
    stats_mode: str,
    table: Table,
    statement: Statement,
    index_name: str,
    reject_full_scans: bool = True,
) -> list[str]:
    plan = await _explain_with_evidence(
        database,
        lane=lane,
        stats_mode=stats_mode,
        table=table,
        statement=statement,
    )
    assert any(
        line.startswith(f"SEARCH {table.name} ") and index_name in line
        for line in plan
    ), (lane, index_name, plan)
    if reject_full_scans:
        assert not [line for line in full_scans(plan) if table.name in line], (lane, plan)
    return plan


def _one(statements: list[Statement], fragment: str) -> Statement:
    found = matching(statements, fragment)
    assert len(found) == 1, (fragment, [statement[0] for statement in found])
    return found[0]


async def _seed_source_and_attempts(
    connection: AsyncConnection,
    *,
    attempts: Sequence[dict[str, object]],
) -> None:
    await connection.execute(
        download_sources.insert().values(
            id=1,
            kind="http",
            resource_key="rk-target",
            payload_json="{}",
            options_json="{}",
            display_name="target.bin",
            created_at_ms=1,
        )
    )
    await connection.execute(download_attempts.insert(), list(attempts))


def _attempt_row(
    index: int,
    *,
    status: AttemptStatus = AttemptStatus.COMPLETED,
    resource_key: str = "rk-target",
    completed_content_id: int | None = None,
    result_consumed_at_ms: int | None = 1,
) -> dict[str, object]:
    return {
        "id": index,
        "source_id": 1,
        "resource_key": resource_key,
        "gid": f"{index:016x}",
        "status": status.value,
        "completed_content_id": completed_content_id,
        "submission_state": "submitted",
        "completed_length": 10,
        "physical_reserved_bytes": 0,
        "created_at_ms": index,
        "updated_at_ms": index,
        "finished_at_ms": index,
        "result_consumed_at_ms": result_consumed_at_ms,
    }


def _content_row(content_id: int) -> dict[str, object]:
    return {
        "id": content_id,
        "content_key": f"file:{content_id:064x}",
        "kind": "file",
        "digest": f"{content_id:064x}",
        "size": 10,
        "storage_path": f"objects/{content_id}",
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }


async def _seed_content(connection: AsyncConnection, content_id: int) -> None:
    await connection.execute(content_objects.insert().values(**_content_row(content_id)))


async def _seed_users(connection: AsyncConnection) -> None:
    await connection.execute(
        users.insert(),
        [
            {
                "id": user_id,
                "username": f"user-{user_id}",
                "username_key": f"user-{user_id}",
                "password_hash": "test-hash",
                "is_admin": user_id == 1,
                "quota_bytes": 100_000,
                "created_at_ms": 1,
                "updated_at_ms": 1,
            }
            for user_id in (1, 2)
        ],
    )


async def test_completed_content_plans(
    plan_database: tuple[SQLiteDatabase, str],
) -> None:
    """D1：回收预览与孤儿认领的未消费 attempt 子查询都走部分索引。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_content(uow.connection, 1)
        await _seed_content(uow.connection, 2)
        await _seed_source_and_attempts(
            uow.connection,
            attempts=[
                _attempt_row(
                    index,
                    completed_content_id=1 if index <= 3000 else 2,
                    result_consumed_at_ms=None if index == ROW_COUNT else 1,
                )
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    async def storage_candidates(connection: AsyncConnection) -> object:
        candidates = await ContentRepository(connection).storage_reclaim_candidates([1, 2])
        assert candidates[1].in_use is False
        assert candidates[2].in_use is True
        return candidates

    async def claim(
        connection: AsyncConnection, content_id: int, expected: bool
    ) -> tuple[object, ...]:
        claimed = await ContentRepository(connection).claim_orphan_delete(
            content_id,
            now_ms=10,
            lease_owner="plan-test",
            lease_ttl_ms=100,
        )
        assert claimed is expected
        row = (
            await connection.execute(
                select(content_objects).where(content_objects.c.id == content_id)
            )
        ).one()
        return claimed, *tuple(row)

    lanes = (
        ("D1.storage_reclaim_candidates", storage_candidates),
        ("D1.claim_orphan_delete.reclaimable", lambda connection: claim(connection, 1, True)),
        ("D1.claim_orphan_delete.blocked", lambda connection: claim(connection, 2, False)),
    )
    captured = []
    for lane, action in lanes:
        result, statements = await _capture_business(database, action)
        captured.append((lane, action, result, statements))
    for lane, _action, _result, statements in captured:
        await _explain_with_evidence(
            database,
            lane=f"{lane}.without_index",
            stats_mode=stats_mode,
            table=download_attempts,
            statement=_one(statements, "download_attempts"),
        )
    await _restore_query_indexes(database, stats_mode)
    for lane, action, before, _before_statements in captured:
        after, statements = await _capture_business(database, action)
        _assert_same_business(lane, stats_mode, before, after)
        await _assert_index_plan(
            database,
            lane=lane,
            stats_mode=stats_mode,
            table=download_attempts,
            statement=_one(statements, "download_attempts"),
            index_name="ix_download_attempts_completed_content_pending",
        )


async def test_detach_unused_sources_plan(
    plan_database: tuple[SQLiteDatabase, str],
) -> None:
    """D2：历史脱离来源时按 source_id 定位 attempt，不扫全部下载历史。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_source_and_attempts(
            uow.connection,
            attempts=[_attempt_row(index) for index in range(1, ROW_COUNT + 1)],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    async def detach(connection: AsyncConnection) -> tuple[object, ...]:
        detached = await DownloadRepository(connection).detach_unused_sources(now_ms=10)
        assert detached == 1
        row = (
            await connection.execute(
                select(download_sources).where(download_sources.c.id == 1)
            )
        ).one()
        return detached, *tuple(row)

    before, before_statements = await _capture_business(database, detach)
    statement = _one(before_statements, "UPDATE download_sources")
    await _explain_with_evidence(
        database,
        lane="D2.detach_unused_sources.without_index",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
    )
    await _restore_query_indexes(database, stats_mode)
    after, statements = await _capture_business(database, detach)
    _assert_same_business("D2.detach_unused_sources", stats_mode, before, after)
    await _assert_index_plan(
        database,
        lane="D2.detach_unused_sources",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
        index_name="ix_download_attempts_source",
    )


async def test_terminal_cleanup_plan(
    plan_database: tuple[SQLiteDatabase, str],
) -> None:
    """D3a：6000 条全已消费终态记录下，空闲轮询仍只查未消费部分索引。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        statuses = (
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        )
        await _seed_source_and_attempts(
            uow.connection,
            attempts=[
                _attempt_row(index, status=statuses[index % len(statuses)])
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    async def pending_work(connection: AsyncConnection) -> object:
        pending = await DownloadRepository(connection).has_pending_polling_work()
        assert pending is False
        return pending

    before, before_statements = await _capture_business(database, pending_work)
    statement = _one(before_statements, "SELECT")
    await _explain_with_evidence(
        database,
        lane="D3a.has_pending_polling_work.terminal_cleanup.without_index",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
    )
    await _restore_query_indexes(database, stats_mode)
    after, statements = await _capture_business(database, pending_work)
    _assert_same_business("D3a.has_pending_polling_work", stats_mode, before, after)
    statement = _one(statements, "SELECT")
    plan = await _assert_index_plan(
        database,
        lane="D3a.has_pending_polling_work.terminal_cleanup",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
        index_name="ix_download_attempts_unconsumed_status",
        reject_full_scans=False,
    )
    terminal_plan = plan[plan.index("SCALAR SUBQUERY 3") + 1 :]
    assert full_scans(terminal_plan) == [], terminal_plan
    assert not any("ix_download_attempts_status" in line for line in terminal_plan)


async def test_completed_attempt_plan(
    plan_database: tuple[SQLiteDatabase, str],
) -> None:
    """D3b：单资源完成记录去重直接按 id DESC 取最新行，不再临时排序。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            content_objects.insert(),
            [_content_row(index) for index in range(1, ROW_COUNT + 1)],
        )
        await _seed_source_and_attempts(
            uow.connection,
            attempts=[
                _attempt_row(
                    index,
                    status=(
                        AttemptStatus.FAILED
                        if index % 3 == 0
                        else AttemptStatus.COMPLETED
                    ),
                    completed_content_id=None if index % 3 == 0 else index,
                )
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    async def find_completed(connection: AsyncConnection) -> object:
        record = await DownloadRepository(connection).find_completed_attempt(("rk-target",))
        assert record is not None and record.id == ROW_COUNT - 1
        return record

    before, before_statements = await _capture_business(database, find_completed)
    statement = _one(before_statements, "FROM download_attempts")
    before_plan = await _explain_with_evidence(
        database,
        lane="D3b.find_completed_attempt.without_index",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
    )
    assert any("USE TEMP B-TREE FOR ORDER BY" in line for line in before_plan)

    await _restore_query_indexes(database, stats_mode)
    after, statements = await _capture_business(database, find_completed)
    _assert_same_business("D3b.find_completed_attempt", stats_mode, before, after)
    statement = _one(statements, "FROM download_attempts")
    plan = await _assert_index_plan(
        database,
        lane="D3b.find_completed_attempt.single_resource",
        stats_mode=stats_mode,
        table=download_attempts,
        statement=statement,
        index_name="ix_download_attempts_resource_status_id",
    )
    assert not any("USE TEMP B-TREE FOR ORDER BY" in line for line in plan)


def _pack_status(index: int) -> PackStatus:
    return (PackStatus.PENDING, PackStatus.PACKING, PackStatus.FAILED, PackStatus.CANCELLED)[
        index % 4
    ]


async def test_pack_owner_plans(plan_database: tuple[SQLiteDatabase, str]) -> None:
    """D4：owner 查询走 owner 索引，活动签名查询走 signature+owner+id 复合索引。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_users(uow.connection)
        await _seed_content(uow.connection, 1)
        await uow.connection.execute(
            user_files.insert().values(
                id=1,
                user_id=1,
                content_id=1,
                display_name="before.bin",
                created_at_ms=1,
            )
        )
        await uow.connection.execute(
            pack_jobs.insert(),
            [
                {
                    "id": index,
                    "owner_id": 1 if index % 2 else 2,
                    "status": _pack_status(index).value,
                    "output_name": f"pack-{index}.zip",
                    "signature": "sig-shared" if index <= 4000 else f"sig-{index}",
                    "pack_format": "zip",
                    "source_size": 10,
                    "reserved_bytes": (
                        1
                        if index % 2 and _pack_status(index) in {PackStatus.PENDING, PackStatus.PACKING}
                        else 0
                    ),
                    "physical_reserved_bytes": 0,
                    "delete_source": False,
                    "created_at_ms": index,
                    "updated_at_ms": index,
                }
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)
    active_names = {
        f"pack-{index}.zip"
        for index in range(1, ROW_COUNT + 1)
        if index % 2 and _pack_status(index) in {PackStatus.PENDING, PackStatus.PACKING}
    }

    async def recent(connection: AsyncConnection) -> object:
        records = await PackRepository(connection).list_recent_jobs(user_id=1, limit=3)
        assert [record.id for record in records] == [5999, 5997, 5995]
        return records

    async def occupied(connection: AsyncConnection) -> object:
        names = await DownloadRepository(connection).list_occupied_display_names(1)
        assert names == {"before.bin", *active_names}
        return names

    async def rename(connection: AsyncConnection) -> tuple[object, ...]:
        await ContentRepository(connection).rename_user_file(
            user_id=1, file_id=1, new_name="after.bin"
        )
        row = (
            await connection.execute(select(user_files).where(user_files.c.id == 1))
        ).one()
        return tuple(row)

    async def rebuild(connection: AsyncConnection) -> tuple[object, ...]:
        quota = await QuotaRepository(connection).rebuild(1)
        assert quota == Quota(100_000, 10, len(active_names))
        account = (
            await connection.execute(
                select(quota_accounts).where(quota_accounts.c.user_id == 1)
            )
        ).one()
        return quota, *tuple(account)

    async def active_signature(connection: AsyncConnection) -> object:
        active_id = await PackRepository(connection).find_active_job_id_by_signature(
            owner_id=1, signature="sig-shared"
        )
        assert active_id == 1
        return active_id

    actions = (
        ("D4.list_recent_jobs", recent, "FROM pack_jobs", "ix_pack_jobs_owner_id"),
        (
            "D4.list_occupied_display_names",
            occupied,
            "FROM pack_jobs",
            "ix_pack_jobs_owner_id",
        ),
        (
            "D4.rename_user_file.active_pack_exists",
            rename,
            "pack_jobs",
            "ix_pack_jobs_owner_id",
        ),
        ("D4.quota_rebuild", rebuild, "FROM pack_jobs", "ix_pack_jobs_owner_id"),
        (
            "D4.find_active_job_id_by_signature",
            active_signature,
            "FROM pack_jobs",
            "ix_pack_jobs_signature_owner_id",
        ),
    )
    captured = []
    for lane, action, fragment, index_name in actions:
        result, statements = await _capture_business(database, action)
        captured.append((lane, action, fragment, index_name, result, statements))
    for lane, _action, fragment, _index_name, _result, statements in captured:
        await _explain_with_evidence(
            database,
            lane=f"{lane}.without_index",
            stats_mode=stats_mode,
            table=pack_jobs,
            statement=_one(statements, fragment),
        )
    await _restore_query_indexes(database, stats_mode)
    for lane, action, fragment, index_name, before, _statements in captured:
        after, statements = await _capture_business(database, action)
        _assert_same_business(lane, stats_mode, before, after)
        await _assert_index_plan(
            database,
            lane=lane,
            stats_mode=stats_mode,
            table=pack_jobs,
            statement=_one(statements, fragment),
            index_name=index_name,
        )


async def test_share_owner_plans(plan_database: tuple[SQLiteDatabase, str]) -> None:
    """D5：分享列表、分页 count/page、计数与全部撤销都按 owner 定位。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_users(uow.connection)
        await _seed_content(uow.connection, 1)
        await uow.connection.execute(
            user_files.insert(),
            [
                {
                    "id": user_id,
                    "user_id": user_id,
                    "content_id": 1,
                    "display_name": f"shared-{user_id}.bin",
                    "created_at_ms": 1,
                }
                for user_id in (1, 2)
            ],
        )
        await uow.connection.execute(
            share_links.insert(),
            [
                {
                    "id": index,
                    "code": f"share-{index}",
                    "owner_id": 1 if index % 2 else 2,
                    "user_file_id": 1 if index % 2 else 2,
                    "file_name": f"shared-{index}.bin",
                    "file_size": 10,
                    "file_kind": "file",
                    "content_key": "file:" + f"{1:064x}",
                    "download_count": 0,
                    "revoked_at_ms": 1 if index % 5 == 0 else None,
                    "created_at_ms": index,
                }
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)
    owner_ids = list(range(1, ROW_COUNT + 1, 2))

    async def list_all(connection: AsyncConnection) -> object:
        records = await ShareRepository(connection).list_shares(1)
        assert [record.id for record in records] == owner_ids
        return records

    async def page(connection: AsyncConnection) -> object:
        records, total = await ShareRepository(connection).page_shares(
            1, now_ms=10_000, offset=17, limit=11
        )
        assert total == len(owner_ids)
        assert [record.id for record in records] == owner_ids[17:28]
        return records, total

    async def count(connection: AsyncConnection) -> object:
        total = await ShareRepository(connection).count_shares(1)
        assert total == len(owner_ids)
        return total

    async def revoke_all(connection: AsyncConnection) -> object:
        expected = sum(1 for index in owner_ids if index % 5 != 0)
        revoked = await ShareRepository(connection).revoke_all_shares(1, now_ms=20_000)
        assert revoked == expected
        rows = (
            await connection.execute(
                select(share_links)
                .where(share_links.c.owner_id == 1)
                .order_by(share_links.c.id)
            )
        ).all()
        return revoked, [tuple(row) for row in rows]

    list_before, list_statements = await _capture_business(database, list_all)
    page_before, page_statements = await _capture_business(database, page)
    count_before, count_statements = await _capture_business(database, count)
    revoke_before, revoke_statements = await _capture_business(database, revoke_all)
    page_queries = matching(page_statements, "share_links")
    assert len(page_queries) == 3
    captured = [
        (
            "D5.list_shares",
            list_all,
            list_before,
            "FROM share_links",
            None,
            _one(list_statements, "FROM share_links"),
        ),
        ("D5.page_shares.count", page, page_before, "share_links", 0, page_queries[0]),
        ("D5.page_shares.page_ids", page, page_before, "share_links", 1, page_queries[1]),
        (
            "D5.count_shares",
            count,
            count_before,
            "FROM share_links",
            None,
            _one(count_statements, "FROM share_links"),
        ),
        (
            "D5.revoke_all_shares",
            revoke_all,
            revoke_before,
            "UPDATE share_links",
            None,
            _one(revoke_statements, "UPDATE share_links"),
        ),
    ]
    for lane, _action, _before, _fragment, _position, statement in captured:
        await _explain_with_evidence(
            database,
            lane=f"{lane}.without_index",
            stats_mode=stats_mode,
            table=share_links,
            statement=statement,
        )
    await _restore_query_indexes(database, stats_mode)
    for lane, action, before, fragment, position, _statement in captured:
        after, statements = await _capture_business(database, action)
        _assert_same_business(lane, stats_mode, before, after)
        if position is None:
            statement = _one(statements, fragment)
        else:
            page_queries = matching(statements, fragment)
            assert len(page_queries) == 3
            statement = page_queries[position]
        await _assert_index_plan(
            database,
            lane=lane,
            stats_mode=stats_mode,
            table=share_links,
            statement=statement,
            index_name="ix_share_links_owner_id",
        )


async def test_expire_history_plan(plan_database: tuple[SQLiteDatabase, str]) -> None:
    """D6：过期清理按终态与 finished_at_ms 定位，更新行数保持不变。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_users(uow.connection)
        await _seed_source_and_attempts(
            uow.connection, attempts=[_attempt_row(1, completed_content_id=None)]
        )
        statuses = (
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
        )
        await uow.connection.execute(
            task_subscriptions.insert(),
            [
                {
                    "id": index,
                    "attempt_id": 1,
                    "user_id": 1 if index % 2 else 2,
                    "status": statuses[index % len(statuses)].value,
                    "reserved_bytes": 0,
                    "display_name": f"task-{index}",
                    "created_at_ms": 1,
                    "updated_at_ms": 1,
                    "finished_at_ms": 100 if index % 2 else 10_000,
                }
                for index in range(1, ROW_COUNT + 1)
            ],
        )
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    async def expire(connection: AsyncConnection) -> object:
        result = await DownloadRepository(connection).expire_history(
            cutoff_ms=1_000, now_ms=2_000
        )
        assert result.expired_tasks == ROW_COUNT // 2
        assert result.detached_sources == 0
        rows = (
            await connection.execute(
                select(
                    task_subscriptions.c.id,
                    task_subscriptions.c.status,
                    task_subscriptions.c.reserved_bytes,
                    task_subscriptions.c.expired_at_ms,
                    task_subscriptions.c.updated_at_ms,
                    task_subscriptions.c.finished_at_ms,
                ).order_by(task_subscriptions.c.id)
            )
        ).all()
        source = (
            await connection.execute(
                select(download_sources).where(download_sources.c.id == 1)
            )
        ).one()
        return result, [tuple(row) for row in rows], tuple(source)

    before, before_statements = await _capture_business(database, expire)
    statement = _one(before_statements, "UPDATE task_subscriptions")
    await _explain_with_evidence(
        database,
        lane="D6.expire_history.without_index",
        stats_mode=stats_mode,
        table=task_subscriptions,
        statement=statement,
    )
    await _restore_query_indexes(database, stats_mode)
    after, statements = await _capture_business(database, expire)
    _assert_same_business("D6.expire_history", stats_mode, before, after)
    statement = _one(statements, "UPDATE task_subscriptions")
    await _assert_index_plan(
        database,
        lane="D6.expire_history",
        stats_mode=stats_mode,
        table=task_subscriptions,
        statement=statement,
        index_name="ix_task_subscriptions_status_finished",
    )


async def _seed_download_links(connection: AsyncConnection) -> None:
    await _seed_users(connection)
    rows: list[dict[str, object]] = []
    for index in range(1, ROW_COUNT + 1):
        category = 4 if index > 300 else (index - 1) // 100 + 1
        max_expired = category in {1, 3}
        idle_expired = category in {2, 3}
        rows.append(
            {
                "token_digest": f"{index:064x}",
                "user_id": 1,
                "file_id": category,
                "path": None,
                "credential_generation": 1,
                "issued_at_ms": D7_NOW_MS - 2_000,
                "last_used_ms": (
                    D7_NOW_MS - D7_IDLE_MS
                    if idle_expired
                    else D7_NOW_MS - D7_IDLE_MS + 1
                ),
                "max_expires_at_ms": (
                    D7_NOW_MS if max_expired else D7_NOW_MS + 1
                ),
            }
        )
    await connection.execute(download_link_tokens.insert(), rows)


async def _capture_purge(
    database: SQLiteDatabase, statement: Delete
) -> tuple[list[Statement], int]:
    deleted = 0

    async def purge() -> None:
        nonlocal deleted
        async with database.connection() as connection:
            result = await connection.execute(statement)
            deleted = int(result.rowcount or 0)
            await connection.rollback()

    statements = await capture(database, purge)
    return statements, deleted


async def _capture_repository_purge(
    database: SQLiteDatabase,
) -> tuple[list[Statement], int]:
    deleted = 0

    async def purge() -> None:
        nonlocal deleted
        async with database.connection() as connection:
            deleted = await DownloadLinkRepository(connection).purge_expired(
                now_ms=D7_NOW_MS, idle_ms=D7_IDLE_MS
            )
            await connection.rollback()

    statements = await capture(database, purge)
    return statements, deleted


async def test_download_link_purge_plan(
    plan_database: tuple[SQLiteDatabase, str],
) -> None:
    """D7 候选实验：两列索引必须让两个 OR 分支都 SEARCH 才值得保留。"""
    database, stats_mode = plan_database
    async with SQLiteUnitOfWork(database) as uow:
        await _seed_download_links(uow.connection)
        await _drop_query_indexes(uow.connection)
    await _prepare_plan_database(database, stats_mode)

    legacy = delete(download_link_tokens).where(
        or_(
            download_link_tokens.c.max_expires_at_ms <= D7_NOW_MS,
            download_link_tokens.c.last_used_ms + D7_IDLE_MS <= D7_NOW_MS,
        )
    )
    legacy_statements, legacy_deleted = await _capture_purge(database, legacy)
    candidate_statements, candidate_deleted = await _capture_repository_purge(database)
    assert legacy_deleted == candidate_deleted == 300
    legacy_statement = _one(legacy_statements, "DELETE FROM download_link_tokens")
    candidate_statement = _one(candidate_statements, "DELETE FROM download_link_tokens")
    candidate_sql = " ".join(candidate_statement[0].split())
    assert "download_link_tokens.last_used_ms <= ?" in candidate_sql
    assert "download_link_tokens.last_used_ms + ?" not in candidate_sql
    assert candidate_statement[1] == (D7_NOW_MS, D7_NOW_MS - D7_IDLE_MS)
    await _explain_with_evidence(
        database,
        lane="D7.legacy.without_candidate_indexes",
        stats_mode=stats_mode,
        table=download_link_tokens,
        statement=legacy_statement,
    )
    await _explain_with_evidence(
        database,
        lane="D7.rewritten.without_candidate_indexes",
        stats_mode=stats_mode,
        table=download_link_tokens,
        statement=candidate_statement,
    )

    await _restore_query_indexes(database, stats_mode)
    candidate_plan = await _explain_with_evidence(
        database,
        lane="D7.rewritten.with_candidate_indexes",
        stats_mode=stats_mode,
        table=download_link_tokens,
        statement=candidate_statement,
    )
    print(f"D7_CANDIDATE_PLAN stats={stats_mode} plan={candidate_plan!r}")
    assert "MULTI-INDEX OR" in candidate_plan
    for index_name in (D7_MAX_INDEX, D7_IDLE_INDEX):
        assert any(
            line.startswith("SEARCH download_link_tokens USING INDEX")
            and index_name in line
            for line in candidate_plan
        ), (index_name, candidate_plan)
    assert full_scans(candidate_plan) == []

    async with SQLiteUnitOfWork(database) as uow:
        deleted = await DownloadLinkRepository(uow.connection).purge_expired(
            now_ms=D7_NOW_MS, idle_ms=D7_IDLE_MS
        )
        remaining_categories = (
            await uow.connection.exec_driver_sql(
                "SELECT file_id, COUNT(*) FROM download_link_tokens GROUP BY file_id"
            )
        ).all()
    assert deleted == 300
    assert [(int(row[0]), int(row[1])) for row in remaining_categories] == [(4, 5700)]
