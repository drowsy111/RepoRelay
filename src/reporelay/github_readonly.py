from __future__ import annotations

import http.client
import json
import logging
import re
import ssl
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import quote

from reporelay.adapters import AuthorizationResult, Permission
from reporelay.config import (
    PHASE2_PROFILE,
    ConfigurationError,
    Settings,
    read_github_installation_token,
)
from reporelay.domain import NormalizedEvent

logger = logging.getLogger(__name__)
_MAX_RESPONSE_BYTES = 1024 * 1024
MAX_AUTOMATIC_RETRY_SECONDS = 24 * 60 * 60
MAX_PERSISTED_RETRY_SECONDS = 10 * 365 * 24 * 60 * 60
RATE_LIMIT_REASONS = frozenset(
    {"GITHUB_RATE_LIMITED", "GITHUB_FORBIDDEN_OR_RATE_LIMITED"}
)
_REPOSITORY_READ_PATH = re.compile(
    r"/repos/[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
    r"(?:/issues/[1-9][0-9]{0,18}|/collaborators/[A-Za-z0-9][A-Za-z0-9-]{0,38}/permission)?"
)


@dataclass(frozen=True)
class GitHubResponse:
    status: int
    body: bytes
    retry_after: str | None = None
    rate_remaining: str | None = None
    rate_reset: str | None = None


class GitHubReadTransport(Protocol):
    def get(self, path: str, token: str) -> GitHubResponse: ...


class GitHubHTTPSTransport:
    def get(self, path: str, token: str) -> GitHubResponse:
        if (
            path != "/installation/repositories?per_page=100"
            and _REPOSITORY_READ_PATH.fullmatch(path) is None
        ):
            raise ValueError("GitHub read path is not allow-listed")
        connection = http.client.HTTPSConnection(
            "api.github.com", timeout=5, context=ssl.create_default_context()
        )
        try:
            connection.request(
                "GET",
                path,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "RepoRelay",
                    "X-GitHub-Api-Version": "2026-03-10",
                },
            )
            response = connection.getresponse()
            body = response.read(_MAX_RESPONSE_BYTES + 1)
            return GitHubResponse(
                status=response.status,
                body=body,
                retry_after=response.getheader("Retry-After"),
                rate_remaining=response.getheader("X-RateLimit-Remaining"),
                rate_reset=response.getheader("X-RateLimit-Reset"),
            )
        finally:
            connection.close()


