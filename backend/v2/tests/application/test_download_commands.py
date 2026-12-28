"""V71：取消已受理但引擎未确认停止时，`_finish_cancellation` 留一条可排障且不含异常原文的 warning。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from pathlib import Path

import pytest

from aria2deck.application.downloads.commands import DownloadCommandService
from aria2deck.application.downloads.models import (
    CancellationResult,
    DownloadWriteResult,
    UriDownloadInput,
)
from aria2deck.domain.downloads import AttemptStatus, SubscriptionStatus
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from tests.application.test_download_command_edges import runtime
from tests.download_fakes import FakeSubmissionBackend

LOGGER_NAME = "aria2deck.application.downloads.commands"


async def test_unconfirmed_stop_logs_warning_without_error_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await service.create_uris(
            user_id=user_id, items=[UriDownloadInput("https://example.com/unconfirmed-stop")]
        )
        gid = backend.submit_calls[-1][0].gid
        backend.stop_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "SECRET-ERROR-TEXT")

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            result = (await service.cancel(user_id=user_id, task_ids=[created[0].task_id]))[0]

        assert result.accepted is True
        assert result.stop_confirmed is False
        warnings = [
            record
            for record in caplog.records
            if record.name == LOGGER_NAME and record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert f"attempt_id={created[0].attempt_id}" in warnings[0].getMessage()
        assert f"gid={gid}" in warnings[0].getMessage()
        assert "SECRET-ERROR-TEXT" not in caplog.text


async def _create_tasks(
    service: DownloadCommandService, *, user_id: int, count: int, label: str
) -> list[DownloadWriteResult]:
    created: list[DownloadWriteResult] = []
    for start in range(0, count, 25):
        created.extend(
            await service.create_uris(
                user_id=user_id,
                items=[
                    UriDownloadInput(f"https://example.com/{label}-{index}")
                    for index in range(start, min(start + 25, count))
                ],
            )
        )
    assert len(created) == count
    assert all(item.accepted for item in created)
    assert all(item.task_id is not None and item.attempt_id is not None for item in created)
    return created


def _gid_by_attempt(backend: FakeSubmissionBackend) -> dict[int, str]:
    return {
        submission.attempt_id: submission.gid
        for batch in backend.submit_calls
        for submission in batch
    }


async def test_batch_cancel_isolation_item_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=3, label="item-error")
        task_ids = [int(item.task_id) for item in created]
        attempt_ids = [int(item.attempt_id) for item in created]
        gid_by_attempt = _gid_by_attempt(backend)
        original_cancel = DownloadRepository.cancel_subscription

        async def fail_second(
            self: DownloadRepository, *, user_id: int, task_id: int, now_ms: int
        ) -> CancellationResult:
            if task_id == task_ids[1]:
                raise TimeoutError("POOL-SECRET")
            return await original_cancel(self, user_id=user_id, task_id=task_id, now_ms=now_ms)

        monkeypatch.setattr(DownloadRepository, "cancel_subscription", fail_second)
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            results = await service.cancel(user_id=user_id, task_ids=task_ids)

        assert [item.accepted for item in results] == [True, False, True]
        assert [item.stop_confirmed for item in results] == [True, None, True]
        assert results[1].error_code == ErrorCode.INVALID_STATE
        assert results[1].message == "取消未完成，请重试"
        assert Counter(backend.stop_calls) == Counter(
            [gid_by_attempt[attempt_ids[0]], gid_by_attempt[attempt_ids[2]]]
        )
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            records = [
                await repository.get_task(user_id=user_id, task_id=task_id) for task_id in task_ids
            ]
        assert records[0].subscription_status is SubscriptionStatus.CANCELLED
        assert records[1].subscription_status is not SubscriptionStatus.CANCELLED
        assert records[2].subscription_status is SubscriptionStatus.CANCELLED
        assert f"task_id={task_ids[1]}" in caplog.text
        assert "error_type=TimeoutError" in caplog.text
        assert "POOL-SECRET" not in caplog.text


async def test_batch_cancel_isolation_follow_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=3, label="follow-error")
        task_ids = [int(item.task_id) for item in created]
        attempt_ids = [int(item.attempt_id) for item in created]
        gid_by_attempt = _gid_by_attempt(backend)

        class FailingFollow:
            def __init__(self, failed_task_id: int) -> None:
                self.failed_task_id = failed_task_id
                self.calls: list[int] = []

            async def on_task_cancelled(self, *, user_id: int, task_id: int) -> None:
                self.calls.append(task_id)
                if task_id == self.failed_task_id:
                    raise RuntimeError("FOLLOW-SECRET")

        follow = FailingFollow(task_ids[0])
        monkeypatch.setattr(service, "follow", follow)
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            results = await service.cancel(user_id=user_id, task_ids=task_ids)

        assert follow.calls == task_ids
        assert [item.accepted for item in results] == [True, True, True]
        assert [item.stop_confirmed for item in results] == [True, True, True]
        assert Counter(backend.stop_calls) == Counter(
            gid_by_attempt[attempt_id] for attempt_id in attempt_ids
        )
        assert f"task_id={task_ids[0]}" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        assert "FOLLOW-SECRET" not in caplog.text


async def test_batch_cancel_isolation_connection_timeout_50(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=50, label="pool-timeout")
        task_ids = [int(item.task_id) for item in created]
        attempt_ids = [int(item.attempt_id) for item in created]
        gid_by_attempt = _gid_by_attempt(backend)
        failed_index = 24
        original_cancel = DownloadRepository.cancel_subscription
        normalized: list[int] = []
        original_finish = service._finish_cancellation

        async def fail_one(
            self: DownloadRepository, *, user_id: int, task_id: int, now_ms: int
        ) -> CancellationResult:
            if task_id == task_ids[failed_index]:
                raise TimeoutError("50-ITEM-POOL-SECRET")
            return await original_cancel(self, user_id=user_id, task_id=task_id, now_ms=now_ms)

        async def record_finish(cancellation: CancellationResult) -> DownloadWriteResult:
            normalized.append(cancellation.attempt_id)
            return await original_finish(cancellation)

        monkeypatch.setattr(DownloadRepository, "cancel_subscription", fail_one)
        monkeypatch.setattr(service, "_finish_cancellation", record_finish)
        results = await service.cancel(user_id=user_id, task_ids=task_ids)

        evidence: list[dict[str, object]] = []
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            for index, task_id in enumerate(task_ids):
                record = await repository.get_task(user_id=user_id, task_id=task_id)
                attempt = await repository.get_attempt(attempt_ids[index])
                committed = index != failed_index
                evidence.append(
                    {
                        "task_id": task_id,
                        "cancel_committed": committed,
                        "follow_failed": False,
                        "stop_normalization_count": normalized.count(attempt_ids[index]),
                        "stop_request_count": backend.stop_calls.count(
                            gid_by_attempt[attempt_ids[index]]
                        ),
                        "stop_confirmed": results[index].stop_confirmed,
                        "accepted": results[index].accepted,
                        "subscription_status": record.subscription_status.value,
                        "attempt_status": attempt.status.value,
                        "submission_state": attempt.submission_state,
                    }
                )
        for row in evidence:
            print(json.dumps(row, ensure_ascii=False, sort_keys=True))

        assert len(results) == 50
        assert [item.accepted for item in results] == [
            index != failed_index for index in range(50)
        ]
        assert results[failed_index].message == "取消未完成，请重试"
        committed_attempts = [
            attempt_id for index, attempt_id in enumerate(attempt_ids) if index != failed_index
        ]
        assert Counter(normalized) == Counter(committed_attempts)
        assert Counter(backend.stop_calls) == Counter(
            gid_by_attempt[attempt_id] for attempt_id in committed_attempts
        )
        for index, row in enumerate(evidence):
            committed = index != failed_index
            assert row["cancel_committed"] is committed
            assert row["stop_normalization_count"] == int(committed)
            assert row["stop_request_count"] == int(committed)
            assert row["accepted"] is committed
            assert row["stop_confirmed"] == (True if committed else None)
            if committed:
                assert row["subscription_status"] == SubscriptionStatus.CANCELLED.value
                assert row["attempt_status"] == AttemptStatus.CANCELLED.value
            else:
                assert row["subscription_status"] != SubscriptionStatus.CANCELLED.value
                assert row["attempt_status"] != AttemptStatus.CANCELLED.value
            assert row["submission_state"] == "submitted"


async def test_batch_cancel_isolation_stop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=3, label="stop-error")
        task_ids = [int(item.task_id) for item in created]
        attempt_ids = [int(item.attempt_id) for item in created]
        gid_by_attempt = _gid_by_attempt(backend)
        original_stop = backend.stop
        attempted_stops: list[str] = []

        async def fail_second_stop(*, gid: str) -> None:
            attempted_stops.append(gid)
            if gid == gid_by_attempt[attempt_ids[1]]:
                raise RuntimeError("STOP-SECRET")
            await original_stop(gid=gid)

        monkeypatch.setattr(backend, "stop", fail_second_stop)
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            results = await service.cancel(user_id=user_id, task_ids=task_ids)

        assert Counter(attempted_stops) == Counter(
            gid_by_attempt[attempt_id] for attempt_id in attempt_ids
        )
        assert [item.accepted for item in results] == [True, True, True]
        assert [item.stop_confirmed for item in results] == [True, False, True]
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            attempts = [await repository.get_attempt(attempt_id) for attempt_id in attempt_ids]
        assert [attempt.submission_state for attempt in attempts] == [
            "submitted",
            "uncertain",
            "submitted",
        ]
        assert all(attempt.status is AttemptStatus.CANCELLED for attempt in attempts)
        assert f"attempt_id={attempt_ids[1]}" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        assert "STOP-SECRET" not in caplog.text


async def test_batch_cancel_isolation_confirmation_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=2, label="confirm-write")
        task_ids = [int(item.task_id) for item in created]
        attempt_ids = [int(item.attempt_id) for item in created]
        gid_by_attempt = _gid_by_attempt(backend)
        original_mark = DownloadRepository.mark_stop_confirmed

        async def fail_first_mark(self: DownloadRepository, attempt_id: int) -> None:
            if attempt_id == attempt_ids[0]:
                raise RuntimeError("WRITE-SECRET")
            await original_mark(self, attempt_id)

        monkeypatch.setattr(DownloadRepository, "mark_stop_confirmed", fail_first_mark)
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            results = await service.cancel(user_id=user_id, task_ids=task_ids)

        assert [item.accepted for item in results] == [False, True]
        assert [item.stop_confirmed for item in results] == [None, True]
        assert results[0].error_code == ErrorCode.INVALID_STATE
        assert results[0].message == "停止结果确认失败，请重试"
        assert Counter(backend.stop_calls) == Counter(
            gid_by_attempt[attempt_id] for attempt_id in attempt_ids
        )
        async with service.uow_factory() as uow:
            repository = DownloadRepository(uow.connection)
            attempts = [await repository.get_attempt(attempt_id) for attempt_id in attempt_ids]
        assert [attempt.submission_state for attempt in attempts] == ["uncertain", "submitted"]
        assert f"attempt_id={attempt_ids[0]}" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        assert "WRITE-SECRET" not in caplog.text


async def test_batch_cancel_isolation_cancelled_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with runtime(tmp_path) as (service, user_id, _principal, backend):
        created = await _create_tasks(service, user_id=user_id, count=1, label="cancel-signal")

        async def cancel_stop(*, gid: str) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(backend, "stop", cancel_stop)
        with pytest.raises(asyncio.CancelledError):
            await service.cancel(user_id=user_id, task_ids=[int(created[0].task_id)])
