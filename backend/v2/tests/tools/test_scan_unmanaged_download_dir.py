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


@pytest.mark.parametrize(
    ("variables", "expected_name"),
    [
        ({"ARIA2DECK_DOWNLOAD_DIR": "new"}, "new"),
        ({"ARIA2C_DOWNLOAD_DIR": "aria2-legacy"}, "aria2-legacy"),
        ({"DOWNLOAD_DIR": "generic-legacy"}, "generic-legacy"),
        (
            {
                "ARIA2DECK_DOWNLOAD_DIR": "new",
                "ARIA2C_DOWNLOAD_DIR": "aria2-legacy",
                "DOWNLOAD_DIR": "generic-legacy",
            },
            "new",
        ),
        (
            {
                "ARIA2C_DOWNLOAD_DIR": "aria2-legacy",
                "DOWNLOAD_DIR": "generic-legacy",
            },
            "aria2-legacy",
        ),
    ],
    ids=[
        "application",
        "aria2-fallback",
        "generic-fallback",
        "application-priority",
        "aria2-priority",
    ],
)
def test_resolve_download_dir_environment_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, str],
    expected_name: str,
) -> None:
    for name in ("ARIA2DECK_DOWNLOAD_DIR", "ARIA2C_DOWNLOAD_DIR", "DOWNLOAD_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name, directory_name in variables.items():
        directory = tmp_path / directory_name
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))

    assert scan.resolve_download_dir(None) == (tmp_path / expected_name).resolve()


def test_resolve_download_dir_explicit_argument_has_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit"
    configured = tmp_path / "configured"
    explicit.mkdir()
    configured.mkdir()
    monkeypatch.setenv("ARIA2DECK_DOWNLOAD_DIR", str(configured))

    assert scan.resolve_download_dir(str(explicit)) == explicit.resolve()


def test_resolve_download_dir_missing_error_lists_supported_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("ARIA2DECK_DOWNLOAD_DIR", "ARIA2C_DOWNLOAD_DIR", "DOWNLOAD_DIR"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit) as raised:
        scan.resolve_download_dir(None)

    message = str(raised.value)
    for name in ("ARIA2DECK_DOWNLOAD_DIR", "ARIA2C_DOWNLOAD_DIR", "DOWNLOAD_DIR"):
        assert name in message


def test_download_dir_help_lists_current_and_fallback_variables(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        scan.parse_args(["--help"])

    assert raised.value.code == 0
    help_text = "".join(capsys.readouterr().out.split())
    for name in ("ARIA2DECK_DOWNLOAD_DIR", "ARIA2C_DOWNLOAD_DIR", "DOWNLOAD_DIR"):
        assert name in help_text
