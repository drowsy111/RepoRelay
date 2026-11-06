from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from reporelay.config import PHASE2_PROFILE
from reporelay.models import Evidence, Ticket
from reporelay.publisher import PublisherPolicy, PublishGate

_POLICY = PublisherPolicy(
    owner="drowsy111",
    repository="agent-demo",
    repository_id=1442683496,
    max_patch_bytes=1024,
)
_BASE = "a" * 40
_BASELINE_TREE = "b" * 64
_CANDIDATE_TREE = "c" * 64
_PATCH = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _ticket(**overrides: object) -> Ticket:
    values: dict[str, object] = {
        "id": uuid4(),
        "execution_profile": PHASE2_PROFILE,
        "source_id": "publisher-test",
        "repository_id": 1442683496,
        "issue_number": 42,
        "generation": 1,
        "state": "shadow_completed",
        "mode": "shadow",
        "reason_code": "CANDIDATE_NEEDS_HUMAN_REVIEW",
        "base_sha": _BASE,
        "result": "candidate_needs_human_review",
        "version": 0,
        "run_number": 1,
        "lease_sequence": 0,
    }
    values.update(overrides)
    return Ticket(**values)  # type: ignore[arg-type]


def _evidence(
    kind: str,
    *,
    status: str,
    exit_code: int | None,
    **overrides: object,
) -> Evidence:
    values: dict[str, object] = {
        "id": uuid4(),
        "ticket_id": uuid4(),
        "kind": kind,
        "status": status,
        "exit_code": exit_code,
        "base_sha": _BASE,
        "finished_at": datetime.now(UTC),
        "detail": {
            "tree_digest": _BASELINE_TREE
            if kind == "baseline_reproduction"
            else _CANDIDATE_TREE
        },
        "candidate_tree_digest": _CANDIDATE_TREE if kind == "candidate_test" else None,
        "candidate_patch": (
            {"path": "calc.py", "content": _PATCH} if kind == "candidate_test" else None
        ),
    }
    values.update(overrides)
    return Evidence(**values)  # type: ignore[arg-type]


def _valid_evidence() -> tuple[Evidence, Evidence]:
    return (
        _evidence(
            "baseline_reproduction",
            status="failed_as_expected",
            exit_code=1,
            detail={"tree_digest": _BASELINE_TREE},
        ),
        _evidence("candidate_test", status="passed", exit_code=0),
    )


def _refactor_evidence() -> tuple[Evidence, Evidence]:
    return (
        _evidence(
            "baseline_reproduction",
            status="passed",
            exit_code=0,
            detail={"tree_digest": _BASELINE_TREE},
        ),
        _evidence("candidate_test", status="passed", exit_code=0),
    )


def test_valid_candidate_is_publishable() -> None:
    baseline, candidate = _valid_evidence()
    ticket = _ticket()
    decision = PublishGate(_POLICY).check(
        ticket, [baseline, candidate], has_subscription=False
    )
    assert decision.allowed is True
    assert decision.reason == "READY"
    assert decision.branch == f"reporelay/fix-issue-42-{ticket.id.hex[:8]}"
    assert decision.title == "[RepoRelay] Fix issue #42"
    assert decision.patch_path == "calc.py"
    assert decision.patch_content == _PATCH
    assert decision.input_digest
    assert "Human review" in decision.body


def test_valid_refactor_is_publishable() -> None:
    baseline, candidate = _refactor_evidence()
    ticket = _ticket(
        reason_code="REFACTOR_NEEDS_HUMAN_REVIEW",
        result="refactor_needs_human_review",
    )
    decision = PublishGate(_POLICY).check(
        ticket, [baseline, candidate], has_subscription=False
    )
    assert decision.allowed is True
    assert decision.reason == "READY"
    assert decision.title == "[RepoRelay] Refactor issue #42"
    assert "Validation mode: `refactor`" in decision.body
    assert "Baseline test exit code: `0` (passed)" in decision.body


