"""Controlled phase-three publisher: gate, branch/commit/PR creation, ledger."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from reporelay.config import (
    PHASE2_PROFILE,
    ConfigurationError,
    Settings,
    read_github_installation_token,
)
from reporelay.db import create_database_engine
from reporelay.domain import NormalizedEvent, TicketState
from reporelay.github_readonly import GitHubReadOnlyAuthorization
from reporelay.github_write import (
    GitHubWriteClient,
    GitHubWriteError,
    GitHubWriteUnavailable,
)
from reporelay.models import (
    AuditRecord,
    Evidence,
    Mandate,
    Operation,
    Subscription,
    Ticket,
)
from reporelay.policy import evaluate_github
from reporelay.publisher_token import (
    PublisherTokenError,
    ensure_publisher_token,
    publisher_token_config_from_env,
)
from reporelay.state import transition_ticket

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_PATH = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_GLOB = re.compile(r"[A-Za-z0-9*?._/-]{1,200}")


class PublisherPolicy:
    def __init__(
        self,
        *,
        owner: str,
        repository: str,
        repository_id: int,
        base_branch: str = "main",
        allowed_paths: Sequence[str] = ("calc.py",),
        forbidden_paths: Sequence[str] = (
            ".github/**",
            "test_calc.py",
            "README.md",
            "pyproject.toml",
            "uv.lock",
        ),
        max_patch_bytes: int = 64 * 1024,
        branch_prefix: str = "reporelay/fix-issue-",
        reviewers: Sequence[str] = ("drowsy111",),
    ) -> None:
        if not _OWNER.fullmatch(owner) or not _REPOSITORY.fullmatch(repository):
            raise ValueError("publisher repository identity is invalid")
        if type(repository_id) is not int or repository_id <= 0:
            raise ValueError("publisher repository ID is invalid")
        if not _valid_branch(base_branch):
            raise ValueError("publisher base branch is invalid")
        if not allowed_paths or not 1 <= len(allowed_paths) <= 64:
            raise ValueError("publisher allowed paths are invalid")
        for pattern in (*allowed_paths, *forbidden_paths):
            if (
                not _GLOB.fullmatch(pattern)
                or pattern.startswith("/")
                or ".." in pattern.split("/")
            ):
                raise ValueError("publisher path pattern is invalid")
        if not 1 <= max_patch_bytes <= 256 * 1024:
            raise ValueError("publisher patch limit is invalid")
        if not _BRANCH.fullmatch(branch_prefix) or not branch_prefix:
            raise ValueError("publisher branch prefix is invalid")
        if not all(
            isinstance(reviewer, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", reviewer)
            for reviewer in reviewers
        ):
            raise ValueError("publisher reviewers are invalid")
        self.owner = owner
        self.repository = repository
        self.repository_id = repository_id
        self.base_branch = base_branch
        self.allowed_paths = tuple(allowed_paths)
        self.forbidden_paths = tuple(forbidden_paths)
        self.max_patch_bytes = max_patch_bytes
        self.branch_prefix = branch_prefix
        self.reviewers = tuple(reviewers)

    def branch_for(self, issue_number: int, idempotency_key: str) -> str:
        if type(issue_number) is not int or issue_number <= 0:
            raise ValueError("issue number is invalid")
        key = re.sub(r"[^0-9a-zA-Z]", "", idempotency_key)
        if len(key) < 8:
            raise ValueError("idempotency key is too short")
        branch = f"{self.branch_prefix}{issue_number}-{key[:8]}"
        if not _valid_branch(branch):
            raise ValueError("publisher branch is invalid")
        return branch

    def title_for(self, issue_number: int, *, refactor: bool = False) -> str:
        action = "Refactor" if refactor else "Fix"
        return f"[RepoRelay] {action} issue #{issue_number}"

    def body_for(
        self,
        *,
        issue_number: int,
        base_sha: str,
        patch_path: str,
        baseline_exit: int | None,
        candidate_exit: int,
        candidate_tree_digest: str,
        refactor: bool = False,
        baseline_timeout: bool = False,
    ) -> str:
        reviewers = ", ".join(self.reviewers) if self.reviewers else "repo maintainer"
        if baseline_timeout:
            baseline_note = "timed out (reproduced)"
            baseline_display = "timeout"
        else:
            baseline_note = "passed" if refactor else "failed as expected"
            baseline_display = str(baseline_exit)
        mode_line = (
            "- Validation mode: `refactor` (baseline and candidate tests passed)\n"
            if refactor
            else ""
        )
        return (
            "This pull request was prepared by RepoRelay's controlled publisher.\n\n"
            f"- Issue: #{issue_number}\n"
            f"- Base commit: `{base_sha}`\n"
            f"- Changed path: `{patch_path}`\n"
            f"{mode_line}"
            f"- Baseline test exit code: `{baseline_display}` ({baseline_note})\n"
            f"- Candidate test exit code: `{candidate_exit}` (passed)\n"
            f"- Candidate file-tree digest: `{candidate_tree_digest}`\n\n"
            f"Requested reviewer: {reviewers}.\n\n"
            "Human review and merge are required. RepoRelay did not merge this "
            "pull request and does not auto-merge."
        )


@dataclass(frozen=True)
class PublishDecision:
    allowed: bool
    reason: str
    ticket_id: UUID | None = None
    issue_number: int = 0
    base_sha: str = ""
    branch: str = ""
    title: str = ""
    body: str = ""
    patch_path: str = ""
    patch_content: str = ""
    patch_sha256: str = ""
    input_digest: str = ""
    candidate_tree_digest: str = ""
    baseline_exit: int | None = 1
    candidate_exit: int = 0


@dataclass(frozen=True)
class PublishResult:
    status: str
    reason: str
    ticket_id: UUID
    pr_number: int | None = None
    branch: str | None = None
    commit_sha: str | None = None


class WriteClient(Protocol):
    def find_pull_request(self, head: str, base: str) -> dict[str, Any] | None: ...

    def get_commit(self, sha: str) -> dict[str, Any]: ...

    def get_branch(self, branch: str) -> str | None: ...

    def create_blob(self, content: bytes) -> str: ...

    def create_tree(self, base_tree: str, entries: list[dict[str, str]]) -> str: ...

    def create_commit(self, message: str, tree: str, parents: list[str]) -> str: ...

    def create_ref(self, branch: str, sha: str) -> dict[str, Any]: ...

    def create_pull_request(
        self, title: str, head: str, base: str, body: str
    ) -> dict[str, Any]: ...


class _PublishConflict(RuntimeError):
    pass


class PublishGate:
    def __init__(self, policy: PublisherPolicy) -> None:
        self.policy = policy

    def check(
        self,
        ticket: Ticket,
        evidence: Sequence[Evidence],
        *,
        has_subscription: bool,
    ) -> PublishDecision:
        def deny(reason: str) -> PublishDecision:
            return PublishDecision(False, reason)

        if ticket.execution_profile != PHASE2_PROFILE:
            return deny("NOT_PHASE2_PROFILE")
        if ticket.state != TicketState.SHADOW_COMPLETED.value:
            return deny("NOT_SHADOW_COMPLETED")
        refactor = ticket.result == "refactor_needs_human_review"
        if ticket.result not in {
            "candidate_needs_human_review",
            "refactor_needs_human_review",
        }:
            return deny("RESULT_NOT_CANDIDATE")
        if ticket.repository_id != self.policy.repository_id:
            return deny("REPOSITORY_MISMATCH")
        if has_subscription:
            return deny("PR_ALREADY_EXISTS")
        base_sha = ticket.base_sha
        if not isinstance(base_sha, str) or not _SHA.fullmatch(base_sha):
            return deny("BASE_SHA_INVALID")
        baseline = _latest(evidence, "baseline_reproduction")
        candidate = _latest(evidence, "candidate_test")
        if baseline is None:
            return deny("BASELINE_EVIDENCE_MISSING")
        baseline_detail = baseline.detail if isinstance(baseline.detail, dict) else {}
        baseline_timeout = (
            not refactor
            and baseline.status == "timeout"
            and baseline.exit_code is None
            and baseline_detail.get("timed_out") is True
        )
        if refactor:
            if (
                baseline.status != "passed"
                or type(baseline.exit_code) is not int
                or baseline.exit_code != 0
            ):
                return deny("REFACTOR_BASELINE_NOT_PASSED")
        elif baseline_timeout:
            pass
        elif (
            baseline.status != "failed_as_expected"
            or type(baseline.exit_code) is not int
            or baseline.exit_code == 0
        ):
            return deny("BASELINE_NOT_REPRODUCED")
        if baseline.base_sha != base_sha:
            return deny("BASELINE_BASE_MISMATCH")
        if candidate is None:
            return deny("CANDIDATE_EVIDENCE_MISSING")
        if candidate.status != "passed" or candidate.exit_code != 0:
            return deny("CANDIDATE_NOT_PASSED")
        if candidate.base_sha != base_sha:
            return deny("CANDIDATE_BASE_MISMATCH")
        tree_digest = candidate.candidate_tree_digest
        if not isinstance(tree_digest, str) or not _HEX64.fullmatch(tree_digest):
            return deny("CANDIDATE_TREE_MISSING")
        baseline_tree = baseline_detail.get("tree_digest")
        if not isinstance(baseline_tree, str) or not _HEX64.fullmatch(baseline_tree):
            return deny("BASELINE_TREE_MISSING")
        if baseline_tree == tree_digest:
            return deny("CANDIDATE_TREE_UNCHANGED")
        patch = candidate.candidate_patch
        if not isinstance(patch, dict):
            return deny("CANDIDATE_PATCH_MISSING")
        path = patch.get("path")
        content = patch.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            return deny("CANDIDATE_PATCH_MISSING")
        if not _valid_path(path):
            return deny("PATCH_PATH_INVALID")
        if any(
            fnmatch.fnmatchcase(path, pattern)
            for pattern in self.policy.forbidden_paths
        ):
            return deny("PATCH_PATH_FORBIDDEN")
        if not any(
            fnmatch.fnmatchcase(path, pattern) for pattern in self.policy.allowed_paths
        ):
            return deny("PATCH_PATH_NOT_ALLOWED")
        encoded = content.encode("utf-8")
        if not encoded or len(encoded) > self.policy.max_patch_bytes:
            return deny("PATCH_TOO_LARGE")
        if "\x00" in content:
            return deny("PATCH_INVALID")
        detail = candidate.detail if isinstance(candidate.detail, dict) else {}
        if detail.get("patch_path") not in {None, path}:
            return deny("PATCH_PATH_MISMATCH")
        issue_number = ticket.issue_number
        branch = self.policy.branch_for(issue_number, ticket.id.hex)
        patch_sha = hashlib.sha256(encoded).hexdigest()
        input_digest = hashlib.sha256(
            f"{base_sha}\0{path}\0{content}".encode()
        ).hexdigest()
        return PublishDecision(
            allowed=True,
            reason="READY",
            ticket_id=ticket.id,
            issue_number=issue_number,
            base_sha=base_sha,
            branch=branch,
            title=self.policy.title_for(issue_number, refactor=refactor),
            body=self.policy.body_for(
                issue_number=issue_number,
                base_sha=base_sha,
                patch_path=path,
                baseline_exit=baseline.exit_code,
                candidate_exit=candidate.exit_code,
                candidate_tree_digest=tree_digest,
                refactor=refactor,
                baseline_timeout=baseline_timeout,
            ),
            patch_path=path,
            patch_content=content,
            patch_sha256=patch_sha,
            input_digest=input_digest,
            candidate_tree_digest=tree_digest,
            baseline_exit=baseline.exit_code,
            candidate_exit=candidate.exit_code,
        )


def _valid_branch(branch: str) -> bool:
    return bool(
        _BRANCH.fullmatch(branch)
        and not branch.startswith("/")
        and not branch.endswith("/")
        and "//" not in branch
        and ".." not in branch.split("/")
    )


def _valid_path(path: str) -> bool:
    return bool(
        _PATH.fullmatch(path)
        and not path.startswith("/")
        and "\\" not in path
        and "//" not in path
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _latest(evidence: Sequence[Evidence], kind: str) -> Evidence | None:
    items = [item for item in evidence if item.kind == kind]
    if not items:
        return None
    return max(
        items,
        key=lambda item: (
            item.finished_at.timestamp() if item.finished_at else 0.0,
            str(item.id),
        ),
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _next_sequence(session: Session, ticket_id: UUID) -> int:
    current = session.scalar(
        select(func.coalesce(func.max(Operation.sequence), 0)).where(
            Operation.ticket_id == ticket_id,
            Operation.kind == "create_pull_request",
            Operation.simulation.is_(False),
        )
    )
    return int(current or 0) + 1


def _record_denied(engine: Engine, ticket_id: UUID, reason: str) -> None:
    with Session(engine) as session, session.begin():
        ticket = session.get(Ticket, ticket_id)
        if ticket is None:
            return
        session.add(
            Operation(
                ticket_id=ticket_id,
                kind="create_pull_request",
                status="failed",
                simulation=False,
                sequence=_next_sequence(session, ticket_id),
                result={"reason": reason},
                verified_at=_now(),
            )
        )
        session.add(
            AuditRecord(
                ticket_id=ticket_id,
                action="publish_denied",
                actor="publisher",
                reason_code=reason,
            )
        )


def _finish_failure(
    engine: Engine,
    ticket_id: UUID,
    operation_id: UUID,
    status: str,
    reason: str,
) -> None:
    with Session(engine) as session, session.begin():
        operation = session.execute(
            select(Operation).where(Operation.id == operation_id).with_for_update()
        ).scalar_one()
        operation.status = status
        operation.result = {"reason": reason}
        operation.verified_at = _now()
        ticket = session.execute(
            select(Ticket).where(Ticket.id == ticket_id).with_for_update()
        ).scalar_one()
        if ticket.state == TicketState.PUBLISHING.value:
            transition_ticket(ticket, TicketState.BLOCKED, reason)
            ticket.result = "publish_blocked"
        session.add(
            AuditRecord(
                ticket_id=ticket_id,
                action="publish_failed",
                actor="publisher",
                reason_code=reason,
            )
        )


def _pr_result(
    pull: dict[str, Any], branch: str, commit_sha: str
) -> tuple[int, str | None, str]:
    number = pull.get("number")
    if type(number) is not int or number <= 0:
        raise _PublishConflict("PR_RESPONSE_INVALID")
    url_value = pull.get("html_url")
    url = url_value if isinstance(url_value, str) else None
    head = pull.get("head")
    head_value = head.get("sha") if isinstance(head, dict) else None
    head_sha = head_value if isinstance(head_value, str) else commit_sha
    return number, url, head_sha


def _create_pull_request(
    write_client: WriteClient,
    policy: PublisherPolicy,
    decision: PublishDecision,
) -> tuple[int, str | None, str, str]:
    existing = write_client.find_pull_request(decision.branch, policy.base_branch)
    if existing is not None:
        number, url, head_sha = _pr_result(existing, decision.branch, decision.base_sha)
        return number, url, head_sha, head_sha
    base_commit = write_client.get_commit(decision.base_sha)
    tree = base_commit.get("tree")
    if not isinstance(tree, dict) or not isinstance(tree.get("sha"), str):
        raise _PublishConflict("BASE_COMMIT_INVALID")
    base_tree = tree["sha"]
    if not _SHA.fullmatch(base_tree):
        raise _PublishConflict("BASE_TREE_INVALID")
    if write_client.get_branch(decision.branch) is not None:
        raise _PublishConflict("BRANCH_CONFLICT")
    blob = write_client.create_blob(decision.patch_content.encode("utf-8"))
    new_tree = write_client.create_tree(
        base_tree,
        [
            {
                "path": decision.patch_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob,
            }
        ],
    )
    commit = write_client.create_commit(
        f"Fix issue #{decision.issue_number}\n\n"
        f"Base: {decision.base_sha}\n"
        f"Tested tree: {decision.candidate_tree_digest}",
        new_tree,
        [decision.base_sha],
    )
    created = write_client.get_commit(commit)
    created_tree = created.get("tree")
    if not isinstance(created_tree, dict) or created_tree.get("sha") != new_tree:
        raise _PublishConflict("COMMIT_TREE_MISMATCH")
    write_client.create_ref(decision.branch, commit)
    existing = write_client.find_pull_request(decision.branch, policy.base_branch)
    pull = existing or write_client.create_pull_request(
        decision.title,
        decision.branch,
        policy.base_branch,
        decision.body,
    )
    number, url, head_sha = _pr_result(pull, decision.branch, commit)
    return number, url, head_sha, commit


def publish_ticket(
    engine: Engine,
    policy: PublisherPolicy,
    ticket_id: UUID,
    write_client: WriteClient,
    *,
    recheck: Callable[[], bool] | None = None,
) -> PublishResult:
    with Session(engine) as session:
        ticket = session.get(Ticket, ticket_id)
        if ticket is None:
            return PublishResult("not_found", "TICKET_NOT_FOUND", ticket_id)
        subscription = session.scalar(
            select(Subscription)
            .where(Subscription.ticket_id == ticket_id)
            .order_by(Subscription.created_at.desc())
            .limit(1)
        )
        if subscription is not None:
            return PublishResult(
                "existing",
                "PR_ALREADY_EXISTS",
                ticket_id,
                subscription.pr_number,
                subscription.branch,
                subscription.head_sha,
            )
        evidence = session.scalars(
            select(Evidence).where(Evidence.ticket_id == ticket_id)
        ).all()
        decision = PublishGate(policy).check(ticket, evidence, has_subscription=False)
        if not decision.allowed:
            _record_denied(engine, ticket_id, decision.reason)
            return PublishResult("denied", decision.reason, ticket_id)
    if recheck is not None and not recheck():
        _record_denied(engine, ticket_id, "AUTHORIZATION_REVOKED")
        return PublishResult("denied", "AUTHORIZATION_REVOKED", ticket_id)
    with Session(engine) as session, session.begin():
        locked_ticket = session.execute(
            select(Ticket).where(Ticket.id == ticket_id).with_for_update()
        ).scalar_one()
        if locked_ticket.state != TicketState.SHADOW_COMPLETED.value:
            return PublishResult("denied", "TICKET_STATE_CHANGED", ticket_id)
        operation = Operation(
            ticket_id=ticket_id,
            kind="create_pull_request",
            status="in_flight",
            simulation=False,
            sequence=_next_sequence(session, ticket_id),
            input_digest=decision.input_digest,
        )
        transition_ticket(locked_ticket, TicketState.PUBLISHING, "PUBLISH_STARTED")
        session.add(operation)
        session.flush()
        operation_id = operation.id
        session.add(
            AuditRecord(
                ticket_id=ticket_id,
                action="publish_started",
                actor="publisher",
                reason_code="PUBLISH_STARTED",
            )
        )
    try:
        number, url, head_sha, commit_sha = _create_pull_request(
            write_client, policy, decision
        )
    except GitHubWriteUnavailable:
        _finish_failure(engine, ticket_id, operation_id, "unknown", "PUBLISH_UNKNOWN")
        return PublishResult("unknown", "PUBLISH_UNKNOWN", ticket_id)
    except GitHubWriteError as exc:
        if exc.status in {401, 403}:
            reason, status = "PUBLISH_FORBIDDEN", "failed"
        elif exc.status is not None and exc.status >= 500:
            reason, status = "PUBLISH_UNKNOWN", "unknown"
        else:
            reason, status = "PUBLISH_REJECTED", "failed"
        _finish_failure(engine, ticket_id, operation_id, status, reason)
        return PublishResult(status, reason, ticket_id)
    except _PublishConflict as exc:
        reason = str(exc)
        _finish_failure(engine, ticket_id, operation_id, "failed", reason)
        return PublishResult("failed", reason, ticket_id)
    except (KeyError, TypeError, ValueError):
        _finish_failure(
            engine,
            ticket_id,
            operation_id,
            "failed",
            "PUBLISH_RESPONSE_INVALID",
        )
        return PublishResult("failed", "PUBLISH_RESPONSE_INVALID", ticket_id)
    with Session(engine) as session, session.begin():
        ticket = session.execute(
            select(Ticket).where(Ticket.id == ticket_id).with_for_update()
        ).scalar_one()
        operation = session.execute(
            select(Operation).where(Operation.id == operation_id).with_for_update()
        ).scalar_one()
        if ticket.state != TicketState.PUBLISHING.value:
            operation.status = "unknown"
            operation.result = {"reason": "TICKET_STATE_CHANGED"}
            operation.verified_at = _now()
            session.add(
                AuditRecord(
                    ticket_id=ticket_id,
                    action="publish_failed",
                    actor="publisher",
                    reason_code="TICKET_STATE_CHANGED",
                )
            )
            return PublishResult("unknown", "TICKET_STATE_CHANGED", ticket_id)
        session.add(
            Subscription(
                ticket_id=ticket_id,
                repository_id=policy.repository_id,
                issue_number=decision.issue_number,
                pr_number=number,
                branch=decision.branch,
                base_sha=decision.base_sha,
                head_sha=head_sha,
                state="open",
            )
        )
        operation.status = "confirmed"
        operation.external_id = str(number)
        operation.result = {
            "pr_number": number,
            "pr_url": url,
            "branch": decision.branch,
            "commit_sha": commit_sha,
            "head_sha": head_sha,
            "candidate_tree_digest": decision.candidate_tree_digest,
        }
        operation.verified_at = _now()
        ticket.result = "pull_request_created"
        transition_ticket(ticket, TicketState.AWAITING_REVIEW, "PR_CREATED")
        session.add(
            AuditRecord(
                ticket_id=ticket_id,
                action="publish_completed",
                actor="publisher",
                reason_code="PR_CREATED",
            )
        )
    return PublishResult(
        "published",
        "PR_CREATED",
        ticket_id,
        number,
        decision.branch,
        commit_sha,
    )


def publisher_policy_from_env(values: Mapping[str, str]) -> PublisherPolicy:
    def required(name: str) -> str:
        value = values.get(name, "").strip()
        if not value:
            raise ValueError(f"{name} is required")
        return value

    def string_list(name: str, default: Sequence[str]) -> tuple[str, ...]:
        raw = values.get(name, "").strip()
        if not raw:
            return tuple(default)
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be a JSON string array") from exc
        if not isinstance(parsed, list) or not all(
            isinstance(item, str) for item in parsed
        ):
            raise ValueError(f"{name} must be a JSON string array")
        return tuple(parsed)

    repository_id_text = required("REPORELAY_PUBLISHER_REPOSITORY_ID")
    try:
        repository_id = int(repository_id_text)
    except ValueError as exc:
        raise ValueError("publisher repository ID is invalid") from exc
    max_patch_text = values.get("REPORELAY_PUBLISHER_MAX_PATCH_BYTES", "65536").strip()
    try:
        max_patch_bytes = int(max_patch_text)
    except ValueError as exc:
        raise ValueError("publisher patch limit is invalid") from exc
    return PublisherPolicy(
        owner=required("REPORELAY_PUBLISHER_OWNER"),
        repository=required("REPORELAY_PUBLISHER_REPOSITORY"),
        repository_id=repository_id,
        base_branch=values.get("REPORELAY_PUBLISHER_BASE_BRANCH", "main").strip()
        or "main",
        allowed_paths=string_list("REPORELAY_PUBLISHER_ALLOWED_PATHS", ("calc.py",)),
        forbidden_paths=string_list(
            "REPORELAY_PUBLISHER_FORBIDDEN_PATHS",
            (
                ".github/**",
                "test_calc.py",
                "README.md",
                "pyproject.toml",
                "uv.lock",
            ),
        ),
        max_patch_bytes=max_patch_bytes,
        branch_prefix=values.get(
            "REPORELAY_PUBLISHER_BRANCH_PREFIX", "reporelay/fix-issue-"
        ).strip()
        or "reporelay/fix-issue-",
        reviewers=string_list("REPORELAY_PUBLISHER_REVIEWERS", ("drowsy111",)),
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Dry-run or execute a controlled phase-three publisher"
    )
    parser.add_argument("--ticket", required=True, help="Ticket UUID")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="create the branch/commit/PR; default is gate dry-run only",
    )
    args = parser.parse_args()
    try:
        ticket_id = UUID(args.ticket)
    except ValueError:
        parser.error("--ticket must be a UUID")
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        raise SystemExit(f"invalid configuration: {exc}") from exc
    if settings.execution_profile != PHASE2_PROFILE:
        raise SystemExit("publisher requires the phase-two profile")
    try:
        policy = publisher_policy_from_env(os.environ)
    except ValueError as exc:
        raise SystemExit(f"invalid publisher policy: {exc}") from exc
    engine = create_database_engine(settings.database)
    try:
        with Session(engine) as session:
            ticket = session.get(Ticket, ticket_id)
            if ticket is None:
                raise SystemExit("ticket not found")
            evidence = session.scalars(
                select(Evidence).where(Evidence.ticket_id == ticket_id)
            ).all()
            subscription = session.scalar(
                select(Subscription)
                .where(Subscription.ticket_id == ticket_id)
                .order_by(Subscription.created_at.desc())
                .limit(1)
            )
            if not args.execute:
                decision = PublishGate(policy).check(
                    ticket,
                    evidence,
                    has_subscription=subscription is not None,
                )
                print(
                    json.dumps(
                        {
                            "mode": "dry-run",
                            "allowed": decision.allowed,
                            "reason": decision.reason,
                            "ticket_id": str(ticket_id),
                            "issue_number": decision.issue_number,
                            "base_sha": decision.base_sha,
                            "branch": decision.branch,
                            "title": decision.title,
                            "patch_path": decision.patch_path,
                            "candidate_tree_digest": (decision.candidate_tree_digest),
                        },
                        indent=2,
                    )
                )
                return
        try:
            token_config = publisher_token_config_from_env(os.environ)
            ensure_publisher_token(token_config)
        except PublisherTokenError as exc:
            raise SystemExit(f"publisher token rotation failed: {exc}") from exc
        token = read_github_installation_token(token_config.token_file)
        write_client = GitHubWriteClient(policy.owner, policy.repository, token)

        def recheck() -> bool:
            with Session(engine) as session:
                mandate = session.get(Mandate, ticket_id)
                if mandate is None:
                    return False
                normalized = NormalizedEvent.from_snapshot(mandate.snapshot)
            decision = evaluate_github(
                normalized,
                settings,
                GitHubReadOnlyAuthorization(settings),
            )
            return decision.outcome == "accepted"

        result = publish_ticket(
            engine,
            policy,
            ticket_id,
            write_client,
            recheck=recheck,
        )
        print(
            json.dumps(
                {
                    "mode": "execute",
                    "status": result.status,
                    "reason": result.reason,
                    "ticket_id": str(result.ticket_id),
                    "pr_number": result.pr_number,
                    "branch": result.branch,
                    "commit_sha": result.commit_sha,
                },
                indent=2,
            )
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
