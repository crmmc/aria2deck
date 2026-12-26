from __future__ import annotations

from unittest.mock import AsyncMock

from aria2deck.api.contracts import TaskActionRequest
from aria2deck.api.downloads import (
    delete_history as delete_history_handler,
)
from aria2deck.api.downloads import (
    list_history as list_history_handler,
)
from aria2deck.application.accounts.models import Principal
from aria2deck.application.downloads.history import HistoryService
from aria2deck.application.downloads.models import TaskPage
from aria2deck.application.downloads.queries import DownloadQueryService
from aria2deck.domain.accounts import AccountStatus, CredentialKind, User
from aria2deck.domain.downloads import SubscriptionStatus


def principal() -> Principal:
    return Principal(
        User(1, "admin", "admin", "ab" * 32, AccountStatus.ACTIVE, True, 1000, False, False, 1, 1, 1),
        CredentialKind.SESSION,
        "session",
    )


async def test_history_api_adapters_map_requests_and_typed_responses() -> None:
    service = AsyncMock(spec=HistoryService)
    service.list_history.return_value = TaskPage([], 0, 2, 10, None)
    listed = await list_history_handler(
        page=2, page_size=10, status=SubscriptionStatus.FAILED, q="archive",
        sort="created_at", order="desc", principal=principal(), service=service,
    )
    assert listed.total == 0
    service.list_history.assert_awaited_once_with(
        user_id=1, status=SubscriptionStatus.FAILED, search="archive", page=2, page_size=10,
        sort="created_at", order="desc",
    )

    service.delete.return_value = []
    deleted = await delete_history_handler(
        payload=TaskActionRequest(task_ids=[1]), principal=principal(), service=service, queries=AsyncMock(spec=DownloadQueryService),
    )
    assert deleted.accepted_count == 0
    service.delete.assert_awaited_once_with(user_id=1, task_ids=[1])
