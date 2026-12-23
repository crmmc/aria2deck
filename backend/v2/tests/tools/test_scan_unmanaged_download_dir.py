from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "tools" / "scan_unmanaged_download_dir.py"
spec = importlib.util.spec_from_file_location("scan_unmanaged_download_dir", SCRIPT)
assert spec and spec.loader
scan = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = scan
spec.loader.exec_module(scan)


def _put(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_v60_v2_layout_is_managed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    download_dir = tmp_path / "downloads"
    _put(download_dir / "objects" / f"file-{'a' * 64}")
    _put(download_dir / ".ingest" / "1" / "part")
    _put(download_dir / "packs" / "prepared-1.part")
    _put(download_dir / "42" / "a.bin")
    _put(download_dir / "stray.txt")

    tree = scan.build_unmanaged_tree(download_dir)
    assert [child.name for child in tree.children] == ["stray.txt"]
    assert scan.count_nodes(tree) == (0, 1)

    assert scan.main(["--download-dir", str(download_dir)]) == 0

    assert "unmanaged_dirs=0 unmanaged_files=1" in capsys.readouterr().out
