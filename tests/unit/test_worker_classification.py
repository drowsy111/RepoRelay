from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import pytest

from reporelay.execution_policy import (
    ExecutionPolicy,
    ModelPolicy,
    SandboxPolicy,
)
from reporelay.snapshot import SnapshotLimits
from reporelay.worker import (
    Lease,
    _ExecutionFailure,
    _interpret_sandbox_result,
    _json_safe,
    _tree_digest,
)

_BASE_SHA = "4d20461dce16d220f749d292ddb59df419df2b7f"
_FILES = {
    "calc.py": b"def add(a: int, b: int) -> int:\n    return a - b\n",
    "test_calc.py": b"x = 1\n",
    "README.md": b"# demo\n",
}
_PATCH = "def add(a: int, b: int) -> int:\n    return a + b\n"
_PATCH_BYTES = _PATCH.encode()
_PATCH_SHA = hashlib.sha256(b"diff").hexdigest()
_DIFF = "--- a/calc.py\n+++ b/calc.py\n@@\n-    return a - b\n+    return a + b"


def _policy() -> ExecutionPolicy:
    return ExecutionPolicy(
        base_branch="main",
        test_command=("python", "-m", "unittest"),
        allowed_write_paths=("calc.py",),
        forbidden_write_paths=("test_calc.py",),
        snapshot_limits=SnapshotLimits(
            compressed_bytes=1024,
            archive_bytes=4096,
            entries=10,
            file_bytes=1024,
            total_file_bytes=4096,
        ),
        model=ModelPolicy(
            base_url="http://127.0.0.1:1234/v1",
            name="qwen2.5-coder-3b-instruct",
            timeout_seconds=30,
            max_tokens=128,
            max_input_bytes=1024,
            max_patch_bytes=1024,
        ),
        sandbox=SandboxPolicy(
            url="https://127.0.0.1:9443",
            ca_file="/tmp/ca.crt",
            client_cert_file="/tmp/client.crt",
            client_key_file="/tmp/client.key",
            worker_token_file="/tmp/token",
            image="sha256:" + "a" * 64,
            timeout_seconds=60,
            memory_mb=256,
            disk_mb=128,
            pids=32,
            cpus=1.0,
            output_bytes=1024,
        ),
    )


def _lease() -> Lease:
    return Lease(
        assignment_id=uuid4(),
        ticket_id=uuid4(),
        owner="worker",
        token=1,
        repository_id=1442683496,
        issue_number=1,
    )


def _result(
    baseline_exit: int,
    candidate_exit: int,
    *,
    baseline_timeout: bool = False,
    candidate_timeout: bool = False,
    candidate_digest: str | None = None,
    cancelled: bool = False,
) -> dict[str, object]:
    baseline_digest = _tree_digest(_FILES)
    expected_candidate = _tree_digest({**_FILES, "calc.py": _PATCH_BYTES})
    patch_hash = hashlib.sha256(_PATCH_BYTES).hexdigest()
    return {
        "cancelled": cancelled,
        "baseline": {
            "exit_code": baseline_exit,
            "timed_out": baseline_timeout,
            "output": "baseline",
            "output_sha256": hashlib.sha256(b"baseline").hexdigest(),
            "output_size": 8,
            "inspect": {},
        },
        "candidate": {
            "exit_code": candidate_exit,
            "timed_out": candidate_timeout,
            "output": "candidate",
            "output_sha256": hashlib.sha256(b"candidate").hexdigest(),
            "output_size": 9,
            "inspect": {},
        },
        "baseline_tree_digest": baseline_digest,
        "candidate_tree_digest": candidate_digest or expected_candidate,
        "candidate_files": [
            {"path": "calc.py", "sha256": patch_hash, "size": len(_PATCH_BYTES)}
        ],
    }


def _interpret(
    result: dict[str, object],
) -> tuple[object, object, object, list[object], bool]:
    return _interpret_sandbox_result(
        _lease(),
        _policy(),
        _BASE_SHA,
        _FILES,
        "calc.py",
        _PATCH,
        "raw",
        _PATCH_SHA,
        _DIFF,
        result,
    )


def _interpret_refactor(
    result: dict[str, object],
) -> tuple[object, object, object, list[object], bool]:
    return _interpret_sandbox_result(
        _lease(),
        _policy(),
        _BASE_SHA,
        _FILES,
        "calc.py",
        _PATCH,
        "raw",
        _PATCH_SHA,
        _DIFF,
        result,
        refactor=True,
    )


def test_classifies_not_reproduced() -> None:
    target, reason, result, evidence, operation = _interpret(_result(0, 0))
    assert target.value == "shadow_completed"
    assert reason == "NOT_REPRODUCED"
    assert result == "not_reproduced"
    assert len(evidence) == 2
    assert operation is False