class _Unavailable(Exception):
    def __init__(
        self, reason: str, retry_after_seconds: int = 0, retryable: bool = True
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        self.retryable = retryable


def _rate_limit_delay(response: GitHubResponse) -> tuple[int, bool]:
    delay = 60 if response.status in {403, 429} or response.rate_remaining == "0" else 0
    if response.retry_after is not None:
        value = response.retry_after
        if value.isascii() and value.isdecimal() and len(value) <= 10:
            delay = max(delay, int(value))
        else:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                delay = max(
                    delay,
                    int((date - datetime.now(UTC)).total_seconds()) + 1,
                )
            except (TypeError, ValueError, OverflowError, IndexError):
                return 0, False
    if response.rate_remaining == "0":
        reset = response.rate_reset
        if (
            reset is None
            or not reset.isascii()
            or not reset.isdecimal()
            or len(reset) > 12
        ):
            return 0, False
        delay = max(delay, int(reset) - int(time.time()) + 1)
    if delay > MAX_PERSISTED_RETRY_SECONDS:
        return 0, False
    return delay, delay <= MAX_AUTOMATIC_RETRY_SECONDS


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Unavailable("GITHUB_RESPONSE_INVALID")
    return value


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise _Unavailable("GITHUB_RESPONSE_INVALID")
    return value


class GitHubReadOnlyAuthorization:
    def __init__(
        self, settings: Settings, transport: GitHubReadTransport | None = None
    ) -> None:
        if settings.execution_profile != PHASE2_PROFILE:
            raise ValueError("GitHub authorization requires the phase-two profile")
        self.settings = settings
        self.transport = transport if transport is not None else GitHubHTTPSTransport()

    def _get_json(self, path: str, token: str) -> dict[str, Any]:
        try:
            response = self.transport.get(path, token)
        except (OSError, http.client.HTTPException) as exc:
            raise _Unavailable("GITHUB_NETWORK_UNAVAILABLE") from exc
        if response.status != 200:
            delay, retryable = _rate_limit_delay(response)
            if response.status == 429 or (
                response.status == 403
                and (response.retry_after is not None or response.rate_remaining == "0")
            ):
                reason = "GITHUB_RATE_LIMITED"
            elif response.status == 403:
                reason = "GITHUB_FORBIDDEN_OR_RATE_LIMITED"
            else:
                reason = "GITHUB_API_UNAVAILABLE"
            raise _Unavailable(reason, delay, retryable)
        if response.rate_remaining == "0":
            delay, retryable = _rate_limit_delay(response)
            raise _Unavailable("GITHUB_RATE_LIMITED", delay, retryable)
        if len(response.body) > _MAX_RESPONSE_BYTES:
            raise _Unavailable("GITHUB_RESPONSE_TOO_LARGE")
        try:
            return _object(json.loads(response.body.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise _Unavailable("GITHUB_RESPONSE_INVALID") from exc

    def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
        settings = self.settings
        if (
            event.installation_id != settings.github_installation_id
            or event.repository_id not in settings.allowed_repository_ids
            or event.sender_id not in settings.allowed_user_ids
            or type(event.issue_number) is not int
            or event.sender_login is None
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", event.sender_login)
            or not 0 < event.issue_number <= 2**63 - 1
        ):
            return AuthorizationResult(Permission.DENIED, "GITHUB_IDENTITY_MISMATCH")
        token_path = settings.github_installation_token_file
        owner = settings.github_repository_owner
        repository = settings.github_repository_name
        if token_path is None or owner is None or repository is None:
            raise RuntimeError("phase-two GitHub settings are incomplete")
        try:
            token = read_github_installation_token(token_path)
            installation = self._get_json(
                "/installation/repositories?per_page=100", token
            )
            repositories = installation.get("repositories")
            total = _integer(installation.get("total_count"))
            if not isinstance(repositories, list):
                raise _Unavailable("GITHUB_RESPONSE_INVALID")
            if total != 1 or len(repositories) != 1:
                return AuthorizationResult(
                    Permission.DENIED, "INSTALLATION_SCOPE_MISMATCH"
                )
            scoped_repository = _object(repositories[0])
            if _integer(scoped_repository.get("id")) != event.repository_id:
                return AuthorizationResult(
                    Permission.DENIED, "INSTALLATION_SCOPE_MISMATCH"
                )
            repository_permissions = scoped_repository.get("permissions")
            if repository_permissions is not None:
                repository_permissions = _object(repository_permissions)
                write_roles = ("admin", "push", "maintain", "triage")
                if any(
                    key in repository_permissions
                    and type(repository_permissions[key]) is not bool
                    for key in write_roles
                ):
                    raise _Unavailable("GITHUB_RESPONSE_INVALID")
                if any(repository_permissions.get(key) is True for key in write_roles):
                    return AuthorizationResult(
                        Permission.DENIED, "INSTALLATION_WRITE_PERMISSIONS"
                    )

            repository_path = (
                f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"
            )
            current_repository = self._get_json(repository_path, token)
            if _integer(current_repository.get("id")) != event.repository_id:
                return AuthorizationResult(Permission.DENIED, "REPOSITORY_ID_MISMATCH")
            archived = current_repository.get("archived")
            disabled = current_repository.get("disabled")
            if type(archived) is not bool or type(disabled) is not bool:
                raise _Unavailable("GITHUB_RESPONSE_INVALID")
            if archived or disabled:
                return AuthorizationResult(Permission.DENIED, "REPOSITORY_UNAVAILABLE")

            issue = self._get_json(
                f"{repository_path}/issues/{event.issue_number}", token
            )
            if _integer(issue.get("number")) != event.issue_number:
                return AuthorizationResult(Permission.DENIED, "ISSUE_ID_MISMATCH")
            if "pull_request" in issue:
                return AuthorizationResult(
                    Permission.DENIED, "PULL_REQUEST_NOT_SUPPORTED"
                )
            issue_state = issue.get("state")
            if not isinstance(issue_state, str) or issue_state not in {
                "open",
                "closed",
            }:
                raise _Unavailable("GITHUB_RESPONSE_INVALID")
            if issue_state != "open":
                return AuthorizationResult(Permission.DENIED, "ISSUE_NOT_OPEN")
            labels = issue.get("labels")
            if not isinstance(labels, list):
                raise _Unavailable("GITHUB_RESPONSE_INVALID")
            names: list[str] = []
            for label in labels:
                name = label if isinstance(label, str) else _object(label).get("name")
                if not isinstance(name, str):
                    raise _Unavailable("GITHUB_RESPONSE_INVALID")
                names.append(name)
            required_label = (
                event.label
                if event.label
                in {settings.trigger_label, settings.refactor_trigger_label}
                else settings.trigger_label
            )
            if required_label not in names:
                return AuthorizationResult(Permission.DENIED, "LABEL_REMOVED")

            login = quote(event.sender_login, safe="")
            permission = self._get_json(
                f"{repository_path}/collaborators/{login}/permission", token
            )
            user = _object(permission.get("user"))
            if _integer(user.get("id")) != event.sender_id:
                return AuthorizationResult(Permission.DENIED, "ACTOR_ID_MISMATCH")
            effective_permission = permission.get("permission")
            if not isinstance(
                effective_permission, str
            ) or effective_permission not in {
                "admin",
                "write",
                "read",
                "none",
            }:
                raise _Unavailable("GITHUB_RESPONSE_INVALID")
            if effective_permission not in {"admin", "write"}:
                return AuthorizationResult(Permission.DENIED, "PERMISSION_DENIED")
            return AuthorizationResult(Permission.ALLOWED, "AUTHORIZED_GITHUB")
        except ConfigurationError:
            logger.warning("GitHub installation token is unavailable or invalid")
            return AuthorizationResult(
                Permission.UNAVAILABLE, "GITHUB_TOKEN_UNAVAILABLE", retryable=False
            )
        except _Unavailable as exc:
            logger.warning("GitHub authorization unavailable: %s", exc.reason)
            return AuthorizationResult(
                Permission.UNAVAILABLE,
                exc.reason,
                retry_after_seconds=exc.retry_after_seconds,
                retryable=exc.retryable,
            )
