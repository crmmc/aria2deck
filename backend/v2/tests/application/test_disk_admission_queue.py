from __future__ import annotations

import threading
from pathlib import Path

import pytest

from aria2deck.application.library.disk_scan import (
    AdmissionCancelled,
    DiskAdmissionQueue,
    QueueEntry,
    QueueState,
)
from aria2deck.domain.content import ContentKind
from aria2deck.domain.errors import ErrorCode


def make_entry(storage_path: str, *, size: int = 10, enqueued_at_ms: int = 1) -> QueueEntry:
    return QueueEntry(
        storage_path=storage_path,
        kind=ContentKind.FILE,
        digest=storage_path.rpartition("-")[2] or "0" * 64,
        size=size,
        enqueued_at_ms=enqueued_at_ms,
    )


def test_enqueue_is_idempotent_and_reports_the_existing_state() -> None:
    queue = DiskAdmissionQueue()
    first = queue.enqueue([make_entry("objects/file-a")])
    again = queue.enqueue([make_entry("objects/file-a")])
    assert [(item.accepted, item.state) for item in first] == [(True, QueueState.QUEUED)]
    assert [(item.accepted, item.state) for item in again] == [(True, QueueState.QUEUED)]

    claimed = queue.claim_next(now_ms=5)
    assert claimed is not None
    queue.mark_done(claimed.storage_path, content_id=7, now_ms=6)
    done = queue.enqueue([make_entry("objects/file-a")])
    assert [(item.accepted, item.state) for item in done] == [(True, QueueState.DONE)]
    assert queue.snapshot().done_count == 1


def test_enqueue_rejects_when_pending_limit_is_reached() -> None:
    queue = DiskAdmissionQueue(max_pending=1)
    assert queue.enqueue([make_entry("objects/file-a")])[0].accepted is True

    rejected = queue.enqueue([make_entry("objects/file-b")])[0]

    assert rejected.accepted is False
    assert rejected.state is None
    assert rejected.error_code == ErrorCode.INVALID_STATE.value
    assert "上限 1 条" in (rejected.message or "")

    assert queue.claim_next(now_ms=2) is not None  # 排队 → 处理中，腾出一个位
    assert queue.enqueue([make_entry("objects/file-b")])[0].accepted is True


def test_claim_next_takes_the_oldest_queued_entry_only() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue(
        [
            make_entry("objects/file-a", enqueued_at_ms=1),
            make_entry("objects/file-b", enqueued_at_ms=2),
        ]
    )
    assert queue.claim_next(now_ms=10) is not None
    second = queue.claim_next(now_ms=11)
    assert second is not None
    assert second.storage_path == "objects/file-b"
    assert (second.state, second.started_at_ms, second.processed_bytes) == (
        QueueState.RUNNING,
        11,
        0,
    )
    assert queue.claim_next(now_ms=12) is None


def test_update_progress_writes_bytes_and_stop_makes_it_abort() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue([make_entry("objects/file-a")])
    queue.start()
    entry = queue.claim_next(now_ms=1)
    assert entry is not None

    queue.update_progress("objects/file-a", 1024)
    assert queue.snapshot().items[0].processed_bytes == 1024

    queue.stop()
    with pytest.raises(AdmissionCancelled):
        queue.update_progress("objects/file-a", 2048)
    assert queue.snapshot().running is False


def test_update_progress_ignores_unknown_and_non_running_entries() -> None:
    queue = DiskAdmissionQueue()
    queue.update_progress("objects/file-missing", 1)  # 未知路径：静默忽略
    queue.enqueue([make_entry("objects/file-a")])
    queue.stop()
    queue.update_progress("objects/file-a", 1)  # 排队中：不写入也不取消


def test_stop_releases_the_running_entry_back_to_the_queue() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue([make_entry("objects/file-a")])
    queue.start()
    entry = queue.claim_next(now_ms=1)
    assert entry is not None
    queue.update_progress("objects/file-a", 2048)

    queue.release("objects/file-a")

    snapshot = queue.snapshot()
    assert snapshot.queued_count == 1
    assert snapshot.running_count == 0
    item = snapshot.items[0]
    assert (item.state, item.started_at_ms, item.processed_bytes) == (QueueState.QUEUED, None, 0)


