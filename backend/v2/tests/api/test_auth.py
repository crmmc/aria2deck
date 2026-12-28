from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response as FastAPIResponse
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from aria2deck.application.accounts.service import AccountService
from aria2deck.bootstrap import create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from tests.api.conftest import (
    OTHER_PASSWORD,
    PASSWORD,
    THIRD_PASSWORD,
    create_admin,
    create_user,
    login,
    portal_client,
    set_user_status,
)

COOKIE = "aria2deck_v2_session"


@pytest.mark.parametrize("scheme,expected_secure", [("http", False), ("https", True)])
def test_session_cookie_secure_matches_actual_transport(
    scheme: str, expected_secure: bool
) -> None:
    from aria2deck.api.accounts import _set_session_cookie

    app = FastAPI()
    app.state.cookie_secure = True
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": scheme,
            "method": "GET",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
            "app": app,
        }
    )
    response = FastAPIResponse()
    _set_session_cookie(
        request,
        response,
        SimpleNamespace(session_ttl_seconds=60),
        "test-session",
    )
    assert ("Secure" in response.headers["set-cookie"]) is expected_secure


def test_first_admin_login_me_and_logout(client: TestClient) -> None:
    created = create_admin(client)
    assert created["is_admin"] is True
    assert created["quota_bytes"] == 100 * 1024**3
    assert client.post(
        "/api/v2/users",
        json={"username": "other", "password": OTHER_PASSWORD, "is_admin": True},
    ).status_code == 401

    wrong = client.post(
        "/api/v2/auth/login", json={"username": "admin", "password": OTHER_PASSWORD}
    )
    assert wrong.status_code == 401
    assert wrong.json() == {
        "error": {"code": "unauthenticated", "message": "用户名或密码错误"}
    }

    response = client.post(
        "/api/v2/auth/login", json={"username": "ADMIN", "password": PASSWORD}
    )
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]
    assert client.get("/api/v2/auth/me").json()["username"] == "admin"
    assert client.post("/api/v2/auth/logout").json() == {"ok": True}
    assert client.get("/api/v2/auth/me").status_code == 401
    assert client.post("/api/v2/auth/logout").status_code == 401


def test_portal_client_applies_cookie_expiry(client: TestClient) -> None:
    create_admin(client)
    portal = portal_client(client)
    login(portal)
    assert portal.cookies.get(COOKIE) is not None
    assert portal.post("/api/v2/auth/logout").status_code == 200
    assert portal.cookies.get(COOKIE) is None
    assert portal.get("/api/v2/auth/me").status_code == 401


def test_invalid_bearer_never_falls_back_to_valid_cookie(client: TestClient) -> None:
    create_admin(client)
    login(client)
    for authorization in ("Bearer invalid", "Basic abc", "Bearer"):
        response = client.get(
            "/api/v2/auth/me", headers={"Authorization": authorization}
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"


def test_new_login_revokes_previous_session(client: TestClient) -> None:
    create_admin(client)
    first = login(client)
    second = login(client)
    client.cookies.clear()
    client.cookies.set(COOKIE, first)
    assert client.get("/api/v2/auth/me").status_code == 401
    client.cookies.clear()
    client.cookies.set(COOKIE, second)
    assert client.get("/api/v2/auth/me").status_code == 200


def test_change_password_rotates_password_and_all_sessions(client: TestClient) -> None:
    create_admin(client)
    old_session = login(client)
    assert client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    ).status_code == 401
    response = client.post(
        "/api/v2/auth/password",
        json={"old_password": PASSWORD, "new_password": OTHER_PASSWORD},
    )
    assert response.status_code == 200
    new_session = response.cookies[COOKIE]
    client.cookies.clear()
    client.cookies.set(COOKIE, old_session)
    assert client.get("/api/v2/auth/me").status_code == 401
    client.cookies.clear()
    client.cookies.set(COOKIE, new_session)
    assert client.get("/api/v2/auth/me").status_code == 200
    client.cookies.clear()
    assert client.post(
        "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
    ).status_code == 401
    login(client, password=OTHER_PASSWORD)


def test_initial_password_can_be_changed_without_old_password(client: TestClient) -> None:
    response = client.post(
        "/api/v2/users",
        json={
            "username": "admin",
            "password": PASSWORD,
            "is_admin": True,
            "is_initial_password": True,
        },
    )
    assert response.status_code == 201
    login(client)
    changed = client.post(
        "/api/v2/auth/password", json={"new_password": OTHER_PASSWORD}
    )
    assert changed.status_code == 200
    assert client.get("/api/v2/auth/me").json()["is_initial_password"] is False


def test_expired_session_is_rejected(client: TestClient, settings: Settings) -> None:
    create_admin(client)
    login(client)

    async def expire() -> None:
        database = SQLiteDatabase(settings.database_path)
        async with database.connection() as connection:
            await connection.execute(text("UPDATE sessions SET expires_at_ms = created_at_ms + 1"))
            await connection.commit()
        await database.close()

    asyncio.run(expire())
    assert client.get("/api/v2/auth/me").status_code == 401


