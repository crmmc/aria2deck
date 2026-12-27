from __future__ import annotations

import asyncio
import base64
import json as json_codec
import logging
import socket
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest

from aria2deck.application.downloads.models import SourceRecord, Submission
from aria2deck.domain.downloads import normalize_download_options, normalize_resource
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.domain.torrents import _Parser, parse_torrent
from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient, _RpcRejected
from tests.download_fakes import bencode, make_torrent

RPC_VALUE = "rpc-" + "value"


def make_client(tmp_path: Path) -> Aria2SubmissionClient:
    return Aria2SubmissionClient(
        settings=SystemSettings,
        download_directory=tmp_path,
    )


def submission(kind: str, gid: str) -> Submission:
    payloads = {
        # 预检后的最终地址与标记：aria2 直连拿到的就是这份列表。
        "http": {
            "uris": ["https://origin.example/private", "https://mirror.example/private"],
            "preflighted": True,
        },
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


def fail_on_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """提交链不得解析端点：getaddrinfo、gather 与 wait_for 被调用即失败。"""

    def fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("提交链不应解析端点或调度端点任务")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(asyncio, "gather", fail)
    monkeypatch.setattr(asyncio, "wait_for", fail)


async def test_torrent_submission_passes_embedded_peers_through_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公网、私网、回环、localhost、NAT64 与 ftp tracker、webseed、DHT node 全部按原始字节提交。"""
    fail_on_dns(monkeypatch)
    item = torrent_submission({
        "info": {"length": 3, "name": "file", "url-list": ["http://10.0.0.5/info-seed"]},
        "announce": "https://tracker.example/announce",
        "announce-list": [
            ["udp://tracker.example:6969/announce", "http://127.0.0.1:8080/announce"],
            ["ftp://tracker.example:21/announce", "http://[64:ff9b::192.0.2.1]:8080/announce"],
        ],
        "url-list": ["http://localhost/file.iso"],
        "httpseeds": ["http://10.0.0.1/seed.iso"],
        "nodes": [["dht.example", 6881], ["127.0.0.1", 6881], ["localhost", 6881]],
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
    uploaded = item.source.payload["torrent"]
    replies = await client.submit_many([item], trackers=())

    assert [reply.accepted for reply in replies] == [True]
    root, submitted = decoded_torrent_call(calls)
    assert submitted == uploaded
    assert root[b"announce"] == b"https://tracker.example/announce"
    assert root[b"announce-list"] == [
        [b"udp://tracker.example:6969/announce", b"http://127.0.0.1:8080/announce"],
        [b"ftp://tracker.example:21/announce", b"http://[64:ff9b::192.0.2.1]:8080/announce"],
    ]
    assert root[b"url-list"] == [b"http://localhost/file.iso"]
    assert root[b"httpseeds"] == [b"http://10.0.0.1/seed.iso"]
    assert root[b"nodes"] == [[b"dht.example", 6881], [b"127.0.0.1", 6881], [b"localhost", 6881]]
    original = parse_torrent(uploaded, [1])
    reparsed = parse_torrent(submitted, [1])
    assert reparsed.info_hash == original.info_hash
    assert reparsed.resource_key == original.resource_key
    assert reparsed.files == original.files
    assert reparsed.selected_file_indexes == original.selected_file_indexes
    assert reparsed.selected_size == original.selected_size


async def test_global_trackers_are_passed_to_bt_only_and_never_attached_to_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理员 Tracker 原样进入 bt-tracker（去重归 TrackerService.merge_trackers）；HTTP 任务不带。"""
    fail_on_dns(monkeypatch)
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
        "udp://tracker.example:6969/announce",
        "http://127.0.0.1:8080/announce",
        "https://tracker.example/announce",
    )

    replies = await client.submit_many(submissions, trackers=trackers)

    assert [reply.accepted for reply in replies] == [True, True, True]
    nested = calls[0]["params"][0]
    assert "bt-tracker" not in nested[0]["params"][1]
    expected = ",".join(trackers)
    assert nested[1]["params"][1]["bt-tracker"] == expected
    assert nested[2]["params"][2]["bt-tracker"] == expected


