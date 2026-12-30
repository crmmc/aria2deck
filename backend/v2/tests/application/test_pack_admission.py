from __future__ import annotations

import asyncio
import hashlib
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from aria2deck.application.downloads.commands import prepare_torrent_download
from aria2deck.application.packs.admission import (
    MachineSpacePort,
    PackAdmissionService,
)
from aria2deck.application.packs.models import PackAdmissionSource
from aria2deck.application.packs.progress import PackProgressService
from aria2deck.domain.downloads import AttemptStatus
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import PackStatus, compute_pack_signature
from aria2deck.domain.quota import Quota
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import parse_torrent
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.download_fakes import make_torrent

from .test_download_command_edges import FixedMachineSpace, runtime
from .test_library_services import FakeClock, _digest


def _write(root: Path, storage_path: str, payload: bytes) -> None:
    target = root.joinpath(*storage_path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


async def setup_pack_world(
    tmp_path: Path, *, quota_bytes: int = 100 * 1024 * 1024
) -> tuple[SQLiteDatabase, FakeClock, Path]:
    database = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(database)
    root = tmp_path / "downloads"
    root.mkdir(parents=True, exist_ok=True)
    return database, FakeClock(1_000), root


async def create_pack_user(
    database: SQLiteDatabase, username: str = "owner", *, quota_bytes: int = 100 * 1024 * 1024
) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash=_digest(1),
            is_admin=True,
            quota_bytes=quota_bytes,
            now_ms=1,
        )


async def seed_pack_file(
    database: SQLiteDatabase,
    root: Path,
    user_id: int,
    index: int,
    *,
    payload: bytes = b"x" * 10,
    name: str | None = None,
) -> tuple[int, int]:
    _write(root, f"objects/file-{index}", payload)
    async with SQLiteUnitOfWork(database) as uow:
        repository = ContentRepository(uow.connection)
        content_id = await repository.create_object(
            kind="file",
            digest=_digest(index),
            size=len(payload),
            storage_path=f"objects/file-{index}",
            now_ms=1,
        )
        file_id = await repository.add_user_file(
            user_id=user_id,
            content_id=content_id,
            display_name=name or f"src-{index}",
            now_ms=5,
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    return content_id, file_id


def make_admission(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: MachineSpacePort,
    *,
    min_free_disk: int = 0,
    pack_format: str = "zip",
    compression_level: int = 3,
    cpu_count: int | None = 8,
    wake=None,
) -> PackAdmissionService:
    settings = SystemSettings(
        min_free_disk=min_free_disk,
        pack_format=pack_format,
        pack_compression_level=compression_level,
    )
    return PackAdmissionService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        download_repository_factory=lambda uow: DownloadRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        machine_space=store,
        settings=lambda: settings,
        clock_ms=clock,
        wake=wake,
        cpu_count=lambda: cpu_count,
    )


async def test_precompute_deduplicates_and_reports_item_failures(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 30)
    _, _second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 20)
    _, deleting = await seed_pack_file(database, root, user_id, 3, payload=b"c" * 5)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = "
                 "(SELECT content_id FROM user_files WHERE id = :id)"),
            {"id": deleting},
        )
    service = make_admission(database, clock, DownloadContentStore(root))

    result = await service.precompute(user_id, [first, first, 999, deleting, 2])
    accepted = [item for item in result.items if item.accepted]
    rejected = {item.user_file_id: item for item in result.items if not item.accepted}
    assert [item.user_file_id for item in accepted] == [first, 2]
    # 预算 = 50 来源 + 2*(512+2*5) 元数据 + 65536 冗余。
    assert result.total_size == 66_630
    assert rejected[999].error_code == "not_found"
    assert rejected[deleting].error_code == "content_pending_delete"
    assert 0 < result.available_bytes <= 100 * 1024 * 1024 - 55


async def test_create_reserves_and_snapshots_atomically(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"y" * 25)
    service = make_admission(database, clock, DownloadContentStore(root))

    pack_id = await service.create(
        user_id,
        user_file_ids=[first, second, first],
        output_name="bundle.zip",
        delete_source=True,
    )
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
        sources = await PackRepository(uow.connection).list_sources(pack_id)
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert (job.status, job.reserved_bytes, job.physical_reserved_bytes, job.delete_source) == (
        "pending", 66_615, 66_615, True,
    )
    assert job.source_size == 35, "source_size 保留真实来源内容字节"
    assert len(sources) == 2
    assert quota.reserved_bytes == 66_615

    with pytest.raises(DomainError) as caught:
        await service.create(user_id, user_file_ids=[999], output_name="x.zip", delete_source=False)
    assert caught.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as caught:
        await service.create(user_id, user_file_ids=[first], output_name="a/b", delete_source=False)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[first] * 101, output_name="many.zip", delete_source=False
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(DomainError) as caught:
        await service.create(user_id, user_file_ids=[], output_name="none.zip", delete_source=False)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    async with SQLiteUnitOfWork(database) as uow:
        count = (
            await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))
        ).scalar_one()
    assert count == 1, "失败的创建不得留下半任务"


