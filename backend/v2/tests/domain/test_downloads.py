from __future__ import annotations

import base64
import hashlib

import pytest

from aria2deck.domain.downloads import (
    GENERIC_TASK_FAILURE_MESSAGE,
    SELECTION_PAUSED,
    SYSTEM_PAUSE_CODES,
    AttemptStatus,
    DownloadPreferences,
    FollowAction,
    RegistrationOutcome,
    SubscriptionStatus,
    TaskCursor,
    bt_lookup_keys,
    bt_v1_metadata_key,
    bt_v1_resource_key,
    decide_follow,
    decide_registration,
    derive_planned_gid,
    http_resource_key,
    legacy_http_resource_key,
    normalize_download_options,
    normalize_resource,
    parse_task_cursor,
    pending_selection_resource_key,
    plan_cancellation,
    reconciled_total_length,
    require_gid_match,
    require_orphan_cleanup_safe,
    require_retryable,
    task_failure_message,
    transition_attempt,
    transition_subscription,
)
from aria2deck.domain.errors import DomainError, ErrorCode


@pytest.mark.parametrize(
    "current,target",
    [
        (AttemptStatus.QUEUED, AttemptStatus.ACTIVE),
        (AttemptStatus.ACTIVE, AttemptStatus.PAUSED),
        (AttemptStatus.PAUSED, AttemptStatus.WAITING),
        (AttemptStatus.WAITING, AttemptStatus.QUEUED),
        (AttemptStatus.QUEUED, AttemptStatus.COMPLETED),
        (AttemptStatus.ACTIVE, AttemptStatus.COMPLETED),
        (AttemptStatus.WAITING, AttemptStatus.COMPLETED),
        (AttemptStatus.PAUSED, AttemptStatus.COMPLETED),
        (AttemptStatus.ACTIVE, AttemptStatus.FAILED),
        (AttemptStatus.QUEUED, AttemptStatus.CANCELLED),
    ],
)
def test_attempt_state_machine_allows_lifecycleTransitions(
    current: AttemptStatus, target: AttemptStatus
) -> None:
    assert transition_attempt(current, target) is target


@pytest.mark.parametrize("status", list(AttemptStatus))
def test_duplicate_attempt_event_is_idempotent(status: AttemptStatus) -> None:
    assert transition_attempt(status, status) is status


@pytest.mark.parametrize(
    "current,target",
    [
        (AttemptStatus.COMPLETED, AttemptStatus.ACTIVE),
        (AttemptStatus.FAILED, AttemptStatus.QUEUED),
        (AttemptStatus.CANCELLED, AttemptStatus.ACTIVE),
    ],
)
def test_attempt_state_machine_rejects_invalid_or_terminal_transition(
    current: AttemptStatus, target: AttemptStatus
) -> None:
    with pytest.raises(DomainError) as caught:
        transition_attempt(current, target)
    assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "current,target",
    [
        (SubscriptionStatus.QUEUED, SubscriptionStatus.ACTIVE),
        (SubscriptionStatus.ACTIVE, SubscriptionStatus.COMPLETED),
        (SubscriptionStatus.WAITING, SubscriptionStatus.COMPLETED),
        (SubscriptionStatus.PAUSED, SubscriptionStatus.COMPLETED),
        (SubscriptionStatus.FAILED, SubscriptionStatus.EXPIRED),
        (SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED),
        (SubscriptionStatus.COMPLETED, SubscriptionStatus.EXPIRED),
        (SubscriptionStatus.PAUSED, SubscriptionStatus.CANCELLED),
    ],
)
def test_subscription_state_machine_has_independent_history_state(
    current: SubscriptionStatus, target: SubscriptionStatus
) -> None:
    assert transition_subscription(current, target) is target


@pytest.mark.parametrize("status", list(SubscriptionStatus))
def test_duplicate_subscription_event_is_idempotent(status: SubscriptionStatus) -> None:
    assert transition_subscription(status, status) is status


@pytest.mark.parametrize(
    "current,target",
    [
        (SubscriptionStatus.EXPIRED, SubscriptionStatus.ACTIVE),
        (SubscriptionStatus.COMPLETED, SubscriptionStatus.FAILED),
        (SubscriptionStatus.ACTIVE, SubscriptionStatus.EXPIRED),
    ],
)
def test_subscription_state_machine_rejects_invalid_transition(
    current: SubscriptionStatus, target: SubscriptionStatus
) -> None:
    with pytest.raises(DomainError):
        transition_subscription(current, target)


