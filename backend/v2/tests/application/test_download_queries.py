from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import TracebackType

import pytest

from aria2deck.application.downloads.models import (
    DownloadObservation,
    DownloadRecord,
    TaskPage,
    TaskStats,
)
from aria2deck.application.downloads.projection import TaskProjector
from aria2deck.application.downloads.queries import DownloadQueryService
from aria2deck.bootstrap import create_app
from aria2deck.domain.downloads import (
    SELECTION_PAUSED,
    SYSTEM_PAUSE_CODES,
    AttemptStatus,
    FollowState,
    SubscriptionStatus,
    TaskCursor,
    effective_task_status,
)
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.quota import (
    PhysicalDownload,
    PhysicalPack,
    Quota,
    available_user_bytes,
)
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.observations import InMemoryDownloadObservations
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository


class FakeUoW:
    @property
    def connection(self) -> object:
        return object()

    async def __aenter__(self) -> FakeUoW:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


class ReadRepository:
    def __init__(self, records: list[DownloadRecord]) -> None:
        self.records = records
        self.sort_calls: list[tuple[str, str]] = []
        self.page_calls: list[tuple[tuple[str, ...] | None, int, int]] = []
        self.list_calls = 0

    async def list_tasks(
        self, *, user_id: int, sort: str = "updated_at", order: str = "desc"
    ) -> list[DownloadRecord]:
        assert user_id == 7
        self.list_calls += 1
        self.sort_calls.append((sort, order))
        names = {
            "created_at": lambda record: record.created_at_ms,
            "updated_at": lambda record: record.updated_at_ms,
            "name": lambda record: record.name,
            "size": lambda record: record.total_bytes or 0,
        }
        return sorted(
            self.records,
            key=lambda record: (names[sort](record), record.id),
            reverse=order == "desc",
        )

    async def page_tasks(
        self,
        *,
        user_id: int,
        statuses: tuple[SubscriptionStatus, ...] | None,
        sort: str,
        order: str,
        page: int,
        page_size: int,
        cursor: TaskCursor | None = None,
        search: str = "",
    ) -> tuple[list[DownloadRecord], int, bool]:
        """假件内复刻仓储契约：按复合有效态过滤 + 排序 + 分页，语义同 SQL 版。"""
        assert user_id == 7
        self.sort_calls.append((sort, order))
        names = {
            "created_at": lambda r: r.created_at_ms,
            "updated_at": lambda r: r.updated_at_ms,
            "name": lambda r: r.name,
            "size": lambda r: r.total_bytes or 0,
        }
        rows = sorted(
            self.records,
            key=lambda r: (names[sort](r), r.id),
            reverse=order == "desc",
        )
        if statuses is not None:
            wanted = set(statuses)
            rows = [
                r
                for r in rows
                if effective_task_status(r.subscription_status, r.attempt_status) in wanted
            ]
        if search:
            rows = [
                r
                for r in rows
                if search in r.name.casefold()
                or (r.display_uri is not None and search in r.display_uri.casefold())
            ]
        total = len(rows)
        if cursor is not None:
            rows = [
                r for r in rows
                if (r.created_at_ms, r.id) < (cursor.created_at_ms, cursor.id)
            ]
        start = 0 if cursor is not None else (page - 1) * page_size
        self.page_calls.append(
            (
                tuple(s.value for s in statuses) if statuses is not None else None,
                sort,
                order,
                page,
                page_size,
            )
        )
        return rows[start : start + page_size], total, start + page_size < len(rows)

    async def get_task(self, *, user_id: int, task_id: int) -> DownloadRecord:
        assert user_id == 7
        for record in self.records:
            if record.id == task_id:
                return record
        raise DomainError(ErrorCode.NOT_FOUND, "任务不存在")

    async def count_tasks_by_status(self, *, user_id: int) -> dict[SubscriptionStatus, int]:
        """假件内复刻仓储契约：按投影口径的状态分组计数。"""
        assert user_id == 7
        counts: dict[SubscriptionStatus, int] = {}
        for item in self.records:
            status = effective_task_status(item.subscription_status, item.attempt_status)
            if item.error_code in SYSTEM_PAUSE_CODES and status is SubscriptionStatus.PAUSED:
                status = SubscriptionStatus.QUEUED
            counts[status] = counts.get(status, 0) + 1
        return counts

    async def list_active_tasks(self, *, user_id: int) -> list[DownloadRecord]:
        assert user_id == 7
        return [
            item
            for item in self.records
            if effective_task_status(item.subscription_status, item.attempt_status)
            is SubscriptionStatus.ACTIVE
        ]

    async def list_active_physical(self) -> list[PhysicalDownload]:
        return []