async def test_create_snapshots_non_default_pack_format(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(
        database, clock, DownloadContentStore(root), pack_format="tar.zst"
    )

    pack_id = await service.create(
        user_id, user_file_ids=[file_id], output_name="bundle.tar.zst", delete_source=False
    )

    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
    assert job.pack_format == "tar.zst"


@pytest.mark.parametrize(
    "pack_format,output_name,expected",
    [
        ("zip", "", "src-1.zip"),
        ("tar.zst", "", "src-1.tar.zst"),
        ("tar.zst", "备份.tar.zst", "备份.tar.zst"),
        ("zip", "x.zip", "x.zip"),
    ],
)
async def test_create_resolves_the_output_name_from_the_pack_format(
    tmp_path: Path, pack_format: str, output_name: str, expected: str
) -> None:
    """AC5：空名按格式生成默认名，匹配的后缀原样保存。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(
        database, clock, DownloadContentStore(root), pack_format=pack_format
    )

    pack_id = await service.create(
        user_id, user_file_ids=[file_id], output_name=output_name, delete_source=False
    )

    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
    assert job.output_name == expected
    assert job.pack_format == pack_format


@pytest.mark.parametrize(
    "display_name,kind,expected",
    [
        ("报告.pdf", "file", "报告.zip"),
        (".env", "file", ".env.zip"),
        ("项目.2026", "directory", "项目.2026.zip"),
    ],
)
async def test_create_uses_single_source_name_for_default_output(
    tmp_path: Path, display_name: str, kind: str, expected: str
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    if kind == "directory":
        _, file_id = await seed_pack_directory(
            database,
            user_id,
            index=1,
            name=display_name,
            entries=[("a.txt", "file", 1)],
        )
    else:
        _, file_id = await seed_pack_file(database, root, user_id, 1, name=display_name)
    service = make_admission(database, clock, DownloadContentStore(root))

    pack_id = await service.create(
        user_id, user_file_ids=[file_id], output_name="", delete_source=False
    )

    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
    assert job.output_name == expected


@pytest.mark.parametrize(
    "pack_format,output_name,suffix",
    [("tar.zst", "x.zip", ".tar.zst"), ("zip", "x.tar.zst", ".zip")],
)
async def test_create_rejects_a_suffix_that_does_not_match_the_format(
    tmp_path: Path, pack_format: str, output_name: str, suffix: str
) -> None:
    """AC5：后缀错配直接拒绝，不自动补全也不替换用户输入。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(
        database, clock, DownloadContentStore(root), pack_format=pack_format
    )

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[file_id], output_name=output_name, delete_source=False
        )

    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert str(caught.value) == f"输出文件名必须以 {suffix} 结尾"
    async with SQLiteUnitOfWork(database) as uow:
        count = (
            await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))
        ).scalar_one()
    assert count == 0, "被拒绝的创建不得落半任务"


