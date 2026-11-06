"""Fetch a fixed-commit GitHub snapshot with the read-only installation token."""

from __future__ import annotations

import http.client
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import quote, urlsplit

from reporelay.config import (
    ConfigurationError,
    Settings,
    read_github_installation_token,
)
from reporelay.snapshot import SnapshotLimits

_API_HOST = "api.github.com"
_DOWNLOAD_HOST = "codeload.github.com"
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class SnapshotSourceError(RuntimeError):
    """The repository snapshot could not be obtained safely.

    ``reason`` is a stable machine-readable code, while ``retryable`` tells the
    worker whether the failure is a transient GitHub read that may recover.
    """

    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = False,
        retry_after_seconds: int = 0,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.upstream_status = upstream_status


@dataclass(frozen=True)
class SnapshotResponse:
    status: int
    body: bytes
    location: str | None = None
    retry_after: str | None = None
    rate_remaining: str | None = None
    rate_reset: str | None = None


class SnapshotTransport(Protocol):
    def get(self, path: str, token: str | None) -> SnapshotResponse: ...


class HTTPSSnapshotTransport:
    def __init__(self, host: str, *, timeout: float, max_bytes: int) -> None:
        self.host = host
        self.timeout = timeout
        self.max_bytes = max_bytes

    def get(self, path: str, token: str | None) -> SnapshotResponse:
        if not path.startswith("/"):
            raise SnapshotSourceError("snapshot path is invalid")
        connection = http.client.HTTPSConnection(self.host, timeout=self.timeout)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "RepoRelay",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read(self.max_bytes + 1)
            return SnapshotResponse(
                status=response.status,
                body=body,
                location=response.getheader("Location"),
                retry_after=response.getheader("Retry-After"),
                rate_remaining=response.getheader("X-RateLimit-Remaining"),
                rate_reset=response.getheader("X-RateLimit-Reset"),
            )
        finally:
            connection.close()


TransportFactory = Callable[[str, int], SnapshotTransport]


def _default_transport_factory(host: str, max_bytes: int) -> SnapshotTransport:
    return HTTPSSnapshotTransport(host, timeout=20, max_bytes=max_bytes)


def _retry_after_seconds(value: str | None) -> int | None:
    if value is None:
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value)
    try:
        date = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return max(0, int((date - datetime.now(UTC)).total_seconds()) + 1)


def _rate_limit_delay(response: SnapshotResponse) -> int:
    delay = 60 if response.status in {403, 429} else 0
    retry_after = _retry_after_seconds(response.retry_after)
    if retry_after is not None:
        delay = max(delay, retry_after)
    reset = response.rate_reset
    if (
        response.rate_remaining == "0"
        and reset is not None
        and reset.isascii()
        and reset.isdecimal()
        and len(reset) <= 12
    ):
        delay = max(delay, int(reset) - int(time.time()) + 1)
    return max(0, delay)


def _status_error(response: SnapshotResponse) -> SnapshotSourceError:
    status = response.status
    if status == 403:
        if response.retry_after is not None or response.rate_remaining == "0":
            return SnapshotSourceError(
                "GITHUB_RATE_LIMITED",
                retryable=True,
                retry_after_seconds=_rate_limit_delay(response),
                upstream_status=status,
            )
        return SnapshotSourceError("GITHUB_PERMISSION_DENIED", upstream_status=status)
    if status in {408, 429} or 500 <= status <= 599:
        reason = "GITHUB_RATE_LIMITED" if status == 429 else "GITHUB_API_UNAVAILABLE"
        return SnapshotSourceError(
            reason,
            retryable=True,
            retry_after_seconds=_rate_limit_delay(response),
            upstream_status=status,
        )
    if status == 404:
        return SnapshotSourceError("GITHUB_NOT_FOUND", upstream_status=status)
    return SnapshotSourceError("GITHUB_REQUEST_REJECTED", upstream_status=status)


def _json_object(body: bytes) -> dict[str, object]:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SnapshotSourceError("GITHUB_RESPONSE_INVALID") from exc
    if not isinstance(value, dict):
        raise SnapshotSourceError("GITHUB_RESPONSE_INVALID")
    return value


class GitHubSnapshotClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport_factory: TransportFactory | None = None,
    ) -> None:
        owner = settings.github_repository_owner
        repository = settings.github_repository_name
        if owner is None or repository is None:
            raise ValueError("snapshot settings are incomplete")
        if not _OWNER.fullmatch(owner) or not _REPOSITORY.fullmatch(repository):
            raise ValueError("repository identity is invalid")
        self.owner = owner
        self.repository = repository
        self.settings = settings
        self.transport_factory = (
            transport_factory
            if transport_factory is not None
            else _default_transport_factory
        )

    def _token(self) -> str:
        path = self.settings.github_installation_token_file
        if path is None:
            raise SnapshotSourceError("GITHUB_TOKEN_UNAVAILABLE")
        try:
            return read_github_installation_token(path)
        except ConfigurationError as exc:
            raise SnapshotSourceError("GITHUB_TOKEN_UNAVAILABLE") from exc

    @staticmethod
    def _get(
        transport: SnapshotTransport, path: str, token: str | None
    ) -> SnapshotResponse:
        try:
            return transport.get(path, token)
        except SnapshotSourceError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise SnapshotSourceError(
                "GITHUB_NETWORK_UNAVAILABLE", retryable=True
            ) from exc

    def resolve_base_sha(self, branch: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch):
            raise SnapshotSourceError("base branch is invalid")
        path = (
            f"/repos/{quote(self.owner, safe='')}/"
            f"{quote(self.repository, safe='')}/branches/"
            f"{quote(branch, safe='')}"
        )
        transport = self.transport_factory(_API_HOST, 1024 * 1024)
        response = self._get(transport, path, self._token())
        if response.status != 200:
            raise _status_error(response)
        if len(response.body) > 1024 * 1024:
            raise SnapshotSourceError("GITHUB_RESPONSE_TOO_LARGE")
        value = _json_object(response.body)
        commit = value.get("commit")
        if not isinstance(commit, dict):
            raise SnapshotSourceError("GITHUB_RESPONSE_INVALID")
        sha = commit.get("sha")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise SnapshotSourceError("GITHUB_RESPONSE_INVALID")
        return sha

    def fetch_issue_text(self, issue_number: int) -> str:
        if type(issue_number) is not int or not 0 < issue_number <= 2**63 - 1:
            raise SnapshotSourceError("issue number is invalid")
        path = (
            f"/repos/{quote(self.owner, safe='')}/"
            f"{quote(self.repository, safe='')}/issues/{issue_number}"
        )
        transport = self.transport_factory(_API_HOST, 1024 * 1024)
        response = self._get(transport, path, self._token())
        if response.status != 200:
            raise _status_error(response)
        if len(response.body) > 1024 * 1024:
            raise SnapshotSourceError("GITHUB_RESPONSE_TOO_LARGE")
        value = _json_object(response.body)
        if "pull_request" in value:
            raise SnapshotSourceError("GITHUB_RESPONSE_INVALID")
        title = value.get("title")
        text = value.get("body") or ""
        if not isinstance(title, str) or not isinstance(text, str):
            raise SnapshotSourceError("GITHUB_RESPONSE_INVALID")
        combined = f"{title}\n\n{text}"
        encoded = combined.encode("utf-8")
        if len(encoded) > 16 * 1024:
            combined = encoded[: 16 * 1024].decode("utf-8", "ignore") + "\n[truncated]"
        return combined

    def fetch_snapshot(self, sha: str, limits: SnapshotLimits) -> bytes:
        if not _SHA.fullmatch(sha):
            raise SnapshotSourceError("snapshot commit SHA is invalid")
        path = (
            f"/repos/{quote(self.owner, safe='')}/"
            f"{quote(self.repository, safe='')}/tarball/{sha}"
        )
        transport = self.transport_factory(_API_HOST, 1024 * 1024)
        response = self._get(transport, path, self._token())
        if response.status == 200:
            data = response.body
        elif response.status in {301, 302, 303, 307, 308}:
            if response.location is None:
                raise SnapshotSourceError(
                    "GITHUB_REDIRECT_DENIED",
                    upstream_status=response.status,
                )
            data = self._download(response.location, limits)
        else:
            raise _status_error(response)
        if not data or len(data) > limits.compressed_bytes:
            raise SnapshotSourceError("GITHUB_RESPONSE_TOO_LARGE")
        return data

    def _download(self, location: str, limits: SnapshotLimits) -> bytes:
        parts = urlsplit(location)
        if (
            parts.scheme != "https"
            or parts.hostname != _DOWNLOAD_HOST
            or parts.username is not None
            or parts.password is not None
        ):
            raise SnapshotSourceError("GITHUB_REDIRECT_DENIED")
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        transport = self.transport_factory(_DOWNLOAD_HOST, limits.compressed_bytes)
        response = self._get(transport, path, None)
        if response.status != 200:
            raise _status_error(response)
        if not response.body or len(response.body) > limits.compressed_bytes:
            raise SnapshotSourceError("GITHUB_RESPONSE_TOO_LARGE")
        return response.body
