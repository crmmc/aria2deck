from __future__ import annotations

from dataclasses import replace
from types import TracebackType

import pytest

from aria2deck.application.accounts.models import Principal
from aria2deck.application.downloads.history import HistoryService
from aria2deck.application.downloads.models import DownloadRecord, HistoryExpiration
from aria2deck.application.downloads.projection import TaskProjector
from aria2deck.domain.accounts import AccountStatus, CredentialKind, User
from aria2deck.domain.downloads import SubscriptionStatus, effective_task_status
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.observations import InMemoryDownloadObservations
from tests.application.test_download_queries import record


class UoW:
    @property
    def connection(self) -> object:
        return object()

    async def __aenter__(self) -> UoW:
        return self

    async def __aexit__(self, exception_type: type[BaseException] | None, exception: BaseException | None, traceback: TracebackType | None) -> None:
        return None


class Repository:
    def __init__(self, records: list[DownloadRecord]) -> None:
        self.records = records
        self.cutoffs: list[int] = []
        self.list_calls = 0

    async def list_tasks(
        self, *, user_id: int, sort: str = "updated_at", order: str = "desc"
    ) -> list[DownloadRecord]:
        assert user_id == 1
        self.list_calls += 1
        values = {
            "created_at": lambda record: record.created_at_ms,
            "updated_at": lambda record: record.updated_at_ms,
            "name": lambda record: record.name,
            "size": lambda record: record.total_bytes or 0,
        }
        return sorted(
            self.records,
            key=lambda record: (values[sort](record), record.id),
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
        search: str = "",
    ) -> tuple[list[DownloadRecord], int, bool]:
        """假件内复刻仓储契约：复合有效态过滤、服务端排序与分页。"""
        assert user_id == 1
        values = {
            "created_at": lambda record: record.created_at_ms,
            "updated_at": lambda record: record.updated_at_ms,
            "name": lambda record: record.name,
            "size": lambda record: record.total_bytes or 0,
        }
        rows = sorted(
            self.records,
            key=lambda record: (values[sort](record), record.id),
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
                record
                for record in rows
                if search in record.name.casefold()
                or (
                    record.display_uri is not None
                    and search in record.display_uri.casefold()
                )
            ]
        start = (page - 1) * page_size
        end = start + page_size
        return rows[start:end], len(rows), end < len(rows)

    async def user_file_ids_for_contents(
        self, *, user_id: int, content_ids: set[int]
    ) -> dict[int, int]:
        pytest.fail("本组测试的历史记录没有产物，不应查询个人文件")

    async def delete_history(self, *, user_id: int, task_id: int, now_ms: int) -> bool:
        for item in self.records:
            if item.id == task_id:
                if item.subscription_status not in {SubscriptionStatus.COMPLETED, SubscriptionStatus.FAILED, SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED}:
                    raise DomainError(ErrorCode.INVALID_STATE, "进行中")
                self.records.remove(item)
                return True
        raise DomainError(ErrorCode.NOT_FOUND, "不存在")

    async def expire_history(self, *, cutoff_ms: int, now_ms: int) -> HistoryExpiration:
        self.cutoffs.append(cutoff_ms)
        return HistoryExpiration(2, 1)


def make_service(records: list[DownloadRecord], *, retention: int = 30) -> tuple[HistoryService, Repository]:
    repository = Repository(records)
    return HistoryService(
        uow_factory=lambda: UoW(),
        repository_factory=lambda _uow: repository,
        projector=TaskProjector(observations=InMemoryDownloadObservations(), clock_ms=lambda: 1000),
        clock_ms=lambda: 10**12,
        retention_days=lambda: retention,
    ), repository


def principal() -> Principal:
    return Principal(
        User(1, "admin", "admin", "ab" * 32, AccountStatus.ACTIVE, True, 1000, False, False, 1, 1, 1),
        CredentialKind.SESSION,
        "session",
    )


async def test_history_query_filters_searches_and_pages_terminal_records() -> None:
    service, _repository = make_service([
        record(1, "Alpha", SubscriptionStatus.COMPLETED),
        record(2, "Beta", SubscriptionStatus.FAILED, display_uri="https://example.com/ARCHIVE"),
        record(3, "Live", SubscriptionStatus.ACTIVE),
    ])
    page = await service.list_history(user_id=1, status=None, search="", page=1, page_size=1)
    assert page.total == 2
    # 历史默认 updated_at desc：record(2) 的 updated_at_ms 更靠后。
    assert [(item.task.id, item.user_file_id) for item in page.items] == [(2, None)]
    second = await service.list_history(user_id=1, status=None, search="", page=2, page_size=1)
    assert [(item.task.id, item.user_file_id) for item in second.items] == [(1, None)]
    failed = await service.list_history(user_id=1, status=SubscriptionStatus.FAILED, search="", page=1, page_size=20)
    assert [item.task.id for item in failed.items] == [2]
    by_uri = await service.list_history(user_id=1, status=None, search="archive", page=1, page_size=20)
    assert [item.task.id for item in by_uri.items] == [2]
    with pytest.raises(DomainError):
        await service.list_history(user_id=1, status=SubscriptionStatus.ACTIVE, search="", page=1, page_size=20)