async def test_create_wakes_the_dispatcher_only_after_the_commit(tmp_path: Path) -> None:
    """R7：唤醒回调里用独立连接必须已经能读到新任务，否则唤醒早于提交。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    # 独立实例 + 独立只读会话：与准入的事务连接不共享任何状态，读得到就说明已提交。
    observer = SQLiteDatabase(database.path)
    observed: list[tuple[int, ...]] = []
    woken: list[int] = []

    async def read_committed_job_ids() -> tuple[int, ...]:
        async with SQLiteReadSession(observer) as read:
            rows = (await read.connection.execute(text("SELECT id FROM pack_jobs ORDER BY id"))).all()
        return tuple(int(row[0]) for row in rows)

    def wake() -> None:
        woken.append(1)
        # wake 是同步回调，事件循环正被占用：另起线程跑一次独立读取，读不到就让用例失败。
        seen: list[tuple[int, ...]] = []
        reader = threading.Thread(target=lambda: seen.append(asyncio.run(read_committed_job_ids())))
        reader.start()
        reader.join(timeout=10)
        assert not reader.is_alive(), "唤醒时的独立读取必须完成"
        assert seen, "唤醒时新任务必须已经提交且可见"
        observed.extend(seen)

    try:
        service = make_admission(database, clock, DownloadContentStore(root), wake=wake)

        pack_id = await service.create(
            user_id, user_file_ids=[file_id], output_name="wake.zip", delete_source=False
        )

        assert woken == [1], "创建成功后必须恰好唤醒一次"
        assert observed == [(pack_id,)], "唤醒时新任务必须已经提交且可见"
        async with SQLiteUnitOfWork(database) as uow:
            job = await PackRepository(uow.connection).get_job(pack_id)
        assert job.status == "pending"
    finally:
        await observer.close()


async def test_create_skips_the_wake_when_none_is_configured(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(database, clock, DownloadContentStore(root))

    pack_id = await service.create(
        user_id, user_file_ids=[file_id], output_name="nowake.zip", delete_source=False
    )

    async with SQLiteUnitOfWork(database) as uow:
        assert (await PackRepository(uow.connection).get_job(pack_id)).status == "pending"


@pytest.mark.parametrize(
    "output_name", ["a/b", "x" * 201, ".", "..", "bad\x00name.zip"]
)
async def test_create_still_applies_the_display_name_rules(
    tmp_path: Path, output_name: str
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(database, clock, DownloadContentStore(root))

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[file_id], output_name=output_name, delete_source=False
        )

    assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_create_rejects_when_quota_or_disk_insufficient(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    tight_user = await create_pack_user(database, "tight", quota_bytes=150)
    _, big = await seed_pack_file(database, root, tight_user, 1, payload=b"z" * 100)
    service = make_admission(database, clock, DownloadContentStore(root))
    with pytest.raises(DomainError) as caught:
        await service.create(tight_user, user_file_ids=[big], output_name="big.zip", delete_source=False)
    assert caught.value.code is ErrorCode.QUOTA_EXCEEDED

    roomy = await create_pack_user(database, "roomy")
    _, small = await seed_pack_file(database, root, roomy, 2, payload=b"z" * 10)
    starving = make_admission(
        database, clock, DownloadContentStore(root), min_free_disk=100 * 1024**3
    )
    with pytest.raises(DomainError) as caught:
        await starving.create(roomy, user_file_ids=[small], output_name="s.zip", delete_source=False)
    assert caught.value.code is ErrorCode.PHYSICAL_SPACE_EXCEEDED
    result = await starving.precompute(roomy, [small])
    assert result.available_bytes == 0


async def test_pack_admission_counts_active_download_physical_commitment(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(
        database, root, user_id, 1, payload=b"x" * 30
    )
    async with SQLiteUnitOfWork(database) as uow:
        downloads = DownloadRepository(uow.connection)
        source_id = await downloads.create_source(
            kind="http",
            resource_key="http:existing",
            payload_json="{}",
            options_json="{}",
            selected_file_indexes_json=None,
            display_name="existing",
            display_uri=None,
            now_ms=1,
        )
        await downloads.create_attempt(
            source_id=source_id,
            resource_key="http:existing",
            gid="0123456789abcdef",
            status=AttemptStatus.ACTIVE,
            total_length=80,
            physical_reserved_bytes=80,
            now_ms=1,
        )
    # 已有下载 80：S = B + 80 - 1，单独看来源可容，合并后恰好卡掉打包预算。
    service = make_admission(database, clock, FixedMachineSpace(66_167))

    uow_entries = 0
    original_uow_factory = service.uow_factory

    def counted_uow() -> SQLiteUnitOfWork:
        nonlocal uow_entries
        uow_entries += 1
        return original_uow_factory()

    service.uow_factory = counted_uow
    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id,
            user_file_ids=[file_id],
            output_name="new.zip",
            delete_source=False,
        )
    assert caught.value.code is ErrorCode.PHYSICAL_SPACE_EXCEEDED
    assert uow_entries == 1
    result = await service.precompute(user_id, [file_id])
    assert result.available_bytes == 66_087, "机器余量必须扣除已有下载的 80 字节承诺"
    assert uow_entries == 2


async def test_concurrent_download_and_pack_admission_share_one_machine_budget(
    tmp_path: Path,
) -> None:
    async with runtime(tmp_path) as (commands, user_id, _principal, _backend):
        database = SQLiteDatabase(tmp_path / "v2.db")
        try:
            root = tmp_path / "downloads"
            _, file_id = await seed_pack_file(
                database, root, user_id, 1, payload=b"x" * 60
            )
            # 60 字节下载与 66_118 字节打包预算各自可容，合并后只允许一个成功。
            packs = make_admission(database, FakeClock(2_000), FixedMachineSpace(66_177))
            commands.machine_space = FixedMachineSpace(66_177)
            commands.settings = lambda: SystemSettings(min_free_disk=0)
            prepared = prepare_torrent_download(
                parse_torrent(make_torrent([("new.bin", 60)]))
            )

            results = await asyncio.gather(
                commands._register(user_id=user_id, prepared=prepared),
                packs.create(
                    user_id,
                    user_file_ids=[file_id],
                    output_name="new.zip",
                    delete_source=False,
                ),
                return_exceptions=True,
            )
            async with SQLiteUnitOfWork(database) as uow:
                quota = await QuotaRepository(uow.connection).get(user_id)
                rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
            assert quota == rebuilt
        finally:
            await database.close()

    successes = [result for result in results if not isinstance(result, Exception)]
    failures = [result for result in results if isinstance(result, DomainError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0].code is ErrorCode.PHYSICAL_SPACE_EXCEEDED


async def test_concurrent_download_growth_and_pack_admission_share_one_machine_budget(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    try:
        _, file_id = await seed_pack_file(
            database, root, user_id, 1, payload=b"x" * 60
        )
        async with SQLiteUnitOfWork(database) as uow:
            downloads = DownloadRepository(uow.connection)
            source_id = await downloads.create_source(
                kind="http",
                resource_key="http:growing",
                payload_json="{}",
                options_json="{}",
                selected_file_indexes_json=None,
                display_name="growing",
                display_uri=None,
                now_ms=1,
            )
            attempt_id = await downloads.create_attempt(
                source_id=source_id,
                resource_key="http:growing",
                gid="0123456789abcdef",
                status=AttemptStatus.ACTIVE,
                total_length=None,
                physical_reserved_bytes=0,
                now_ms=1,
            )
            await downloads.create_subscription(
                attempt_id=attempt_id,
                user_id=user_id,
                reserved_bytes=0,
                display_name="growing",
                display_uri=None,
                now_ms=1,
            )
        # 60 字节增长与 66_118 字节打包预算各自可容，合并后只允许一个成功。
        packs = make_admission(database, clock, FixedMachineSpace(66_177))

        async def grow() -> DomainError | None:
            async with SQLiteUnitOfWork(database) as uow:
                return await DownloadRepository(uow.connection).admit_size(
                    attempt_id=attempt_id,
                    observed_bytes=60,
                    known_total=False,
                    disk_free_bytes=66_177,
                    min_free_bytes=0,
                    max_task_bytes=0,
                    now_ms=2,
                )

        growth, pack = await asyncio.gather(
            grow(),
            packs.create(
                user_id,
                user_file_ids=[file_id],
                output_name="growth.zip",
                delete_source=False,
            ),
            return_exceptions=True,
        )
        assert (growth is None) + (not isinstance(pack, Exception)) == 1
        failures = [
            result for result in (growth, pack) if isinstance(result, DomainError)
        ]
        assert len(failures) == 1
        assert failures[0].code is ErrorCode.PHYSICAL_SPACE_EXCEEDED
        async with SQLiteUnitOfWork(database) as uow:
            quota = await QuotaRepository(uow.connection).get(user_id)
            rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
            physical_downloads = await DownloadRepository(
                uow.connection
            ).list_active_physical()
            physical_packs = await PackRepository(uow.connection).list_active_physical()
        assert quota == rebuilt
        committed = sum(item.reserved_bytes for item in physical_downloads) + sum(
            item.reserved_bytes for item in physical_packs
        )
        assert committed <= 66_177
    finally:
        await database.close()


LONG_DIRECTORY_NAME = "d" * 200
# 单条 4019 字节的合法目录条目路径（20 段 × 200 字节）：加前缀才会越过 4096。
LONG_DIRECTORY_ENTRY = "/".join(["a" * 200] * 20)


async def seed_pack_directory(
    database: SQLiteDatabase,
    user_id: int,
    *,
    index: int,
    name: str,
    entries: list[tuple[str, str, int]],
) -> tuple[int, int]:
    """建一个真实目录内容（含 content_entries），供聚合预算使用。"""
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(
            kind="directory",
            digest=_digest(index),
            size=sum(size for _path, kind, size in entries if kind == "file"),
            storage_path=f"objects/directory-{index}",
            now_ms=1,
        )
        for entry_path, kind, size in entries:
            parent, _, leaf = entry_path.rpartition("/")
            await content.add_entry(
                content_id=content_id,
                parent_path=parent,
                name=leaf,
                entry_kind=kind,
                size=size,
                now_ms=1,
            )
        file_id = await content.add_user_file(
            user_id=user_id, content_id=content_id, display_name=name, now_ms=5
        )
        await QuotaRepository(uow.connection).rebuild(user_id)
    return content_id, file_id


class DuplicateAdmissionRepository:
    """受控仓储：把一条真实来源按不同 display_name 复制为多个候选。

    当前 schema 的 UNIQUE(user_id, content_id) 不允许同一用户正常建立这种重复归属，
    这里只在内存里复制 PackAdmissionSource 验证预算代数，不改 schema，也不冒充正常 API。
    """

    def __init__(
        self, inner: PackRepository, *, real_file_id: int, variants: dict[int, str]
    ) -> None:
        self.inner = inner
        self.real_file_id = real_file_id
        self.variants = variants

    async def list_admission_sources(
        self, *, user_id: int, user_file_ids: list[int]
    ) -> list[PackAdmissionSource]:
        real = await self.inner.list_admission_sources(
            user_id=user_id, user_file_ids=[self.real_file_id]
        )
        if not real:
            return []
        return [
            replace(real[0], user_file_id=file_id, display_name=self.variants[file_id])
            for file_id in user_file_ids
            if file_id in self.variants
        ]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


async def test_empty_directory_still_reserves_the_minimum_slack(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_directory(database, user_id, index=20, name="empty-dir", entries=[])
    service = make_admission(database, clock, DownloadContentStore(root))

    result = await service.precompute(user_id, [file_id])
    assert result.items[0].accepted and result.items[0].size == 0
    assert result.total_size == 66_068, "空目录仍需要根条目与 64 KiB 固定冗余"

    pack_id = await service.create(
        user_id, user_file_ids=[file_id], output_name="empty.zip", delete_source=False
    )
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert (job.source_size, job.reserved_bytes, job.physical_reserved_bytes) == (
        0,
        66_068,
        66_068,
    )
    assert quota.reserved_bytes == 66_068


async def test_precompute_rejects_only_the_source_that_breaks_the_path_limit(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, valid_file = await seed_pack_file(database, root, user_id, 1, payload=b"x" * 10)
    _, oversized = await seed_pack_directory(
        database,
        user_id,
        index=21,
        name="x" * 80,
        entries=[(LONG_DIRECTORY_ENTRY, "file", 0)],
    )
    _, valid_directory = await seed_pack_directory(
        database,
        user_id,
        index=22,
        name="ok",
        entries=[(LONG_DIRECTORY_ENTRY, "file", 0)],
    )
    service = make_admission(database, clock, DownloadContentStore(root))

    result = await service.precompute(user_id, [valid_file, oversized, valid_directory])

    accepted = [item.user_file_id for item in result.items if item.accepted]
    rejected = {item.user_file_id: item for item in result.items if not item.accepted}
    assert accepted == [valid_file, valid_directory]
    assert rejected[oversized].error_code == "invalid_input"
    # 10 来源 + 3*512 条目 + 2*(5 + 3 + 4022) 路径 + 65536 冗余。
    assert result.total_size == 75_142, "被拒绝来源不得污染已接受来源的累计预算"

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id,
            user_file_ids=[valid_file, oversized, valid_directory],
            output_name="mixed.zip",
            delete_source=False,
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))
        ).scalar_one() == 0


async def test_directory_projection_drift_is_an_invalid_state(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    content_id, file_id = await seed_pack_directory(
        database, user_id, index=23, name="drift", entries=[("a", "file", 4), ("b", "file", 4)]
    )
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE content_objects SET size = size + 1 WHERE id = :id"),
            {"id": content_id},
        )
    service = make_admission(database, clock, DownloadContentStore(root))

    result = await service.precompute(user_id, [file_id])
    assert result.items[0].error_code == "invalid_state"
    assert result.total_size == 0

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[file_id], output_name="drift.zip", delete_source=False
        )
    assert caught.value.code is ErrorCode.INVALID_STATE
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))
        ).scalar_one() == 0
        assert (await QuotaRepository(uow.connection).get(user_id)).reserved_bytes == 0


async def test_controlled_duplicate_content_charges_each_arcname(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, real_id = await seed_pack_directory(
        database, user_id, index=24, name="a", entries=[("f", "file", 135)]
    )
    fake_id = real_id + 1000
    service = make_admission(database, clock, DownloadContentStore(root))
    service.repository_factory = lambda uow: DuplicateAdmissionRepository(
        PackRepository(uow.connection),
        real_file_id=real_id,
        variants={real_id: "a", fake_id: LONG_DIRECTORY_NAME},
    )

    result = await service.precompute(user_id, [real_id, fake_id])

    assert all(item.accepted for item in result.items)
    assert [item.size for item in result.items] == [135, 135]
    # 270 来源 + [a/(516)+a/f(518)] + [200 字节目录根(914)+条目(916)] + 65536。
    assert result.total_size == 68_670


async def test_create_rejects_pending_delete_owner_without_leaving_a_job(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).mark_pending_delete(user_id=user_id, now_ms=5)
    service = make_admission(database, clock, DownloadContentStore(root))

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[file_id], output_name="late.zip", delete_source=False
        )
    assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))
        ).scalar_one() == 0
        assert (await QuotaRepository(uow.connection).get(user_id)).reserved_bytes == 0


# ---------- B8：签名、同用户活跃复用与完成后挂接 ----------


async def get_job_rows(database: SQLiteDatabase, pack_id: int):
    async with SQLiteUnitOfWork(database) as uow:
        return await PackRepository(uow.connection).get_job(pack_id)


async def all_job_rows(database: SQLiteDatabase) -> list:
    """按 id 升序列出全部 pack_jobs 记录。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = PackRepository(uow.connection)
        ids = (await uow.connection.execute(text("SELECT id FROM pack_jobs ORDER BY id"))).scalars().all()
        return [await repo.get_job(int(pack_id)) for pack_id in ids]


