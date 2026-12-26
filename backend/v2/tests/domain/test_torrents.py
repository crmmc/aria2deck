from __future__ import annotations

import base64

import pytest

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.torrents import MAX_TORRENT_BYTES, MAX_TORRENT_FILES, _Parser, parse_torrent
from tests.download_fakes import bencode, make_torrent


def test_multi_file_preview_selection_and_identity() -> None:
    payload = make_torrent([("a.bin", 3), ("folder/b.bin", 5)], name="Bundle")
    metadata = parse_torrent(payload, [2])
    assert metadata.name == "Bundle"
    assert metadata.total_size == 8
    assert metadata.selected_size == 5
    assert metadata.selected_file_indexes == (2,)
    assert [(file.index, file.path, file.size) for file in metadata.files] == [
        (1, "Bundle/a.bin", 3),
        (2, "Bundle/folder/b.bin", 5),
    ]
    assert metadata.resource_key != parse_torrent(payload).resource_key
    assert parse_torrent(payload, [2, 1]).selected_file_indexes == (1, 2)


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not-base64!",
        base64.b64encode(b"").decode(),
        base64.b64encode(b"not-bencode").decode(),
        base64.b64encode(bencode({"info": {"name": "x"}}) + b"trailing").decode(),
        base64.b64encode(bencode({"name": "missing-info"})).decode(),
        make_torrent([("a", -1)]),
        make_torrent([("a", 1)], name="bad/name"),
        make_torrent([("a", 1), ("../b", 2)]),
    ],
)
def test_torrent_parser_rejects_malformed_or_unsafe_payloads(payload: str) -> None:
    with pytest.raises(DomainError):
        parse_torrent(payload)


@pytest.mark.parametrize("selection", [[], [0], [2], [1, 1], [True]])
def test_torrent_selection_is_strict(selection: list[int]) -> None:
    with pytest.raises(DomainError):
        parse_torrent(make_torrent(), selection)


def test_single_file_cannot_also_have_a_file_list() -> None:
    raw = b"d4:infod5:filesle6:lengthi1e4:name1:xee"
    with pytest.raises(DomainError):
        parse_torrent(base64.b64encode(raw).decode())


@pytest.mark.parametrize(
    "raw",
    [
        b"le",
        b"d4:infod6:lengthi1ee4:name1:xee",
        b"d1x",
        b"d4:infod6:lengthi1",
        b"d4:infod6:lengthi01e4:name1:xee",
        b"d4:infod6:lengthi-0e4:name1:xee",
        b"d4:infod6:lengthi+1e4:name1:xee",
        b"d4:infod6:lengthiXe4:name1:xee",
        b"d4:infod6:lengthi1e4:name01:xee",
        b"d4:infod6:lengthi1e4:name5:xe",
        b"d4:infod6:lengthi1e4:name1:xe1:xl",
        b"d4:infod6:lengthi1e4:name1:x",
        b"d1:x0:4:infod6:lengthi1e4:name1:xee",
        b"d" + b"1" * 5000 + b":xe",  # 超长长度前缀：int() 的 4300 位上限不得变成 500
    ],
)
def test_malformed_bencode_structure_is_rejected(raw: bytes) -> None:
    with pytest.raises(DomainError):
        parse_torrent(base64.b64encode(raw).decode())


def test_excessive_nesting_is_rejected() -> None:
    raw = b"d4:infod6:lengthi1e4:name1:xe1:x" + b"l" * 33 + b"e" * 33 + b"e"
    with pytest.raises(DomainError):
        parse_torrent(base64.b64encode(raw).decode())


@pytest.mark.parametrize(
    "info",
    [
        {"length": 1, "name": 1},
        {"length": 1, "name": b"\xff"},
        {"name": "missing-files"},
        {"files": [], "name": "empty"},
        {"files": [1], "name": "bad"},
        {"files": [{"length": 1, "path": 1}], "name": "bad"},
        {"files": [{"length": 1, "path": []}], "name": "bad"},
        {"files": [{"length": 1, "path": [".."]}], "name": "bad"},
        {"files": [{"length": "1", "path": ["a"]}], "name": "bad"},
    ],
)
def test_invalid_info_shapes_are_rejected(info: dict[str, object]) -> None:
    payload = base64.b64encode(bencode({"info": info})).decode()
    with pytest.raises(DomainError):
        parse_torrent(payload)


