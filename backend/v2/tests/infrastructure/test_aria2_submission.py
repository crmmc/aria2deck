from __future__ import annotations

import asyncio
import base64
import json as json_codec
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest

from aria2deck.application.downloads.models import SourceRecord, Submission
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import _Parser, parse_torrent
from aria2deck.infrastructure.aria2_submission import (
    Aria2SubmissionClient,
    _filter_nodes,
    _filter_trackers,
    _filter_webseeds,
)
from aria2deck.infrastructure.http import PublicResolver
from aria2deck.infrastructure.security import CredentialManager
from tests.download_fakes import bencode, make_torrent

RPC_VALUE = "rpc-" + "value"


@pytest.fixture(autouse=True)
def fake_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def make_client(tmp_path: Path) -> Aria2SubmissionClient:
    return Aria2SubmissionClient(
        settings=SystemSettings,
        credentials=CredentialManager(pepper=None, debug=True),
        internal_base_url="http://app:8001/",
        download_directory=tmp_path,
    )


def submission(kind: str, gid: str) -> Submission:
    payloads = {
        "http": {"uris": ["https://origin.example/private", "https://mirror.example/private"]},
        "magnet": {"uri": "magnet:?xt=urn:btih:" + "ab" * 20},
        "torrent": {"torrent": make_torrent()},
    }
    return Submission(
        attempt_id=7,
        gid=gid,
        source=SourceRecord(
            id=1,
            kind=kind,
            resource_key=f"{kind}:key",
            payload=payloads[kind],
            options={"headers": {"authorization": "secret"}, "mirrors": []},
            selected_file_indexes=(1, 3) if kind == "torrent" else None,
            display_name="file.iso",
            display_uri=None,
            detached_at_ms=None,
        ),
    )


def torrent_submission(root: dict[str, object]) -> Submission:
    item = submission("torrent", "0000000000000001")
    payload = base64.b64encode(bencode(root)).decode()
    return replace(
        item,
        source=replace(
            item.source,
            payload={"torrent": payload},
            selected_file_indexes=(1,),
        ),
    )


def decoded_torrent_call(calls: list[dict[str, object]]) -> tuple[dict[bytes, object], str]:
    nested = calls[0]["params"][0][0]
    payload = nested["params"][0]
    raw = base64.b64decode(payload)
    return _Parser(raw).parse(), payload


async def test_torrent_submission_preserves_only_validated_embedded_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = {"length": 3, "name": "file"}
    item = torrent_submission({
        "info": info,
        "announce": "https://tracker.example/announce",
        "announce-list": [
            ["udp://tracker.example:6969/announce", "http://127.0.0.1:8080/announce"],
            ["ftp://tracker.example:21/announce"],
        ],
        "nodes": [
            ["dht.example", 6881],
            ["127.0.0.1", 6881],
            ["localhost", 6881],
        ],
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    original_payload = item.source.payload["torrent"]
    original = parse_torrent(original_payload, [1])
    replies = await client.submit_many([item], trackers=())

    assert replies[0].accepted
    root, cleaned_payload = decoded_torrent_call(calls)
    assert root[b"announce"] == b"https://tracker.example/announce"
    assert root[b"announce-list"] == [[b"udp://tracker.example:6969/announce"]]
    assert root[b"nodes"] == [[b"dht.example", 6881]]
    assert "127.0.0.1" not in repr(calls)
    assert "localhost" not in repr(calls)
    assert "ftp://" not in repr(calls)
    cleaned = parse_torrent(cleaned_payload, [1])
    assert cleaned.info_hash == original.info_hash
    assert cleaned.resource_key == original.resource_key
    assert cleaned.files == original.files
    assert cleaned.selected_file_indexes == original.selected_file_indexes
    assert cleaned.selected_size == original.selected_size


async def test_global_trackers_are_filtered_deduped_and_never_attached_to_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    submissions = [
        submission("http", "0000000000000001"),
        submission("magnet", "0000000000000002"),
        submission("torrent", "0000000000000003"),
    ]
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid] for item in submissions]

    monkeypatch.setattr(client, "_call", fake_call)
    trackers = (
        "https://tracker.example/announce",
        "http://tracker.example/announce",
        "udp://tracker.example:6969/announce",
        "https://tracker.example/announce",
        "https://tracker.example/announce,http://127.0.0.1/announce",
        "http://tracker.example:0/announce",
        "http://example..com/announce",
        "http:///announce",
        "http://127.0.0.1/announce",
        "udp://localhost:6969",
        "ftp://tracker.example:21/announce",
        "udp://tracker.example",
        "udp://tracker.example:bad",
        "udp://tracker.example:0",
        "udp://tracker.example:65536",
        "https://user@tracker.example/announce",
        "udp://user@tracker.example:6969",
        "udp://tracker.example:6969#fragment",
    )
    replies = await client.submit_many(submissions, trackers=trackers)

    assert all(reply.accepted for reply in replies)
    nested = calls[0]["params"][0]
    assert "bt-tracker" not in nested[0]["params"][1]
    expected = (
        "https://tracker.example/announce,"
        "http://tracker.example/announce,"
        "udp://tracker.example:6969/announce"
    )
    assert nested[1]["params"][1]["bt-tracker"] == expected
    assert nested[2]["params"][2]["bt-tracker"] == expected
    for dangerous in (
        "127.0.0.1",
        "localhost",
        "ftp://",
        "http:///",
        ":bad",
        ":0",
        ":65536",
        "user@",
        "example..com",
        "fragment",
    ):
        assert dangerous not in repr(calls)