@pytest.mark.parametrize("kind", ["magnet", "torrent"])
async def test_submission_never_resolves_dns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """表驱动：magnet/torrent 提交期间没有任何端点解析或端点 asyncio 任务。"""
    fail_on_dns(monkeypatch)
    item = submission(kind, "0000000000000001")
    if kind == "torrent":
        item = torrent_submission({
            "info": {"length": 3, "name": "file"},
            "announce": "udp://tracker.example:6969/announce",
            "nodes": [["dht.example", 6881]],
            "url-list": ["https://seed.example/file.iso"],
        })
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    trackers = (
        "udp://tracker.example:6969/announce",
        "https://dht-tracker.example/announce",
    )
    replies = await client.submit_many([item], trackers=trackers)

    assert [reply.accepted for reply in replies] == [True]
    nested = calls[0]["params"][0]
    assert nested[0]["params"][-1]["bt-tracker"] == ",".join(trackers)


@pytest.mark.parametrize(
    ("peers", "announce"),
    [
        ({"announce": 1, "announce-list": "not-a-list", "nodes": "not-a-list"}, 1),
        (
            {
                "announce": "http://localhost/announce",
                "announce-list": [["ftp://tracker.example:21/announce"]],
                "nodes": [["127.0.0.1", 6881]],
            },
            b"http://localhost/announce",
        ),
    ],
)
async def test_malformed_peer_fields_are_passed_through_for_aria2_to_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peers: dict[str, object], announce: object
) -> None:
    """端点字段的形态不再由应用判定：原样交给 aria2，解析失败由 multicall 子项拒绝。"""
    fail_on_dns(monkeypatch)
    item = torrent_submission({"info": {"length": 3, "name": "file"}, **peers})
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [[item.gid]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([item], trackers=())

    assert [reply.accepted for reply in replies] == [True]
    root, submitted = decoded_torrent_call(calls)
    assert submitted == item.source.payload["torrent"]
    assert root[b"announce"] == announce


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
    # HTTP 直连：预检后的最终地址原样交给 aria2，用户请求头随行，无内部网关与 capability。
    assert nested[0]["params"][0] == [
        "https://origin.example/private",
        "https://mirror.example/private",
    ]
    assert http["header"] == ["authorization: secret"]
    assert nested[0]["methodName"] == "aria2.addUri"
    assert "X-Mjiz-Fetch-Capability" not in repr(calls)
    assert "internal/fetch" not in repr(calls)
    magnet = nested[1]["params"][1]
    assert magnet["bt-metadata-only"] == "true"
    assert magnet["bt-save-metadata"] == "true"
    assert magnet["bt-tracker"] == "udp://tracker.example:80"
    assert "pause" not in magnet
    assert "follow-torrent" not in magnet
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
    [
        # 只有在途状态才算已确认：forceRemove 过的 gid，tellStatus 仍返回 status=removed 的字典。
        ({"gid": "abc", "status": "active"}, True),
        ({"gid": "abc", "status": "paused"}, True),
        ({"gid": "abc", "status": "waiting"}, True),
        ({"gid": "abc", "status": "removed"}, False),
        ({"gid": "abc", "status": "complete"}, False),
        ({"gid": "abc", "status": "error"}, False),
        ({"gid": "abc"}, False),
        ({"gid": "other", "status": "active"}, False),
        ([], False),
    ],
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
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"gid": "abc", "status": "active"}}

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


async def test_change_option_success_uses_aria2_method(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    calls: list[tuple[object, ...]] = []

    async def fake_call(*args: object) -> object:
        calls.append(args)
        return "OK"

    monkeypatch.setattr(client, "_call", fake_call)
    await client.change_option(gid="gid", options={"select-file": "1,3"})
    assert calls[0][1] == "aria2.changeOption"
    assert calls[0][2] == ["gid", {"select-file": "1,3"}]


async def test_change_option_rejects_non_ok_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)

    async def fake_call(*args: object) -> object:
        return "NO"

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.change_option(gid="gid", options={"select-file": "1"})
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


