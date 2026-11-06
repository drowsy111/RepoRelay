from dataclasses import replace

import pytest
from sqlalchemy.engine import URL

from reporelay.adapters import FakeGitHub, FakePermissionProvider, ShadowWriteForbidden
from reporelay.config import ConfigurationError, DatabaseConfig, Settings
from reporelay.domain import (
    InvalidTransition,
    NormalizedEvent,
    TicketState,
    require_transition,
)
from reporelay.policy import evaluate
from reporelay.security import verify_operator, verify_webhook_signature


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database=DatabaseConfig(
            url=URL.create(
                "postgresql+psycopg",
                username="test",
                password="test-password",
                host="127.0.0.1",
                database="test",
            ),
            schema="test_schema",
        ),
        webhook_secret=b"It's a Secret to Everybody",
        operator_token=b"phase-one-test-operator-token",
        allowed_repository_ids=frozenset({1001}),
        allowed_user_ids=frozenset({2001}),
    )


def event(**changes: object) -> NormalizedEvent:
    original = NormalizedEvent(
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
    )
    return replace(original, **changes)


def test_official_webhook_vector_and_tampering() -> None:
    secret = b"It's a Secret to Everybody"
    signature = (
        "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    )
    assert verify_webhook_signature(b"Hello, World!", signature, secret)
    assert not verify_webhook_signature(b"Hello, world!", signature, secret)
    assert not verify_webhook_signature(b"Hello, World!", None, secret)
    assert not verify_webhook_signature(b"Hello, World!", "sha256=invalid", secret)


def test_operator_authentication_is_separate(settings: Settings) -> None:
    assert verify_operator(
        "Bearer phase-one-test-operator-token", settings.operator_token
    )
    assert not verify_operator(
        "Bearer It's a Secret to Everybody", settings.operator_token
    )
    assert not verify_operator(None, settings.operator_token)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("queued", TicketState.RUNNING),
        ("running", TicketState.SHADOW_COMPLETED),
        ("running", TicketState.QUEUED),
        ("blocked", TicketState.QUEUED),
        ("failed", TicketState.QUEUED),
    ],
)
def test_allowed_state_transitions(current: str, target: TicketState) -> None:
    require_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("queued", TicketState.SHADOW_COMPLETED),
        ("shadow_completed", TicketState.QUEUED),
        ("cancelled", TicketState.RUNNING),
        ("unknown", TicketState.RUNNING),
    ],
)
def test_illegal_state_transitions(current: str, target: TicketState) -> None:
    with pytest.raises(InvalidTransition):
        require_transition(current, target)


def test_settings_fail_closed(settings: Settings) -> None:
    for changes in (
        {"publish_enabled": True},
        {"mode": "live"},
        {"github_backend": "real"},
        {"model_backend": "real"},
        {"operator_token": settings.webhook_secret},
        {"heartbeat_seconds": settings.lease_seconds},
        {"max_attempts": 0},
    ):
        with pytest.raises(ConfigurationError):
            replace(settings, **changes)
    with pytest.raises(ConfigurationError):
        replace(settings.database, schema="public; DROP SCHEMA public")
    with pytest.raises(ConfigurationError):
        replace(
            settings,
            webhook_secret=b"same-valid-token-for-both",
            operator_token=b"same-valid-token-for-both",
        )
    with pytest.raises(ConfigurationError):
        replace(settings, operator_token=b"invalid bearer token with spaces")


@pytest.mark.parametrize(
    ("changes", "outcome", "reason"),
    [
        ({}, "accepted", "AUTHORIZED_SIMULATION"),
        ({"repository_id": 1002}, "rejected", "REPOSITORY_NOT_ALLOWED"),
        ({"sender_id": 2002}, "rejected", "ACTOR_NOT_ALLOWED"),
        ({"sender_type": "Bot"}, "rejected", "UNTRUSTED_ACTOR"),
        ({"sender_is_ghost": True}, "rejected", "UNTRUSTED_ACTOR"),
        ({"label": "other"}, "ignored", "LABEL_NOT_MATCHED"),
        ({"is_pull_request": True}, "ignored", "PULL_REQUEST_NOT_SUPPORTED"),
        ({"issue_state": "closed"}, "rejected", "ISSUE_NOT_OPEN"),
    ],
)
def test_policy_is_explicit(
    settings: Settings, changes: dict[str, object], outcome: str, reason: str
) -> None:
    permissions = FakePermissionProvider(
        settings.allowed_repository_ids, settings.allowed_user_ids
    )
    assert evaluate(event(**changes), settings, permissions).outcome == outcome
    assert evaluate(event(**changes), settings, permissions).reason == reason


def test_permission_unavailable_and_empty_allowlists_fail_closed(
    settings: Settings,
) -> None:
    unavailable = FakePermissionProvider(
        frozenset({1001}), frozenset({2001}), available=False
    )
    assert evaluate(event(), settings, unavailable).reason == "PERMISSION_UNAVAILABLE"
    empty = replace(settings, allowed_repository_ids=frozenset())
    assert evaluate(event(), empty, unavailable).reason == "REPOSITORY_NOT_ALLOWED"


def test_fake_github_rejects_writes() -> None:
    with pytest.raises(ShadowWriteForbidden):
        FakeGitHub().write()
