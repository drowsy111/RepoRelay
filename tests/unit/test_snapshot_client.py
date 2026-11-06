from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from reporelay.config import PHASE2_PROFILE, DatabaseConfig, Settings
from reporelay.github_snapshot import (
    GitHubSnapshotClient,
    SnapshotResponse,
    SnapshotSourceError,
)
from reporelay.snapshot import SnapshotLimits

_API_HOST = "api.github.com"
_DOWNLOAD_HOST = "codeload.github.com"


class FakeTransport:
    def __init__(self, response: SnapshotResponse | Exception) -> None:
        self.response = response
        self.calls: list[tuple[str, str | None]] = []

    def get(self, path: str, token: str | None) -> SnapshotResponse:
        self.calls.append((path, token))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _response(
    status: int,
    body: bytes = b"",
    *,
    location: str | None = None,
    retry_after: str | None = None,
    rate_remaining: str | None = None,
    rate_reset: str | None = None,
) -> SnapshotResponse:
    return SnapshotResponse(
        status=status,
        body=body,
        location=location,
        retry_after=retry_after,
        rate_remaining=rate_remaining,
        rate_reset=rate_reset,
    )


def _settings(tmp_path: Path) -> Settings:
    token = tmp_path / "installation-token"
    token.write_text("test-token", encoding="ascii")
    token.chmod(0o600)
    return Settings(
        database=DatabaseConfig(
            url=make_url("postgresql+psycopg://user:password@127.0.0.1/db"),
            schema="public",
        ),
        webhook_secret=b"a" * 16,
        operator_token=b"b" * 16,
        allowed_repository_ids=frozenset({1442683496}),
        allowed_user_ids=frozenset({165166781}),
        source_id="snapshot-test",
        execution_profile=PHASE2_PROFILE,
        github_backend="github_readonly",
        model_backend="disabled",
        github_installation_id=177766947,
        github_repository_owner="drowsy111",
        github_repository_name="agent-demo",
        github_installation_token_file=str(token),
        github_token_read_only_attested=True,
    )


def _limits() -> SnapshotLimits:
    return SnapshotLimits(
        compressed_bytes=1024,
        archive_bytes=4096,
        entries=10,
        file_bytes=1024,
        total_file_bytes=4096,
    )


def _client(
    settings: Settings,
    api: FakeTransport,
    download: FakeTransport | None = None,
) -> GitHubSnapshotClient:
    def factory(host: str, max_bytes: int) -> FakeTransport:
        assert max_bytes > 0
        return api if host == _API_HOST else download or api

    return GitHubSnapshotClient(settings, transport_factory=factory)


def test_resolves_base_sha(tmp_path: Path) -> None:
    api = FakeTransport(_response(200, b'{"commit":{"sha":"' + b"a" * 40 + b'"}}'))
    client = _client(_settings(tmp_path), api)
    assert client.resolve_base_sha("main") == "a" * 40
    assert api.calls[0][1] == "test-token"


def test_fetches_redirected_snapshot_without_token(tmp_path: Path) -> None:
    api = FakeTransport(
        _response(
            302,
            location=(
                "https://codeload.github.com/drowsy111/agent-demo/legacy.tar.gz/abc"
            ),
        )
    )
    download = FakeTransport(_response(200, b"snapshot-bytes"))
    client = _client(_settings(tmp_path), api, download)
    assert client.fetch_snapshot("a" * 40, _limits()) == b"snapshot-bytes"
    assert download.calls[0][1] is None


def test_rejects_unapproved_redirect(tmp_path: Path) -> None:
    api = FakeTransport(_response(302, location="https://evil.example/snapshot"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_snapshot("a" * 40, _limits())
    assert caught.value.reason == "GITHUB_REDIRECT_DENIED"
    assert caught.value.retryable is False


def test_rejects_missing_snapshot_response(tmp_path: Path) -> None:
    api = FakeTransport(_response(404, b"{}"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_snapshot("a" * 40, _limits())
    assert caught.value.reason == "GITHUB_NOT_FOUND"
    assert caught.value.retryable is False
    assert caught.value.upstream_status == 404


def test_rejects_invalid_branch_sha(tmp_path: Path) -> None:
    api = FakeTransport(_response(200, b'{"commit":{"sha":"not-a-sha"}}'))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.resolve_base_sha("main")
    assert caught.value.reason == "GITHUB_RESPONSE_INVALID"
    assert caught.value.retryable is False


def test_rejects_oversized_snapshot(tmp_path: Path) -> None:
    api = FakeTransport(_response(200, b"x" * 1025))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_snapshot("a" * 40, _limits())
    assert caught.value.reason == "GITHUB_RESPONSE_TOO_LARGE"
    assert caught.value.retryable is False


def test_network_error_is_retryable(tmp_path: Path) -> None:
    api = FakeTransport(OSError("connection reset"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.resolve_base_sha("main")
    assert caught.value.reason == "GITHUB_NETWORK_UNAVAILABLE"
    assert caught.value.retryable is True
    assert caught.value.upstream_status is None


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_retryable(tmp_path: Path, status: int) -> None:
    api = FakeTransport(_response(status, b"{}"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_issue_text(42)
    assert caught.value.reason == "GITHUB_API_UNAVAILABLE"
    assert caught.value.retryable is True
    assert caught.value.upstream_status == status


def test_rate_limit_retry_after_is_preserved(tmp_path: Path) -> None:
    api = FakeTransport(_response(503, b"{}", retry_after="17"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.resolve_base_sha("main")
    assert caught.value.reason == "GITHUB_API_UNAVAILABLE"
    assert caught.value.retry_after_seconds == 17


def test_forbidden_with_rate_limit_evidence_is_retryable(tmp_path: Path) -> None:
    api = FakeTransport(
        _response(403, b"{}", rate_remaining="0", rate_reset="9999999999")
    )
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_snapshot("a" * 40, _limits())
    assert caught.value.reason == "GITHUB_RATE_LIMITED"
    assert caught.value.retryable is True
    assert caught.value.retry_after_seconds > 0


def test_forbidden_without_rate_limit_evidence_is_permanent(
    tmp_path: Path,
) -> None:
    api = FakeTransport(_response(403, b"{}"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.fetch_issue_text(42)
    assert caught.value.reason == "GITHUB_PERMISSION_DENIED"
    assert caught.value.retryable is False


def test_invalid_json_is_permanent(tmp_path: Path) -> None:
    api = FakeTransport(_response(200, b"not-json"))
    client = _client(_settings(tmp_path), api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.resolve_base_sha("main")
    assert caught.value.reason == "GITHUB_RESPONSE_INVALID"
    assert caught.value.retryable is False


def test_missing_token_file_is_permanent(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    Path(str(settings.github_installation_token_file)).unlink()
    api = FakeTransport(_response(200, b"{}"))
    client = _client(settings, api)
    with pytest.raises(SnapshotSourceError) as caught:
        client.resolve_base_sha("main")
    assert caught.value.reason == "GITHUB_TOKEN_UNAVAILABLE"
    assert caught.value.retryable is False