async def test_concurrent_first_user_creation_has_one_admin(app: FastAPI, settings: Settings) -> None:
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *(
                    client.post(
                        "/api/v2/users",
                        json={
                            "username": f"admin-{index}",
                            "password": PASSWORD,
                            "is_admin": True,
                        },
                    )
                    for index in range(6)
                )
            )
    assert [response.status_code for response in responses].count(201) == 1
    assert all(
        response.status_code in {201, 401, 409} for response in responses
    )
    database = SQLiteDatabase(settings.database_path)
    async with database.connection() as connection:
        count = (await connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one()
        admins = (
            await connection.execute(text("SELECT COUNT(*) FROM users WHERE is_admin = 1"))
        ).scalar_one()
    await database.close()
    assert (count, admins) == (1, 1)


def test_concurrent_password_changes_have_one_winning_generation(client: TestClient) -> None:
    create_admin(client)
    login(client)
    old_cookie = client.cookies.get(COOKIE)

    async def change_passwords() -> list[Response]:
        transport = ASGITransport(app=client.app)
        async with AsyncClient(transport=transport, base_url="http://test") as async_client:
            async_client.cookies.set(COOKIE, old_cookie)
            return list(
                await asyncio.gather(
                    async_client.post(
                        "/api/v2/auth/password",
                        json={"old_password": PASSWORD, "new_password": OTHER_PASSWORD},
                    ),
                    async_client.post(
                        "/api/v2/auth/password",
                        json={"old_password": PASSWORD, "new_password": THIRD_PASSWORD},
                    ),
                )
            )

    if client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    responses = client.portal.call(change_passwords)
    assert [response.status_code for response in responses].count(200) == 1
    assert [response.status_code for response in responses].count(200) + [
        response.status_code in {401, 409} for response in responses
    ].count(True) == 2


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"username": "admin", "password": "bad", "is_admin": True}, 422),
        ({"username": "admin", "password": PASSWORD, "is_admin": False}, 403),
        ({"username": "admin", "password": PASSWORD, "is_admin": True, "extra": 1}, 422),
    ],
)
def test_first_user_input_boundaries(
    client: TestClient, payload: dict[str, object], expected: int
) -> None:
    assert client.post("/api/v2/users", json=payload).status_code == expected


def test_duplicate_username_is_conflict_without_partial_user(client: TestClient) -> None:
    create_admin(client)
    login(client)
    duplicate = client.post(
        "/api/v2/users", json={"username": "ADMIN", "password": OTHER_PASSWORD}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "duplicate_resource"
    assert client.get("/api/v2/users").json()["total"] == 1


def test_user_fixture_helper_creates_regular_user(client: TestClient) -> None:
    create_admin(client)
    login(client)
    created = create_user(client)
    assert created["is_admin"] is False


def test_production_session_cookie_is_secure(tmp_path: Path) -> None:
    settings = Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=False,
        credential_pepper="pepper-" + "p" * 32,
        initial_admin_password=INITIAL_ADMIN_PASSWORD,
    )
    with TestClient(create_app(settings=settings), base_url="https://test") as client:
        response = client.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": initial_admin_hash(INITIAL_ADMIN_PASSWORD)},
        )

    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]



INITIAL_ADMIN_PASSWORD = "test-initial-admin-32-characters"  # noqa: S105  # 本地测试凭证


def initial_admin_hash(password: str, username: str = "admin") -> str:
    # 脚本/UI 客户端共同形态：盐 = sha256(username.strip().lower()) 的 hex ASCII 字节。
    salt = hashlib.sha256(username.strip().lower().encode()).hexdigest().encode("ascii")
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 10000).hex()


def production_settings(tmp_path: Path, initial_password: str | None) -> Settings:
    return Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=False,
        credential_pepper="pepper-" + "p" * 32,
        initial_admin_password=initial_password,
    )


def test_lifespan_creates_initial_admin_once_and_allows_restart_without_password(
    tmp_path: Path,
) -> None:
    settings = production_settings(tmp_path, INITIAL_ADMIN_PASSWORD)
    with TestClient(create_app(settings=settings)) as client:
        response = client.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": initial_admin_hash(INITIAL_ADMIN_PASSWORD)},
        )
        assert response.status_code == 200
        assert response.json()["is_admin"] is True
        assert response.json()["is_initial_password"] is True

    restarted = replace(settings, initial_admin_password=None)
    with TestClient(create_app(settings=restarted), base_url="https://test") as client:
        response = client.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": initial_admin_hash(INITIAL_ADMIN_PASSWORD)},
        )
        assert response.status_code == 200
        assert client.get("/api/v2/users").json()["total"] == 1


def test_initial_admin_login_accepts_ui_normalized_username_derivation(
    tmp_path: Path,
) -> None:
    # 回归（跨端哈希形态分叉）：UI 客户端按 username.strip().lower() 派生 wire，
    # 用户名输入含大小写/空白时也必须与 ensure_initial_admin 的存储派生同形可登录。
    settings = production_settings(tmp_path, INITIAL_ADMIN_PASSWORD)
    with TestClient(create_app(settings=settings)) as client:
        response = client.post(
            "/api/v2/auth/login",
            json={
                "username": " Admin ",
                "password": initial_admin_hash(INITIAL_ADMIN_PASSWORD, " adMIN "),
            },
        )
        assert response.status_code == 200
        assert response.json()["is_initial_password"] is True


