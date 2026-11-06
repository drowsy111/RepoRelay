from __future__ import annotations

import argparse
import base64
import difflib
import fnmatch
import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Self
from uuid import UUID, uuid4

from sqlalchemy import exists, func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from reporelay.adapters import (
    FakeModel,
    PermissionProvider,
    Planner,
    SimulationBlocked,
    SimulationFailed,
    SimulationPlan,
)
from reporelay.config import (
    PHASE1_PROFILE,
    PHASE2_PROFILE,
    ConfigurationError,
    Settings,
)
from reporelay.db import create_database_engine
from reporelay.domain import NormalizedEvent, TicketState
from reporelay.execution_policy import (
    ExecutionPolicy,
    RetryPolicy,
    retry_delay_seconds,
)
from reporelay.github_readonly import GitHubReadOnlyAuthorization
from reporelay.github_snapshot import GitHubSnapshotClient, SnapshotSourceError
from reporelay.model import (
    ChatCompletionsModel,
    ModelError,
    ModelOutputInvalid,
    ModelUnavailable,
)
from reporelay.models import (
    Assignment,
    AuditRecord,
    Evidence,
    Mandate,
    Operation,
    Ticket,
)
from reporelay.ops_alert import AlertError, emit_alert
from reporelay.policy import evaluate, evaluate_github
from reporelay.remote_sandbox import RemoteSandboxClient, RemoteSandboxError
from reporelay.router import permission_provider
from reporelay.snapshot import snapshot_contents
from reporelay.state import transition_ticket

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Lease:
    assignment_id: UUID
    ticket_id: UUID
    owner: str
    token: int
    repository_id: int
    issue_number: int


def _database_time(session: Session) -> datetime:
    result: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    return result


def claim_next(engine: Engine, settings: Settings, worker_id: str) -> Lease | None:
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", worker_id):
        raise ValueError("invalid worker ID")
    with Session(engine) as session, session.begin():
        assignment = session.execute(
            select(Assignment)
            .join(Ticket, Ticket.id == Assignment.ticket_id)
            .where(
                Assignment.state == "queued",
                Assignment.available_at <= func.clock_timestamp(),
                Ticket.execution_profile == settings.execution_profile,
                Ticket.source_id == settings.source_id,
            )
            .order_by(Assignment.created_at, Assignment.id)
            .with_for_update(skip_locked=True, of=Assignment)
            .limit(1)
        ).scalar_one_or_none()
        if assignment is None:
            return None
        ticket = session.execute(
            select(Ticket).where(Ticket.id == assignment.ticket_id).with_for_update()
        ).scalar_one()
        if (
            ticket.state != TicketState.QUEUED
            or ticket.run_number != assignment.run_number
        ):
            raise RuntimeError("queued assignment is inconsistent with its ticket")
        lease_expires_at = _database_time(session) + timedelta(
            seconds=settings.lease_seconds
        )
        transition_ticket(ticket, TicketState.RUNNING, None)
        ticket.lease_sequence += 1
        assignment.state = "running"
        assignment.lease_owner = worker_id
        assignment.lease_token = ticket.lease_sequence
        assignment.lease_expires_at = lease_expires_at
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action="claim_assignment",
                actor="worker",
                reason_code="LEASE_ACQUIRED",
            )
        )
        return Lease(
            assignment_id=assignment.id,
            ticket_id=ticket.id,
            owner=worker_id,
            token=assignment.lease_token,
            repository_id=ticket.repository_id,
            issue_number=ticket.issue_number,
        )


def renew_lease(engine: Engine, settings: Settings, lease: Lease) -> bool:
    with Session(engine) as session, session.begin():
        renewed = session.execute(
            update(Assignment)
            .where(
                Assignment.id == lease.assignment_id,
                Assignment.ticket_id == lease.ticket_id,
                Assignment.state == "running",
                Assignment.lease_owner == lease.owner,
                Assignment.lease_token == lease.token,
                Assignment.lease_expires_at > func.clock_timestamp(),
                exists(
                    select(Ticket.id).where(
                        Ticket.id == lease.ticket_id,
                        Ticket.state == TicketState.RUNNING,
                        Ticket.execution_profile == settings.execution_profile,
                        Ticket.source_id == settings.source_id,
                    )
                ),
            )
            .values(
                lease_expires_at=func.clock_timestamp()
                + timedelta(seconds=settings.lease_seconds)
            )
            .returning(Assignment.id)
        ).scalar_one_or_none()
        return renewed is not None