async def test_history_search_pages_in_repository_without_full_scan() -> None:
    records = [
        record(index, f"Archive {index:03d}", SubscriptionStatus.COMPLETED)
        for index in range(1, 401)
    ]
    service, repository = make_service(records)

    first = await service.list_history(
        user_id=1, status=None, search="archive", page=1, page_size=20
    )
    second = await service.list_history(
        user_id=1, status=None, search="archive", page=2, page_size=20
    )

    assert [item.task.id for item in first.items] == list(range(400, 380, -1))
    assert [item.task.id for item in second.items] == list(range(380, 360, -1))
    assert first.total == second.total == 400
    assert repository.list_calls == 0


async def test_history_sort_created_at_name_and_size_on_both_paths() -> None:
    service, _repository = make_service([
        replace(
            record(1, "Item 1", SubscriptionStatus.COMPLETED),
            created_at_ms=10,
            updated_at_ms=40,
            total_bytes=400,
        ),
        replace(
            record(2, "Item 2", SubscriptionStatus.COMPLETED),
            created_at_ms=30,
            updated_at_ms=20,
            total_bytes=100,
        ),
        replace(
            record(3, "Item 3", SubscriptionStatus.COMPLETED),
            created_at_ms=30,
            updated_at_ms=30,
            total_bytes=300,
        ),
        replace(
            record(4, "Item 4", SubscriptionStatus.COMPLETED),
            created_at_ms=20,
            updated_at_ms=10,
            total_bytes=200,
        ),
    ])

    async def ids(**params: object) -> list[int]:
        page = await service.list_history(
            user_id=1,
            status=None,
            search=str(params.get("search", "")),
            page=int(params.get("page", 1)),
            page_size=int(params.get("page_size", 20)),
            sort=str(params.get("sort", "updated_at")),
            order=str(params.get("order", "desc")),
        )
        assert page.total == 4
        return [item.task.id for item in page.items]

    assert await ids() == [1, 3, 2, 4]
    assert await ids(sort="created_at", page_size=2) == [3, 2]
    assert await ids(sort="created_at", page=2, page_size=2) == [4, 1]
    assert await ids(sort="created_at", order="asc") == [1, 4, 2, 3]
    assert await ids(sort="created_at", search=" ITEM ", page_size=2) == [3, 2]
    assert await ids(sort="name", order="asc") == [1, 2, 3, 4]
    assert await ids(sort="name", order="desc") == [4, 3, 2, 1]
    assert await ids(sort="size", order="asc") == [2, 4, 3, 1]
    assert await ids(sort="size", order="desc") == [1, 3, 4, 2]


async def test_history_delete_validates_batch_and_returns_item_failures() -> None:
    service, _repository = make_service([
        record(1, "Done", SubscriptionStatus.COMPLETED),
        record(2, "Live", SubscriptionStatus.ACTIVE),
    ])
    with pytest.raises(DomainError):
        await service.delete(user_id=1, task_ids=[])
    results = await service.delete(user_id=1, task_ids=[1, 2, 999])
    assert [result.accepted for result in results] == [True, False, False]


@pytest.mark.parametrize(
    ("task_ids", "current"),
    [([], 0), (list(range(1, 1002)), 1001)],
    ids=["empty", "above-limit"],
)
async def test_detailed_error_history_batch_size(
    task_ids: list[int], current: int
) -> None:
    service, _repository = make_service([])

    with pytest.raises(DomainError) as caught:
        await service.delete(user_id=1, task_ids=task_ids)

    assert str(caught.value) == f"每批必须包含 1 到 1000 条历史，当前 {current} 条"


async def test_history_worker_expires_before_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    service, repository = make_service([])

    async def stop(delay: float) -> None:
        assert delay == 3600
        raise RuntimeError("stop")

    monkeypatch.setattr("aria2deck.application.downloads.history.asyncio.sleep", stop)
    with pytest.raises(RuntimeError, match="stop"):
        await service.run_worker()
    assert len(repository.cutoffs) == 1
