from __future__ import annotations

import hmac
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from reporelay.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyError,
    load_execution_policy,
)


class ConfigurationError(ValueError):
    pass


PHASE1_PROFILE = "phase1_simulation"
PHASE2_PROFILE = "phase2_real_shadow"
_DEEPSEEK_PATHS = {"", "/", "/v1", "/v1/"}


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} is required")
    return value


def _secret_file(path: str, name: str) -> bytes:
    try:
        file = Path(path)
        metadata = file.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ConfigurationError(f"{name} must be a restricted regular file")
        value = file.read_bytes().rstrip(b"\r\n")
    except OSError as exc:
        raise ConfigurationError(f"cannot read {name}") from exc
    if not value:
        raise ConfigurationError(f"{name} must not be empty")
    return value


def read_github_installation_token(path: str) -> str:
    if not Path(path).is_absolute():
        raise ConfigurationError("GITHUB_INSTALLATION_TOKEN_FILE must be absolute")
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "rb") as file:
            metadata = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or metadata.st_uid != os.geteuid()
            ):
                raise ConfigurationError(
                    "GITHUB_INSTALLATION_TOKEN_FILE must be an owned, restricted file"
                )
            value = file.read(16 * 1024 + 1)
    except OSError as exc:
        raise ConfigurationError("cannot read GITHUB_INSTALLATION_TOKEN_FILE") from exc
    if len(value) > 16 * 1024:
        raise ConfigurationError("GitHub installation token is too large")
    try:
        token = value.rstrip(b"\r\n").decode("ascii")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("GitHub installation token must be ASCII") from exc
    if not token or any(not 33 <= ord(character) <= 126 for character in token):
        raise ConfigurationError("GitHub installation token is invalid")
    return token


def _model_api_key(env: Mapping[str, str], backend: str) -> str | None:
    path = env.get("REPORELAY_MODEL_API_KEY_FILE", "").strip()
    if not path:
        return None
    if backend != "deepseek":
        raise ConfigurationError(
            "REPORELAY_MODEL_API_KEY_FILE requires the deepseek backend"
        )
    if not Path(path).is_absolute():
        raise ConfigurationError("REPORELAY_MODEL_API_KEY_FILE must be absolute")
    raw = _secret_file(path, "REPORELAY_MODEL_API_KEY_FILE")
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("model API key must be ASCII") from exc
    if not re.fullmatch(r"[\x21-\x7e]{8,512}", value):
        raise ConfigurationError("model API key is invalid")
    return value


def _validate_deepseek_base_url(value: str) -> None:
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.hostname != "api.deepseek.com"
        or parts.port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in _DEEPSEEK_PATHS
    ):
        raise ConfigurationError(
            "deepseek model base_url must be https://api.deepseek.com or "
            "https://api.deepseek.com/v1"
        )