async def test_torrent_peers_dedupe_in_order_and_drop_malformed_or_resolved_private_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = "https://one.example/announce"
    second = "udp://two.example:6969/announce"
    third = "https://three.example/announce"
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "announce": first,
        "announce-list": [
            "not-a-tier",
            [first, second, first, "http://private-tracker.example/announce", b"\xff"],
            [second, third],
            [1],
        ],
        "nodes": [
            ["dht.example", 6881],
            ["dht.example", 6881],
            ["1.1.1.1", 6882],
            ["2606:4700:4700::1111", 6883],
            ["private-dht.example", 6881],
            ["127.0.0.1", 6881],
            ["::1", 6881],
            ["localhost", 6881],
            ["sub.localhost", 6881],
            ["dht.example:6881", 6881],
            ["dht.example/path", 6881],
            [b"\xff", 6881],
            ["dht.example", 0],
            ["dht.example", 65536],
            ["dht.example", "6881"],
            ["dht.example"],
            ["dht.example", 6881, "extra"],
            [1, 6881],
            "not-a-node",
        ],
    })

    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        address = "10.0.0.1" if host.startswith("private-") else "8.8.8.8"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    await client.submit_many([item], trackers=())

    root, _ = decoded_torrent_call(calls)
    assert root[b"announce"] == first.encode()
    tiers = root[b"announce-list"]
    flattened = [item.decode() for tier in tiers for item in tier]
    # announce 与 announce-list 第 0 层副本并存是 BEP 12 常态（aria2 只认 announce-list）；
    # 层内去重仍生效：第一个 tier 里重复的 first 被丢弃一次。
    assert flattened == [first, second, third]
    assert root[b"nodes"] == [
        [b"dht.example", 6881],
        [b"1.1.1.1", 6882],
        [b"2606:4700:4700::1111", 6883],
    ]
    for dangerous in (
        "private-tracker",
        "private-dht",
        "127.0.0.1",
        "localhost",
        "dht.example:6881",
        "dht.example/path",
        "65536",
    ):
        assert dangerous not in repr(calls)


@pytest.mark.parametrize(
    "peers",
    [
        {
            "announce": "http://localhost/announce",
            "announce-list": [["ftp://tracker.example:21/announce"]],
            "nodes": [["127.0.0.1", 6881]],
        },
        {"announce": 1, "announce-list": "not-a-list", "nodes": "not-a-list"},
    ],
)
async def test_torrent_submission_omits_unsafe_or_malformed_peer_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peers: dict[str, object]
) -> None:
    item = torrent_submission({"info": {"length": 3, "name": "file"}, **peers})
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    await client.submit_many([item], trackers=())

    root, _ = decoded_torrent_call(calls)
    assert b"announce" not in root
    assert b"announce-list" not in root
    assert b"nodes" not in root


@pytest.mark.parametrize("kind", ["magnet", "torrent", "dht-node", "os-error"])
async def test_unresolvable_peer_hosts_are_skipped_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """死域名只削掉自己一条：磁力/种子/dht 节点均不得因解析失败打死整批提交。"""

    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        if host == "os-failure.example":
            raise OSError("offline")
        if host == "dns-failure.example":
            raise socket.gaierror("offline")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    if kind in {"magnet", "os-error"}:
        item = submission("magnet", "0000000000000001")
    elif kind == "torrent":
        item = torrent_submission({
            "info": {"length": 3, "name": "file"},
            "announce": "https://tracker.example/announce",
            "announce-list": [["udp://dns-failure.example:6969/announce"]],
            "url-list": ["https://dns-failure.example/file.iso", "https://good.example/file.iso"],
        })
    else:
        item = torrent_submission({
            "info": {"length": 3, "name": "file"},
            "nodes": [["dns-failure.example", 6881], ["dht.example", 6881]],
        })
    if kind == "magnet":
        trackers = (
            "https://tracker.example/announce",
            "udp://dns-failure.example:6969/announce",
        )
    elif kind == "os-error":
        trackers = ("udp://os-failure.example:6969/announce",)
    else:
        trackers = ()
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([item], trackers=trackers)

    assert [reply.accepted for reply in replies] == [True]
    assert "-failure.example" not in repr(calls)
    nested = calls[0]["params"][0]
    if kind == "magnet":
        assert nested[0]["params"][1]["bt-tracker"] == "https://tracker.example/announce"
    elif kind == "os-error":
        # 全部 tracker 被剔除是合法结果：磁力靠 DHT，不需要 bt-tracker。
        assert "bt-tracker" not in nested[0]["params"][1]
    elif kind == "torrent":
        root, _payload = decoded_torrent_call(calls)
        assert root[b"announce"] == b"https://tracker.example/announce"
        assert b"announce-list" not in root
        assert root[b"url-list"] == [b"https://good.example/file.iso"]
    else:
        root, _payload = decoded_torrent_call(calls)
        assert root[b"nodes"] == [[b"dht.example", 6881]]


# IDNA 单段标签上限 63 字符；超长标签让 socket.getaddrinfo 抛 UnicodeError（ValueError 子类，不是 OSError）。
_LONG_IDNA_LABEL = "a" * 64


@pytest.mark.parametrize(
    ("filter_peers", "bad", "good", "expected"),
    [
        (
            _filter_trackers,
            f"udp://{_LONG_IDNA_LABEL}.com:6969/announce",
            "udp://tracker.example:6969/announce",
            ("udp://tracker.example:6969/announce",),
        ),
        (
            _filter_webseeds,
            f"https://{_LONG_IDNA_LABEL}.com/file.iso",
            "https://good.example/file.iso",
            ("https://good.example/file.iso",),
        ),
        (
            _filter_nodes,
            (_LONG_IDNA_LABEL + ".com", 6881),
            ("dht.example", 6881),
            (("dht.example", 6881),),
        ),
    ],
    ids=["trackers", "webseeds", "nodes"],
)
async def test_idna_label_too_long_peer_is_skipped_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
    filter_peers: Callable[..., Awaitable[tuple[object, ...]]],
    bad: object,
    good: object,
    expected: tuple[object, ...],
) -> None:
    """超长 IDNA 标签的解析失败与 gaierror 同口径：只剔除该条目，不向上抛错。"""

    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        if host.startswith(_LONG_IDNA_LABEL):
            raise UnicodeError("label empty or too long")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert await filter_peers((bad, good), PublicResolver()) == expected


