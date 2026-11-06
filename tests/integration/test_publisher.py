from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reporelay.config import PHASE2_PROFILE
from reporelay.github_write import GitHubWriteUnavailable
from reporelay.models import (
    AuditRecord,
    Evidence,
    IssueGuard,
    Operation,
    Subscription,
    Ticket,
)
from reporelay.publisher import PublisherPolicy, publish_ticket
from tests.conftest import DatabaseFixture

_BASE = "a" * 40
_BASELINE_TREE = "b" * 64
_CANDIDATE_TREE = "c" * 64
_PATCH = "def add(a: int, b: int) -> int:\n    return a + b\n"


@pytest.fixture(autouse=True)
def _cleanup_publisher_rows(database: DatabaseFixture) -> Iterator[None]:
    yield
    with database.engine.begin() as connection:
        for table in (
            "evidence",
            "subscription",
            "operation",
            "audit",
            "ticket",
            "issue_guard",
        ):
            connection.exec_driver_sql(f'DELETE FROM "{table}"')


class FakeWriteClient:
    def __init__(
        self,
        *,
        existing_pr: dict[str, Any] | None = None,
        fail_on: str | None = None,
    ) -> None:
        self.existing_pr = existing_pr
        self.fail_on = fail_on
        self.calls: list[tuple[str, ...]] = []

    def _record(self, name: str, *args: object) -> None:
        self.calls.append((name, *args))
        if self.fail_on == name:
            raise GitHubWriteUnavailable("simulated unknown write")

    def find_pull_request(self, head: str, base: str) -> dict[str, Any] | None:
        self._record("find_pull_request", head, base)
        return self.existing_pr

    def get_commit(self, sha: str) -> dict[str, Any]:
        self._record("get_commit", sha)
        tree = "d" * 40 if sha == "1" * 40 else "e" * 40
        return {"sha": sha, "tree": {"sha": tree}}

    def get_branch(self, branch: str) -> str | None:
        self._record("get_branch", branch)
        return None

    def create_blob(self, content: bytes) -> str:
        self._record("create_blob", content)
        return "b" * 40

    def create_tree(self, base_tree: str, entries: list[dict[str, str]]) -> str:
        self._record("create_tree", base_tree, entries)
        return "d" * 40

    def create_commit(self, message: str, tree: str, parents: list[str]) -> str:
        self._record("create_commit", message, tree, parents)
        return "1" * 40

    def create_ref(self, branch: str, sha: str) -> dict[str, Any]:
        self._record("create_ref", branch, sha)
        return {"ref": f"refs/heads/{branch}", "object": {"sha": sha}}

    def create_pull_request(
        self, title: str, head: str, base: str, body: str
    ) -> dict[str, Any]:
        self._record("create_pull_request", title, head, base, body)
        return {
            "number": 7,
            "html_url": "https://example.invalid/pull/7",
            "head": {"sha": "1" * 40},
            "base": {"ref": "main"},
        }


def _seed(database: DatabaseFixture) -> tuple[str, Any]:
    ticket_id = uuid4()
    with Session(database.engine) as session, session.begin():
        session.add(
            IssueGuard(
                execution_profile=PHASE2_PROFILE,
                repository_id=1442683496,
                issue_number=42,
                generation=1,
            )
        )
        session.add(
            Ticket(
                id=ticket_id,
                execution_profile=PHASE2_PROFILE,
                source_id="publisher-test",
                repository_id=1442683496,
                issue_number=42,
                generation=1,
                state="shadow_completed",
                mode="shadow",
                reason_code="CANDIDATE_NEEDS_HUMAN_REVIEW",
                base_sha=_BASE,
                result="candidate_needs_human_review",
                version=0,
                run_number=1,
                lease_sequence=0,
            )
        )
        session.flush()
        session.add(
            Evidence(
                id=uuid4(),
                ticket_id=ticket_id,
                kind="baseline_reproduction",
                status="failed_as_expected",
                exit_code=1,
                base_sha=_BASE,
                finished_at=datetime.now(UTC),
                detail={"tree_digest": _BASELINE_TREE},
            )
        )
        session.add(
            Evidence(
                id=uuid4(),
                ticket_id=ticket_id,
                kind="candidate_test",
                status="passed",
                exit_code=0,
                base_sha=_BASE,
                candidate_tree_digest=_CANDIDATE_TREE,
                finished_at=datetime.now(UTC),
                detail={"tree_digest": _CANDIDATE_TREE, "patch_path": "calc.py"},
                candidate_patch={"path": "calc.py", "content": _PATCH},
            )
        )
    policy = PublisherPolicy(
        owner="drowsy111",
        repository="agent-demo",
        repository_id=1442683496,
    )
    return ticket_id, policy


