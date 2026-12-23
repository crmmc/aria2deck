from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect
from starlette.types import Message

from aria2deck.api.system import LogDownloadResponse
from aria2deck.application.downloads.lifecycle import DownloadLifecycleService
from aria2deck.bootstrap import create_app
from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.monitoring_logs import MonitoringLogs
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login

METRICS = "/api/v2/system/metrics"
LOGS = "/api/v2/system/logs"
DOWNLOAD = f"{LOGS}/download"


@pytest.fixture
def admin(client: TestClient) -> TestClient:
    create_admin(client)
    login(client)
    return client


@pytest.fixture
def application_log(settings: Settings) -> Path:
    current = settings.database_path.parent / "logs/app/current"
    current.parent.mkdir(parents=True, exist_ok=True)
    with current.open("a", encoding="utf-8") as output:
        output.write(
            "1735689600000 WARNING download_failure gid=0123456789abcdef attempt_id=42 "
            "error_code=3 token=private-value https://host/path?signature=secret\n"
            "1735689601000 ERROR worker worker=download-polling error_type=RuntimeError\n"
        )
    return current


@pytest.mark.parametrize("path", [METRICS, f"{LOGS}?source=app", f"{DOWNLOAD}?source=app"])
def test_monitoring_requires_admin(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401
    create_admin(client)
    login(client)
    create_user(client)
    login(client, "user", OTHER_PASSWORD)
    assert client.get(path).status_code == 403


def test_metrics_reuse_status_without_extra_work(
    admin: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    traversal = Mock()
    rpc = Mock()
    logs = Mock()
    monkeypatch.setattr(DownloadContentStore, "download_used_bytes", traversal)
    monkeypatch.setattr(Aria2SubmissionClient, "version", rpc)
    monkeypatch.setattr(MonitoringLogs, "segments", logs)
    app.state.connectivity.record_failure()
    app.state.connectivity.record_failure()
    response = admin.get(METRICS)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["download_backend"]["status"] == "degraded"
    assert body["disk_total_bytes"] >= body["disk_free_bytes"] > 0
    assert body["uptime_seconds"] >= 0
    assert body["sampled_at_ms"] > 0
    assert body["cpu_percent"] is None
    assert {
        "name": "download-polling", "state": "pending", "required": True, "error_type": None,
    } in body["workers"]
    assert admin.get(METRICS).json() == body
    traversal.assert_not_called()
    rpc.assert_not_called()
    logs.assert_not_called()


@pytest.mark.background_workers
def test_restarting_worker_is_visible_in_metrics_and_readiness(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def fail(self: DownloadLifecycleService) -> None:
        raise RuntimeError("polling worker failure")

    async def gated_sleep(_delay: float) -> None:
        await gate.wait()

    monkeypatch.setattr(DownloadLifecycleService, "run_polling", fail)
    app = create_app(settings=settings)
    # 退避等待挂起，让 download-polling 停在 restarting 供接口断言
    app.state.supervisor.sleep = gated_sleep
    with TestClient(app) as client:
        create_admin(client)
        login(client)
        workers = {item["name"]: item for item in client.get(METRICS).json()["workers"]}
        assert workers["download-polling"] == {
            "name": "download-polling", "state": "restarting", "required": True,
            "error_type": "RuntimeError",
        }
        ready = client.get("/api/health/ready")
        assert ready.status_code == 503
        assert "download-polling" in ready.text


def test_preview_and_download_share_redacted_snapshot(
    admin: TestClient, application_log: Path
) -> None:
    filters = {
        "source": "app",
        "start": "1735689600000",
        "end": "1735689601000",
        "keyword": "attempt_id=42",
        "level": "WARNING",
    }
    response = admin.get(LOGS, params=filters)
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert page["available"] is True
    assert page["snapshot"] and page["cursor"]
    message = "aria2 报告下载失败 gid=0123456789abcdef attempt_id=42 error_code=3"
    assert page["records"] == [
        {"timestamp": 1735689600000, "level": "WARNING", "message": message},
    ]
    with application_log.open("a", encoding="utf-8") as output:
        output.write("1735689600001 WARNING download_failure attempt_id=42 error_code=4\n")
    latest = admin.get(LOGS, params={**filters, "cursor": page["cursor"]}).json()
    assert [record["timestamp"] for record in latest["records"]] == [1735689600001]
    export = admin.get(DOWNLOAD, params={**filters, "snapshot": page["snapshot"]})
    assert export.status_code == 200
    assert export.headers["content-type"] == "text/plain; charset=utf-8"
    assert export.headers["content-disposition"] == 'attachment; filename="app.log"'
    assert export.headers["cache-control"] == "no-store"
    assert export.headers["x-accel-buffering"] == "no"
    assert export.text == f"2025-01-01T00:00:00.000Z WARNING {message}\n"
    complete = admin.get(DOWNLOAD, params={"source": "app"}).text
    assert "error_code=4" in complete and "worker=download-polling" in complete
    assert "private-value" not in complete and "signature" not in complete
    assert admin.get(LOGS, params={"source": "app", "keyword": "secret"}).json()["records"] == []


@pytest.mark.parametrize(
    ("path", "query"),
    [
        (LOGS, "source=unknown"),
        (LOGS, "source=app&level=unknown"),
        (LOGS, "source=app&start=2&end=1"),
        (LOGS, "source=app&start=-1"),
        (LOGS, "source=app&cursor=invalid"),
        (LOGS, "source=app&cursor=token&before=token"),
        (DOWNLOAD, "source=app&snapshot=invalid"),
        (DOWNLOAD, "source=app&start=2&end=1"),
        (DOWNLOAD, "source=app&keyword=" + "x" * 129),
        (DOWNLOAD, "source=app&path=arbitrary"),
    ],
)
def test_invalid_log_filters(
    admin: TestClient, application_log: Path, path: str, query: str
) -> None:
    response = admin.get(f"{path}?{query}")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


def test_stale_snapshot_rejected_before_streaming(
    admin: TestClient, application_log: Path
) -> None:
    page = admin.get(LOGS, params={"source": "app"}).json()
    application_log.rename(application_log.with_name("expired"))
    application_log.touch()
    expired = admin.get(DOWNLOAD, params={"source": "app", "snapshot": page["snapshot"]})
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "stale_event"
    assert admin.get(DOWNLOAD, params={"source": "app"}).status_code == 200


def test_download_disconnect_releases_export_slot(
    admin: TestClient, app: FastAPI, application_log: Path
) -> None:
    assert admin.portal is not None
    stream = admin.portal.call(app.state.log_service.download, "app")
    busy = admin.get(DOWNLOAD, params={"source": "app"})
    assert busy.status_code == 429
    assert busy.json()["error"]["code"] == "rate_limited"

    async def disconnect(message: Message) -> None:
        if message["type"] == "http.response.body":
            raise BrokenPipeError

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        admin.portal.call(LogDownloadResponse(stream, "app"), {"asgi": {"spec_version": "2.4"}},
                          receive, disconnect)
    assert admin.get(DOWNLOAD, params={"source": "app"}).status_code == 200
