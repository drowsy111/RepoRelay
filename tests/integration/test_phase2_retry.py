from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

import reporelay.worker as worker_module
from reporelay.adapters import AuthorizationResult, Permission
from reporelay.api.app import create_app
from reporelay.domain import Decision, NormalizedEvent
from reporelay.execution_policy import ExecutionPolicy
from reporelay.github_snapshot import SnapshotSourceError
from reporelay.model import ModelPatch, ModelUsage
from reporelay.models import Assignment
from reporelay.remote_sandbox import RemoteSandboxError
from reporelay.router import route_once
from reporelay.worker import process_once
from tests.conftest import DatabaseFixture
from tests.helpers import operator_headers, phase2_body, send

pytestmark = pytest.mark.integration

_IMAGE = "sha256:" + "a" * 64
_BASE_SHA = "a" * 40
_SNAPSHOT_FILES = {
    "calc.py": b"def add(a, b):\n    return a - b\n",
    "test_calc.py": b"from calc import add\nassert add(1, 2) == 3\n",
    "README.md": b"# demo\n",
}
_PATCH = "def add(a, b):\n    return a + b\n"
_RETRY = {
    "max_attempts": 3,
    "initial_delay_seconds": 10,
    "max_delay_seconds": 10,
    "jitter_ratio": 0.0,
    "max_schedule_seconds": 3600,
}


def _restricted(path: Path, content: str) -> str:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return str(path)


def _policy_file(tmp_path: Path) -> Path:
    value = {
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
            "name": "test-model",
            "timeout_seconds": 30,
            "max_tokens": 256,
            "max_input_bytes": 16384,
            "max_patch_bytes": 16384,
        },
        "sandbox": {
            "url": "https://127.0.0.1:9443",
            "ca_file": _restricted(tmp_path / "ca.crt", "ca"),
            "client_cert_file": _restricted(tmp_path / "client.crt", "cert"),
            "client_key_file": _restricted(tmp_path / "client.key", "key"),
            "worker_token_file": _restricted(tmp_path / "worker-token", "token"),
            "image": _IMAGE,
            "timeout_seconds": 60,
            "memory_mb": 256,
            "disk_mb": 128,
            "pids": 32,
            "cpus": 1.0,
            "output_bytes": 1024 * 1024,
        },
        "retry": _RETRY,
    }
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture
def phase2_exec(
    phase2_database: DatabaseFixture, tmp_path: Path
) -> tuple[DatabaseFixture, ExecutionPolicy]:
    policy_path = _policy_file(tmp_path)
    settings = replace(
        phase2_database.settings,
        model_backend="lmstudio",
        execution_policy_file=str(policy_path),
    )
    assert settings.execution_policy is not None
    return (
        DatabaseFixture(phase2_database.engine, settings, phase2_database.schema),
        settings.execution_policy,
    )


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    records: list[tuple[str, str, dict[str, Any]]] = []

    def capture(
        kind: str,
        message: str,
        *,
        severity: str = "error",
        details: Any = None,
        **_: object,
    ) -> dict[str, Any]:
        records.append((kind, message, dict(details or {})))
        return {}

    monkeypatch.setattr(worker_module, "emit_alert", capture)
    return records


class AllowedAuthorization:
    def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
        return AuthorizationResult(Permission.ALLOWED, "AUTHORIZED_GITHUB")


def _archive() -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, content in _SNAPSHOT_FILES.items():
            member = tarfile.TarInfo(f"repo/{name}")
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return gzip.compress(output.getvalue())


_ARCHIVE = _archive()


class FlakySnapshotClient:
    def __init__(self, errors: list[SnapshotSourceError | None]) -> None:
        self.errors = errors
        self.calls = 0

    def resolve_base_sha(self, branch: str) -> str:
        index = min(self.calls, len(self.errors) - 1)
        self.calls += 1
        error = self.errors[index]
        if error is not None:
            raise error
        return _BASE_SHA

    def fetch_snapshot(self, sha: str, limits: object) -> bytes:
        return _ARCHIVE

    def fetch_issue_text(self, issue_number: int) -> str:
        return "Fix add"


