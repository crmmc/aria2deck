from __future__ import annotations

import pytest

from aria2deck.domain.content import (
    ContentDeletionState,
    ContentKind,
    RangeFallback,
    RangeSpec,
    canonical_storage_path,
    content_identity,
    download_generation,
    join_relative_path,
    normalize_relative_path,
    pack_generation,
    parse_canonical_storage_path,
    parse_range_header,
    plan_reference_removal,
    require_physical_deletable,
    validate_display_name,
)
from aria2deck.domain.errors import DomainError, ErrorCode


@pytest.mark.parametrize("kind", list(ContentKind))
def test_content_identity_is_scoped_by_object_kind(kind: ContentKind) -> None:
    digest = "ab" * 32
    identity = content_identity(kind, digest)
    assert identity.key == f"{kind.value}:{digest}"
    assert identity.digest == digest


def test_file_and_directory_with_same_digest_do_not_collide() -> None:
    digest = "cd" * 32
    assert content_identity(ContentKind.FILE, digest) != content_identity(
        ContentKind.DIRECTORY, digest.upper()
    )


@pytest.mark.parametrize("digest", ["", "ab", "g" * 64, "a" * 65])
def test_content_identity_rejects_non_sha256_digest(digest: str) -> None:
    with pytest.raises(DomainError) as caught:
        content_identity(ContentKind.FILE, digest)
    assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("name", ["文件.iso", "a" * 200, "name with spaces"])
def test_display_name_accepts_unicode_and_real_boundaries(name: str) -> None:
    assert validate_display_name(name) == name


@pytest.mark.parametrize(
    "name", ["", "a" * 201, ".", "..", "a/b", r"a\b", "a\x00b"]
)
def test_display_name_rejects_paths_and_invalid_names(name: str) -> None:
    with pytest.raises(DomainError):
        validate_display_name(name)


@pytest.mark.parametrize(
    "path,allow_root,expected",
    [
        ("", True, ""),
        ("folder/file.bin", False, "folder/file.bin"),
        ("目录/子目录/文件", False, "目录/子目录/文件"),
    ],
)
def test_relative_path_normalization(path: str, allow_root: bool, expected: str) -> None:
    assert normalize_relative_path(path, allow_root=allow_root) == expected


@pytest.mark.parametrize(
    "path", ["", "/absolute", "a//b", "a/", "./a", "a/../b", r"a\b", "a\x00b"]
)
def test_relative_path_rejects_escape_and_ambiguous_layout(path: str) -> None:
    with pytest.raises(DomainError):
        normalize_relative_path(path)


def test_join_relative_path_validates_both_sides() -> None:
    assert join_relative_path("", "root") == "root"
    assert join_relative_path("root", "child") == "root/child"
    with pytest.raises(DomainError):
        join_relative_path("root", "../child")


def test_removing_one_of_many_releases_usage_without_physical_deletion() -> None:
    decision = plan_reference_removal(reference_count=2, pending_pack_sources=False)
    assert decision.used_released is True
    assert decision.schedule_physical_delete is False


def test_last_reference_schedules_delete_only_when_no_pack_source_blocks_it() -> None:
    decision = plan_reference_removal(reference_count=1, pending_pack_sources=False)
    assert decision.schedule_physical_delete is True
    with pytest.raises(DomainError) as caught:
        plan_reference_removal(reference_count=1, pending_pack_sources=True)
    assert caught.value.code is ErrorCode.CONTENT_BUSY


def test_reference_removal_rejects_impossible_count() -> None:
    with pytest.raises(DomainError):
        plan_reference_removal(reference_count=0, pending_pack_sources=False)


def test_physical_delete_requires_pending_and_zero_references() -> None:
    require_physical_deletable(ContentDeletionState.PENDING_DELETE, 0)
    for state, references, code in [
        (ContentDeletionState.ACTIVE, 0, ErrorCode.INVALID_STATE),
        (ContentDeletionState.PENDING_DELETE, 1, ErrorCode.CONTENT_BUSY),
    ]:
        with pytest.raises(DomainError) as caught:
            require_physical_deletable(state, references)
        assert caught.value.code is code


def test_range_spec_exposes_inclusive_length() -> None:
    assert parse_range_header("bytes=2-5", 10) == RangeSpec(2, 5)
    assert parse_range_header("bytes=2-5", 10).length == 4