def test_classifies_candidate_needs_review() -> None:
    target, reason, result, evidence, operation = _interpret(_result(1, 0))
    assert target.value == "shadow_completed"
    assert reason == "CANDIDATE_NEEDS_HUMAN_REVIEW"
    assert result == "candidate_needs_human_review"
    assert operation is True
    assert evidence[1].candidate_patch == {
        "path": "calc.py",
        "content": _PATCH,
    }


def test_classifies_candidate_test_failure() -> None:
    target, reason, result, _evidence, operation = _interpret(_result(1, 1))
    assert target.value == "failed"
    assert reason == "CANDIDATE_TEST_FAILED"
    assert result == "candidate_test_failed"
    assert operation is False


def test_refactor_accepts_passing_baseline_and_candidate() -> None:
    target, reason, result, evidence, operation = _interpret_refactor(_result(0, 0))
    assert target.value == "shadow_completed"
    assert reason == "REFACTOR_NEEDS_HUMAN_REVIEW"
    assert result == "refactor_needs_human_review"
    assert operation is True
    assert [item.status for item in evidence] == ["passed", "passed"]
    assert evidence[0].detail["mode"] == "refactor"
    assert evidence[1].detail["mode"] == "refactor"


def test_refactor_rejects_failing_baseline() -> None:
    target, reason, result, _evidence, operation = _interpret_refactor(_result(1, 0))
    assert target.value == "failed"
    assert reason == "REFACTOR_BASELINE_FAILED"
    assert result == "refactor_baseline_failed"
    assert operation is False


def test_refactor_rejects_failing_candidate() -> None:
    target, reason, result, _evidence, operation = _interpret_refactor(_result(0, 1))
    assert target.value == "failed"
    assert reason == "REFACTOR_CANDIDATE_FAILED"
    assert result == "refactor_candidate_failed"
    assert operation is False


def test_rejects_candidate_timeout() -> None:
    with pytest.raises(_ExecutionFailure) as caught:
        _interpret(_result(1, 0, candidate_timeout=True))
    assert caught.value.reason == "SANDBOX_TIMEOUT"


def test_bugfix_accepts_baseline_timeout_with_passing_candidate() -> None:
    target, reason, result, evidence, operation = _interpret(
        _result(1, 0, baseline_timeout=True)
    )
    assert target.value == "shadow_completed"
    assert reason == "CANDIDATE_NEEDS_HUMAN_REVIEW"
    assert result == "candidate_needs_human_review"
    assert operation is True
    assert evidence[0].status == "timeout"
    assert evidence[0].exit_code is None
    assert evidence[1].status == "passed"
    assert evidence[1].detail["baseline_timed_out"] is True


def test_bugfix_rejects_candidate_failure_after_baseline_timeout() -> None:
    target, reason, result, _evidence, operation = _interpret(
        _result(1, 1, baseline_timeout=True)
    )
    assert target.value == "failed"
    assert reason == "CANDIDATE_TEST_FAILED"
    assert result == "candidate_test_failed"
    assert operation is False


def test_refactor_rejects_baseline_timeout() -> None:
    target, reason, result, _evidence, operation = _interpret_refactor(
        _result(1, 0, baseline_timeout=True)
    )
    assert target.value == "failed"
    assert reason == "REFACTOR_BASELINE_FAILED"
    assert result == "refactor_baseline_failed"
    assert operation is False


def test_rejects_candidate_tree_mismatch() -> None:
    with pytest.raises(_ExecutionFailure) as caught:
        _interpret(_result(1, 0, candidate_digest="0" * 64))
    assert caught.value.reason == "CANDIDATE_TREE_MISMATCH"


def test_rejects_baseline_tree_mismatch() -> None:
    result = _result(1, 0)
    result["baseline_tree_digest"] = "0" * 64
    with pytest.raises(_ExecutionFailure) as caught:
        _interpret(result)
    assert caught.value.reason == "BASELINE_TREE_MISMATCH"


def test_rejects_cancelled_execution() -> None:
    with pytest.raises(_ExecutionFailure) as caught:
        _interpret(_result(1, 0, cancelled=True))
    assert caught.value.reason == "EXECUTION_CANCELLED"


def test_json_safe_replaces_nul_in_nested_values() -> None:
    value = {
        "a": "x\x00y",
        "b": ["z\x00"],
        "c": 1,
        "d": {"e": "n\x00"},
    }
    assert _json_safe(value) == {
        "a": "x\ufffdy",
        "b": ["z\ufffd"],
        "c": 1,
        "d": {"e": "n\ufffd"},
    }


def test_evidence_sanitizes_nul_bytes_from_sandbox_output() -> None:
    result = _result(1, 0)
    baseline = result["baseline"]
    candidate = result["candidate"]
    assert isinstance(baseline, dict) and isinstance(candidate, dict)
    baseline["output"] = "baseline\x00failure"
    candidate["output"] = "candidate\x00success"
    evidence = _interpret(result)[3]
    encoded = json.dumps([item.detail for item in evidence])
    assert "\\u0000" not in encoded
    assert "\\ufffd" in encoded
