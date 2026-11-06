"""Mutual-TLS client for the stateless cloud sandbox service."""

from __future__ import annotations

import http.client
import json
import ssl
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from reporelay.execution_policy import SandboxPolicy

_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class RemoteSandboxError(RuntimeError):
    """The remote sandbox rejected or failed a task.

    ``outcome_unknown`` means the request may have reached the sandbox and the
    task could still be running; callers must not blindly retry it.
    """

    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = False,
        outcome_unknown: bool = False,
        retry_after_seconds: int = 0,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.outcome_unknown = outcome_unknown
        self.retry_after_seconds = retry_after_seconds
        self.upstream_status = upstream_status


def _retry_after_seconds(value: str | None) -> int:
    if value is None or not value.isascii() or not value.isdecimal() or len(value) > 10:
        return 0
    return int(value)


class RemoteSandboxClient:
    def __init__(self, policy: SandboxPolicy) -> None:
        parts = urlsplit(policy.url)
        if parts.scheme != "https" or parts.hostname is None:
            raise ValueError("sandbox URL must use HTTPS")
        if parts.username is not None or parts.password is not None:
            raise ValueError("sandbox URL must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("sandbox URL must not contain query or fragment")
        self.host = parts.hostname
        self.port = parts.port or 443
        self.base_path = parts.path.rstrip("/")
        self.policy = policy
        self.context = ssl.create_default_context(cafile=policy.ca_file)
        self.context.load_cert_chain(
            certfile=policy.client_cert_file,
            keyfile=policy.client_key_file,
        )
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.token = (
            Path(policy.worker_token_file).read_text(encoding="ascii").rstrip("\r\n")
        )
        if not self.token or not self.token.isprintable():
            raise ValueError("worker token is invalid")

    def execute(
        self, task: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/execute",
            task,
            timeout=timeout
            if timeout is not None
            else float(self.policy.timeout_seconds) * 2 + 30,
            operation="execute",
        )

    def cancel(self, task_id: str) -> None:
        self._request(
            "POST", "/cancel", {"task_id": task_id}, timeout=5, operation="control"
        )

    def cleanup(self, task_id: str) -> None:
        self._request(
            "POST", "/cleanup", {"task_id": task_id}, timeout=5, operation="control"
        )

    def health(self) -> bool:
        try:
            self._request("GET", "/healthz", None, timeout=5, operation="control")
            return True
        except (RemoteSandboxError, OSError, http.client.HTTPException):
            return False

    def _request(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None,
        *,
        timeout: float,
        operation: str,
    ) -> dict[str, Any]:
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "RepoRelay",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPSConnection(
            self.host, self.port, context=self.context, timeout=timeout
        )
        try:
            connection.request(
                method,
                self.base_path + endpoint,
                body=body,
                headers=headers,
            )
            response = connection.getresponse()
            data = response.read(_MAX_RESPONSE_BYTES + 1)
            status = response.status
            retry_after = response.getheader("Retry-After")
        except (OSError, http.client.HTTPException) as exc:
            if operation == "execute":
                raise RemoteSandboxError(
                    "SANDBOX_NETWORK_UNAVAILABLE",
                    retryable=True,
                    outcome_unknown=True,
                ) from exc
            raise RemoteSandboxError("SANDBOX_REQUEST_FAILED") from exc
        finally:
            connection.close()
        if status != 200:
            if operation == "execute":
                if status in {408, 429} or 500 <= status <= 599:
                    raise RemoteSandboxError(
                        "SANDBOX_SERVICE_UNAVAILABLE",
                        retryable=True,
                        outcome_unknown=True,
                        retry_after_seconds=_retry_after_seconds(retry_after),
                        upstream_status=status,
                    )
                raise RemoteSandboxError(
                    "SANDBOX_REQUEST_REJECTED", upstream_status=status
                )
            raise RemoteSandboxError("SANDBOX_REQUEST_FAILED", upstream_status=status)
        if len(data) > _MAX_RESPONSE_BYTES:
            raise RemoteSandboxError(
                "SANDBOX_RESPONSE_INVALID",
                retryable=operation == "execute",
                outcome_unknown=operation == "execute",
            )
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise RemoteSandboxError(
                "SANDBOX_RESPONSE_INVALID",
                retryable=operation == "execute",
                outcome_unknown=operation == "execute",
            ) from exc
        if not isinstance(value, dict):
            raise RemoteSandboxError(
                "SANDBOX_RESPONSE_INVALID",
                retryable=operation == "execute",
                outcome_unknown=operation == "execute",
            )
        return value