def test_failed_entry_can_be_requeued_and_moves_to_the_tail() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue([make_entry("objects/file-a"), make_entry("objects/file-b")])
    claimed = queue.claim_next(now_ms=1)
    assert claimed is not None
    queue.mark_failed(
        claimed.storage_path, code=ErrorCode.INVALID_STATE.value, message="摘要不一致", now_ms=2
    )
    failed = queue.get("objects/file-a")
    assert (failed is not None, failed.state if failed else None) == (True, QueueState.FAILED)

    outcomes = queue.enqueue([make_entry("objects/file-a", enqueued_at_ms=3)])

    assert [(item.accepted, item.state) for item in outcomes] == [(True, QueueState.QUEUED)]
    requeued = queue.get("objects/file-a")
    assert requeued is not None
    assert (requeued.state, requeued.error_code, requeued.message) == (
        QueueState.QUEUED,
        None,
        None,
    )
    assert [item.storage_path for item in queue.snapshot().items] == [
        "objects/file-b",
        "objects/file-a",
    ], "重试项按新加入顺序排到队尾"


def test_remove_returns_the_entry_and_drops_it_from_the_snapshot() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue([make_entry("objects/file-a")])
    removed = queue.remove("objects/file-a")
    assert removed is not None
    assert removed.storage_path == "objects/file-a"
    assert queue.remove("objects/file-a") is None
    assert queue.snapshot().items == ()
    assert queue.get("objects/file-a") is None


def test_snapshot_counts_orders_and_copies_entries() -> None:
    queue = DiskAdmissionQueue()
    queue.start()
    queue.enqueue(
        [
            make_entry("objects/file-a", size=5, enqueued_at_ms=1),
            make_entry("objects/file-b", size=7, enqueued_at_ms=2),
            make_entry("objects/file-c", size=11, enqueued_at_ms=3),
        ]
    )
    running = queue.claim_next(now_ms=100)
    assert running is not None
    queue.mark_done("objects/file-b", content_id=1, now_ms=200)
    queue.mark_failed("objects/file-c", code=ErrorCode.INVALID_STATE.value, message="x", now_ms=300)

    snapshot = queue.snapshot()

    assert (snapshot.running, snapshot.queued_count, snapshot.running_count) == (True, 0, 1)
    assert (snapshot.done_count, snapshot.failed_count) == (1, 1)
    assert snapshot.pending_bytes == 0
    assert [item.storage_path for item in snapshot.items] == [
        "objects/file-a",
        "objects/file-c",
        "objects/file-b",
    ], "处理中 → 排队中 →（失败/已入库按完成时间倒序）"

    snapshot.items[0].processed_bytes = 999
    assert queue.get("objects/file-a") is not None
    assert queue.get("objects/file-a").processed_bytes == 0  # type: ignore[union-attr]


def test_snapshot_pending_bytes_sums_queued_sizes_only() -> None:
    queue = DiskAdmissionQueue()
    queue.enqueue(
        [make_entry("objects/file-a", size=5), make_entry("objects/file-b", size=7)]
    )
    queue.start()
    queue.claim_next(now_ms=1)
    snapshot = queue.snapshot()
    assert (snapshot.pending_bytes, snapshot.queued_count, snapshot.running_count) == (7, 1, 1)


def test_start_and_stop_are_idempotent() -> None:
    queue = DiskAdmissionQueue()
    assert queue.running is False
    queue.start()
    queue.start()
    assert queue.running is True
    queue.stop()
    queue.stop()
    assert queue.running is False


def test_queue_shared_state_is_guarded_by_thread_lock() -> None:
    source = Path("src/aria2deck/application/library/disk_scan.py").read_text(encoding="utf-8")

    assert "self._lock = threading.Lock()" in source