@pytest.mark.parametrize(
    "terminal",
    [AttemptStatus.COMPLETED, AttemptStatus.FAILED, AttemptStatus.CANCELLED],
)
@pytest.mark.parametrize(
    "target",
    [AttemptStatus.QUEUED, AttemptStatus.ACTIVE, AttemptStatus.WAITING, AttemptStatus.PAUSED],
)
def test_terminal_attempt_cannot_be_reactivated(
    terminal: AttemptStatus, target: AttemptStatus
) -> None:
    with pytest.raises(DomainError) as caught:
        transition_attempt(terminal, target)
    assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "terminal",
    [
        SubscriptionStatus.COMPLETED,
        SubscriptionStatus.FAILED,
        SubscriptionStatus.CANCELLED,
        SubscriptionStatus.EXPIRED,
    ],
)
@pytest.mark.parametrize(
    "target",
    [
        SubscriptionStatus.QUEUED,
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.WAITING,
        SubscriptionStatus.PAUSED,
    ],
)
def test_terminal_subscription_cannot_be_reactivated(
    terminal: SubscriptionStatus, target: SubscriptionStatus
) -> None:
    with pytest.raises(DomainError) as caught:
        transition_subscription(terminal, target)
    assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "status,allowed",
    [
        (SubscriptionStatus.FAILED, True),
        (SubscriptionStatus.CANCELLED, True),
        (SubscriptionStatus.COMPLETED, False),
        (SubscriptionStatus.EXPIRED, False),
        (SubscriptionStatus.ACTIVE, False),
    ],
)
def test_retry_only_creates_a_new_attempt_for_failed_or_cancelled_history(
    status: SubscriptionStatus, allowed: bool
) -> None:
    if allowed:
        require_retryable(status)
    else:
        with pytest.raises(DomainError) as caught:
            require_retryable(status)
        assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "attempt,subscription,content,owns,expected,submit",
    [
        (None, None, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.ACTIVE, None, False, False, RegistrationOutcome.JOINED_LIVE, False),
        (None, None, True, False, RegistrationOutcome.ATTACHED_COMPLETED, False),
        (AttemptStatus.ACTIVE, SubscriptionStatus.QUEUED, False, False, RegistrationOutcome.DUPLICATE, False),
        (AttemptStatus.COMPLETED, SubscriptionStatus.COMPLETED, False, True, RegistrationOutcome.DUPLICATE, False),
        # 删文件只解绑 user_files：completed 订阅仍在，但不再算拥有内容，必须放行。
        (AttemptStatus.COMPLETED, SubscriptionStatus.COMPLETED, True, False, RegistrationOutcome.ATTACHED_COMPLETED, False),
        (AttemptStatus.COMPLETED, SubscriptionStatus.COMPLETED, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.ACTIVE, SubscriptionStatus.COMPLETED, False, False, RegistrationOutcome.JOINED_LIVE, False),
        (AttemptStatus.FAILED, SubscriptionStatus.FAILED, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.ACTIVE, SubscriptionStatus.CANCELLED, False, False, RegistrationOutcome.JOINED_LIVE, False),
        (AttemptStatus.COMPLETED, None, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.FAILED, None, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.CANCELLED, None, False, False, RegistrationOutcome.CREATED, True),
        (AttemptStatus.COMPLETED, None, True, False, RegistrationOutcome.ATTACHED_COMPLETED, False),
    ],
)
def test_registration_owns_dedup_and_idempotency_decision(
    attempt: AttemptStatus | None,
    subscription: SubscriptionStatus | None,
    content: bool,
    owns: bool,
    expected: RegistrationOutcome,
    submit: bool,
) -> None:
    decision = decide_registration(
        attempt_status=attempt,
        subscription_status=subscription,
        content_available=content,
        owns_content=owns,
    )
    assert decision.outcome is expected
    assert decision.should_submit is submit


def test_cancellation_releases_only_the_current_user_and_stops_last_attempt() -> None:
    shared = plan_cancellation(
        SubscriptionStatus.ACTIVE,
        remaining_subscriptions=1,
        reserved_bytes=50,
    )
    last = plan_cancellation(
        SubscriptionStatus.PAUSED,
        remaining_subscriptions=0,
        reserved_bytes=25,
    )

    assert shared.release_reserved == 50
    assert shared.stop_attempt is False
    assert shared.attempt_status is None
    assert last.release_reserved == 25
    assert last.stop_attempt is True
    assert last.attempt_status is AttemptStatus.CANCELLED