class EmptyPackRepository:
    async def list_active_physical(self) -> list[PhysicalPack]:
        return []


class MachineSpace:
    def machine_free_bytes(self) -> int:
        return 500


class QuotaRepository:
    async def get_quota(self, user_id: int) -> Quota:
        assert user_id == 7
        return Quota(quota_bytes=1000, used_bytes=200, reserved_bytes=300)


def record(
    task_id: int,
    name: str,
    status: SubscriptionStatus,
    *,
    display_uri: str | None = None,
) -> DownloadRecord:
    return DownloadRecord(
        id=task_id,
        attempt_id=task_id,
        gid=f"gid-{task_id}",
        subscription_status=status,
        attempt_status=AttemptStatus.ACTIVE,
        name=name,
        display_uri=display_uri,
        total_bytes=100,
        completed_bytes=25,
        reserved_bytes=50,
        error_code=None,
        created_at_ms=task_id,
        updated_at_ms=task_id,
        finished_at_ms=None,
    )


def service(
    records: list[DownloadRecord], *, repository: ReadRepository | None = None
) -> DownloadQueryService:
    observations = InMemoryDownloadObservations()
    observations.put(
        DownloadObservation(
            gid="gid-1",
            observed_at_ms=99_000,
            status="active",
            download_speed=100,
            upload_speed=10,
            peer_count=2,
            connection_count=1,
        )
    )
    return DownloadQueryService(
        uow_factory=FakeUoW,
        repository_factory=lambda _uow: repository or ReadRepository(records),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        pack_repository_factory=lambda _uow: EmptyPackRepository(),
        account_repository_factory=lambda _uow: QuotaRepository(),
        projector=TaskProjector(observations=observations, clock_ms=lambda: 100_000),
        machine_space=MachineSpace(),
        settings=lambda: SystemSettings(min_free_disk=0),
    )


async def test_query_service_owns_filter_search_and_page_boundaries() -> None:
    queries = service(
        [
            record(1, "Alpha", SubscriptionStatus.ACTIVE),
            record(
                2,
                "Beta",
                SubscriptionStatus.PAUSED,
                display_uri="https://example.com/ARCHIVE",
            ),
            record(3, "Gamma", SubscriptionStatus.CANCELLED),
        ]
    )

    first = await queries.list_tasks(
        user_id=7, status=None, search="", page=1, page_size=2
    )
    assert isinstance(first, TaskPage)
    # 默认排序 created_at desc：id 大者在前（生产语义，假件按真实契约排序）。
    assert [task.id for task in first.items] == [3, 2]
    assert first.total == 3
    second = await queries.list_tasks(
        user_id=7, status=None, search="", page=2, page_size=2
    )
    assert [task.id for task in second.items] == [1]
    paused = await queries.list_tasks(
        user_id=7, status=SubscriptionStatus.PAUSED, search="", page=1, page_size=20
    )
    assert [task.id for task in paused.items] == [2]
    by_name = await queries.list_tasks(
        user_id=7, status=None, search=" alpha ", page=1, page_size=20
    )
    assert [task.id for task in by_name.items] == [1]
    by_uri = await queries.list_tasks(
        user_id=7, status=None, search="archive", page=1, page_size=20
    )
    assert [task.id for task in by_uri.items] == [2]
    # 搜索 + 状态组合：两路筛选都应用（评审指出的未覆盖行）。
    searched_and_filtered = await queries.list_tasks(
        user_id=7,
        status=(SubscriptionStatus.PAUSED, SubscriptionStatus.CANCELLED),
        search="alpha",
        page=1,
        page_size=20,
    )
    assert searched_and_filtered.items == []
    searched_and_filtered_uri = await queries.list_tasks(
        user_id=7, status=SubscriptionStatus.PAUSED, search="archive", page=1, page_size=20
    )
    assert [task.id for task in searched_and_filtered_uri.items] == [2]
    missing = await queries.list_tasks(
        user_id=7, status=None, search="missing", page=1, page_size=20
    )
    assert missing.items == []


