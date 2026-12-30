from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from ...domain.downloads import SubscriptionStatus, public_error_code, task_failure_message
from .models import TaskProjection

logger = logging.getLogger(__name__)

MAX_QUEUE = 256

TERMINAL_STATUSES = frozenset(
    {
        SubscriptionStatus.COMPLETED,
        SubscriptionStatus.FAILED,
        SubscriptionStatus.CANCELLED,
        SubscriptionStatus.EXPIRED,
    }
)


@dataclass(frozen=True, slots=True)
class BroadcastMessage:
    """One frame for one user; envelope 决定序列化后的载荷键名（task / pack）。"""

    type: str
    task_id: int
    status: str
    payload: dict[str, object]
    envelope: str = "task"


class BroadcastPort(Protocol):
    def publish(self, user_ids: Iterable[int], message: BroadcastMessage) -> None: ...


def task_message(projection: TaskProjection) -> BroadcastMessage:
    """Serialize a TaskProjection exactly like REST TaskResponse (WS-03 同构)."""
    return BroadcastMessage(
        type="task_update",
        task_id=projection.id,
        status=projection.status.value,
        payload={
            "id": projection.id,
            "status": projection.status.value,
            "status_label": projection.status_label,
            "name": projection.name,
            "uri": projection.display_uri,
            "total_bytes": projection.total_bytes,
            "completed_bytes": projection.completed_bytes,
            "download_speed": projection.download_speed,
            "upload_speed": projection.upload_speed,
            "peer_count": projection.peer_count,
            "connection_count": projection.connection_count,
            "files": [
                {
                    "name": file.name,
                    "path": file.relpath,
                    "index": file.index,
                    "total_bytes": file.total_bytes,
                    "completed_bytes": file.completed_bytes,
                    "selected": file.selected,
                }
                for file in projection.files
            ],
            "observation_fresh": projection.observation_fresh,
            "reserved_bytes": projection.reserved_bytes,
            "error_code": public_error_code(projection.error_code),
            # 用户只见通用失败提示与泛化码；真实错误码留在数据库与后端日志供排障。
            "error_message": task_failure_message(projection.error_code),
            "retryable": projection.retryable,
            "created_at_ms": projection.created_at_ms,
            "updated_at_ms": projection.updated_at_ms,
            "finished_at_ms": projection.finished_at_ms,
            "follow": (
                None
                if projection.follow is None
                else {
                    "state": projection.follow.state.value,
                    "info_hash": projection.follow.info_hash,
                    "bt_task_id": projection.follow.bt_task_id,
                    "source_task_id": projection.follow.source_task_id,
                    "source_uri": projection.follow.source_uri,
                }
            ),
        },
    )


class BroadcastSink:
    """Per-subscriber bounded queue; overflow drops oldest and flags dirty.

    push 可从任意线程调用：消费者所在事件循环由 next() 绑定，
    跨线程投递经 call_soon_threadsafe 保证唤醒安全。
    """

    def __init__(self, capacity: int = MAX_QUEUE) -> None:
        self.capacity = capacity
        self.queue: deque[BroadcastMessage] = deque()
        self.event = asyncio.Event()
        self.dirty = False
        self.closed = False
        self.loop: asyncio.AbstractEventLoop | None = None

    def push(self, message: BroadcastMessage) -> None:
        if self.closed:
            return
        if self.loop is not None and self.loop is not _get_running_loop_or_none():
            self.loop.call_soon_threadsafe(self._push_nowait, message)
            return
        self._push_nowait(message)

    def _push_nowait(self, message: BroadcastMessage) -> None:
        if self.closed:
            return
        self.queue.append(message)
        while len(self.queue) > self.capacity:
            self.queue.popleft()
            self.dirty = True  # 溢出：客户端需要全量补偿（WS-05 前端重读 REST）。
        self.event.set()

    async def next(self) -> BroadcastMessage | None:
        if self.loop is None:
            self.loop = asyncio.get_running_loop()
        while not self.queue:
            if self.closed:
                return None
            self.event.clear()
            await self.event.wait()
        return self.queue.popleft()

    def close(self) -> None:
        self.closed = True
        self.event.set()


class TaskBroadcast:
    """In-process publish/subscribe bus filtered by user id.

    shortcut: 单实例内存权威；多实例部署需替换为共享通道（与 WS 限额同一升级点）。
    """

    def __init__(self) -> None:
        self._subscribers: dict[int, set[BroadcastSink]] = {}

    def subscribe(self, user_id: int) -> BroadcastSink:
        sink = BroadcastSink()
        self._subscribers.setdefault(user_id, set()).add(sink)
        return sink

    def unsubscribe(self, user_id: int, sink: BroadcastSink) -> None:
        sinks = self._subscribers.get(user_id)
        if sinks is None:
            return
        sinks.discard(sink)
        sink.close()
        if not sinks:
            self._subscribers.pop(user_id, None)

    def publish(self, user_ids: Iterable[int], message: BroadcastMessage) -> None:
        for user_id in user_ids:
            for sink in list(self._subscribers.get(user_id, ())):
                sink.push(message)

    def publish_pack_update(self, user_id: int, frame: dict[str, object]) -> None:
        """发布一帧打包进度给任务所有者；通知失败只记日志，不影响打包结算。"""
        try:
            pack_id = frame["id"]
            if not isinstance(pack_id, int):
                raise TypeError("pack frame id 必须是整数")
            self.publish(
                [user_id],
                BroadcastMessage(
                    type="pack_update",
                    task_id=pack_id,
                    status=str(frame["status"]),
                    payload=frame,
                    envelope="pack",
                ),
            )
        except Exception as error:  # noqa: BLE001  # WS 只是通知通道，发布失败不得影响主流程
            logger.warning("打包推送发布失败 error_type=%s", type(error).__name__)

    def subscriber_count(self, user_id: int) -> int:
        return len(self._subscribers.get(user_id, ()))


def _get_running_loop_or_none() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None
