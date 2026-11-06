from __future__ import annotations

from pathlib import Path

from sqlalchemy.engine import make_url

from reporelay.adapters import AuthorizationResult, Permission
from reporelay.config import PHASE2_PROFILE, DatabaseConfig, Settings
from reporelay.domain import NormalizedEvent
from reporelay.policy import evaluate_github


class FakeProvider:
    def __init__(self, result: AuthorizationResult | None = None) -> None:
        self.result = result or AuthorizationResult(
            Permission.ALLOWED, "AUTHORIZED_GITHUB"
        )
        self.called = False

    def authorize(self, event: NormalizedEvent) -> AuthorizationResult:
        self.called = True
        return self.result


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
        source_id="policy-test",
        execution_profile=PHASE2_PROFILE,
        github_backend="github_readonly",
        model_backend="disabled",
        github_installation_id=177766947,
        github_repository_owner="drowsy111",
        github_repository_name="agent-demo",
        github_installation_token_file=str(token),
        github_token_read_only_attested=True,
    )


def _event(**overrides: object) -> NormalizedEvent:
    values: dict[str, object] = {
        "event_type": "issues",
        "action": "labeled",
        "repository_id": 1442683496,
        "issue_number": 1,
        "issue_state": "open",
        "is_pull_request": False,
        "label": "agent:fix",
        "sender_id": 165166781,
        "sender_type": "User",
        "sender_is_ghost": False,
        "installation_id": 177766947,
        "sender_login": "drowsy111",
    }
    values.update(overrides)
    return NormalizedEvent(**values)  # type: ignore[arg-type]


def test_allowed_event_calls_github_provider(tmp_path: Path) -> None:
    provider = FakeProvider()
    decision = evaluate_github(_event(), _settings(tmp_path), provider)
    assert decision.outcome == "accepted"
    assert decision.reason == "AUTHORIZED_GITHUB"
    assert provider.called is True


def test_non_allowed_user_is_rejected_without_github_call(tmp_path: Path) -> None:
    provider = FakeProvider()
    decision = evaluate_github(_event(sender_id=999), _settings(tmp_path), provider)
    assert decision.outcome == "rejected"
    assert decision.reason == "ACTOR_NOT_ALLOWED"
    assert provider.called is False


def test_ghost_actor_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(sender_is_ghost=True, sender_login="ghost"),
        _settings(tmp_path),
        FakeProvider(),
    )
    assert decision.reason == "UNTRUSTED_ACTOR"


def test_bot_actor_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(sender_type="Bot"), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "UNTRUSTED_ACTOR"


def test_wrong_repository_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(repository_id=1), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "REPOSITORY_NOT_ALLOWED"


def test_wrong_installation_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(installation_id=1), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "INSTALLATION_NOT_ALLOWED"


def test_wrong_label_is_ignored(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(label="other"), _settings(tmp_path), FakeProvider()
    )
    assert decision.outcome == "ignored"
    assert decision.reason == "LABEL_NOT_MATCHED"


def test_refactor_label_is_accepted_in_phase_two(tmp_path: Path) -> None:
    provider = FakeProvider()
    decision = evaluate_github(
        _event(label="agent:refactor"), _settings(tmp_path), provider
    )
    assert decision.outcome == "accepted"
    assert decision.reason == "AUTHORIZED_GITHUB"
    assert provider.called is True


def test_closed_issue_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(issue_state="closed"), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "ISSUE_NOT_OPEN"


def test_pull_request_is_ignored(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(is_pull_request=True), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "PULL_REQUEST_NOT_SUPPORTED"


def test_non_labeled_action_is_ignored(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(action="unlabeled"), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "EVENT_NOT_TARGETED"


def test_invalid_login_is_rejected(tmp_path: Path) -> None:
    decision = evaluate_github(
        _event(sender_login="bad login!"), _settings(tmp_path), FakeProvider()
    )
    assert decision.reason == "ACTOR_LOGIN_INVALID"


def test_github_denial_is_recorded(tmp_path: Path) -> None:
    provider = FakeProvider(AuthorizationResult(Permission.DENIED, "PERMISSION_DENIED"))
    decision = evaluate_github(_event(), _settings(tmp_path), provider)
    assert decision.outcome == "rejected"
    assert decision.reason == "PERMISSION_DENIED"


def test_github_unavailable_is_blocked(tmp_path: Path) -> None:
    provider = FakeProvider(
        AuthorizationResult(
            Permission.UNAVAILABLE,
            "GITHUB_API_UNAVAILABLE",
            retry_after_seconds=5,
            retryable=True,
        )
    )
    decision = evaluate_github(_event(), _settings(tmp_path), provider)
    assert decision.outcome == "blocked"
    assert decision.reason == "GITHUB_API_UNAVAILABLE"
    assert decision.retry_after_seconds == 5
    assert decision.retryable is True