class PerIssueSnapshotClient:
    def __init__(self, failures: dict[int, int]) -> None:
        self.failures = failures

    def resolve_base_sha(self, branch: str) -> str:
        return _BASE_SHA

    def fetch_snapshot(self, sha: str, limits: object) -> bytes:
        return _ARCHIVE

    def fetch_issue_text(self, issue_number: int) -> str:
        remaining = self.failures.get(issue_number, 0)
        if remaining > 0:
            self.failures[issue_number] = remaining - 1
            raise SnapshotSourceError(
                "GITHUB_API_UNAVAILABLE",
                retryable=True,
                upstream_status=503,
            )
        return "Fix add"


class FakeModel:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def propose_patch(self, issue_text: str, files: dict[str, str]) -> ModelPatch:
        return ModelPatch(
            path="calc.py",
            content=_PATCH,
            usage=ModelUsage(1, 2, 3),
            raw_output="raw",
        )


def _sandbox_result() -> dict[str, Any]:
    expected_candidate = {**_SNAPSHOT_FILES, "calc.py": _PATCH.encode()}
    return {
        "baseline": {
            "exit_code": 1,
            "timed_out": False,
            "output": "baseline failed",
        },
        "candidate": {
            "exit_code": 0,
            "timed_out": False,
            "output": "candidate passed",
        },
        "baseline_tree_digest": worker_module._tree_digest(_SNAPSHOT_FILES),
        "candidate_tree_digest": worker_module._tree_digest(expected_candidate),
        "candidate_files": [
            {
                "path": "calc.py",
                "sha256": hashlib.sha256(_PATCH.encode()).hexdigest(),
            }
        ],
    }


class FakeSandbox:
    def __init__(self, policy: object) -> None:
        pass

    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        return _sandbox_result()

    def cancel(self, task_id: str) -> None:
        pass

    def cleanup(self, task_id: str) -> None:
        pass


class NulOutputSandbox(FakeSandbox):
    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        result = _sandbox_result()
        result["baseline"]["output"] = "baseline\x00failure"
        result["candidate"]["output"] = "candidate\x00success"
        result["baseline"]["inspect"] = {"Note": "x\x00y"}
        result["candidate"]["inspect"] = {"Note": "x\x00y"}
        return result


class NulRawModel(FakeModel):
    def propose_patch(self, issue_text: str, files: dict[str, str]) -> ModelPatch:
        patch = super().propose_patch(issue_text, files)
        return ModelPatch(
            path=patch.path,
            content=patch.content,
            usage=patch.usage,
            raw_output="raw\x00output",
        )


class RefactorSandbox(FakeSandbox):
    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        result = _sandbox_result()
        result["baseline"]["exit_code"] = 0
        return result


class BaselineTimeoutSandbox(FakeSandbox):
    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        result = _sandbox_result()
        output = b"baseline timed out"
        result["baseline"]["timed_out"] = True
        result["baseline"]["exit_code"] = None
        result["baseline"]["output"] = output.decode("utf-8")
        result["baseline"]["output_sha256"] = hashlib.sha256(output).hexdigest()
        result["baseline"]["output_size"] = len(output)
        return result


class RaisingSandbox(FakeSandbox):
    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        raise RemoteSandboxError(
            "SANDBOX_NETWORK_UNAVAILABLE",
            retryable=True,
            outcome_unknown=True,
        )


class SequencedAuthorization:
    def __init__(self, decisions: list[Decision]) -> None:
        self.decisions = decisions
        self.calls = 0

    def __call__(self, *args: object) -> Decision:
        index = min(self.calls, len(self.decisions) - 1)
        self.calls += 1
        return self.decisions[index]


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    snapshot: object,
    *,
    sandbox: type[FakeSandbox] = FakeSandbox,
    authorization: object | None = None,
) -> None:
    if authorization is None:
        monkeypatch.setattr(
            worker_module,
            "evaluate_github",
            lambda *args: Decision("accepted", "AUTHORIZED_GITHUB", "github"),
        )
    else:
        monkeypatch.setattr(worker_module, "evaluate_github", authorization)
    monkeypatch.setattr(
        worker_module, "GitHubSnapshotClient", lambda settings: snapshot
    )
    monkeypatch.setattr(worker_module, "ChatCompletionsModel", FakeModel)
    monkeypatch.setattr(
        worker_module, "RemoteSandboxClient", lambda policy: sandbox(policy)
    )