async def test_change_option_maps_rpc_rejection_to_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)

    async def fake_call(*args: object) -> object:
        raise _RpcRejected(1, "rejected")

    monkeypatch.setattr(client, "_call", fake_call)
    with pytest.raises(DomainError) as caught:
        await client.change_option(gid="gid", options={"select-file": "1"})
    assert caught.value.code is ErrorCode.RPC_UNAVAILABLE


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
        ("http", {"uris": ["https://origin.example/a"]}),  # 未经预检的旧载荷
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
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"gid": "abc", "status": "active"}}

    session = FakeSession(reply)
    monkeypatch.setattr("aria2deck.infrastructure.aria2_submission.aiohttp.ClientSession", lambda **kwargs: session)
    client = Aria2SubmissionClient(
        settings=lambda: SystemSettings(aria2_rpc_secret=RPC_VALUE),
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


def test_parse_snapshot_file_index_survives_path_filtering(tmp_path: Path):
    client = make_client(tmp_path)
    prefix = f"{tmp_path}/7/"

    def payload(paths: list[str]) -> dict[str, object]:
        return {
            "gid": "g",
            "status": "paused",
            "files": [
                {
                    "index": str(index),
                    "path": path,
                    "length": "1",
                    "completedLength": "0",
                    "selected": "true",
                }
                for index, path in enumerate(paths, start=1)
            ],
        }

    complete = client._parse_snapshot(
        payload([f"{prefix}a", f"{prefix}b", f"{prefix}c"]), "g", 7
    )
    filtered = client._parse_snapshot(
        payload([f"{prefix}a", "/outside/b", f"{prefix}c"]), "g", 7
    )

    assert [item.index for item in complete.files] == [1, 2, 3]
    assert [item.index for item in filtered.files] == [1, 3]


def test_parse_snapshot_maps_metadata_placeholder_to_saved_torrent(tmp_path: Path):
    """bt-metadata-only 的元数据 gid：aria2 报 "[METADATA]<infoHash>"（length 是 bencoded info 字节数），

    另存的 {dir}/<infoHash>.torrent 才是入库要收的文件；映射后取实际大小，文件缺失时保留 aria2 的值。
    """
    client = make_client(tmp_path)
    info_hash = "05368875e9a5e5d910a204e4ed9b4d7e067fff05"
    saved = tmp_path / "7" / f"{info_hash}.torrent"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"x" * 195)

    def payload(status: str) -> dict[str, object]:
        return {
            "gid": "g",
            "status": status,
            "infoHash": info_hash,
            "totalLength": "134",
            "completedLength": "134",
            "files": [
                {
                    "path": f"[METADATA]{info_hash}",
                    "length": "134",
                    "completedLength": "134",
                    "index": "1",
                    "selected": "true",
                }
            ],
        }

    complete = client._parse_snapshot(payload("complete"), "g", 7)
    assert [item.relpath for item in complete.files] == [f"{info_hash}.torrent"]
    assert complete.files[0].total_bytes == 195
    assert complete.files[0].completed_bytes == 134

    saved.unlink()
    missing = client._parse_snapshot(payload("complete"), "g", 7)
    assert missing.files[0].relpath == f"{info_hash}.torrent"
    assert missing.files[0].total_bytes == 134

    # 未完成或 infoHash 不合法时仍按原规则剔除：active 的元数据占位不是落盘文件。
    assert client._parse_snapshot(payload("active"), "g", 7).files == ()
    bad = payload("complete")
    bad["infoHash"] = "not-a-hash"
    assert client._parse_snapshot(bad, "g", 7).files == ()


# --- A3：HTTP 直连提交 ---


def http_direct_spec(tmp_path: Path, **options: object) -> dict[str, object]:
    item = submission("http", "0000000000000001")
    item = replace(item, source=replace(item.source, options=options))
    return make_client(tmp_path)._call_spec(item, ())


def test_follow_off_http_submission_disables_metalink_and_torrent(tmp_path: Path):
    _, options = http_direct_spec(tmp_path)["params"]

    assert options["follow-metalink"] == "false"
    assert options["follow-torrent"] == "false"


