import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.engine import URL

from reporelay.adapters import FakePermissionProvider, Permission
from reporelay.config import (
    PHASE2_PROFILE,
    ConfigurationError,
    DatabaseConfig,
    Settings,
)
from reporelay.demo import DemoError, run_demo
from reporelay.domain import NormalizedEvent
from reporelay.github_readonly import (
    GitHubHTTPSTransport,
    GitHubReadOnlyAuthorization,
    GitHubResponse,
)
from reporelay.policy import evaluate, evaluate_github


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    token_file = tmp_path / "installation-token"
    token_file.write_text("synthetic-installation-token", encoding="ascii")
    token_file.chmod(0o600)
    return Settings(
        database=DatabaseConfig(
            url=URL.create(
                "postgresql+psycopg",
                username="test",
                password="test",
                host="127.0.0.1",
                database="test",
            ),
            schema="test_schema",
        ),
        webhook_secret=b"synthetic-webhook-secret",
        operator_token=b"synthetic-operator-token",
        source_id="phase2-github",
        allowed_repository_ids=frozenset({1001}),
        allowed_user_ids=frozenset({2001}),
        execution_profile=PHASE2_PROFILE,
        github_backend="github_readonly",
        model_backend="disabled",
        github_installation_id=3001,
        github_repository_owner="example-owner",
        github_repository_name="example-repo",
        github_installation_token_file=str(token_file),
        github_token_read_only_attested=True,
    )


@pytest.fixture
def event() -> NormalizedEvent:
    return NormalizedEvent(
        event_type="issues",
        action="labeled",
        repository_id=1001,
        issue_number=42,
        issue_state="open",
        is_pull_request=False,
        label="agent:fix",
        sender_id=2001,
        sender_type="User",
        sender_is_ghost=False,
        installation_id=3001,
        sender_login="authorized-user",
    )


def json_response(value: object, status: int = 200) -> GitHubResponse:
    return GitHubResponse(status, json.dumps(value).encode())


def successful_responses() -> list[GitHubResponse]:
    return [
        json_response({"total_count": 1, "repositories": [{"id": 1001}]}),
        json_response({"id": 1001, "archived": False, "disabled": False}),
        json_response(
            {"number": 42, "state": "open", "labels": [{"name": "agent:fix"}]}
        ),
        json_response({"permission": "write", "user": {"id": 2001}}),
    ]


