"""任务统计的 SQL 聚合必须与旧的全量投影逐字段等价。

基准实现在测试里内联复刻旧路径（无 LIMIT 的 list_tasks + 逐条 project + 数数），
被测对象是 DownloadQueryService.stats。两边跑同一份真实 SQLite 数据。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from itertools import count
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from aria2deck.application.downloads.models import (
    DownloadObservation,
    DownloadRecord,
    TaskProjection,
    TaskStats,
)
from aria2deck.application.downloads.projection import TaskProjector
from aria2deck.application.downloads.queries import DownloadQueryService
from aria2deck.domain.downloads import (
    ADMISSION_PAUSED,
    EXTERNAL_PAUSED,
    METADATA_ADMISSION_PAUSED,
    AttemptStatus,
    SubscriptionStatus,
    effective_task_status,
)
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.observations import InMemoryDownloadObservations
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.schema import (
    download_attempts,
    download_sources,
    task_subscriptions,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.infrastructure.sqlite.query_plan import capture, explain, full_scans

NOW_MS = 1_000_000
HASH = "ab" * 32
UowFactory = Callable[[], AbstractAsyncContextManager[SQLiteUnitOfWork]]
_GID_SEQUENCE = count(1)


class MachineSpace:
    def machine_free_bytes(self) -> int:
        return 10**12


class CountingProjector(TaskProjector):
    """记录投影次数：统计只应投影活跃任务。"""

    def __init__(self, *, observations: InMemoryDownloadObservations) -> None:
        super().__init__(observations=observations, clock_ms=lambda: NOW_MS)
        self.calls: list[int] = []

    def project(self, record: DownloadRecord) -> TaskProjection:
        self.calls.append(record.id)
        return super().project(record)


def build_service(
    database: SQLiteDatabase,
    observations: InMemoryDownloadObservations,
    projector: TaskProjector | None = None,
) -> DownloadQueryService:
    return DownloadQueryService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        pack_repository_factory=lambda uow: PackRepository(uow.connection),
        account_repository_factory=lambda uow: AccountRepository(uow.connection),
        projector=projector
        if projector is not None
        else TaskProjector(observations=observations, clock_ms=lambda: NOW_MS),
        machine_space=MachineSpace(),
        settings=lambda: SystemSettings(min_free_disk=0),
    )


async def legacy_stats(
    service: DownloadQueryService, uow_factory: UowFactory, *, user_id: int
) -> TaskStats:
    """旧实现（全历史读取 + 逐行投影），等价判据的来源。"""
    async with uow_factory() as uow:
        records = await service.repository_factory(uow).list_tasks(user_id=user_id)
        quota = await service.account_repository_factory(uow).get_quota(user_id)
    tasks = [service.projector.project(record) for record in records]
    counts = {status: 0 for status in SubscriptionStatus}
    for task in tasks:
        counts[task.status] += 1
    return TaskStats(
        counts=counts,
        total=len(tasks),
        download_speed=sum(task.download_speed for task in tasks),
        upload_speed=sum(task.upload_speed for task in tasks),
        quota=quota,
        disk=await service.user_visible_space(user_id=user_id),
    )


@dataclass(frozen=True, slots=True)
class Seeded:
    main_user: int
    other_user: int
    empty_user: int


async def _create_user(database: SQLiteDatabase, username: str, *, admin: bool) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash=HASH,
            is_admin=admin,
            quota_bytes=None,
            now_ms=1,
        )


async def _content(database: SQLiteDatabase, key: str) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await ContentRepository(uow.connection).create_object(
            kind="file",
            digest=f"{abs(hash(key)):064d}"[-64:],
            size=1000,
            storage_path=f"objects/{key}",
            now_ms=NOW_MS,
        )


async def _task(
    database: SQLiteDatabase,
    *,
    user_id: int,
    name: str,
    subscription_status: SubscriptionStatus,
    attempt_status: AttemptStatus,
    subscription_error_code: str | None = None,
    attempt_error_code: str | None = None,
    completed_content_id: int | None = None,
    attempt_id: int | None = None,
) -> int:
    """建一条任务，返回 attempt_id；给 attempt_id 时复用已有尝试（共享任务）。"""
    async with SQLiteUnitOfWork(database) as uow:
        repository = DownloadRepository(uow.connection)
        current_attempt = attempt_id
        if current_attempt is None:
            resource_key = f"http:{name}"
            source_id = await repository.create_source(
                kind="http",
                resource_key=resource_key,
                payload_json="{}",
                options_json="{}",
                selected_file_indexes_json=None,
                display_name=name,
                display_uri=None,
                now_ms=NOW_MS,
            )
            current_attempt = await repository.create_attempt(
                source_id=source_id,
                resource_key=resource_key,
                gid=f"{next(_GID_SEQUENCE):016x}",
                status=attempt_status,
                total_length=1000,
                physical_reserved_bytes=0,
                now_ms=NOW_MS,
            )
            await uow.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == current_attempt)
                .values(
                    error_code=attempt_error_code,
                    completed_content_id=completed_content_id,
                )
            )
        subscription_id = await repository.create_subscription(
            attempt_id=current_attempt,
            user_id=user_id,
            reserved_bytes=10,
            display_name=name,
            display_uri=None,
            now_ms=NOW_MS,
            status=subscription_status,
        )
        await uow.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.id == subscription_id)
            .values(error_code=subscription_error_code)
        )
        return current_attempt


async def _seed(database: SQLiteDatabase) -> Seeded:
    main_user = await _create_user(database, "main", admin=True)
    other_user = await _create_user(database, "other", admin=False)
    empty_user = await _create_user(database, "empty", admin=False)
    ingest_content = await _content(database, "ingest")

    shared_attempt = await _task(
        database,
        user_id=main_user,
        name="shared-active",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.ACTIVE,
    )
    await _task(
        database,
        user_id=other_user,
        name="shared-active",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.ACTIVE,
        attempt_id=shared_attempt,
    )
    await _task(
        database,
        user_id=main_user,
        name="active-fresh",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.ACTIVE,
    )
    await _task(
        database,
        user_id=main_user,
        name="active-stale",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.ACTIVE,
    )
    await _task(
        database,
        user_id=main_user,
        name="active-future",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.ACTIVE,
    )
    await _task(
        database,
        user_id=main_user,
        name="queued",
        subscription_status=SubscriptionStatus.QUEUED,
        attempt_status=AttemptStatus.QUEUED,
    )
    await _task(
        database,
        user_id=main_user,
        name="waiting-with-observation",
        subscription_status=SubscriptionStatus.WAITING,
        attempt_status=AttemptStatus.ACTIVE,
    )
    await _task(
        database,
        user_id=main_user,
        name="paused-admission",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        subscription_error_code=ADMISSION_PAUSED,
    )
    await _task(
        database,
        user_id=main_user,
        name="paused-metadata",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        attempt_error_code=METADATA_ADMISSION_PAUSED,
    )
    await _task(
        database,
        user_id=main_user,
        name="paused-external",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        subscription_error_code=EXTERNAL_PAUSED,
        attempt_error_code=ADMISSION_PAUSED,
    )
    await _task(
        database,
        user_id=main_user,
        name="failed-with-system-pause",
        subscription_status=SubscriptionStatus.FAILED,
        attempt_status=AttemptStatus.FAILED,
        subscription_error_code=ADMISSION_PAUSED,
    )
    await _task(
        database,
        user_id=main_user,
        name="completed",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    await _task(
        database,
        user_id=main_user,
        name="expired",
        subscription_status=SubscriptionStatus.EXPIRED,
        attempt_status=AttemptStatus.FAILED,
    )
    await _task(
        database,
        user_id=main_user,
        name="attempt-completed-mapping",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.COMPLETED,
    )
    await _task(
        database,
        user_id=main_user,
        name="attempt-failed-mapping",
        subscription_status=SubscriptionStatus.WAITING,
        attempt_status=AttemptStatus.FAILED,
    )
    await _task(
        database,
        user_id=main_user,
        name="attempt-cancelled-mapping",
        subscription_status=SubscriptionStatus.QUEUED,
        attempt_status=AttemptStatus.CANCELLED,
    )
    await _task(
        database,
        user_id=main_user,
        name="ingestion-pending",
        subscription_status=SubscriptionStatus.QUEUED,
        attempt_status=AttemptStatus.ACTIVE,
        completed_content_id=ingest_content,
    )
    await _task(
        database,
        user_id=other_user,
        name="other-completed",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    return Seeded(main_user=main_user, other_user=other_user, empty_user=empty_user)


def _observations(records: list[DownloadRecord]) -> InMemoryDownloadObservations:
    """覆盖新鲜、过期、未来与「非活跃状态也收到观测」四种情形。"""
    observations = InMemoryDownloadObservations()
    for record in records:
        if record.name == "active-fresh":
            observations.put(_observation(record.gid, NOW_MS - 1_000, 100, 10))
        # 共享尝试的观测按 GID 唯一：两个订阅看到同一份速度。
        elif record.name == "shared-active":
            observations.put(_observation(record.gid, NOW_MS - 1_000, 40, 4))
        elif record.name == "active-stale":
            observations.put(_observation(record.gid, NOW_MS - 20_000, 500, 50))
        elif record.name == "active-future":
            observations.put(_observation(record.gid, NOW_MS + 5_000, 700, 70))
        elif record.name == "waiting-with-observation":
            observations.put(_observation(record.gid, NOW_MS - 1_000, 900, 90))
    return observations


def _observation(
    gid: str, observed_at_ms: int, download_speed: int, upload_speed: int
) -> DownloadObservation:
    return DownloadObservation(
        gid=gid,
        observed_at_ms=observed_at_ms,
        status="active",
        download_speed=download_speed,
        upload_speed=upload_speed,
        peer_count=1,
        connection_count=1,
    )


async def _records(database: SQLiteDatabase, *user_ids: int) -> list[DownloadRecord]:
    async with SQLiteUnitOfWork(database) as uow:
        repository = DownloadRepository(uow.connection)
        collected: list[DownloadRecord] = []
        for user_id in user_ids:
            collected.extend(await repository.list_tasks(user_id=user_id))
    return collected


async def _seeded_database(tmp_path: Path, name: str) -> tuple[SQLiteDatabase, Seeded]:
    database = SQLiteDatabase(tmp_path / name)
    await initialize_database(database)
    return database, await _seed(database)


async def test_stats_matches_legacy_projection_for_every_user(tmp_path: Path) -> None:
    database, seeded = await _seeded_database(tmp_path, "stats.db")
    try:
        observations = _observations(
            await _records(database, seeded.main_user, seeded.other_user)
        )
        service = build_service(database, observations)
        def factory() -> SQLiteUnitOfWork:
            return SQLiteUnitOfWork(database)

        for user_id in (seeded.main_user, seeded.other_user, seeded.empty_user):
            expected = await legacy_stats(service, factory, user_id=user_id)
            actual = await service.stats(user_id=user_id)
            assert actual == expected
            assert set(actual.counts) == set(SubscriptionStatus)
    finally:
        await database.close()


async def test_stats_separates_users_sharing_one_attempt(tmp_path: Path) -> None:
    database, seeded = await _seeded_database(tmp_path, "shared.db")
    try:
        observations = _observations(
            await _records(database, seeded.main_user, seeded.other_user)
        )
        service = build_service(database, observations)

        main = await service.stats(user_id=seeded.main_user)
        other = await service.stats(user_id=seeded.other_user)

        assert main.total == 16
        assert other.total == 2
        assert main.counts[SubscriptionStatus.ACTIVE] == 4
        assert other.counts[SubscriptionStatus.ACTIVE] == 1
        # 共享尝试的速度按订阅分别计入：谁被谁覆盖都不发生。
        assert main.download_speed == 140
        assert main.upload_speed == 14
        assert other.download_speed == 40
        assert other.upload_speed == 4
    finally:
        await database.close()


async def test_stats_counts_system_pause_as_queued_and_keeps_failures(
    tmp_path: Path,
) -> None:
    database, seeded = await _seeded_database(tmp_path, "pause.db")
    try:
        service = build_service(database, InMemoryDownloadObservations())

        stats = await service.stats(user_id=seeded.main_user)

        # 三处暂停：订阅码 admission_paused、尝试码 metadata_admission_paused
        # 都被投影记成排队中；external_paused 是用户可见暂停，尝试上的系统码不改变它。
        assert stats.counts[SubscriptionStatus.QUEUED] == 4
        assert stats.counts[SubscriptionStatus.PAUSED] == 1
        assert stats.counts[SubscriptionStatus.WAITING] == 1
        # 系统暂停码配已失败/已终止：投影不改状态。
        assert stats.counts[SubscriptionStatus.FAILED] == 2
        assert stats.counts[SubscriptionStatus.COMPLETED] == 2
        assert stats.counts[SubscriptionStatus.CANCELLED] == 1
        assert stats.counts[SubscriptionStatus.EXPIRED] == 1
        assert stats.counts[SubscriptionStatus.ACTIVE] == 4
        assert stats.total == 16
    finally:
        await database.close()


async def test_stats_projects_only_active_tasks_and_never_lists_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, seeded = await _seeded_database(tmp_path, "structure.db")
    try:
        records = await _records(database, seeded.main_user)
        observations = _observations(records)
        projector = CountingProjector(observations=observations)
        service = build_service(database, observations, projector)

        async def forbidden(*_args: object, **_kwargs: object) -> list[DownloadRecord]:
            raise AssertionError("统计不得读取全部历史任务")

        monkeypatch.setattr(DownloadRepository, "list_tasks", forbidden)

        statements = await capture(
            database, lambda: service.stats(user_id=seeded.main_user)
        )

        active_ids = {
            record.id
            for record in records
            if record.name
            in {"active-fresh", "active-stale", "active-future", "shared-active"}
        }
        assert len(projector.calls) == len(active_ids)
        assert set(projector.calls) == active_ids
        task_statements = [
            sql
            for sql, _parameters in statements
            if "FROM task_subscriptions JOIN download_attempts" in sql
        ]
        assert len(task_statements) == 2
        grouped = [sql for sql in task_statements if "GROUP BY" in sql]
        bounded = [sql for sql in task_statements if "GROUP BY" not in sql]
        assert len(grouped) == 1
        # 统计 CASE 是计数口径里复刻系统暂停调整的地方。
        assert "task_subscriptions.status IN" in grouped[0]
        # 另一条只取活跃任务：等值过滤订阅态 + 尝试非终态，没有无条件全量读取。
        assert len(bounded) == 1
        assert "task_subscriptions.status = ?" in bounded[0]
        assert "download_attempts.status NOT IN" in bounded[0]
    finally:
        await database.close()


async def _bulk_history(database: SQLiteDatabase, *, user_id: int, count: int) -> None:
    """灌 completed 历史任务：统计不应为它们做任何逐条工作。"""
    gids = [f"hist{index:012x}" for index in range(count)]
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            insert(download_sources),
            [
                {
                    "kind": "http",
                    "resource_key": f"http:history-{index}",
                    "payload_json": "{}",
                    "options_json": "{}",
                    "selected_file_indexes_json": None,
                    "display_name": f"history-{index}",
                    "display_uri": None,
                    "created_at_ms": NOW_MS,
                }
                for index in range(count)
            ],
        )
        sources = (
            await uow.connection.execute(
                select(download_sources.c.id, download_sources.c.resource_key)
                .where(download_sources.c.resource_key.like("http:history-%"))
                .order_by(download_sources.c.id)
            )
        ).all()
        await uow.connection.execute(
            insert(download_attempts),
            [
                {
                    "source_id": int(row.id),
                    "resource_key": str(row.resource_key),
                    "gid": gids[index],
                    "status": AttemptStatus.COMPLETED.value,
                    "submission_state": "submitted",
                    "total_length": 1000,
                    "completed_length": 1000,
                    "physical_reserved_bytes": 0,
                    "created_at_ms": NOW_MS,
                    "updated_at_ms": NOW_MS,
                    "finished_at_ms": NOW_MS,
                    "result_consumed_at_ms": NOW_MS,
                }
                for index, row in enumerate(sources)
            ],
        )
        attempts = (
            await uow.connection.execute(
                select(download_attempts.c.id)
                .where(download_attempts.c.gid.in_(gids))
                .order_by(download_attempts.c.id)
            )
        ).all()
        await uow.connection.execute(
            insert(task_subscriptions),
            [
                {
                    "attempt_id": int(row.id),
                    "user_id": user_id,
                    "status": SubscriptionStatus.COMPLETED.value,
                    "reserved_bytes": 0,
                    "display_name": f"history-{index}",
                    "display_uri": None,
                    "created_at_ms": NOW_MS,
                    "updated_at_ms": NOW_MS,
                    "finished_at_ms": NOW_MS,
                }
                for index, row in enumerate(attempts)
            ],
        )


async def test_stats_cost_does_not_grow_with_history_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, seeded = await _seeded_database(tmp_path, "scale.db")
    try:
        records = await _records(database, seeded.main_user)
        observations = _observations(records)
        projector = CountingProjector(observations=observations)
        service = build_service(database, observations, projector)

        async def forbidden(*_args: object, **_kwargs: object) -> list[DownloadRecord]:
            raise AssertionError("统计不得读取全部历史任务")

        monkeypatch.setattr(DownloadRepository, "list_tasks", forbidden)

        statement_counts: list[int] = []
        projection_counts: list[int] = []
        totals: list[int] = []
        for extra in (0, 300):
            if extra:
                await _bulk_history(database, user_id=seeded.main_user, count=extra)
            projector.calls.clear()
            statements = await capture(
                database, lambda: service.stats(user_id=seeded.main_user)
            )
            statement_counts.append(len(statements))
            projection_counts.append(len(projector.calls))
            totals.append((await service.stats(user_id=seeded.main_user)).total)

        assert totals == [16, 316]
        assert projection_counts == [4, 4]
        assert statement_counts[0] == statement_counts[1]
    finally:
        await database.close()


@pytest.mark.parametrize(
    "subscription,attempt",
    [
        (subscription, attempt)
        for subscription in SubscriptionStatus
        for attempt in AttemptStatus
    ],
)
async def test_active_task_filter_matches_effective_status(
    tmp_path: Path,
    subscription: SubscriptionStatus,
    attempt: AttemptStatus,
) -> None:
    """活跃筛选是 `_EFFECTIVE_TASK_STATUS == active` 的等价改写（含 56 种状态组合）。"""
    database = SQLiteDatabase(tmp_path / "active.db")
    await initialize_database(database)
    try:
        user_id = await _create_user(database, "only", admin=True)
        await _task(
            database,
            user_id=user_id,
            name="case",
            subscription_status=subscription,
            attempt_status=attempt,
        )
        async with SQLiteUnitOfWork(database) as uow:
            repository = DownloadRepository(uow.connection)
            active = await repository.list_active_tasks(user_id=user_id)

        expected = effective_task_status(subscription, attempt) is SubscriptionStatus.ACTIVE
        assert bool(active) is expected
    finally:
        await database.close()


async def _seed_completed_history(
    database: SQLiteDatabase, *, user_id: int, count: int
) -> None:
    """灌 count 条 completed 历史任务，按批写入避开 SQLite 的变量数上限。

    每批只挑自己那批的 resource_key / gid 回查 id，因此重复调用不会串批。
    """
    chunk = 400
    for start in range(0, count, chunk):
        stop = min(start + chunk, count)
        keys = [f"http:seed-{index}" for index in range(start, stop)]
        gids = [f"seed{index:012x}" for index in range(start, stop)]
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                insert(download_sources),
                [
                    {
                        "kind": "http",
                        "resource_key": key,
                        "payload_json": "{}",
                        "options_json": "{}",
                        "selected_file_indexes_json": None,
                        "display_name": key,
                        "display_uri": None,
                        "created_at_ms": NOW_MS,
                    }
                    for key in keys
                ],
            )
            source_ids = {
                str(row.resource_key): int(row.id)
                for row in (
                    await uow.connection.execute(
                        select(download_sources.c.id, download_sources.c.resource_key)
                        .where(download_sources.c.resource_key.in_(keys))
                    )
                ).all()
            }
            await uow.connection.execute(
                insert(download_attempts),
                [
                    {
                        "source_id": source_ids[key],
                        "resource_key": key,
                        "gid": gid,
                        "status": AttemptStatus.COMPLETED.value,
                        "submission_state": "submitted",
                        "total_length": 1000,
                        "completed_length": 1000,
                        "physical_reserved_bytes": 0,
                        "created_at_ms": NOW_MS,
                        "updated_at_ms": NOW_MS,
                        "finished_at_ms": NOW_MS,
                        "result_consumed_at_ms": NOW_MS,
                    }
                    for key, gid in zip(keys, gids, strict=True)
                ],
            )
            attempt_ids = {
                str(row.gid): int(row.id)
                for row in (
                    await uow.connection.execute(
                        select(download_attempts.c.id, download_attempts.c.gid)
                        .where(download_attempts.c.gid.in_(gids))
                    )
                ).all()
            }
            await uow.connection.execute(
                insert(task_subscriptions),
                [
                    {
                        "attempt_id": attempt_ids[gid],
                        "user_id": user_id,
                        "status": SubscriptionStatus.COMPLETED.value,
                        "reserved_bytes": 0,
                        "display_name": gid,
                        "display_uri": None,
                        "created_at_ms": NOW_MS,
                        "updated_at_ms": NOW_MS,
                        "finished_at_ms": NOW_MS,
                    }
                    for gid in gids
                ],
            )


async def _seed_live_tasks(
    database: SQLiteDatabase, *, user_id: int, count: int
) -> None:
    for index in range(count):
        await _task(
            database,
            user_id=user_id,
            name=f"live-{index}",
            subscription_status=SubscriptionStatus.ACTIVE,
            attempt_status=AttemptStatus.ACTIVE,
        )


@pytest.mark.parametrize(
    "terminal_rows,non_terminal_rows",
    [
        (0, 0),
        (0, 16),
        (16, 0),
        (1_000, 4),
        (4, 1_000),
        (40_000, 8),
    ],
)
async def test_stats_counts_split_terminal_and_non_terminal_equally(
    tmp_path: Path, terminal_rows: int, non_terminal_rows: int
) -> None:
    """终态走覆盖索引计数、非终态走 JOIN 计数，两段相加必须等于旧全量投影。

    终态占绝大多数的分布是生产常态（几千条历史 + 几条在跑），也是拆分收益的来源；
    反过来终态为 0 时终态段返回空集合，合并逻辑不能因此丢掉非终态计数。
    """
    database = SQLiteDatabase(tmp_path / "split.db")
    await initialize_database(database)
    try:
        user_id = await _create_user(database, "split", admin=True)
        await _seed_completed_history(database, user_id=user_id, count=terminal_rows)
        await _seed_live_tasks(database, user_id=user_id, count=non_terminal_rows)
        service = build_service(database, InMemoryDownloadObservations())

        def factory() -> SQLiteUnitOfWork:
            return SQLiteUnitOfWork(database)

        expected = await legacy_stats(service, factory, user_id=user_id)
        actual = await service.stats(user_id=user_id)

        assert actual == expected
        assert actual.total == terminal_rows + non_terminal_rows
        assert actual.counts[SubscriptionStatus.COMPLETED] == terminal_rows
        assert actual.counts[SubscriptionStatus.ACTIVE] == non_terminal_rows
    finally:
        await database.close()


@pytest.mark.parametrize(
    "terminal_rows,non_terminal_rows",
    [(1_000, 4), (40_000, 8)],
)
async def test_counts_split_terminal_rows_skip_attempt_join(
    tmp_path: Path, terminal_rows: int, non_terminal_rows: int
) -> None:
    """终态计数不能 JOIN download_attempts，两段都必须用上 (user_id, status) 索引。

    结构断言用仓储真正下发的语句：终态段的文本里没有 `JOIN download_attempts`，
    非终态段用 `status IN (...)` 而不是 `NOT IN`（后者在 SQLite 里用不上索引第二列，
    会退回只按 user_id 前缀搜索再逐行过滤）。计划断言对同一批语句与参数做 EXPLAIN。
    """
    database = SQLiteDatabase(tmp_path / "plan.db")
    await initialize_database(database)
    try:
        user_id = await _create_user(database, "plan", admin=True)
        await _seed_completed_history(database, user_id=user_id, count=terminal_rows)
        await _seed_live_tasks(database, user_id=user_id, count=non_terminal_rows)

        async def count() -> dict[SubscriptionStatus, int]:
            async with SQLiteUnitOfWork(database) as uow:
                return await DownloadRepository(uow.connection).count_tasks_by_status(
                    user_id=user_id
                )

        counts = await count()
        statements = [
            (sql, parameters)
            for sql, parameters in await capture(database, count)
            if "FROM task_subscriptions" in sql
        ]

        terminal_sql = [sql for sql, _ in statements if "download_attempts" not in sql]
        live_sql = [sql for sql, _ in statements if "download_attempts" in sql]
        assert len(terminal_sql) == 1
        assert len(live_sql) == 1
        # 终态段只按订阅状态分组，SELECT 与 GROUP BY 都不引用尝试表。
        assert "GROUP BY task_subscriptions.status" in terminal_sql[0]
        # 非终态段仍复刻系统暂停调整，且用 IN 而非 NOT IN 才能走索引第二列。
        # 断言必须落在 WHERE 上：CASE 内部本来就有 status IN（终态优先），
        # 只匹配裸 IN 的话「漏掉补集过滤」这种缺陷也照样能通过。
        assert "NOT IN" not in live_sql[0]
        assert (
            "WHERE task_subscriptions.user_id = ? "
            "AND task_subscriptions.status IN (?, ?, ?, ?)" in live_sql[0]
        ), live_sql[0]
        assert "coalesce(" in live_sql[0]

        async with database.connection() as connection:
            terminal_plan = await explain(connection, statements[0])
            live_plan = await explain(connection, statements[1])

        assert (
            "SEARCH task_subscriptions USING COVERING INDEX "
            "ix_task_subscriptions_user_status (user_id=? AND status=?)" in terminal_plan
        ), terminal_plan
        assert full_scans(terminal_plan) == [], terminal_plan
        assert (
            "SEARCH task_subscriptions USING INDEX "
            "ix_task_subscriptions_user_status (user_id=? AND status=?)" in live_plan
        ), live_plan
        assert (
            "SEARCH download_attempts USING INTEGER PRIMARY KEY (rowid=?)" in live_plan
        ), live_plan
        assert full_scans(live_plan) == [], live_plan

        assert counts[SubscriptionStatus.COMPLETED] == terminal_rows
        assert counts[SubscriptionStatus.ACTIVE] == non_terminal_rows
        assert sum(counts.values()) == terminal_rows + non_terminal_rows
    finally:
        await database.close()