@pytest.mark.parametrize(
    "inside",
    [
        {"url-list": ["https://example.com"]},
        {"url-list": "https://example.com"},
        {"httpseeds": ["https://example.com"]},
        {"url-list": ["http://127.0.0.1/a"], "nodes": [["10.0.0.1", 6881]]},
    ],
)
def test_endpoints_inside_info_are_returned_unchanged(inside: dict[str, object]) -> None:
    """info 内端点键逐字节参与 info hash：不剔除、不拒绝，随原始字节交付给 aria2。"""
    payload = base64.b64encode(bencode({"info": {"length": 1, "name": "x", **inside}})).decode()
    metadata = parse_torrent(payload)
    assert metadata.payload_base64 == payload
    preserved = _Parser(base64.b64decode(metadata.payload_base64)).parse()
    assert preserved[b"info"] == _Parser(base64.b64decode(payload)).parse()[b"info"]


def test_decoded_torrent_size_limit_is_enforced_before_parsing() -> None:
    payload = base64.b64encode(b"0" * (10 * 1024 * 1024 + 1)).decode()
    with pytest.raises(DomainError):
        parse_torrent(payload)


def test_payload_is_returned_byte_for_byte_without_changing_info_identity() -> None:
    """tracker / webseed / DHT node 原样交付：应用不做公网过滤、DNS 预解析或端点重建。

    含私网、回环、NAT64 与 BEP 12 的 announce + announce-list 第 0 层副本形态，
    旧实现在这里会重建种子，现在提交字节必须与上传字节完全一致。
    """
    info = {"length": 3, "name": "file", "url-list": ["http://10.0.0.5/a"]}
    original = bencode({
        "info": info,
        "announce": "https://tracker.example/announce",
        "announce-list": [
            [
                "https://tracker.example/announce",
                "udp://127.0.0.1:6969/announce",
                "http://[64:ff9b::192.0.2.1]:8080/announce",
            ],
            ["ftp://tracker.example:21/announce"],
        ],
        "url-list": ["http://127.0.0.1/evil", "https://good.example/file.iso"],
        "httpseeds": ["http://localhost/seed"],
        "nodes": [["localhost", 6881], ["10.0.0.1", 6881], ["dht.example", 6881]],
        "comment": "safe",
        "creation date": 1,
    })
    payload = base64.b64encode(original).decode()

    metadata = parse_torrent(payload, [1])

    assert metadata.payload_base64 == payload
    assert base64.b64decode(metadata.payload_base64) == original
    assert metadata.info_hash == parse_torrent(base64.b64encode(bencode({"info": info})).decode()).info_hash
    parser = _Parser(base64.b64decode(metadata.payload_base64))
    root = parser.parse()
    assert root[b"announce"] == b"https://tracker.example/announce"
    assert root[b"announce-list"][0][0] == b"https://tracker.example/announce"
    assert root[b"url-list"] == [b"http://127.0.0.1/evil", b"https://good.example/file.iso"]
    assert root[b"nodes"] == [[b"localhost", 6881], [b"10.0.0.1", 6881], [b"dht.example", 6881]]
    assert parser.info_span is not None
    start, end = parser.info_span
    assert original[start:end] == bencode(info)
    reparsed = parse_torrent(metadata.payload_base64, [1])
    assert reparsed.resource_key == metadata.resource_key
    assert reparsed.files == metadata.files
    assert reparsed.selected_file_indexes == (1,)
    assert reparsed.selected_size == metadata.selected_size


# --- A4：文件条目上限 ---


def test_file_limit_exact_limit_is_accepted() -> None:
    payload = make_torrent([(f"f{index}.bin", 1) for index in range(MAX_TORRENT_FILES)])
    metadata = parse_torrent(payload)
    assert len(metadata.files) == MAX_TORRENT_FILES
    assert metadata.files[-1].path == f"bundle/f{MAX_TORRENT_FILES - 1}.bin"


def test_file_limit_one_over_is_rejected_with_limit_in_message() -> None:
    payload = make_torrent([(f"f{index}.bin", 1) for index in range(MAX_TORRENT_FILES + 1)])
    with pytest.raises(DomainError) as caught:
        parse_torrent(payload)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert str(caught.value) == f"种子文件条目超过上限（最多 {MAX_TORRENT_FILES} 个）"


def test_file_limit_cannot_be_bypassed_by_zero_length_files() -> None:
    """小字节高条目种子（每条 length=0、单段路径）在字节上限之下，仍按条目数拒绝。"""
    payload = make_torrent([("a", 0)] * (MAX_TORRENT_FILES + 1))
    assert len(base64.b64decode(payload)) < MAX_TORRENT_BYTES
    with pytest.raises(DomainError) as caught:
        parse_torrent(payload)
    assert "种子文件条目超过上限" in str(caught.value)


def test_file_limit_does_not_affect_single_file_torrents() -> None:
    """单文件形态只有 info.length，恒计 1 条，不走多文件分支的上限判定。"""
    metadata = parse_torrent(make_torrent([("only.bin", 7)]))
    assert [(file.index, file.path, file.size) for file in metadata.files] == [(1, "bundle", 7)]