def _queue(
    client: TestClient,
    database: DatabaseFixture,
    issue_number: int = 42,
    delivery_id: str | None = None,
    label: str = "agent:fix",
) -> UUID:
    delivery = delivery_id or f"retry-{issue_number}"
    assert (
        send(
            client,
            database,
            phase2_body(issue_number, label=label),
            delivery,
        ).status_code
        == 202
    )
    assert route_once(
        database.engine,
        database.settings,
        github_permissions=AllowedAuthorization(),
    )
    response = client.get(
        "/events",
        params={"source_id": database.settings.source_id, "delivery_id": delivery},
        headers=operator_headers(database),
    )
    assert response.status_code == 200
    return UUID(response.json()["ticket_id"])


def _ticket(
    client: TestClient, database: DatabaseFixture, ticket_id: UUID
) -> dict[str, Any]:
    response = client.get(f"/tickets/{ticket_id}", headers=operator_headers(database))
    assert response.status_code == 200
    return response.json()


def _release_backoff(database: DatabaseFixture, ticket_id: UUID) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            update(Assignment)
            .where(
                Assignment.ticket_id == ticket_id,
                Assignment.state == "queued",
            )
            .values(available_at=Assignment.created_at)
        )


def _assignment_rows(database: DatabaseFixture, ticket_id: UUID) -> list[Assignment]:
    with Session(database.engine) as session:
        return list(
            session.scalars(
                select(Assignment)
                .where(Assignment.ticket_id == ticket_id)
                .order_by(Assignment.run_number, Assignment.attempt_number)
            ).all()
        )


def _execution_errors(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in ticket["evidence"] if item["kind"] == "execution_error"]


