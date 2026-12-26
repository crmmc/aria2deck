"""种子解析阈值基准：为 MAX_TORRENT_FILES 选定值提供实测依据（A4 design §8）。

不是 pytest 用例。运行方式：

    cd backend/v2 && uv run python -m tests.tools.torrent_parse_benchmark \
        --entries 1000 5000 10000 20000 50000 --repeat 5 [--output path.md]

合成种子的条目数 N 由 --entries 给定；每个 N 采 --repeat 次取中位数，输出 Markdown 表：
解析线程耗时、预览 JSON 字节、预览序列化停顿、卸载后事件循环最大停顿、同步对照停顿。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path

from aria2deck.api.contracts import TorrentFilePreviewResponse, TorrentPreviewResponse
from aria2deck.domain.torrents import TorrentMetadata, parse_torrent
from tests.download_fakes import bencode


def synthetic_torrent(entries: int) -> str:
    root = {
        "announce": "http://tracker.example/announce",
        "info": {
            "name": "bench",
            "piece length": 262144,
            "pieces": "",
            "files": [
                {"path": ["d", f"f{index}.bin"], "length": 1024} for index in range(entries)
            ],
        },
    }
    return base64.b64encode(bencode(root)).decode()


def preview_response(metadata: TorrentMetadata) -> TorrentPreviewResponse:
    # 与 api/downloads.py::preview_torrent 同一构造方式，序列化停顿就是卸载后仍留在事件循环里的那部分。
    return TorrentPreviewResponse(
        info_hash=metadata.info_hash,
        name=metadata.name,
        files=[
            TorrentFilePreviewResponse(index=file.index, path=file.path, size=file.size)
            for file in metadata.files
        ],
        total_size=metadata.total_size,
        default_selection=[file.index for file in metadata.files],
    )


def _parse_in_thread(payload: str) -> tuple[TorrentMetadata, float]:
    started = time.perf_counter()
    metadata = parse_torrent(payload)
    return metadata, (time.perf_counter() - started) * 1000


async def _max_loop_gap(action: Callable[[], object]) -> tuple[object, float]:
    """并发跑一个每 1 ms 自增的探测器，返回 action 的结果与探测器记录的最大间隙（毫秒）。"""
    ticks = 0
    gaps: list[float] = []
    stop = asyncio.Event()

    async def probe() -> None:
        nonlocal ticks
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            gaps.append((now - last) * 1000)
            ticks += 1
            last = now

    prober = asyncio.create_task(probe())
    await asyncio.sleep(0.01)
    result = action()
    if asyncio.iscoroutine(result):
        result = await result
    stop.set()
    await prober
    return result, max(gaps, default=0.0)


async def measure(payload: str) -> dict[str, float]:
    # 1. 解析线程耗时（线程内 perf_counter 差值）
    metadata, thread_ms = await asyncio.to_thread(_parse_in_thread, payload)
    # 2. 预览序列化：构造响应对象 + model_dump_json 的字节与耗时（事件循环内执行）
    started = time.perf_counter()
    body = preview_response(metadata).model_dump_json()
    serialize_ms = (time.perf_counter() - started) * 1000
    # 3. 事件循环最大停顿：实验组（卸载）与对照组（同步）
    _offloaded, offloaded_gap = await _max_loop_gap(
        lambda: asyncio.to_thread(parse_torrent, payload)
    )
    _sync, sync_gap = await _max_loop_gap(lambda: parse_torrent(payload))
    return {
        "thread_ms": thread_ms,
        "json_bytes": len(body),
        "serialize_ms": serialize_ms,
        "offloaded_gap_ms": offloaded_gap,
        "sync_gap_ms": sync_gap,
    }


def _median(values: list[float]) -> float:
    return statistics.median(values)


def run(entries: list[int], repeat: int) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    for count in entries:
        payload = synthetic_torrent(count)
        samples = [asyncio.run(measure(payload)) for _ in range(repeat)]
        row = {"entries": count}
        for key in samples[0]:
            row[key] = _median([sample[key] for sample in samples])
        rows.append(row)
    return rows


HEADER = (
    "| N | 解析线程耗时 ms | 预览 JSON 字节 | 序列化停顿 ms | 卸载后循环停顿 ms | 同步对照停顿 ms |\n"
    "| --- | --- | --- | --- | --- | --- |"
)


def render(rows: list[dict[str, float]]) -> str:
    lines = [HEADER]
    for row in rows:
        lines.append(
            f"| {int(row['entries'])} | {row['thread_ms']:.1f} | {int(row['json_bytes'])} | "
            f"{row['serialize_ms']:.1f} | {row['offloaded_gap_ms']:.1f} | {row['sync_gap_ms']:.1f} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, nargs="+", required=True)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    table = render(run(args.entries, args.repeat))
    print(table)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(table + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
