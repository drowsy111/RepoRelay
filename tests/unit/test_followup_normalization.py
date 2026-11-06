from __future__ import annotations

from reporelay.domain import NormalizedEvent

_REPOSITORY = {"id": 1442683496}
_INSTALLATION = {"id": 177766947}
_SENDER = {"id": 165166781, "type": "User", "login": "drowsy111"}
_HEAD = "a" * 40
_BASE = "b" * 40


def test_pull_request_payload_is_normalized() -> None:
    event = NormalizedEvent.from_payload(
        "pull_request",
        {
            "action": "synchronize",
            "repository": _REPOSITORY,
            "installation": _INSTALLATION,
            "sender": _SENDER,
            "pull_request": {
                "number": 7,
                "state": "open",
                "merged": False,
                "head": {"sha": _HEAD},
                "base": {"sha": _BASE},
            },
        },
        include_github_identity=True,
    )
    assert event.pull_request_number == 7
    assert event.pull_request_state == "open"
    assert event.pull_request_merged is False
    assert event.pull_request_head_sha == _HEAD
    assert event.pull_request_base_sha == _BASE


def test_review_payload_is_normalized() -> None:
    event = NormalizedEvent.from_payload(
        "pull_request_review",
        {
            "action": "submitted",
            "repository": _REPOSITORY,
            "installation": _INSTALLATION,
            "sender": _SENDER,
            "pull_request": {"number": 7, "head": {"sha": _HEAD}},
            "review": {"state": "approved"},
        },
        include_github_identity=True,
    )
    assert event.pull_request_number == 7
    assert event.review_state == "approved"


def test_pull_request_review_comment_payload_is_normalized() -> None:
    event = NormalizedEvent.from_payload(
        "pull_request_review_comment",
        {
            "action": "created",
            "repository": _REPOSITORY,
            "installation": _INSTALLATION,
            "sender": _SENDER,
            "pull_request": {"number": 7, "head": {"sha": _HEAD}},
            "comment": {"body": "please fix this line"},
        },
        include_github_identity=True,
    )
    assert event.pull_request_number == 7
    assert event.pull_request_head_sha == _HEAD


def test_check_run_payload_is_normalized() -> None:
    event = NormalizedEvent.from_payload(
        "check_run",
        {
            "action": "completed",
            "repository": _REPOSITORY,
            "installation": _INSTALLATION,
            "sender": _SENDER,
            "check_run": {
                "name": "ci",
                "conclusion": "success",
                "head_sha": _HEAD,
                "pull_requests": [{"number": 7}],
            },
        },
        include_github_identity=True,
    )
    assert event.pull_request_number == 7
    assert event.pull_request_head_sha == _HEAD
    assert event.check_name == "ci"
    assert event.check_conclusion == "success"


def test_issue_comment_on_pull_request_is_normalized() -> None:
    event = NormalizedEvent.from_payload(
        "issue_comment",
        {
            "action": "created",
            "repository": _REPOSITORY,
            "installation": _INSTALLATION,
            "sender": _SENDER,
            "issue": {"number": 7, "pull_request": {}},
        },
        include_github_identity=True,
    )
    assert event.pull_request_number == 7
    assert event.is_pull_request is True
