from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Protocol, cast

from ...domain.accounts import (
    AccountStatus,
    CredentialKind,
    Permission,
    User,
    api_token_allowed,
    authorize_admin_session,
    ensure_quota_change,
    ensure_user_delete,
    ensure_user_role_change,
    ensure_user_status_change,
    ensure_username_change,
    normalize_username,
    require_credential_invalidation,
    require_login_allowed,
    require_session,
    session_is_active,
    status_after_password_reset,
    validate_password_change,
    validate_password_hash,
)
from ...domain.errors import DomainError, ErrorCode
from ...domain.quota import available_user_bytes
from ..ports import (
    AccountRepositoryPort,
    CredentialPort,
    RevocationReason,
    SessionRevocation,
    SessionRevocationBus,
    UnitOfWork,
    UserCleanupPort,
)
from .models import CleanupReport, LoginResult, Principal, RpcAccess, UserView

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2.0
PENDING_USERS_PAGE_SIZE = 16

# 与 hash_password 同格式的固定假哈希：verify_password 对它会跑满 120000 次后返回 False。
_DUMMY_PASSWORD_HASH = "pbkdf2_sha256" + "$120000$" + "0" * 32 + "$" + "0" * 64

UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
RepositoryFactory = Callable[[UnitOfWork], AccountRepositoryPort]
Sleep = Callable[[float], Awaitable[object]]

# 预期认证失败：密码错误、用户不存在、冻结、锁定。系统内部异常不进入本集合，不计账号失败。
_LOGIN_ACCOUNT_FAILURE_CODES = frozenset(
    {ErrorCode.UNAUTHENTICATED, ErrorCode.ACCOUNT_FROZEN, ErrorCode.ACCOUNT_LOCKED}
)


class LoginAccountLimiter(Protocol):
    def check_login_account(self, username: str) -> None: ...

    def register_login_account_failure(self, username: str) -> int: ...


def _authentication_failed() -> DomainError:
    return DomainError(ErrorCode.UNAUTHENTICATED, "用户名或密码错误")


def _page(page: int, page_size: int) -> int:
    if page < 1 or not 1 <= page_size <= 100:
        raise DomainError(ErrorCode.INVALID_INPUT, "分页参数无效")
    return (page - 1) * page_size