class RecordingTransport:
    def __init__(self, responses: list[GitHubResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def get(self, path: str, token: str) -> GitHubResponse:
        self.calls.append((path, token))
        return self.responses.pop(0)


def test_phase_one_demo_rejects_phase_two_before_sending(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_request(*args: object, **kwargs: object) -> None:
        raise AssertionError("phase-one demo must not send a phase-two event")

    monkeypatch.setattr("reporelay.demo._request", unexpected_request)
    with pytest.raises(DemoError, match="restricted to phase one"):
        run_demo(settings, port=8000, timeout=1)


def test_read_only_authorization_checks_current_github_state(
    settings: Settings, event: NormalizedEvent
) -> None:
    transport = RecordingTransport(successful_responses())
    decision = evaluate_github(
        event, settings, GitHubReadOnlyAuthorization(settings, transport)
    )

    assert decision.outcome == "accepted"
    assert decision.reason == "AUTHORIZED_GITHUB"
    assert decision.permission_source == "github"
    assert [path for path, _ in transport.calls] == [
        "/installation/repositories?per_page=100",
        "/repos/example-owner/example-repo",
        "/repos/example-owner/example-repo/issues/42",
        "/repos/example-owner/example-repo/collaborators/authorized-user/permission",
    ]


def test_refactor_label_is_authorized_when_present(
    settings: Settings, event: NormalizedEvent
) -> None:
    refactor_event = replace(event, label="agent:refactor")
    responses = successful_responses()
    responses[2] = json_response(
        {"number": 42, "state": "open", "labels": [{"name": "agent:refactor"}]}
    )
    decision = evaluate_github(
        refactor_event,
        settings,
        GitHubReadOnlyAuthorization(settings, RecordingTransport(responses)),
    )
    assert decision.outcome == "accepted"
    assert decision.reason == "AUTHORIZED_GITHUB"


def test_real_profile_rejects_simulated_authorization(
    settings: Settings, event: NormalizedEvent
) -> None:
    permissions = FakePermissionProvider(
        settings.allowed_repository_ids, settings.allowed_user_ids
    )
    with pytest.raises(ValueError, match="simulated authorization"):
        evaluate(event, settings, permissions)


@pytest.mark.parametrize(
    ("index", "response", "reason"),
    [
        (
            0,
            {"total_count": 2, "repositories": [{"id": 1001}, {"id": 1002}]},
            "INSTALLATION_SCOPE_MISMATCH",
        ),
        (
            0,
            {
                "total_count": 1,
                "repositories": [{"id": 1001, "permissions": {"push": True}}],
            },
            "INSTALLATION_WRITE_PERMISSIONS",
        ),
        (
            1,
            {"id": 9999, "archived": False, "disabled": False},
            "REPOSITORY_ID_MISMATCH",
        ),
        (2, {"number": 42, "state": "closed", "labels": []}, "ISSUE_NOT_OPEN"),
        (2, {"number": 42, "state": "open", "labels": []}, "LABEL_REMOVED"),
        (3, {"permission": "write", "user": {"id": 9999}}, "ACTOR_ID_MISMATCH"),
        (3, {"permission": "read", "user": {"id": 2001}}, "PERMISSION_DENIED"),
    ],
)
def test_changed_github_authorization_fails_closed(
    settings: Settings,
    event: NormalizedEvent,
    index: int,
    response: object,
    reason: str,
) -> None:
    responses = successful_responses()
    responses[index] = json_response(response)
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport(responses)
    ).authorize(event)
    assert result.permission == Permission.DENIED
    assert result.reason == reason


@pytest.mark.parametrize(
    "changes",
    [
        {"installation_id": 3002},
        {"sender_id": 9999},
        {"sender_login": "../other"},
        {"is_pull_request": True},
    ],
)
def test_local_policy_rejects_untrusted_identity_without_network(
    settings: Settings, event: NormalizedEvent, changes: dict[str, object]
) -> None:
    transport = RecordingTransport([])
    result = evaluate_github(
        replace(event, **changes),
        settings,
        GitHubReadOnlyAuthorization(settings, transport),
    )
    assert result.outcome in {"rejected", "ignored"}
    assert transport.calls == []


def test_invalid_responses_rate_limits_and_expired_credentials_block(
    settings: Settings, event: NormalizedEvent
) -> None:
    limited = GitHubResponse(429, b"{}", retry_after="120")
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport([limited])
    ).authorize(event)
    assert result.permission == Permission.UNAVAILABLE
    assert result.retry_after_seconds == 120

    malformed = successful_responses()
    malformed[2] = json_response({"number": 42, "state": [], "labels": []})
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport(malformed)
    ).authorize(event)
    assert result.permission == Permission.UNAVAILABLE
    assert result.reason == "GITHUB_RESPONSE_INVALID"

    assert settings.github_installation_token_file is not None
    Path(settings.github_installation_token_file).unlink()
    result = GitHubReadOnlyAuthorization(settings, RecordingTransport([])).authorize(
        event
    )
    assert result.permission == Permission.UNAVAILABLE
    assert result.reason == "GITHUB_TOKEN_UNAVAILABLE"


def test_authorization_handles_supported_labels_and_invalid_rate_limit_metadata(
    settings: Settings, event: NormalizedEvent
) -> None:
    responses = successful_responses()
    responses[2] = json_response(
        {"number": 42, "state": "open", "labels": ["agent:fix"]}
    )
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport(responses)
    ).authorize(event)
    assert result.permission == Permission.ALLOWED

    responses = successful_responses()
    responses[3] = json_response({"permission": [], "user": {"id": 2001}})
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport(responses)
    ).authorize(event)
    assert result.permission == Permission.UNAVAILABLE
    assert result.reason == "GITHUB_RESPONSE_INVALID"

    oversized_reset = GitHubResponse(
        403, b"{}", rate_remaining="0", rate_reset="9" * 10000
    )
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport([oversized_reset])
    ).authorize(event)
    assert result.permission == Permission.UNAVAILABLE
    assert result.reason == "GITHUB_RATE_LIMITED"
    assert not result.retryable
    exhausted = GitHubResponse(
        200, b"{}", rate_remaining="0", rate_reset=str(int(time.time()) + 120)
    )
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport([exhausted])
    ).authorize(event)
    assert result.reason == "GITHUB_RATE_LIMITED"
    assert result.retry_after_seconds >= 120
    forbidden = GitHubResponse(403, b"{}", rate_remaining="10")
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport([forbidden])
    ).authorize(event)
    assert result.reason == "GITHUB_FORBIDDEN_OR_RATE_LIMITED"
    assert result.retry_after_seconds == 60
    long_limit = GitHubResponse(429, b"{}", retry_after="172800")
    result = GitHubReadOnlyAuthorization(
        settings, RecordingTransport([long_limit])
    ).authorize(event)
    assert result.reason == "GITHUB_RATE_LIMITED"
    assert result.retry_after_seconds == 172800
    assert not result.retryable


def test_token_rotation_and_nonregular_file_fail_closed(
    settings: Settings, event: NormalizedEvent, tmp_path: Path
) -> None:
    assert settings.github_installation_token_file is not None
    token_file = Path(settings.github_installation_token_file)
    token_file.write_text("rotated-synthetic-token", encoding="ascii")
    transport = RecordingTransport(successful_responses())
    assert (
        GitHubReadOnlyAuthorization(settings, transport).authorize(event).permission
        == Permission.ALLOWED
    )
    assert {token for _, token in transport.calls} == {"rotated-synthetic-token"}
    fifo = tmp_path / "not-a-regular-file"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ConfigurationError):
        replace(settings, github_installation_token_file=str(fifo))