@pytest.mark.parametrize("remaining", [-1])
def test_cancellation_rejects_impossible_subscriber_count(remaining: int) -> None:
    with pytest.raises(DomainError) as caught:
        plan_cancellation(
            SubscriptionStatus.ACTIVE,
            remaining_subscriptions=remaining,
            reserved_bytes=0,
        )
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_cancellation_rejects_terminal_subscription() -> None:
    with pytest.raises(DomainError) as caught:
        plan_cancellation(
            SubscriptionStatus.COMPLETED,
            remaining_subscriptions=0,
            reserved_bytes=0,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE


def test_cancellation_rejects_negative_reservation_before_any_release() -> None:
    with pytest.raises(DomainError):
        plan_cancellation(
            SubscriptionStatus.ACTIVE,
            remaining_subscriptions=0,
            reserved_bytes=-1,
        )


@pytest.mark.parametrize(
    "uri,kind,canonical,prefix",
    [
        (" https://example.com/a.iso?token=hidden#part ", "http", "https://example.com/a.iso?token=hidden", "http:"),
        ("magnet:?xt=urn:btih:" + "A" * 40, "magnet", "magnet:?xt=urn:btih:" + "a" * 40, "bt:v1:"),
    ],
)
def test_resource_normalization_is_deterministic_and_display_is_sanitized(
    uri: str, kind: str, canonical: str, prefix: str
) -> None:
    resource = normalize_resource(uri)
    assert resource.kind == kind
    assert resource.canonical_uri == canonical
    assert resource.resource_key.startswith(prefix)
    assert "token=hidden" not in resource.display_uri
    if kind == "http":
        assert resource.display_uri == "https://example.com/a.iso"
        assert resource.info_hash is None
    else:
        assert resource.info_hash == "a" * 40


def test_base32_magnet_is_normalized_to_the_same_info_hash() -> None:
    raw = bytes(range(20))
    hex_magnet = normalize_resource("magnet:?xt=urn:btih:" + raw.hex())
    base32_magnet = normalize_resource(
        "magnet:?xt=urn:btih:" + base64.b32encode(raw).decode("ascii")
    )
    assert base32_magnet.resource_key == hex_magnet.resource_key


def test_magnet_uses_metadata_key_and_torrent_uses_all_key() -> None:
    """hex / Base32 / 带 dn 与 tr 的磁力归一到同一个 metadata 键；BT 内容任务仍是 all 键，两者是两个资源。"""
    info_hash = "ab" * 20
    base32 = base64.b32encode(bytes.fromhex(info_hash)).decode("ascii")
    keys = {
        normalize_resource(f"magnet:?xt=urn:btih:{info_hash.upper()}"),
        normalize_resource(f"magnet:?xt=urn:btih:{base32}"),
        normalize_resource(
            f"magnet:?xt=urn:btih:{info_hash}&dn=Movie.mkv&tr=udp://tracker.example:6969/announce"
        ),
    }
    assert {resource.resource_key for resource in keys} == {f"bt:v1:{info_hash}:metadata"}
    assert {resource.kind for resource in keys} == {"magnet"}
    assert bt_v1_metadata_key(info_hash) == f"bt:v1:{info_hash}:metadata"
    assert bt_v1_metadata_key(info_hash.upper()) == f"bt:v1:{info_hash}:metadata"
    assert bt_v1_resource_key(info_hash, None) == f"bt:v1:{info_hash}:all"
    assert bt_v1_resource_key(info_hash.upper(), None) == f"bt:v1:{info_hash}:all"
    with pytest.raises(DomainError):
        bt_v1_metadata_key("not-a-hash")


@pytest.mark.parametrize(
    ("uri", "accepted"),
    [
        ("magnet:?xt=urn:btmh:1220" + "ab" * 32, False),
        ("magnet:?xt=urn:btih:" + "ab" * 20 + "&xt=urn:btih:" + "cd" * 20, False),
        (
            "magnet:?xt=urn:btih:" + "ab" * 20
            + "&xt=urn:btih:" + base64.b32encode(bytes.fromhex("ab" * 20)).decode("ascii"),
            True,
        ),
        (
            "magnet:?xt=urn:btih:" + "ab" * 20 + "&xt=urn:btmh:1220" + "cd" * 32,
            True,
        ),
        ("magnet:?xt=urn:btih:" + "0" * 32, False),
        ("magnet:?xt=urn:btih:" + "g" * 40, False),
    ],
    ids=["pure-v2", "two-distinct-btih", "same-btih-twice", "hybrid", "bad-base32", "bad-hex"],
)
def test_magnet_edge_inputs_have_explicit_outcomes(uri: str, accepted: bool) -> None:
    if not accepted:
        with pytest.raises(DomainError) as caught:
            normalize_resource(uri)
        assert caught.value.code is ErrorCode.INVALID_INPUT
        return
    assert normalize_resource(uri).resource_key == f"bt:v1:{'ab' * 20}:metadata"


def test_magnet_with_multiple_distinct_btih_is_rejected() -> None:
    with pytest.raises(DomainError) as caught:
        normalize_resource("magnet:?xt=urn:btih:" + "ab" * 20 + "&xt=urn:btih:" + "cd" * 20)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert "多个" in str(caught.value)


def test_bt_lookup_keys_put_new_key_before_legacy_key() -> None:
    """升级前 magnet:<sha256> / torrent:<hash>:... 旧键继续参与去重查询。"""
    info_hash = "ab" * 20
    legacy_magnet = "magnet:" + hashlib.sha256(
        f"magnet\0magnet:?xt=urn:btih:{info_hash}".encode()
    ).hexdigest()
    assert bt_lookup_keys("magnet", info_hash, None) == (
        f"bt:v1:{info_hash}:metadata",
        legacy_magnet,
    )
    assert bt_lookup_keys("torrent", info_hash, None) == (
        f"bt:v1:{info_hash}:all",
        f"torrent:{info_hash}:all",
    )
    assert bt_lookup_keys("torrent", info_hash.upper(), [2, 1]) == (
        f"bt:v1:{info_hash}:selected:1,2",
        f"torrent:{info_hash}:selected:1,2",
    )
    with pytest.raises(DomainError):
        bt_lookup_keys("http", info_hash, None)
    with pytest.raises(DomainError):
        bt_lookup_keys("torrent", info_hash, [1, 1])


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "ftp://example.com/file",
        "file:///tmp/file",
        "https:///missing-host",
        "magnet:?xt=urn:btih:not-a-hash",
        "magnet:?dn=no-info-hash",
        "http://example.com/\nheaders",
    ],
)
def test_resource_normalization_rejects_unsupported_or_ambiguous_input(uri: str) -> None:
    with pytest.raises(DomainError) as caught:
        normalize_resource(uri)
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_torrent_selection_changes_identity_and_rejects_bad_selection() -> None:
    info_hash = "ab" * 20
    all_files = bt_v1_resource_key(info_hash, None)
    selected = bt_v1_resource_key(info_hash, [3, 1, 2])
    assert selected == bt_v1_resource_key(info_hash.upper(), [1, 2, 3])
    assert selected == f"bt:v1:{info_hash}:selected:1,2,3"
    assert selected != all_files
    for indexes in ([], [1, 1], [-1]):
        with pytest.raises(DomainError):
            bt_v1_resource_key(info_hash, indexes)
    with pytest.raises(DomainError):
        bt_v1_resource_key("bad", None)


