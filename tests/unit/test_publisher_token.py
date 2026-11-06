from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reporelay.publisher_token import (
    PublisherTokenConfig,
    PublisherTokenError,
    _metadata_valid,
    publisher_token_config_from_env,
)


def _config(tmp_path: Path) -> PublisherTokenConfig:
    key = tmp_path / "publisher.pem"
    key.write_text("dummy", encoding="ascii")
    key.chmod(0o600)
    return PublisherTokenConfig(
        app_id=5622605,
        installation_id=178802722,
        private_key_file=str(key),
        token_file=str(tmp_path / "token"),
        metadata_file=str(tmp_path / "metadata.json"),
        repository="agent-demo",
        repository_id=1442683496,
        audit_log=str(tmp_path / "audit.log"),
    )


def _write_token(
    config: PublisherTokenConfig, *, expires: datetime, fingerprint: str | None = None
) -> None:
    token = "token-value"
    Path(config.token_file).write_text(token + "\n", encoding="ascii")
    Path(config.token_file).chmod(0o600)
    if fingerprint is None:
        fingerprint = hashlib.sha256(token.encode()).hexdigest()[:16]
    metadata = {
        "app_id": 5622605,
        "installation_id": 178802722,
        "repository": "agent-demo",
        "repository_id": 1442683496,
        "repositories": ["drowsy111/agent-demo"],
        "permissions": {
            "contents": "write",
            "metadata": "read",
            "pull_requests": "write",
        },
        "expires_at": expires.isoformat(),
        "issued_at": datetime.now(UTC).isoformat(),
        "token_sha256_prefix": fingerprint,
    }
    Path(config.metadata_file).write_text(json.dumps(metadata), encoding="utf-8")
    Path(config.metadata_file).chmod(0o600)


def test_config_from_env(tmp_path: Path) -> None:
    key = tmp_path / "publisher.pem"
    key.write_text("dummy", encoding="ascii")
    key.chmod(0o600)
    config = publisher_token_config_from_env(
        {
            "REPORELAY_PUBLISHER_APP_ID": "5622605",
            "REPORELAY_PUBLISHER_INSTALLATION_ID": "178802722",
            "REPORELAY_PUBLISHER_PRIVATE_KEY_FILE": str(key),
            "REPORELAY_PUBLISHER_TOKEN_FILE": str(tmp_path / "token"),
            "REPORELAY_PUBLISHER_TOKEN_METADATA_FILE": str(tmp_path / "metadata.json"),
            "REPORELAY_PUBLISHER_REPOSITORY": "agent-demo",
            "REPORELAY_PUBLISHER_REPOSITORY_ID": "1442683496",
        }
    )
    assert config.app_id == 5622605
    assert config.installation_id == 178802722
    assert config.repository == "agent-demo"


def test_valid_metadata_is_reused(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_token(config, expires=datetime.now(UTC) + timedelta(hours=1))
    state = _metadata_valid(config)
    assert state is not None
    assert state.refreshed is False
    assert state.repositories == ("drowsy111/agent-demo",)


def test_expired_metadata_is_rejected(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_token(config, expires=datetime.now(UTC) - timedelta(seconds=1))
    assert _metadata_valid(config) is None


def test_wrong_fingerprint_is_rejected(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_token(
        config,
        expires=datetime.now(UTC) + timedelta(hours=1),
        fingerprint="0" * 16,
    )
    assert _metadata_valid(config) is None


def test_missing_config_is_rejected() -> None:
    with pytest.raises(PublisherTokenError):
        publisher_token_config_from_env({})
