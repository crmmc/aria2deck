from __future__ import annotations

import mmap
from pathlib import Path
from time import process_time


def read_process_counters() -> tuple[float | None, int | None]:
    try:
        cpu = process_time()
    except OSError:
        cpu = None
    try:
        pages = Path("/proc/self/statm").read_bytes().split()
        rss = int(pages[1]) * mmap.PAGESIZE
    except (OSError, IndexError, ValueError):
        rss = None
    return cpu, rss
