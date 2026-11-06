"""Operator-controlled policy for real shadow execution."""

from __future__ import annotations

import json
import os
import random
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reporelay.snapshot import SnapshotLimits

_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_GLOB = re.compile(r"[A-Za-z0-9*?._/-]{1,200}")
_MODEL = re.compile(r"[A-Za-z0-9._:-]{1,200}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_HOST = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9.-]{1,253}")


class ExecutionPolicyError(ValueError):
    """The execution policy is missing, malformed, or unsafe."""


@dataclass(frozen=True)
class ModelPolicy:
    base_url: str
    name: str
    timeout_seconds: int
    max_tokens: int
    max_input_bytes: int
    max_patch_bytes: int


@dataclass(frozen=True)
class SandboxPolicy:
    url: str
    ca_file: str
    client_cert_file: str
    client_key_file: str
    worker_token_file: str
    image: str
    timeout_seconds: int
    memory_mb: int
    disk_mb: int
    pids: int
    cpus: float
    output_bytes: int


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded persisted retry budget for transient execution failures."""

    max_attempts: int = 3
    initial_delay_seconds: int = 10
    max_delay_seconds: int = 300
    jitter_ratio: float = 0.2
    max_schedule_seconds: int = 3600

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("retry max_attempts is out of range")
        if not 1 <= self.initial_delay_seconds <= 3600:
            raise ValueError("retry initial_delay_seconds is out of range")
        if not self.initial_delay_seconds <= self.max_delay_seconds <= 86400:
            raise ValueError("retry max_delay_seconds is out of range")
        if not 0.0 <= self.jitter_ratio <= 1.0:
            raise ValueError("retry jitter_ratio is out of range")
        if not 1 <= self.max_schedule_seconds <= 86400:
            raise ValueError("retry max_schedule_seconds is out of range")


@dataclass(frozen=True)
class ExecutionPolicy:
    base_branch: str
    test_command: tuple[str, ...]
    allowed_write_paths: tuple[str, ...]
    forbidden_write_paths: tuple[str, ...]
    snapshot_limits: SnapshotLimits
    model: ModelPolicy
    sandbox: SandboxPolicy
    retry: RetryPolicy = RetryPolicy()


def retry_delay_seconds(
    retry: RetryPolicy,
    failed_attempt: int,
    retry_after_seconds: int = 0,
    *,
    random_value: float | None = None,
) -> int | None:
    """Return the persisted delay for the next attempt, or None if it is too long."""
    if type(failed_attempt) is not int or failed_attempt < 1:
        raise ValueError("failed attempt is invalid")
    if type(retry_after_seconds) is not int or retry_after_seconds < 0:
        raise ValueError("retry-after delay is invalid")
    growth = int(2 ** (failed_attempt - 1))
    base = min(retry.initial_delay_seconds * growth, retry.max_delay_seconds)
    value = random.random() if random_value is None else random_value
    if not 0.0 <= value <= 1.0:
        raise ValueError("random value is out of range")
    factor = 1.0 - retry.jitter_ratio + 2.0 * retry.jitter_ratio * value
    delay = max(1, round(base * factor), retry_after_seconds)
    if delay > retry.max_schedule_seconds:
        return None
    return delay


def _restricted_file(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExecutionPolicyError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute():
        raise ExecutionPolicyError(f"{name} must be absolute")
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ExecutionPolicyError(f"cannot read {name}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ExecutionPolicyError(f"{name} must be a regular file")
    if metadata.st_mode & 0o077:
        raise ExecutionPolicyError(f"{name} must be restricted")
    if metadata.st_uid != os.geteuid():
        raise ExecutionPolicyError(f"{name} must be owned by the current user")
    return str(path)


def _strings(
    value: object, name: str, *, minimum: int, maximum: int, glob: bool = False
) -> tuple[str, ...]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ExecutionPolicyError(f"{name} has an invalid list")
    pattern = _GLOB if glob else re.compile(r"[^\x00]{1,4096}")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise ExecutionPolicyError(f"{name} contains an invalid entry")
        if item.startswith("/") or ".." in item.split("/"):
            raise ExecutionPolicyError(f"{name} contains an unsafe path")
        result.append(item)
    return tuple(result)


def _integer(value: object, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ExecutionPolicyError(f"{name} is out of range")
    return value


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExecutionPolicyError(f"{name} must be an object")
    return value


def _retry_policy(value: object) -> RetryPolicy:
    if value is None:
        return RetryPolicy()
    root = _object(value, "retry")
    max_attempts = _integer(root.get("max_attempts", 3), "retry max_attempts", 1, 10)
    initial_delay = _integer(
        root.get("initial_delay_seconds", 10),
        "retry initial_delay_seconds",
        1,
        3600,
    )
    max_delay = _integer(
        root.get("max_delay_seconds", 300), "retry max_delay_seconds", 1, 86400
    )
    if max_delay < initial_delay:
        raise ExecutionPolicyError("retry max_delay_seconds is below the initial delay")
    jitter = root.get("jitter_ratio", 0.2)
    if type(jitter) not in {int, float} or not 0.0 <= float(jitter) <= 1.0:
        raise ExecutionPolicyError("retry jitter_ratio is out of range")
    return RetryPolicy(
        max_attempts=max_attempts,
        initial_delay_seconds=initial_delay,
        max_delay_seconds=max_delay,
        jitter_ratio=float(jitter),
        max_schedule_seconds=_integer(
            root.get("max_schedule_seconds", 3600),
            "retry max_schedule_seconds",
            1,
            86400,
        ),
    )


def load_execution_policy(path: str) -> ExecutionPolicy:
    policy_path = _restricted_file(path, "EXECUTION_POLICY_FILE")
    try:
        raw = Path(policy_path).read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ExecutionPolicyError("execution policy is not valid JSON") from exc
    root = _object(value, "execution policy")
    base_branch = root.get("base_branch")
    if not isinstance(base_branch, str) or not _BRANCH.fullmatch(base_branch):
        raise ExecutionPolicyError("base_branch is invalid")
    limits = _object(root.get("snapshot_limits"), "snapshot_limits")
    snapshot_limits = SnapshotLimits(
        compressed_bytes=_integer(
            limits.get("compressed_bytes"),
            "snapshot compressed_bytes",
            1,
            64 * 1024 * 1024,
        ),
        archive_bytes=_integer(
            limits.get("archive_bytes"), "snapshot archive_bytes", 1, 512 * 1024 * 1024
        ),
        entries=_integer(limits.get("entries"), "snapshot entries", 1, 20000),
        file_bytes=_integer(
            limits.get("file_bytes"), "snapshot file_bytes", 1, 32 * 1024 * 1024
        ),
        total_file_bytes=_integer(
            limits.get("total_file_bytes"),
            "snapshot total_file_bytes",
            1,
            512 * 1024 * 1024,
        ),
    )
    model = _object(root.get("model"), "model")
    base_url = model.get("base_url")
    if not isinstance(base_url, str) or not re.fullmatch(
        r"https?://[A-Za-z0-9.:-]{1,255}/[^\s]{0,200}", base_url
    ):
        raise ExecutionPolicyError("model base_url is invalid")
    if "@" in base_url.split("://", 1)[1].split("/", 1)[0]:
        raise ExecutionPolicyError("model base_url must not contain credentials")
    name = model.get("name")
    if not isinstance(name, str) or not _MODEL.fullmatch(name):
        raise ExecutionPolicyError("model name is invalid")
    model_policy = ModelPolicy(
        base_url=base_url,
        name=name,
        timeout_seconds=_integer(model.get("timeout_seconds"), "model timeout", 1, 300),
        max_tokens=_integer(model.get("max_tokens"), "model max_tokens", 1, 8192),
        max_input_bytes=_integer(
            model.get("max_input_bytes"), "model max_input_bytes", 1, 1024 * 1024
        ),
        max_patch_bytes=_integer(
            model.get("max_patch_bytes"), "model max_patch_bytes", 1, 1024 * 1024
        ),
    )

    sandbox = _object(root.get("sandbox"), "sandbox")
    url = sandbox.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ExecutionPolicyError("sandbox url must use HTTPS")
    authority = url[len("https://") :].split("/", 1)[0]
    host = authority.rsplit(":", 1)[0]
    if "@" in authority or not _HOST.fullmatch(host):
        raise ExecutionPolicyError("sandbox url host is invalid")
    image = sandbox.get("image")
    if not isinstance(image, str) or not _SHA256.fullmatch(image):
        raise ExecutionPolicyError("sandbox image must be a sha256 digest")
    cpus = sandbox.get("cpus")
    if type(cpus) is not float and type(cpus) is not int:
        raise ExecutionPolicyError("sandbox cpus is invalid")
    if not 0.1 <= float(cpus) <= 8.0:
        raise ExecutionPolicyError("sandbox cpus is out of range")
    sandbox_policy = SandboxPolicy(
        url=url.rstrip("/"),
        ca_file=_restricted_file(sandbox.get("ca_file"), "sandbox ca_file"),
        client_cert_file=_restricted_file(
            sandbox.get("client_cert_file"), "sandbox client_cert_file"
        ),
        client_key_file=_restricted_file(
            sandbox.get("client_key_file"), "sandbox client_key_file"
        ),
        worker_token_file=_restricted_file(
            sandbox.get("worker_token_file"), "sandbox worker_token_file"
        ),
        image=image,
        timeout_seconds=_integer(
            sandbox.get("timeout_seconds"), "sandbox timeout", 1, 900
        ),
        memory_mb=_integer(sandbox.get("memory_mb"), "sandbox memory_mb", 64, 4096),
        disk_mb=_integer(sandbox.get("disk_mb"), "sandbox disk_mb", 64, 8192),
        pids=_integer(sandbox.get("pids"), "sandbox pids", 8, 512),
        cpus=float(cpus),
        output_bytes=_integer(
            sandbox.get("output_bytes"), "sandbox output_bytes", 1024, 8 * 1024 * 1024
        ),
    )
    return ExecutionPolicy(
        base_branch=base_branch,
        test_command=_strings(
            root.get("test_command"), "test_command", minimum=1, maximum=64
        ),
        allowed_write_paths=_strings(
            root.get("allowed_write_paths"),
            "allowed_write_paths",
            minimum=1,
            maximum=64,
            glob=True,
        ),
        forbidden_write_paths=_strings(
            root.get("forbidden_write_paths", []),
            "forbidden_write_paths",
            minimum=0,
            maximum=64,
            glob=True,
        ),
        snapshot_limits=snapshot_limits,
        model=model_policy,
        sandbox=sandbox_policy,
        retry=_retry_policy(root.get("retry")),
    )
