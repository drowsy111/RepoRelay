from __future__ import annotations

import json
from pathlib import Path

import pytest

from reporelay.execution_policy import (
    ExecutionPolicyError,
    RetryPolicy,
    load_execution_policy,
    retry_delay_seconds,
)

_IMAGE = "sha256:" + "a" * 64


def _restricted(path: Path) -> Path:
    path.write_text("dummy", encoding="ascii")
    path.chmod(0o600)
    return path


def _policy(tmp_path: Path, **overrides: object) -> Path:
    ca = _restricted(tmp_path / "ca.crt")
    cert = _restricted(tmp_path / "client.crt")
    key = _restricted(tmp_path / "client.key")
    token = _restricted(tmp_path / "worker-token")
    value: dict[str, object] = {
        "base_branch": "main",
        "test_command": ["python", "-m", "unittest", "-v", "test_calc"],
        "allowed_write_paths": ["calc.py"],
        "forbidden_write_paths": ["test_calc.py", ".github/**"],
        "snapshot_limits": {
            "compressed_bytes": 1024 * 1024,
            "archive_bytes": 4 * 1024 * 1024,
            "entries": 1000,
            "file_bytes": 1024 * 1024,
            "total_file_bytes": 4 * 1024 * 1024,
        },
        "model": {
            "base_url": "http://127.0.0.1:1234/v1",
            "name": "qwen2.5-coder-3b-instruct",
            "timeout_seconds": 30,
            "max_tokens": 256,
            "max_input_bytes": 16384,
            "max_patch_bytes": 16384,
        },
        "sandbox": {
            "url": "https://100.96.157.2:9443",
            "ca_file": str(ca),
            "client_cert_file": str(cert),
            "client_key_file": str(key),
            "worker_token_file": str(token),
            "image": _IMAGE,
            "timeout_seconds": 60,
            "memory_mb": 256,
            "disk_mb": 128,
            "pids": 32,
            "cpus": 1.0,
            "output_bytes": 1024 * 1024,
        },
    }
    value.update(overrides)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_valid_policy_loads(tmp_path: Path) -> None:
    policy = load_execution_policy(str(_policy(tmp_path)))
    assert policy.base_branch == "main"
    assert policy.test_command == (
        "python",
        "-m",
        "unittest",
        "-v",
        "test_calc",
    )
    assert policy.model.name == "qwen2.5-coder-3b-instruct"
    assert policy.sandbox.image == _IMAGE
    assert policy.retry == RetryPolicy()


def test_retry_policy_can_be_overridden(tmp_path: Path) -> None:
    path = _policy(
        tmp_path,
        retry={
            "max_attempts": 5,
            "initial_delay_seconds": 2,
            "max_delay_seconds": 8,
            "jitter_ratio": 0.5,
            "max_schedule_seconds": 60,
        },
    )
    policy = load_execution_policy(str(path))
    assert policy.retry.max_attempts == 5
    assert policy.retry.initial_delay_seconds == 2
    assert policy.retry.max_delay_seconds == 8
    assert policy.retry.jitter_ratio == 0.5
    assert policy.retry.max_schedule_seconds == 60


@pytest.mark.parametrize(
    "retry",
    [
        {"max_attempts": 0},
        {"max_attempts": 11},
        {"initial_delay_seconds": 0},
        {"max_delay_seconds": 5, "initial_delay_seconds": 10},
        {"jitter_ratio": -0.1},
        {"jitter_ratio": 1.1},
        {"max_schedule_seconds": 0},
        "not-an-object",
    ],
)
def test_invalid_retry_policy_is_rejected(tmp_path: Path, retry: object) -> None:
    path = _policy(tmp_path, retry=retry)
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(path))


def test_retry_delay_uses_exponential_backoff_and_cap() -> None:
    retry = RetryPolicy()
    assert retry_delay_seconds(retry, 1, random_value=0.5) == 10
    assert retry_delay_seconds(retry, 2, random_value=0.5) == 20
    assert retry_delay_seconds(retry, 3, random_value=0.5) == 40
    assert retry_delay_seconds(retry, 10, random_value=0.5) == 300


def test_retry_delay_applies_jitter_bounds() -> None:
    retry = RetryPolicy()
    assert retry_delay_seconds(retry, 1, random_value=0.0) == 8
    assert retry_delay_seconds(retry, 1, random_value=1.0) == 12


def test_retry_delay_honors_upstream_retry_after() -> None:
    retry = RetryPolicy()
    assert retry_delay_seconds(retry, 1, 60, random_value=0.5) == 60


def test_retry_delay_above_schedule_limit_is_rejected() -> None:
    retry = RetryPolicy()
    assert retry_delay_seconds(retry, 1, 3601, random_value=0.5) is None


def test_retry_delay_rejects_invalid_inputs() -> None:
    retry = RetryPolicy()
    with pytest.raises(ValueError):
        retry_delay_seconds(retry, 0)
    with pytest.raises(ValueError):
        retry_delay_seconds(retry, 1, -1)
    with pytest.raises(ValueError):
        retry_delay_seconds(retry, 1, random_value=2.0)


def test_unrestricted_policy_file_is_rejected(tmp_path: Path) -> None:
    path = _policy(tmp_path)
    path.chmod(0o644)
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(path))


def test_absolute_write_path_is_rejected(tmp_path: Path) -> None:
    path = _policy(tmp_path, allowed_write_paths=["/etc/passwd"])
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(path))


def test_plain_http_sandbox_is_rejected(tmp_path: Path) -> None:
    base = _policy(tmp_path)
    value = json.loads(base.read_text(encoding="utf-8"))
    value["sandbox"]["url"] = "http://100.96.157.2:9443"
    base.write_text(json.dumps(value), encoding="utf-8")
    base.chmod(0o600)
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(base))


def test_missing_client_certificate_is_rejected(tmp_path: Path) -> None:
    base = _policy(tmp_path)
    value = json.loads(base.read_text(encoding="utf-8"))
    value["sandbox"]["client_cert_file"] = str(tmp_path / "missing.crt")
    base.write_text(json.dumps(value), encoding="utf-8")
    base.chmod(0o600)
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(base))


def test_invalid_image_is_rejected(tmp_path: Path) -> None:
    base = _policy(tmp_path)
    value = json.loads(base.read_text(encoding="utf-8"))
    value["sandbox"]["image"] = "python:3.12-alpine"
    base.write_text(json.dumps(value), encoding="utf-8")
    base.chmod(0o600)
    with pytest.raises(ExecutionPolicyError):
        load_execution_policy(str(base))
