from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from reporelay.domain import NormalizedEvent


class Permission(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


class PermissionProvider(Protocol):
    def check(self, repository_id: int, user_id: int) -> Permission: ...


@dataclass(frozen=True)
class AuthorizationResult:
    permission: Permission
    reason: str
    retry_after_seconds: int = 0
    retryable: bool = True


class GitHubAuthorizationProvider(Protocol):
    def authorize(self, event: NormalizedEvent) -> AuthorizationResult: ...


@dataclass(frozen=True)
class FakePermissionProvider:
    allowed_repositories: frozenset[int]
    allowed_users: frozenset[int]
    available: bool = True

    def check(self, repository_id: int, user_id: int) -> Permission:
        if not self.available:
            return Permission.UNAVAILABLE
        if repository_id in self.allowed_repositories and user_id in self.allowed_users:
            return Permission.ALLOWED
        return Permission.DENIED


class ShadowWriteForbidden(RuntimeError):
    pass


class FakeGitHub:
    def write(self) -> None:
        raise ShadowWriteForbidden("GitHub writes are forbidden in shadow mode")


class SimulationBlocked(RuntimeError):
    pass


class SimulationFailed(RuntimeError):
    pass


@dataclass(frozen=True)
class SimulationPlan:
    action: str = "create_pull_request"
    action_status: str = "planned"
    evidence_kind: str = "test"
    evidence_status: str = "not_run"


class Planner(Protocol):
    def plan(self, repository_id: int, issue_number: int) -> SimulationPlan: ...


class FakeModel:
    def plan(self, repository_id: int, issue_number: int) -> SimulationPlan:
        return SimulationPlan()
