import gzip
import hashlib
import io
import os
import tarfile
from pathlib import Path

import pytest

from reporelay.snapshot import (
    SnapshotError,
    SnapshotLimits,
    inspect_snapshot,
    stage_snapshot,
)

LIMITS = SnapshotLimits(4096, 32768, 20, 100, 200)


def archive(entries: list[tuple[str, bytes | str]]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, value in entries:
            member = tarfile.TarInfo(name)
            if isinstance(value, str):
                member.type = tarfile.SYMTYPE
                member.linkname = value
                tar.addfile(member)
            else:
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
    return gzip.compress(output.getvalue())


def test_snapshot_reports_sorted_files_and_digests_without_extracting() -> None:
    result = inspect_snapshot(archive([("repo/b", b"b"), ("repo/a", b"a")]), LIMITS)
    assert [file.path for file in result] == ["a", "b"]
    assert result[0].sha256 == hashlib.sha256(b"a").hexdigest()
    assert result[0].size == 1


@pytest.mark.parametrize(
    "entries",
    [
        [("repo/../escape", b"x")],
        [("/repo/absolute", b"x")],
        [("repo/a\\b", b"x")],
        [("repo/link", "../escape")],
        [("repo/a", b"x"), ("repo/a", b"y")],
        [("repo/a", b"x"), ("repo/a/b", b"y")],
        [("repo/a/b", b"x"), ("repo/a", b"y")],
        [("repo/a", b"x"), ("other/b", b"y")],
    ],
)
def test_unsafe_archives_are_rejected(entries: list[tuple[str, bytes | str]]) -> None:
    with pytest.raises(SnapshotError):
        inspect_snapshot(archive(entries), LIMITS)


@pytest.mark.parametrize(
    "limits",
    [
        SnapshotLimits(1, 32768, 20, 100, 200),
        SnapshotLimits(4096, 1, 20, 100, 200),
        SnapshotLimits(4096, 32768, 1, 100, 200),
        SnapshotLimits(4096, 32768, 20, 1, 200),
        SnapshotLimits(4096, 32768, 20, 100, 2),
    ],
)
def test_limits_are_enforced(limits: SnapshotLimits) -> None:
    with pytest.raises(SnapshotError):
        inspect_snapshot(archive([("repo/a", b"aa"), ("repo/b", b"bb")]), limits)


def test_invalid_and_truncated_archives_fail_closed() -> None:
    valid = archive([("repo/a", b"contents")])
    for data in (b"not gzip", valid[:-5], gzip.compress(b"not tar")):
        with pytest.raises(SnapshotError):
            inspect_snapshot(data, LIMITS)


def test_staging_creates_private_files_and_cleans_up(tmp_path: Path) -> None:
    data = archive([("repo/sub/a", b"alpha"), ("repo/b", b"beta")])
    with stage_snapshot(data, LIMITS, parent=tmp_path) as snapshot:
        root = snapshot.directory
        assert root.parent == tmp_path
        assert root.stat().st_mode & 0o777 == 0o700
        assert (root / "sub/a").read_bytes() == b"alpha"
        assert (root / "sub/a").stat().st_mode & 0o777 == 0o600
        assert [item.path for item in snapshot.files] == ["b", "sub/a"]
    assert not root.exists()


def test_staging_preserves_empty_directories_and_executable_flag(
    tmp_path: Path,
) -> None:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        directory = tarfile.TarInfo("repo/empty")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        member = tarfile.TarInfo("repo/bin/run")
        member.mode = 0o755
        member.size = 1
        tar.addfile(member, io.BytesIO(b"x"))
    with stage_snapshot(gzip.compress(output.getvalue()), LIMITS, parent=tmp_path) as s:
        assert (s.directory / "empty").is_dir()
        assert (s.directory / "bin/run").stat().st_mode & 0o777 == 0o700
        assert s.files[0].executable


def test_staging_cleans_up_after_caller_failure(tmp_path: Path) -> None:
    with (
        pytest.raises(RuntimeError, match="caller failure"),
        stage_snapshot(archive([("repo/a", b"a")]), LIMITS, parent=tmp_path) as staged,
    ):
        root = staged.directory
        raise RuntimeError("caller failure")
    assert not root.exists()


def test_invalid_snapshot_is_rejected_before_creating_workspace(tmp_path: Path) -> None:
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"untouched")
    with (
        pytest.raises(SnapshotError),
        stage_snapshot(
            archive([("repo/ok", b"x"), ("repo/../../sentinel", b"changed")]),
            LIMITS,
            parent=tmp_path,
        ),
    ):
        pytest.fail("invalid archive must not be staged")
    assert sentinel.read_bytes() == b"untouched"
    assert list(tmp_path.iterdir()) == [sentinel]


@pytest.mark.parametrize("entry_type", [tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_staging_rejects_hard_links_and_special_files(
    tmp_path: Path, entry_type: bytes
) -> None:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        member = tarfile.TarInfo("repo/unsafe")
        member.type = entry_type
        member.linkname = "/outside"
        tar.addfile(member)
    with (
        pytest.raises(SnapshotError),
        stage_snapshot(gzip.compress(output.getvalue()), LIMITS, parent=tmp_path),
    ):
        pytest.fail("unsafe archive must not be staged")
    assert list(tmp_path.iterdir()) == []


def test_directory_traversal_does_not_follow_symlink(tmp_path: Path) -> None:
    from reporelay.snapshot import _directory_fd

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            _directory_fd(root_fd, ("link", "child"))
    finally:
        os.close(root_fd)
    assert list(outside.iterdir()) == []