def test_production_lifespan_rejects_missing_initial_password_for_empty_database(
    tmp_path: Path,
) -> None:
    with pytest.raises(DomainError) as caught:
        with TestClient(create_app(settings=production_settings(tmp_path, None))):
            pass
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID


@pytest.mark.parametrize("debug", [True, False])
def test_lifespan_rejects_short_initial_password(tmp_path: Path, debug: bool) -> None:
    settings = replace(production_settings(tmp_path, "short"), debug=debug)
    with pytest.raises(DomainError) as caught:
        with TestClient(create_app(settings=settings)):
            pass
    assert caught.value.code is ErrorCode.CONFIGURATION_INVALID



def test_login_rate_limit_returns_uniform_429_and_retry_after(client: TestClient) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 2}
    ).status_code == 200
    client.cookies.clear()

    first = client.post(
        "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
    )
    second = client.post(
        "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["Retry-After"] == "300"
    assert second.json() == {
        "error": {"code": "rate_limited", "message": "请求过于频繁，请稍后重试"}
    }


def _recording_verify_password(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """间谍记录每次密码哈希校验的 stored 参数，用于断言限流后不再消耗慢哈希。"""
    calls: list[str] = []
    original = app.state.account_service.credentials.verify_password

    def recording(password_hash: str, stored: str) -> bool:
        calls.append(stored)
        return original(password_hash, stored)

    monkeypatch.setattr(app.state.account_service.credentials, "verify_password", recording)
    return calls


def _recording_change_password(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """包装真实改密服务并记录调用，业务密码写入与会话轮换仍由原实现执行。"""
    calls: list[str] = []
    original = app.state.account_service.change_password

    async def recording(*args: object, **kwargs: object) -> str:
        calls.append("change_password")
        return await original(*args, **kwargs)

    monkeypatch.setattr(app.state.account_service, "change_password", recording)
    return calls


def test_password_change_rate_limit_counts_success_and_failure_then_skips_service_and_hash(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 2}
    ).status_code == 200
    service_calls = _recording_change_password(app, monkeypatch)
    verify_calls = _recording_verify_password(app, monkeypatch)

    failure = client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    success = client.post(
        "/api/v2/auth/password",
        json={"old_password": PASSWORD, "new_password": OTHER_PASSWORD},
    )
    assert failure.status_code == 401
    assert success.status_code == 200
    assert len(service_calls) == 2
    assert len(verify_calls) == 2

    blocked = client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "300"
    assert blocked.json() == {
        "error": {"code": "rate_limited", "message": "请求过于频繁，请稍后重试"}
    }
    assert len(service_calls) == 2, "第 N+1 次请求不得进入改密服务"
    assert len(verify_calls) == 2, "第 N+1 次请求不得执行旧密码慢哈希校验"
    assert client.get("/api/v2/auth/me").status_code == 200  # 普通已登录桶未被改密桶耗尽


def test_password_change_rate_limit_shares_user_bucket_across_ips_and_isolates_users(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    admin_session = login(client)
    create_user(client, username="user", password=THIRD_PASSWORD)
    user_client = portal_client(client, client=("192.0.2.20", 56_000))
    login(user_client, username="user", password=THIRD_PASSWORD)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 1}
    ).status_code == 200
    service_calls = _recording_change_password(app, monkeypatch)
    verify_calls = _recording_verify_password(app, monkeypatch)

    first = portal_client(client, client=("192.0.2.1", 56_001))
    first.cookies.set(COOKIE, admin_session)
    assert first.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    ).status_code == 401

    second_ip = portal_client(client, client=("198.51.100.1", 56_002))
    second_ip.cookies.set(COOKIE, admin_session)
    blocked = second_ip.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert blocked.status_code == 429
    assert len(service_calls) == 1
    assert len(verify_calls) == 1

    other_user = user_client.post(
        "/api/v2/auth/password",
        json={"old_password": PASSWORD, "new_password": OTHER_PASSWORD},
    )
    assert other_user.status_code == 401, "另一用户仍有自己的完整改密额度"
    assert len(service_calls) == 2
    assert len(verify_calls) == 2


def test_password_change_rate_limit_counts_initial_password_branch(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.post(
        "/api/v2/users",
        json={
            "username": "admin",
            "password": PASSWORD,
            "is_admin": True,
            "is_initial_password": True,
        },
    ).status_code == 201
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 1}
    ).status_code == 200
    service_calls = _recording_change_password(app, monkeypatch)
    verify_calls = _recording_verify_password(app, monkeypatch)

    changed = client.post(
        "/api/v2/auth/password", json={"new_password": OTHER_PASSWORD}
    )
    assert changed.status_code == 200
    assert len(service_calls) == 1
    assert len(verify_calls) == 0, "初始密码免旧密码分支本身不校验旧密码"

    blocked = client.post(
        "/api/v2/auth/password", json={"new_password": THIRD_PASSWORD}
    )
    assert blocked.status_code == 429
    assert blocked.json() == {
        "error": {"code": "rate_limited", "message": "请求过于频繁，请稍后重试"}
    }
    assert len(service_calls) == 1, "初始密码分支已计数，后续请求不能绕过限流进入服务"
    assert len(verify_calls) == 0


