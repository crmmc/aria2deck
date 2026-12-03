from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ["ARIA2DECK_DEBUG"] = "true"

from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase  # noqa: E402


@pytest.fixture(autouse=True)
def _dispose_sqlite_databases(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    databases: list[SQLiteDatabase] = []
    original = SQLiteDatabase.__init__

    def track(
        self: SQLiteDatabase,
        path: Path,
        *,
        pool_size: int = 2,
        pool_timeout: float = 30,
    ) -> None:
        original(self, path, pool_size=pool_size, pool_timeout=pool_timeout)
        databases.append(self)

    monkeypatch.setattr(SQLiteDatabase, "__init__", track)
    yield

    async def close_all() -> None:
        for database in reversed(databases):
            await database.close()

    asyncio.run(close_all())