def test_planned_gid_is_stable_but_attempt_and_pepper_scoped() -> None:
    first = derive_planned_gid(1, pepper="test-pepper")
    assert first == derive_planned_gid(1, pepper="test-pepper")
    assert len(first) == 16
    assert first != derive_planned_gid(2, pepper="test-pepper")
    assert first != derive_planned_gid(1, pepper="other-test-pepper")
    with pytest.raises(DomainError):
        derive_planned_gid(0, pepper="test-pepper")
    with pytest.raises(DomainError):
        derive_planned_gid(1, pepper="")


def test_gid_fencing_rejects_an_old_attempt_event() -> None:
    require_gid_match(1, expected="abc", observed="abc")
    with pytest.raises(DomainError) as caught:
        require_gid_match(1, expected="abc", observed="old")
    assert caught.value.code is ErrorCode.STALE_EVENT


def test_unknown_recovery_candidates_block_destructive_cleanup() -> None:
    require_orphan_cleanup_safe(candidates_complete=True)
    with pytest.raises(DomainError) as caught:
        require_orphan_cleanup_safe(candidates_complete=False)
    assert caught.value.code is ErrorCode.RECOVERY_UNSAFE


@pytest.mark.parametrize(
    "current,observed,expected",
    [(None, None, None), (None, 10, 10), (10, 8, 10), (10, 12, 12), (10, None, 10)],
)
def test_known_size_never_shrinks(
    current: int | None, observed: int | None, expected: int | None
) -> None:
    assert reconciled_total_length(current, observed) == expected


