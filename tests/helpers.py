import hashlib
import hmac
import json
from typing import Any

from fastapi.testclient import TestClient

from tests.conftest import DatabaseFixture


def event_body(
    *,
    repository_id: int = 1001,
    issue_number: int = 42,
    sender_id: int = 2001,
    sender_type: str = "User",
    sender_login: str = "synthetic-user",
    label: str = "agent:fix",
    text: str = "虚构 issue，不运行此内容",
) -> bytes:
    event: dict[str, Any] = {
        "action": "labeled",
        "repository": {"id": repository_id},
        "issue": {"number": issue_number, "state": "open", "body": text},
        "sender": {"id": sender_id, "type": sender_type, "login": sender_login},
        "label": {"name": label},
    }
    return json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()


def phase2_body(
    issue_number: int = 42,
    installation_id: int = 3001,
    label: str = "agent:fix",
) -> bytes:
    payload = json.loads(event_body(issue_number=issue_number, label=label))
    payload["installation"] = {"id": installation_id}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def headers(database: DatabaseFixture, body: bytes, delivery_id: str) -> dict[str, str]:
    signature = hmac.new(
        database.settings.webhook_secret, body, hashlib.sha256
    ).hexdigest()
    return {
        "X-Hub-Signature-256": f"sha256={signature}",
        "X-GitHub-Delivery": delivery_id,
        "X-GitHub-Event": "issues",
        "Content-Type": "application/json",
    }


def send(
    client: TestClient, database: DatabaseFixture, body: bytes, delivery_id: str
) -> Any:
    return client.post(
        "/webhooks/github", content=body, headers=headers(database, body, delivery_id)
    )


def operator_headers(database: DatabaseFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {database.settings.operator_token.decode()}"}