def _lock_valid_lease(
    session: Session, lease: Lease
) -> tuple[Assignment, Ticket] | None:
    assignment = session.execute(
        select(Assignment)
        .where(
            Assignment.id == lease.assignment_id,
            Assignment.ticket_id == lease.ticket_id,
            Assignment.state == "running",
            Assignment.lease_owner == lease.owner,
            Assignment.lease_token == lease.token,
            Assignment.lease_expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    ).scalar_one_or_none()
    if assignment is None:
        return None
    ticket = session.execute(
        select(Ticket).where(Ticket.id == lease.ticket_id).with_for_update()
    ).scalar_one()
    if (
        ticket.state != TicketState.RUNNING
        or ticket.run_number != assignment.run_number
        or assignment.lease_expires_at is None
        or assignment.lease_expires_at <= _database_time(session)
    ):
        return None
    return assignment, ticket


def complete_lease(engine: Engine, lease: Lease, plan: SimulationPlan) -> bool:
    if (
        plan.action_status != "planned"
        or plan.evidence_status != "not_run"
        or not re.fullmatch(r"[a-z_]{1,64}", plan.action)
        or not re.fullmatch(r"[a-z_]{1,64}", plan.evidence_kind)
    ):
        raise ValueError("invalid simulated plan")
    with Session(engine) as session, session.begin():
        locked = _lock_valid_lease(session, lease)
        if locked is None:
            logger.warning(
                "worker result rejected because its lease is no longer valid"
            )
            return False
        assignment, ticket = locked
        if ticket.execution_profile != PHASE1_PROFILE:
            logger.error("simulated completion rejected for a real shadow ticket")
            return False
        assignment.state = "succeeded"
        transition_ticket(ticket, TicketState.SHADOW_COMPLETED, "SIMULATION_COMPLETED")
        session.add(
            Operation(
                ticket_id=ticket.id,
                kind=plan.action,
                status=plan.action_status,
                simulation=True,
            )
        )
        session.add(
            Evidence(
                ticket_id=ticket.id,
                kind=plan.evidence_kind,
                status=plan.evidence_status,
                exit_code=None,
            )
        )
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action="complete_assignment",
                actor="worker",
                reason_code="SIMULATION_COMPLETED",
            )
        )
        return True


def fail_lease(engine: Engine, lease: Lease, target: TicketState, reason: str) -> bool:
    if target not in {TicketState.BLOCKED, TicketState.FAILED}:
        raise ValueError("invalid worker failure state")
    if not re.fullmatch(r"[A-Z0-9_]{1,64}", reason):
        raise ValueError("invalid worker failure reason")
    with Session(engine) as session, session.begin():
        locked = _lock_valid_lease(session, lease)
        if locked is None:
            logger.warning(
                "worker failure rejected because its lease is no longer valid"
            )
            return False
        assignment, ticket = locked
        assignment.state = target.value
        assignment.reason_code = reason
        transition_ticket(ticket, target, reason)
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action="fail_assignment",
                actor="worker",
                reason_code=reason,
            )
        )
        return True


def recover_expired_once(engine: Engine, settings: Settings) -> bool:
    recovered_ticket_id: str | None = None
    with Session(engine) as session, session.begin():
        assignment = session.execute(
            select(Assignment)
            .join(Ticket, Ticket.id == Assignment.ticket_id)
            .where(
                Assignment.state == "running",
                Assignment.lease_expires_at <= func.clock_timestamp(),
                Ticket.execution_profile == settings.execution_profile,
                Ticket.source_id == settings.source_id,
            )
            .order_by(Assignment.lease_expires_at, Assignment.id)
            .with_for_update(skip_locked=True, of=Assignment)
            .limit(1)
        ).scalar_one_or_none()
        if assignment is None:
            return False
        ticket = session.execute(
            select(Ticket).where(Ticket.id == assignment.ticket_id).with_for_update()
        ).scalar_one()
        if (
            ticket.state != TicketState.RUNNING
            or ticket.run_number != assignment.run_number
        ):
            raise RuntimeError("expired assignment is inconsistent with its ticket")
        now = _database_time(session)
        assignment.state = "expired"
        assignment.reason_code = "LEASE_EXPIRED"
        if settings.execution_profile == PHASE2_PROFILE:
            reason = (
                "EXECUTION_INTERRUPTED"
                if settings.execution_policy is not None
                else "REAL_EXECUTION_NOT_CONFIGURED"
            )
            transition_ticket(ticket, TicketState.BLOCKED, reason)
            recovered_ticket_id = str(ticket.id)
        elif assignment.attempt_number < settings.max_attempts:
            transition_ticket(ticket, TicketState.QUEUED, "LEASE_EXPIRED")
            session.flush()
            session.add(
                Assignment(
                    ticket_id=ticket.id,
                    run_number=ticket.run_number,
                    attempt_number=assignment.attempt_number + 1,
                    state="queued",
                    lease_token=0,
                    available_at=now
                    + timedelta(seconds=min(2 ** (assignment.attempt_number - 1), 30)),
                )
            )
            reason = "LEASE_REQUEUED"
        else:
            transition_ticket(ticket, TicketState.FAILED, "LEASE_ATTEMPTS_EXHAUSTED")
            reason = "LEASE_ATTEMPTS_EXHAUSTED"
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action="recover_assignment",
                actor="worker",
                reason_code=reason,
            )
        )
    if recovered_ticket_id is not None and settings.execution_policy is not None:
        try:
            RemoteSandboxClient(settings.execution_policy.sandbox).cleanup(
                recovered_ticket_id
            )
        except (RemoteSandboxError, OSError, ValueError):
            logger.warning("could not clean up the interrupted remote sandbox")
    return True


