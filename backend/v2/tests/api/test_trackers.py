from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Coroutine

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete

from aria2deck.application.accounts.models import Principal
from aria2deck.bootstrap import create_app
from aria2deck.domain.accounts import CredentialKind
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.repositories.trackers import TrackerRepository
from aria2deck.infrastructure.sqlite.schema import tracker_cache
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login

FIRST = "https://one.example/trackers"
SECOND = "https://two.example/trackers"


class FakeFetcher:
    def __init__(self) -> None:
        self.results: dict[str, str | Exception] = {}
        self.calls: list[str] = []

    async def fetch_text(self, url: str) -> str:
        self.calls.append(url)
        result = self.results[url]
        if isinstance(result, Exception):
            raise result
        return result


def configure(client: TestClient) -> FakeFetcher:
    create_admin(client)
    login(client)
    create_user(client)
    fetcher = FakeFetcher()
    # 保存配置会按新的远程源立即重建缓存，桩必须在 PATCH 之前装好，测试不出网。
    client.app.state.tracker_service.fetcher = fetcher
    response = client.patch(
        "/api/v2/settings",
        json={"tracker_fixed_list": ["udp://fixed.example:80"], "tracker_remote_urls": [FIRST, SECOND]},
    )
    assert response.status_code == 200
    fetcher.calls.clear()
    return fetcher


async def admin_principal(app: FastAPI) -> Principal:
    view = await app.state.account_service.create_user(
        None, username="admin", password_hash="ab" * 32, is_admin=True,
        is_initial_password=False, quota_bytes=None,
    )
    return Principal(view.user, CredentialKind.SESSION, "session")


class StopWorker(Exception):
    pass


class WorkerDriver:
    """替换 asyncio.wait_for 驱动 run_worker：按脚本逐次模拟超时或唤醒，脚本用尽时抛 StopWorker。

    脚本项为 "timeout"（等到期）、"wake"（被间隔变更唤醒）或无参协程（先执行再视为唤醒）。
    """

    def __init__(self, steps: list[str | Callable[[], Awaitable[None]]]) -> None:
        self.steps = steps
        self.timeouts: list[float | None] = []

    async def __call__(self, awaitable: Coroutine[object, object, object], timeout: float | None = None) -> None:
        awaitable.close()
        self.timeouts.append(timeout)
        step = self.steps[len(self.timeouts) - 1]
        if step == "timeout":
            raise TimeoutError
        if step == "stop":
            raise StopWorker
        if step != "wake":
            await step()


def test_tracker_refresh_merges_success_and_preserves_partial_failures(client: TestClient) -> None:
    fetcher = configure(client)
    fetcher.results = {
        FIRST: "udp://one.example:80\nudp://fixed.example:80\ninvalid",
        SECOND: DomainError(ErrorCode.UPSTREAM_FAILURE, "offline"),
    }
    response = client.post("/api/v2/trackers/refresh")
    assert response.status_code == 200
    body = response.json()
    assert body["refresh_status"] == "partial"
    assert body["items"] == ["udp://fixed.example:80", "udp://one.example:80"]
    assert body["failed_urls"] == [SECOND]
    assert body["entry_count"] == 2
    assert client.get("/api/v2/trackers").json() == body


def test_tracker_all_failed_preserves_last_good_remote_and_empty_success_is_partial(
    client: TestClient,
) -> None:
    fetcher = configure(client)
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    assert client.post("/api/v2/trackers/refresh").json()["refresh_status"] == "success"

    fetcher.results = {FIRST: DomainError(ErrorCode.UPSTREAM_FAILURE, "offline"), SECOND: DomainError(ErrorCode.UPSTREAM_FAILURE, "offline")}
    failed = client.post("/api/v2/trackers/refresh").json()
    assert failed["refresh_status"] == "failed"
    assert failed["failed_urls"] == [FIRST, SECOND]

    fetcher.results = {FIRST: "# valid empty list", SECOND: DomainError(ErrorCode.UPSTREAM_FAILURE, "offline")}
    partial = client.post("/api/v2/trackers/refresh").json()
    assert partial["refresh_status"] == "partial"


