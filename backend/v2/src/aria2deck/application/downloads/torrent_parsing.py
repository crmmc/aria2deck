from __future__ import annotations

import asyncio

from ...domain.torrents import TorrentMetadata, parse_torrent

__all__ = ["parse_torrent_offload"]


async def parse_torrent_offload(
    payload_base64: str,
    selected_file_indexes: list[int] | tuple[int, ...] | None = None,
) -> TorrentMetadata:
    """种子元数据解析的唯一线程边界：领域函数保持同步纯粹，调用方在事件循环上 await。

    大型种子的解析会阻塞事件循环数百毫秒（A4 基准：5 万条约 250 ms），所有入口
    （REST 预览、创建、重试、RPC aria2.addTorrent、A1 跟随）都经此卸载到默认执行器；
    架构门禁要求 application/api/infrastructure 内只有这里直接调用 parse_torrent。
    """
    return await asyncio.to_thread(parse_torrent, payload_base64, selected_file_indexes)
