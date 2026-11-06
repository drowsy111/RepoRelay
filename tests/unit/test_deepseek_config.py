from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from reporelay.config import (
    PHASE2_PROFILE,
    ConfigurationError,
    DatabaseConfig,
    Settings,
)

_IMAGE = "sha256:" + "a" * 64


def _restricted(path: Path, value: str = "dummy") -> Path:
    path.write_text(value, encoding="ascii")
    path.chmod(0o600)
    return path


def _policy(
    tmp_path: Path,
    *,
    base_url: str = "https://api.deepseek.com/v1",
    name: str = "deepseek-flash",
) -> Path:
    ca = _restricted(tmp_path / "ca.crt")
    cert = _restricted(tmp_path / "client.crt")
    key = _restricted(tmp_path / "client.key")
    token = _restricted(tmp_path / "worker-token")
    value: dict[str, object] = {
        "base_branch": "main",
        "test_command": ["python", "-m", "unittest", "test_calc"],
        "allowed_write_paths": ["calc.py"],
        "forbidden_write_paths": ["test_calc.py", ".github/**"],
        "snapshot_limits": {
            "compressed_bytes": 1024 * 1024,
            "archive_bytes": 4 * 1024 * 1024,
            "entries": 1000,
            "file_bytes": 1024 * 1024,
            "total_file_bytes": 4 * 1024 * 1024,
        },
        "model": {
            "base_url": base_url,
            "name": name,
            "timeout_seconds": 120,
            "max_tokens": 4096,
            "max_input_bytes": 65536,
            "max_patch_bytes": 65536,
        },
        "sandbox": {
            "url": "https://100.96.157.2:9443",
            "ca_file": str(ca),
            "client_cert_file": str(cert),
            "client_key_file": str(key),
            "worker_token_file": str(token),
            "image": _IMAGE,
            "timeout_seconds": 60,
            "memory_mb": 256,
            "disk_mb": 128,
            "pids": 32,
            "cpus": 1.0,
            "output_bytes": 1024 * 1024,
        },
    }
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


def _settings(tmp_path: Path, *, policy: Path | None = None) -> Settings:
    token = _restricted(tmp_path / "installation-token", "test-token")
    return Settings(
        database=DatabaseConfig(
            url=make_url("postgresql+psycopg://user:password@127.0.0.1/db"),
            schema="public",
        ),
        webhook_secret=b"a" * 16,
        operator_token=b"b" * 16,
        allowed_repository_ids=frozenset({1001}),
        allowed_user_ids=frozenset({2001}),
        source_id="deepseek-test",
        execution_profile=PHASE2_PROFILE,
        github_backend="github_readonly",
        model_backend="deepseek",
        model_api_key="sk-test-12345678",
        model_remote_attested=True,
        github_installation_id=3001,
        github_repository_owner="example-owner",
        github_repository_name="example-repo",
        github_installation_token_file=str(token),
        github_token_read_only_attested=True,
        execution_policy_file=str(policy or _policy(tmp_path)),
    )


def test_deepseek_settings_load_policy(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert settings.execution_policy is not None
    assert settings.execution_policy.model.base_url == "https://api.deepseek.com/v1"
    assert settings.execution_policy.model.name == "deepseek-flash"
    assert "sk-test" not in repr(settings)


def test_deepseek_requires_remote_attestation(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="REMOTE_ATTESTED"):
        replace(_settings(tmp_path), model_remote_attested=False)


def test_deepseek_requires_api_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="MODEL_API_KEY_FILE"):
        replace(_settings(tmp_path), model_api_key=None)


def test_local_backend_rejects_remote_model_credentials(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="require the deepseek backend"):
        replace(_settings(tmp_path), model_backend="lmstudio")


def test_deepseek_rejects_non_deepseek_host(tmp_path: Path) -> None:
    policy = _policy(tmp_path, base_url="https://api.deepseek.com.example/v1")
    with pytest.raises(ConfigurationError, match="api.deepseek.com"):
        _settings(tmp_path, policy=policy)


def test_deepseek_rejects_plain_http(tmp_path: Path) -> None:
    policy = _policy(tmp_path, base_url="http://api.deepseek.com/v1")
    with pytest.raises(ConfigurationError, match="api.deepseek.com"):
        _settings(tmp_path, policy=policy)


def test_deepseek_key_file_is_read_from_environment(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    webhook = _restricted(tmp_path / "webhook", "w" * 16)
    operator = _restricted(tmp_path / "operator", "o" * 16)
    installation = _restricted(tmp_path / "installation-token", "test-token")
    key = _restricted(tmp_path / "deepseek-key", "sk-test-12345678")
    env = {
        "DATABASE_URL": "postgresql+psycopg://test:test@127.0.0.1/test",
        "REPORELAY_DATABASE_SCHEMA": "test_schema",
        "WEBHOOK_SECRET_FILE": str(webhook),
        "OPERATOR_CREDENTIAL_FILE": str(operator),
        "REPORELAY_ALLOWED_REPOSITORY_IDS": "1001",
        "REPORELAY_ALLOWED_USER_IDS": "2001",
        "REPORELAY_SOURCE_ID": "deepseek-test",
        "REPORELAY_PROFILE": PHASE2_PROFILE,
        "REPORELAY_GITHUB_BACKEND": "github_readonly",
        "REPORELAY_MODEL_BACKEND": "deepseek",
        "REPORELAY_MODEL_API_KEY_FILE": str(key),
        "REPORELAY_MODEL_REMOTE_ATTESTED": "true",
        "REPORELAY_EXECUTION_POLICY_FILE": str(policy),
        "GITHUB_INSTALLATION_ID": "3001",
        "GITHUB_REPOSITORY_OWNER": "example-owner",
        "GITHUB_REPOSITORY_NAME": "example-repo",
        "GITHUB_INSTALLATION_TOKEN_FILE": str(installation),
        "REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED": "true",
    }
    settings = Settings.from_env(env)
    assert settings.model_api_key == "sk-test-12345678"
    local_env = dict(env)
    local_env["REPORELAY_MODEL_BACKEND"] = "lmstudio"
    with pytest.raises(ConfigurationError, match="requires the deepseek backend"):
        Settings.from_env(local_env)
    key.chmod(0o644)
    with pytest.raises(ConfigurationError, match="restricted regular file"):
        Settings.from_env(env)