async def quota_of(database: SQLiteDatabase, user_id: int) -> Quota:
    async with SQLiteUnitOfWork(database) as uow:
        return await QuotaRepository(uow.connection).get(user_id)


async def count_jobs(database: SQLiteDatabase) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return int(
            (await uow.connection.execute(text("SELECT COUNT(*) FROM pack_jobs"))).scalar_one()
        )


async def admission_sources(database: SQLiteDatabase, user_id: int, file_ids: list[int]):
    async with SQLiteUnitOfWork(database) as uow:
        return await PackRepository(uow.connection).list_admission_sources(
            user_id=user_id, user_file_ids=file_ids
        )


async def pack_view(database: SQLiteDatabase, user_id: int, pack_id: int):
    progress = PackProgressService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
    )
    return await progress.get_pack(user_id, pack_id)


def signature_of(sources: list[PackAdmissionSource], **overrides) -> str:
    arguments = {"pack_format": "zip", "compression_level": 3, "compression_threads": 8} | overrides
    return compute_pack_signature([source.snapshot() for source in sources], **arguments)


async def seed_done_job(
    database: SQLiteDatabase,
    root: Path,
    owner_id: int,
    source_file_ids: list[int],
    *,
    signature: str | None,
    output_name: str = "done.zip",
) -> tuple[int, int]:
    """用仓储直接造一条带真实输出引用的 DONE 记录，模拟此前完成并保留输出的打包。"""
    digest = hashlib.sha256(f"{owner_id}:{output_name}".encode()).hexdigest()
    storage_path = f"objects/file-{digest[:16]}"
    _write(root, storage_path, b"z" * 8)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_id = await content.create_object(
            kind="file", digest=digest, size=8, storage_path=storage_path, now_ms=1
        )
        await content.add_user_file(
            user_id=owner_id, content_id=output_id, display_name=output_name, now_ms=1
        )
        repository = PackRepository(uow.connection)
        sources = await repository.list_admission_sources(
            user_id=owner_id, user_file_ids=source_file_ids
        )
        pack_id = await repository.create_job(
            owner_id=owner_id, output_name=output_name, pack_format="zip",
            source_size=sum(source.size for source in sources), reserved_bytes=8,
            physical_reserved_bytes=8, delete_source=False, now_ms=1, signature=signature,
        )
        for source in sources:
            await repository.add_source(pack_id, source.snapshot())
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'done', step_progress = 100, output_content_id = :out, "
                 "reserved_bytes = 0, physical_reserved_bytes = 0, finished_at_ms = 2 WHERE id = :id"),
            {"out": output_id, "id": pack_id},
        )
        await QuotaRepository(uow.connection).rebuild(owner_id)
    return pack_id, output_id


