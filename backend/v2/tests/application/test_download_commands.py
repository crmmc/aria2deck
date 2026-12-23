"""V71：取消已受理但引擎未确认停止时，`_finish_cancellation` 留一条可排障且不含异常原文的 warning。"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from aria2deck.application.downloads.models import UriDownloadInput
from aria2deck.domain.errors import DomainError, ErrorCode
from tests.application.test_download_command_edges import runtime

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
