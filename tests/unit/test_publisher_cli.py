from __future__ import annotations

import pytest

from reporelay.publisher import publisher_policy_from_env


def _env(**overrides: str) -> dict[str, str]:
    values = {
        "REPORELAY_PUBLISHER_OWNER": "drowsy111",
        "REPORELAY_PUBLISHER_REPOSITORY": "agent-demo",
        "REPORELAY_PUBLISHER_REPOSITORY_ID": "1442683496",
        "REPORELAY_PUBLISHER_ALLOWED_PATHS": '["calc.py"]',
        "REPORELAY_PUBLISHER_FORBIDDEN_PATHS": '["test_calc.py", ".github/**"]',
        "REPORELAY_PUBLISHER_REVIEWERS": '["drowsy111"]',
    }
    values.update(overrides)
    return values


def test_policy_from_env() -> None:
    policy = publisher_policy_from_env(_env())
    assert policy.owner == "drowsy111"
    assert policy.repository == "agent-demo"
    assert policy.repository_id == 1442683496
    assert policy.base_branch == "main"
    assert policy.allowed_paths == ("calc.py",)
    assert policy.forbidden_paths == ("test_calc.py", ".github/**")
    assert policy.reviewers == ("drowsy111",)


def test_policy_defaults() -> None:
    policy = publisher_policy_from_env(
        {
            "REPORELAY_PUBLISHER_OWNER": "drowsy111",
            "REPORELAY_PUBLISHER_REPOSITORY": "agent-demo",
            "REPORELAY_PUBLISHER_REPOSITORY_ID": "1442683496",
        }
    )
    assert policy.allowed_paths == ("calc.py",)
    assert policy.branch_prefix == "reporelay/fix-issue-"
    assert policy.max_patch_bytes == 65536


def test_missing_owner_is_rejected() -> None:
    with pytest.raises(ValueError):
        publisher_policy_from_env(
            {
                "REPORELAY_PUBLISHER_REPOSITORY": "agent-demo",
                "REPORELAY_PUBLISHER_REPOSITORY_ID": "1442683496",
            }
        )


def test_invalid_repository_id_is_rejected() -> None:
    with pytest.raises(ValueError):
        publisher_policy_from_env(
            _env(REPORELAY_PUBLISHER_REPOSITORY_ID="not-a-number")
        )


def test_invalid_path_json_is_rejected() -> None:
    with pytest.raises(ValueError):
        publisher_policy_from_env(_env(REPORELAY_PUBLISHER_ALLOWED_PATHS="not-json"))