async def test_search_pages_in_repository_without_loading_all_records() -> None:
    records = [
        record(index, f"Task {index:03d}", SubscriptionStatus.COMPLETED)
        for index in range(1, 401)
    ]
    repository = ReadRepository(records)
    queries = service(records, repository=repository)

    first = await queries.list_tasks(
        user_id=7, status=None, search="task", page=1, page_size=20
    )
    second = await queries.list_tasks(
        user_id=7, status=None, search="task", page=2, page_size=20
    )

    assert [task.id for task in first.items] == list(range(400, 380, -1))
    assert [task.id for task in second.items] == list(range(380, 360, -1))
    assert first.total == second.total == 400
    assert repository.list_calls == 0


async def test_query_service_cursor_search_and_rejects_invalid_combinations() -> None:
    records = [
        record(4, "Alpha 4", SubscriptionStatus.ACTIVE),
        record(3, "Alpha 3", SubscriptionStatus.ACTIVE),
        record(2, "Alpha 2", SubscriptionStatus.ACTIVE),
        record(1, "Alpha 1", SubscriptionStatus.ACTIVE),
    ]
    queries = service(records)

    first = await queries.list_tasks(
        user_id=7, status=None, search="alpha", page=1, page_size=2
    )
    assert [task.id for task in first.items] == [4, 3]
    assert first.total == 4
    assert first.next_cursor == "3:3"

    records.insert(0, record(5, "Alpha 5", SubscriptionStatus.ACTIVE))
    second = await queries.list_tasks(
        user_id=7,
        status=None,
        search="alpha",
        page=2,
        page_size=2,
        cursor=first.next_cursor,
    )
    assert [task.id for task in second.items] == [2, 1]
    assert second.total == 5
    assert second.next_cursor is None

    with pytest.raises(DomainError) as caught:
        await queries.list_tasks(
            user_id=7, status=None, search="", page=1, page_size=2, cursor="invalid"
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError):
        await queries.list_tasks(
            user_id=7,
            status=None,
            search="",
            page=1,
            page_size=2,
            sort="name",
            cursor="4:4",
        )


async def test_query_service_non_default_sort_does_not_return_cursor() -> None:
    queries = service(
        [
            record(1, "Alpha", SubscriptionStatus.ACTIVE),
            record(2, "Beta", SubscriptionStatus.ACTIVE),
            record(3, "Gamma", SubscriptionStatus.ACTIVE),
        ]
    )

    page = await queries.list_tasks(
        user_id=7, status=None, search="", page=1, page_size=2, sort="name", order="asc"
    )

    assert [task.id for task in page.items] == [1, 2]
    assert page.total == 3
    assert page.next_cursor is None


async def test_query_service_passes_sort_order_and_defaults_to_repository() -> None:
    repository = ReadRepository([])
    queries = DownloadQueryService(
        uow_factory=FakeUoW,
        repository_factory=lambda _uow: repository,
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        pack_repository_factory=lambda _uow: EmptyPackRepository(),
        account_repository_factory=lambda _uow: QuotaRepository(),
        projector=TaskProjector(
            observations=InMemoryDownloadObservations(), clock_ms=lambda: 100_000
        ),
        machine_space=MachineSpace(),
        settings=lambda: SystemSettings(min_free_disk=0),
    )

    await queries.list_tasks(
        user_id=7, status=None, search="", page=1, page_size=20, sort="name", order="asc"
    )
    await queries.list_tasks(user_id=7, status=None, search="", page=1, page_size=20)

    assert repository.sort_calls == [("name", "asc"), ("created_at", "desc")]
    # 下推委托契约：状态展开、sort/order 透传、页参数原样转发（评审要求的真断言）。
    assert repository.page_calls == [
        (None, "name", "asc", 1, 20),
        (None, "created_at", "desc", 1, 20),
    ]


