"""Short-lived publisher installation-token rotation for the publisher CLI."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_API = "https://api.github.com"
_REFRESH_BEFORE = 300


class PublisherTokenError(RuntimeError):
    pass


@dataclass(frozen=True)
class PublisherTokenConfig:
    app_id: int
    installation_id: int
    private_key_file: str
    token_file: str
    metadata_file: str
    repository: str
    repository_id: int
    audit_log: str
    refresh_before_seconds: int = _REFRESH_BEFORE


@dataclass(frozen=True)
class TokenState:
    refreshed: bool
    expires_at: str
    permissions: dict[str, str]
    repositories: tuple[str, ...]
    fingerprint: str


def _required(values: Mapping[str, str], name: str) -> str:
    value = values.get(name, "").strip()
    if not value:
        raise PublisherTokenError(f"{name} is required")
    return value


def _restricted_file(path: str, name: str) -> str:
    file = Path(path)
    if not file.is_absolute():
        raise PublisherTokenError(f"{name} must be absolute")
    try:
        metadata = file.stat()
    except OSError as exc:
        raise PublisherTokenError(f"cannot read {name}") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
        raise PublisherTokenError(f"{name} must be a restricted regular file")
    if metadata.st_uid != os.geteuid():
        raise PublisherTokenError(f"{name} must be owned by the current user")
    return str(file)


def _positive(values: Mapping[str, str], name: str) -> int:
    raw = _required(values, name)
    try:
        value = int(raw)
    except ValueError as exc:
        raise PublisherTokenError(f"{name} is invalid") from exc
    if value <= 0 or value > 2**63 - 1:
        raise PublisherTokenError(f"{name} is invalid")
    return value


def publisher_token_config_from_env(values: Mapping[str, str]) -> PublisherTokenConfig:
    return PublisherTokenConfig(
        app_id=_positive(values, "REPORELAY_PUBLISHER_APP_ID"),
        installation_id=_positive(values, "REPORELAY_PUBLISHER_INSTALLATION_ID"),
        private_key_file=_restricted_file(
            _required(values, "REPORELAY_PUBLISHER_PRIVATE_KEY_FILE"),
            "REPORELAY_PUBLISHER_PRIVATE_KEY_FILE",
        ),
        token_file=_required(values, "REPORELAY_PUBLISHER_TOKEN_FILE"),
        metadata_file=_required(values, "REPORELAY_PUBLISHER_TOKEN_METADATA_FILE"),
        repository=_required(values, "REPORELAY_PUBLISHER_REPOSITORY"),
        repository_id=_positive(values, "REPORELAY_PUBLISHER_REPOSITORY_ID"),
        audit_log=values.get(
            "REPORELAY_PUBLISHER_AUDIT_LOG",
            "/root/.config/reporrelay/operator-actions.log",
        ).strip()
        or "/root/.config/reporrelay/operator-actions.log",
        refresh_before_seconds=int(
            values.get("REPORELAY_PUBLISHER_REFRESH_BEFORE_SECONDS", "300")
        ),
    )


def _metadata_valid(config: PublisherTokenConfig) -> TokenState | None:
    metadata_path = Path(config.metadata_file)
    token_path = Path(config.token_file)
    try:
        if not metadata_path.is_file() or not token_path.is_file():
            return None
        metadata_stat = metadata_path.stat()
        token_stat = token_path.stat()
        if (
            not stat.S_ISREG(metadata_stat.st_mode)
            or metadata_stat.st_mode & 0o077
            or not stat.S_ISREG(token_stat.st_mode)
            or token_stat.st_mode & 0o077
        ):
            return None
        value = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        expires = datetime.fromisoformat(str(value["expires_at"]))
        if expires.tzinfo is None:
            return None
        if expires <= datetime.now(UTC) + timedelta(
            seconds=config.refresh_before_seconds
        ):
            return None
        permissions = value.get("permissions")
        repositories = value.get("repositories")
        if (
            value.get("app_id") != config.app_id
            or value.get("installation_id") != config.installation_id
            or value.get("repository") != config.repository
            or not isinstance(permissions, dict)
            or not isinstance(repositories, list)
        ):
            return None
        fingerprint = value.get("token_sha256_prefix")
        if not isinstance(fingerprint, str):
            return None
        token = token_path.read_text(encoding="ascii").strip()
        if not token or not token.isprintable():
            return None
        if hashlib.sha256(token.encode("ascii")).hexdigest()[:16] != fingerprint:
            return None
        return TokenState(
            refreshed=False,
            expires_at=str(value["expires_at"]),
            permissions={str(k): str(v) for k, v in permissions.items()},
            repositories=tuple(str(item) for item in repositories),
            fingerprint=fingerprint,
        )
    except (KeyError, ValueError, OSError, UnicodeDecodeError):
        return None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwt(app_id: int, private_key_file: str) -> str:
    now = int(time.time())
    header = _b64(
        json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode()
    )
    payload = _b64(
        json.dumps(
            {"iat": now - 60, "exp": now + 540, "iss": str(app_id)},
            separators=(",", ":"),
        ).encode()
    )
    with tempfile.TemporaryDirectory(prefix="reporelay-jwt-") as temporary:
        source = Path(temporary) / "input"
        signature = Path(temporary) / "signature"
        source.write_bytes(f"{header}.{payload}".encode("ascii"))
        subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-sign",
                private_key_file,
                "-out",
                str(signature),
                str(source),
            ],
            check=True,
            capture_output=True,
        )
        return f"{header}.{payload}.{_b64(signature.read_bytes())}"


def _call(
    method: str, path: str, jwt: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    data = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt}",
        "User-Agent": "RepoRelay-Operator",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        _API + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            value = json.loads(response.read().decode("utf-8"))
            return response.status, value
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": exc.read().decode("utf-8", "replace")[:300]}


def ensure_publisher_token(
    config: PublisherTokenConfig, *, force: bool = False
) -> TokenState:
    if not force:
        existing = _metadata_valid(config)
        if existing is not None:
            return existing
    jwt = _jwt(config.app_id, config.private_key_file)
    status, installation = _call(
        "GET", f"/app/installations/{config.installation_id}", jwt
    )
    if status != 200 or installation.get("app_id") != config.app_id:
        raise PublisherTokenError("publisher installation verification failed")
    permissions = installation.get("permissions")
    if not isinstance(permissions, dict):
        raise PublisherTokenError("publisher installation permissions are invalid")
    if installation.get("repository_selection") != "selected":
        raise PublisherTokenError("publisher installation must be repository-scoped")
    if (
        permissions.get("contents") != "write"
        or permissions.get("pull_requests") != "write"
        or permissions.get("metadata") != "read"
    ):
        raise PublisherTokenError("publisher installation permissions changed")
    if any(
        permissions.get(key) == "write"
        for key in ("workflows", "administration", "issues")
    ):
        raise PublisherTokenError("publisher installation has unexpected write access")
    status, issued = _call(
        "POST",
        f"/app/installations/{config.installation_id}/access_tokens",
        jwt,
        {
            "repositories": [config.repository],
            "permissions": {"contents": "write", "pull_requests": "write"},
        },
    )
    if status != 201:
        raise PublisherTokenError("publisher token issuance failed")
    token = issued.get("token")
    token_permissions = issued.get("permissions")
    repositories = issued.get("repositories")
    expires_at = issued.get("expires_at")
    if (
        not isinstance(token, str)
        or not token
        or not token.isprintable()
        or token_permissions
        != {"contents": "write", "metadata": "read", "pull_requests": "write"}
        or not isinstance(repositories, list)
        or len(repositories) != 1
        or repositories[0].get("full_name") != f"drowsy111/{config.repository}"
        or not isinstance(expires_at, str)
    ):
        raise PublisherTokenError("publisher token response is out of scope")
    token_path = Path(config.token_file)
    temporary = token_path.with_name(token_path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as file:
        file.write(token + "\n")
    os.replace(temporary, token_path)
    token_path.chmod(0o600)
    fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()[:16]
    metadata = {
        "app_id": config.app_id,
        "installation_id": config.installation_id,
        "repository": config.repository,
        "repository_id": config.repository_id,
        "repositories": [f"drowsy111/{config.repository}"],
        "permissions": token_permissions,
        "expires_at": expires_at,
        "issued_at": datetime.now(UTC).isoformat(),
        "token_sha256_prefix": fingerprint,
    }
    metadata_path = Path(config.metadata_file)
    temporary_metadata = metadata_path.with_name(metadata_path.name + ".new")
    descriptor = os.open(
        temporary_metadata, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(metadata, file, separators=(",", ":"))
        file.write("\n")
    os.replace(temporary_metadata, metadata_path)
    metadata_path.chmod(0o600)
    with Path(config.audit_log).open("a", encoding="utf-8") as log:
        log.write(
            json.dumps(
                {
                    "time": datetime.now(UTC).isoformat(),
                    "action": "rotate_publisher_token",
                    "app_id": config.app_id,
                    "installation_id": config.installation_id,
                    "repository": config.repository,
                    "permissions": token_permissions,
                    "expires_at": expires_at,
                    "token_sha256_prefix": fingerprint,
                    "result": "success",
                },
                separators=(",", ":"),
            )
            + "\n"
        )
    return TokenState(
        refreshed=True,
        expires_at=expires_at,
        permissions={str(k): str(v) for k, v in token_permissions.items()},
        repositories=(f"drowsy111/{config.repository}",),
        fingerprint=fingerprint,
    )


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Rotate the short-lived publisher installation token"
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        config = publisher_token_config_from_env(os.environ)
        state = ensure_publisher_token(config, force=args.force)
    except PublisherTokenError as exc:
        raise SystemExit(f"publisher token rotation failed: {exc}") from exc
    print(
        json.dumps(
            {
                "status": "rotated" if state.refreshed else "valid",
                "expires_at": state.expires_at,
                "permissions": state.permissions,
                "repositories": state.repositories,
                "token_sha256_prefix": state.fingerprint,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