def test_transient_snapshot_failure_is_persisted_then_recovers(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    snapshot = FlakySnapshotClient(
        [
            SnapshotSourceError(
                "GITHUB_API_UNAVAILABLE",
                retryable=True,
                upstream_status=503,
            ),
            None,
        ]
    )
    _install_fakes(monkeypatch, snapshot)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        queued = _ticket(client, database, ticket_id)
        assert queued["state"] == "queued"
        assert queued["reason_code"] == "TRANSIENT_RETRY_SCHEDULED"
        assert [
            (
                item["attempt_number"],
                item["state"],
                item["reason_code"],
            )
            for item in queued["assignments"]
        ] == [
            (1, "failed", "RETRY_SNAPSHOT_UNAVAILABLE"),
            (2, "queued", None),
        ]
        second = queued["assignments"][1]
        assert second["available_at"] > second["created_at"]
        errors = _execution_errors(queued)
        assert len(errors) == 1
        assert errors[0]["detail"]["attempt"] == 1
        assert errors[0]["detail"]["next_attempt"] == 2
        assert errors[0]["detail"]["delay_seconds"] == 10
        assert errors[0]["detail"]["upstream_reason"] == "GITHUB_API_UNAVAILABLE"
        assert errors[0]["detail"]["upstream_status"] == 503
        audit = client.get(
            f"/tickets/{ticket_id}/audit", headers=operator_headers(database)
        ).json()
        assert any(
            item["action"] == "schedule_transient_retry"
            and item["reason_code"] == "SNAPSHOT_UNAVAILABLE"
            for item in audit
        )
        assert alerts == []

        _release_backoff(database, ticket_id)
        assert process_once(database.engine, database.settings, "worker-2")
        completed = _ticket(client, database, ticket_id)
        assert completed["state"] == "shadow_completed"
        assert completed["result"] == "candidate_needs_human_review"
        assert [
            (item["attempt_number"], item["state"], item["reason_code"])
            for item in completed["assignments"]
        ] == [
            (1, "failed", "RETRY_SNAPSHOT_UNAVAILABLE"),
            (2, "succeeded", "CANDIDATE_NEEDS_HUMAN_REVIEW"),
        ]
        assert len(_execution_errors(completed)) == 1
        assert alerts == []
        assert snapshot.calls == 2


def test_transient_failures_exhaust_the_budget(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    error = SnapshotSourceError(
        "GITHUB_API_UNAVAILABLE", retryable=True, upstream_status=503
    )
    snapshot = FlakySnapshotClient([error, error, error])
    _install_fakes(monkeypatch, snapshot)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        _release_backoff(database, ticket_id)
        assert process_once(database.engine, database.settings, "worker-2")
        _release_backoff(database, ticket_id)
        assert process_once(database.engine, database.settings, "worker-3")
        blocked = _ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "SNAPSHOT_UNAVAILABLE_EXHAUSTED"
        assert [
            (item["attempt_number"], item["state"], item["reason_code"])
            for item in blocked["assignments"]
        ] == [
            (1, "failed", "RETRY_SNAPSHOT_UNAVAILABLE"),
            (2, "failed", "RETRY_SNAPSHOT_UNAVAILABLE"),
            (3, "blocked", "SNAPSHOT_UNAVAILABLE_EXHAUSTED"),
        ]
        errors = sorted(
            _execution_errors(blocked),
            key=lambda item: item["detail"]["attempt"],
        )
        assert [item["detail"]["attempt"] for item in errors] == [1, 2, 3]
        assert [item["detail"]["exhausted"] for item in errors] == [
            False,
            False,
            True,
        ]
        assert alerts == [
            (
                "TRANSIENT_RETRY_EXHAUSTED",
                f"Ticket {ticket_id} exhausted transient retries",
                {
                    "ticket_id": str(ticket_id),
                    "reason": "SNAPSHOT_UNAVAILABLE_EXHAUSTED",
                    "failure_reason": "SNAPSHOT_UNAVAILABLE",
                    "attempt": 3,
                    "max_attempts": 3,
                    "next_attempt": None,
                    "delay_seconds": None,
                    "upstream_reason": "GITHUB_API_UNAVAILABLE",
                    "upstream_status": 503,
                },
            )
        ]
        assert not process_once(database.engine, database.settings, "worker-4")


def test_permanent_snapshot_error_blocks_without_retry(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    snapshot = FlakySnapshotClient(
        [SnapshotSourceError("GITHUB_NOT_FOUND", retryable=False, upstream_status=404)]
    )
    _install_fakes(monkeypatch, snapshot)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        blocked = _ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "SNAPSHOT_UNAVAILABLE"
        assert [
            (item["attempt_number"], item["state"], item["reason_code"])
            for item in blocked["assignments"]
        ] == [(1, "blocked", "SNAPSHOT_UNAVAILABLE")]
        errors = _execution_errors(blocked)
        assert len(errors) == 1
        assert errors[0]["detail"]["exhausted"] is False
        assert errors[0]["detail"]["upstream_status"] == 404
        assert alerts == []


def test_retry_after_above_schedule_limit_blocks(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    snapshot = FlakySnapshotClient(
        [
            SnapshotSourceError(
                "GITHUB_RATE_LIMITED",
                retryable=True,
                retry_after_seconds=7200,
                upstream_status=403,
            )
        ]
    )
    _install_fakes(monkeypatch, snapshot)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        blocked = _ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "RETRY_DELAY_EXCEEDS_LIMIT"
        assert alerts[0][0] == "TRANSIENT_RETRY_SCHEDULE_EXCEEDED"
        assert alerts[0][2]["ticket_id"] == str(ticket_id)
        assert not process_once(database.engine, database.settings, "worker-2")


def test_sandbox_outcome_unknown_blocks_and_alerts(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(
        monkeypatch,
        FlakySnapshotClient([None]),
        sandbox=RaisingSandbox,
    )
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        blocked = _ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "SANDBOX_OUTCOME_UNKNOWN"
        assert alerts[0][0] == "SANDBOX_OUTCOME_UNKNOWN"
        assert alerts[0][2]["upstream_reason"] == "SANDBOX_NETWORK_UNAVAILABLE"
        assignments = _assignment_rows(database, ticket_id)
        assert [(item.attempt_number, item.state) for item in assignments] == [
            (1, "blocked")
        ]


def test_nul_bytes_in_model_and_sandbox_output_are_sanitized(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(
        monkeypatch,
        FlakySnapshotClient([None]),
        sandbox=NulOutputSandbox,
    )
    monkeypatch.setattr(worker_module, "ChatCompletionsModel", NulRawModel)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        completed = _ticket(client, database, ticket_id)
        assert completed["state"] == "shadow_completed"
        candidate = next(
            item for item in completed["evidence"] if item["kind"] == "candidate_test"
        )
        encoded = json.dumps(candidate, ensure_ascii=True)
        assert "\\u0000" not in encoded
        assert "\\ufffd" in encoded
        assert candidate["detail"]["raw_output_excerpt"] == "raw\ufffdoutput"
        assert candidate["detail"]["output_excerpt"] == "candidate\ufffdsuccess"
        assert candidate["resource_usage"]["inspect"]["Note"] == "x\ufffdy"
        assert alerts == []


def test_transient_authorization_failure_is_retried(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    authorization = SequencedAuthorization(
        [
            Decision(
                "blocked",
                "GITHUB_NETWORK_UNAVAILABLE",
                "github",
                retryable=True,
            ),
            Decision("accepted", "AUTHORIZED_GITHUB", "github"),
        ]
    )
    _install_fakes(
        monkeypatch,
        FlakySnapshotClient([None]),
        authorization=authorization,
    )
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        queued = _ticket(client, database, ticket_id)
        assert queued["state"] == "queued"
        assert queued["reason_code"] == "TRANSIENT_RETRY_SCHEDULED"
        assert queued["assignments"][0]["reason_code"] == (
            "RETRY_PERMISSION_UNAVAILABLE"
        )
        _release_backoff(database, ticket_id)
        assert process_once(database.engine, database.settings, "worker-2")
        completed = _ticket(client, database, ticket_id)
        assert completed["state"] == "shadow_completed"
        assert authorization.calls == 2
        assert alerts == []


def test_bugfix_accepts_baseline_timeout_and_records_operation(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(
        monkeypatch,
        FlakySnapshotClient([None]),
        sandbox=BaselineTimeoutSandbox,
    )
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database, 42, "timeout-baseline")
        assert process_once(database.engine, database.settings, "worker-1")
        ticket = _ticket(client, database, ticket_id)
        assert ticket["state"] == "shadow_completed"
        assert ticket["reason_code"] == "CANDIDATE_NEEDS_HUMAN_REVIEW"
        assert ticket["result"] == "candidate_needs_human_review"
        assert [
            (operation["kind"], operation["status"])
            for operation in ticket["operations"]
        ] == [("create_pull_request", "planned")]
        evidence = {item["kind"]: item for item in ticket["evidence"]}
        assert evidence["baseline_reproduction"]["status"] == "timeout"
        assert evidence["baseline_reproduction"]["exit_code"] is None
        assert evidence["baseline_reproduction"]["detail"]["timed_out"] is True
        assert evidence["candidate_test"]["status"] == "passed"
        assert evidence["candidate_test"]["detail"]["baseline_timed_out"] is True
        assert alerts == []


def test_refactor_label_accepts_passing_baseline_and_records_operation(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(
        monkeypatch,
        FlakySnapshotClient([None]),
        sandbox=RefactorSandbox,
    )
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database, 42, "refactor-success", "agent:refactor")
        assert process_once(database.engine, database.settings, "worker-1")
        ticket = _ticket(client, database, ticket_id)
        assert ticket["state"] == "shadow_completed"
        assert ticket["reason_code"] == "REFACTOR_NEEDS_HUMAN_REVIEW"
        assert ticket["result"] == "refactor_needs_human_review"
        assert [
            (operation["kind"], operation["status"])
            for operation in ticket["operations"]
        ] == [("create_pull_request", "planned")]
        evidence = {item["kind"]: item for item in ticket["evidence"]}
        assert evidence["baseline_reproduction"]["status"] == "passed"
        assert evidence["candidate_test"]["status"] == "passed"
        assert evidence["baseline_reproduction"]["detail"]["mode"] == "refactor"
        assert evidence["candidate_test"]["detail"]["mode"] == "refactor"
        assert evidence["candidate_test"]["detail"]["model_usage"]["total_tokens"] == 3
        assert alerts == []


def test_refactor_label_requires_passing_baseline(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(monkeypatch, FlakySnapshotClient([None]))
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database, 42, "refactor-baseline", "agent:refactor")
        assert process_once(database.engine, database.settings, "worker-1")
        ticket = _ticket(client, database, ticket_id)
        assert ticket["state"] == "failed"
        assert ticket["reason_code"] == "REFACTOR_BASELINE_FAILED"
        assert ticket["result"] == "refactor_baseline_failed"
        assert ticket["operations"] == []
        evidence = {item["kind"]: item for item in ticket["evidence"]}
        assert evidence["baseline_reproduction"]["status"] == "failed_as_expected"
        assert evidence["candidate_test"]["status"] == "passed"
        assert alerts == []


def test_manual_retry_re_enqueues_the_same_ticket(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    snapshot = FlakySnapshotClient(
        [
            SnapshotSourceError(
                "GITHUB_NOT_FOUND", retryable=False, upstream_status=404
            ),
            None,
        ]
    )
    _install_fakes(monkeypatch, snapshot)
    with TestClient(create_app(database.settings, database.engine)) as client:
        ticket_id = _queue(client, database)
        assert process_once(database.engine, database.settings, "worker-1")
        blocked = _ticket(client, database, ticket_id)
        assert blocked["state"] == "blocked"
        path = f"/tickets/{ticket_id}/retry"
        headers = {
            **operator_headers(database),
            "Idempotency-Key": "manual-retry-1",
        }
        payload = {"expected_version": blocked["version"]}
        first = client.post(path, headers=headers, json=payload)
        second = client.post(path, headers=headers, json=payload)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert first.json()["state"] == "queued"
        assert first.json()["run_number"] == 2
        conflict = client.post(
            path,
            headers={
                **operator_headers(database),
                "Idempotency-Key": "manual-retry-stale",
            },
            json={"expected_version": blocked["version"]},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"] == "ticket version conflict"
        assert process_once(database.engine, database.settings, "worker-2")
        completed = _ticket(client, database, ticket_id)
        assert completed["state"] == "shadow_completed"
        assert completed["run_number"] == 2
        assert [
            (item.run_number, item.attempt_number, item.state)
            for item in _assignment_rows(database, ticket_id)
        ] == [
            (1, 1, "blocked"),
            (2, 1, "succeeded"),
        ]
        audit = client.get(
            f"/tickets/{ticket_id}/audit", headers=operator_headers(database)
        ).json()
        assert any(item["reason_code"] == "RETRY_AUTHORIZED" for item in audit)
        assert alerts == []


def test_manual_retry_requires_real_execution_configuration(
    phase2_database: DatabaseFixture,
) -> None:
    with TestClient(
        create_app(phase2_database.settings, phase2_database.engine)
    ) as client:
        ticket_id = _queue(client, phase2_database)
        assert process_once(
            phase2_database.engine, phase2_database.settings, "worker-1"
        )
        blocked = _ticket(client, phase2_database, ticket_id)
        assert blocked["state"] == "blocked"
        assert blocked["reason_code"] == "REAL_EXECUTION_NOT_CONFIGURED"
        response = client.post(
            f"/tickets/{ticket_id}/retry",
            headers={
                **operator_headers(phase2_database),
                "Idempotency-Key": "disabled-retry",
            },
            json={"expected_version": blocked["version"]},
        )
        assert response.status_code == 409
        assert response.json()["detail"] == ("real shadow execution is not configured")
        audit = client.get(
            f"/tickets/{ticket_id}/audit",
            headers=operator_headers(phase2_database),
        ).json()
        assert any(
            item["reason_code"] == "REAL_EXECUTION_NOT_CONFIGURED" for item in audit
        )


def test_one_transient_failure_does_not_block_the_batch(
    phase2_exec: tuple[DatabaseFixture, ExecutionPolicy],
    alerts: list[tuple[str, str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _policy = phase2_exec
    _install_fakes(monkeypatch, PerIssueSnapshotClient({5: 1}))
    with TestClient(create_app(database.settings, database.engine)) as client:
        tickets = {
            issue: _queue(client, database, issue, f"batch-{issue}")
            for issue in range(1, 11)
        }
        for _ in range(10):
            process_once(database.engine, database.settings, "batch-worker")
        states = {
            issue: _ticket(client, database, ticket_id)
            for issue, ticket_id in tickets.items()
        }
        assert states[5]["state"] == "queued"
        assert states[5]["reason_code"] == "TRANSIENT_RETRY_SCHEDULED"
        assert all(
            states[issue]["state"] == "shadow_completed"
            for issue in states
            if issue != 5
        )
        _release_backoff(database, tickets[5])
        assert process_once(database.engine, database.settings, "batch-worker")
        recovered = _ticket(client, database, tickets[5])
        assert recovered["state"] == "shadow_completed"
        assert alerts == []
