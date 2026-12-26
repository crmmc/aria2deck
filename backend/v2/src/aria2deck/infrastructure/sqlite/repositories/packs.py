from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy import (
    ColumnElement,
    LargeBinary,
    Row,
    String,
    bindparam,
    case,
    cast,
    delete,
    func,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from ....application.packs.models import (
    PackAdmissionSource,
    PackJobRecord,
    PackSourceRecord,
    ReusablePackOutput,
)
from ....domain.content import (
    ContentDeletionState,
    ContentKind,
    canonical_storage_path,
    content_identity,
    pack_generation,
    validate_display_name,
)
from ....domain.downloads import allocate_download_display_name
from ....domain.errors import DomainError, ErrorCode
from ....domain.packs import (
    ArchiveEntrySummary,
    PackProgress,
    PackSourceSnapshot,
    PackStatus,
    PackStep,
    PreparedOutput,
    prepare_output,
    require_pack_output_within_budget,
    transition_pack,
    validate_prepared_values,
)
from ....domain.quota import PhysicalPack
from ..schema import (
    content_entries,
    content_objects,
    pack_jobs,
    pack_sources,
    user_files,
    users,
)
from .content import ContentRepository
from .quota import QuotaRepository


def _due(now_ms: int) -> ColumnElement[bool]:
    return or_(
        pack_jobs.c.next_attempt_at_ms.is_(None), pack_jobs.c.next_attempt_at_ms <= now_ms
    )


def _dispatch_indexed() -> ColumnElement[bool]:
    """以字面量复述 `ix_pack_jobs_dispatch` 的部分索引条件。

    SQLite 只在查询条件能证明蕴含索引 WHERE 时才用部分索引，这里有两层要求：
    `status = 'packing'` 单独出现不足以证明落在 `status IN ('pending','packing')` 之内，
    必须补一条恒真合取项；这条合取项的 IN 列表又必须以字面量下发，绑定参数形式
    （`IN (?, ?)`）不满足谓词精确匹配，计划照样退化为 `SCAN pack_jobs`。

    合取值取自 PackStatus 常量而非外部输入，转义由 SQLAlchemy 的 literal_execute 负责。
    """
    return pack_jobs.c.status.in_(
        [
            bindparam(f"dispatch_status_{index}", status.value, type_=String, literal_execute=True)
            for index, status in enumerate((PackStatus.PENDING, PackStatus.PACKING))
        ]
    )


def _no_packing_exists() -> ColumnElement[bool]:
    return not_(
        select(pack_jobs.c.id)
        .where(pack_jobs.c.status == PackStatus.PACKING)
        .where(_dispatch_indexed())
        .exists()
    )


class PackRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def create_job(
        self,
        *,
        owner_id: int,
        output_name: str,
        pack_format: str,
        source_size: int,
        reserved_bytes: int,
        physical_reserved_bytes: int,
        delete_source: bool,
        now_ms: int,
        signature: str | None = None,
    ) -> int:
        name = validate_display_name(output_name)
        if min(source_size, reserved_bytes, physical_reserved_bytes) < 0:
            raise DomainError(ErrorCode.INVALID_INPUT, "打包大小或预留不能为负数")
        await self._require_active_owner(owner_id)
        result = await self.connection.execute(
            pack_jobs.insert().values(
                owner_id=owner_id,
                output_name=name,
                pack_format=pack_format,
                source_size=source_size,
                reserved_bytes=reserved_bytes,
                physical_reserved_bytes=physical_reserved_bytes,
                delete_source=delete_source,
                signature=signature,
                created_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        return int(result.inserted_primary_key[0])

    async def _require_active_owner(self, owner_id: int) -> None:
        """新建与挂接两条创建路径共用：账号不存在或正在删除时拒绝在事务内新增引用与配额结算。"""
        owner = (
            await self.connection.execute(
                select(users.c.pending_delete).where(users.c.id == owner_id)
            )
        ).first()
        if owner is None:
            raise DomainError(ErrorCode.NOT_FOUND, "打包任务的用户不存在")
        if bool(owner.pending_delete):
            raise DomainError(ErrorCode.CONTENT_PENDING_DELETE, "账号正在删除，不能创建打包任务")

    def _job(self, row: Row[Any]) -> PackJobRecord:
        return PackJobRecord(
            id=int(row.id),
            owner_id=int(row.owner_id),
            status=PackStatus(row.status),
            step=None if row.step is None else PackStep(row.step),
            step_progress=int(row.step_progress),
            step_started_at_ms=(
                None if row.step_started_at_ms is None else int(row.step_started_at_ms)
            ),
            output_name=str(row.output_name),
            pack_format=str(row.pack_format),
            source_size=int(row.source_size),
            reserved_bytes=int(row.reserved_bytes),
            physical_reserved_bytes=int(row.physical_reserved_bytes),
            delete_source=bool(row.delete_source),
            prepared=validate_prepared_values(row.prepared_path, row.prepared_size, row.prepared_digest),
            retry_count=int(row.retry_count),
            next_attempt_at_ms=(
                None if row.next_attempt_at_ms is None else int(row.next_attempt_at_ms)
            ),
            error_code=row.error_code,
            cleanup_pending=bool(row.cleanup_pending),
            output_content_id=(
                None if row.output_content_id is None else int(row.output_content_id)
            ),
            output_content_key=row.content_key,
            signature=row.signature,
            created_at_ms=int(row.created_at_ms),
            updated_at_ms=int(row.updated_at_ms),
            finished_at_ms=None if row.finished_at_ms is None else int(row.finished_at_ms),
        )

    async def get_job(self, pack_id: int) -> PackJobRecord:
        row = (
            await self.connection.execute(
                select(pack_jobs, content_objects.c.content_key)
                .select_from(
                    pack_jobs.outerjoin(
                        content_objects, content_objects.c.id == pack_jobs.c.output_content_id
                    )
                )
                .where(pack_jobs.c.id == pack_id)
            )
        ).first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "打包任务不存在")
        return self._job(row)

    async def list_packing_jobs(self) -> list[PackJobRecord]:
        rows = (
            await self.connection.execute(
                select(pack_jobs, content_objects.c.content_key)
                .select_from(
                    pack_jobs.outerjoin(
                        content_objects, content_objects.c.id == pack_jobs.c.output_content_id
                    )
                )
                .where(pack_jobs.c.status == PackStatus.PACKING)
                .where(_dispatch_indexed())
                .order_by(pack_jobs.c.id)
            )
        ).all()
        return [self._job(row) for row in rows]

    async def list_recent_jobs(self, *, user_id: int, limit: int) -> list[PackJobRecord]:
        rows = (
            await self.connection.execute(
                select(pack_jobs, content_objects.c.content_key)
                .select_from(
                    pack_jobs.outerjoin(
                        content_objects, content_objects.c.id == pack_jobs.c.output_content_id
                    )
                )
                .where(pack_jobs.c.owner_id == user_id)
                .order_by(pack_jobs.c.id.desc())
                .limit(limit)
            )
        ).all()
        return [self._job(row) for row in rows]

    async def list_admission_sources(
        self, *, user_id: int, user_file_ids: list[int]
    ) -> list[PackAdmissionSource]:
        if not user_file_ids:
            return []
        rows = (
            await self.connection.execute(
                select(
                    user_files.c.id,
                    user_files.c.content_id,
                    content_objects.c.content_key,
                    user_files.c.display_name,
                    user_files.c.created_at_ms,
                    content_objects.c.size,
                    content_objects.c.kind,
                    content_objects.c.storage_path,
                    content_objects.c.digest,
                    content_objects.c.deletion_state,
                )
                .select_from(
                    user_files.join(content_objects, content_objects.c.id == user_files.c.content_id)
                )
                .where(user_files.c.user_id == user_id)
                .where(user_files.c.id.in_(user_file_ids))
                .order_by(user_files.c.id)
            )
        ).all()
        return [
            PackAdmissionSource(
                user_file_id=int(row.id),
                content_id=int(row.content_id),
                content_key=str(row.content_key),
                display_name=str(row.display_name),
                created_at_ms=int(row.created_at_ms),
                size=int(row.size),
                kind=ContentKind(row.kind),
                storage_path=str(row.storage_path),
                digest=str(row.digest),
                deletion_state=ContentDeletionState(row.deletion_state),
            )
            for row in rows
        ]

    async def find_active_job_id_by_signature(
        self, *, owner_id: int, signature: str
    ) -> int | None:
        """同用户同签名且仍在排队或执行的任务：重复提交直接返回它，不新建任务。"""
        value = (
            await self.connection.execute(
                select(pack_jobs.c.id)
                .where(pack_jobs.c.owner_id == owner_id)
                .where(pack_jobs.c.signature == signature)
                .where(pack_jobs.c.status.in_([PackStatus.PENDING, PackStatus.PACKING]))
                .order_by(pack_jobs.c.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return None if value is None else int(value)

    async def find_reusable_output(self, signature: str) -> ReusablePackOutput | None:
        """同签名 DONE 任务中输出仍为 ACTIVE 的最早产物；待删除输出不承接新引用（B5）。"""
        row = (
            await self.connection.execute(
                select(pack_jobs.c.output_content_id, content_objects.c.size)
                .select_from(
                    pack_jobs.join(
                        content_objects,
                        content_objects.c.id == pack_jobs.c.output_content_id,
                    )
                )
                .where(pack_jobs.c.signature == signature)
                .where(pack_jobs.c.status == PackStatus.DONE)
                .where(content_objects.c.deletion_state == ContentDeletionState.ACTIVE)
                .order_by(pack_jobs.c.id)
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        return ReusablePackOutput(content_id=int(row.output_content_id), size=int(row.size))

    async def attach_completed_job(
        self,
        *,
        owner_id: int,
        output_name: str,
        pack_format: str,
        signature: str,
        delete_source: bool,
        source_size: int,
        sources: list[PackSourceSnapshot],
        output: ReusablePackOutput,
        now_ms: int,
        occupied_names: Collection[str],
    ) -> int:
        """为请求者新建一条 DONE 记录挂接既有产物：不压缩、不预留，配额按本次引用结算。

        该用户已有同 content 的 user_files 行时沿用该文件的显示名、不再 add_user_file；
        尚无此内容时按下载注册同一份占用定义分配名后新增引用，不再迟到撞唯一约束。
        """
        await self._require_active_owner(owner_id)
        content = ContentRepository(self.connection)
        existing_file_id = await content.find_user_file(
            user_id=owner_id, content_id=output.content_id
        )
        already_owned = existing_file_id is not None
        if existing_file_id is not None:
            name = (
                await content.get_user_file(user_id=owner_id, file_id=existing_file_id)
            ).display_name
        else:
            name = allocate_download_display_name(output_name, occupied_names)
            await content.add_user_file(
                user_id=owner_id, content_id=output.content_id, display_name=name, now_ms=now_ms
            )
        await QuotaRepository(self.connection).complete_download(
            owner_id, 0, content_size=output.size, already_owned=already_owned
        )
        pack_id = int(
            (
                await self.connection.execute(
                    pack_jobs.insert().values(
                        owner_id=owner_id,
                        status=PackStatus.DONE,
                        step_progress=100,
                        pack_format=pack_format,
                        output_name=name,
                        source_size=source_size,
                        reserved_bytes=0,
                        physical_reserved_bytes=0,
                        output_content_id=output.content_id,
                        delete_source=delete_source,
                        cleanup_pending=delete_source,
                        signature=signature,
                        created_at_ms=now_ms,
                        updated_at_ms=now_ms,
                        finished_at_ms=now_ms,
                    )
                )
            ).inserted_primary_key[0]
        )
        for snapshot in sources:
            await self.add_source(pack_id, snapshot)
        if not delete_source:
            await self.mark_sources_kept(pack_id)
        return pack_id

    async def list_content_summaries(
        self, *, content_ids: list[int]
    ) -> dict[int, ArchiveEntrySummary]:
        """Aggregate directory entries per content id: one row per distinct content.

        Returns no row for a content without entries (an empty directory), so callers
        must treat a missing key as a zero summary rather than as projection drift.
        """
        if not content_ids:
            return {}
        path_bytes = func.length(cast(content_entries.c.path, LargeBinary))
        is_directory = content_entries.c.entry_kind == ContentKind.DIRECTORY
        rows = (
            await self.connection.execute(
                select(
                    content_entries.c.content_id,
                    func.count().label("entry_count"),
                    func.coalesce(func.sum(path_bytes), 0).label("path_bytes"),
                    func.coalesce(
                        func.sum(case((is_directory, 0), else_=content_entries.c.size)), 0
                    ).label("file_bytes"),
                    func.coalesce(func.sum(case((is_directory, 1), else_=0)), 0).label(
                        "directory_count"
                    ),
                    func.coalesce(
                        func.max(path_bytes + case((is_directory, 1), else_=0)), 0
                    ).label("max_path_bytes"),
                )
                .select_from(content_entries)
                .where(content_entries.c.content_id.in_(content_ids))
                .group_by(content_entries.c.content_id)
            )
        ).all()
        return {
            int(row.content_id): ArchiveEntrySummary(
                entry_count=int(row.entry_count),
                path_bytes=int(row.path_bytes),
                file_bytes=int(row.file_bytes),
                directory_count=int(row.directory_count),
                max_path_bytes=int(row.max_path_bytes),
            )
            for row in rows
        }

    async def list_active_physical(self) -> list[PhysicalPack]:
        rows = (
            await self.connection.execute(
                select(
                    pack_jobs.c.status,
                    pack_jobs.c.physical_reserved_bytes,
                    pack_jobs.c.prepared_size,
                ).where(pack_jobs.c.status.in_([PackStatus.PENDING, PackStatus.PACKING]))
            )
        ).all()
        return [
            PhysicalPack(
                status=PackStatus(row.status),
                output_reservation=int(row.physical_reserved_bytes),
                prepared_bytes=int(row.prepared_size or 0),
            )
            for row in rows
        ]

    async def next_due_pending_id(self, *, now_ms: int) -> int | None:
        """认领查找：全局有 packing 任务时不出候选，否则取最早到期的 pending。

        只读预判与 claim_next_pending 共用；全局无 packing 的重申仍写在认领 UPDATE 里。
        """
        candidate = (
            await self.connection.execute(
                select(pack_jobs.c.id)
                .where(pack_jobs.c.status == PackStatus.PENDING)
                .where(_dispatch_indexed())
                .where(_due(now_ms))
                .where(_no_packing_exists())
                # 保留 ORDER BY id：去掉它会改变多个到期候选之间的选取顺序。
                .order_by(pack_jobs.c.id)
                .limit(1)
            )
        ).first()
        return None if candidate is None else int(candidate.id)

    async def claim_next_pending(self, *, now_ms: int) -> int | None:
        """Claim the oldest due pending job; a global packing job blocks new claims."""
        candidate = await self.next_due_pending_id(now_ms=now_ms)
        if candidate is None:
            return None
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == candidate)
            .where(pack_jobs.c.status == PackStatus.PENDING)
            .where(_due(now_ms))
            .where(_no_packing_exists())
            .values(
                status=PackStatus.PACKING,
                step=PackStep.VALIDATING,
                step_progress=0,
                step_started_at_ms=now_ms,
                next_attempt_at_ms=None,
                updated_at_ms=now_ms,
            )
        )
        return candidate if result.rowcount == 1 else None

    async def update_step(
        self, pack_id: int, *, from_step: PackStep, to_step: PackStep, now_ms: int
    ) -> bool:
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .where(pack_jobs.c.step == from_step)
            .values(
                step=to_step,
                step_progress=0,
                step_started_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        return result.rowcount == 1

    async def update_step_progress(
        self, pack_id: int, *, step: PackStep, progress: int, now_ms: int
    ) -> bool:
        PackProgress(PackStatus.PACKING, step, progress)  # 校验 0..100
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .where(pack_jobs.c.step == step)
            .values(step_progress=progress, updated_at_ms=now_ms)
        )
        return result.rowcount == 1

    async def set_prepared(self, pack_id: int, prepared: PreparedOutput, *, now_ms: int) -> None:
        validated = validate_prepared_values(prepared.path, prepared.size, prepared.digest)
        job = await self.get_job(pack_id)
        candidate = prepare_output(
            PackProgress(job.status, job.step, job.step_progress),
            path=validated.path,
            size=validated.size,
            digest=validated.digest,
        )
        require_pack_output_within_budget(candidate.size, job.reserved_bytes)
        if job.prepared is not None:
            if job.prepared == candidate:
                return
            raise DomainError(ErrorCode.INVALID_STATE, "prepared 输出与已登记结果不一致")
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .where(pack_jobs.c.step == PackStep.VERIFYING)
            .where(pack_jobs.c.prepared_path.is_(None))
            .values(
                prepared_path=candidate.path,
                prepared_size=candidate.size,
                prepared_digest=candidate.digest,
                updated_at_ms=now_ms,
            )
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "打包状态或 prepared 输出已变化，请重试")

    async def requeue_transient(
        self,
        pack_id: int,
        *,
        delay_ms: int,
        now_ms: int,
        discard_prepared: bool = False,
    ) -> bool:
        if delay_ms < 0:
            raise DomainError(ErrorCode.INVALID_INPUT, "重试延迟不能为负数")
        values: dict[str, object] = {
            "status": PackStatus.PENDING,
            "step": None,
            "step_progress": 0,
            "step_started_at_ms": None,
            "retry_count": pack_jobs.c.retry_count + 1,
            "next_attempt_at_ms": now_ms + delay_ms,
            "updated_at_ms": now_ms,
        }
        if discard_prepared:
            # 同事务清掉不可用的 prepared 登记，下一次领取必须重新压缩。
            values |= {"prepared_path": None, "prepared_size": None, "prepared_digest": None}
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .values(**values)
        )
        return result.rowcount == 1

    async def mark_sources_kept(self, pack_id: int) -> int:
        """终态且不再删源的任务：释放来源对文件删除的占用。"""
        result = await self.connection.execute(
            update(pack_sources)
            .where(pack_sources.c.pack_id == pack_id)
            .where(pack_sources.c.cleanup_status == "pending")
            .values(cleanup_status="kept", cleanup_error_code=None)
        )
        return int(result.rowcount)

    async def fail_job(self, pack_id: int, *, error_code: str, now_ms: int) -> bool:
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .values(
                status=PackStatus.FAILED,
                step=None,
                step_progress=0,
                step_started_at_ms=None,
                reserved_bytes=0,
                physical_reserved_bytes=0,
                error_code=error_code,
                finished_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        if result.rowcount == 1:
            await self.mark_sources_kept(pack_id)
        return result.rowcount == 1

    async def mark_cancelled(self, pack_id: int, *, now_ms: int) -> bool:
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status.in_([PackStatus.PENDING, PackStatus.PACKING]))
            .values(
                status=PackStatus.CANCELLED,
                step=None,
                step_progress=0,
                step_started_at_ms=None,
                prepared_path=None,
                prepared_size=None,
                prepared_digest=None,
                reserved_bytes=0,
                physical_reserved_bytes=0,
                finished_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        if result.rowcount == 1:
            await self.mark_sources_kept(pack_id)
        return result.rowcount == 1

    async def output_storage_path(self, digest: str, pack_id: int) -> str:
        """决定打包产物的安装目标：复用 ACTIVE 对象路径，或为旧代际仍在场时的本任务代际位。

        产物登记必须与安装指向同一路径，所以调用方把这个决策结果一路传到
        install_prepared 与 complete_job；complete_job 登记的是实际安装的路径。
        """
        content = ContentRepository(self.connection)
        identity = content_identity(ContentKind.FILE, digest)
        existing = await content.find_object_by_key(identity.key)
        if existing is not None:
            return existing.storage_path
        if await content.has_retired_object(identity.key):
            # shortcut: pack 主键被复用且上一代际尚未 finalize 时，路径唯一约束让建行以
            # DUPLICATE_RESOURCE 失败并确定性收尾，上一代际删除后重试即成功。
            return canonical_storage_path(
                ContentKind.FILE, digest, generation=pack_generation(pack_id)
            )
        return canonical_storage_path(ContentKind.FILE, digest)

    async def content_registered_at(self, storage_path: str) -> bool:
        """该物理路径是否被 ACTIVE 内容行引用（安装后回收的安全前提，删除态记录不算）。"""
        existing = await ContentRepository(self.connection).find_by_storage_path(storage_path)
        return existing is not None and existing.deletion_state is ContentDeletionState.ACTIVE

    async def complete_job(self, pack_id: int, *, now_ms: int, storage_path: str) -> int:
        """Atomically install the output reference and convert reservation to used bytes.

        `storage_path` 必须是实际安装结果（或补登记时探测命中的规范位）：登记路径与安装路径
        不一致会把行写到没有字节的地方。ACTIVE 同键对象直接复用（含不同代际路径的去重），
        不再等待删除态旧对象。
        """
        job = await self.get_job(pack_id)
        if job.status is not PackStatus.PACKING or job.prepared is None:
            raise DomainError(ErrorCode.INVALID_STATE, "打包任务尚未完成最终验收")
        require_pack_output_within_budget(job.prepared.size, job.reserved_bytes)
        digest = job.prepared.digest
        content = ContentRepository(self.connection)
        existing = await content.find_object_by_key(f"file:{digest}")
        if existing is None:
            content_id = await content.create_object(
                kind="file",
                digest=digest,
                size=job.prepared.size,
                storage_path=storage_path,
                now_ms=now_ms,
            )
        else:
            if existing.size != job.prepared.size:
                raise DomainError(ErrorCode.INVALID_STATE, "输出内容身份与现有对象冲突")
            content_id = existing.id
        already_owned = (
            await content.find_user_file(user_id=job.owner_id, content_id=content_id) is not None
        )
        if not already_owned:
            await content.add_user_file(
                user_id=job.owner_id,
                content_id=content_id,
                display_name=job.output_name,
                now_ms=now_ms,
            )
        await QuotaRepository(self.connection).complete_download(
            job.owner_id,
            job.reserved_bytes,
            content_size=job.prepared.size,
            already_owned=already_owned,
        )
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.status == PackStatus.PACKING)
            .values(
                status=PackStatus.DONE,
                step=None,
                step_progress=100,
                step_started_at_ms=None,
                reserved_bytes=0,
                physical_reserved_bytes=0,
                output_content_id=content_id,
                cleanup_pending=job.delete_source,
                finished_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "打包状态已变化，完成转换失败")
        if not job.delete_source:
            await self.mark_sources_kept(pack_id)
        return content_id

    async def add_source(self, pack_id: int, snapshot: PackSourceSnapshot) -> int:
        try:
            result = await self.connection.execute(
                pack_sources.insert().values(
                    pack_id=pack_id,
                    source_user_file_id=snapshot.user_file_id,
                    source_content_id=snapshot.content_id,
                    content_key=snapshot.content_key,
                    display_name=snapshot.display_name,
                    source_created_at_ms=snapshot.created_at_ms,
                    source_size=snapshot.size,
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "打包来源快照重复或任务不存在") from None
        return int(result.inserted_primary_key[0])

    async def get_source(self, source_id: int) -> PackSourceRecord:
        row = (
            await self.connection.execute(select(pack_sources).where(pack_sources.c.id == source_id))
        ).first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "打包来源不存在")
        snapshot = PackSourceSnapshot(
            user_file_id=int(row.source_user_file_id),
            content_id=int(row.source_content_id),
            content_key=str(row.content_key),
            display_name=str(row.display_name),
            created_at_ms=int(row.source_created_at_ms),
            size=int(row.source_size),
        )
        return PackSourceRecord(
            int(row.id), int(row.pack_id), snapshot, str(row.cleanup_status), row.cleanup_error_code
        )

    async def list_sources(self, pack_id: int) -> list[PackSourceRecord]:
        rows = (
            await self.connection.execute(
                select(pack_sources).where(pack_sources.c.pack_id == pack_id).order_by(pack_sources.c.id)
            )
        ).all()
        records: list[PackSourceRecord] = []
        for row in rows:
            snapshot = PackSourceSnapshot(
                user_file_id=int(row.source_user_file_id),
                content_id=int(row.source_content_id),
                content_key=str(row.content_key),
                display_name=str(row.display_name),
                created_at_ms=int(row.source_created_at_ms),
                size=int(row.source_size),
            )
            records.append(
                PackSourceRecord(
                    int(row.id), int(row.pack_id), snapshot, str(row.cleanup_status), row.cleanup_error_code
                )
            )
        return records

    async def count_pending_sources(self, pack_id: int) -> int:
        return int(
            (
                await self.connection.execute(
                    select(func.count())
                    .select_from(pack_sources)
                    .where(pack_sources.c.pack_id == pack_id)
                    .where(pack_sources.c.cleanup_status == "pending")
                )
            ).scalar_one()
        )

    async def set_source_cleanup(
        self, source_id: int, *, status: str, error_code: str | None = None
    ) -> bool:
        if status not in ("deleted", "kept"):
            raise DomainError(ErrorCode.INVALID_INPUT, "来源清理状态无效")
        result = await self.connection.execute(
            update(pack_sources)
            .where(pack_sources.c.id == source_id)
            .where(pack_sources.c.cleanup_status == "pending")
            .values(cleanup_status=status, cleanup_error_code=error_code)
        )
        return result.rowcount == 1

    async def list_cleanup_pending_jobs(self) -> list[PackJobRecord]:
        rows = (
            await self.connection.execute(
                select(pack_jobs, content_objects.c.content_key)
                .select_from(
                    pack_jobs.outerjoin(
                        content_objects, content_objects.c.id == pack_jobs.c.output_content_id
                    )
                )
                .where(pack_jobs.c.cleanup_pending)
                .order_by(pack_jobs.c.id)
            )
        ).all()
        return [self._job(row) for row in rows]

    async def finish_source_cleanup(self, pack_id: int, *, now_ms: int) -> bool:
        pending = await self.count_pending_sources(pack_id)
        if pending:
            raise DomainError(ErrorCode.INVALID_STATE, "仍有来源未完成清理")
        result = await self.connection.execute(
            update(pack_jobs)
            .where(pack_jobs.c.id == pack_id)
            .where(pack_jobs.c.cleanup_pending)
            .values(cleanup_pending=False, updated_at_ms=now_ms)
        )
        return result.rowcount == 1

    async def delete_job(self, pack_id: int) -> bool:
        result = await self.connection.execute(
            delete(pack_jobs).where(pack_jobs.c.id == pack_id)
        )
        return result.rowcount == 1

    async def clear_terminal_records(self, *, user_id: int) -> int:
        """清空本人全部终态打包记录（A3）；来源清理未完成的记录保留。"""
        pending_sources = (
            select(pack_sources.c.id)
            .where(pack_sources.c.pack_id == pack_jobs.c.id)
            .where(pack_sources.c.cleanup_status == "pending")
        )
        result = await self.connection.execute(
            delete(pack_jobs)
            .where(pack_jobs.c.owner_id == user_id)
            .where(
                pack_jobs.c.status.in_(
                    (PackStatus.DONE, PackStatus.FAILED, PackStatus.CANCELLED)
                )
            )
            .where(~pending_sources.exists())
        )
        return int(result.rowcount)

    async def list_user_job_ids(self, user_id: int) -> list[int]:
        """列出该用户全部尚未删除的打包记录，含已 cancelled 的记录。"""
        rows = (
            await self.connection.execute(
                select(pack_jobs.c.id)
                .where(pack_jobs.c.owner_id == user_id)
                .order_by(pack_jobs.c.id)
            )
        ).scalars().all()
        return [int(pack_id) for pack_id in rows]

    async def mark_user_jobs_cancelled(self, *, user_id: int, now_ms: int) -> None:
        """把该用户仍在进行中的任务标 cancelled；已终态记录保持原状。"""
        if (
            await self.connection.execute(select(users.c.id).where(users.c.id == user_id))
        ).first() is None:
            return
        rows = (
            await self.connection.execute(
                select(pack_jobs.c.id, pack_jobs.c.status).where(pack_jobs.c.owner_id == user_id)
            )
        ).all()
        for row in rows:
            status = PackStatus(row.status)
            if status not in {PackStatus.PENDING, PackStatus.PACKING}:
                continue
            transition_pack(status, PackStatus.CANCELLED)
            result = await self.connection.execute(
                update(pack_jobs)
                .where(pack_jobs.c.id == row.id)
                .where(pack_jobs.c.status == status)
                .values(
                    status=PackStatus.CANCELLED,
                    step=None,
                    step_progress=0,
                    reserved_bytes=0,
                    physical_reserved_bytes=0,
                    updated_at_ms=now_ms,
                    finished_at_ms=now_ms,
                )
            )
            if result.rowcount != 1:
                raise DomainError(ErrorCode.INVALID_STATE, "打包任务已变化，请重试清理")

    async def delete_user_jobs_and_rebuild_quota(self, *, user_id: int) -> None:
        """删除该用户全部打包记录并在同一 UoW 内重建配额。"""
        if (
            await self.connection.execute(select(users.c.id).where(users.c.id == user_id))
        ).first() is None:
            return
        await self.connection.execute(delete(pack_jobs).where(pack_jobs.c.owner_id == user_id))
        await QuotaRepository(self.connection).rebuild(user_id)