def test_refactor_baseline_must_pass() -> None:
    baseline, candidate = _refactor_evidence()
    baseline.status = "failed_as_expected"
    baseline.exit_code = 1
    decision = PublishGate(_POLICY).check(
        _ticket(result="refactor_needs_human_review"),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "REFACTOR_BASELINE_NOT_PASSED"


def test_refactor_candidate_must_pass() -> None:
    baseline, candidate = _refactor_evidence()
    candidate.status = "failed"
    candidate.exit_code = 1
    decision = PublishGate(_POLICY).check(
        _ticket(result="refactor_needs_human_review"),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "CANDIDATE_NOT_PASSED"


def test_timeout_baseline_is_publishable() -> None:
    baseline, candidate = _valid_evidence()
    baseline.status = "timeout"
    baseline.exit_code = None
    baseline.detail = {"tree_digest": _BASELINE_TREE, "timed_out": True}
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.allowed is True
    assert decision.reason == "READY"
    assert decision.baseline_exit is None
    assert "timed out (reproduced)" in decision.body


def test_timeout_baseline_without_flag_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    baseline.status = "timeout"
    baseline.exit_code = None
    baseline.detail = {"tree_digest": _BASELINE_TREE}
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "BASELINE_NOT_REPRODUCED"


def test_refactor_rejects_timeout_baseline() -> None:
    baseline, candidate = _valid_evidence()
    baseline.status = "timeout"
    baseline.exit_code = None
    baseline.detail = {"tree_digest": _BASELINE_TREE, "timed_out": True}
    decision = PublishGate(_POLICY).check(
        _ticket(result="refactor_needs_human_review"),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "REFACTOR_BASELINE_NOT_PASSED"


def test_non_shadow_state_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    decision = PublishGate(_POLICY).check(
        _ticket(state="awaiting_review"),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "NOT_SHADOW_COMPLETED"


def test_existing_subscription_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=True
    )
    assert decision.reason == "PR_ALREADY_EXISTS"


def test_wrong_result_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    decision = PublishGate(_POLICY).check(
        _ticket(result="not_reproduced"),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "RESULT_NOT_CANDIDATE"


def test_repository_mismatch_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    decision = PublishGate(_POLICY).check(
        _ticket(repository_id=1),
        [baseline, candidate],
        has_subscription=False,
    )
    assert decision.reason == "REPOSITORY_MISMATCH"


def test_missing_candidate_patch_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    candidate.candidate_patch = None
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "CANDIDATE_PATCH_MISSING"


def test_forbidden_and_unallowed_paths_are_denied() -> None:
    baseline, candidate = _valid_evidence()
    candidate.candidate_patch = {"path": "test_calc.py", "content": "x"}
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "PATCH_PATH_FORBIDDEN"
    candidate.candidate_patch = {"path": "other.py", "content": "x"}
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "PATCH_PATH_NOT_ALLOWED"


def test_baseline_must_fail_as_expected() -> None:
    baseline, candidate = _valid_evidence()
    baseline.status = "passed"
    baseline.exit_code = 0
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "BASELINE_NOT_REPRODUCED"


def test_candidate_must_pass() -> None:
    baseline, candidate = _valid_evidence()
    candidate.status = "failed"
    candidate.exit_code = 1
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "CANDIDATE_NOT_PASSED"


def test_tree_must_change_and_be_present() -> None:
    baseline, candidate = _valid_evidence()
    candidate.candidate_tree_digest = _BASELINE_TREE
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "CANDIDATE_TREE_UNCHANGED"
    candidate.candidate_tree_digest = None
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "CANDIDATE_TREE_MISSING"


def test_oversized_patch_is_denied() -> None:
    baseline, candidate = _valid_evidence()
    candidate.candidate_patch = {"path": "calc.py", "content": "x" * 1025}
    decision = PublishGate(_POLICY).check(
        _ticket(), [baseline, candidate], has_subscription=False
    )
    assert decision.reason == "PATCH_TOO_LARGE"