@pytest.mark.parametrize("current,observed", [(-1, None), (None, -1)])
def test_size_reconciliation_rejects_negative_values(
    current: int | None, observed: int | None
) -> None:
    with pytest.raises(DomainError):
        reconciled_total_length(current, observed)


def test_http_port_is_validated_and_kept_in_safe_display() -> None:
    resource = normalize_resource("https://example.com:8443/a")
    assert resource.display_uri == "https://example.com:8443/a"
    with pytest.raises(DomainError):
        normalize_resource("https://example.com:not-a-port/a")


def test_torrent_selection_must_be_an_index_sequence() -> None:
    with pytest.raises(DomainError):
        bt_v1_resource_key("ab" * 20, "1,2")


def test_base32_alphabet_is_validated_by_the_decoder() -> None:
    with pytest.raises(DomainError) as caught:
        normalize_resource("magnet:?xt=urn:btih:" + "0" * 32)
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_malformed_network_location_is_a_stable_error() -> None:
    with pytest.raises(DomainError) as caught:
        normalize_resource("http://[broken")
    assert caught.value.code is ErrorCode.INVALID_INPUT


def test_ipv6_display_keeps_address_brackets() -> None:
    assert normalize_resource("http://[::1]:8080/a").display_uri == "http://[::1]:8080/a"
    assert normalize_resource("http://[::1]/a").display_uri == "http://[::1]/a"


# --- 回归（D1/D7）：用户级命名分配纯函数（修复前缺失，import 失败即为目标失败） ---


def test_allocate_download_display_name_suffix_matrix() -> None:
    from aria2deck.domain.downloads import allocate_download_display_name

    cases = [
        # (请求名, 已占用集合, 允许改名, 期望结果)
        ("ubuntu.iso", {"ubuntu.iso"}, True, "ubuntu (2).iso"),
        ("ubuntu.iso", {"ubuntu.iso", "ubuntu (2).iso"}, True, "ubuntu (3).iso"),
        ("pack.tar.zst", {"pack.tar.zst"}, True, "pack (2).tar.zst"),
        ("download", {"download"}, True, "download (2)"),
        ("ubuntu (2).iso", {"ubuntu (2).iso"}, True, "ubuntu (3).iso"),
        (".env", {".env"}, True, ".env (2)"),
        ("data.2024.csv", {"data.2024.csv"}, True, "data (2).2024.csv"),
        ("free.bin", set(), True, "free.bin"),
        ("free.bin", {"other.bin"}, True, "free.bin"),
    ]
    for requested, occupied, allow_rename, expected in cases:
        assert (
            allocate_download_display_name(requested, occupied, allow_rename) == expected
        ), f"requested={requested!r} occupied={occupied!r}"


def test_allocate_download_display_name_strict_conflict_and_exhaustion() -> None:
    from aria2deck.domain.downloads import allocate_download_display_name

    with pytest.raises(DomainError) as caught:
        allocate_download_display_name("busy.bin", {"busy.bin"}, False)
    assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE
    assert "同名" in str(caught.value)

    occupied = {"f.bin"} | {f"f ({index}).bin" for index in range(2, 10_002)}
    with pytest.raises(DomainError) as caught:
        allocate_download_display_name("f.bin", occupied, True, max_attempts=10_000)
    assert caught.value.code is ErrorCode.DUPLICATE_RESOURCE


def test_allocate_download_display_name_keeps_200_character_limit() -> None:
    from aria2deck.domain.downloads import allocate_download_display_name

    long_name = "长" * 100 + "a" * 96 + ".iso"
    assert len(long_name) == 200
    allocated = allocate_download_display_name(long_name, {long_name}, True)
    assert allocated != long_name
    assert len(allocated) <= 200
    assert allocated.endswith(".iso")