async def drop_output_reference(database: SQLiteDatabase, user_id: int, output_id: int) -> None:
    """用户此前删掉了输出文件：引用行不在，内容对象仍 ACTIVE。"""
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(user_id=user_id, content_id=output_id)
        await content.remove_user_file(user_id=user_id, file_id=output_file)
        await QuotaRepository(uow.connection).rebuild(user_id)


@pytest.mark.parametrize("state", ["pending", "packing"])
async def test_create_returns_the_active_job_with_the_same_signature(
    tmp_path: Path, state: str
) -> None:
    """同用户重复提交同签名：直接返回已有活动任务，不新建行、不重复预留、不再唤醒。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5)
    woken: list[int] = []
    service = make_admission(
        database, clock, DownloadContentStore(root), wake=lambda: woken.append(1)
    )

    pack_id = await service.create(
        user_id, user_file_ids=[first, second], output_name="bundle.zip", delete_source=True
    )
    if state == "packing":
        async with SQLiteUnitOfWork(database) as uow:
            assert await PackRepository(uow.connection).claim_next_pending(now_ms=clock()) == pack_id
    reserved_before = (await quota_of(database, user_id)).reserved_bytes
    woken.clear()

    repeated = await service.create(
        user_id, user_file_ids=[second, first, first], output_name="other.zip", delete_source=False
    )

    assert repeated == pack_id
    assert await count_jobs(database) == 1
    job = await get_job_rows(database, pack_id)
    assert (job.status.value, job.output_name, job.delete_source) == (state, "bundle.zip", True), (
        "以首次请求为准"
    )
    assert (await quota_of(database, user_id)).reserved_bytes == reserved_before
    assert woken == [], "没有新建任务就不唤醒调度器"


async def test_create_attaches_a_completed_output_for_another_owner(tmp_path: Path) -> None:
    """另一用户拥有同内容且包内路径相同：权限验证通过后直接挂接既有输出，不压缩、不预留。"""
    database, clock, root = await setup_pack_world(tmp_path)
    owner = await create_pack_user(database)
    other = await create_pack_user(database, "other")
    content_one, owner_one = await seed_pack_file(database, root, owner, 1, payload=b"a" * 10)
    content_two, owner_two = await seed_pack_file(database, root, owner, 2, payload=b"b" * 5)
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        other_one = await content.add_user_file(
            user_id=other, content_id=content_one, display_name="src-1", now_ms=1
        )
        other_two = await content.add_user_file(
            user_id=other, content_id=content_two, display_name="src-2", now_ms=1
        )
        await QuotaRepository(uow.connection).rebuild(other)
    signature = signature_of(await admission_sources(database, owner, [owner_one, owner_two]))
    await seed_done_job(
        database, root, owner, [owner_one, owner_two], signature=signature, output_name="owner.zip"
    )
    woken: list[int] = []
    service = make_admission(
        database, clock, DownloadContentStore(root), wake=lambda: woken.append(1)
    )

    attached = await service.create(
        other, user_file_ids=[other_one, other_two], output_name="theirs.zip", delete_source=True
    )

    view = await pack_view(database, other, attached)
    job = await get_job_rows(database, attached)
    assert view.status is PackStatus.DONE and view.output is not None
    assert (view.output_name, view.output.display_name) == ("theirs.zip", "theirs.zip")
    assert (job.reserved_bytes, job.cleanup_pending, job.delete_source, job.signature) == (
        0, True, True, signature,
    )
    assert woken == []
    assert await count_jobs(database) == 2
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(other)
        rebuilt = await QuotaRepository(uow.connection).rebuild(other)
        sources = await PackRepository(uow.connection).list_sources(attached)
    assert quota == rebuilt == Quota(100 * 1024 * 1024, 10 + 5 + 8, 0), "自己的来源 15 + 挂接的输出 8"
    owner_digest = hashlib.sha256(f"{owner}:owner.zip".encode()).hexdigest()[:16]
    assert sorted(path.name for path in (root / "objects").glob("file-*")) == [
        "file-1", "file-2", f"file-{owner_digest}",
    ], "没有新压缩"
    assert [source.cleanup_status for source in sources] == ["pending", "pending"]


async def test_create_attaches_for_the_same_owner_when_no_job_is_live(tmp_path: Path) -> None:
    """本人此前的 DONE 输出仍在：再次提交同签名也直接挂接，已拥有的引用不重复计费。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    signature = signature_of(await admission_sources(database, user_id, [source]))
    done_id, _ = await seed_done_job(
        database, root, user_id, [source], signature=signature, output_name="first.zip"
    )
    quota_before = await quota_of(database, user_id)
    service = make_admission(database, clock, DownloadContentStore(root))

    attached = await service.create(
        user_id, user_file_ids=[source], output_name="second.zip", delete_source=False
    )

    job = await get_job_rows(database, attached)
    assert attached != done_id and job.status is PackStatus.DONE
    # B4：已拥有同内容的 user_files 时沿用既有引用名 first.zip，显式名不再改名。
    assert (job.output_name, job.cleanup_pending) == ("first.zip", False)
    assert await quota_of(database, user_id) == quota_before, "已拥有同内容：不新建引用、不重复计费"