def test_publish_creates_pr_subscription_and_operation(
    database: DatabaseFixture,
) -> None:
    ticket_id, policy = _seed(database)
    client = FakeWriteClient()
    result = publish_ticket(database.engine, policy, ticket_id, client)
    assert result.status == "published"
    assert result.pr_number == 7
    assert result.branch == f"reporelay/fix-issue-42-{ticket_id.hex[:8]}"
    with Session(database.engine) as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "awaiting_review"
        assert ticket.result == "pull_request_created"
        subscription = session.scalar(
            select(Subscription).where(Subscription.ticket_id == ticket_id)
        )
        assert subscription is not None
        assert subscription.pr_number == 7
        assert subscription.branch == result.branch
        operation = session.scalar(
            select(Operation).where(
                Operation.ticket_id == ticket_id,
                Operation.status == "confirmed",
            )
        )
        assert operation is not None
        assert operation.external_id == "7"
        assert operation.result is not None
        assert operation.result["pr_number"] == 7
        audits = session.scalars(
            select(AuditRecord).where(AuditRecord.ticket_id == ticket_id)
        ).all()
        assert any(item.action == "publish_completed" for item in audits)
    names = [call[0] for call in client.calls]
    assert "create_blob" in names
    assert "create_tree" in names
    assert "create_commit" in names
    assert "create_ref" in names
    assert "create_pull_request" in names
    assert "merge" not in names


def test_gate_denial_writes_nothing(
    database: DatabaseFixture,
) -> None:
    ticket_id, policy = _seed(database)
    with Session(database.engine) as session, session.begin():
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        ticket.result = "not_reproduced"
    client = FakeWriteClient()
    result = publish_ticket(database.engine, policy, ticket_id, client)
    assert result.status == "denied"
    assert result.reason == "RESULT_NOT_CANDIDATE"
    assert client.calls == []
    with Session(database.engine) as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "shadow_completed"
        operation = session.scalar(
            select(Operation).where(
                Operation.ticket_id == ticket_id,
                Operation.status == "failed",
            )
        )
        assert operation is not None


def test_recheck_denial_writes_nothing(
    database: DatabaseFixture,
) -> None:
    ticket_id, policy = _seed(database)
    client = FakeWriteClient()
    result = publish_ticket(
        database.engine,
        policy,
        ticket_id,
        client,
        recheck=lambda: False,
    )
    assert result.status == "denied"
    assert result.reason == "AUTHORIZATION_REVOKED"
    assert client.calls == []
    with Session(database.engine) as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "shadow_completed"


def test_unknown_write_blocks_without_subscription(
    database: DatabaseFixture,
) -> None:
    ticket_id, policy = _seed(database)
    client = FakeWriteClient(fail_on="create_ref")
    result = publish_ticket(database.engine, policy, ticket_id, client)
    assert result.status == "unknown"
    assert result.reason == "PUBLISH_UNKNOWN"
    with Session(database.engine) as session:
        ticket = session.get(Ticket, ticket_id)
        assert ticket is not None
        assert ticket.state == "blocked"
        assert ticket.result == "publish_blocked"
        subscription = session.scalar(
            select(Subscription).where(Subscription.ticket_id == ticket_id)
        )
        assert subscription is None
        operation = session.scalar(
            select(Operation).where(
                Operation.ticket_id == ticket_id,
                Operation.status == "unknown",
            )
        )
        assert operation is not None


def test_existing_pr_is_reused_without_duplicate_writes(
    database: DatabaseFixture,
) -> None:
    ticket_id, policy = _seed(database)
    existing = {
        "number": 9,
        "html_url": "https://example.invalid/pull/9",
        "head": {"sha": "2" * 40},
        "base": {"ref": "main"},
    }
    client = FakeWriteClient(existing_pr=existing)
    result = publish_ticket(database.engine, policy, ticket_id, client)
    assert result.status == "published"
    assert result.pr_number == 9
    names = [call[0] for call in client.calls]
    assert "create_blob" not in names
    assert "create_tree" not in names
    assert "create_commit" not in names
    assert "create_ref" not in names
    assert "create_pull_request" not in names
    with Session(database.engine) as session:
        subscription = session.scalar(
            select(Subscription).where(Subscription.ticket_id == ticket_id)
        )
        assert subscription is not None
        assert subscription.pr_number == 9


def test_policy_has_reviewer_and_no_merge_api(
    database: DatabaseFixture,
) -> None:
    _ticket_id, policy = _seed(database)
    assert policy.base_branch == "main"
    assert policy.reviewers == ("drowsy111",)
    assert not hasattr(FakeWriteClient(), "merge")
