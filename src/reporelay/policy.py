import re

from reporelay.adapters import (
    GitHubAuthorizationProvider,
    Permission,
    PermissionProvider,
)
from reporelay.config import PHASE1_PROFILE, PHASE2_PROFILE, Settings
from reporelay.domain import Decision, NormalizedEvent


def _local_decision(event: NormalizedEvent, settings: Settings) -> Decision | None:
    if event.event_type != "issues" or event.action != "labeled":
        return Decision("ignored", "EVENT_NOT_TARGETED")
    if event.is_pull_request:
        return Decision("ignored", "PULL_REQUEST_NOT_SUPPORTED")
    if event.repository_id is None or event.issue_number is None:
        return Decision("rejected", "INVALID_ISSUE")
    if event.repository_id not in settings.allowed_repository_ids:
        return Decision("rejected", "REPOSITORY_NOT_ALLOWED")
    if event.sender_type != "User" or event.sender_is_ghost or event.sender_id is None:
        return Decision("rejected", "UNTRUSTED_ACTOR")
    if event.sender_id not in settings.allowed_user_ids:
        return Decision("rejected", "ACTOR_NOT_ALLOWED")
    if event.label != settings.trigger_label and not (
        settings.execution_profile == PHASE2_PROFILE
        and event.label == settings.refactor_trigger_label
    ):
        return Decision("ignored", "LABEL_NOT_MATCHED")
    if event.issue_state != "open":
        return Decision("rejected", "ISSUE_NOT_OPEN")
    if settings.execution_profile == PHASE2_PROFILE:
        if event.installation_id != settings.github_installation_id:
            return Decision("rejected", "INSTALLATION_NOT_ALLOWED")
        if event.sender_login is None or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", event.sender_login
        ):
            return Decision("rejected", "ACTOR_LOGIN_INVALID")
    return None


def evaluate(
    event: NormalizedEvent, settings: Settings, permissions: PermissionProvider
) -> Decision:
    if settings.execution_profile != PHASE1_PROFILE:
        raise ValueError("simulated authorization cannot process real shadow events")
    local = _local_decision(event, settings)
    if local is not None:
        return local
    if event.repository_id is None or event.sender_id is None:
        raise RuntimeError("local policy accepted incomplete identity")
    permission = permissions.check(event.repository_id, event.sender_id)
    if permission == Permission.UNAVAILABLE:
        return Decision("blocked", "PERMISSION_UNAVAILABLE", "fake")
    if permission != Permission.ALLOWED:
        return Decision("rejected", "PERMISSION_DENIED", "fake")
    return Decision("accepted", "AUTHORIZED_SIMULATION", "fake")


def evaluate_github(
    event: NormalizedEvent,
    settings: Settings,
    permissions: GitHubAuthorizationProvider,
) -> Decision:
    if settings.execution_profile != PHASE2_PROFILE:
        raise ValueError("real authorization requires the phase-two profile")
    local = _local_decision(event, settings)
    if local is not None:
        return local
    result = permissions.authorize(event)
    outcome = {
        Permission.ALLOWED: "accepted",
        Permission.DENIED: "rejected",
        Permission.UNAVAILABLE: "blocked",
    }[result.permission]
    return Decision(
        outcome,
        result.reason,
        "github",
        retry_after_seconds=result.retry_after_seconds,
        retryable=result.retryable,
    )