@pytest.mark.parametrize(
    "variant",
    ["same", "content", "arcname", "format", "level", "threads", "unsigned", "retired_output"],
)
async def test_create_does_not_reuse_when_identity_differs(tmp_path: Path, variant: str) -> None:
    """身份任一分量不同、签名缺失或输出非 ACTIVE 都不挂接：照常新建排队任务。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, other_source = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5)
    store = DownloadContentStore(root)
    request_ids, request_name = [source], "again.zip"
    service = make_admission(database, clock, store)
    signature = signature_of(await admission_sources(database, user_id, [source]))
    if variant == "unsigned":
        signature = None
    done_id, output_id = await seed_done_job(
        database, root, user_id, [source], signature=signature, output_name="done.zip"
    )
    if variant == "content":
        request_ids = [other_source]
    elif variant == "arcname":
        async with SQLiteUnitOfWork(database) as uow:
            await ContentRepository(uow.connection).rename_user_file(
                user_id=user_id, file_id=source, new_name="renamed.bin"
            )
    elif variant == "format":
        service = make_admission(database, clock, store, pack_format="tar.zst")
        request_name = "again.tar.zst"
    elif variant == "level":
        service = make_admission(database, clock, store, compression_level=6)
    elif variant == "threads":
        service = make_admission(database, clock, store, cpu_count=4)
    elif variant == "retired_output":
        await drop_output_reference(database, user_id, output_id)
        async with SQLiteUnitOfWork(database) as uow:
            assert await ContentRepository(uow.connection).claim_orphan_delete(
                output_id, now_ms=3, lease_owner="t", lease_ttl_ms=1
            )

    pack_id = await service.create(
        user_id, user_file_ids=request_ids, output_name=request_name, delete_source=False
    )

    job = await get_job_rows(database, pack_id)
    assert pack_id != done_id
    assert job.status is (PackStatus.DONE if variant == "same" else PackStatus.PENDING), variant
    assert await count_jobs(database) == 2


async def test_cross_owner_active_duplicates_still_compress_separately(tmp_path: Path) -> None:
    """明确限制：不同用户同时提交同签名仍各自排队压缩，只有完成后才全局复用。"""
    database, clock, root = await setup_pack_world(tmp_path)
    first_user = await create_pack_user(database)
    second_user = await create_pack_user(database, "second")
    content_id, first_file = await seed_pack_file(database, root, first_user, 1, payload=b"a" * 10)
    async with SQLiteUnitOfWork(database) as uow:
        second_file = await ContentRepository(uow.connection).add_user_file(
            user_id=second_user, content_id=content_id, display_name="src-1", now_ms=1
        )
        await QuotaRepository(uow.connection).rebuild(second_user)
    store = DownloadContentStore(root)

    first_id = await make_admission(database, clock, store).create(
        first_user, user_file_ids=[first_file], output_name="mine.zip", delete_source=False
    )
    second_id = await make_admission(database, clock, store).create(
        second_user, user_file_ids=[second_file], output_name="theirs.zip", delete_source=False
    )

    first, second = await get_job_rows(database, first_id), await get_job_rows(database, second_id)
    assert first_id != second_id
    assert (first.status, second.status) == (PackStatus.PENDING, PackStatus.PENDING)
    assert first.signature == second.signature, "同签名只保证完成后可复用，不合并活动任务"


async def test_attach_allocates_a_unique_output_name_instead_of_failing_late(tmp_path: Path) -> None:
    """B4：挂接路径该用户尚无此内容但有同名其他文件——分配 taken (2).zip 并完成挂接，不再迟到失败。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    await seed_pack_file(database, root, user_id, 2, payload=b"b" * 5, name="taken.zip")
    signature = signature_of(await admission_sources(database, user_id, [source]))
    _, output_id = await seed_done_job(
        database, root, user_id, [source], signature=signature, output_name="done.zip"
    )
    await drop_output_reference(database, user_id, output_id)
    service = make_admission(database, clock, DownloadContentStore(root))

    pack_id = await service.create(
        user_id, user_file_ids=[source], output_name="taken.zip", delete_source=False
    )

    row = await get_job_rows(database, pack_id)
    assert row.output_name == "taken (2).zip"
    assert row.status is PackStatus.DONE
    assert row.output_content_id == output_id
    # 既有 taken.zip（不同 content）保持不变，新引用是分配名，不留半条记录。
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        assert (
            await content.get_user_file(user_id=user_id, file_id=source)
        ).display_name == "src-1"
    assert await count_jobs(database) == 2