def test_tracker_permissions_and_empty_configuration(client: TestClient) -> None:
    fetcher = configure(client)
    login(client, "user", OTHER_PASSWORD)
    assert client.get("/api/v2/trackers").status_code == 403
    assert client.post("/api/v2/trackers/refresh").status_code == 403
    login(client)
    assert client.patch("/api/v2/settings", json={"tracker_remote_urls": [], "tracker_fixed_list": []}).status_code == 200
    refreshed = client.post("/api/v2/trackers/refresh")
    assert refreshed.json()["refresh_status"] == "success"
    assert refreshed.json()["items"] == []
    assert fetcher.calls == []


def test_clearing_remote_urls_drops_cached_entries_without_refetching(client: TestClient) -> None:
    fetcher = configure(client)
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    assert client.post("/api/v2/trackers/refresh").json()["items"] == [
        "udp://fixed.example:80",
        "udp://one.example:80",
        "udp://two.example:80",
    ]
    fetcher.calls.clear()

    assert client.patch("/api/v2/settings", json={"tracker_remote_urls": []}).status_code == 200
    status = client.get("/api/v2/trackers").json()
    assert status["items"] == ["udp://fixed.example:80"]
    assert status["entry_count"] == 1
    assert status["refresh_status"] == "success"
    assert fetcher.calls == []


def test_removing_one_remote_source_drops_only_its_entries(client: TestClient) -> None:
    fetcher = configure(client)
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    client.post("/api/v2/trackers/refresh")
    fetcher.results = {FIRST: "udp://one.example:80"}
    fetcher.calls.clear()

    assert client.patch("/api/v2/settings", json={"tracker_remote_urls": [FIRST]}).status_code == 200
    status = client.get("/api/v2/trackers").json()
    assert status["items"] == ["udp://fixed.example:80", "udp://one.example:80"]
    assert status["refresh_status"] == "success"
    assert fetcher.calls == [FIRST]


def test_removing_a_source_keeps_no_stale_entries_when_remaining_sources_fail(
    client: TestClient,
) -> None:
    fetcher = configure(client)
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    client.post("/api/v2/trackers/refresh")
    fetcher.results = {FIRST: DomainError(ErrorCode.UPSTREAM_FAILURE, "offline")}

    assert client.patch("/api/v2/settings", json={"tracker_remote_urls": [FIRST]}).status_code == 200
    status = client.get("/api/v2/trackers").json()
    assert status["items"] == ["udp://fixed.example:80"]
    assert status["refresh_status"] == "failed"
    assert status["failed_urls"] == [FIRST]


def test_unrelated_settings_save_keeps_tracker_cache(client: TestClient) -> None:
    fetcher = configure(client)
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    assert client.post("/api/v2/trackers/refresh").json()["entry_count"] == 3
    fetcher.calls.clear()

    response = client.patch(
        "/api/v2/settings",
        json={"tracker_fixed_list": ["udp://fixed.example:80", "udp://two.example:80"]},
    )
    assert response.status_code == 200
    status = client.get("/api/v2/trackers").json()
    assert fetcher.calls == []
    assert status["items"] == [
        "udp://fixed.example:80",
        "udp://two.example:80",
        "udp://one.example:80",
    ]


@pytest.mark.parametrize("bad_json", ["not-json", "{}", "[1]"])
async def test_tracker_repository_round_trip_and_corruption(settings: Settings, bad_json: str) -> None:
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        async with app.state.download_commands.uow_factory() as uow:
            repository = TrackerRepository(uow.connection)
            cache = await repository.get()
            assert cache.refresh_status == "never"
            await repository.save(cache)
            await uow.connection.execute(tracker_cache.update().values(remote_json=bad_json))
            with pytest.raises(DomainError):
                await repository.get()
        async with app.state.download_commands.uow_factory() as uow:
            await uow.connection.execute(delete(tracker_cache))
            with pytest.raises(DomainError):
                await TrackerRepository(uow.connection).get()
            with pytest.raises(DomainError):
                await TrackerRepository(uow.connection).save(cache)


