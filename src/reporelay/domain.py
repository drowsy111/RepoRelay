from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from enum import StrEnum
from typing import Any, Literal


class TicketState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SHADOW_COMPLETED = "shadow_completed"
    PUBLISHING = "publishing"
    AWAITING_REVIEW = "awaiting_review"
    COMPLETED = "completed"
    CLOSED_UNMERGED = "closed_unmerged"


_TRANSITIONS: dict[TicketState, frozenset[TicketState]] = {
    TicketState.QUEUED: frozenset({TicketState.RUNNING, TicketState.CANCELLED}),
    TicketState.RUNNING: frozenset(
        {
            TicketState.QUEUED,
            TicketState.BLOCKED,
            TicketState.FAILED,
            TicketState.CANCELLED,
            TicketState.SHADOW_COMPLETED,
        }
    ),
    TicketState.BLOCKED: frozenset({TicketState.QUEUED, TicketState.CANCELLED}),
    TicketState.FAILED: frozenset({TicketState.QUEUED}),
    TicketState.CANCELLED: frozenset(),
    TicketState.SHADOW_COMPLETED: frozenset({TicketState.PUBLISHING}),
    TicketState.PUBLISHING: frozenset(
        {
            TicketState.AWAITING_REVIEW,
            TicketState.BLOCKED,
            TicketState.FAILED,
            TicketState.CANCELLED,
        }
    ),
    TicketState.AWAITING_REVIEW: frozenset(
        {TicketState.COMPLETED, TicketState.CLOSED_UNMERGED}
    ),
    TicketState.COMPLETED: frozenset(),
    TicketState.CLOSED_UNMERGED: frozenset(),
}


class InvalidTransition(ValueError):
    pass


def require_transition(current: str, target: TicketState) -> None:
    try:
        previous = TicketState(current)
    except ValueError as exc:
        raise InvalidTransition("unknown ticket state") from exc
    if target not in _TRANSITIONS[previous]:
        raise InvalidTransition(f"invalid ticket transition: {previous} -> {target}")


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _positive_id(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _bounded_text(value: object, limit: int) -> str | None:
    return value if isinstance(value, str) and len(value) <= limit else None


@dataclass(frozen=True)
class NormalizedEvent:
    event_type: str
    action: str | None
    repository_id: int | None
    issue_number: int | None
    issue_state: str | None
    is_pull_request: bool
    label: str | None
    sender_id: int | None
    sender_type: str | None
    sender_is_ghost: bool

    installation_id: int | None = None
    sender_login: str | None = None
    pull_request_number: int | None = None
    pull_request_state: str | None = None
    pull_request_merged: bool | None = None
    pull_request_head_sha: str | None = None
    pull_request_base_sha: str | None = None
    check_name: str | None = None
    check_conclusion: str | None = None
    review_state: str | None = None

    @classmethod
    def from_payload(
        cls,
        event_type: str,
        payload: dict[str, Any],
        *,
        include_github_identity: bool = False,
    ) -> NormalizedEvent:
        repository = _object(payload.get("repository"))
        issue = _object(payload.get("issue"))
        label = _object(payload.get("label"))
        sender = _object(payload.get("sender"))
        installation = _object(payload.get("installation"))
        pull_request = _object(payload.get("pull_request"))
        check_run = _object(payload.get("check_run"))
        review = _object(payload.get("review"))
        pr_head = _object(pull_request.get("head"))
        pr_base = _object(pull_request.get("base"))
        check_numbers = check_run.get("pull_requests")
        check_number = None
        if isinstance(check_numbers, list) and check_numbers:
            check_number = _positive_id(_object(check_numbers[0]).get("number"))
        issue_number = _positive_id(issue.get("number"))
        pull_request_number = (
            _positive_id(pull_request.get("number"))
            or check_number
            or (issue_number if "pull_request" in issue else None)
        )
        merged = pull_request.get("merged")
        head_sha = _bounded_text(pr_head.get("sha"), 64) or _bounded_text(
            check_run.get("head_sha"), 64
        )
        login = _bounded_text(sender.get("login"), 128)
        return cls(
            event_type=event_type,
            action=_bounded_text(payload.get("action"), 64),
            repository_id=_positive_id(repository.get("id")),
            issue_number=issue_number,
            issue_state=_bounded_text(issue.get("state"), 32),
            is_pull_request="pull_request" in issue,
            label=_bounded_text(label.get("name"), 128),
            sender_id=_positive_id(sender.get("id")),
            sender_type=_bounded_text(sender.get("type"), 32),
            sender_is_ghost=login is not None and login.casefold() == "ghost",
            installation_id=(
                _positive_id(installation.get("id"))
                if include_github_identity
                else None
            ),
            sender_login=login if include_github_identity else None,
            pull_request_number=pull_request_number,
            pull_request_state=_bounded_text(pull_request.get("state"), 32),
            pull_request_merged=merged if type(merged) is bool else None,
            pull_request_head_sha=head_sha,
            pull_request_base_sha=_bounded_text(pr_base.get("sha"), 64),
            check_name=_bounded_text(check_run.get("name"), 128),
            check_conclusion=_bounded_text(check_run.get("conclusion"), 32),
            review_state=_bounded_text(review.get("state"), 32),
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> NormalizedEvent:
        return cls(
            **{
                item.name: snapshot[item.name]
                for item in fields(cls)
                if item.name in snapshot
            }
        )


@dataclass(frozen=True)
class Decision:
    outcome: str
    reason: str
    permission_source: Literal["fake", "github", "not_checked"] = "not_checked"
    retry_after_seconds: int = 0
    retryable: bool = True


POLICY_VERSION = "phase1-v1"
PHASE2_POLICY_VERSION = "phase2-github-v1"