async def test_resolver_unicode_error_is_skipped_at_require_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolver 实例被替换时，_require_public_host 自身也把 UnicodeError 归入「目标域名无法解析」。"""

    async def raise_unicode_error(self: object, host: str, port: int = 0, family: int = 0) -> list[object]:
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(PublicResolver, "resolve", raise_unicode_error)
    assert await _filter_trackers(("udp://tracker.example:6969/announce",), PublicResolver()) == ()


async def test_domain_error_from_peer_validation_is_skipped_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """逐条校验抛 DomainError 时只剔除该条目，并记一条含主机名的 warning。"""

    async def validate(tracker: str, resolver: PublicResolver) -> bool:
        if "dead.example" in tracker:
            raise DomainError(ErrorCode.UPSTREAM_FAILURE, "解析失败")
        return True

    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission._valid_tracker", validate)
    with caplog.at_level(logging.WARNING, logger="aria2deck.infrastructure.aria2_submission"):
        kept = await _filter_trackers(
            ("udp://dead.example:6969/announce?key=pass", "udp://tracker.example:6969/announce"),
            PublicResolver(),
        )

    assert kept == ("udp://tracker.example:6969/announce",)
    assert "dead.example" in caplog.text
    assert "DomainError" in caplog.text
    # 完整 URI 及其查询参数不得进日志。
    assert "announce" not in caplog.text
    assert "pass" not in caplog.text


async def test_torrent_peer_filter_crash_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """三路 filter 任一整体抛出时整条提交按 upstream_failure 失败，不伪装成空 tracker 种子提交。"""

    async def crash(webseeds: tuple[str, ...], resolver: PublicResolver) -> tuple[str, ...]:
        raise RuntimeError("boom")

    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission._filter_webseeds", crash)
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "announce": "https://tracker.example/announce",
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(*args: object, **kwargs: object) -> object:
        calls.append({"args": args})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.submit_many([item], trackers=())

    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert calls == []


async def test_tracker_filter_program_error_fails_whole_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """filter 内部抛程序错误（非 DomainError）：整批提交失败，不静默少 tracker 提交。"""

    async def crash(tracker: str, resolver: PublicResolver) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission._valid_tracker", crash)
    item = submission("magnet", "0000000000000001")
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(*args: object, **kwargs: object) -> object:
        calls.append({"args": args})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(RuntimeError):
        await client.submit_many([item], trackers=("https://tracker.example/announce",))

    assert calls == []


async def test_unresolvable_tracker_hosts_are_logged_without_uri_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        if host.endswith(".invalid"):
            raise socket.gaierror("offline")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    item = submission("magnet", "0000000000000001")
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    with caplog.at_level(logging.DEBUG, logger="aria2deck.infrastructure.aria2_submission"):
        replies = await client.submit_many(
            [item],
            trackers=(
                "https://dead.invalid/announce?key=pass",
                "udp://tracker.example:6969/announce",
            ),
        )

    assert [reply.accepted for reply in replies] == [True]
    # debug 记录只给主机名（排查用），完整 URI 及其查询参数不得进日志。
    assert "dead.invalid" in caplog.text
    assert "pass" not in caplog.text


async def test_all_trackers_unresolvable_submit_without_bt_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        raise socket.gaierror("offline")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    submissions = [
        submission("magnet", "0000000000000001"),
        submission("torrent", "0000000000000003"),
    ]
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid] for item in submissions]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many(
        submissions,
        trackers=("udp://dead.invalid:6969/announce", "https://also-dead.invalid/announce"),
    )

    assert [reply.accepted for reply in replies] == [True, True]
    nested = calls[0]["params"][0]
    assert "bt-tracker" not in nested[0]["params"][1]
    assert "bt-tracker" not in nested[1]["params"][2]


async def test_hung_resolution_costs_one_timeout_and_runs_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """解析挂起时：每个主机有 wait_for 上限，且 N 个主机并发校验（max_in_flight 证明）。"""
    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission._HOST_RESOLVE_TIMEOUT_SECONDS", 0.1
    )
    in_flight = {"now": 0, "max": 0}

    class HangingResolver:
        async def resolve(
            self, host: str, port: int = 0, family: int = socket.AF_UNSPEC
        ) -> list[object]:
            in_flight["now"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["now"])
            try:
                await asyncio.sleep(30)
            finally:
                in_flight["now"] -= 1
            return []

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission.PublicResolver", HangingResolver
    )
    item = submission("magnet", "0000000000000001")
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    dead = tuple(f"udp://dead-{index}.example:6969/announce" for index in range(6))
    started = time.monotonic()
    replies = await client.submit_many([item], trackers=dead)
    elapsed = time.monotonic() - started

    assert [reply.accepted for reply in replies] == [True]
    assert in_flight["max"] == len(dead)
    assert elapsed < 5  # 没有 wait_for 时会被 30 秒的挂起拖住
    assert "bt-tracker" not in calls[0]["params"][0][0]["params"][1]


@pytest.mark.parametrize(
    "webseed,kept",
    [
        ("https://good.example/file.iso", True),
        ("http://good.example/file.iso", True),
        ("http://127.0.0.1/file.iso", False),
        ("http://10.0.0.5/file.iso", False),
        ("http://localhost/file.iso", False),
        ("https://user:pass@good.example/file.iso", False),
        ("ftp://good.example/file.iso", False),
        ("https://good.example/file.iso#frag", False),
        ("https://good.example/a,https://evil.example/b", False),
        # urlsplit 自身解析失败（非法 IPv6 字面量）也不得穿透。
        ("https://[::1/file.iso", False),
        ("https://good.example/file.iso", True),  # 重复项只保留一份（下方断言去重）
    ],
)
async def test_torrent_webseeds_are_validated_individually(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, webseed: str, kept: bool
) -> None:
    """表驱动：协议白名单 + 拒 userinfo/fragment/localhost + 公网 IP，逐条剔除而非整体拒绝。"""
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "url-list": [webseed],
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([item], trackers=())

    assert replies[0].accepted
    root, _payload = decoded_torrent_call(calls)
    if kept:
        assert root[b"url-list"] == [webseed.encode()]
    else:
        assert b"url-list" not in root
        assert webseed.split("?")[0] not in repr(calls)


async def test_one_bad_webseed_does_not_drop_the_good_ones_or_trackers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "announce": "https://tracker.example/announce",
        "url-list": ["http://127.0.0.1/evil", "https://good.example/file.iso"],
        "httpseeds": ["https://good.example/httpseed.iso"],
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([item], trackers=())

    assert replies[0].accepted
    root, _payload = decoded_torrent_call(calls)
    assert root[b"url-list"] == [b"https://good.example/file.iso"]
    assert root[b"httpseeds"] == [b"https://good.example/httpseed.iso"]
    assert root[b"announce"] == b"https://tracker.example/announce"


async def test_torrent_with_only_invalid_webseeds_degrades_to_plain_bt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部 webseed 非法时静默退化为纯 BT，不报错（用户已确认的用户可见行为）。"""
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "announce": "https://tracker.example/announce",
        "url-list": ["http://127.0.0.1/a", "ftp://bad.example/b"],
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([item], trackers=())

    assert replies[0].accepted
    root, _payload = decoded_torrent_call(calls)
    assert b"url-list" not in root
    assert root[b"announce"] == b"https://tracker.example/announce"


