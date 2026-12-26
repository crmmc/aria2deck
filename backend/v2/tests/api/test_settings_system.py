from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from aria2deck.bootstrap import create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SECRET_MASK
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.repositories.settings import SettingsRepository
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login, portal_client


def test_public_site_info_and_settings_roles(client: TestClient) -> None:
    public = client.get("/api/v2/public/site-info")
    assert public.status_code == 200
    assert public.json() == {
        "site_title": "Aria2Deck",
        "ws_reconnect_max_delay_seconds": 30,
        "ws_reconnect_jitter_seconds": 1,
        "ws_reconnect_factor": 2,
    }
    assert client.get("/api/v2/settings").status_code == 401

    create_admin(client)
    login(client)
    create_user(client)
    login(client, "user", OTHER_PASSWORD)
    assert client.get("/api/v2/settings").status_code == 403
    assert client.patch("/api/v2/settings", json={"site_title": "forbidden"}).status_code == 403
    assert client.get("/api/v2/public/site-info").json()["site_title"] == "Aria2Deck"


def test_public_site_info_uses_the_non_default_public_ip_limit(
    client: TestClient,
) -> None:
    create_admin(client)
    login(client)
    assert (
        client.patch("/api/v2/settings", json={"public_api_rate_limit": 1}).status_code
        == 200
    )
    public = portal_client(client, client=("198.51.100.20", 4321))

    assert public.get("/api/v2/public/site-info").status_code == 200
    limited = public.get("/api/v2/public/site-info")
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in limited.headers