async def test_query_service_expands_status_collection_for_page_tasks() -> None:
    repository = ReadRepository(
        [
            record(1, "Alpha", SubscriptionStatus.ACTIVE),
            record(3, "Gamma", SubscriptionStatus.CANCELLED),
        ]
    )
    queries = DownloadQueryService(
        uow_factory=FakeUoW,
        repository_factory=lambda _uow: repository,
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        pack_repository_factory=lambda _uow: EmptyPackRepository(),
        account_repository_factory=lambda _uow: QuotaRepository(),
        projector=TaskProjector(
            observations=InMemoryDownloadObservations(), clock_ms=lambda: 100_000
        ),
        machine_space=MachineSpace(),
        settings=lambda: SystemSettings(min_free_disk=0),
    )

    page = await queries.list_tasks(
        user_id=7,
        status=(SubscriptionStatus.ACTIVE, SubscriptionStatus.CANCELLED),
        search="",
        page=1,
        page_size=20,
    )

    assert repository.page_calls[0][0] == ("active", "cancelled")
    # 默认 created_at desc：id 大者在前。
    assert [task.id for task in page.items] == [3, 1]


async def test_query_service_detail_and_stats_use_the_same_projection() -> None:
    queries = service(
        [
            record(1, "Alpha", SubscriptionStatus.ACTIVE),
            record(2, "Beta", SubscriptionStatus.PAUSED),
            record(3, "Gamma", SubscriptionStatus.CANCELLED),
        ]
    )

    detail = await queries.get_task(user_id=7, task_id=1)
    stats = await queries.stats(user_id=7)

    assert detail.download_speed == 100
    assert stats.counts[SubscriptionStatus.ACTIVE] == 1
    assert stats.counts[SubscriptionStatus.PAUSED] == 1
    assert stats.counts[SubscriptionStatus.CANCELLED] == 1
    assert stats.counts[SubscriptionStatus.COMPLETED] == 0
    assert stats.total == 3
    assert stats.download_speed == 100
    assert stats.upload_speed == 10
    assert isinstance(stats, TaskStats)
    assert available_user_bytes(stats.quota) == 500
    with pytest.raises(DomainError) as caught:
        await queries.get_task(user_id=7, task_id=999)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_stats_subtract_download_and_pack_physical_commitments(
    tmp_path: Path,
) -> None:
    app = create_app(
        settings=Settings(
            database_path=tmp_path / "v2.db",
            download_directory=tmp_path / "downloads",
            static_directory=tmp_path / "static",
            debug=True,
        )
    )
    async with app.router.lifespan_context(app):
        await app.state.supervisor.stop()
        view = await app.state.account_service.create_user(
            None,
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=None,
        )
        async with app.state.download_commands.uow_factory() as uow:
            downloads = DownloadRepository(uow.connection)
            source_id = await downloads.create_source(
                kind="http",
                resource_key="http:budget",
                payload_json="{}",
                options_json="{}",
                selected_file_indexes_json=None,
                display_name="budget",
                display_uri=None,
                now_ms=1,
            )
            attempt_id = await downloads.create_attempt(
                source_id=source_id,
                resource_key="http:budget",
                gid="0123456789abcdef",
                status=AttemptStatus.ACTIVE,
                total_length=100,
                physical_reserved_bytes=100,
                now_ms=1,
            )
            await downloads.apply_observation(
                attempt_id,
                expected_gid="0123456789abcdef",
                status=AttemptStatus.ACTIVE,
                completed_length=20,
                total_length=100,
                now_ms=2,
            )
            unknown_source_id = await downloads.create_source(
                kind="http",
                resource_key="http:unknown-budget",
                payload_json="{}",
                options_json="{}",
                selected_file_indexes_json=None,
                display_name="unknown-budget",
                display_uri=None,
                now_ms=2,
            )
            unknown_attempt_id = await downloads.create_attempt(
                source_id=unknown_source_id,
                resource_key="http:unknown-budget",
                gid="fedcba0987654321",
                status=AttemptStatus.ACTIVE,
                total_length=None,
                physical_reserved_bytes=40,
                now_ms=2,
            )
            await downloads.apply_observation(
                unknown_attempt_id,
                expected_gid="fedcba0987654321",
                status=AttemptStatus.ACTIVE,
                completed_length=10,
                total_length=None,
                now_ms=3,
            )
            await PackRepository(uow.connection).create_job(
                owner_id=view.user.id,
                output_name="budget.zip",
                pack_format="zip",
                source_size=50,
                reserved_bytes=50,
                physical_reserved_bytes=50,
                delete_source=False,
                now_ms=2,
            )
        app.state.download_queries.machine_space = MachineSpace()
        app.state.download_queries.settings = lambda: SystemSettings(min_free_disk=0)

        stats = await app.state.download_queries.stats(user_id=view.user.id)

    assert stats.disk.available_bytes == 340