@pytest.mark.parametrize(
    "torrent_valid,file_count,preferences,expected",
    [
        (False, 0, DownloadPreferences(), FollowAction.NOT_TORRENT),
        (
            True,
            1,
            DownloadPreferences(auto_follow_bt=False),
            FollowAction.DELIVER_ONLY,
        ),
        (True, 1, DownloadPreferences(), FollowAction.CREATE_ALL),
        (True, 2, DownloadPreferences(), FollowAction.CREATE_ALL),
        (
            True,
            2,
            DownloadPreferences(select_files_before_follow=True),
            FollowAction.CREATE_PENDING,
        ),
        (
            True,
            1,
            DownloadPreferences(select_files_before_follow=True),
            FollowAction.CREATE_ALL,
        ),
    ],
)
def test_follow_decision_covers_validity_preferences_and_file_count(
    torrent_valid: bool,
    file_count: int,
    preferences: DownloadPreferences,
    expected: FollowAction,
) -> None:
    assert (
        decide_follow(
            torrent_valid=torrent_valid,
            file_count=file_count,
            preferences=preferences,
        )
        is expected
    )


def test_follow_pending_selection_resource_key() -> None:
    assert pending_selection_resource_key("A" * 40, 7) == f"bt:v1:{'a' * 40}:pending:7"


def test_follow_preferences_default_to_automatic_full_download_without_source() -> None:
    assert DownloadPreferences() == DownloadPreferences(
        auto_follow_bt=True,
        select_files_before_follow=False,
        keep_follow_source_torrent=False,
    )


def test_follow_selection_pause_is_not_a_system_pause() -> None:
    assert SELECTION_PAUSED not in SYSTEM_PAUSE_CODES


@pytest.mark.parametrize(
    "code,expected",
    [
        # 会写到下载任务上的 DomainError 码。
        ("upstream_failure", "上游下载失败"),
        ("download_unavailable", "下载不可用"),
        ("rpc_unavailable", "服务器后端失败"),
        ("aria2_rejected", "服务器后端失败"),
        ("task_too_large", "任务超出大小限制"),
        ("quota_exceeded", "存储配额不足"),
        ("physical_space_exceeded", "机器空间不足"),
        ("submission_uncertain", "提交结果不可确认"),
        ("submission_timeout", "提交超时，结果无法确认"),
        ("recovery_unsafe", "恢复不安全"),
        ("invalid_input", "输入无效"),
        ("invalid_state", "状态无效"),
        ("content_busy", "内容被占用"),
        ("stale_event", "下载事件已过期"),
        # 生命周期与观测产生的运行期码。
        ("aria2_error", "服务器后端失败"),
        ("aria2_removed", "服务器后端失败"),
        ("aria2_gid_missing", "服务器后端失败"),
        ("ingestion_timeout", "下载完成后入库超时"),
        ("manifest_unavailable", "下载完成后无法核对文件清单，文件已保留在下载目录中，请联系管理员处理"),
        ("expired", "任务已过期"),
        # 系统暂停标记（会显示在非失败任务上）。
        ("admission_paused", "系统暂停期间任务未提交"),
        ("metadata_admission_paused", "系统暂停期间元数据未提交"),
        ("external_paused", "任务被外部暂停"),
        ("selection_paused", "等待选择文件"),
        ("follow_create_failed", "跟随 BT 下载创建失败"),
        ("follow_apply_failed", "跟随 BT 下载应用文件选择失败"),
        # aria2 相关内部码一律泛化，后端技术细节不上屏。
        ("aria2_1", "服务器后端失败"),
        ("aria2_24", "服务器后端失败"),
        ("aria2_native_3", "服务器后端失败"),
        ("aria2_native_7", "服务器后端失败"),
        ("aria2_native_9", "服务器后端失败"),
        ("aria2_native_32", "服务器后端失败"),
        ("aria2_native_999", "服务器后端失败"),
        ("aria2_native_abc", "服务器后端失败"),
    ],
)
def test_task_failure_message_maps_every_recorded_code(code: str, expected: str) -> None:
    assert task_failure_message(code) == expected


@pytest.mark.parametrize(
    "code",
    ["some_unknown_code", "custom_extension_code", "UPPER-CASE Leak", "/data/x.iso", "a" * 200],
)
def test_task_failure_message_never_replays_unmapped_codes(code: str) -> None:
    assert task_failure_message(code) == GENERIC_TASK_FAILURE_MESSAGE
    assert code not in task_failure_message(code)


def test_task_failure_message_is_empty_without_error_code() -> None:
    assert task_failure_message(None) == ""