@pytest.mark.parametrize(
    "header,total_size,expected",
    [
        ("bytes=0-9", 10, RangeSpec(0, 9)),
        ("bytes=0-", 10, RangeSpec(0, 9)),
        ("bytes=2-5", 10, RangeSpec(2, 5)),
        ("bytes=9-9", 10, RangeSpec(9, 9)),
        ("bytes=7-", 10, RangeSpec(7, 9)),
        ("bytes=-3", 10, RangeSpec(7, 9)),
        ("bytes=-10", 10, RangeSpec(0, 9)),
        ("bytes=-99", 10, RangeSpec(0, 9)),
        ("bytes=1-2", 10, RangeSpec(1, 2)),
        ("bytes=0-10", 10, RangeSpec(0, 9)),
        ("bytes=5-999", 10, RangeSpec(5, 9)),
        ("BYTES=1-2", 10, RangeSpec(1, 2)),
        (" bytes=1-2 ", 10, RangeSpec(1, 2)),
    ],
)
def test_parse_range_header_accepts_single_ranges(
    header: str, total_size: int, expected: RangeSpec
) -> None:
    result = parse_range_header(header, total_size)
    assert isinstance(result, RangeSpec)
    assert result == expected


@pytest.mark.parametrize("header", ["items=0-1", "bytes=0-1,3-4", "bytes=0-1, 5-6", "", "="])
def test_parse_range_header_falls_back_to_full_response(header: str) -> None:
    assert isinstance(parse_range_header(header, 10), RangeFallback)


@pytest.mark.parametrize(
    "header,total_size",
    [
        ("bytes=-0", 10),
        ("bytes=-", 10),
        ("bytes=5-3", 10),
        ("bytes=10-", 10),
        ("bytes=10-12", 10),
        ("bytes=0-", 0),
        ("bytes=-1", 0),
        ("bytes=a-b", 10),
        ("bytes=1-x", 10),
        ("bytes=-x", 10),
        ("bytes=abc", 10),
        ("bytes=" + "9" * 4301 + "-", 10),
        ("bytes=-" + "9" * 4301, 10),
    ],
)
def test_parse_range_header_rejects_unsatisfiable_ranges(header: str, total_size: int) -> None:
    with pytest.raises(DomainError) as caught:
        parse_range_header(header, total_size)
    assert caught.value.code is ErrorCode.RANGE_NOT_SATISFIABLE


def test_parse_range_header_rejects_negative_total_size() -> None:
    with pytest.raises(DomainError) as caught:
        parse_range_header("bytes=0-1", -1)
    assert caught.value.code is ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("kind", list(ContentKind))
@pytest.mark.parametrize("generation", [None, "a12", "p7"])
def test_canonical_storage_path_round_trips(
    kind: ContentKind, generation: str | None
) -> None:
    digest = "ab" * 32
    path = canonical_storage_path(kind, digest, generation=generation)
    suffix = f"-{generation}" if generation else ""
    assert path == f"objects/{kind.value}-{digest}{suffix}"
    assert parse_canonical_storage_path(path) == (kind, digest, generation)


def test_canonical_storage_path_normalizes_the_digest_case() -> None:
    path = canonical_storage_path(ContentKind.FILE, "AB" * 32, generation="a3")
    assert path == f"objects/file-{'ab' * 32}-a3"


def test_generation_helpers_name_their_operation_identity() -> None:
    assert download_generation(12) == "a12"
    assert pack_generation(7) == "p7"


@pytest.mark.parametrize(
    "storage_path",
    [
        "objects/file-" + "a" * 64 + "-g12",  # 未知来源前缀
        "objects/file-" + "a" * 64 + "-a",  # 缺编号
        "objects/file-" + "a" * 64 + "-a-1",  # 负号
        "objects/file-" + "a" * 64 + "-A12",  # 大写前缀
        "objects/file-" + "a" * 64 + "-a12-p3",  # 双后缀
        "objects/file-" + "a" * 64 + "-a12/child",
        "objects/file-" + "a" * 64 + "-",
        "objects/file-" + "A" * 64 + "-a12",  # 大写摘要
    ],
)
def test_parse_canonical_storage_path_rejects_malformed_generations(storage_path: str) -> None:
    with pytest.raises(DomainError) as caught:
        parse_canonical_storage_path(storage_path)
    assert caught.value.code is ErrorCode.INVALID_INPUT