@pytest.mark.parametrize("view", ["source", "bt", "bt_pending", "plain"])
async def test_follow_link_source_bt_and_plain(
    tmp_path: Path, view: str
) -> None:
    from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
    from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
    from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
    from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

    database = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(database)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            user_id = await AccountRepository(uow.connection).create_user(
                username="admin", password_hash="ab" * 32, is_admin=True,
                is_initial_password=False, quota_bytes=1000, now_ms=1,
            )
            repository = DownloadRepository(uow.connection)
            task_ids = {}
            attempt_ids = {}
            # bt_pending 的 follow 不与 source 共用 source attempt：source_follow_id 子查询是
            # LIMIT 1 无 ORDER BY，共用会让 source 视图依赖未定义的行序。
            for name, kind in (
                ("source", "http"),
                ("bt", "torrent"),
                ("pending_origin", "http"),
                ("bt_pending", "torrent"),
                ("plain", "http"),
            ):
                source_id = await repository.create_source(
                    kind=kind, resource_key=name + ":key", payload_json="{}",
                    options_json="{}", selected_file_indexes_json=None,
                    display_name=name, display_uri=None, now_ms=1,
                )
                attempt_ids[name] = await repository.create_attempt(
                    source_id=source_id, resource_key=name + ":key",
                    gid="gid-" + name, now_ms=1,
                )
                task_ids[name] = await repository.create_subscription(
                    attempt_id=attempt_ids[name], user_id=user_id, reserved_bytes=0,
                    display_name=name, display_uri=None, now_ms=1,
                )
            await repository.create_follow(
                source_attempt_id=attempt_ids["source"], user_id=user_id,
                state=FollowState.FOLLOWED, info_hash="ab" * 20,
                source_uri="https://example.com/source", file_count=1,
                bt_task_id=task_ids["bt"], source_content_id=None,
                requires_selection=False, source_delivered=False,
                error_code=None, now_ms=1,
            )
            await repository.create_follow(
                source_attempt_id=attempt_ids["pending_origin"], user_id=user_id,
                state=FollowState.PENDING_SELECTION, info_hash="cd" * 20,
                source_uri="https://example.com/pending", file_count=2,
                bt_task_id=task_ids["bt_pending"], source_content_id=None,
                requires_selection=True, source_delivered=False,
                error_code=None, now_ms=1,
            )
            record = await repository.get_task(user_id=user_id, task_id=task_ids[view])
        if view == "source":
            assert record.follow.state is FollowState.FOLLOWED
            assert record.follow.bt_task_id == task_ids["bt"]
        elif view == "bt":
            assert record.follow.state is FollowState.FOLLOWED
            assert record.follow.source_task_id == task_ids["source"]
        elif view == "bt_pending":
            assert record.follow.state is FollowState.PENDING_SELECTION
            assert record.follow.source_task_id == task_ids["pending_origin"]
        else:
            assert record.follow is None
    finally:
        await database.close()


def test_selection_paused_projection_hides_code_without_changing_status() -> None:
    projector = TaskProjector(
        observations=InMemoryDownloadObservations(), clock_ms=lambda: 100
    )
    item = replace(
        record(1, "pending", SubscriptionStatus.PAUSED),
        attempt_status=AttemptStatus.PAUSED,
        error_code=SELECTION_PAUSED,
    )

    projection = projector.project(item)

    assert projection.status is SubscriptionStatus.PAUSED
    assert projection.error_code is None
