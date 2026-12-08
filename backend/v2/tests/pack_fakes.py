from __future__ import annotations

from collections import defaultdict

from aria2deck.application.downloads.broadcast import BroadcastMessage, TaskBroadcast


class RecordingEvents:
    """记录型打包发布端口：保存每帧并可按 user_id 取回，用于断言发布点与收件人。"""

    def __init__(self) -> None:
        self.frames: list[tuple[int, dict[str, object]]] = []

    def publish_pack_update(self, user_id: int, frame: dict[str, object]) -> None:
        self.frames.append((user_id, frame))

    def by_user(self) -> dict[int, list[dict[str, object]]]:
        grouped: dict[int, list[dict[str, object]]] = defaultdict(list)
        for user_id, frame in self.frames:
            grouped[user_id].append(frame)
        return dict(grouped)


class BrokenBus(TaskBroadcast):
    """投递必失败的广播总线：验证发布异常被适配器吞掉，不改变打包结算。"""

    def publish(self, user_ids, message: BroadcastMessage) -> None:
        raise RuntimeError("event loop is closed")