class AccountService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        read_factory: UowFactory,
        repository_factory: RepositoryFactory,
        credentials: CredentialPort,
        clock_ms: Callable[[], int],
        session_ttl_seconds: int,
        cleanup_ports: tuple[UserCleanupPort, ...] = (),
        revocation_bus: SessionRevocationBus | None = None,
        sleep: Sleep = asyncio.sleep,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
        login_account_limiter: LoginAccountLimiter,
    ) -> None:
        self.uow_factory = uow_factory
        self.read_factory = read_factory
        self.repository_factory = repository_factory
        self.credentials = credentials
        self.clock_ms = clock_ms
        self.session_ttl_seconds = session_ttl_seconds
        self.cleanup_ports = cleanup_ports
        self.revocation_bus = revocation_bus
        self.sleep = sleep
        self.poll_interval_seconds = poll_interval_seconds
        self.login_account_limiter = login_account_limiter

    async def _view(self, repository: AccountRepositoryPort, user: User) -> UserView:
        return UserView(user, await repository.get_quota(user.id))

    @staticmethod
    def _require_admin(principal: Principal, permission: Permission) -> None:
        authorize_admin_session(principal.user.role, principal.kind, permission)

    async def authenticate_session(self, raw_session_id: str) -> Principal:
        session_id = self.credentials.digest_session(raw_session_id)
        # 认证只读一条 SELECT：走读连接，不为伪造或合法凭证申请写锁。
        async with self.read_factory() as read:
            result = await self.repository_factory(read).get_session_user(session_id)
        if result is None:
            raise _authentication_failed()
        session, user = result
        if session.credential_generation != user.credential_generation or not session_is_active(
            expires_at_ms=session.expires_at_ms,
            now_ms=self.clock_ms(),
            revoked_at_ms=session.revoked_at_ms,
            pending_delete=user.pending_delete,
            status=user.status,
        ):
            raise _authentication_failed()
        return Principal(user, CredentialKind.SESSION, session_id)

    async def authenticate_api_token(self, raw_token: str) -> Principal:
        async with self.read_factory() as read:
            result = await self.repository_factory(read).get_api_token_user(
                self.credentials.digest_api_token(raw_token)
            )
        if result is None:
            raise _authentication_failed()
        _token, user = result
        if not api_token_allowed(
            is_admin=user.is_admin,
            pending_delete=user.pending_delete,
            status=user.status,
        ):
            raise _authentication_failed()
        return Principal(user, CredentialKind.API_TOKEN)

    async def login(self, *, username: str, password_hash: str) -> LoginResult:
        self.login_account_limiter.check_login_account(username)
        try:
            return await self._login(username=username, password_hash=password_hash)
        except DomainError as error:
            if error.code not in _LOGIN_ACCOUNT_FAILURE_CODES:
                raise
            self.login_account_limiter.register_login_account_failure(username)
            raise

    async def _login(self, *, username: str, password_hash: str) -> LoginResult:
        validate_password_hash(password_hash)
        async with self.read_factory() as read:
            user = await self.repository_factory(read).find_user_by_username(username.strip())
        verified = await asyncio.to_thread(self._verify_login, user, password_hash)
        if verified is None:
            raise _authentication_failed()
        require_login_allowed(verified.status)
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            try:
                current = await repository.get_user(verified.id)
            except DomainError as error:
                if error.code is not ErrorCode.NOT_FOUND:
                    raise
                raise _authentication_failed() from None
            # 只读会话之后被标记删除或改过密码时，上面的校验结果已经失效。
            generation_changed = current.credential_generation != verified.credential_generation
            if current.pending_delete or generation_changed:
                raise _authentication_failed()
            require_login_allowed(current.status)
            await repository.revoke_user_sessions(user_id=current.id, now_ms=now_ms)
            self._publish_revocation(
                SessionRevocation(user_id=current.id, reason=RevocationReason.LOGIN)
            )
            raw_session_id = self.credentials.new_session_id()
            await repository.create_session(
                session_id=self.credentials.digest_session(raw_session_id),
                user_id=current.id,
                credential_generation=current.credential_generation,
                now_ms=now_ms,
                expires_at_ms=now_ms + self.session_ttl_seconds * 1000,
            )
            view = await self._view(repository, current)
        self._publish_revocation(SessionRevocation(user_id=current.id, reason=RevocationReason.LOGIN))
        return LoginResult(view, raw_session_id)

    def _verify_login(self, user: User | None, password_hash: str) -> User | None:
        """同步 PBKDF2，只交给线程池调用；密码正确返回该用户，否则返回 None。"""
        if user is None or user.pending_delete:
            # 不存在的用户名也对固定假哈希跑满一次，避免用耗时区分账户是否存在。
            self.credentials.verify_password(password_hash, _DUMMY_PASSWORD_HASH)
            return None
        if not self.credentials.verify_password(password_hash, user.password_hash):
            return None
        return user

    async def logout(self, principal: Principal) -> None:
        require_session(principal.kind)
        if principal.session_id is None:
            raise DomainError(ErrorCode.UNAUTHENTICATED, "会话不存在")
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).revoke_session(
                session_id=principal.session_id, now_ms=self.clock_ms()
            )
        self._publish_revocation(
            SessionRevocation(
                user_id=principal.user.id,
                reason=RevocationReason.LOGOUT,
                session_id=principal.session_id,
            )
        )

    async def current_user(self, principal: Principal) -> UserView:
        async with self.read_factory() as read:
            repository = self.repository_factory(read)
            return await self._view(repository, await repository.get_user(principal.user.id))


    async def change_password(
        self,
        principal: Principal,
        *,
        old_password_hash: str | None,
        new_password_hash: str,
    ) -> str:
        require_session(principal.kind)
        async with self.read_factory() as read:
            user = await self.repository_factory(read).get_user(principal.user.id)
        # 旧密码校验与新密码哈希都是 PBKDF2：先校验旧密码，通过后在线程池里生成新哈希，全程不持写锁。
        old_matches = old_password_hash is not None and await asyncio.to_thread(
            self.credentials.verify_password, old_password_hash, user.password_hash
        )
        validate_password_change(
            is_initial=user.is_initial_password,
            old_password_matches=old_matches,
            new_password_hash=new_password_hash,
        )
        new_hash = await asyncio.to_thread(self.credentials.hash_password, new_password_hash)
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            current = await repository.get_user(user.id)
            # 写事务内重读拿最新状态；只读会话之后若密码已被改，expected_generation 条件更新会落空。
            changed = await repository.change_password(
                user_id=user.id,
                expected_generation=user.credential_generation,
                password_hash=new_hash,
                is_initial_password=False,
                status=current.status,
                now_ms=now_ms,
            )
            if not changed:
                raise DomainError(ErrorCode.INVALID_STATE, "密码已被其他请求修改，请重试")
            await repository.revoke_user_sessions(user_id=user.id, now_ms=now_ms)
            self._publish_revocation(
                SessionRevocation(user_id=user.id, reason=RevocationReason.PASSWORD_CHANGED)
            )
            raw_session_id = self.credentials.new_session_id()
            await repository.create_session(
                session_id=self.credentials.digest_session(raw_session_id),
                user_id=user.id,
                credential_generation=user.credential_generation + 1,
                now_ms=now_ms,
                expires_at_ms=now_ms + self.session_ttl_seconds * 1000,
            )
        return raw_session_id

    async def ensure_initial_admin(
        self,
        *,
        password: str | None,
        required: bool,
        unavailable_reason: str | None = None,
    ) -> bool:
        # 派生与哈希都是 PBKDF2，在开写事务前算好；password 为 None 时下面的事务不会走到建用户。
        stored_hash = ""
        if password is not None:
            derived = await asyncio.to_thread(
                self.credentials.derive_password_hash, username="admin", password=password
            )
            stored_hash = await asyncio.to_thread(self.credentials.hash_password, derived)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            if await repository.count_users():
                return False
            if password is None:
                if required:
                    message = "首次启动必须配置至少 16 位的初始管理员密码"
                    if unavailable_reason:
                        message += f"，{unavailable_reason}"
                    raise DomainError(ErrorCode.CONFIGURATION_INVALID, message)
                return False
            if len(password) < 16:
                raise DomainError(
                    ErrorCode.CONFIGURATION_INVALID, "初始管理员密码至少需要 16 位"
                )
            await repository.create_user(
                username="admin",
                password_hash=stored_hash,
                is_admin=True,
                is_initial_password=True,
                quota_bytes=None,
                now_ms=self.clock_ms(),
            )
        return True

    async def create_user(
        self,
        actor: Principal | None,
        *,
        username: str,
        password_hash: str,
        is_admin: bool,
        is_initial_password: bool,
        quota_bytes: int | None,
    ) -> UserView:
        # 已有用户时权限预检必须在 PBKDF2 之前；写事务内仍保留复核，防止首个用户并发创建。
        async with self.read_factory() as read:
            if await self.repository_factory(read).count_users():
                if actor is None:
                    raise DomainError(ErrorCode.UNAUTHENTICATED, "请先登录")
                self._require_admin(actor, Permission.MANAGE_USERS)
        validate_password_hash(password_hash)
        stored_hash = await asyncio.to_thread(self.credentials.hash_password, password_hash)
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            existing = await repository.count_users()
            if existing:
                if actor is None:
                    raise DomainError(ErrorCode.UNAUTHENTICATED, "请先登录")
                self._require_admin(actor, Permission.MANAGE_USERS)
            user_id = await repository.create_user(
                username=username,
                password_hash=stored_hash,
                is_admin=is_admin,
                is_initial_password=is_initial_password,
                quota_bytes=quota_bytes,
                now_ms=now_ms,
            )
            return await self._view(repository, await repository.get_user(user_id))

    async def list_users(
        self, principal: Principal, *, page: int, page_size: int
    ) -> tuple[list[UserView], int]:
        self._require_admin(principal, Permission.MANAGE_USERS)
        offset = _page(page, page_size)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            total = await repository.count_users()
            users = await repository.list_users(offset=min(offset, total), limit=page_size)
            return [await self._view(repository, user) for user in users], total

    async def get_user(self, principal: Principal, user_id: int) -> UserView:
        self._require_admin(principal, Permission.MANAGE_USERS)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            return await self._view(repository, await repository.get_user(user_id))

    async def update_user(
        self,
        principal: Principal,
        *,
        user_id: int,
        changes: Mapping[str, object],
    ) -> UserView:
        self._require_admin(principal, Permission.MANAGE_USERS)
        reason: RevocationReason | None = None
        raw_password = changes.get("password_hash")
        new_hash: str | None = None
        if raw_password is not None:
            validate_password_hash(str(raw_password))
            new_hash = await asyncio.to_thread(
                self.credentials.hash_password, str(raw_password)
            )
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            user = await repository.get_user(user_id)
            if user.pending_delete:
                raise DomainError(ErrorCode.INVALID_STATE, "待删除用户不能修改")
            raw_username = changes.get("username")
            username, username_key = (
                normalize_username(str(raw_username))
                if raw_username is not None
                else (user.username, user.username_key)
            )
            if raw_password is None and "is_initial_password" in changes:
                raise DomainError(ErrorCode.INVALID_INPUT, "初始密码状态必须随新密码一起修改")
            ensure_username_change(
                username_changed=username_key != user.username_key,
                password_hash_supplied=raw_password is not None,
            )
            new_is_admin = bool(changes.get("is_admin", user.is_admin))
            ensure_user_role_change(
                actor_id=principal.user.id,
                target_id=user.id,
                actor_role=principal.user.role,
                current_is_admin=user.is_admin,
                new_is_admin=new_is_admin,
                target_active=user.status is AccountStatus.ACTIVE,
                admin_count=await repository.count_active_admins(),
            )
            quota = await repository.get_quota(user.id)
            new_quota_bytes = int(cast(int, changes.get("quota_bytes", user.quota_bytes)))
            ensure_quota_change(
                quota_bytes=new_quota_bytes,
                used_bytes=quota.used_bytes,
                reserved_bytes=quota.reserved_bytes,
            )
            status = await self._updated_status(
                principal=principal,
                repository=repository,
                user=user,
                requested=changes.get("status"),
                password_changed=raw_password is not None,
            )
            now_ms = self.clock_ms()
            await repository.update_user(
                user_id=user.id,
                username=username,
                username_key=username_key,
                password_hash=user.password_hash,
                is_admin=new_is_admin,
                quota_bytes=new_quota_bytes,
                is_initial_password=user.is_initial_password,
                status=status,
                now_ms=now_ms,
            )
            if raw_password is not None:
                changed = await repository.change_password(
                    user_id=user.id,
                    expected_generation=user.credential_generation,
                    password_hash=cast(str, new_hash),
                    is_initial_password=bool(changes.get("is_initial_password", True)),
                    status=status,
                    now_ms=now_ms,
                )
                if not changed:
                    raise DomainError(ErrorCode.INVALID_STATE, "用户凭证已变化，请重试")
                await repository.revoke_user_sessions(user_id=user.id, now_ms=now_ms)
                reason = RevocationReason.PASSWORD_CHANGED
            elif status is AccountStatus.FROZEN:
                await repository.revoke_user_sessions(user_id=user.id, now_ms=now_ms)
                reason = RevocationReason.FROZEN
            view = await self._view(repository, await repository.get_user(user.id))
        if reason is not None:
            self._publish_revocation(SessionRevocation(user_id=user_id, reason=reason))
        return view

    async def _updated_status(
        self,
        *,
        principal: Principal,
        repository: AccountRepositoryPort,
        user: User,
        requested: object,
        password_changed: bool,
    ) -> AccountStatus:
        status = user.status
        if requested is not None:
            try:
                target = AccountStatus(str(requested))
            except ValueError:
                raise DomainError(ErrorCode.INVALID_INPUT, "账号状态只能改为正常或冻结") from None
            ensure_user_status_change(
                actor_id=principal.user.id,
                target_id=user.id,
                actor_role=principal.user.role,
                current=user.status,
                new=target,
                target_is_admin=user.is_admin,
                active_admin_count=await repository.count_active_admins(),
            )
            status = target
        if password_changed:
            status = status_after_password_reset(status)
        return status

    async def reset_password(
        self, principal: Principal, *, user_id: int
    ) -> tuple[UserView, str]:
        """管理员随机重置：生成一次性密码，写入哈希并按状态表恢复账号，随后撤销旧会话。"""
        self._require_admin(principal, Permission.MANAGE_USERS)
        temporary_password = self.credentials.new_temporary_password()
        async with self.read_factory() as read:
            user = await self.repository_factory(read).get_user(user_id)
            if user.pending_delete:
                raise DomainError(ErrorCode.INVALID_STATE, "待删除用户不能重置密码")
        derived = await asyncio.to_thread(
            self.credentials.derive_password_hash,
            username=user.username,
            password=temporary_password,
        )
        new_hash = await asyncio.to_thread(self.credentials.hash_password, derived)
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            # 写事务内复核：只读会话之后被标记删除的不能再重置，代数变化由条件更新拦下。
            current = await repository.get_user(user_id)
            if current.pending_delete:
                raise DomainError(ErrorCode.INVALID_STATE, "待删除用户不能重置密码")
            changed = await repository.change_password(
                user_id=user.id,
                expected_generation=user.credential_generation,
                password_hash=new_hash,
                is_initial_password=True,
                status=status_after_password_reset(current.status),
                now_ms=now_ms,
            )
            if not changed:
                raise DomainError(ErrorCode.INVALID_STATE, "用户凭证已变化，请重试")
            await repository.revoke_user_sessions(user_id=user.id, now_ms=now_ms)
            view = await self._view(repository, await repository.get_user(user.id))
        self._publish_revocation(
            SessionRevocation(user_id=user_id, reason=RevocationReason.PASSWORD_CHANGED)
        )
        return view, temporary_password

    async def delete_user(self, principal: Principal, *, user_id: int) -> None:
        self._require_admin(principal, Permission.MANAGE_USERS)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            user = await repository.get_user(user_id)
            ensure_user_delete(
                actor_id=principal.user.id,
                target_id=user.id,
                actor_role=principal.user.role,
                target_is_admin=user.is_admin,
                target_active=user.status is AccountStatus.ACTIVE and not user.pending_delete,
                admin_count=await repository.count_active_admins(),
            )
            await repository.mark_pending_delete(user_id=user.id, now_ms=self.clock_ms())
        self._publish_revocation(
            SessionRevocation(user_id=user_id, reason=RevocationReason.DELETED)
        )


    async def authenticate_rpc_secret(self, raw_secret: str) -> Principal:
        """External RPC clients authenticate with the per-user RPC secret (ACC-10)."""
        if not raw_secret.isascii():
            raise _authentication_failed()
        async with self.read_factory() as read:
            candidates = await self.repository_factory(read).list_rpc_enabled_users(
                prefix=raw_secret[:12]
            )
        for user in candidates:
            if user.pending_delete or user.status is not AccountStatus.ACTIVE:
                continue
            ciphertext = user.rpc_secret_ciphertext
            if ciphertext is None:
                continue
            try:
                secret = self.credentials.decrypt(ciphertext)
            except DomainError:
                # 密文不可解（pepper 轮换或数据损坏）：该用户不可能匹配，不能阻断其他用户。
                logger.warning("RPC 密文无法解密，跳过该用户 user_id=%s", user.id)
                continue
            if hmac.compare_digest(secret.encode("utf-8"), raw_secret.encode("utf-8")):
                return Principal(user, CredentialKind.RPC_SECRET)
        raise _authentication_failed()

    def _rpc_access_from_user(self, user: User) -> RpcAccess:
        ciphertext = user.rpc_secret_ciphertext
        if ciphertext is None:
            return RpcAccess(False, None, None)
        return RpcAccess(
            True,
            user.rpc_secret_prefix,
            self.credentials.decrypt(ciphertext),
        )

    async def rpc_access(self, principal: Principal) -> RpcAccess:
        require_session(principal.kind)
        return self._rpc_access_from_user(principal.user)

    async def set_rpc_access(self, principal: Principal, *, enabled: bool) -> RpcAccess:
        require_session(principal.kind)
        if enabled and principal.user.rpc_secret_ciphertext is not None:
            return await self.rpc_access(principal)
        if not enabled and principal.user.rpc_secret_ciphertext is None:
            return RpcAccess(False, None, None)
        raw_secret = self.credentials.new_rpc_secret() if enabled else None
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            written = await repository.set_rpc_secret(
                user_id=principal.user.id,
                ciphertext=(
                    self.credentials.encrypt(raw_secret) if raw_secret is not None else None
                ),
                prefix=raw_secret[:12] if raw_secret is not None else None,
                now_ms=self.clock_ms(),
                conditional=enabled,
            )
            if not written:
                current = await repository.get_user(principal.user.id)
                return self._rpc_access_from_user(current)
        return RpcAccess(
            enabled,
            raw_secret[:12] if raw_secret is not None else None,
            raw_secret,
        )

    async def refresh_rpc_access(self, principal: Principal) -> RpcAccess:
        require_session(principal.kind)
        expected_ciphertext = principal.user.rpc_secret_ciphertext
        if expected_ciphertext is None:
            raise DomainError(ErrorCode.INVALID_STATE, "RPC 访问尚未开启")
        raw_secret = self.credentials.new_rpc_secret()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            written = await repository.set_rpc_secret(
                user_id=principal.user.id,
                ciphertext=self.credentials.encrypt(raw_secret),
                prefix=raw_secret[:12],
                now_ms=self.clock_ms(),
                expected_ciphertext=expected_ciphertext,
            )
            if not written:
                current = await repository.get_user(principal.user.id)
                return self._rpc_access_from_user(current)
        return RpcAccess(True, raw_secret[:12], raw_secret)

    async def invalidate_credentials(
        self, principal: Principal, *, confirmation: str
    ) -> tuple[int, int]:
        self._require_admin(principal, Permission.INVALIDATE_CREDENTIALS)
        require_credential_invalidation(confirmation)
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).invalidate_credentials()

    def _publish_revocation(self, revocation: SessionRevocation) -> None:
        if self.revocation_bus is not None:
            self.revocation_bus.publish(revocation)

    async def cleanup_pending_users(self) -> CleanupReport:
        deleted = 0
        busy = 0
        failed = 0
        after_id = 0
        # 键集分页：失败或已被别处删除的用户也推进游标，空页结束本轮，下一轮从 0 重试。
        while page := await self._pending_users_page(after_id):
            for user_id in page:
                try:
                    for cleanup in self.cleanup_ports:
                        await cleanup.cleanup_user(user_id)
                    async with self.uow_factory() as uow:
                        if await self.repository_factory(uow).hard_delete_user(user_id):
                            deleted += 1
                except DomainError as error:
                    if error.code is ErrorCode.CONTENT_BUSY:
                        busy += 1
                    else:
                        failed += 1
                        logger.warning(
                            "用户清理未完成 user_id=%s error_code=%s", user_id, error.code
                        )
                except Exception as error:  # noqa: BLE001  # 单个用户失败不能阻断其他清理
                    failed += 1
                    logger.warning(
                        "用户清理异常 user_id=%s error_type=%s", user_id, type(error).__name__
                    )
            after_id = page[-1]
        return CleanupReport(deleted, busy, failed)

    async def _pending_users_page(self, after_id: int) -> list[int]:
        # 只读会话在处理本页之前归还，不与写事务嵌套。
        async with self.read_factory() as read:
            return await self.repository_factory(read).list_pending_users(
                after_id=after_id, limit=PENDING_USERS_PAGE_SIZE
            )

    async def cleanup_expired_sessions(self) -> None:
        now_ms = self.clock_ms()
        # 只读预判：没有过期会话就不开写事务。
        async with self.read_factory() as read:
            if not await self.repository_factory(read).count_expired_sessions(now_ms):
                return
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).delete_expired_sessions(now_ms)

    async def run_deletion_worker(self) -> None:
        while True:
            await self.cleanup_pending_users()
            await self.cleanup_expired_sessions()
            await self.sleep(self.poll_interval_seconds)

    @staticmethod
    def available_bytes(view: UserView) -> int:
        return available_user_bytes(view.quota)