def test_real_settings_reject_insecure_or_mixed_backends(
    settings: Settings, tmp_path: Path
) -> None:
    for changes in (
        {"model_backend": "fake"},
        {"github_backend": "fake"},
        {"github_token_read_only_attested": False},
        {"publish_enabled": True},
        {"allowed_repository_ids": frozenset({1001, 1002})},
        {"github_repository_name": "../escape"},
        {"source_id": "local-github"},
    ):
        with pytest.raises(ConfigurationError):
            replace(settings, **changes)
    token = tmp_path / "installation-token"
    token.chmod(0o644)
    with pytest.raises(ConfigurationError):
        replace(settings)
    token.chmod(0o600)
    link = tmp_path / "token-link"
    link.symlink_to(token)
    with pytest.raises(ConfigurationError):
        replace(settings, github_installation_token_file=str(link))


def test_phase_two_environment_requires_explicit_token_attestation(
    settings: Settings, tmp_path: Path
) -> None:
    webhook = tmp_path / "webhook"
    operator = tmp_path / "operator"
    webhook.write_bytes(settings.webhook_secret)
    operator.write_bytes(settings.operator_token)
    webhook.chmod(0o600)
    operator.chmod(0o600)
    assert settings.github_installation_token_file is not None
    env = {
        "DATABASE_URL": "postgresql+psycopg://test:test@127.0.0.1/test",
        "REPORELAY_DATABASE_SCHEMA": "test_schema",
        "WEBHOOK_SECRET_FILE": str(webhook),
        "OPERATOR_CREDENTIAL_FILE": str(operator),
        "REPORELAY_ALLOWED_REPOSITORY_IDS": "1001",
        "REPORELAY_ALLOWED_USER_IDS": "2001",
        "REPORELAY_SOURCE_ID": "phase2-github",
        "REPORELAY_PROFILE": PHASE2_PROFILE,
        "REPORELAY_GITHUB_BACKEND": "github_readonly",
        "REPORELAY_MODEL_BACKEND": "disabled",
        "GITHUB_INSTALLATION_ID": "3001",
        "GITHUB_REPOSITORY_OWNER": "example-owner",
        "GITHUB_REPOSITORY_NAME": "example-repo",
        "GITHUB_INSTALLATION_TOKEN_FILE": settings.github_installation_token_file,
    }
    with pytest.raises(ConfigurationError, match="external verification"):
        Settings.from_env(env)
    env["REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED"] = "true"
    configured = Settings.from_env(env)
    assert configured.github_installation_id == 3001
    assert configured.allowed_repository_ids == frozenset({1001})


def test_old_event_snapshots_remain_readable(event: NormalizedEvent) -> None:
    snapshot = event.as_dict()
    del snapshot["installation_id"]
    del snapshot["sender_login"]
    restored = NormalizedEvent.from_snapshot(snapshot)
    assert restored.installation_id is None
    assert restored.sender_login is None
    assert restored.issue_number == 42


@pytest.mark.parametrize(
    "path",
    [
        "/installation/repositories?per_page=100",
        "/repos/example-owner/example-repo",
        "/repos/example-owner/example-repo/issues/42",
        "/repos/example-owner/example-repo/collaborators/authorized-user/permission",
    ],
)
def test_https_transport_only_issues_get_and_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    calls: list[tuple[str, str, str, str]] = []

    class Response:
        status = 302

        def read(self, size: int) -> bytes:
            return b"redirect"

        def getheader(self, name: str) -> None:
            return None

    class Connection:
        def __init__(self, host: str, **kwargs: object) -> None:
            self.host = host

        def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
            calls.append((self.host, method, path, headers["Authorization"]))

        def getresponse(self) -> Response:
            return Response()

        def close(self) -> None:
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", Connection)
    response = GitHubHTTPSTransport().get(path, "test-token")
    assert response.status == 302
    assert calls == [("api.github.com", "GET", path, "Bearer test-token")]


@pytest.mark.parametrize(
    "path",
    [
        "/user",
        "/installation/repositories?per_page=100&extra=1",
        "/repos/example/repo/issues/42/comments",
        "https://example.com/repos/example/repo",
        "/repos/example/repo/collaborators/../permission",
    ],
)
def test_https_transport_rejects_unlisted_paths_before_connecting(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    def forbidden_connection(*args: object, **kwargs: object) -> None:
        raise AssertionError("an unlisted path must not open a connection")

    monkeypatch.setattr("http.client.HTTPSConnection", forbidden_connection)
    with pytest.raises(ValueError, match="not allow-listed"):
        GitHubHTTPSTransport().get(path, "test-token")