def test_progress_stop_and_snapshot_are_atomic_across_threads() -> None:
    queue = DiskAdmissionQueue()
    path = "objects/file-a"
    queue.enqueue([make_entry(path)])
    queue.start()
    assert queue.claim_next(now_ms=1) is not None
    first_progress = threading.Event()
    release_writer = threading.Event()
    cancelled = threading.Event()
    writer_done = threading.Event()
    snapshot_errors: list[Exception] = []

    def write_progress() -> None:
        try:
            queue.update_progress(path, 1)
            first_progress.set()
            release_writer.wait()
            queue.update_progress(path, 2)
        except AdmissionCancelled:
            cancelled.set()
        finally:
            writer_done.set()

    def read_snapshots() -> None:
        try:
            while not writer_done.is_set():
                snapshot = queue.snapshot()
                assert snapshot.running_count <= 1
                assert all(item.processed_bytes in {0, 1, 2} for item in snapshot.items)
        except Exception as error:
            snapshot_errors.append(error)

    writer = threading.Thread(target=write_progress)
    reader = threading.Thread(target=read_snapshots)
    writer.start()
    reader.start()
    assert first_progress.wait(timeout=1)
    queue.stop()
    release_writer.set()
    writer.join(timeout=2)
    reader.join(timeout=2)

    assert cancelled.is_set()
    assert snapshot_errors == []
    assert not writer.is_alive() and not reader.is_alive()
    queue.release(path)
    snapshot = queue.snapshot()
    assert (snapshot.queued_count, snapshot.running_count) == (1, 0)
    assert snapshot.items[0].processed_bytes == 0


@pytest.mark.parametrize(
    "write",
    [
        lambda queue, path: queue.mark_done(path, content_id=1, now_ms=9),
        lambda queue, path: queue.mark_failed(
            path, code=ErrorCode.INVALID_STATE.value, message="x", now_ms=9
        ),
        lambda queue, path: queue.release(path),
    ],
    ids=["mark_done", "mark_failed", "release"],
)
def test_state_writes_ignore_removed_entries(write) -> None:
    """条目在校验期间被删除收尾或淘汰移除后，worker 的收尾写入不得以 KeyError 退出。"""
    queue = DiskAdmissionQueue()
    queue.enqueue([make_entry("objects/file-a")])
    assert queue.remove("objects/file-a") is not None

    write(queue, "objects/file-a")

    assert queue.get("objects/file-a") is None
    assert queue.snapshot().items == ()


def test_finished_entries_are_bounded_and_oldest_go_first() -> None:
    """DONE/FAILED 合计超过上限时淘汰 finished_at_ms 最旧的终态；排队中与处理中永不淘汰。"""
    queue = DiskAdmissionQueue(max_finished=3)
    queue.start()
    for index in range(7):
        queue.enqueue([make_entry(f"objects/file-{index}")])
    # 0 号保持 RUNNING；1 号保持 QUEUED；其余四个进入终态。
    running = queue.claim_next(now_ms=1)
    assert running is not None and running.storage_path == "objects/file-0"
    queue.mark_done("objects/file-2", content_id=2, now_ms=20)
    queue.mark_failed("objects/file-3", code="x", message="m", now_ms=30)
    queue.mark_done("objects/file-4", content_id=4, now_ms=40)
    assert {entry.storage_path for entry in queue.snapshot().items} == {
        f"objects/file-{index}" for index in range(7)
    }

    queue.mark_failed("objects/file-5", code="y", message="m", now_ms=50)  # 第 4 个终态：淘汰 2 号

    snapshot = queue.snapshot()
    assert [item.storage_path for item in snapshot.items] == [
        "objects/file-0",
        "objects/file-1",
        "objects/file-6",
        "objects/file-5",
        "objects/file-4",
        "objects/file-3",
    ], "处理中 → 排队中（按入队顺序）→ 终态按完成时间倒序；最旧的 2 号已淘汰"
    assert (snapshot.done_count, snapshot.failed_count) == (1, 2)

    # 同一 finished_at_ms 按 storage_path 定序，结果可预测：6 号与 3 号同为 30，淘汰的是 3 号。
    queue.mark_failed("objects/file-6", code="y", message="m", now_ms=30)
    assert [
        item.storage_path
        for item in queue.snapshot().items
        if item.state is QueueState.FAILED
    ] == ["objects/file-5", "objects/file-6"]
    assert queue.get("objects/file-3") is None
    assert queue.get("objects/file-0") is not None and queue.get("objects/file-1") is not None
