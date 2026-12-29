from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType

import pytest
from fastapi import Request
from sqlalchemy import event, text

from aria2deck.api.contracts import SettingsUpdateRequest
from aria2deck.api.settings import public_site_info, update_settings
from aria2deck.application.accounts.models import Principal, RpcAccess
from aria2deck.application.accounts.service import AccountService
from aria2deck.application.ports import RevocationReason, SessionRevocation, UnitOfWork
from aria2deck.application.settings.rate_limit import RateLimiter
from aria2deck.domain.accounts import AccountStatus, CredentialKind, User
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.settings import SettingsRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.application.test_account_cleanup import (
    OTHER_PASSWORD,
    PASSWORD,
    THIRD_PASSWORD,
    create_admin,
    make_service,
)


async def login_session(
    service: AccountService, username: str, password: str
) -> tuple[Principal, str]:
    result = await service.login(username=username, password_hash=password)
    return await service.authenticate_session(result.session_id), result.session_id


async def login_principal(service: AccountService, username: str, password: str) -> Principal:
    principal, _raw_session = await login_session(service, username, password)
    return principal


async def test_session_login_logout_and_generation_validation(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    users, total = await service.list_users(admin, page=1, page_size=20)
    assert total == 1
    assert users[0].user.id == admin.user.id
    for username, password in (("missing", PASSWORD), ("admin", OTHER_PASSWORD)):
        with pytest.raises(DomainError) as caught:
            await service.login(username=username, password_hash=password)
        assert caught.value.code is ErrorCode.UNAUTHENTICATED
    with pytest.raises(DomainError):
        await service.authenticate_session("missing")

    authenticated, authenticated_raw = await login_session(service, "admin", PASSWORD)
    assert authenticated.user.id == admin.user.id
    assert authenticated.session_id is not None
    await service.logout(authenticated)
    with pytest.raises(DomainError):
        await service.authenticate_session(authenticated_raw)

    fresh, fresh_raw = await login_session(service, "admin", PASSWORD)
    changed_session = await service.change_password(
        fresh, old_password_hash=PASSWORD, new_password_hash=OTHER_PASSWORD
    )
    with pytest.raises(DomainError):
        await service.authenticate_session(fresh_raw)
    rotated = await service.authenticate_session(changed_session)
    assert rotated.user.credential_generation == fresh.user.credential_generation + 1


async def test_account_list_and_get_user_use_read_sessions(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    statements: list[str] = []

    def capture(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    engine = service.uow_factory().database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        users, total = await service.list_users(admin, page=1, page_size=20)
        fetched = await service.get_user(admin, admin.user.id)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert total == 1
    assert [view.user.username for view in users] == ["admin"]
    assert fetched.user.username == "admin"
    assert not any(statement.startswith("BEGIN IMMEDIATE") for statement in statements)


async def test_expired_session_and_cas_failure_leave_recoverable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    await create_admin(service)
    principal, raw_session = await login_session(service, "admin", PASSWORD)

    async def reject_change(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(AccountRepository, "change_password", reject_change)
    with pytest.raises(DomainError) as caught:
        await service.change_password(
            principal, old_password_hash=PASSWORD, new_password_hash=OTHER_PASSWORD
        )
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert (await service.authenticate_session(raw_session)).user.id == principal.user.id

    async with service.uow_factory() as uow:
        await uow.connection.execute(
            text("UPDATE sessions SET expires_at_ms = created_at_ms + 1")
        )
    with pytest.raises(DomainError):
        await service.authenticate_session(raw_session)


async def test_user_update_rejects_pending_invalid_hash_and_cas_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    with pytest.raises(DomainError) as caught:
        await service.create_user(
            None,
            username="anonymous",
            password_hash=PASSWORD,
            is_admin=False,
            is_initial_password=False,
            quota_bytes=None,
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED

    with pytest.raises(DomainError) as caught:
        await service.update_user(admin, user_id=user.user.id, changes={"password_hash": "bad"})
    assert caught.value.code is ErrorCode.INVALID_INPUT

    async def reject_change(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(AccountRepository, "change_password", reject_change)
    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin,
            user_id=user.user.id,
            changes={
                "username": "renamed",
                "password_hash": THIRD_PASSWORD,
                "quota_bytes": 50,
            },
        )
    assert caught.value.code is ErrorCode.INVALID_STATE
    unchanged = await service.get_user(admin, user.user.id)
    assert unchanged.user.username == "user"
    assert unchanged.user.quota_bytes == 100

    await service.delete_user(admin, user_id=user.user.id)
    with pytest.raises(DomainError) as caught:
        await service.update_user(admin, user_id=user.user.id, changes={"quota_bytes": 10})
    assert caught.value.code is ErrorCode.INVALID_STATE


async def test_create_user_rejects_before_hashing_when_users_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    user_principal = await current_principal(service, user.user.id)

    def unexpected_hash(password_hash: str) -> str:
        raise AssertionError("权限预检失败前不得执行 PBKDF2")

    monkeypatch.setattr(service.credentials, "hash_password", unexpected_hash)
    with pytest.raises(DomainError) as caught:
        await service.create_user(
            None,
            username="anonymous",
            password_hash=PASSWORD,
            is_admin=False,
            is_initial_password=False,
            quota_bytes=None,
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    with pytest.raises(DomainError) as caught:
        await service.create_user(
            user_principal,
            username="another",
            password_hash=PASSWORD,
            is_admin=False,
            is_initial_password=False,
            quota_bytes=None,
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED


async def test_create_user_rechecks_existing_users_inside_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    await create_admin(service)
    real_count = AccountRepository.count_users
    calls = 0

    async def stale_precheck(self: AccountRepository) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 0  # 只读预检看到并发创建之前的空库
        return await real_count(self)

    monkeypatch.setattr(AccountRepository, "count_users", stale_precheck)
    with pytest.raises(DomainError) as caught:
        await service.create_user(
            None,
            username="second",
            password_hash=PASSWORD,
            is_admin=False,
            is_initial_password=False,
            quota_bytes=None,
        )
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert calls == 2
    monkeypatch.undo()
    async with service.uow_factory() as uow:
        assert await service.repository_factory(uow).count_users() == 1


async def test_create_user_allows_first_user_and_admin_after_precheck(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    first = await service.create_user(
        None,
        username="admin",
        password_hash=PASSWORD,
        is_admin=True,
        is_initial_password=False,
        quota_bytes=None,
    )
    assert first.user.is_admin is True
    second = await service.create_user(
        Principal(first.user, CredentialKind.SESSION),
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    assert second.user.username == "user"


async def test_user_update_empty_and_password_success_paths(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=user.user.id, changes={"is_initial_password": True}
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT
    unchanged = await service.update_user(admin, user_id=user.user.id, changes={})
    assert unchanged.user.username == "user"
    updated = await service.update_user(
        admin,
        user_id=user.user.id,
        changes={"password_hash": THIRD_PASSWORD, "is_initial_password": False},
    )
    assert updated.user.credential_generation == user.user.credential_generation + 1
    assert updated.user.is_initial_password is False


async def current_principal(service: AccountService, user_id: int) -> Principal:
    async with service.uow_factory() as uow:
        user = await service.repository_factory(uow).get_user(user_id)
    return Principal(user, CredentialKind.SESSION)


async def test_settings_service_requires_initialization_then_updates_atomically(
    tmp_path: Path,
) -> None:
    app, account_service = await make_service(tmp_path, initialize_settings=False)
    service = app.state.settings_service
    with pytest.raises(DomainError) as caught:
        service.current()
    assert caught.value.code is ErrorCode.INVALID_STATE

    await service.initialize()
    admin = await create_admin(account_service)
    assert service.public_site_title() == "Aria2Deck"
    assert service.read(admin).site_title == "Aria2Deck"
    updated = await service.update(admin, {"site_title": "V2"})
    assert updated.site_title == "V2"
    assert service.current() == updated
    response = await update_settings(
        SettingsUpdateRequest(site_title="Adapter"),
        principal=admin,
        service=service,
        trackers=app.state.tracker_service,
    )
    assert response.site_title == "Adapter"
    public = await public_site_info(
        request=Request({"type": "http", "client": ("192.0.2.1", 1234)}),
        service=service,
        limiter=app.state.rate_limiter,
    )
    assert public.site_title == "Adapter"



async def test_settings_update_lock_covers_commit_and_memory_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, account_service = await make_service(tmp_path)
    service = app.state.settings_service
    await service.initialize()
    admin = await create_admin(account_service)

    original_exit = SQLiteUnitOfWork.__aexit__
    original_save = SettingsRepository.save_settings
    first_committed = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    committed_updates = 0

    async def controlled_exit(
        self: SQLiteUnitOfWork,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        nonlocal committed_updates
        await original_exit(self, exception_type, exception, traceback)
        if exception_type is None:
            committed_updates += 1
            if committed_updates == 1:
                first_committed.set()
                await release_first.wait()

    async def observe_save(self: SettingsRepository, updated: SystemSettings) -> None:
        if updated.max_task_size == 12345:
            second_started.set()
        await original_save(self, updated)

    monkeypatch.setattr(SQLiteUnitOfWork, "__aexit__", controlled_exit)
    monkeypatch.setattr(SettingsRepository, "save_settings", observe_save)

    first = asyncio.create_task(service.update(admin, {"site_title": "First"}))
    await first_committed.wait()
    second = asyncio.create_task(service.update(admin, {"max_task_size": 12345}))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(second_started.wait(), timeout=0.1)

    assert not second_started.is_set()
    assert service.current().site_title == "Aria2Deck"
    release_first.set()
    await asyncio.gather(first, second)

    assert second_started.is_set()
    assert service.current().site_title == "First"
    assert service.current().max_task_size == 12345
    async with service.uow_factory() as uow:
        stored = await service.repository_factory(uow).get_settings()
    assert stored == service.current()



async def test_initial_admin_rule_covers_required_optional_short_and_existing_users(
    tmp_path: Path,
) -> None:
    _app, service = await make_service(tmp_path)

    with pytest.raises(DomainError) as missing:
        await service.ensure_initial_admin(password=None, required=True)
    assert missing.value.code is ErrorCode.CONFIGURATION_INVALID
    assert await service.ensure_initial_admin(password=None, required=False) is False
    with pytest.raises(DomainError) as short:
        await service.ensure_initial_admin(password="short", required=False)  # noqa: S106  # 短密码边界
    assert short.value.code is ErrorCode.CONFIGURATION_INVALID

    assert await service.ensure_initial_admin(password=PASSWORD, required=True) is True
    assert await service.ensure_initial_admin(password=OTHER_PASSWORD, required=True) is False
    derived = service.credentials.derive_password_hash(username="admin", password=PASSWORD)
    logged_in = await service.login(username="admin", password_hash=derived)
    assert logged_in.view.user.is_admin is True
    assert logged_in.view.user.is_initial_password is True


async def status_of(service: AccountService, user_id: int) -> AccountStatus:
    async with service.uow_factory() as uow:
        return (await service.repository_factory(uow).get_user(user_id)).status


async def set_status(service: AccountService, user_id: int, status: AccountStatus) -> None:
    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        user = await repository.get_user(user_id)
        await repository.update_user(
            user_id=user.id,
            username=user.username,
            username_key=user.username_key,
            password_hash=user.password_hash,
            is_admin=user.is_admin,
            quota_bytes=user.quota_bytes,
            is_initial_password=user.is_initial_password,
            status=status,
            now_ms=service.clock_ms(),
        )


async def test_login_gates_frozen_and_locked_after_the_password_check(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    await set_status(service, user.user.id, AccountStatus.FROZEN)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.ACCOUNT_FROZEN
    assert str(caught.value) == "该用户已冻结，详情请联系管理员"
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=THIRD_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED

    await set_status(service, user.user.id, AccountStatus.LOCKED)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.ACCOUNT_LOCKED
    assert str(caught.value) == "该用户已锁定，请联系管理员轮换新的密码"
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=THIRD_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED

    with pytest.raises(DomainError) as caught:
        await service.login(username="missing", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED


def _controllable_limiter(
    account_security_rate_limit: int = 10,
) -> tuple[RateLimiter, dict[str, int]]:
    clock = {"now_ms": 0}
    settings = SystemSettings(account_security_rate_limit=account_security_rate_limit)
    limiter = RateLimiter(settings=lambda: settings, clock_ms=lambda: clock["now_ms"])
    return limiter, clock


async def test_login_account_bucket_counts_expected_failures_once_and_ignores_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    limiter, _clock = _controllable_limiter()
    service.login_account_limiter = limiter
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    # 用户不存在、密码错误、冻结、锁定各计一次。
    with pytest.raises(DomainError) as caught:
        await service.login(username="ghost", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert limiter.login_account_failure_count("ghost") == 1
    assert limiter.login_account_failure_count("user") == 0

    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=THIRD_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert limiter.login_account_failure_count("user") == 1

    await set_status(service, user.user.id, AccountStatus.FROZEN)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.ACCOUNT_FROZEN
    assert limiter.login_account_failure_count("user") == 2

    await set_status(service, user.user.id, AccountStatus.LOCKED)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.ACCOUNT_LOCKED
    assert limiter.login_account_failure_count("user") == 3

    # 成功登录不递增也不清零。
    await set_status(service, user.user.id, AccountStatus.ACTIVE)
    logged_in = await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert logged_in.view.user.id == user.user.id
    assert limiter.login_account_failure_count("user") == 3

    # 大小写与首尾空白归一化后归入同一账号桶。
    with pytest.raises(DomainError):
        await service.login(username=" USER ", password_hash=THIRD_PASSWORD)
    assert limiter.login_account_failure_count("user") == 4
    assert limiter.login_account_failure_count("admin") == 0

    # 系统内部异常不被当作认证失败计数。
    async def broken_get_user(self: AccountRepository, user_id: int) -> User:
        raise DomainError(ErrorCode.INVALID_STATE, "模拟仓储读取失败")

    with monkeypatch.context() as scoped:
        scoped.setattr(AccountRepository, "get_user", broken_get_user)
        with pytest.raises(DomainError) as caught:
            await service.login(username="user", password_hash=OTHER_PASSWORD)
        assert caught.value.code is ErrorCode.INVALID_STATE
    assert limiter.login_account_failure_count("user") == 4

    # 密码校验过程中的非预期异常同样不计数。
    with monkeypatch.context() as scoped:
        def broken_verify(password_hash: str, stored: str) -> bool:
            raise RuntimeError("模拟哈希校验异常")

        scoped.setattr(service.credentials, "verify_password", broken_verify)
        with pytest.raises(RuntimeError, match="模拟哈希校验异常"):
            await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert limiter.login_account_failure_count("user") == 4

    # 输入格式错误也不是预期认证失败。
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash="bad")  # noqa: S106  # 测试非法哈希格式边界
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert limiter.login_account_failure_count("user") == 4


async def test_login_account_bucket_blocks_before_hash_and_resets_after_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    limiter, clock = _controllable_limiter(account_security_rate_limit=1)  # 额度 2N = 2
    service.login_account_limiter = limiter
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    for _ in range(2):
        with pytest.raises(DomainError) as caught:
            await service.login(username="user", password_hash=THIRD_PASSWORD)
        assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert limiter.login_account_failure_count("user") == 2

    calls: list[str] = []
    original = service.credentials.verify_password

    def recording(password_hash: str, stored: str) -> bool:
        calls.append(stored)
        return original(password_hash, stored)

    with monkeypatch.context() as scoped:
        scoped.setattr(service.credentials, "verify_password", recording)
        with pytest.raises(DomainError) as caught:
            await service.login(username="user", password_hash=OTHER_PASSWORD)
        assert caught.value.code is ErrorCode.RATE_LIMITED
        assert caught.value.retry_after_seconds == 300
        assert calls == [], "达到上限后不得再执行密码哈希"
    assert limiter.login_account_failure_count("user") == 2

    clock["now_ms"] = 300_000
    result = await service.login(username=" USER ", password_hash=OTHER_PASSWORD)
    assert result.view.user.id == view.user.id
    assert limiter.login_account_failure_count("user") == 0


def _inject_after_read_phase(
    monkeypatch: pytest.MonkeyPatch,
    service: AccountService,
    mutate: Callable[[], Awaitable[object]],
) -> list[bool]:
    """在只读会话归还连接之后、进入密码校验与写事务之前注入一次并发写入。"""
    fired: list[bool] = []
    real_read_factory = service.read_factory

    @asynccontextmanager
    async def hooked_read() -> AsyncIterator[object]:
        async with real_read_factory() as read:
            yield read
        await mutate()
        fired.append(True)

    monkeypatch.setattr(service, "read_factory", hooked_read)
    return fired


def _another_service(service: AccountService) -> AccountService:
    return AccountService(
        uow_factory=service.uow_factory,
        read_factory=service.read_factory,
        repository_factory=service.repository_factory,
        credentials=service.credentials,
        clock_ms=service.clock_ms,
        session_ttl_seconds=service.session_ttl_seconds,
        cleanup_ports=service.cleanup_ports,
        revocation_bus=service.revocation_bus,
        sleep=service.sleep,
        poll_interval_seconds=service.poll_interval_seconds,
        login_account_limiter=service.login_account_limiter,
    )


async def test_login_rejects_password_changed_after_the_read_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    # 在挂钩子前构造另一服务实例，避免它的只读阶段再次触发注入。
    other = _another_service(service)
    user_principal = await current_principal(service, view.user.id)

    async def concurrent_change() -> None:
        await other.change_password(
            user_principal, old_password_hash=OTHER_PASSWORD, new_password_hash=THIRD_PASSWORD
        )

    fired = _inject_after_read_phase(monkeypatch, service, concurrent_change)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert fired == [True]


async def test_login_rejects_frozen_after_the_read_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    other = _another_service(service)

    async def concurrent_freeze() -> None:
        await other.update_user(admin, user_id=view.user.id, changes={"status": "frozen"})

    fired = _inject_after_read_phase(monkeypatch, service, concurrent_freeze)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.ACCOUNT_FROZEN
    assert str(caught.value) == "该用户已冻结，详情请联系管理员"
    assert fired == [True]


async def test_login_rejects_pending_delete_user_even_with_the_correct_password(
    tmp_path: Path,
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    await service.delete_user(admin, user_id=view.user.id)

    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED


@pytest.mark.parametrize("scenario", ["marked_pending_delete", "hard_deleted"])
async def test_login_rejects_user_removed_after_the_read_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    other = _another_service(service)

    async def concurrent_remove() -> None:
        await other.delete_user(admin, user_id=view.user.id)
        if scenario == "hard_deleted":
            async with other.uow_factory() as uow:
                assert await other.repository_factory(uow).hard_delete_user(view.user.id)

    fired = _inject_after_read_phase(monkeypatch, service, concurrent_remove)
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert fired == [True]


async def test_login_propagates_unexpected_repository_errors_during_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写事务内复核只把「用户已不存在」转成 401，其它仓储错误原样冒出。"""
    _app, service = await make_service(tmp_path)
    await create_admin(service)

    async def broken_get_user(self: AccountRepository, user_id: int) -> User:
        raise DomainError(ErrorCode.INVALID_STATE, "模拟仓储读取失败")

    monkeypatch.setattr(AccountRepository, "get_user", broken_get_user)
    with pytest.raises(DomainError) as caught:
        await service.login(username="admin", password_hash=PASSWORD)
    assert caught.value.code is ErrorCode.INVALID_STATE


async def test_freeze_revokes_sessions_publishes_and_blocks_session_api_token_and_rpc(
    tmp_path: Path,
) -> None:
    app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    principal, raw_session = await login_session(service, "user", OTHER_PASSWORD)
    rpc = await service.set_rpc_access(principal, enabled=True)
    assert rpc.secret is not None
    raw_token = service.credentials.new_api_token()
    async with service.uow_factory() as uow:
        await service.repository_factory(uow).create_api_token(
            user_id=user.user.id,
            name="cli",
            token_digest=service.credentials.digest_api_token(raw_token),
            prefix=raw_token[:12],
            now_ms=service.clock_ms(),
        )
    assert (await service.authenticate_api_token(raw_token)).user.id == user.user.id

    published: list[SessionRevocation] = []
    app.state.session_revocations.subscribe(published.append)

    frozen = await service.update_user(
        admin, user_id=user.user.id, changes={"status": "frozen"}
    )

    assert frozen.user.status is AccountStatus.FROZEN
    assert published == [
        SessionRevocation(user_id=user.user.id, reason=RevocationReason.FROZEN)
    ]
    with pytest.raises(DomainError) as caught:
        await service.authenticate_session(raw_session)
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    with pytest.raises(DomainError):
        await service.authenticate_api_token(raw_token)
    with pytest.raises(DomainError):
        await service.authenticate_rpc_secret(rpc.secret)

    await service.update_user(admin, user_id=user.user.id, changes={"status": "active"})
    with pytest.raises(DomainError):
        await service.authenticate_session(raw_session)
    assert (await service.authenticate_rpc_secret(rpc.secret)).user.id == user.user.id


def _rpc_digest(value: str | None) -> str | None:
    return None if value is None else hashlib.sha256(value.encode("utf-8")).hexdigest()


async def _authenticated_rpc_user_id(service: AccountService, secret: str | None) -> int | None:
    if secret is None:
        return None
    try:
        return (await service.authenticate_rpc_secret(secret)).user.id
    except DomainError as error:
        if error.code is ErrorCode.UNAUTHENTICATED:
            return None
        raise


async def _current_rpc_digest(service: AccountService, user_id: int) -> str | None:
    async with service.read_factory() as read:
        user = await service.repository_factory(read).get_user(user_id)
    ciphertext = user.rpc_secret_ciphertext
    return _rpc_digest(None if ciphertext is None else service.credentials.decrypt(ciphertext))


async def _run_interleaved_rpc_requests(
    service: AccountService,
    monkeypatch: pytest.MonkeyPatch,
    first_request: Callable[[], Awaitable[RpcAccess]],
    second_request: Callable[[], Awaitable[RpcAccess]],
) -> tuple[RpcAccess, RpcAccess]:
    """第一个请求在写事务前暂停，第二个请求完整提交后再放行第一个。"""
    real_uow_factory = service.uow_factory
    first_before_write = asyncio.Event()
    release_first = asyncio.Event()
    entries = 0

    @asynccontextmanager
    async def controlled_uow() -> AsyncIterator[UnitOfWork]:
        nonlocal entries
        entries += 1
        if entries == 1:
            first_before_write.set()
            await release_first.wait()
        async with real_uow_factory() as uow:
            yield uow

    monkeypatch.setattr(service, "uow_factory", controlled_uow)
    first_task = asyncio.ensure_future(first_request())
    await first_before_write.wait()
    try:
        second_result = await second_request()
    finally:
        release_first.set()
        first_result = await first_task
    assert entries == 2
    return first_result, second_result


async def test_rpc_secret_conditional_enable_returns_current_valid_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    first = await login_principal(service, "admin", PASSWORD)
    second = await login_principal(service, "admin", PASSWORD)

    first_result, second_result = await _run_interleaved_rpc_requests(
        service,
        monkeypatch,
        lambda: service.set_rpc_access(first, enabled=True),
        lambda: service.set_rpc_access(second, enabled=True),
    )

    first_digest = _rpc_digest(first_result.secret)
    second_digest = _rpc_digest(second_result.secret)
    current_digest = await _current_rpc_digest(service, admin.user.id)
    first_authenticated, second_authenticated = await asyncio.gather(
        _authenticated_rpc_user_id(service, first_result.secret),
        _authenticated_rpc_user_id(service, second_result.secret),
    )
    actual = {
        "shared_null_snapshot": (
            first.user.rpc_secret_ciphertext is None
            and second.user.rpc_secret_ciphertext is None
        ),
        "same_response": first_digest == second_digest,
        "first_is_current": first_digest == current_digest,
        "second_is_current": second_digest == current_digest,
        "first_authenticated": first_authenticated == admin.user.id,
        "second_authenticated": second_authenticated == admin.user.id,
    }
    assert actual == dict.fromkeys(actual, True)


async def test_rpc_secret_conditional_refresh_returns_current_valid_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    initial = await service.set_rpc_access(admin, enabled=True)
    first = await login_principal(service, "admin", PASSWORD)
    second = await login_principal(service, "admin", PASSWORD)

    first_result, second_result = await _run_interleaved_rpc_requests(
        service,
        monkeypatch,
        lambda: service.refresh_rpc_access(first),
        lambda: service.refresh_rpc_access(second),
    )

    first_digest = _rpc_digest(first_result.secret)
    second_digest = _rpc_digest(second_result.secret)
    current_digest = await _current_rpc_digest(service, admin.user.id)
    first_authenticated, second_authenticated, old_authenticated = await asyncio.gather(
        _authenticated_rpc_user_id(service, first_result.secret),
        _authenticated_rpc_user_id(service, second_result.secret),
        _authenticated_rpc_user_id(service, initial.secret),
    )
    first_snapshot = first.user.rpc_secret_ciphertext
    second_snapshot = second.user.rpc_secret_ciphertext
    actual = {
        "shared_ciphertext_snapshot": (
            first_snapshot is not None
            and _rpc_digest(first_snapshot) == _rpc_digest(second_snapshot)
        ),
        "same_response": first_digest == second_digest,
        "first_is_current": first_digest == current_digest,
        "second_is_current": second_digest == current_digest,
        "first_authenticated": first_authenticated == admin.user.id,
        "second_authenticated": second_authenticated == admin.user.id,
        "old_secret_rejected": old_authenticated is None,
    }
    assert actual == dict.fromkeys(actual, True)


@pytest.mark.parametrize("failure", ["read", "decrypt"])
async def test_rpc_secret_conditional_conflict_preserves_read_and_decrypt_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    await service.set_rpc_access(admin, enabled=True)
    stale = await login_principal(service, "admin", PASSWORD)
    current = await login_principal(service, "admin", PASSWORD)
    latest = await service.refresh_rpc_access(current)

    if failure == "read":

        async def broken_get_user(_self: AccountRepository, _user_id: int) -> User:
            raise DomainError(ErrorCode.INVALID_STATE, "模拟读取失败")

        monkeypatch.setattr(AccountRepository, "get_user", broken_get_user)
    else:

        def broken_decrypt(_ciphertext: str) -> str:
            raise DomainError(ErrorCode.INVALID_STATE, "模拟解密失败")

        monkeypatch.setattr(service.credentials, "decrypt", broken_decrypt)

    with pytest.raises(DomainError) as caught:
        await service.refresh_rpc_access(stale)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert str(caught.value) == ("模拟读取失败" if failure == "read" else "模拟解密失败")

    monkeypatch.undo()
    assert await _authenticated_rpc_user_id(service, latest.secret) == admin.user.id


# --- 回归：某个用户的 RPC 密文不可解时，只跳过该用户，不能阻断其后所有用户认证。 ---
async def test_undecryptable_rpc_secret_skips_only_that_user(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    broken = await service.create_user(
        admin,
        username="broken",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=None,
    )
    await service.create_user(
        admin,
        username="healthy",
        password_hash=THIRD_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=None,
    )
    healthy = await login_principal(service, "healthy", THIRD_PASSWORD)
    rpc = await service.set_rpc_access(healthy, enabled=True)
    assert rpc.secret is not None
    async with service.uow_factory() as uow:
        await AccountRepository(uow.connection).set_rpc_secret(
            user_id=broken.user.id,
            ciphertext="not-a-fernet-token",
            prefix=rpc.secret[:12],
            now_ms=2,
        )

    assert (await service.authenticate_rpc_secret(rpc.secret)).user.id == healthy.user.id
    with pytest.raises(DomainError) as caught:
        await service.authenticate_rpc_secret(rpc.secret[:12] + "wrong-suffix")
    assert caught.value.code is ErrorCode.UNAUTHENTICATED


async def test_authenticate_rpc_secret_never_opens_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    rpc = await service.set_rpc_access(admin, enabled=True)
    assert rpc.secret is not None

    def unexpected_write() -> None:
        raise AssertionError("RPC Secret 认证不得申请写事务")

    monkeypatch.setattr(service, "uow_factory", unexpected_write)
    assert (await service.authenticate_rpc_secret(rpc.secret)).user.id == admin.user.id
    with pytest.raises(DomainError) as caught:
        await service.authenticate_rpc_secret("wrong-secret")
    assert caught.value.code is ErrorCode.UNAUTHENTICATED


async def test_rpc_authentication_decrypts_only_the_matching_prefix_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    await create_admin(service)
    secrets = [f"rpc-{index:03d}-" + "x" * 24 for index in range(100)]
    user_ids: list[int] = []
    async with service.uow_factory() as uow:
        repository = AccountRepository(uow.connection)
        for index, raw_secret in enumerate(secrets):
            user_id = await repository.create_user(
                username=f"rpc-user-{index}",
                password_hash=PASSWORD,
                is_admin=False,
                quota_bytes=100,
                now_ms=1,
            )
            await repository.set_rpc_secret(
                user_id=user_id,
                ciphertext=service.credentials.encrypt(raw_secret),
                prefix=raw_secret[:12],
                now_ms=1,
            )
            user_ids.append(user_id)

    original_decrypt = service.credentials.decrypt
    decrypt_count = 0

    def recording_decrypt(ciphertext: str) -> str:
        nonlocal decrypt_count
        decrypt_count += 1
        return original_decrypt(ciphertext)

    monkeypatch.setattr(service.credentials, "decrypt", recording_decrypt)
    with pytest.raises(DomainError) as caught:
        await service.authenticate_rpc_secret(secrets[0][:12] + "wrong-suffix")
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    assert decrypt_count == 1

    decrypt_count = 0
    assert (await service.authenticate_rpc_secret(secrets[-1])).user.id == user_ids[-1]
    assert decrypt_count == 1


async def test_rpc_authentication_compares_every_prefix_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    await create_admin(service)
    prefix = "collision-12"
    secrets = [prefix + "-first", prefix + "-second"]
    user_ids: list[int] = []
    async with service.uow_factory() as uow:
        repository = AccountRepository(uow.connection)
        for index, raw_secret in enumerate(secrets):
            user_id = await repository.create_user(
                username=f"collision-{index}",
                password_hash=PASSWORD,
                is_admin=False,
                quota_bytes=100,
                now_ms=1,
            )
            await repository.set_rpc_secret(
                user_id=user_id,
                ciphertext=service.credentials.encrypt(raw_secret),
                prefix=prefix,
                now_ms=1,
            )
            user_ids.append(user_id)

    original_decrypt = service.credentials.decrypt
    decrypt_count = 0

    def recording_decrypt(ciphertext: str) -> str:
        nonlocal decrypt_count
        decrypt_count += 1
        return original_decrypt(ciphertext)

    monkeypatch.setattr(service.credentials, "decrypt", recording_decrypt)
    assert (await service.authenticate_rpc_secret(secrets[1])).user.id == user_ids[1]
    assert decrypt_count == 2


async def test_status_writes_enforce_self_admin_and_locked_rules(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other_admin = await service.create_user(
        admin,
        username="ops",
        password_hash=OTHER_PASSWORD,
        is_admin=True,
        is_initial_password=False,
        quota_bytes=100,
    )
    user = await service.create_user(
        admin,
        username="user",
        password_hash=THIRD_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=admin.user.id, changes={"status": "frozen"}
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert await status_of(service, admin.user.id) is AccountStatus.ACTIVE

    frozen = await service.update_user(
        admin, user_id=other_admin.user.id, changes={"status": "frozen"}
    )
    assert frozen.user.status is AccountStatus.FROZEN
    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=other_admin.user.id, changes={"status": "frozen"}
        )
    assert caught.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=user.user.id, changes={"status": "locked"}
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=user.user.id, changes={"status": "unknown"}
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT

    await set_status(service, user.user.id, AccountStatus.LOCKED)
    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=user.user.id, changes={"status": "active"}
        )
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert await status_of(service, user.user.id) is AccountStatus.LOCKED


async def test_random_reset_unlocks_locked_keeps_frozen_and_returns_unique_passwords(
    tmp_path: Path,
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    user_id = view.user.id

    first_view, first_password = await service.reset_password(admin, user_id=user_id)
    second_view, second_password = await service.reset_password(admin, user_id=user_id)

    assert first_view.user.status is AccountStatus.ACTIVE
    assert second_view.user.status is AccountStatus.ACTIVE
    assert first_view.user.is_initial_password is True
    assert len(first_password) == 16
    assert first_password != second_password
    assert first_password not in str(second_view)

    def submitted(password: str) -> str:
        return service.credentials.derive_password_hash(username="user", password=password)

    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=submitted(first_password))
    assert caught.value.code is ErrorCode.UNAUTHENTICATED
    logged_in = await service.login(username="user", password_hash=submitted(second_password))
    assert logged_in.view.user.is_initial_password is True

    async with service.uow_factory() as uow:
        stored = await service.repository_factory(uow).get_user(user_id)
    assert service.credentials.verify_password(
        service.credentials.derive_password_hash(username="user", password=second_password),
        stored.password_hash,
    )

    await set_status(service, user_id, AccountStatus.LOCKED)
    locked_view, locked_password = await service.reset_password(admin, user_id=user_id)
    assert locked_view.user.status is AccountStatus.ACTIVE
    login_result = await service.login(
        username="user", password_hash=submitted(locked_password)
    )
    assert login_result.view.user.status is AccountStatus.ACTIVE

    await set_status(service, user_id, AccountStatus.FROZEN)
    frozen_view, frozen_password = await service.reset_password(admin, user_id=user_id)
    assert frozen_view.user.status is AccountStatus.FROZEN
    with pytest.raises(DomainError) as caught:
        await service.login(username="user", password_hash=submitted(frozen_password))
    assert caught.value.code is ErrorCode.ACCOUNT_FROZEN


async def test_manual_password_change_applies_the_same_status_transition(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    _, old_session = await login_session(service, "user", OTHER_PASSWORD)
    user_id = view.user.id

    for current, expected in (
        (AccountStatus.LOCKED, AccountStatus.ACTIVE),
        (AccountStatus.FROZEN, AccountStatus.FROZEN),
        (AccountStatus.ACTIVE, AccountStatus.ACTIVE),
    ):
        await set_status(service, user_id, current)
        updated = await service.update_user(
            admin,
            user_id=user_id,
            changes={"password_hash": THIRD_PASSWORD, "is_initial_password": True},
        )
        assert updated.user.status is expected
        assert updated.user.is_initial_password is True
        with pytest.raises(DomainError):
            await service.authenticate_session(old_session)

    with pytest.raises(DomainError):
        await service.login(username="user", password_hash=OTHER_PASSWORD)
    logged_in = await service.login(username="user", password_hash=THIRD_PASSWORD)
    assert logged_in.view.user.status is AccountStatus.ACTIVE


async def test_reset_password_rejects_non_admin_missing_and_pending_targets(tmp_path: Path) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    user_principal = await current_principal(service, view.user.id)

    with pytest.raises(DomainError) as caught:
        await service.reset_password(user_principal, user_id=admin.user.id)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    with pytest.raises(DomainError) as caught:
        await service.reset_password(admin, user_id=999)
    assert caught.value.code is ErrorCode.NOT_FOUND

    await service.delete_user(admin, user_id=view.user.id)
    with pytest.raises(DomainError) as caught:
        await service.reset_password(admin, user_id=view.user.id)
    assert caught.value.code is ErrorCode.INVALID_STATE


async def test_reset_password_rejects_pending_delete_marked_after_the_read_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )
    other = _another_service(service)

    async def concurrent_delete() -> None:
        await other.delete_user(admin, user_id=view.user.id)

    fired = _inject_after_read_phase(monkeypatch, service, concurrent_delete)
    with pytest.raises(DomainError) as caught:
        await service.reset_password(admin, user_id=view.user.id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert fired == [True]


async def test_stale_generation_blocks_reset_and_manual_password_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    view = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=100,
    )

    async def reject_change(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(AccountRepository, "change_password", reject_change)
    with pytest.raises(DomainError) as caught:
        await service.reset_password(admin, user_id=view.user.id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    with pytest.raises(DomainError) as caught:
        await service.update_user(
            admin, user_id=view.user.id, changes={"password_hash": THIRD_PASSWORD}
        )
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert await status_of(service, view.user.id) is AccountStatus.ACTIVE
    assert (await service.login(username="user", password_hash=OTHER_PASSWORD)).session_id


async def test_revocation_reasons_distinguish_login_from_credential_termination(
    tmp_path: Path,
) -> None:
    """订阅方靠 reason 区分「本端旧会话失效」与「凭证终止」；登录不得被误判为后者。"""
    app, service = await make_service(tmp_path)
    published: list[SessionRevocation] = []
    app.state.session_revocations.subscribe(published.append)
    admin = await create_admin(service)
    user = await service.create_user(
        admin,
        username="user",
        password_hash=OTHER_PASSWORD,
        is_admin=False,
        is_initial_password=False,
        quota_bytes=None,
    )
    user_id = user.user.id

    principal, _raw = await login_session(service, "user", OTHER_PASSWORD)
    assert [item.reason for item in published] == [RevocationReason.LOGIN]
    assert all(item.user_id == user_id and item.session_id is None for item in published)

    await service.logout(principal)
    assert published[-1] == SessionRevocation(
        user_id=user_id, reason=RevocationReason.LOGOUT, session_id=principal.session_id
    )

    fresh, _raw = await login_session(service, "user", OTHER_PASSWORD)
    await service.change_password(
        fresh, old_password_hash=OTHER_PASSWORD, new_password_hash=THIRD_PASSWORD
    )
    assert published[-1].reason is RevocationReason.PASSWORD_CHANGED

    frozen = await service.update_user(admin, user_id=user_id, changes={"status": "frozen"})
    assert frozen.user.status is AccountStatus.FROZEN
    assert published[-1].reason is RevocationReason.FROZEN
    count = len(published)
    await service.update_user(admin, user_id=user_id, changes={"status": "active"})
    assert len(published) == count  # 解冻不发布事件。

    await service.reset_password(admin, user_id=user_id)
    assert published[-1].reason is RevocationReason.PASSWORD_CHANGED
    await service.update_user(admin, user_id=user_id, changes={"password_hash": OTHER_PASSWORD})
    assert published[-1].reason is RevocationReason.PASSWORD_CHANGED

    await service.delete_user(admin, user_id=user_id)
    assert published[-1].reason is RevocationReason.DELETED
    assert {item.reason for item in published} == {
        RevocationReason.LOGIN,
        RevocationReason.LOGOUT,
        RevocationReason.PASSWORD_CHANGED,
        RevocationReason.FROZEN,
        RevocationReason.DELETED,
    }


@pytest.mark.parametrize("failure", ["create_session", "commit"])
async def test_failed_login_does_not_publish_revocation_or_invalidate_old_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    app, service = await make_service(tmp_path)
    await create_admin(service)
    previous = await service.login(username="admin", password_hash=PASSWORD)
    published: list[SessionRevocation] = []
    app.state.session_revocations.subscribe(published.append)

    if failure == "create_session":
        async def fail_create(*args: object, **kwargs: object) -> None:
            raise RuntimeError("create session failed")

        monkeypatch.setattr(AccountRepository, "create_session", fail_create)
    else:
        original_exit = SQLiteUnitOfWork.__aexit__

        async def fail_commit(
            self: SQLiteUnitOfWork,
            exception_type: type[BaseException] | None,
            exception: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            if exception_type is not None:
                await original_exit(self, exception_type, exception, traceback)
                return
            error = RuntimeError("commit failed")
            await original_exit(self, RuntimeError, error, traceback)
            raise error

        monkeypatch.setattr(SQLiteUnitOfWork, "__aexit__", fail_commit)

    with pytest.raises(RuntimeError, match=f"{failure.replace('_', ' ')} failed"):
        await service.login(username="admin", password_hash=PASSWORD)

    assert published == []
    assert (await service.authenticate_session(previous.session_id)).user.username == "admin"


def test_session_revocation_requires_reason() -> None:
    """reason 无默认值：新增发布点漏填会直接 TypeError，而不是默默不清链接。"""
    with pytest.raises(TypeError):
        SessionRevocation(user_id=1)  # type: ignore[call-arg]


async def _create_second_admin(service: AccountService, admin: Principal) -> tuple[Principal, Principal]:
    """第二个管理员及其已认证快照（模拟它在状态变化前就已通过认证的请求）。"""
    other = await service.create_user(
        admin,
        username="other-admin",
        password_hash=OTHER_PASSWORD,
        is_admin=True,
        is_initial_password=False,
        quota_bytes=None,
    )
    return other, Principal(other.user, CredentialKind.SESSION, "other-session")


async def test_concurrent_mutual_deletion_keeps_one_active_admin(tmp_path: Path) -> None:
    """两个管理员并发互删：写事务串行化后，后到者只剩一名可用管理员，被 LAST_ADMIN 拒绝。"""
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other, other_admin = await _create_second_admin(service, admin)

    outcomes = await asyncio.gather(
        service.delete_user(admin, user_id=other.user.id),
        service.delete_user(other_admin, user_id=admin.user.id),
        return_exceptions=True,
    )

    errors = [outcome for outcome in outcomes if isinstance(outcome, DomainError)]
    assert [error.code for error in errors] == [ErrorCode.LAST_ADMIN]
    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        pending = sorted(
            [(await repository.get_user(user_id)).pending_delete for user_id in (admin.user.id, other.user.id)]
        )
        assert await repository.count_active_admins() == 1
    assert pending == [False, True]


async def test_demoting_the_only_active_admin_is_rejected(tmp_path: Path) -> None:
    """另一管理员已待删除时，给唯一仍可用的管理员降权按最后一名可用管理员拒绝。"""
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other, _other_admin = await _create_second_admin(service, admin)
    async with service.uow_factory() as uow:
        await service.repository_factory(uow).mark_pending_delete(user_id=admin.user.id, now_ms=1)

    with pytest.raises(DomainError) as caught:
        await service.update_user(admin, user_id=other.user.id, changes={"is_admin": False})

    assert caught.value.code is ErrorCode.LAST_ADMIN


@pytest.mark.parametrize("unavailable", ["pending_delete", "frozen", "locked"])
async def test_unavailable_other_admins_do_not_count_towards_the_last_admin_guard(
    tmp_path: Path, unavailable: str
) -> None:
    """另一管理员已待删除、冻结或锁定时不计入可用数量：删除唯一可用管理员被拒绝。"""
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other, other_admin = await _create_second_admin(service, admin)
    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        if unavailable == "pending_delete":
            await repository.mark_pending_delete(user_id=other.user.id, now_ms=1)
        else:
            await repository.update_user(
                user_id=other.user.id,
                username="other-admin",
                username_key="other-admin",
                password_hash=OTHER_PASSWORD,
                is_admin=True,
                quota_bytes=100,
                is_initial_password=False,
                status=AccountStatus(unavailable),
                now_ms=1,
            )

    with pytest.raises(DomainError) as caught:
        await service.delete_user(other_admin, user_id=admin.user.id)

    assert caught.value.code is ErrorCode.LAST_ADMIN


@pytest.mark.parametrize("unavailable", ["frozen", "locked"])
@pytest.mark.parametrize(
    "action,expected_pending,expected_admin",
    [
        pytest.param("delete", True, True, id="delete"),
        pytest.param("demote", False, False, id="demote"),
    ],
)
async def test_unavailable_admin_can_be_removed_by_the_active_admin(
    tmp_path: Path, unavailable: str, action: str, expected_pending: bool, expected_admin: bool
) -> None:
    """另一管理员已冻结或锁定时不在可用计数内：可用的管理员删除它或取消它的管理员权限都不按最后一名管理员拒绝。"""
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other, _other_admin = await _create_second_admin(service, admin)
    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        await repository.update_user(
            user_id=other.user.id,
            username="other-admin",
            username_key="other-admin",
            password_hash=OTHER_PASSWORD,
            is_admin=True,
            quota_bytes=100,
            is_initial_password=False,
            status=AccountStatus(unavailable),
            now_ms=1,
        )
        assert await repository.count_active_admins() == 1

    if action == "delete":
        await service.delete_user(admin, user_id=other.user.id)
    else:
        await service.update_user(admin, user_id=other.user.id, changes={"is_admin": False})

    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        target = await repository.get_user(other.user.id)
        assert await repository.count_active_admins() == 1
    assert target.pending_delete is expected_pending
    assert target.is_admin is expected_admin


async def test_deleting_an_admin_already_pending_delete_is_accepted(tmp_path: Path) -> None:
    """重复删除已待删除的管理员按待删除用户的既有语义受理，不按最后一名管理员拒绝。"""
    _app, service = await make_service(tmp_path)
    admin = await create_admin(service)
    other, _other_admin = await _create_second_admin(service, admin)
    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        await repository.mark_pending_delete(user_id=other.user.id, now_ms=1)
        assert await repository.count_active_admins() == 1

    await service.delete_user(admin, user_id=other.user.id)

    async with service.uow_factory() as uow:
        repository = service.repository_factory(uow)
        target = await repository.get_user(other.user.id)
        assert await repository.count_active_admins() == 1
    assert target.pending_delete