class _Heartbeat:
    def __init__(self, engine: Engine, settings: Settings, lease: Lease) -> None:
        self.engine = engine
        self.settings = settings
        self.lease = lease
        self.stopped = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._run, name="reporelay-heartbeat")

    def _run(self) -> None:
        stopped_normally = False
        try:
            while not self.stopped.wait(self.settings.heartbeat_seconds):
                try:
                    if not renew_lease(self.engine, self.settings, self.lease):
                        logger.warning("worker lease was lost")
                        return
                except SQLAlchemyError:
                    logger.error(
                        "worker heartbeat failed; refusing to publish a result"
                    )
                    return
            stopped_normally = True
        finally:
            if not stopped_normally:
                self.lost.set()

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stopped.set()
        self.thread.join()


class _ExecutionFailure(RuntimeError):
    def __init__(
        self,
        reason: str,
        target: TicketState = TicketState.BLOCKED,
        *,
        retryable: bool = False,
        retry_after_seconds: int = 0,
        upstream_reason: str | None = None,
        upstream_status: int | None = None,
        stage: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.target = target
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.upstream_reason = upstream_reason
        self.upstream_status = upstream_status
        self.stage = stage


_SNAPSHOT_PATH = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}")


def _assemble_files(files: dict[str, bytes], max_input_bytes: int) -> dict[str, str]:
    selected: dict[str, str] = {}
    total = 0
    for path in sorted(files):
        parts = path.split("/")
        if not _SNAPSHOT_PATH.fullmatch(path) or any(
            part in {"", ".", ".."} for part in parts
        ):
            continue
        try:
            text = files[path].decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            continue
        size = len(files[path])
        if size > max_input_bytes or total + size > max_input_bytes:
            continue
        selected[path] = text
        total += size
    if not selected:
        raise _ExecutionFailure("MODEL_INPUT_EMPTY")
    return selected


def _tree_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        content = files[path]
        digest.update(
            f"{path}\0{len(content)}\0{hashlib.sha256(content).hexdigest()}\n".encode()
        )
    return digest.hexdigest()