def test_password_change_rate_limit_reads_lower_setting_and_resets_after_window(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ms = 1_000_000
    monkeypatch.setattr(app.state.rate_limiter, "clock_ms", lambda: now_ms)
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 3}
    ).status_code == 200
    service_calls = _recording_change_password(app, monkeypatch)
    verify_calls = _recording_verify_password(app, monkeypatch)

    assert client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    ).status_code == 401
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 1}
    ).status_code == 200

    blocked = client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "300"
    assert blocked.json() == {
        "error": {"code": "rate_limited", "message": "请求过于频繁，请稍后重试"}
    }
    assert len(service_calls) == 1
    assert len(verify_calls) == 1

    now_ms += 299_999
    boundary = client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert boundary.status_code == 429
    assert boundary.headers["Retry-After"] == "1"
    assert len(service_calls) == 1
    assert len(verify_calls) == 1

    now_ms += 1
    reopened = client.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert reopened.status_code == 401
    assert len(service_calls) == 2
    assert len(verify_calls) == 2


def test_login_account_bucket_blocks_cross_ip_after_double_limit_and_skips_hash(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 2}  # 账号额度 2N = 4
    ).status_code == 200
    client.cookies.clear()
    verify_calls = _recording_verify_password(app, monkeypatch)
    limiter = app.state.rate_limiter

    for index in range(4):
        attempt = portal_client(client, client=(f"192.0.2.{index + 1}", 51_000 + index))
        response = attempt.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": OTHER_PASSWORD},
        )
        assert response.status_code == 401
        assert limiter.login_account_failure_count("admin") == index + 1

    # 第 5 次换一个从未用过的 IP：IP 桶能过，但账号桶达 2N 必须在哈希前拒绝。
    blocked = portal_client(client, client=("198.51.100.1", 52_000)).post(
        "/api/v2/auth/login",
        json={"username": " ADMIN ", "password": PASSWORD},
    )
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "300"
    assert blocked.json() == {
        "error": {"code": "rate_limited", "message": "请求过于频繁，请稍后重试"}
    }
    assert len(verify_calls) == 4, f"verify_password 调用次数为 {len(verify_calls)}，期望 4"
    assert limiter.login_account_failure_count("admin") == 4


def test_login_account_bucket_success_neither_counts_nor_clears_failures(
    client: TestClient, app: FastAPI
) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 2}  # 账号额度 2N = 4
    ).status_code == 200
    client.cookies.clear()
    limiter = app.state.rate_limiter

    for index in range(3):  # 2N - 1 次失败
        failure = portal_client(client, client=(f"192.0.2.{index + 1}", 53_000 + index))
        assert failure.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": OTHER_PASSWORD},
        ).status_code == 401

    success = portal_client(client, client=("192.0.2.10", 53_010)).post(
        "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
    )
    assert success.status_code == 200
    assert limiter.login_account_failure_count("admin") == 3  # 成功不递增也不清零

    extra_failure = portal_client(client, client=("192.0.2.11", 53_011)).post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": OTHER_PASSWORD},
    )
    assert extra_failure.status_code == 401
    assert limiter.login_account_failure_count("admin") == 4

    blocked = portal_client(client, client=("192.0.2.12", 53_012)).post(
        "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
    )
    assert blocked.status_code == 429  # 达上限后正确密码也不能绕过当前窗口
    assert blocked.headers["Retry-After"] == "300"
    assert limiter.login_account_failure_count("admin") == 4