async def test_attach_requires_quota_headroom(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    tight = await create_pack_user(database, "tight", quota_bytes=17)
    _, source = await seed_pack_file(database, root, tight, 1, payload=b"a" * 10)
    signature = signature_of(await admission_sources(database, tight, [source]))
    done_id, output_id = await seed_done_job(
        database, root, tight, [source], signature=signature, output_name="done.zip"
    )
    await drop_output_reference(database, tight, output_id)  # used 只剩来源 10，再挂接 8 超过 17。
    service = make_admission(database, clock, DownloadContentStore(root))

    with pytest.raises(DomainError) as caught:
        await service.create(
            tight, user_file_ids=[source], output_name="again.zip", delete_source=False
        )

    assert caught.value.code is ErrorCode.QUOTA_EXCEEDED
    assert await count_jobs(database) == 1
    assert (await get_job_rows(database, done_id)).output_content_id == output_id


async def test_attach_rejects_pending_delete_owner_without_leaving_rows(tmp_path: Path) -> None:
    """挂接与新建同口径：账号正在删除时拒绝，不新增 user_files 引用与 DONE 记录。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    signature = signature_of(await admission_sources(database, user_id, [source]))
    done_id, output_id = await seed_done_job(
        database, root, user_id, [source], signature=signature, output_name="done.zip"
    )
    await drop_output_reference(database, user_id, output_id)
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).mark_pending_delete(user_id=user_id, now_ms=5)
    service = make_admission(database, clock, DownloadContentStore(root))

    with pytest.raises(DomainError) as caught:
        await service.create(
            user_id, user_file_ids=[source], output_name="again.zip", delete_source=False
        )

    assert caught.value.code is ErrorCode.CONTENT_PENDING_DELETE
    assert await count_jobs(database) == 1
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await ContentRepository(uow.connection).find_user_file(
                user_id=user_id, content_id=output_id
            )
            is None
        )


# --- B4：准入分配最终输出名 ---


async def _live_download(database: SQLiteDatabase, user_id: int, display_name: str) -> None:
    """seed 一条该用户的活跃下载订阅（live 订阅占名）。"""
    async with SQLiteUnitOfWork(database) as uow:
        repo = DownloadRepository(uow.connection)
        source_id = await repo.create_source(
            kind="http",
            resource_key=f"http:{display_name}",
            payload_json='{"uris":["https://example.com/x"]}',
            options_json="{}",
            selected_file_indexes_json=None,
            display_name=display_name,
            display_uri=None,
            now_ms=1,
        )
        attempt_id = await repo.create_attempt(
            source_id=source_id, resource_key=f"http:{display_name}", gid="0123456789abcdef", now_ms=1
        )
        await repo.create_subscription(
            attempt_id=attempt_id, user_id=user_id, reserved_bytes=0,
            display_name=display_name, display_uri=None, now_ms=1,
        )


async def test_name_allocation_default_archive_increments(tmp_path: Path) -> None:
    """连续多来源默认打包：第一次 archive.zip，第二次 archive (2).zip。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source1 = await seed_pack_file(database, root, user_id, 1)
    _, source2 = await seed_pack_file(database, root, user_id, 2)
    _, source3 = await seed_pack_file(database, root, user_id, 3)
    _, source4 = await seed_pack_file(database, root, user_id, 4)
    service = make_admission(database, clock, DownloadContentStore(root))

    first = await service.create(
        user_id, user_file_ids=[source1, source2], output_name="", delete_source=False
    )
    second = await service.create(
        user_id, user_file_ids=[source3, source4], output_name="", delete_source=False
    )

    rows = await all_job_rows(database)
    assert [row.output_name for row in rows] == ["archive.zip", "archive (2).zip"]
    assert first != second
    assert await count_jobs(database) == 2


async def test_name_allocation_existing_user_file_triggers_suffix(tmp_path: Path) -> None:
    """该用户已有派生名同名文件：默认打包得到 (2)，既有文件不变。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    await seed_pack_file(database, root, user_id, 1, name="报告.zip")
    _, source = await seed_pack_file(database, root, user_id, 2, name="报告.pdf")
    service = make_admission(database, clock, DownloadContentStore(root))

    await service.create(user_id, user_file_ids=[source], output_name="", delete_source=False)

    rows = await all_job_rows(database)
    assert [row.output_name for row in rows] == ["报告 (2).zip"]


async def test_name_allocation_active_download_triggers_suffix(tmp_path: Path) -> None:
    """活跃下载 photos.zip 进行中时创建同名打包：得到 photos (2).zip。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    await _live_download(database, user_id, "photos.zip")
    _, source = await seed_pack_file(database, root, user_id, 1)
    service = make_admission(database, clock, DownloadContentStore(root))

    await service.create(user_id, user_file_ids=[source], output_name="photos.zip", delete_source=False)

    rows = await all_job_rows(database)
    assert [row.output_name for row in rows] == ["photos (2).zip"]


async def test_name_allocation_pending_and_packing_packs_trigger_suffix(tmp_path: Path) -> None:
    """PENDING 与 PACKING 打包同名输出都在占用集：新默认打包得 (3)。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        packs = PackRepository(uow.connection)
        pending_id = await packs.create_job(
            owner_id=user_id, output_name="archive.zip", pack_format="zip",
            source_size=1, reserved_bytes=1, physical_reserved_bytes=1,
            delete_source=False, now_ms=1, signature=None,
        )
        packing_id = await packs.create_job(
            owner_id=user_id, output_name="archive (2).zip", pack_format="zip",
            source_size=1, reserved_bytes=1, physical_reserved_bytes=1,
            delete_source=False, now_ms=1, signature=None,
        )
        await uow.connection.execute(
            text("UPDATE pack_jobs SET status = 'packing' WHERE id = :id"), {"id": packing_id}
        )
        assert pending_id != packing_id
    _, source = await seed_pack_file(database, root, user_id, 1, name="archive.txt")
    service = make_admission(database, clock, DownloadContentStore(root))

    await service.create(user_id, user_file_ids=[source], output_name="", delete_source=False)

    rows = await all_job_rows(database)
    assert sorted(row.output_name for row in rows) == [
        "archive (2).zip", "archive (3).zip", "archive.zip",
    ]


async def test_name_allocation_multiple_users_do_not_share_occupancy(tmp_path: Path) -> None:
    """不同用户同名互不影响：另一用户默认打包仍得相同输出名。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1, name="same.txt")
    async with SQLiteUnitOfWork(database) as uow:
        other_id = await AccountRepository(uow.connection).create_user(
            username="other", password_hash="cd" * 32, is_admin=False,
            is_initial_password=False, quota_bytes=None, now_ms=1,
        )
    service = make_admission(database, clock, DownloadContentStore(root))
    await service.create(user_id, user_file_ids=[source], output_name="", delete_source=False)
    _, other_source = await seed_pack_file(database, root, other_id, 2, name="same.txt")
    await service.create(other_id, user_file_ids=[other_source], output_name="", delete_source=False)

    rows = await all_job_rows(database)
    assert [row.output_name for row in rows] == ["same.zip", "same.zip"]


