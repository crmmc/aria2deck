from __future__ import annotations

from typing import Any

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import Select

from ....application.shares.models import ShareMemberView, ShareRecord
from ....domain.errors import DomainError, ErrorCode
from ....domain.shares import (
    Share,
    ShareStatus,
    ensure_share_capacity,
    require_share_available,
    share_status,
)
from ..schema import content_objects, share_links, share_members, user_files


class ShareRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    def _record(self, row: Row[Any]) -> ShareRecord:
        record = row._mapping
        return ShareRecord(
            id=int(record["id"]),
            code=str(record["code"]),
            owner_id=int(record["owner_id"]),
            user_file_id=(
                None if record["user_file_id"] is None else int(record["user_file_id"])
            ),
            file_name=str(record["file_name"]),
            file_size=int(record["file_size"]),
            file_kind=str(record["file_kind"]),
            content_key=record["content_key"],
            password_hash=record["password_hash"],
            expires_at_ms=record["expires_at_ms"],
            revoked_at_ms=record["revoked_at_ms"],
            max_downloads=record["max_downloads"],
            download_count=int(record["download_count"]),
            created_at_ms=int(record["created_at_ms"]),
            file_pending_delete=not record["available"],
            member_count=record["member_count"],
        )

    @staticmethod
    def _active_members() -> Select[Any]:
        return (
            select(share_members.c.member_id, user_files.c.id, user_files.c.display_name, content_objects.c.size)
            .select_from(share_members.join(user_files).join(content_objects))
            .where(share_members.c.share_id == share_links.c.id)
            .where(user_files.c.user_id == share_links.c.owner_id)
            .where(content_objects.c.kind == "file", content_objects.c.deletion_state == "active")
            .correlate(share_links)
        )

    def _shares(self) -> Select[Any]:
        is_group = share_links.c.file_kind == "group"
        member_count = (
            select(func.count()).select_from(share_members)
            .where(share_members.c.share_id == share_links.c.id).scalar_subquery()
        )
        return select(
            share_links,
            case((is_group, self._active_members().exists()), else_=content_objects.c.deletion_state == "active").label("available"),
            case((is_group, member_count)).label("member_count"),
        ).select_from(
            share_links.outerjoin(user_files, user_files.c.id == share_links.c.user_file_id)
            .outerjoin(content_objects, content_objects.c.id == user_files.c.content_id)
        )

    async def get_share(self, share_id: int) -> ShareRecord:
        row = (await self.connection.execute(self._shares().where(share_links.c.id == share_id))).first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "分享不存在")
        return self._record(row)

    async def create_share(
        self,
        *,
        user_id: int,
        user_file_id: int,
        code: str,
        password_hash: str | None,
        expires_at_ms: int | None,
        max_downloads: int | None,
        now_ms: int,
    ) -> int:
        owned = (
            await self.connection.execute(
                select(
                    user_files.c.display_name,
                    content_objects.c.size,
                    content_objects.c.kind,
                    content_objects.c.content_key,
                )
                .select_from(
                    user_files.join(
                        content_objects, content_objects.c.id == user_files.c.content_id
                    )
                )
                .where(user_files.c.id == user_file_id)
                .where(user_files.c.user_id == user_id)
            )
        ).first()
        if owned is None:
            raise DomainError(ErrorCode.NOT_FOUND, "用户文件不存在")
        active_count = sum(
            status is ShareStatus.ACTIVE
            for status in await self.get_share_statuses(user_file_id=user_file_id, now_ms=now_ms)
        )
        ensure_share_capacity(active_count)
        try:
            result = await self.connection.execute(
                share_links.insert().values(
                    code=code,
                    owner_id=user_id,
                    user_file_id=user_file_id,
                    file_name=owned.display_name,
                    file_size=owned.size,
                    file_kind=owned.kind,
                    content_key=owned.content_key,
                    password_hash=password_hash,
                    expires_at_ms=expires_at_ms,
                    max_downloads=max_downloads,
                    created_at_ms=now_ms,
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "分享码已存在或文件引用无效") from None
        return int(result.inserted_primary_key[0])

    async def create_group(
        self,
        *,
        user_id: int,
        user_file_ids: list[int],
        code: str,
        password_hash: str | None,
        expires_at_ms: int | None,
        now_ms: int,
    ) -> int:
        files = (await self.connection.execute(
            select(content_objects.c.kind, content_objects.c.size)
            .select_from(user_files.join(content_objects))
            .where(user_files.c.id.in_(user_file_ids), user_files.c.user_id == user_id)
            .where(content_objects.c.deletion_state == "active")
        )).all()
        if len(files) != len(user_file_ids):
            raise DomainError(ErrorCode.NOT_FOUND, "用户文件不存在")
        if any(file.kind != "file" for file in files):
            raise DomainError(ErrorCode.INVALID_INPUT, "多文件分享只支持普通文件")
        statuses = await self._share_statuses(user_file_ids, now_ms)
        for file_statuses in statuses.values():
            ensure_share_capacity(file_statuses.count(ShareStatus.ACTIVE))
        try:
            result = await self.connection.execute(share_links.insert().values(
                code=code,
                owner_id=user_id,
                file_name="文件组",
                file_size=sum(file.size for file in files),
                file_kind="group",
                password_hash=password_hash,
                expires_at_ms=expires_at_ms,
                created_at_ms=now_ms,
            ))
            share_id = int(result.inserted_primary_key[0])
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "分享码已存在或文件引用无效") from None
        await self.connection.execute(share_members.insert(), [
            {"share_id": share_id, "member_id": member_id, "user_file_id": file_id}
            for member_id, file_id in enumerate(user_file_ids, start=1)
        ])
        return share_id

    async def _share_statuses(
        self, user_file_ids: list[int], now_ms: int
    ) -> dict[int, list[ShareStatus]]:
        direct = select(share_links.c.id, share_links.c.user_file_id).where(
            share_links.c.user_file_id.in_(user_file_ids)
        )
        group = select(share_members.c.share_id, share_members.c.user_file_id).where(
            share_members.c.user_file_id.in_(user_file_ids)
        )
        links = direct.union_all(group).subquery()
        rows = await self.connection.execute(
            select(
                links.c.user_file_id, share_links.c.expires_at_ms, share_links.c.revoked_at_ms,
                share_links.c.max_downloads, share_links.c.download_count, content_objects.c.deletion_state,
            ).select_from(
                links.join(share_links, share_links.c.id == links.c.id)
                .join(user_files, user_files.c.id == links.c.user_file_id)
                .join(content_objects, content_objects.c.id == user_files.c.content_id)
            ).where(share_links.c.owner_id == user_files.c.user_id)
        )
        statuses: dict[int, list[ShareStatus]] = {file_id: [] for file_id in user_file_ids}
        for row in rows:
            statuses[row.user_file_id].append(share_status(Share(
                expires_at_ms=row.expires_at_ms,
                revoked_at_ms=row.revoked_at_ms,
                max_downloads=row.max_downloads,
                download_count=int(row.download_count),
                file_pending_delete=row.deletion_state != "active",
            ), now_ms))
        return statuses

    async def get_share_statuses(self, *, user_file_id: int, now_ms: int) -> list[ShareStatus]:
        return (await self._share_statuses([user_file_id], now_ms))[user_file_id]

    async def list_shares(self, owner_id: int) -> list[ShareRecord]:
        rows = await self.connection.execute(
            self._shares().where(share_links.c.owner_id == owner_id).order_by(share_links.c.id)
        )
        return [self._record(row) for row in rows]

    async def page_shares(
        self,
        owner_id: int,
        *,
        now_ms: int,
        status: ShareStatus | None = None,
        term: str | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[ShareRecord], int]:
        """Owner listing with status/search filter; mapping happens only through share_status."""
        records = await self.list_shares(owner_id)
        if term:
            needle = term.strip().casefold()
            records = [record for record in records if needle in record.file_name.casefold()]
        if status is not None:
            records = [
                record
                for record in records
                if share_status(record.as_domain(), now_ms) is status
            ]
        total = len(records)
        window = records[offset : offset + limit] if limit is not None else records[offset:]
        return window, total

    async def find_share_by_code(self, code: str) -> ShareRecord | None:
        row = (await self.connection.execute(self._shares().where(share_links.c.code == code))).first()
        return None if row is None else self._record(row)

    async def list_members(self, share_id: int) -> list[ShareMemberView]:
        rows = await self.connection.execute(
            self._active_members().where(share_links.c.id == share_id).order_by(share_members.c.member_id)
        )
        return [ShareMemberView(row.member_id, row.display_name, row.size) for row in rows]

    async def member_file_id(self, share_id: int, member_id: int) -> int:
        row = (await self.connection.execute(self._active_members().where(
            share_links.c.id == share_id, share_members.c.member_id == member_id,
        ))).one_or_none()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "分享文件不存在")
        return int(row.id)

    async def revoke_share(self, share_id: int, *, owner_id: int, now_ms: int) -> bool:
        result = await self.connection.execute(
            update(share_links)
            .where(share_links.c.id == share_id)
            .where(share_links.c.owner_id == owner_id)
            .where(share_links.c.revoked_at_ms.is_(None))
            .values(revoked_at_ms=now_ms)
        )
        return result.rowcount == 1

    async def revoke_all_shares(self, owner_id: int, *, now_ms: int) -> int:
        result = await self.connection.execute(
            update(share_links)
            .where(share_links.c.owner_id == owner_id)
            .where(share_links.c.revoked_at_ms.is_(None))
            .values(revoked_at_ms=now_ms)
        )
        return int(result.rowcount)

    async def delete_share(self, share_id: int, *, owner_id: int) -> bool:
        result = await self.connection.execute(
            delete(share_links)
            .where(share_links.c.id == share_id)
            .where(share_links.c.owner_id == owner_id)
        )
        return result.rowcount == 1

    async def count_shares(self, owner_id: int) -> int:
        return int(
            (
                await self.connection.execute(
                    select(func.count())
                    .select_from(share_links)
                    .where(share_links.c.owner_id == owner_id)
                )
            ).scalar_one()
        )

    async def increment_download_count(
        self, share_id: int, *, expected_count: int, now_ms: int
    ) -> None:
        active_file = (
            select(user_files.c.id)
            .select_from(
                user_files.join(content_objects, content_objects.c.id == user_files.c.content_id)
            )
            .where(user_files.c.id == share_links.c.user_file_id)
            .where(content_objects.c.deletion_state == "active")
            .exists()
        )
        result = await self.connection.execute(
            update(share_links)
            .where(share_links.c.id == share_id)
            .where(share_links.c.download_count == expected_count)
            .where(
                (share_links.c.max_downloads.is_(None))
                | (share_links.c.download_count < share_links.c.max_downloads)
            )
            .where(share_links.c.revoked_at_ms.is_(None))
            .where(
                (share_links.c.expires_at_ms.is_(None))
                | (share_links.c.expires_at_ms > now_ms)
            )
            .where(active_file)
            .values(download_count=share_links.c.download_count + 1)
        )
        if result.rowcount == 1:
            return
        current = await self.get_share(share_id)
        require_share_available(current.as_domain(), now_ms)
        raise DomainError(ErrorCode.INVALID_STATE, "分享计数已变化，请重试")