def _patch_allowed(policy: ExecutionPolicy, path: str) -> None:
    parts = path.split("/")
    if not _SNAPSHOT_PATH.fullmatch(path) or any(
        part in {"", ".", ".."} for part in parts
    ):
        raise _ExecutionFailure("MODEL_PATCH_PATH_DENIED")
    if not any(
        fnmatch.fnmatchcase(path, pattern) for pattern in policy.allowed_write_paths
    ):
        raise _ExecutionFailure("MODEL_PATCH_PATH_DENIED")
    if any(
        fnmatch.fnmatchcase(path, pattern) for pattern in policy.forbidden_write_paths
    ):
        raise _ExecutionFailure("MODEL_PATCH_PATH_DENIED")


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _output_excerpt(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value[-4096:]


def _json_safe(value: Any) -> Any:
    """Replace NUL characters that PostgreSQL JSONB cannot store."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _log_fields(result: dict[str, Any]) -> tuple[str | None, int | None]:
    digest = result.get("output_sha256")
    size = result.get("output_size")
    if (
        isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest)
        and type(size) is int
        and size >= 0
    ):
        return digest, size
    output = result.get("output")
    if not isinstance(output, str):
        return None, None
    encoded = output.encode("utf-8", "replace")
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def _sandbox_evidence(
    ticket_id: UUID,
    kind: str,
    result: dict[str, Any],
    *,
    base_sha: str,
    tree_digest: str | None,
    candidate: bool,
    detail: dict[str, Any],
    candidate_patch: dict[str, str] | None = None,
) -> Evidence:
    exit_code = result.get("exit_code")
    timed_out = result.get("timed_out") is True
    if type(exit_code) is not int or timed_out:
        exit_code = None
    if timed_out:
        status = "timeout"
    elif exit_code is None:
        status = "error"
    elif exit_code == 0:
        status = "passed"
    elif kind == "baseline_reproduction":
        status = "failed_as_expected"
    else:
        status = "failed"
    inspect = result.get("inspect")
    inspect_value = inspect if isinstance(inspect, dict) else {}
    log_sha256, log_size = _log_fields(result)
    output = result.get("output")
    return Evidence(
        ticket_id=ticket_id,
        kind=kind,
        status=status,
        exit_code=exit_code,
        base_sha=base_sha,
        candidate_tree_digest=tree_digest if candidate else None,
        command=_json_safe({"argv": detail.pop("argv", []), "cwd": "/workspace"}),
        started_at=_timestamp(inspect_value.get("StartedAt")),
        finished_at=_timestamp(inspect_value.get("FinishedAt")),
        log_sha256=log_sha256,
        log_size=log_size,
        resource_usage=_json_safe(
            {
                "limits": detail.pop("limits", {}),
                "inspect": inspect_value,
            }
        ),
        detail=_json_safe(
            {
                **detail,
                "timed_out": timed_out,
                "output_limited": result.get("output_limited") is True,
                "output_excerpt": _output_excerpt(output),
                "tree_digest": tree_digest,
            }
        ),
        candidate_patch=(
            _json_safe(candidate_patch) if candidate_patch is not None else None
        ),
    )


def _failure_evidence(
    ticket_id: UUID,
    failure: _ExecutionFailure,
    base_sha: str | None,
    policy: ExecutionPolicy,
    *,
    attempt: int,
    next_attempt: int | None = None,
    delay_seconds: int | None = None,
    exhausted: bool = False,
) -> Evidence:
    return Evidence(
        ticket_id=ticket_id,
        kind="execution_error",
        status="error",
        exit_code=None,
        base_sha=base_sha,
        command={"argv": list(policy.test_command), "cwd": "/workspace"},
        detail=_json_safe(
            {
                "reason": failure.reason,
                "stage": failure.stage,
                "retryable": failure.retryable,
                "attempt": attempt,
                "next_attempt": next_attempt,
                "delay_seconds": delay_seconds,
                "upstream_reason": failure.upstream_reason,
                "upstream_status": failure.upstream_status,
                "retry_after_seconds": failure.retry_after_seconds,
                "exhausted": exhausted,
            }
        ),
    )


@dataclass(frozen=True)
class _FinalizeResult:
    applied: bool
    reason: str | None = None
    retry_scheduled: bool = False
    retry_exhausted: bool = False
    retry_delay_exceeded: bool = False
    sandbox_outcome_unknown: bool = False
    attempt: int | None = None
    next_attempt: int | None = None
    delay_seconds: int | None = None


def _reason_code(value: str, *, prefix: str = "", suffix: str = "") -> str:
    if not re.fullmatch(r"[A-Z0-9_]{1,64}", value):
        raise ValueError("invalid execution reason code")
    if len(prefix) + len(suffix) > 64:
        raise ValueError("execution reason decoration is too long")
    return f"{prefix}{value[: 64 - len(prefix) - len(suffix)]}{suffix}"


def _emit_terminal_alert(
    lease: Lease,
    policy: ExecutionPolicy,
    failure: _ExecutionFailure,
    result: _FinalizeResult,
) -> None:
    details: dict[str, Any] = {
        "ticket_id": str(lease.ticket_id),
        "reason": result.reason,
        "failure_reason": failure.reason,
        "attempt": result.attempt,
        "max_attempts": policy.retry.max_attempts,
        "next_attempt": result.next_attempt,
        "delay_seconds": result.delay_seconds,
        "upstream_reason": failure.upstream_reason,
        "upstream_status": failure.upstream_status,
    }
    alerts: list[tuple[str, str]] = []
    if result.retry_exhausted:
        alerts.append(
            (
                "TRANSIENT_RETRY_EXHAUSTED",
                f"Ticket {lease.ticket_id} exhausted transient retries",
            )
        )
    if result.retry_delay_exceeded:
        alerts.append(
            (
                "TRANSIENT_RETRY_SCHEDULE_EXCEEDED",
                f"Ticket {lease.ticket_id} could not schedule a bounded retry",
            )
        )
    if result.sandbox_outcome_unknown:
        alerts.append(
            (
                "SANDBOX_OUTCOME_UNKNOWN",
                f"Ticket {lease.ticket_id} has an unknown sandbox outcome",
            )
        )
    for kind, message in alerts:
        try:
            emit_alert(kind, message, severity="error", details=details)
        except (AlertError, OSError, ValueError):
            logger.exception("could not emit operations alert %s", kind)


def _finalize_real_failure(
    engine: Engine,
    lease: Lease,
    policy: ExecutionPolicy,
    failure: _ExecutionFailure,
    *,
    base_sha: str | None,
) -> _FinalizeResult:
    retry: RetryPolicy = policy.retry
    with Session(engine) as session, session.begin():
        locked = _lock_valid_lease(session, lease)
        if locked is None:
            logger.warning(
                "real shadow failure rejected because its lease is no longer valid"
            )
            return _FinalizeResult(applied=False)
        assignment, ticket = locked
        if ticket.execution_profile != PHASE2_PROFILE:
            logger.error("real shadow failure rejected for a simulated ticket")
            return _FinalizeResult(applied=False)
        ticket.base_sha = base_sha
        attempt = assignment.attempt_number
        retryable = (
            failure.target == TicketState.BLOCKED
            and failure.retryable
            and retry.max_attempts > 1
        )
        if not retryable:
            reason = _reason_code(failure.reason)
            assignment.state = failure.target.value
            assignment.reason_code = reason
            transition_ticket(ticket, failure.target, reason)
            session.add(
                _failure_evidence(
                    ticket.id,
                    failure,
                    base_sha,
                    policy,
                    attempt=attempt,
                )
            )
            session.add(
                AuditRecord(
                    ticket_id=ticket.id,
                    action="fail_real_assignment",
                    actor="worker",
                    reason_code=reason,
                )
            )
            return _FinalizeResult(
                applied=True,
                reason=reason,
                sandbox_outcome_unknown=failure.reason == "SANDBOX_OUTCOME_UNKNOWN",
                attempt=attempt,
            )
        if attempt >= retry.max_attempts:
            reason = _reason_code(failure.reason, suffix="_EXHAUSTED")
            assignment.state = "blocked"
            assignment.reason_code = reason
            transition_ticket(ticket, TicketState.BLOCKED, reason)
            session.add(
                _failure_evidence(
                    ticket.id,
                    failure,
                    base_sha,
                    policy,
                    attempt=attempt,
                    exhausted=True,
                )
            )
            session.add(
                AuditRecord(
                    ticket_id=ticket.id,
                    action="exhaust_transient_retry",
                    actor="worker",
                    reason_code=reason,
                )
            )
            return _FinalizeResult(
                applied=True,
                reason=reason,
                retry_exhausted=True,
                attempt=attempt,
            )
        delay = retry_delay_seconds(retry, attempt, failure.retry_after_seconds)
        if delay is None:
            reason = "RETRY_DELAY_EXCEEDS_LIMIT"
            assignment.state = "blocked"
            assignment.reason_code = reason
            transition_ticket(ticket, TicketState.BLOCKED, reason)
            session.add(
                _failure_evidence(
                    ticket.id,
                    failure,
                    base_sha,
                    policy,
                    attempt=attempt,
                    exhausted=True,
                )
            )
            session.add(
                AuditRecord(
                    ticket_id=ticket.id,
                    action="exhaust_transient_retry",
                    actor="worker",
                    reason_code=reason,
                )
            )
            return _FinalizeResult(
                applied=True,
                reason=reason,
                retry_delay_exceeded=True,
                attempt=attempt,
            )
        assignment.state = "failed"
        assignment.reason_code = _reason_code(failure.reason, prefix="RETRY_")
        transition_ticket(ticket, TicketState.QUEUED, "TRANSIENT_RETRY_SCHEDULED")
        now = _database_time(session)
        session.flush()
        session.add(
            Assignment(
                ticket_id=ticket.id,
                run_number=ticket.run_number,
                attempt_number=attempt + 1,
                state="queued",
                lease_token=0,
                available_at=now + timedelta(seconds=delay),
            )
        )
        session.add(
            _failure_evidence(
                ticket.id,
                failure,
                base_sha,
                policy,
                attempt=attempt,
                next_attempt=attempt + 1,
                delay_seconds=delay,
            )
        )
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action="schedule_transient_retry",
                actor="worker",
                reason_code=failure.reason,
            )
        )
        return _FinalizeResult(
            applied=True,
            reason="TRANSIENT_RETRY_SCHEDULED",
            retry_scheduled=True,
            attempt=attempt,
            next_attempt=attempt + 1,
            delay_seconds=delay,
        )


def _execute_with_cancel(
    client: RemoteSandboxClient,
    task: dict[str, Any],
    heartbeat: _Heartbeat,
    timeout: float,
) -> dict[str, Any]:
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(1):
            if heartbeat.lost.is_set():
                try:
                    client.cancel(str(task["task_id"]))
                except (RemoteSandboxError, OSError, ValueError):
                    logger.warning("could not cancel the remote sandbox task")
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        return client.execute(task, timeout=timeout)
    finally:
        stop.set()
        watcher.join(timeout=2)


def _interpret_sandbox_result(
    lease: Lease,
    policy: ExecutionPolicy,
    base_sha: str,
    files: dict[str, bytes],
    patch_path: str,
    patch_content: str,
    patch_raw: str,
    patch_sha: str,
    diff: str,
    result: dict[str, Any],
    *,
    model_usage: dict[str, int] | None = None,
    refactor: bool = False,
) -> tuple[TicketState, str, str, list[Evidence], bool]:
    if result.get("cancelled") is True:
        raise _ExecutionFailure("EXECUTION_CANCELLED", target=TicketState.FAILED)
    baseline = result.get("baseline")
    candidate = result.get("candidate")
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        raise _ExecutionFailure("SANDBOX_RESPONSE_INVALID")
    baseline_timed_out = baseline.get("timed_out") is True
    candidate_timed_out = candidate.get("timed_out") is True
    if candidate_timed_out:
        raise _ExecutionFailure("SANDBOX_TIMEOUT")
    baseline_exit = baseline.get("exit_code")
    candidate_exit = candidate.get("exit_code")
    if type(candidate_exit) is not int or (
        not baseline_timed_out and type(baseline_exit) is not int
    ):
        raise _ExecutionFailure("SANDBOX_ERROR")
    expected_baseline = _tree_digest(files)
    expected_files = dict(files)
    expected_files[patch_path] = patch_content.encode("utf-8")
    expected_candidate = _tree_digest(expected_files)
    baseline_digest = result.get("baseline_tree_digest")
    candidate_digest = result.get("candidate_tree_digest")
    if baseline_digest != expected_baseline:
        raise _ExecutionFailure("BASELINE_TREE_MISMATCH")
    if candidate_digest != expected_candidate:
        raise _ExecutionFailure("CANDIDATE_TREE_MISMATCH")
    candidate_files = result.get("candidate_files")
    if not isinstance(candidate_files, list):
        raise _ExecutionFailure("SANDBOX_RESPONSE_INVALID")
    patch_hash = hashlib.sha256(patch_content.encode("utf-8")).hexdigest()
    if not any(
        isinstance(item, dict)
        and item.get("path") == patch_path
        and item.get("sha256") == patch_hash
        for item in candidate_files
    ):
        raise _ExecutionFailure("CANDIDATE_TREE_MISMATCH")
    limits = {
        "timeout_seconds": policy.sandbox.timeout_seconds,
        "memory_mb": policy.sandbox.memory_mb,
        "disk_mb": policy.sandbox.disk_mb,
        "pids": policy.sandbox.pids,
        "cpus": policy.sandbox.cpus,
        "output_bytes": policy.sandbox.output_bytes,
    }
    baseline_evidence = _sandbox_evidence(
        lease.ticket_id,
        "baseline_reproduction",
        baseline,
        base_sha=base_sha,
        tree_digest=expected_baseline,
        candidate=False,
        detail={
            "argv": list(policy.test_command),
            "limits": limits,
            "mode": "refactor" if refactor else "fix",
        },
    )
    candidate_evidence = _sandbox_evidence(
        lease.ticket_id,
        "candidate_test",
        candidate,
        base_sha=base_sha,
        tree_digest=expected_candidate,
        candidate=True,
        detail={
            "argv": list(policy.test_command),
            "limits": limits,
            "mode": "refactor" if refactor else "fix",
            "model": policy.model.name,
            "model_usage": model_usage
            or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "patch_path": patch_path,
            "patch_sha256": patch_sha,
            "diff_excerpt": diff[:8192],
            "raw_output_excerpt": patch_raw[:2048],
            "baseline_timed_out": baseline_timed_out,
        },
        candidate_patch={"path": patch_path, "content": patch_content},
    )
    if refactor:
        if baseline_timed_out or baseline_exit != 0:
            return (
                TicketState.FAILED,
                "REFACTOR_BASELINE_FAILED",
                "refactor_baseline_failed",
                [baseline_evidence, candidate_evidence],
                False,
            )
        if candidate_exit != 0:
            return (
                TicketState.FAILED,
                "REFACTOR_CANDIDATE_FAILED",
                "refactor_candidate_failed",
                [baseline_evidence, candidate_evidence],
                False,
            )
        return (
            TicketState.SHADOW_COMPLETED,
            "REFACTOR_NEEDS_HUMAN_REVIEW",
            "refactor_needs_human_review",
            [baseline_evidence, candidate_evidence],
            True,
        )
    if not baseline_timed_out and baseline_exit == 0:
        return (
            TicketState.SHADOW_COMPLETED,
            "NOT_REPRODUCED",
            "not_reproduced",
            [baseline_evidence, candidate_evidence],
            False,
        )
    if candidate_exit == 0:
        return (
            TicketState.SHADOW_COMPLETED,
            "CANDIDATE_NEEDS_HUMAN_REVIEW",
            "candidate_needs_human_review",
            [baseline_evidence, candidate_evidence],
            True,
        )
    return (
        TicketState.FAILED,
        "CANDIDATE_TEST_FAILED",
        "candidate_test_failed",
        [baseline_evidence, candidate_evidence],
        False,
    )


def _finalize_real_lease(
    engine: Engine,
    lease: Lease,
    *,
    target: TicketState,
    reason: str,
    result: str | None,
    base_sha: str | None,
    evidence: list[Evidence],
    operation: bool,
) -> bool:
    with Session(engine) as session, session.begin():
        locked = _lock_valid_lease(session, lease)
        if locked is None:
            logger.warning(
                "real shadow result rejected because its lease is no longer valid"
            )
            return False
        assignment, ticket = locked
        if ticket.execution_profile != PHASE2_PROFILE:
            logger.error("real shadow completion rejected for a simulated ticket")
            return False
        ticket.base_sha = base_sha
        ticket.result = result
        assignment.state = (
            "succeeded" if target == TicketState.SHADOW_COMPLETED else target.value
        )
        assignment.reason_code = reason
        transition_ticket(ticket, target, reason)
        for item in evidence:
            session.add(item)
        if operation:
            session.add(
                Operation(
                    ticket_id=ticket.id,
                    kind="create_pull_request",
                    status="planned",
                    simulation=False,
                )
            )
        session.add(
            AuditRecord(
                ticket_id=ticket.id,
                action=(
                    "complete_real_assignment"
                    if target == TicketState.SHADOW_COMPLETED
                    else "fail_real_assignment"
                ),
                actor="worker",
                reason_code=reason,
            )
        )
        return True


def _process_real_shadow(
    engine: Engine,
    settings: Settings,
    lease: Lease,
    policy: ExecutionPolicy,
) -> bool:
    with Session(engine) as session:
        mandate = session.get_one(Mandate, lease.ticket_id)
        normalized = NormalizedEvent.from_snapshot(mandate.snapshot)
    refactor = normalized.label == settings.refactor_trigger_label
    failure: _ExecutionFailure | None = None
    target = TicketState.BLOCKED
    reason = "EXECUTION_ERROR"
    result: str | None = None
    evidence: list[Evidence] = []
    operation = False
    base_sha: str | None = None
    with _Heartbeat(engine, settings, lease) as heartbeat:
        try:
            decision = evaluate_github(
                normalized,
                settings,
                GitHubReadOnlyAuthorization(settings),
            )
            if decision.outcome != "accepted":
                if decision.outcome == "blocked":
                    raise _ExecutionFailure(
                        "PERMISSION_UNAVAILABLE",
                        retryable=decision.retryable,
                        retry_after_seconds=decision.retry_after_seconds,
                        upstream_reason=decision.reason,
                        stage="github_authorization",
                    )
                raise _ExecutionFailure(
                    "CURRENT_POLICY_DENIED",
                    upstream_reason=decision.reason,
                    stage="github_authorization",
                )
            snapshot_client = GitHubSnapshotClient(settings)
            base_sha = snapshot_client.resolve_base_sha(policy.base_branch)
            snapshot = snapshot_client.fetch_snapshot(base_sha, policy.snapshot_limits)
            files = snapshot_contents(snapshot, policy.snapshot_limits)
            issue_text = snapshot_client.fetch_issue_text(lease.issue_number)
            model_files = _assemble_files(files, policy.model.max_input_bytes)
            model = ChatCompletionsModel(
                policy.model.base_url,
                policy.model.name,
                timeout=float(policy.model.timeout_seconds),
                max_tokens=policy.model.max_tokens,
                api_key=settings.model_api_key,
                thinking=(False if settings.model_backend == "deepseek" else None),
            )
            patch = model.propose_patch(issue_text, model_files)
            if heartbeat.lost.is_set():
                logger.warning("model result discarded after heartbeat failure")
                return True
            _patch_allowed(policy, patch.path)
            original_bytes = files.get(patch.path)
            if original_bytes is None:
                raise _ExecutionFailure("MODEL_PATCH_PATH_MISSING")
            try:
                original = original_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _ExecutionFailure("MODEL_PATCH_PATH_UNUSABLE") from exc
            diff = "".join(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    patch.content.splitlines(keepends=True),
                    fromfile=f"a/{patch.path}",
                    tofile=f"b/{patch.path}",
                )
            )
            if not diff.strip():
                raise _ExecutionFailure("MODEL_PATCH_EMPTY")
            patch_sha = hashlib.sha256(diff.encode("utf-8")).hexdigest()
            task = {
                "task_id": str(lease.ticket_id),
                "snapshot_b64": base64.b64encode(snapshot).decode("ascii"),
                "patch": {"path": patch.path, "content": patch.content},
                "test_command": list(policy.test_command),
                "limits": {
                    "timeout_seconds": policy.sandbox.timeout_seconds,
                    "memory_mb": policy.sandbox.memory_mb,
                    "disk_mb": policy.sandbox.disk_mb,
                    "pids": policy.sandbox.pids,
                    "cpus": policy.sandbox.cpus,
                    "output_bytes": policy.sandbox.output_bytes,
                },
                "allowed_write_paths": list(policy.allowed_write_paths),
                "forbidden_write_paths": list(policy.forbidden_write_paths),
            }
            client = RemoteSandboxClient(policy.sandbox)
            sandbox_result = _execute_with_cancel(
                client,
                task,
                heartbeat,
                float(policy.sandbox.timeout_seconds) * 2 + 60,
            )
            if heartbeat.lost.is_set():
                logger.warning("real shadow result discarded after heartbeat failure")
                return True
            target, reason, result, evidence, operation = _interpret_sandbox_result(
                lease,
                policy,
                base_sha,
                files,
                patch.path,
                patch.content,
                patch.raw_output,
                patch_sha,
                diff,
                sandbox_result,
                model_usage={
                    "prompt_tokens": patch.usage.prompt_tokens,
                    "completion_tokens": patch.usage.completion_tokens,
                    "total_tokens": patch.usage.total_tokens,
                },
                refactor=refactor,
            )
        except _ExecutionFailure as exc:
            failure = exc
        except SnapshotSourceError as exc:
            failure = _ExecutionFailure(
                "SNAPSHOT_UNAVAILABLE",
                retryable=exc.retryable,
                retry_after_seconds=exc.retry_after_seconds,
                upstream_reason=exc.reason,
                upstream_status=exc.upstream_status,
                stage="snapshot",
            )
        except ModelUnavailable as exc:
            failure = _ExecutionFailure(
                "MODEL_UNAVAILABLE",
                upstream_reason="MODEL_ENDPOINT_UNAVAILABLE",
                stage="model",
            )
            logger.warning("model endpoint is unavailable: %s", exc)
        except ModelOutputInvalid as exc:
            failure = _ExecutionFailure(
                "MODEL_OUTPUT_INVALID",
                upstream_reason="MODEL_OUTPUT_INVALID",
                stage="model",
            )
            logger.warning("model output is invalid: %s", exc)
        except ModelError as exc:
            failure = _ExecutionFailure(
                "MODEL_OUTPUT_INVALID",
                upstream_reason="MODEL_ERROR",
                stage="model",
            )
            logger.warning("model call failed: %s", exc)
        except RemoteSandboxError as exc:
            if heartbeat.lost.is_set():
                return True
            if exc.outcome_unknown:
                failure = _ExecutionFailure(
                    "SANDBOX_OUTCOME_UNKNOWN",
                    retryable=False,
                    upstream_reason=exc.reason,
                    upstream_status=exc.upstream_status,
                    stage="sandbox",
                )
            else:
                failure = _ExecutionFailure(
                    "SANDBOX_UNAVAILABLE",
                    retryable=False,
                    upstream_reason=exc.reason,
                    upstream_status=exc.upstream_status,
                    stage="sandbox",
                )
        except (OSError, ValueError, KeyError, TypeError):
            logger.exception("real shadow execution failed")
            failure = _ExecutionFailure("EXECUTION_ERROR")
    if heartbeat.lost.is_set():
        logger.warning("real shadow result discarded after heartbeat failure")
        return True
    if failure is not None:
        finalized = _finalize_real_failure(
            engine, lease, policy, failure, base_sha=base_sha
        )
        if finalized.applied:
            _emit_terminal_alert(lease, policy, failure, finalized)
        return finalized.applied
    return _finalize_real_lease(
        engine,
        lease,
        target=target,
        reason=reason,
        result=result,
        base_sha=base_sha,
        evidence=evidence,
        operation=operation,
    )


def process_once(
    engine: Engine,
    settings: Settings,
    worker_id: str,
    model: Planner | None = None,
    permissions: PermissionProvider | None = None,
) -> bool:
    lease = claim_next(engine, settings, worker_id)
    if lease is None:
        return False
    if settings.execution_profile == PHASE2_PROFILE:
        policy = settings.execution_policy
        if settings.model_backend == "disabled" or policy is None:
            fail_lease(
                engine, lease, TicketState.BLOCKED, "REAL_EXECUTION_NOT_CONFIGURED"
            )
            return True
        return _process_real_shadow(engine, settings, lease, policy)
    planner = model if model is not None else FakeModel()
    provider = permissions if permissions is not None else permission_provider(settings)
    target: TicketState | None = None
    reason: str | None = None
    plan: SimulationPlan | None = None
    with _Heartbeat(engine, settings, lease) as heartbeat:
        with Session(engine) as session:
            mandate = session.get_one(Mandate, lease.ticket_id)
            decision = evaluate(
                NormalizedEvent.from_snapshot(mandate.snapshot), settings, provider
            )
        if decision.outcome != "accepted":
            target = TicketState.BLOCKED
            reason = (
                "PERMISSION_UNAVAILABLE"
                if decision.reason == "PERMISSION_UNAVAILABLE"
                else "CURRENT_POLICY_DENIED"
            )
        else:
            try:
                plan = planner.plan(lease.repository_id, lease.issue_number)
            except SimulationBlocked:
                target, reason = TicketState.BLOCKED, "SIMULATION_BLOCKED"
            except SimulationFailed:
                target, reason = TicketState.FAILED, "SIMULATION_FAILED"
    if heartbeat.lost.is_set():
        logger.warning("simulation result discarded after heartbeat failure")
        return True
    if target is not None and reason is not None:
        fail_lease(engine, lease, target, reason)
    elif plan is not None:
        complete_lease(engine, lease, plan)
    else:
        raise RuntimeError("simulation produced neither a result nor a failure")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Process shadow assignments; real execution requires a policy"
    )
    parser.add_argument(
        "--once", action="store_true", help="recover and process at most one task"
    )
    args = parser.parse_args()
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        logger.error("invalid configuration: %s", exc)
        raise SystemExit(2) from exc
    engine = create_database_engine(settings.database)
    worker_id = f"worker-{uuid4().hex}"
    try:
        while True:
            recovered = recover_expired_once(engine, settings)
            processed = process_once(engine, settings, worker_id)
            if args.once:
                return
            if not recovered and not processed:
                time.sleep(1)
    except SQLAlchemyError as exc:
        logger.exception("database operation failed; worker stopped")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        return
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