@pytest.mark.parametrize(
    "raw_uri,expected_canonical",
    [
        ("http://Example.com/a.zip", "http://example.com/a.zip"),
        ("http://example.com:80/a.zip", "http://example.com/a.zip"),
        ("https://example.com:443/a.zip", "https://example.com/a.zip"),
    ],
)
def test_http_host_case_and_default_port_share_identity(
    raw_uri: str, expected_canonical: str
) -> None:
    resource = normalize_resource(raw_uri)
    expected = normalize_resource(expected_canonical)
    assert resource.resource_key == expected.resource_key
    assert resource.canonical_uri == expected_canonical


def test_http_non_default_port_is_distinct_identity() -> None:
    custom_port = normalize_resource("http://example.com:8080/a.zip")
    default_port = normalize_resource("http://example.com/a.zip")
    assert custom_port.resource_key != default_port.resource_key
    assert custom_port.canonical_uri == "http://example.com:8080/a.zip"


def test_task_cursor_round_trip() -> None:
    cursor = TaskCursor(created_at_ms=0, id=7)
    assert cursor.encode() == "0:7"
    assert parse_task_cursor("0:7") == cursor
    assert parse_task_cursor("9223372036854775807:1") == TaskCursor(
        created_at_ms=2**63 - 1, id=1
    )


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "1",
        ":1",
        "1:",
        "1:2:3",
        "-1:2",
        "1:0",
        "1:-2",
        " 1:2",
        "１:2",
        "9223372036854775808:1",
        "1:9223372036854775808",
        "9" * 5000 + ":1",
    ],
)
def test_task_cursor_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(DomainError) as caught:
        parse_task_cursor(raw)
    assert caught.value.code is ErrorCode.INVALID_INPUT
    assert str(caught.value) == "任务游标无效"


# --- A3：HTTP 资源键以预检后的最终 URL 为准，旧键供升级前记录回查 ---


def test_http_resource_key_follows_final_urls_not_original_ones() -> None:
    """不同原始 URL 预检到同一最终 URL 列表得到同一个新键；镜像集合不同得到不同键。"""
    options = normalize_download_options(
        normalize_resource("https://example.com/a"), {"headers": {"X-Auth": "one"}}
    )[0]
    shared = ("https://cdn.example/file.iso", "https://mirror.example/file.iso")
    assert http_resource_key(shared, options) == http_resource_key(shared, options)
    assert http_resource_key(shared, options) != http_resource_key(shared[:1], options)
    # 原始镜像列表不参与新键（预检后镜像已在最终 URL 列表里）。
    with_legacy_mirrors = {**options, "mirrors": ["https://old.example/file.iso"]}
    assert http_resource_key(shared, with_legacy_mirrors) == http_resource_key(shared, options)
    # out 与连接数不参与；凭据参与。
    assert http_resource_key(shared, {**options, "out": "x"}) == http_resource_key(shared, options)
    assert http_resource_key(shared, {**options, "http-user": "alice"}) != http_resource_key(shared, options)


def test_legacy_http_resource_key_matches_pre_a3_algorithm_verbatim() -> None:
    """旧键与 A3 前 normalize_download_options 的 HTTP 分支逐字相同：含两个镜像的固定输入对应固定 hex。"""
    resource = normalize_resource("https://example.com/file.iso")
    options = normalize_download_options(
        resource,
        {
            "headers": {"X-Auth": "one"},
            "mirrors": ["https://mirror.example/file.iso", "https://mirror2.example/file.iso"],
            "http-user": "alice",
            "http-passwd": "secret",
        },
    )[0]
    assert legacy_http_resource_key(resource.canonical_uri, options) == (
        "http:6396b02b91e964d51888c58c65a45f6f87ab705b3b12772b7466e34480a6276e"
    )
    # mirrors 字段在键里：少一个镜像就是另一个旧键。
    fewer = {**options, "mirrors": options["mirrors"][:1]}
    assert legacy_http_resource_key(resource.canonical_uri, fewer) != legacy_http_resource_key(
        resource.canonical_uri, options
    )


def test_http_new_key_is_distinct_from_legacy_key() -> None:
    canonical = "https://example.com/file.iso"
    options = normalize_download_options(normalize_resource(canonical), {})[0]
    assert http_resource_key((canonical,), options) != legacy_http_resource_key(
        canonical, options
    )