def test_settings_contract_does_not_expose_hidden_file_extensions(
    client: TestClient,
) -> None:
    create_admin(client)
    login(client)

    current = client.get("/api/v2/settings")
    assert current.status_code == 200
    assert "hidden_file_extensions" not in current.json()
    rejected = client.patch(
        "/api/v2/settings", json={"hidden_file_extensions": [".tmp"]}
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_input"


def test_settings_contract_uses_the_renamed_aria2_connection_test_limit(
    client: TestClient,
) -> None:
    """新列名可读写；旧的无语义列名不再出现在契约里也不可提交。"""
    create_admin(client)
    login(client)

    current = client.get("/api/v2/settings")
    assert current.status_code == 200
    assert "aria2_connection_test_rate_limit" in current.json()
    assert "aria2_test_rate_limit" not in current.json()

    updated = client.patch(
        "/api/v2/settings", json={"aria2_connection_test_rate_limit": 13}
    )
    assert updated.status_code == 200
    assert updated.json()["aria2_connection_test_rate_limit"] == 13

    rejected = client.patch("/api/v2/settings", json={"aria2_test_rate_limit": 13})
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_input"


class _FakeVersionPort:
    def __init__(self, outcome: tuple[str, list[str]] | Exception) -> None:
        self.outcome = outcome

    async def version(self) -> tuple[str, list[str]]:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_aria2_connection_test_success_returns_version_and_features(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    monkeypatch.setattr(
        app.state.settings_service,
        "aria2_version",
        _FakeVersionPort(("1.37.0", ["HTTPS", "BitTorrent"])),
    )

    response = client.post("/api/v2/settings/aria2/test")

    assert response.status_code == 200
    assert response.json() == {
        "connected": True,
        "version": "1.37.0",
        "features": ["HTTPS", "BitTorrent"],
        "reason": None,
    }


def test_aria2_connection_test_failure_returns_200_without_leaking_details(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    leaking_message = (
        "连接失败 http://127.0.0.1:6800/jsonrpc token:raw-secret ValueError: boom"
    )
    monkeypatch.setattr(
        app.state.settings_service,
        "aria2_version",
        _FakeVersionPort(DomainError(ErrorCode.SUBMISSION_UNCERTAIN, leaking_message)),
    )

    response = client.post("/api/v2/settings/aria2/test")

    assert response.status_code == 200
    assert response.json() == {
        "connected": False,
        "version": None,
        "features": [],
        "reason": "unreachable",
    }
    assert "6800" not in response.text
    assert "raw-secret" not in response.text
    assert "boom" not in response.text


def test_aria2_connection_test_roles(client: TestClient) -> None:
    assert client.post("/api/v2/settings/aria2/test").status_code == 401

    create_admin(client)
    login(client)
    create_user(client)
    login(client, "user", OTHER_PASSWORD)
    assert client.post("/api/v2/settings/aria2/test").status_code == 403


def test_aria2_connection_test_is_rate_limited_per_user(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    monkeypatch.setattr(
        app.state.settings_service,
        "aria2_version",
        _FakeVersionPort(("1.37.0", [])),
    )
    assert (
        client.patch("/api/v2/settings", json={"aria2_connection_test_rate_limit": 1}).status_code
        == 200
    )

    first = client.post("/api/v2/settings/aria2/test")
    second = client.post("/api/v2/settings/aria2/test")

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "rate_limited"
    assert int(second.headers["Retry-After"]) >= 59


def test_full_settings_round_trip_survives_restart(settings: Settings) -> None:
    patch = {
        "site_title": "  新站点  ",
        "max_task_size": 1024,
        "min_free_disk": 0,
        "aria2_rpc_url": "https://127.0.0.1:6800/jsonrpc",
        "aria2_rpc_secret": "test-only-rpc-secret",
        "aria2_bt_stop_timeout_seconds": 1,
        "pack_format": "tar.zst",
        "pack_compression_level": 22,
        "pack_compression_threads": -2,
        "ws_reconnect_max_delay_seconds": 60,
        "ws_reconnect_jitter_seconds": 2,
        "ws_reconnect_factor": 3,
        "history_retention_days": 3650,
        "tracker_fixed_list": ["udp://tracker.example:80", "", "udp://tracker.example:80"],
        "tracker_remote_urls": ["https://example.com/trackers.txt"],
        "tracker_refresh_interval_minutes": 5,
        "download_connection_limits": {"per_ip_connections": 16, "anonymous_per_ip_connections": 8},
        "account_security_rate_limit": 11,
        "authenticated_api_rate_limit": 601,
        "public_api_rate_limit": 301,
        "share_access_rate_limit": 31,
        "create_task_rate_limit": 61,
        "create_torrent_rate_limit": 31,
        "create_pack_rate_limit": 31,
        "aria2_connection_test_rate_limit": 11,
        "rpc_rate_limit": 601,
        "file_search_rate_limit": 121,
        "create_share_rate_limit": 61,
    }
    with TestClient(create_app(settings=settings)) as first:
        create_admin(first)
        login(first)
        response = first.patch("/api/v2/settings", json=patch)
        assert response.status_code == 200
        saved = response.json()
        assert saved["site_title"] == "新站点"
        assert saved["aria2_rpc_secret"] == SECRET_MASK
        assert "hidden_file_extensions" not in saved
        assert saved["tracker_fixed_list"] == ["udp://tracker.example:80"]
        assert saved["pack_compression_threads"] == -2
        assert saved["updated_at_ms"] > 0
        assert first.get("/api/v2/public/site-info").json() == {
            "site_title": "新站点",
            "ws_reconnect_max_delay_seconds": 60,
            "ws_reconnect_jitter_seconds": 2,
            "ws_reconnect_factor": 3,
        }

    with TestClient(create_app(settings=settings)) as second:
        login(second)
        restored = second.get("/api/v2/settings").json()
        assert restored == saved
        assert restored["aria2_rpc_secret"] == SECRET_MASK


def test_masked_and_null_secret_never_erase_existing_secret(client: TestClient) -> None:
    create_admin(client)
    login(client)
    plain_rpc_value = "test-only-secret-that-must-survive"
    assert client.patch(
        "/api/v2/settings", json={"aria2_rpc_secret": plain_rpc_value}
    ).status_code == 200

    masked = client.patch(
        "/api/v2/settings",
        json={"aria2_rpc_secret": "********", "site_title": "Masked"},
    )
    assert masked.status_code == 200
    null_value = client.patch(
        "/api/v2/settings", json={"aria2_rpc_secret": None, "site_title": None}
    )
    assert null_value.status_code == 200
    assert null_value.json()["site_title"] == "Masked"
    assert null_value.json()["aria2_rpc_secret"] == SECRET_MASK
    service = client.app.state.settings_service
    assert service.current().aria2_rpc_secret == plain_rpc_value


@pytest.mark.parametrize(
    "patch",
    [
        {"tracker_refresh_interval_minutes": 1},
        {"aria2_rpc_url": "http://127.0.0.1:bad/jsonrpc"},
        {"aria2_rpc_url": "http://[::1"},
        {"hidden_file_extensions": [""]},
        {"download_connection_limits": {"HTTP": 1}},
        {"download_connection_limits": {"authenticated_per_user_connections": 1}},
        {"pack_format": "7z"},
        {"pack_compression_threads": 257},
        {"pack_compression_threads": -1025},
        {"aria2_bt_stop_timeout_seconds": 0},
        {"aria2_bt_stop_timeout_seconds": -1},
        {"aria2_bt_stop_timeout_seconds": 604801},
        {"extra": True},
    ],
)
def test_invalid_settings_return_stable_input_error(
    client: TestClient, patch: dict[str, object]
) -> None:
    create_admin(client)
    login(client)

    response = client.patch("/api/v2/settings", json=patch)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("value", [172800, 604800])
def test_bt_stop_timeout_accepts_two_days_and_upper_bound(client: TestClient, value: int) -> None:
    create_admin(client)
    login(client)

    response = client.patch("/api/v2/settings", json={"aria2_bt_stop_timeout_seconds": value})

    assert response.status_code == 200
    assert response.json()["aria2_bt_stop_timeout_seconds"] == value


def test_compression_level_limit_follows_the_pack_format(client: TestClient) -> None:
    """zip 只允许 0 到 9，tar.zst 允许 0 到 22；错误文案带格式名与范围。"""
    create_admin(client)
    login(client)
    assert client.patch("/api/v2/settings", json={"pack_format": "zip"}).status_code == 200

    rejected = client.patch("/api/v2/settings", json={"pack_compression_level": 10})

    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_input"
    assert "0 到 9" in rejected.json()["error"]["message"]
    assert client.get("/api/v2/settings").json()["pack_compression_level"] != 10

    accepted = client.patch(
        "/api/v2/settings", json={"pack_format": "tar.zst", "pack_compression_level": 22}
    )
    assert accepted.status_code == 200
    assert accepted.json()["pack_compression_level"] == 22


@pytest.mark.parametrize("level", [0, 9])
def test_zip_level_boundaries_are_accepted(client: TestClient, level: int) -> None:
    create_admin(client)
    login(client)

    response = client.patch(
        "/api/v2/settings", json={"pack_format": "zip", "pack_compression_level": level}
    )

    assert response.status_code == 200
    assert response.json()["pack_compression_level"] == level


@pytest.mark.parametrize("threads", [0, -100, 4, 256, -1024])
def test_compression_threads_round_trip(client: TestClient, threads: int) -> None:
    create_admin(client)
    login(client)

    response = client.patch("/api/v2/settings", json={"pack_compression_threads": threads})

    assert response.status_code == 200
    assert response.json()["pack_compression_threads"] == threads
    assert client.get("/api/v2/settings").json()["pack_compression_threads"] == threads


def test_tracker_interval_change_keeps_remote_cache_without_refetch(client: TestClient) -> None:
    """只改刷新间隔不重建缓存：不抓取、不清空已缓存的远程条目。"""
    create_admin(client)
    login(client)
    urls: list[str] = []

    class RecordingFetcher:
        async def fetch_text(self, url: str) -> str:
            urls.append(url)
            return "udp://remote.example:80"

    client.app.state.tracker_service.fetcher = RecordingFetcher()
    assert client.patch(
        "/api/v2/settings", json={"tracker_remote_urls": ["https://example.com/trackers.txt"]}
    ).status_code == 200
    before = client.get("/api/v2/trackers").json()
    assert before["items"] == ["udp://remote.example:80"]
    urls.clear()

    for minutes in (10080, 5, 0):
        response = client.patch(
            "/api/v2/settings", json={"tracker_refresh_interval_minutes": minutes}
        )
        assert response.status_code == 200
        assert response.json()["tracker_refresh_interval_minutes"] == minutes

    assert urls == []
    assert client.get("/api/v2/trackers").json() == before


def test_failed_settings_save_is_not_reported_as_success(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_save(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("simulated database failure")

    monkeypatch.setattr(SettingsRepository, "save_settings", fail_save)
    app = create_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        create_admin(client)
        login(client)
        before = client.get("/api/v2/settings").json()

        response = client.patch("/api/v2/settings", json={"site_title": "Not saved"})

        assert response.status_code == 500
        assert response.json() == {
            "error": {"code": "internal_error", "message": "服务器内部错误"}
        }
        assert client.get("/api/v2/settings").json() == before
        assert app.state.settings_service.current().site_title == before["site_title"]


class _FakeNginx:
    def __init__(self, *, fail_at: frozenset[int] = frozenset()) -> None:
        self.calls: list[dict[str, int]] = []
        self.fail_at = fail_at

    async def apply(self, limits: Mapping[str, int]) -> None:
        self.calls.append(dict(limits))
        if len(self.calls) in self.fail_at:
            raise DomainError(ErrorCode.RECOVERY_UNSAFE, "模拟热重载失败")


def test_initialize_reloads_persisted_nginx_limits(app: FastAPI) -> None:
    async def exercise() -> None:
        async with app.router.lifespan_context(app):
            nginx = _FakeNginx()
            app.state.settings_service.nginx = nginx
            await app.state.settings_service.initialize()
            assert nginx.calls[-1]["per_link_connections"] == 8
            assert nginx.calls[-1]["per_ip_connections"] == 16

    asyncio.run(exercise())


def test_initialize_failure_preserves_the_last_accepted_settings(app: FastAPI) -> None:
    async def exercise() -> None:
        async with app.router.lifespan_context(app):
            before = app.state.settings_service.current()
            app.state.settings_service.nginx = _FakeNginx(fail_at=frozenset({1}))
            with pytest.raises(DomainError) as caught:
                await app.state.settings_service.initialize()
            assert caught.value.code is ErrorCode.RECOVERY_UNSAFE
            assert app.state.settings_service.current() == before

    asyncio.run(exercise())


def test_settings_update_reloads_only_changed_download_limits(
    app: FastAPI, client: TestClient
) -> None:
    create_admin(client)
    login(client)
    nginx = _FakeNginx()
    app.state.settings_service.nginx = nginx

    response = client.patch(
        "/api/v2/settings", json={"download_connection_limits": {"per_ip_connections": 7}}
    )
    assert response.status_code == 200
    assert nginx.calls[-1]["per_ip_connections"] == 7
    call_count = len(nginx.calls)
    assert client.patch("/api/v2/settings", json={"site_title": "No reload"}).status_code == 200
    assert len(nginx.calls) == call_count


def test_failed_nginx_reload_returns_503_without_saving(
    app: FastAPI, client: TestClient
) -> None:
    create_admin(client)
    login(client)
    before = client.get("/api/v2/settings").json()
    app.state.settings_service.nginx = _FakeNginx(fail_at=frozenset({1}))

    response = client.patch(
        "/api/v2/settings", json={"download_connection_limits": {"per_ip_connections": 7}}
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "recovery_unsafe"
    assert client.get("/api/v2/settings").json() == before
    assert app.state.settings_service.current().download_connection_limits == before[
        "download_connection_limits"
    ]


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_database_failure_rolls_back_applied_nginx_limits(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    rollback_fails: bool,
) -> None:
    app = create_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        create_admin(client)
        login(client)
        before = client.get("/api/v2/settings").json()
        nginx = _FakeNginx(fail_at=frozenset({2}) if rollback_fails else frozenset())
        app.state.settings_service.nginx = nginx

        async def fail_save(*args: object, **kwargs: object) -> None:
            raise SQLAlchemyError("simulated database failure")

        monkeypatch.setattr(SettingsRepository, "save_settings", fail_save)
        response = client.patch(
            "/api/v2/settings", json={"download_connection_limits": {"per_ip_connections": 7}}
        )

        assert response.status_code == (503 if rollback_fails else 500)
        assert nginx.calls[0]["per_ip_connections"] == 7
        assert nginx.calls[1]["per_ip_connections"] == 16
        assert client.get("/api/v2/settings").json() == before


def test_concurrent_settings_patches_do_not_lose_fields(app: FastAPI) -> None:
    async def exercise() -> None:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                create_admin_response = await client.post(
                    "/api/v2/users",
                    json={
                        "username": "admin",
                        "password": "ab" * 32,
                        "is_admin": True,
                    },
                )
                assert create_admin_response.status_code == 201
                await client.post(
                    "/api/v2/auth/login",
                    json={"username": "admin", "password": "ab" * 32},
                )
                responses = await asyncio.gather(
                    client.patch("/api/v2/settings", json={"site_title": "Concurrent"}),
                    client.patch("/api/v2/settings", json={"max_task_size": 12345}),
                )
                assert [response.status_code for response in responses] == [200, 200]
                current = app.state.settings_service.current()
                assert current.site_title == "Concurrent"
                assert current.max_task_size == 12345

    asyncio.run(exercise())


def test_backend_status_requires_two_failures_and_recovers_immediately(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings=settings)

    async def frozen_listen(
        on_gid: Callable[[str], Awaitable[None]],
    ) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(app.state.download_lifecycle.backend, "listen", frozen_listen)
    with TestClient(app) as client:
        create_admin(client)
        login(client)
        create_user(client)
        connectivity = app.state.connectivity

        assert client.get("/api/v2/system/status").json()["download_backend"] == {
            "status": "ok",
            "message": "下载后端连接正常",
        }
        connectivity.record_failure()
        assert client.get("/api/v2/system/status").json()["download_backend"]["status"] == "ok"
        connectivity.record_failure()
        admin_status = client.get("/api/v2/system/status").json()["download_backend"]
        assert admin_status["status"] == "degraded"
        assert "系统设置" in admin_status["message"]

        login(client, "user", OTHER_PASSWORD)
        user_status = client.get("/api/v2/system/status").json()["download_backend"]
        assert user_status == {
            "status": "degraded",
            "message": "下载后端暂时不可用，请联系管理员",
        }
        connectivity.record_success()
        assert client.get("/api/v2/system/status").json()["download_backend"]["status"] == "ok"


def test_create_app_wires_aria2_version_port_without_monkeypatch(tmp_path: Path) -> None:
    """CFG-04 装配守卫：真实装配下设置服务必须带上 aria2 版本端口。

    该接线一旦在 bootstrap 中丢失，/settings/aria2/test 会在生产返回 500，
    而普通单测全部用 monkeypatch 替身，无法暴露漏装配。
    """
    settings = Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=True,
    )

    app = create_app(settings=settings)

    assert app.state.settings_service.aria2_version is not None


def test_machine_stats_admin_only_and_fields(client: TestClient, settings) -> None:
    # 未登录 401。
    assert client.get("/api/v2/stats/machine").status_code == 401

    create_admin(client)
    login(client)
    create_user(client)
    login(client, "user", OTHER_PASSWORD)
    # 普通用户 403。
    assert client.get("/api/v2/stats/machine").status_code == 403

    login(client)
    body = client.get("/api/v2/stats/machine").json()
    assert body["total_bytes"] > 0
    assert body["free_bytes"] >= 0
    assert body["download_used_bytes"] >= 0
    assert body["system_used_bytes"] >= 0
    assert body["used_bytes"] == body["download_used_bytes"] + body["system_used_bytes"]


class _RecordingVersionPort:
    """记录探测参数的连接测试替身（A4/A8）。"""

    def __init__(self, outcome: tuple[str, list[str]] | Exception) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, str | None]] = []

    async def version(
        self, *, url: str | None = None, secret: str | None = None
    ) -> tuple[str, list[str]]:
        self.calls.append({"url": url, "secret": secret})
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_aria2_version_endpoint_is_read_only_probe(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A4：GET /settings/aria2/version 只读探测当前配置，管理员会话专用。"""
    port = _RecordingVersionPort(("1.37.0", ["HTTPS"]))
    monkeypatch.setattr(app.state.settings_service, "aria2_version", port)

    assert client.get("/api/v2/settings/aria2/version").status_code == 401
    create_admin(client)
    login(client)
    create_user(client)
    login(client, "user", OTHER_PASSWORD)
    assert client.get("/api/v2/settings/aria2/version").status_code == 403

    login(client)
    response = client.get("/api/v2/settings/aria2/version")
    assert response.status_code == 200
    assert response.json() == {"connected": True, "version": "1.37.0", "features": ["HTTPS"], "reason": None}
    assert port.calls == [{"url": None, "secret": None}]

    failure = client.get("/api/v2/settings/aria2/version")  # 限流前的成功探测已消耗 1 次
    assert failure.status_code in {200, 429}


def test_aria2_test_with_form_values_probes_without_saving(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A8：表单值优先测试且不落库；掩码密钥复用已存密钥。"""
    create_admin(client)
    login(client)
    saved_secret = "saved-rpc-secret-for-mask-reuse"  # noqa: S105  # 测试夹具密钥
    assert client.patch("/api/v2/settings", json={"aria2_rpc_secret": saved_secret}).status_code == 200
    port = _RecordingVersionPort(("1.37.0", []))
    monkeypatch.setattr(app.state.settings_service, "aria2_version", port)
    before = client.get("/api/v2/settings").json()
    assert before["aria2_rpc_secret"] == SECRET_MASK  # 读取面只回掩码，不回原文

    probed = client.post(
        "/api/v2/settings/aria2/test",
        json={"aria2_rpc_url": "http://candidate:6800/jsonrpc", "aria2_rpc_secret": "form-secret"},
    )
    assert probed.status_code == 200
    assert probed.json()["connected"] is True
    assert port.calls == [
        {"url": "http://candidate:6800/jsonrpc", "secret": "form-secret"}
    ]

    masked = client.post(
        "/api/v2/settings/aria2/test",
        json={"aria2_rpc_url": "http://masked:6800/jsonrpc", "aria2_rpc_secret": SECRET_MASK},
    )
    assert masked.status_code == 200
    assert port.calls[-1]["url"] == "http://masked:6800/jsonrpc"
    assert port.calls[-1]["secret"] == saved_secret  # 掩码 = 复用已存密钥探测

    # 未保存：设置读取仍是旧值，密钥仍只以掩码出现。
    after = client.get("/api/v2/settings").json()
    assert after["aria2_rpc_url"] == before["aria2_rpc_url"]
    assert after["aria2_rpc_secret"] == SECRET_MASK


def test_aria2_test_rejects_invalid_form_url_with_422(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    monkeypatch.setattr(
        client.app.state.settings_service,
        "aria2_version",
        _RecordingVersionPort(("1.37.0", [])),
    )
    response = client.post(
        "/api/v2/settings/aria2/test",
        json={"aria2_rpc_url": "ftp://bad-scheme/jsonrpc"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


def test_aria2_test_without_body_still_probes_saved_config(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    port = _RecordingVersionPort(("1.37.0", []))
    monkeypatch.setattr(app.state.settings_service, "aria2_version", port)
    response = client.post("/api/v2/settings/aria2/test")
    assert response.status_code == 200
    assert port.calls == [{"url": None, "secret": None}]


def test_aria2_test_with_unchanged_form_url_reuses_saved_config(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表单值与已存配置一致时不构造新的 SystemSettings，直接用已存值探测。"""
    create_admin(client)
    login(client)
    saved_url = client.get("/api/v2/settings").json()["aria2_rpc_url"]
    port = _RecordingVersionPort(("1.37.0", []))
    monkeypatch.setattr(app.state.settings_service, "aria2_version", port)

    response = client.post("/api/v2/settings/aria2/test", json={"aria2_rpc_url": saved_url})

    assert response.status_code == 200
    assert response.json()["reason"] is None
    assert port.calls[-1]["url"] == saved_url


@pytest.mark.parametrize(
    "outcome,expected_connected,expected_reason",
    [
        (DomainError(ErrorCode.INVALID_CREDENTIALS, "aria2 拒绝了 RPC Secret"), False, "unauthorized"),
        (DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "aria2 连接失败"), False, "unreachable"),
        (TimeoutError("timed out"), False, "unreachable"),
        (OSError("network unreachable"), False, "unreachable"),
        (("1.37.0", ["HTTPS"]), True, None),
    ],
)
def test_aria2_endpoints_report_reason_for_rejected_secret_unreachable_and_success(
    app: FastAPI,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    outcome: tuple[str, list[str]] | Exception,
    expected_connected: bool,
    expected_reason: str | None,
) -> None:
    """R6：/settings/aria2/test 与 /settings/aria2/version 的 reason 同步三态。"""
    create_admin(client)
    login(client)
    monkeypatch.setattr(app.state.settings_service, "aria2_version", _FakeVersionPort(outcome))

    posted = client.post("/api/v2/settings/aria2/test")
    fetched = client.get("/api/v2/settings/aria2/version")

    for response in (posted, fetched):
        assert response.status_code == 200
        body = response.json()
        assert body["connected"] is expected_connected
        assert body["reason"] == expected_reason
        assert body["version"] == ("1.37.0" if expected_connected else None)


@pytest.mark.parametrize(
    "outcome,expected_reason",
    [
        (DomainError(ErrorCode.INVALID_CREDENTIALS, "aria2 拒绝了 RPC Secret"), "unauthorized"),
        (TimeoutError("timed out"), "unreachable"),
        (OSError("network unreachable"), "unreachable"),
    ],
)
def test_aria2_test_with_form_values_maps_reason_from_port_failure(
    app: FastAPI,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    outcome: tuple[str, list[str]] | Exception,
    expected_reason: str | None,
) -> None:
    """R6：表单值路径（第二处 except）同样按 error.code 分流 reason。"""
    create_admin(client)
    login(client)
    monkeypatch.setattr(app.state.settings_service, "aria2_version", _RecordingVersionPort(outcome))

    response = client.post(
        "/api/v2/settings/aria2/test",
        json={"aria2_rpc_url": "http://candidate:6800/jsonrpc", "aria2_rpc_secret": "form-secret"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "connected": False,
        "version": None,
        "features": [],
        "reason": expected_reason,
    }