async def test_tracker_concurrent_refreshes_are_serialized(settings: Settings) -> None:
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        view = await app.state.account_service.create_user(
            None,
            username="admin",
            password_hash="ab" * 32,
            is_admin=True,
            is_initial_password=False,
            quota_bytes=None,
        )
        principal = Principal(view.user, CredentialKind.SESSION, "session")
        await app.state.settings_service.update(principal, {"tracker_remote_urls": [FIRST]})

        class SlowFetcher:
            def __init__(self) -> None:
                self.active = 0
                self.maximum = 0

            async def fetch_text(self, url: str) -> str:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
                await asyncio.sleep(0)
                self.active -= 1
                return "udp://one.example:80"

        fetcher = SlowFetcher()
        app.state.tracker_service.fetcher = fetcher
        await asyncio.gather(app.state.tracker_service.refresh(), app.state.tracker_service.refresh())
        assert fetcher.maximum == 1


@pytest.mark.parametrize(
    "minutes, steps, expected_timeouts",
    [
        (0, ["wake", "stop"], [None, None]),
        (5, ["timeout", "stop"], [300.0, 300.0]),
    ],
)
async def test_tracker_worker_observes_manual_and_periodic_modes(
    settings: Settings,
    minutes: int,
    steps: list[str],
    expected_timeouts: list[float | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        principal = await admin_principal(app)
        if minutes:
            await app.state.settings_service.update(
                principal,
                {"tracker_refresh_interval_minutes": minutes, "tracker_remote_urls": [FIRST]},
            )
        service = app.state.tracker_service
        service.clock_ms = lambda: 1_000_000
        fetcher = FakeFetcher()
        fetcher.results[FIRST] = "udp://one.example:80"
        service.fetcher = fetcher
        assert await service.current() == ()
        assert (await service.status(principal)).refresh_status == "never"
        await app.state.supervisor.stop()
        driver = WorkerDriver(steps)
        monkeypatch.setattr("aria2deck.application.settings.trackers.asyncio.wait_for", driver)
        with pytest.raises(StopWorker):
            await service.run_worker()
        assert driver.timeouts == expected_timeouts
        assert fetcher.calls == ([FIRST] if minutes else [])


async def test_tracker_worker_lengthened_interval_waits_from_last_refresh(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """短改长：唤醒后到期 = 上次刷新时间 + 新间隔，只重算等待，不提前刷新。"""
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        principal = await admin_principal(app)
        await app.state.settings_service.update(
            principal, {"tracker_refresh_interval_minutes": 5, "tracker_remote_urls": [FIRST]}
        )
        service = app.state.tracker_service
        service.clock_ms = lambda: 1_000_000
        fetcher = FakeFetcher()
        fetcher.results[FIRST] = "udp://one.example:80"
        service.fetcher = fetcher
        await service.refresh()
        await app.state.supervisor.stop()

        async def lengthen() -> None:
            await app.state.settings_service.update(
                principal, {"tracker_refresh_interval_minutes": 10080}
            )
            service.wake()

        driver = WorkerDriver([lengthen, "stop"])
        monkeypatch.setattr("aria2deck.application.settings.trackers.asyncio.wait_for", driver)
        with pytest.raises(StopWorker):
            await service.run_worker()
        assert driver.timeouts == [300.0, 10080 * 60.0]
        assert fetcher.calls == [FIRST]


async def test_tracker_worker_shortened_interval_refreshes_overdue_cache_at_once(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """长改短且已过期：唤醒后不再等待，立即刷新，再从这次刷新起按新间隔计算。"""
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        principal = await admin_principal(app)
        await app.state.settings_service.update(
            principal, {"tracker_refresh_interval_minutes": 10080, "tracker_remote_urls": [FIRST]}
        )
        service = app.state.tracker_service
        now = 1_000_000
        service.clock_ms = lambda: now
        fetcher = FakeFetcher()
        fetcher.results[FIRST] = "udp://one.example:80"
        service.fetcher = fetcher
        await service.refresh()
        fetcher.calls.clear()
        await app.state.supervisor.stop()

        async def shorten() -> None:
            nonlocal now
            await app.state.settings_service.update(
                principal, {"tracker_refresh_interval_minutes": 5}
            )
            now += 6 * 60_000
            service.wake()

        driver = WorkerDriver([shorten, "stop"])
        monkeypatch.setattr("aria2deck.application.settings.trackers.asyncio.wait_for", driver)
        with pytest.raises(StopWorker):
            await service.run_worker()
        assert driver.timeouts == [10080 * 60.0, 300.0]
        assert fetcher.calls == [FIRST]
        assert (await service.status(principal)).last_refresh_at_ms == now


async def test_tracker_worker_wait_propagates_cancellation(settings: Settings) -> None:
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        await app.state.supervisor.stop()
        worker = asyncio.create_task(app.state.tracker_service.run_worker())
        await asyncio.sleep(0)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


@pytest.mark.background_workers
def test_tracker_interval_change_wakes_worker_to_refresh_overdue_cache(client: TestClient) -> None:
    """10080 分钟改 5 分钟后 worker 不再等旧睡眠；按上次刷新时间已过期时立即刷新。"""
    configure(client)
    service = client.app.state.tracker_service
    now = [service.clock_ms()]
    service.clock_ms = lambda: now[0]

    class NotifyingFetcher(FakeFetcher):
        def __init__(self) -> None:
            super().__init__()
            self.called = threading.Event()

        async def fetch_text(self, url: str) -> str:
            self.called.set()
            return await super().fetch_text(url)

    fetcher = NotifyingFetcher()
    fetcher.results = {FIRST: "udp://one.example:80", SECOND: "udp://two.example:80"}
    service.fetcher = fetcher
    assert client.patch(
        "/api/v2/settings", json={"tracker_refresh_interval_minutes": 10080}
    ).status_code == 200
    assert client.post("/api/v2/trackers/refresh").json()["refresh_status"] == "success"
    fetcher.called.clear()

    now[0] += 6 * 60_000
    assert client.patch(
        "/api/v2/settings", json={"tracker_refresh_interval_minutes": 5}
    ).status_code == 200
    assert fetcher.called.wait(5), "间隔改短且已过期时 worker 应被唤醒并立即刷新"

    async def wait_for_refresh_to_settle() -> None:
        async with service._refresh_lock:
            pass

    client.portal.call(wait_for_refresh_to_settle)
    status = client.get("/api/v2/trackers").json()
    assert status["refresh_status"] == "success"
    assert status["last_refresh_at_ms"] == now[0]
    assert status["items"] == ["udp://fixed.example:80", "udp://one.example:80", "udp://two.example:80"]


async def test_tracker_does_not_swallow_cancellation(settings: Settings) -> None:
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        view = await app.state.account_service.create_user(
            None, username="admin", password_hash="ab" * 32, is_admin=True,
            is_initial_password=False, quota_bytes=None,
        )
        principal = Principal(view.user, CredentialKind.SESSION, "session")
        await app.state.settings_service.update(principal, {"tracker_remote_urls": [FIRST]})

        class CancelledFetcher:
            async def fetch_text(self, url: str) -> str:
                raise asyncio.CancelledError

        app.state.tracker_service.fetcher = CancelledFetcher()
        with pytest.raises(asyncio.CancelledError):
            await app.state.tracker_service.refresh()
