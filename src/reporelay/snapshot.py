"""Validate and stage bounded snapshots in a private local workspace."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import tarfile
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class SnapshotError(ValueError):
    """The snapshot is malformed or exceeds an input boundary."""


@dataclass(frozen=True)
class SnapshotLimits:
    compressed_bytes: int
    archive_bytes: int
    entries: int
    file_bytes: int
    total_file_bytes: int

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value <= 0
            for value in (
                self.compressed_bytes,
                self.archive_bytes,
                self.entries,
                self.file_bytes,
                self.total_file_bytes,
            )
        ):
            raise ValueError("snapshot limits must be positive integers")


@dataclass(frozen=True)
class SnapshotFile:
    path: str
    size: int
    sha256: str
    executable: bool


@dataclass(frozen=True)
class StagedSnapshot:
    directory: Path
    files: tuple[SnapshotFile, ...]


@dataclass(frozen=True)
class _ValidatedSnapshot:
    files: tuple[SnapshotFile, ...]
    contents: dict[str, bytes]
    directories: tuple[str, ...]


def _parts(name: str) -> tuple[str, ...]:
    if not name or name.startswith("/") or "\\" in name:
        raise SnapshotError("invalid archive path")
    parts = name.rstrip("/").split("/")
    if any(
        not part
        or part in {".", ".."}
        or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in parts
    ):
        raise SnapshotError("invalid archive path")
    return tuple(parts)


def _validate_snapshot(data: bytes, limits: SnapshotLimits) -> _ValidatedSnapshot:
    if len(data) > limits.compressed_bytes:
        raise SnapshotError("compressed snapshot exceeds limit")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as compressed:
            archive = compressed.read(limits.archive_bytes + 1)
    except (OSError, EOFError, zlib.error) as exc:
        raise SnapshotError("invalid compressed snapshot") from exc
    if len(archive) > limits.archive_bytes:
        raise SnapshotError("uncompressed archive exceeds limit")

    files: list[SnapshotFile] = []
    contents: dict[str, bytes] = {}
    directories: list[str] = []
    seen: dict[tuple[str, ...], bool] = {}
    root: str | None = None
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            for count, member in enumerate(tar, start=1):
                if count > limits.entries:
                    raise SnapshotError("archive entry count exceeds limit")
                parts = _parts(member.name)
                if root is None:
                    root = parts[0]
                elif parts[0] != root:
                    raise SnapshotError("archive contains multiple roots")
                if parts in seen:
                    raise SnapshotError("duplicate archive path")
                if any(
                    seen.get(parts[:index]) is False for index in range(1, len(parts))
                ):
                    raise SnapshotError("archive path descends from a file")
                if member.isdir():
                    seen[parts] = True
                    if len(parts) > 1:
                        directories.append("/".join(parts[1:]))
                    continue
                if not member.isfile() or member.sparse is not None or len(parts) < 2:
                    raise SnapshotError("unsupported archive entry")
                if any(path[: len(parts)] == parts for path in seen):
                    raise SnapshotError("archive file conflicts with a directory")
                if member.size < 0 or member.size > limits.file_bytes:
                    raise SnapshotError("snapshot file exceeds limit")
                total += member.size
                if total > limits.total_file_bytes:
                    raise SnapshotError("snapshot total file size exceeds limit")
                source = tar.extractfile(member)
                if source is None:
                    raise SnapshotError("snapshot file cannot be read")
                with source:
                    content = source.read(member.size + 1)
                if len(content) != member.size:
                    raise SnapshotError("snapshot file is truncated")
                seen[parts] = False
                path = "/".join(parts[1:])
                contents[path] = content
                files.append(
                    SnapshotFile(
                        path=path,
                        size=member.size,
                        sha256=hashlib.sha256(content).hexdigest(),
                        executable=bool(member.mode & 0o111),
                    )
                )
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        if isinstance(exc, SnapshotError):
            raise
        raise SnapshotError("invalid snapshot archive") from exc
    if root is None:
        raise SnapshotError("empty snapshot archive")
    return _ValidatedSnapshot(
        files=tuple(sorted(files, key=lambda file: file.path)),
        contents=contents,
        directories=tuple(sorted(directories)),
    )


def inspect_snapshot(data: bytes, limits: SnapshotLimits) -> tuple[SnapshotFile, ...]:
    """Return bounded file metadata without writing files or proving provenance."""
    return _validate_snapshot(data, limits).files


def snapshot_contents(data: bytes, limits: SnapshotLimits) -> dict[str, bytes]:
    """Return validated contents with a single GitHub wrapper directory removed."""
    validated = _validate_snapshot(data, limits)
    prefix = _common_prefix(validated.files)
    contents: dict[str, bytes] = {}
    for path, content in validated.contents.items():
        parts = path.split("/")
        if prefix is not None and parts and parts[0] == prefix:
            parts = parts[1:]
        if parts:
            contents["/".join(parts)] = content
    return contents


def _common_prefix(files: tuple[SnapshotFile, ...]) -> str | None:
    if not files:
        return None
    first = files[0].path.split("/")
    if len(first) < 2:
        return None
    prefix = first[0]
    if all(
        len(item.path.split("/")) >= 2 and item.path.split("/")[0] == prefix
        for item in files
    ):
        return prefix
    return None


def _directory_fd(root_fd: int, parts: tuple[str, ...]) -> int:
    current = os.dup(root_fd)
    completed = False
    try:
        for part in parts:
            try:
                os.mkdir(part, mode=0o700, dir_fd=current)
            except FileExistsError:
                pass
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
            )
            os.close(current)
            current = child
        completed = True
        return current
    finally:
        if not completed:
            os.close(current)


@contextmanager
def stage_snapshot(
    data: bytes, limits: SnapshotLimits, *, parent: Path
) -> Iterator[StagedSnapshot]:
    """Stage a fully validated archive in a private, temporary directory.

    The caller must provide a trusted parent and prevent concurrent modification by
    processes with the same OS identity. No provenance or path policy is implied.
    """
    validated = _validate_snapshot(data, limits)
    with tempfile.TemporaryDirectory(prefix="reporelay-snapshot-", dir=parent) as tmp:
        root = Path(tmp)
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for directory in validated.directories:
                directory_fd = _directory_fd(root_fd, tuple(directory.split("/")))
                os.close(directory_fd)
            for file in validated.files:
                components = tuple(file.path.split("/"))
                directory_fd = _directory_fd(root_fd, components[:-1])
                try:
                    fd = os.open(
                        components[-1],
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o700 if file.executable else 0o600,
                        dir_fd=directory_fd,
                    )
                    with os.fdopen(fd, "wb") as target:
                        target.write(validated.contents[file.path])
                finally:
                    os.close(directory_fd)
        finally:
            os.close(root_fd)
        yield StagedSnapshot(directory=root, files=validated.files)