def test_login_account_bucket_blocks_on_missing_wrong_frozen_locked_without_disclosure(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    create_admin(client)
    login(client)
    limiter = app.state.rate_limiter
    user = create_user(client)
    user_id = int(user["id"])

    def attempt(ip: str, port: int, username: str, password: str) -> Response:
        return portal_client(client, client=(ip, port)).post(
            "/api/v2/auth/login", json={"username": username, "password": password}
        )

    missing = attempt("192.0.2.21", 55_001, "ghost", OTHER_PASSWORD)
    assert missing.status_code == 401
    assert limiter.login_account_failure_count("ghost") == 1
    assert limiter.login_account_failure_count("user") == 0

    wrong = attempt("192.0.2.22", 55_002, "user", THIRD_PASSWORD)
    assert wrong.status_code == 401
    assert wrong.text == missing.text  # 密码错误与用户不存在的响应不可区分
    assert limiter.login_account_failure_count("user") == 1

    assert client.patch(f"/api/v2/users/{user_id}", json={"status": "frozen"}).status_code == 200
    frozen_wrong = attempt("192.0.2.23", 55_003, "user", THIRD_PASSWORD)
    assert frozen_wrong.status_code == 401
    assert frozen_wrong.text == missing.text
    assert limiter.login_account_failure_count("user") == 2
    frozen_right = attempt("192.0.2.24", 55_004, "user", OTHER_PASSWORD)
    assert frozen_right.status_code == 403
    assert frozen_right.json()["error"]["code"] == "account_frozen"
    assert limiter.login_account_failure_count("user") == 3

    set_user_status(settings, user_id, "locked")
    locked_wrong = attempt("192.0.2.25", 55_005, "user", THIRD_PASSWORD)
    assert locked_wrong.status_code == 401
    assert locked_wrong.text == missing.text
    assert limiter.login_account_failure_count("user") == 4
    locked_right = attempt("192.0.2.26", 55_006, "user", OTHER_PASSWORD)
    assert locked_right.status_code == 403
    assert locked_right.json()["error"]["code"] == "account_locked"
    assert limiter.login_account_failure_count("user") == 5
    assert limiter.login_account_failure_count("admin") == 0


def test_login_account_bucket_warning_only_contains_bucket_type_and_hit_time(
    client: TestClient, app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"account_security_rate_limit": 1}  # 账号额度 2N = 2
    ).status_code == 200
    client.cookies.clear()

    for index in range(2):
        attempt = portal_client(client, client=(f"192.0.2.{index + 1}", 54_000 + index))
        assert attempt.post(
            "/api/v2/auth/login",
            json={"username": "Admin", "password": OTHER_PASSWORD},
        ).status_code == 401

    with caplog.at_level(
        logging.WARNING, logger="aria2deck.application.settings.rate_limit"
    ):
        blocked = portal_client(client, client=("192.0.2.9", 54_009)).post(
            "/api/v2/auth/login",
            json={"username": " Admin ", "password": OTHER_PASSWORD},
        )
    assert blocked.status_code == 429

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "aria2deck.application.settings.rate_limit"
        and record.levelno == logging.WARNING
    ]
    assert len(messages) == 1
    assert re.fullmatch(r"登录限流触发 bucket=login-user hit_at_ms=\d+", messages[0])
    assert "admin" not in messages[0].casefold()
    assert OTHER_PASSWORD not in messages[0]
    assert "192.0.2" not in messages[0]
    assert app.state.rate_limiter.login_account_failure_count("admin") == 2


def test_authenticated_api_rate_limit_shares_one_bucket_across_endpoints(
    client: TestClient,
) -> None:
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"authenticated_api_rate_limit": 2}
    ).status_code == 200

    assert client.get("/api/v2/auth/me").status_code == 200
    limited = client.get("/api/v2/users")
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert client.get("/api/v2/public/site-info").status_code == 200


@pytest.mark.parametrize("credential", ["cookie", "bearer"])
def test_invalid_credentials_are_rate_limited_per_ip_with_read_only_queries(
    client: TestClient, app: FastAPI, credential: str
) -> None:
    """无效 Cookie / Bearer 先查库识别再按来源 IP 计入认证失败桶：前 3 次 401、第 4 次 429。

    失败桶不免除数据库读取（查过才知道凭证无效），四次请求都各发一次只读 SELECT，
    全程零 BEGIN IMMEDIATE。
    """
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 3}
    ).status_code == 200
    # 匿名来源用独立 IP，与建库的管理员请求隔开。
    anon = portal_client(client, client=("anon-invalid-credential", 50001))
    engine = app.state.account_service.uow_factory().database.engine.sync_engine
    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    responses: list[Response] = []
    statements_per_request: list[int] = []
    event.listen(engine, "before_cursor_execute", listener)
    try:
        for _ in range(4):
            forged = secrets.token_urlsafe(32)
            header = (
                {"Cookie": f"{COOKIE}={forged}"}
                if credential == "cookie"
                else {"Authorization": f"Bearer {forged}"}
            )
            responses.append(anon.get("/api/v2/auth/me", headers=header))
            statements_per_request.append(len(statements))
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert (
        [response.status_code for response in responses],
        [response.headers.get("Retry-After") for response in responses],
    ) == ([401, 401, 401, 429], [None, None, None, "60"])
    per_request = [
        after - before
        for before, after in zip([0, *statements_per_request[:-1]], statements_per_request, strict=True)
    ]
    assert per_request[0] > 0 and per_request == [per_request[0]] * 4
    assert all(
        sql.strip().upper().startswith(
            ("SELECT", "PRAGMA QUERY_ONLY", "BEGIN DEFERRED", "ROLLBACK")
        )
        for sql in statements
    )


def test_authenticated_requests_do_not_consume_the_public_ip_bucket(client: TestClient) -> None:
    """有效 Cookie 只消耗用户额度：同 IP 匿名公开请求的额度不受已登录请求影响。"""
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 1}
    ).status_code == 200
    anon = portal_client(client)  # 与 client 同 IP，无 Cookie

    assert client.get("/api/v2/auth/me").status_code == 200
    assert anon.get("/api/v2/public/site-info").status_code == 200
    assert anon.get("/api/v2/public/site-info").status_code == 429
    assert client.get("/api/v2/auth/me").status_code == 200


