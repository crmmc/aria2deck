from __future__ import annotations

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from ....application.library.models import LinkRecord
from ....domain.accounts import AccountStatus
from ..schema import download_link_tokens, users


class DownloadLinkRepository:
    """临时下载链接摘要行：只认摘要，原始 token 从不落库。"""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def insert_token(self, *, digest: str, record: LinkRecord) -> None:
        await self.connection.execute(
            download_link_tokens.insert().values(
                token_digest=digest,
                user_id=record.user_id,
                file_id=record.file_id,
                path=record.path,
                credential_generation=record.credential_generation,
                issued_at_ms=record.issued_at_ms,
                last_used_ms=record.last_used_ms,
                max_expires_at_ms=record.max_expires_at_ms,
            )
        )

    async def get_token(self, digest: str) -> LinkRecord | None:
        row = (
            await self.connection.execute(
                select(download_link_tokens).where(
                    download_link_tokens.c.token_digest == digest
                )
            )
        ).first()
        if row is None:
            return None
        return LinkRecord(
            user_id=int(row.user_id),
            file_id=int(row.file_id),
            path=row.path,
            credential_generation=int(row.credential_generation),
            issued_at_ms=int(row.issued_at_ms),
            last_used_ms=int(row.last_used_ms),
            max_expires_at_ms=int(row.max_expires_at_ms),
        )

    async def touch_token(self, *, digest: str, now_ms: int, idle_ms: int) -> bool:
        """滑动续期；记录已撤销或已过期时不动它，返回 False 交给调用方判失效。"""
        result = await self.connection.execute(
            update(download_link_tokens)
            .where(download_link_tokens.c.token_digest == digest)
            .where(download_link_tokens.c.max_expires_at_ms > now_ms)
            .where(download_link_tokens.c.last_used_ms + idle_ms > now_ms)
            .values(last_used_ms=now_ms)
        )
        return result.rowcount == 1

    async def touch_token_for_user(
        self,
        *,
        digest: str,
        user_id: int,
        credential_generation: int,
        now_ms: int,
        idle_ms: int,
    ) -> bool:
        valid_user = (
            select(users.c.id)
            .where(users.c.id == user_id)
            .where(users.c.status == AccountStatus.ACTIVE)
            .where(users.c.pending_delete.is_(False))
            .where(users.c.credential_generation == credential_generation)
            .exists()
        )
        result = await self.connection.execute(
            update(download_link_tokens)
            .where(download_link_tokens.c.token_digest == digest)
            .where(download_link_tokens.c.user_id == user_id)
            .where(
                download_link_tokens.c.credential_generation == credential_generation
            )
            .where(download_link_tokens.c.max_expires_at_ms > now_ms)
            .where(download_link_tokens.c.last_used_ms + idle_ms > now_ms)
            .where(valid_user)
            .values(last_used_ms=now_ms)
        )
        return result.rowcount == 1

    async def purge_expired(self, *, now_ms: int, idle_ms: int) -> int:
        result = await self.connection.execute(
            delete(download_link_tokens).where(
                or_(
                    download_link_tokens.c.max_expires_at_ms <= now_ms,
                    download_link_tokens.c.last_used_ms + idle_ms <= now_ms,
                )
            )
        )
        return int(result.rowcount or 0)