async def test_attach_keeps_existing_name_when_already_owned(tmp_path: Path) -> None:
    """该用户已有同 content 的 user_files：沿用既有文件名、不再 add_user_file，配额不重复计已用。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, source = await seed_pack_file(database, root, user_id, 1)
    signature = signature_of(await admission_sources(database, user_id, [source]))
    done_id, output_id = await seed_done_job(
        database, root, user_id, [source], signature=signature, output_name="kept.zip"
    )
    async with SQLiteUnitOfWork(database) as uow:
        before = await QuotaRepository(uow.connection).get(user_id)
    service = make_admission(database, clock, DownloadContentStore(root))

    pack_id = await service.create(
        user_id, user_file_ids=[source], output_name="other-name.zip", delete_source=False
    )

    row = await get_job_rows(database, pack_id)
    assert row.output_name == "kept.zip"
    assert row.status is PackStatus.DONE
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        assert await content.find_user_file(user_id=user_id, content_id=output_id) is not None
        after = await QuotaRepository(uow.connection).get(user_id)
    # already_owned=True：不重复计已用，只新增这条 DONE 历史。
    assert after.used_bytes == before.used_bytes
    assert pack_id != done_id


@pytest.mark.parametrize(
    ("variant", "allowed"),
    [("pending", False), ("packing", False), ("cancelled", True), ("other_owner_pending", True)],
)
async def test_rename_rejects_output_name_held_by_this_users_live_packs(
    tmp_path: Path, variant: str, allowed: bool
) -> None:
    """改名占用集含本用户 PENDING/PACKING 打包的输出名：压缩期间被抢占会让 complete_job 迟到撞名作废。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, name="keep.bin")
    store = DownloadContentStore(root)
    service = make_admission(database, clock, store)
    if variant == "other_owner_pending":
        other_id = await create_pack_user(database, "second")
        _, other_file = await seed_pack_file(database, root, other_id, 2, name="other.bin")
        pack_id = await service.create(
            other_id, user_file_ids=[other_file], output_name="busy.zip", delete_source=False
        )
    else:
        pack_id = await service.create(
            user_id, user_file_ids=[first], output_name="busy.zip", delete_source=False
        )
    if variant == "packing":
        async with SQLiteUnitOfWork(database) as uow:
            assert await PackRepository(uow.connection).claim_next_pending(now_ms=clock()) == pack_id
    elif variant == "cancelled":
        async with SQLiteUnitOfWork(database) as uow:
            await uow.connection.execute(
                text("UPDATE pack_jobs SET status = 'cancelled' WHERE id = :id"), {"id": pack_id}
            )

    async with SQLiteUnitOfWork(database) as uow:
        if allowed:
            await ContentRepository(uow.connection).rename_user_file(
                user_id=user_id, file_id=first, new_name="busy.zip"
            )
            renamed = await ContentRepository(uow.connection).get_user_file(
                user_id=user_id, file_id=first
            )
            assert renamed.display_name == "busy.zip"
            return
        with pytest.raises(DomainError) as caught:
            await ContentRepository(uow.connection).rename_user_file(
                user_id=user_id, file_id=first, new_name="busy.zip"
            )
        assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