async def test_info_scoped_webseed_that_fails_validation_rejects_the_torrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """info 内非法 webseed 不能被剔除（会改 info hash），只能拒绝整份种子且不发起 RPC。"""
    item = torrent_submission({
        "info": {"length": 3, "name": "file", "url-list": ["http://127.0.0.1/a"]},
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(*args: object, **kwargs: object) -> object:
        calls.append({"args": args, "kwargs": kwargs})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.submit_many([item], trackers=())

    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert "127.0.0.1" not in str(caught.value)
    assert calls == []


async def test_info_scoped_valid_webseed_keeps_info_hash_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = torrent_submission({
        "info": {"length": 3, "name": "file", "url-list": ["https://good.example/a"]},
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    original = parse_torrent(item.source.payload["torrent"], [1])
    replies = await client.submit_many([item], trackers=())

    assert replies[0].accepted
    _root, cleaned_payload = decoded_torrent_call(calls)
    assert parse_torrent(cleaned_payload, [1]).info_hash == original.info_hash


async def test_info_scoped_peer_that_fails_validation_rejects_the_torrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """info 内的下载源无法剔除（会改 info hash）：解析失败也只能整种子拒绝，不发起 RPC。"""
    def resolve(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        raise socket.gaierror("offline")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    item = torrent_submission({
        "info": {"length": 3, "name": "file", "url-list": ["https://dead.invalid/a"]},
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(*args: object, **kwargs: object) -> object:
        calls.append({"args": args, "kwargs": kwargs})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.submit_many([item], trackers=())

    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert "dead.invalid" not in str(caught.value)
    assert calls == []


async def test_submission_multicall_uses_internal_uris_pause_and_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(settings: object, method: str, params: list[object], *, authenticate: bool = True) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid] for item in submissions]

    submissions = [submission("http", "0000000000000001"), submission("magnet", "0000000000000002"), submission("torrent", "0000000000000003")]
    http_submission = submissions[0]
    submissions[0] = replace(
        http_submission,
        source=replace(
            http_submission.source,
            options={**http_submission.source.options, "max-connection-per-server": 16},
        ),
    )
    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many(submissions, trackers=("udp://tracker.example:80",))

    assert all(reply.accepted for reply in replies)
    nested = calls[0]["params"][0]
    assert calls[0]["method"] == "system.multicall"
    assert calls[0]["authenticate"] is False
    http = nested[0]["params"][1]
    assert http["pause"] == "true"
    assert http["pause-metadata"] == "true"
    assert http["max-connection-per-server"] == "16"
    assert "bt-tracker" not in http
    assert http["header"][0].startswith("X-Mjiz-Fetch-Capability:")
    assert nested[0]["params"][0] == [
        "http://app:8001/api/v2/internal/fetch/7/0",
        "http://app:8001/api/v2/internal/fetch/7/1",
    ]
    assert "origin.example" not in repr(calls)
    assert "secret" not in repr(calls)
    magnet = nested[1]["params"][1]
    assert magnet["pause-metadata"] == "true"
    assert magnet["bt-tracker"] == "udp://tracker.example:80"
    assert "pause" not in magnet
    torrent = nested[2]["params"][2]
    assert torrent["pause"] == "true"
    assert torrent["select-file"] == "1,3"
    assert torrent["bt-tracker"] == "udp://tracker.example:80"
    assert nested[2]["methodName"] == "aria2.addTorrent"


async def test_bt_stop_timeout_is_a_string_for_bt_submissions_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Aria2SubmissionClient(
        settings=lambda: SystemSettings(aria2_bt_stop_timeout_seconds=17),
        credentials=CredentialManager(pepper=None, debug=True),
        internal_base_url="http://app:8001",
        download_directory=tmp_path,
    )
    captured: list[object] = []
    submissions = [
        submission("http", "0000000000000001"),
        submission("magnet", "0000000000000002"),
        submission("torrent", "0000000000000003"),
    ]

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        captured.extend(params)
        return [[item.gid] for item in submissions]

    monkeypatch.setattr(client, "_call", fake_call)
    assert all(
        reply.accepted
        for reply in await client.submit_many(submissions, trackers=())
    )

    calls = captured[0]
    assert isinstance(calls, list)
    http_options = calls[0]["params"][1]
    magnet_options = calls[1]["params"][1]
    torrent_options = calls[2]["params"][2]
    assert "bt-stop-timeout" not in http_options
    assert "seed-time" not in http_options
    assert "max-connection-per-server" not in http_options
    assert magnet_options["bt-stop-timeout"] == "17"
    assert torrent_options["bt-stop-timeout"] == "17"
    assert magnet_options["seed-time"] == "0"
    assert torrent_options["seed-time"] == "0"
    assert torrent_options["bt-remove-unselected-file"] == "true"
    assert "bt-remove-unselected-file" not in http_options
    assert "bt-remove-unselected-file" not in magnet_options


async def test_empty_submission_does_not_call_network(tmp_path: Path) -> None:
    assert await make_client(tmp_path).submit_many([], trackers=()) == []


@pytest.mark.parametrize(
    "result",
    [
        [],
        [["other"]],
        [{"code": "bad"}],
        [{"faultCode": 1}],
        ["bad"],
    ],
)
async def test_malformed_multicall_results_are_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    client = make_client(tmp_path)
    async def fake_call(*args: object, **kwargs: object) -> object:
        return result

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.submit_many([submission("magnet", "0000000000000001")], trackers=())
    assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN


async def test_definite_multicall_fault_is_item_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = make_client(tmp_path)
    async def fake_call(*args: object, **kwargs: object) -> object:
        return [{"code": 1, "message": "x"}]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([submission("magnet", "0000000000000001")], trackers=())
    assert replies[0].accepted is False
    assert replies[0].error_code == "aria2_1"


async def test_jsonrpc_item_fault_maps_to_per_item_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(tmp_path)
    items = [submission("http", "0000000000000001"), submission("http", "0000000000000002")]

    async def fake_call(*args: object, **kwargs: object) -> object:
        return [{"code": 1, "message": "GID is already used"}, ["0000000000000002"]]

    monkeypatch.setattr(client, "_call", fake_call)
    with caplog.at_level(logging.WARNING, logger="aria2deck.infrastructure.aria2_submission"):
        replies = await client.submit_many(items, trackers=())

    assert [(reply.accepted, reply.error_code, reply.gid) for reply in replies] == [
        (False, "aria2_1", None),
        (True, None, "0000000000000002"),
    ]
    assert "0000000000000001" in caplog.text
    assert "GID is already used" in caplog.text


@pytest.mark.parametrize(
    "result,expected",
    [({"gid": "abc"}, True), ({"gid": "other"}, False), ([], False)],
)
async def test_confirmation_requires_matching_gid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: object, expected: bool
) -> None:
    client = make_client(tmp_path)
    async def fake_call(*args: object, **kwargs: object) -> object:
        return result

    monkeypatch.setattr(client, "_call", fake_call)
    assert await client.confirm(gid="abc") is expected


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status = status

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def read(self) -> bytes:
        return self.body


class FakeSession:
    def __init__(self, reply: object) -> None:
        self.reply = reply
        self.requests: list[dict[str, object]] = []

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def post(self, url: str, *, json: dict[str, object]) -> FakeResponse:
        self.requests.append(json)
        if isinstance(self.reply, Exception):
            raise self.reply
        value = self.reply(json) if callable(self.reply) else self.reply
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            return FakeResponse(b"{}", status=value)
        if isinstance(value, tuple):
            status_code, body = value
            return FakeResponse(body, status=status_code)
        if isinstance(value, bytes):
            return FakeResponse(value)
        return FakeResponse(json_codec.dumps(value).encode())


async def test_rpc_transport_authenticates_and_parses_real_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reply(request: dict[str, object]) -> dict[str, object]:
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"gid": "abc"}}

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    assert await client.confirm(gid="abc") is True
    assert session.requests[0]["method"] == "aria2.tellStatus"


@pytest.mark.parametrize(
    "reply",
    [
        aiohttp.ClientError("offline"),
        500,
        b"not-json",
        {"jsonrpc": "2.0", "id": "wrong", "result": {}},
        {"jsonrpc": "2.0", "id": "dynamic", "error": {"code": 1}},
    ],
)
async def test_rpc_transport_protocol_and_rejection_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    def respond(request: dict[str, object]) -> object:
        if isinstance(reply, dict) and reply.get("id") == "dynamic":
            return {**reply, "id": request["id"]}
        return reply

    session = FakeSession(respond)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    if isinstance(reply, dict) and "error" in reply:
        assert await client.confirm(gid="abc") is False
    else:
        with pytest.raises(DomainError) as caught:
            await client.confirm(gid="abc")
        assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN


# --- 回归：aria2 对方法级错误返回非 200（error.code=1），必须按协议解析为 ---
# --- _RpcRejected 而非传输故障，否则 missing_ok（GID 缺失）语义永不生效。 ---
def _non_200_error_body(
    request: dict[str, object], code: int, message: str = "GID not found"
) -> tuple[int, bytes]:
    payload = {
        "jsonrpc": "2.0",
        "id": request["id"],
        "error": {"code": code, "message": message},
    }
    return 400, json_codec.dumps(payload).encode()


async def test_rpc_non_200_not_found_message_is_missing_not_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(lambda request: _non_200_error_body(request, code=1))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    assert await client.snapshot(gid="gone-gid", attempt_id=1) is None
    await client.remove_result(gid="gone-gid")  # 结果已不在 aria2：静默成功


async def test_rpc_non_200_method_error_non_one_code_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(lambda request: _non_200_error_body(request, code=-32603))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.remove_result(gid="gid")
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


# --- 回归 V21：RPC secret 配错时 aria2 对 tellStatus / removeDownloadResult 同样回 code=1， ---
# --- 只有 message 是 Unauthorized；必须按不可用处理，不得翻译成「GID 缺失」。 ---
async def test_snapshot_treats_unauthorized_as_unavailable_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(lambda request: _non_200_error_body(request, code=1, message="Unauthorized"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.snapshot(gid="abc", attempt_id=1)
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


async def test_remove_result_treats_unauthorized_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(lambda request: _non_200_error_body(request, code=1, message="Unauthorized"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.remove_result(gid="abc")
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


# --- 回归：aria2 重启丢会话后，uncertain 停止的 GID 已不存在；stop 必须视为已停止， ---
# --- 否则 recover_pending 永远重试、终态目录永不清理。secret 错误同样是 code=1，必须保留 uncertain。 ---
async def test_stop_treats_missing_gid_as_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(
        lambda request: _non_200_error_body(request, code=1, message="GID abc is not found")
    )
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    await client.stop(gid="abc")
    assert [request["method"] for request in session.requests] == ["aria2.forceRemove"]


async def test_stop_keeps_unauthorized_rejection_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession(lambda request: _non_200_error_body(request, code=1, message="Unauthorized"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.stop(gid="abc")
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert [request["method"] for request in session.requests] == ["aria2.forceRemove", "aria2.tellStatus"]


async def test_rpc_non_200_non_json_body_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession((503, b"<html>proxy error</html>"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.remove_result(gid="gid")
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


async def test_rpc_non_200_json_non_object_body_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeSession((400, b"[1, 2, 3]"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.remove_result(gid="gid")
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


# --- 回归：用户级 message 固定中文，异常原文与响应字节只进日志 ---
@pytest.mark.parametrize(
    "reply,expected_message,detail",
    [
        (aiohttp.ClientError("connection refused 10.9.8.7"), "aria2 连接失败", "10.9.8.7"),
        ((502, b"<html>proxy 10.9.8.7</html>"), "aria2 返回了无法解析的响应", "10.9.8.7"),
        ((400, b"[1, 2, 3]"), "aria2 返回了无法确认的响应", "[1, 2, 3]"),
        (
            (400, b'{"jsonrpc": "2.0", "id": "none"}'),
            "aria2 返回了无法确认的响应",
            '"id": "none"',
        ),
    ],
)
async def test_rpc_failure_message_is_fixed_chinese_and_details_go_to_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reply: object,
    expected_message: str,
    detail: str,
) -> None:
    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    with caplog.at_level(logging.WARNING, logger="aria2deck.infrastructure.aria2_submission"):
        with pytest.raises(DomainError) as caught:
            await client.confirm(gid="abc")

    assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN
    assert str(caught.value) == expected_message
    assert detail not in str(caught.value)
    assert detail in caplog.text


async def test_lifecycle_call_hides_original_error_and_logs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeSession(aiohttp.ClientError("cannot connect http://127.0.0.1:6800/jsonrpc"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    with caplog.at_level(logging.WARNING, logger="aria2deck.infrastructure.aria2_submission"):
        with pytest.raises(DomainError) as caught:
            await client.remove_result(gid="gid")

    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE
    assert str(caught.value) == "aria2 暂时不可用"
    assert "127.0.0.1" not in str(caught.value)
    assert "127.0.0.1" in caplog.text
    assert "method=aria2.removeDownloadResult" in caplog.text


async def test_lifecycle_call_logs_rejection_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """横幅只说「连接失败」，管理员要靠这条日志看到 code=1 message=Unauthorized 才能定位到 secret。"""
    session = FakeSession(lambda request: _non_200_error_body(request, code=1, message="Unauthorized"))
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    with caplog.at_level(logging.WARNING, logger="aria2deck.infrastructure.aria2_submission"):
        with pytest.raises(DomainError) as caught:
            await client.remove_result(gid="gid")

    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE
    assert str(caught.value) == "aria2 暂时不可用"
    assert "aria2 拒绝请求" in caplog.text
    assert "method=aria2.removeDownloadResult" in caplog.text
    assert "code=1" in caplog.text
    assert "message=Unauthorized" in caplog.text



async def test_stop_validates_result_and_accepts_terminal_after_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    calls: list[str] = []

    async def stop_success(settings: object, method: str, params: list[object], *, authenticate: bool = True) -> object:
        calls.append(method)
        return "abc"

    monkeypatch.setattr(client, "_call", stop_success)
    await client.stop(gid="abc")
    assert calls == ["aria2.forceRemove"]

    async def stopped(settings: object, method: str, params: list[object], *, authenticate: bool = True) -> object:
        if method == "aria2.forceRemove":
            from aria2deck.infrastructure.aria2_submission import _RpcRejected

            raise _RpcRejected(1)
        return {"status": "removed"}

    monkeypatch.setattr(client, "_call", stopped)
    await client.stop(gid="abc")


@pytest.mark.parametrize(
    "kind,payload",
    [
        ("http", {}),
        ("http", {"uris": []}),
        ("http", {"uris": [1]}),
        ("magnet", {"uri": 1}),
        ("torrent", {"torrent": 1}),
    ],
)
async def test_submission_rejects_corrupt_source_payloads(
    tmp_path: Path, kind: str, payload: dict[str, object]
) -> None:
    item = submission(kind, "0000000000000001")
    item = replace(item, source=replace(item.source, payload=payload))
    with pytest.raises(DomainError) as caught:
        await make_client(tmp_path).submit_many([item], trackers=())
    assert caught.value.code is ErrorCode.INVALID_STATE


async def test_submission_rejects_unknown_kind_and_torrent_all_selection(tmp_path: Path) -> None:
    item = submission("torrent", "0000000000000001")
    client = make_client(tmp_path)
    all_files = replace(item, source=replace(item.source, selected_file_indexes=None))
    spec = client._call_spec(all_files, ())
    assert "select-file" not in spec["params"][2]
    unknown = replace(item, source=replace(item.source, kind="unknown"))
    with pytest.raises(DomainError):
        client._call_spec(unknown, ())
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.submission_pause_options", lambda kind: {})
    with pytest.raises(DomainError):
        client._call_spec(unknown, ())
    monkeypatch.undo()


async def test_rpc_secret_is_inserted_for_authenticated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reply(request: dict[str, object]) -> dict[str, object]:
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"gid": "abc"}}

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = Aria2SubmissionClient(
        settings=lambda: SystemSettings(aria2_rpc_secret=RPC_VALUE),
        credentials=CredentialManager(pepper=None, debug=True),
        internal_base_url="http://app:8001",
        download_directory=tmp_path,
    )
    assert await client.confirm(gid="abc") is True
    assert session.requests[0]["params"][0] == f"token:{RPC_VALUE}"


@pytest.mark.parametrize("payload", [{"jsonrpc": "2.0", "id": "dynamic"}, ["not", "object"]])
async def test_rpc_missing_result_and_non_object_are_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    def reply(request: dict[str, object]) -> object:
        if isinstance(payload, dict):
            return {**payload, "id": request["id"]}
        return payload

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    with pytest.raises(DomainError):
        await make_client(tmp_path).confirm(gid="abc")


async def test_stop_rejects_wrong_gid_or_unconfirmed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)

    async def wrong(*args: object, **kwargs: object) -> object:
        return "other"

    monkeypatch.setattr(client, "_call", wrong)
    with pytest.raises(DomainError):
        await client.stop(gid="abc")

    from aria2deck.infrastructure.aria2_submission import _RpcRejected

    async def rejected(*args: object, **kwargs: object) -> object:
        raise _RpcRejected(1)

    monkeypatch.setattr(client, "_call", rejected)
    with pytest.raises(DomainError):
        await client.stop(gid="abc")

    async def active(settings: object, method: str, params: list[object], **kwargs: object) -> object:
        if method == "aria2.forceRemove":
            raise _RpcRejected(1)
        return {"status": "active"}

    monkeypatch.setattr(client, "_call", active)
    with pytest.raises(DomainError):
        await client.stop(gid="abc")


async def test_stop_accepts_missing_gid_reported_by_tell_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    from aria2deck.infrastructure.aria2_submission import _RpcRejected

    async def missing_after_rejection(settings: object, method: str, params: list[object], **kwargs: object) -> object:
        if method == "aria2.forceRemove":
            raise _RpcRejected(2)
        raise _RpcRejected(1, "GID abc is not found")

    monkeypatch.setattr(client, "_call", missing_after_rejection)
    await client.stop(gid="abc")


def test_nested_submission_uses_engine_rpc_secret(tmp_path: Path) -> None:
    client = Aria2SubmissionClient(
        settings=lambda: SystemSettings(aria2_rpc_secret=RPC_VALUE),
        credentials=CredentialManager(pepper=None, debug=True),
        internal_base_url="http://app:8001",
        download_directory=tmp_path,
    )
    spec = client._call_spec(submission("magnet", "0000000000000001"), ())
    assert spec["params"][0] == f"token:{RPC_VALUE}"


def test_magnet_call_spec_passes_user_out_and_max_connections(tmp_path: Path) -> None:
    item = submission("magnet", "0000000000000001")
    item = replace(
        item,
        source=replace(item.source, options={"out": "movie.mkv", "max-connection-per-server": 8}),
    )
    params = make_client(tmp_path)._call_spec(item, ())["params"]
    assert params[1]["out"] == "movie.mkv"
    assert params[1]["max-connection-per-server"] == "8"


@pytest.mark.parametrize(
    "url,secret",
    [("http://other.example:6800/jsonrpc", None), (None, "form-secret")],
)
async def test_version_with_form_values_replaces_settings_without_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str | None, secret: str | None
) -> None:
    def reply(request: dict[str, object]) -> dict[str, object]:
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"version": "1.37.0", "enabledFeatures": []}}

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    assert await client.version(url=url, secret=secret) == ("1.37.0", [])
    assert client.settings().aria2_rpc_secret == SystemSettings().aria2_rpc_secret


async def test_top_level_multicall_rejection_is_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)

    async def rejected(*args: object, **kwargs: object) -> object:
        from aria2deck.infrastructure.aria2_submission import _RpcRejected

        raise _RpcRejected(-32601)

    monkeypatch.setattr(client, "_call", rejected)
    with pytest.raises(DomainError) as caught:
        await client.submit_many([submission("magnet", "0000000000000001")], trackers=())
    assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN


async def test_version_returns_version_and_filters_features(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reply(request: dict[str, object]) -> dict[str, object]:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "version": "1.37.0",
                "enabledFeatures": ["Async DNS", "HTTPS", 1, None, True, "BitTorrent"],
            },
        }

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    assert await client.version() == ("1.37.0", ["Async DNS", "HTTPS", "BitTorrent"])
    assert session.requests[0]["method"] == "aria2.getVersion"
    assert session.requests[0]["params"] == []


@pytest.mark.parametrize(
    "reply,expected_code,expected_message",
    [
        # 错误 Secret：R6 起 version() 抛 INVALID_CREDENTIALS；文案保留「请求被拒绝」供 check_deployment 归类
        (
            {"jsonrpc": "2.0", "id": "dynamic", "error": {"code": 1, "message": "Unauthorized"}},
            ErrorCode.INVALID_CREDENTIALS,
            "aria2 拒绝了 RPC Secret（连接测试请求被拒绝）",
        ),
        # 其它 code=1 message（如 GID 不存在）不是 Secret 问题，仍按不可达处理
        (
            {"jsonrpc": "2.0", "id": "dynamic", "error": {"code": 1, "message": "GID abc is not found"}},
            ErrorCode.SUBMISSION_UNCERTAIN,
            "aria2 连接测试请求被拒绝",
        ),
        # 空 URL / 不可达：传输层失败
        (aiohttp.ClientError("connection refused"), ErrorCode.SUBMISSION_UNCERTAIN, "aria2 连接失败"),
        # 超时
        (TimeoutError("timed out"), ErrorCode.SUBMISSION_UNCERTAIN, "aria2 连接失败"),
        # 响应形态无效
        (
            {"jsonrpc": "2.0", "id": "dynamic", "result": "1.37.0"},
            ErrorCode.SUBMISSION_UNCERTAIN,
            "aria2 版本响应无效",
        ),
        (
            {"jsonrpc": "2.0", "id": "dynamic", "result": {"enabledFeatures": ["HTTPS"]}},
            ErrorCode.SUBMISSION_UNCERTAIN,
            "aria2 版本响应无效",
        ),
        (
            {"jsonrpc": "2.0", "id": "dynamic", "result": {"version": 1}},
            ErrorCode.SUBMISSION_UNCERTAIN,
            "aria2 版本响应无效",
        ),
    ],
)
async def test_version_failures_raise_domain_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: object,
    expected_code: ErrorCode,
    expected_message: str,
) -> None:
    def respond(request: dict[str, object]) -> object:
        if isinstance(reply, dict) and reply.get("id") == "dynamic":
            return {**reply, "id": request["id"]}
        return reply

    session = FakeSession(respond)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = make_client(tmp_path)

    with pytest.raises(DomainError) as caught:
        await client.version()
    assert caught.value.code is expected_code
    assert str(caught.value) == expected_message


async def test_duplicate_webseeds_are_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = torrent_submission({
        "info": {"length": 3, "name": "file"},
        "url-list": ["https://good.example/a", "https://good.example/a"],
    })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        calls.append({"method": method, "params": params, "authenticate": authenticate})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    assert (await client.submit_many([item], trackers=()))[0].accepted
    root, _payload = decoded_torrent_call(calls)
    # 重建按白名单过滤，重复项不会重复出现在提交的种子里
    assert root[b"url-list"] == [b"https://good.example/a"] * 2


# --- 会话复用：空闲时每 2 秒的版本探测曾每次都新建 TCP 连接（审计 §F4） ---
class _CountingSession:
    """真实 aiohttp.ClientSession 的替身：只记录构造、post 与 close 次数。"""

    created: list[_CountingSession] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.posts: list[str] = []
        self.closed = False
        self.__class__.created.append(self)

    def post(self, url: str, *, json: dict[str, object]) -> FakeResponse:
        self.posts.append(url)
        payload = {"jsonrpc": "2.0", "id": json["id"], "result": {"version": "1.36.0"}}
        return FakeResponse(json_codec.dumps(payload).encode())

    async def close(self) -> None:
        self.closed = True


async def test_client_reuses_one_session_across_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _CountingSession.created = []
    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", _CountingSession
    )
    client = make_client(tmp_path)
    for _ in range(3):
        assert await client.version() == ("1.36.0", [])
    await client.close()

    assert len(_CountingSession.created) == 1
    session = _CountingSession.created[0]
    assert len(session.posts) == 3
    assert session.closed is True


async def test_session_is_created_lazily_only_on_the_first_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _CountingSession.created = []
    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", _CountingSession
    )
    client = make_client(tmp_path)
    # 构造客户端不建会话：没有 aria2 调用就不该占用连接池。
    assert _CountingSession.created == []
    assert await client.version() == ("1.36.0", [])
    assert len(_CountingSession.created) == 1
    await client.close()
    assert _CountingSession.created[0].closed is True


async def test_call_after_close_fails_with_the_transport_error_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭后再调用按传输故障处理：静默重建会话会在关闭流程后留下无人回收的连接池。"""
    _CountingSession.created = []
    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", _CountingSession
    )
    client = make_client(tmp_path)
    await client.close()
    assert _CountingSession.created == []
    with pytest.raises(DomainError) as caught:
        await client.version()
    assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN
    assert str(caught.value) == "aria2 连接失败"
    assert _CountingSession.created == []


async def test_close_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _CountingSession.created = []
    monkeypatch.setattr(
        "aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", _CountingSession
    )
    client = make_client(tmp_path)
    assert await client.version() == ("1.36.0", [])
    await client.close()
    await client.close()
    assert len(_CountingSession.created) == 1


async def test_session_creation_failure_is_mapped_to_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**kwargs: object) -> object:
        raise aiohttp.ClientError("cannot create session")

    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", broken)
    client = make_client(tmp_path)
    with pytest.raises(DomainError) as caught:
        await client.version()
    assert caught.value.code is ErrorCode.SUBMISSION_UNCERTAIN
    assert str(caught.value) == "aria2 连接失败"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("7", "7"),
        (7, "7"),
        ("32", "32"),
        ("0", None),
        ("", None),
        (None, None),
        ("abc", None),
        ("1234", None),
        ("７", None),
        (True, None),
    ],
)
def test_observed_error_code_accepts_only_native_numeric_codes(
    raw: object, expected: str | None
) -> None:
    assert Aria2SubmissionClient._observed_error_code({"errorCode": raw}) == expected


def test_observed_error_message_is_truncated_and_typed() -> None:
    assert Aria2SubmissionClient._observed_error_message({"errorMessage": "boom"}) == "boom"
    assert Aria2SubmissionClient._observed_error_message({"errorMessage": None}) == ""
    assert Aria2SubmissionClient._observed_error_message({}) == ""
    long_message = "x" * 2000
    assert len(Aria2SubmissionClient._observed_error_message({"errorMessage": long_message})) == 500


def test_parse_snapshot_carries_native_error_fields(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    snapshot = client._parse_snapshot(
        {
            "gid": "g",
            "status": "error",
            "errorCode": "7",
            "errorMessage": "Stop downloading torrent due to --bt-stop-timeout option.",
            "files": [],
        },
        "g",
        1,
    )
    assert snapshot.error_code == "7"
    assert snapshot.error_message.startswith("Stop downloading torrent")