def test_follow_off_does_not_add_http_only_options_to_torrent(tmp_path: Path):
    spec = make_client(tmp_path)._call_spec(submission("torrent", "0000000000000001"), ())
    options = spec["params"][-1]

    assert "follow-metalink" not in options
    assert "follow-torrent" not in options


def test_magnet_submission_downloads_metadata_only(tmp_path: Path):
    """磁力只下元数据并由 aria2 落盘：addUri 带 bt-metadata-only 与 bt-save-metadata，

    follow-torrent 只管 HTTP 下到的 .torrent，pause-metadata 暂停的是衍生下载，两者对磁力元数据都无效。
    """
    spec = make_client(tmp_path)._call_spec(submission("magnet", "0000000000000001"), ())
    options = spec["params"][-1]

    assert options["bt-metadata-only"] == "true"
    assert options["bt-save-metadata"] == "true"
    assert "follow-torrent" not in options
    assert "pause-metadata" not in options
    assert "pause" not in options
    assert "follow-metalink" not in options


def test_follow_off_user_options_cannot_reenable_automatic_follow():
    with pytest.raises(DomainError) as caught:
        normalize_download_options(
            normalize_resource("https://example.com/file.torrent"),
            {"follow-torrent": "true"},
        )

    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_http_direct_passes_final_uris_user_headers_and_credentials(tmp_path: Path) -> None:
    """aria2 收到预检后的最终 URI、用户请求头与认证，没有内部网关与 capability。"""
    spec = http_direct_spec(
        tmp_path,
        headers={"x-auth": "token", "referer": "https://example.com/page"},
        mirrors=[],
        **{"http-user": "alice", "http-passwd": "s3cret", "max-connection-per-server": 8},
    )
    assert spec["methodName"] == "aria2.addUri"
    uris, options = spec["params"]
    assert uris == ["https://origin.example/private", "https://mirror.example/private"]
    assert options["header"] == ["x-auth: token", "referer: https://example.com/page"]
    assert (options["http-user"], options["http-passwd"]) == ("alice", "s3cret")
    assert options["max-connection-per-server"] == "8"
    assert options["out"] == "file.iso"
    assert (options["pause"], options["pause-metadata"]) == ("true", "true")
    assert not any("capability" in str(value).lower() for value in options.values())
    assert "internal/fetch" not in repr(spec)


def test_http_direct_without_user_headers_sends_no_header_option(tmp_path: Path) -> None:
    _, options = http_direct_spec(tmp_path, headers={}, mirrors=[])["params"]
    assert "header" not in options
    assert "http-user" not in options
    assert "http-passwd" not in options


def test_http_direct_rejects_payload_without_preflight_mark(tmp_path: Path) -> None:
    """旧载荷（无 preflighted）绕过预检直连会把违规来源交给 aria2，提交侧 fail closed。"""
    item = submission("http", "0000000000000001")
    legacy = replace(
        item,
        source=replace(
            item.source,
            payload={"uris": ["http://127.0.0.1/private"]},
        ),
    )
    with pytest.raises(DomainError) as caught:
        make_client(tmp_path)._call_spec(legacy, ())
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert str(caught.value) == "HTTP 下载来源未经预检"


def test_http_direct_ignores_non_string_credentials(tmp_path: Path) -> None:
    """畸形认证值（非字符串）不交给 aria2，避免把 repr 发往原站。"""
    _, options = http_direct_spec(
        tmp_path, headers={}, mirrors=[], **{"http-user": 123, "http-passwd": None}
    )["params"]
    assert "http-user" not in options
    assert "http-passwd" not in options


async def test_http_direct_submission_reaches_aria2_in_multicall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(tmp_path)
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        return [["0000000000000001"]]

    monkeypatch.setattr(client, "_call", fake_call)
    replies = await client.submit_many([submission("http", "0000000000000001")], trackers=())
    assert [reply.accepted for reply in replies] == [True]
    nested = calls[0]["params"][0]
    assert nested[0]["methodName"] == "aria2.addUri"
    assert nested[0]["params"][0][0] == "https://origin.example/private"