def _positive_int(value: str, name: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if result <= 0:
        raise ConfigurationError(f"{name} must be positive")
    return result


def _ids(value: str, name: str) -> frozenset[int]:
    if not value.strip():
        return frozenset()
    return frozenset(_positive_int(part.strip(), name) for part in value.split(","))


def _boolean(value: str, name: str) -> bool:
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    raise ConfigurationError(f"{name} must be true or false")


@dataclass(frozen=True)
class DatabaseConfig:
    url: URL = field(repr=False)
    schema: str

    def __post_init__(self) -> None:
        if self.url.drivername != "postgresql+psycopg":
            raise ConfigurationError("DATABASE_URL must use postgresql+psycopg")
        if not self.url.host or not self.url.username or not self.url.database:
            raise ConfigurationError(
                "DATABASE_URL must include host, user, and database"
            )
        if not self.url.password:
            raise ConfigurationError("a database password is required")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", self.schema):
            raise ConfigurationError("REPORELAY_DATABASE_SCHEMA is invalid")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> DatabaseConfig:
        values = os.environ if env is None else env
        try:
            url = make_url(_required(values, "DATABASE_URL"))
        except ArgumentError as exc:
            raise ConfigurationError("DATABASE_URL is invalid") from exc
        password_file = values.get("DATABASE_PASSWORD_FILE", "").strip()
        if password_file:
            if url.password:
                raise ConfigurationError("use only one database password source")
            try:
                password = _secret_file(password_file, "DATABASE_PASSWORD_FILE").decode(
                    "utf-8"
                )
            except UnicodeDecodeError as exc:
                raise ConfigurationError("database password must be UTF-8") from exc
            url = url.set(password=password)
        return cls(url=url, schema=_required(values, "REPORELAY_DATABASE_SCHEMA"))


@dataclass(frozen=True)
class Settings:
    database: DatabaseConfig
    webhook_secret: bytes = field(repr=False)
    operator_token: bytes = field(repr=False)
    allowed_repository_ids: frozenset[int] = frozenset()
    allowed_user_ids: frozenset[int] = frozenset()
    source_id: str = "local-github"
    trigger_label: str = "agent:fix"
    refactor_trigger_label: str = "agent:refactor"
    mode: str = "shadow"
    publish_enabled: bool = False
    execution_profile: str = PHASE1_PROFILE
    github_backend: str = "fake"
    model_backend: str = "fake"
    model_api_key: str | None = field(default=None, repr=False)
    model_remote_attested: bool = False
    github_installation_id: int | None = None
    github_repository_owner: str | None = None
    github_repository_name: str | None = None
    github_installation_token_file: str | None = field(default=None, repr=False)
    github_token_read_only_attested: bool = False
    max_body_bytes: int = 1024 * 1024
    lease_seconds: int = 60
    heartbeat_seconds: int = 15
    max_attempts: int = 3
    execution_policy_file: str | None = None
    execution_policy: ExecutionPolicy | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.mode != "shadow" or self.publish_enabled:
            raise ConfigurationError("only shadow mode without publishing is supported")
        if self.execution_profile == PHASE1_PROFILE:
            if self.github_backend != "fake" or self.model_backend != "fake":
                raise ConfigurationError("phase one requires explicit fake backends")
            if (
                self.execution_policy_file is not None
                or self.execution_policy is not None
            ):
                raise ConfigurationError("phase one cannot use an execution policy")
            if any(
                value is not None
                for value in (
                    self.github_installation_id,
                    self.github_repository_owner,
                    self.github_repository_name,
                    self.github_installation_token_file,
                )
            ):
                raise ConfigurationError("phase one cannot use GitHub credentials")
            if self.github_token_read_only_attested:
                raise ConfigurationError("phase one cannot attest GitHub credentials")
            if self.model_api_key is not None or self.model_remote_attested:
                raise ConfigurationError(
                    "phase one cannot use remote model credentials"
                )
        elif self.execution_profile == PHASE2_PROFILE:
            if self.github_backend != "github_readonly" or self.model_backend not in {
                "disabled",
                "lmstudio",
                "deepseek",
            }:
                raise ConfigurationError(
                    "phase two requires read-only GitHub and a supported model backend"
                )
            if self.model_backend in {"lmstudio", "deepseek"}:
                if self.execution_policy_file is None:
                    raise ConfigurationError(
                        f"phase two {self.model_backend} requires "
                        "REPORELAY_EXECUTION_POLICY_FILE"
                    )
                try:
                    policy = load_execution_policy(self.execution_policy_file)
                except ExecutionPolicyError as exc:
                    raise ConfigurationError("execution policy is invalid") from exc
                object.__setattr__(self, "execution_policy", policy)
            elif (
                self.execution_policy_file is not None
                or self.execution_policy is not None
            ):
                raise ConfigurationError(
                    "disabled phase two cannot use an execution policy"
                )
            if self.model_backend == "deepseek":
                if not self.model_remote_attested:
                    raise ConfigurationError(
                        "deepseek model requires REPORELAY_MODEL_REMOTE_ATTESTED=true"
                    )
                if self.model_api_key is None:
                    raise ConfigurationError(
                        "deepseek model requires REPORELAY_MODEL_API_KEY_FILE"
                    )
                if self.execution_policy is None:
                    raise ConfigurationError("execution policy is required")
                _validate_deepseek_base_url(self.execution_policy.model.base_url)
            elif self.model_api_key is not None or self.model_remote_attested:
                raise ConfigurationError(
                    "remote model credentials and attestation require "
                    "the deepseek backend"
                )
            if len(self.allowed_repository_ids) != 1 or not self.allowed_user_ids:
                raise ConfigurationError(
                    "phase two requires one repository and at least one allowed user"
                )
            if (
                self.github_installation_id is None
                or not 0 < self.github_installation_id <= 2**63 - 1
            ):
                raise ConfigurationError("GITHUB_INSTALLATION_ID is invalid")
            for value, name in (
                (self.github_repository_owner, "GITHUB_REPOSITORY_OWNER"),
                (self.github_repository_name, "GITHUB_REPOSITORY_NAME"),
            ):
                if value is None or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", value
                ):
                    raise ConfigurationError(f"{name} is invalid")
            if self.github_installation_token_file is None:
                raise ConfigurationError("GITHUB_INSTALLATION_TOKEN_FILE is required")
            if not self.github_token_read_only_attested:
                raise ConfigurationError(
                    "phase two requires external verification of the read-only installation token"
                )
            read_github_installation_token(self.github_installation_token_file)
            if self.source_id == "local-github":
                raise ConfigurationError("phase two requires a distinct source ID")
        else:
            raise ConfigurationError("REPORELAY_PROFILE is invalid")
        if len(self.webhook_secret) < 16 or len(self.operator_token) < 16:
            raise ConfigurationError(
                "webhook and operator secrets must be at least 16 bytes"
            )
        try:
            operator_text = self.operator_token.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ConfigurationError(
                "operator credential must be an ASCII bearer token"
            ) from exc
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]{16,512}={0,2}", operator_text):
            raise ConfigurationError(
                "operator credential must be an ASCII bearer token"
            )
        if hmac.compare_digest(self.webhook_secret, self.operator_token):
            raise ConfigurationError("webhook and operator secrets must be distinct")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", self.source_id):
            raise ConfigurationError("REPORELAY_SOURCE_ID is invalid")
        if not self.trigger_label or len(self.trigger_label) > 128:
            raise ConfigurationError("REPORELAY_TRIGGER_LABEL is invalid")
        if (
            not self.refactor_trigger_label
            or len(self.refactor_trigger_label) > 128
            or self.refactor_trigger_label == self.trigger_label
        ):
            raise ConfigurationError("REPORELAY_REFACTOR_TRIGGER_LABEL is invalid")
        if any(
            not 0 < value <= 2**63 - 1
            for value in self.allowed_repository_ids | self.allowed_user_ids
        ):
            raise ConfigurationError("allow-list IDs must be positive 64-bit integers")
        if self.max_body_bytes <= 0 or self.max_body_bytes > 16 * 1024 * 1024:
            raise ConfigurationError("request body limit is invalid")
        if not 0 < self.heartbeat_seconds < self.lease_seconds:
            raise ConfigurationError("heartbeat must be shorter than the lease")
        if not 1 <= self.max_attempts <= 10:
            raise ConfigurationError("max attempts must be between 1 and 10")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        values = os.environ if env is None else env
        installation_id = values.get("GITHUB_INSTALLATION_ID", "").strip()
        model_backend = _required(values, "REPORELAY_MODEL_BACKEND")
        return cls(
            database=DatabaseConfig.from_env(values),
            webhook_secret=_secret_file(
                _required(values, "WEBHOOK_SECRET_FILE"), "WEBHOOK_SECRET_FILE"
            ),
            operator_token=_secret_file(
                _required(values, "OPERATOR_CREDENTIAL_FILE"),
                "OPERATOR_CREDENTIAL_FILE",
            ),
            allowed_repository_ids=_ids(
                values.get("REPORELAY_ALLOWED_REPOSITORY_IDS", ""),
                "REPORELAY_ALLOWED_REPOSITORY_IDS",
            ),
            allowed_user_ids=_ids(
                values.get("REPORELAY_ALLOWED_USER_IDS", ""),
                "REPORELAY_ALLOWED_USER_IDS",
            ),
            source_id=values.get("REPORELAY_SOURCE_ID", "local-github"),
            trigger_label=values.get("REPORELAY_TRIGGER_LABEL", "agent:fix"),
            refactor_trigger_label=values.get(
                "REPORELAY_REFACTOR_TRIGGER_LABEL", "agent:refactor"
            ),
            mode=values.get("REPORELAY_MODE", "shadow"),
            publish_enabled=_boolean(
                values.get("REPORELAY_PUBLISH_ENABLED", "false"),
                "REPORELAY_PUBLISH_ENABLED",
            ),
            execution_profile=values.get("REPORELAY_PROFILE", PHASE1_PROFILE),
            github_backend=_required(values, "REPORELAY_GITHUB_BACKEND"),
            model_backend=model_backend,
            model_api_key=_model_api_key(values, model_backend),
            model_remote_attested=_boolean(
                values.get("REPORELAY_MODEL_REMOTE_ATTESTED", "false"),
                "REPORELAY_MODEL_REMOTE_ATTESTED",
            ),
            github_installation_id=(
                _positive_int(installation_id, "GITHUB_INSTALLATION_ID")
                if installation_id
                else None
            ),
            github_repository_owner=values.get("GITHUB_REPOSITORY_OWNER", "").strip()
            or None,
            github_repository_name=values.get("GITHUB_REPOSITORY_NAME", "").strip()
            or None,
            github_installation_token_file=values.get(
                "GITHUB_INSTALLATION_TOKEN_FILE", ""
            ).strip()
            or None,
            github_token_read_only_attested=_boolean(
                values.get("REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED", "false"),
                "REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED",
            ),
            max_body_bytes=_positive_int(
                values.get("REPORELAY_MAX_BODY_BYTES", str(1024 * 1024)),
                "REPORELAY_MAX_BODY_BYTES",
            ),
            lease_seconds=_positive_int(
                values.get("REPORELAY_LEASE_SECONDS", "60"), "REPORELAY_LEASE_SECONDS"
            ),
            heartbeat_seconds=_positive_int(
                values.get("REPORELAY_HEARTBEAT_SECONDS", "15"),
                "REPORELAY_HEARTBEAT_SECONDS",
            ),
            max_attempts=_positive_int(
                values.get("REPORELAY_MAX_ATTEMPTS", "3"), "REPORELAY_MAX_ATTEMPTS"
            ),
            execution_policy_file=values.get(
                "REPORELAY_EXECUTION_POLICY_FILE", ""
            ).strip()
            or None,
        )