def test_users_behind_one_nat_are_limited_per_user_not_per_ip(client: TestClient) -> None:
    """同 IP 两个用户各自按用户桶限流；公共桶或认证失败桶耗尽都不影响有效会话。"""
    create_admin(client)
    admin = portal_client(client, client=("admin-ip", 50002))
    login(admin)
    assert admin.request(
        "PATCH", "/api/v2/settings", json={"public_api_rate_limit": 1}
    ).status_code == 200
    create_user(admin, "alice")
    create_user(admin, "bob", password=THIRD_PASSWORD)
    alice = portal_client(client)  # 两个用户共用 client 的来源 IP
    bob = portal_client(client)
    login(alice, "alice", OTHER_PASSWORD)
    login(bob, "bob", THIRD_PASSWORD)
    anon = portal_client(client)

    assert alice.get("/api/v2/auth/me").status_code == 200
    assert bob.get("/api/v2/auth/me").status_code == 200
    assert anon.get("/api/v2/public/site-info").status_code == 200
    assert anon.get("/api/v2/public/site-info").status_code == 429
    forged = {"Cookie": f"{COOKIE}={secrets.token_urlsafe(32)}"}
    codes = [anon.get("/api/v2/auth/me", headers=forged).status_code for _ in range(4)]
    assert codes == [401, 429, 429, 429]  # 失败桶上限沿用 public_api_rate_limit = 1
    assert alice.get("/api/v2/auth/me").status_code == 200
    assert bob.get("/api/v2/auth/me").status_code == 200


def test_multi_tab_and_api_token_share_only_the_user_bucket(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """同一用户多标签页与 API Token 共用用户桶：超限返回 429 与 Retry-After，不消耗公共桶。"""
    from tests.api.test_download_links import _api_token

    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings",
        json={"authenticated_api_rate_limit": 3, "public_api_rate_limit": 1},
    ).status_code == 200
    user = create_user(client, "multi")
    raw_token = _api_token(app, settings, int(user["id"]))
    session = login(client, "multi", OTHER_PASSWORD)
    second_tab = portal_client(client)
    second_tab.cookies.set(COOKIE, session)
    anon = portal_client(client)

    responses = [
        client.get("/api/v2/auth/me"),
        second_tab.get("/api/v2/auth/me"),
        client.get("/api/v2/auth/me", headers={"Authorization": f"Bearer {raw_token}"}),
        client.get("/api/v2/auth/me"),
    ]

    assert [response.status_code for response in responses] == [200, 200, 200, 429]
    assert responses[3].headers["Retry-After"] == "60"
    assert anon.get("/api/v2/public/site-info").status_code == 200


def test_malformed_bearer_counts_only_toward_the_auth_failure_bucket(
    client: TestClient,
) -> None:
    """格式错误的 Authorization 头按认证失败桶计数，不消耗同 IP 的匿名公开额度。"""
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 2}
    ).status_code == 200
    anon = portal_client(client)

    codes = [
        anon.get("/api/v2/auth/me", headers={"Authorization": "Basic abc"}).status_code
        for _ in range(3)
    ]
    assert codes == [401, 401, 429]
    assert [anon.get("/api/v2/public/site-info").status_code for _ in range(3)] == [200, 200, 429]


def test_valid_session_reads_without_write_lock(
    client: TestClient, settings: Settings
) -> None:
    """R2：另一连接持住写锁不放，带有效 Cookie 的只读请求仍在 1 秒内返回 200。"""
    create_admin(client)
    login(client)
    hold = threading.Event()
    release = threading.Event()

    def hold_write_lock() -> None:
        connection = sqlite3.connect(settings.database_path, timeout=30, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        hold.set()
        release.wait(10)
        connection.execute("ROLLBACK")
        connection.close()

    thread = threading.Thread(target=hold_write_lock, daemon=True)
    thread.start()
    try:
        assert hold.wait(10), "未能取得写锁"
        started = time.perf_counter()
        response = client.get("/api/v2/auth/me")
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        release.set()
        thread.join(timeout=10)
    assert response.status_code == 200, response.text
    assert elapsed_ms < 1000, f"持写锁期间 /auth/me 耗时 {elapsed_ms:.0f} ms"


def test_logout_immediately_invalidates_cookie(client: TestClient) -> None:
    """R3：退出登录是已提交的 revoke_session UPDATE，读连接立即看到，旧 Cookie 马上 401。"""
    create_admin(client)
    old_session = login(client)
    assert client.post("/api/v2/auth/logout").status_code == 200
    client.cookies.clear()
    client.cookies.set(COOKIE, old_session)
    assert client.get("/api/v2/auth/me").status_code == 401


def test_frozen_user_api_token_is_rejected_after_read_session_change(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """API Token 改走读连接后仍按用户状态拒绝：冻结前 200、冻结后 401。"""
    from tests.api.test_download_links import _api_token

    create_admin(client)
    login(client)
    user = create_user(client, "token-user")
    user_id = int(user["id"])
    raw_token = _api_token(app, settings, user_id)
    assert client.get(
        "/api/v2/auth/me", headers={"Authorization": f"Bearer {raw_token}"}
    ).status_code == 200
    assert client.patch(f"/api/v2/users/{user_id}", json={"status": "frozen"}).status_code == 200

    client.cookies.clear()
    response = client.get("/api/v2/auth/me", headers={"Authorization": f"Bearer {raw_token}"})
    assert response.status_code == 401


def test_frozen_and_locked_logins_return_403_only_with_the_correct_password(
    client: TestClient, settings: Settings
) -> None:
    create_admin(client)
    login(client)
    user = create_user(client)
    user_id = int(user["id"])

    missing = client.post(
        "/api/v2/auth/login",
        json={"username": "no_such_user_zz", "password": THIRD_PASSWORD},
    )
    assert missing.status_code == 401

    assert client.patch(
        f"/api/v2/users/{user_id}", json={"status": "frozen"}
    ).status_code == 200
    for candidate in (THIRD_PASSWORD, "11" * 32):
        frozen = client.post(
            "/api/v2/auth/login", json={"username": "user", "password": candidate}
        )
        assert frozen.status_code == 401
        assert frozen.text == missing.text
    frozen_right = client.post(
        "/api/v2/auth/login", json={"username": "user", "password": OTHER_PASSWORD}
    )
    assert frozen_right.status_code == 403
    assert frozen_right.json() == {
        "error": {
            "code": "account_frozen",
            "message": "该用户已冻结，详情请联系管理员",
        }
    }

    set_user_status(settings, user_id, "locked")
    for candidate in (THIRD_PASSWORD, "00" * 32):
        locked = client.post(
            "/api/v2/auth/login", json={"username": "user", "password": candidate}
        )
        assert locked.status_code == 401
        assert locked.text == missing.text
    locked_right = client.post(
        "/api/v2/auth/login", json={"username": "user", "password": OTHER_PASSWORD}
    )
    assert locked_right.status_code == 403
    assert locked_right.json() == {
        "error": {
            "code": "account_locked",
            "message": "该用户已锁定，请联系管理员轮换新的密码",
        }
    }


def test_login_password_hash_runs_outside_the_write_transaction(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1：verify_password 不在 BEGIN IMMEDIATE 写事务窗口内，写事务自身 ≤ 10 ms。"""
    create_admin(client)
    service = app.state.account_service
    verify_calls = _record_password_hashing(monkeypatch, service)
    with _write_transaction_windows(
        service.uow_factory().database.engine.sync_engine
    ) as (begin_times, windows):
        response = client.post(
            "/api/v2/auth/login", json={"username": "admin", "password": PASSWORD}
        )

    assert response.status_code == 200, response.text
    assert begin_times and len(windows) == len(begin_times), (begin_times, windows)
    _assert_outside_write_transactions(verify_calls, windows)
    max_window_ms = max((end - start) * 1000 for start, end in windows)
    assert max_window_ms <= 10.0, f"写事务窗口 {max_window_ms:.2f} ms 超过 10 ms"


def test_missing_username_consumes_one_password_hash(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4（已决定 1 = A）：不存在的用户名也完整走一次 verify_password 后返回通用 401。"""
    create_admin(client)
    service = app.state.account_service
    calls: list[str] = []
    original_verify = service.credentials.verify_password

    def recording_verify(password_hash: str, stored: str) -> bool:
        calls.append(stored)
        return original_verify(password_hash, stored)

    monkeypatch.setattr(service.credentials, "verify_password", recording_verify)
    response = client.post(
        "/api/v2/auth/login",
        json={"username": f"missing-{secrets.token_hex(4)}", "password": OTHER_PASSWORD},
    )

    assert response.status_code == 401
    assert response.json() == {
        "error": {"code": "unauthenticated", "message": "用户名或密码错误"}
    }
    assert len(calls) == 1, f"verify_password 调用次数为 {len(calls)}，期望 1"


@contextmanager
def _write_transaction_windows(
    engine: Engine,
) -> Iterator[tuple[list[float], list[tuple[float, float]]]]:
    """记录监听期间每个 BEGIN IMMEDIATE 的时刻，以及写事务从 BEGIN 到提交后连接归还的窗口。"""
    begin_times: list[float] = []
    pending_begins: list[float] = []
    windows: list[tuple[float, float]] = []
    # lifespan 结束时 engine.dispose() 会换掉 engine.pool，监听与移除必须引用同一个池对象。
    pool = engine.pool

    def on_sql(*args: object) -> None:
        if str(args[2]).strip().upper() == "BEGIN IMMEDIATE":
            now = time.perf_counter()
            begin_times.append(now)
            pending_begins.append(now)

    def on_checkin(*args: object) -> None:
        if pending_begins:
            windows.append((pending_begins.pop(0), time.perf_counter()))

    event.listen(engine, "before_cursor_execute", on_sql)
    event.listen(pool, "checkin", on_checkin)
    try:
        yield begin_times, windows
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)
        event.remove(pool, "checkin", on_checkin)


def _record_password_hashing(
    monkeypatch: pytest.MonkeyPatch, service: AccountService
) -> list[float]:
    """记录 hash_password、derive_password_hash、verify_password 三者的调用时刻。"""
    calls: list[float] = []

    def wrap(name: str) -> Callable[..., object]:
        original = getattr(service.credentials, name)

        def recording(*args: object, **kwargs: object) -> object:
            calls.append(time.perf_counter())
            return original(*args, **kwargs)

        monkeypatch.setattr(service.credentials, name, recording)
        return recording

    for name in ("hash_password", "derive_password_hash", "verify_password"):
        wrap(name)
    return calls


def _assert_outside_write_transactions(
    calls: list[float], windows: list[tuple[float, float]]
) -> None:
    assert calls, "未调用密码哈希函数"
    for called_at in calls:
        assert all(
            not (start <= called_at <= end) for start, end in windows
        ), f"密码哈希调用落在写事务窗口内: {called_at} vs {windows}"


def test_change_password_hash_runs_outside_the_write_transaction(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1：自助改密的 verify_password 与 hash_password 都不在写事务窗口内。"""
    create_admin(client)
    login(client)
    service = app.state.account_service
    hash_calls = _record_password_hashing(monkeypatch, service)
    with _write_transaction_windows(
        service.uow_factory().database.engine.sync_engine
    ) as (begin_times, windows):
        response = client.post(
            "/api/v2/auth/password",
            json={"old_password": PASSWORD, "new_password": OTHER_PASSWORD},
        )

    assert response.status_code == 200, response.text
    assert len(windows) == len(begin_times) == 1, (begin_times, windows)
    _assert_outside_write_transactions(hash_calls, windows)
    assert len(hash_calls) == 2, hash_calls


@pytest.mark.parametrize("path", ["create_user", "update_user", "reset_password"])
def test_admin_password_hashes_run_outside_the_write_transaction(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """R1（已决定 2 = C）：建用户、改用户密码、随机重置的哈希都不在写事务窗口内。"""
    create_admin(client)
    login(client)
    user_id = int(create_user(client)["id"])
    requests = {
        "create_user": ("POST", "/api/v2/users", {"username": "fresh", "password": THIRD_PASSWORD}, 201),
        "update_user": ("PATCH", f"/api/v2/users/{user_id}", {"password": THIRD_PASSWORD}, 200),
        "reset_password": ("POST", f"/api/v2/users/{user_id}/password-reset", None, 200),
    }
    method, url, payload, expected_status = requests[path]
    service = app.state.account_service
    hash_calls = _record_password_hashing(monkeypatch, service)
    with _write_transaction_windows(
        service.uow_factory().database.engine.sync_engine
    ) as (begin_times, windows):
        response = client.request(method, url, json=payload)

    assert response.status_code == expected_status, response.text
    assert len(windows) == len(begin_times) == 1, (begin_times, windows)
    _assert_outside_write_transactions(hash_calls, windows)


def test_initial_admin_password_hash_runs_outside_the_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1（已决定 2 = C）：首次启动建管理员时，派生与哈希都不在启动期的任何写事务窗口内。"""
    settings = production_settings(tmp_path / "initial-admin", INITIAL_ADMIN_PASSWORD)
    app = create_app(settings=settings)
    service = app.state.account_service
    hash_calls = _record_password_hashing(monkeypatch, service)
    with (
        _write_transaction_windows(service.uow_factory().database.engine.sync_engine) as (
            begin_times,
            windows,
        ),
        TestClient(app) as client,
    ):
        response = client.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": initial_admin_hash(INITIAL_ADMIN_PASSWORD)},
        )

    assert response.status_code == 200, response.text
    assert begin_times and len(windows) == len(begin_times), (begin_times, windows)
    _assert_outside_write_transactions(hash_calls, windows)


def _rpc_version(client: TestClient, secret: str) -> object:
    return client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": "1",
            "method": "aria2.getVersion",
            "params": [f"token:{secret}"],
        },
    )


def test_freeze_revokes_live_session_and_rpc_access(client: TestClient) -> None:
    admin = create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    old_session = client.cookies.get(COOKIE)
    rpc = client.put("/api/v2/credentials/rpc", json={"enabled": True}).json()
    secret = rpc["secret"]
    assert secret
    assert _rpc_version(client, secret).json()["result"]["version"]

    login(client)
    assert client.patch(
        f"/api/v2/users/{user['id']}", json={"status": "frozen"}
    ).status_code == 200

    client.cookies.clear()
    client.cookies.set(COOKIE, old_session)
    assert client.get("/api/v2/auth/me").status_code == 401
    rejected = _rpc_version(client, secret)
    assert rejected.status_code == 200
    assert "error" in rejected.json()
    assert rejected.json()["error"]["code"] == 1

    client.cookies.clear()
    login(client)
    client.patch(f"/api/v2/users/{user['id']}", json={"status": "active"})
    client.cookies.clear()
    client.cookies.set(COOKIE, old_session)
    assert client.get("/api/v2/auth/me").status_code == 401
    assert _rpc_version(client, secret).json()["result"]["version"]
    assert admin["id"] != user["id"]
