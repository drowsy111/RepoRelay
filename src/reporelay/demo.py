from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import secrets
import sys
import time
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

from reporelay.config import PHASE1_PROFILE, ConfigurationError, Settings


class DemoError(RuntimeError):
    pass


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        content = response.read(1024 * 1024 + 1)
        if response.status >= 300:
            raise DemoError(f"local API returned HTTP {response.status}")
        if len(content) > 1024 * 1024:
            raise DemoError("local API response is too large")
        try:
            data = json.loads(content)
        except (UnicodeDecodeError, ValueError) as exc:
            raise DemoError("local API returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise DemoError("local API returned an unexpected response")
        return data
    finally:
        connection.close()


def run_demo(settings: Settings, port: int, timeout: float) -> dict[str, Any]:
    if settings.execution_profile != PHASE1_PROFILE:
        raise DemoError("the simulation demo is restricted to phase one")
    if not settings.allowed_repository_ids or not settings.allowed_user_ids:
        raise DemoError("configure a synthetic repository and user in the allow-lists")
    if not 1 <= port <= 65535 or not 0 < timeout <= 120:
        raise DemoError("invalid demo port or timeout")

    issue_number = secrets.randbelow(2**31 - 1) + 1
    delivery_id = f"demo-{uuid4().hex}"
    payload = {
        "action": "labeled",
        "repository": {"id": min(settings.allowed_repository_ids)},
        "issue": {
            "number": issue_number,
            "state": "open",
            "body": "Synthetic issue for the local shadow-mode demo.",
        },
        "sender": {
            "id": min(settings.allowed_user_ids),
            "type": "User",
            "login": "synthetic-operator",
        },
        "label": {"name": settings.trigger_label},
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret, body, hashlib.sha256).hexdigest()
    _request(
        port,
        "POST",
        "/webhooks/github",
        body,
        {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": f"sha256={signature}",
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": "issues",
        },
    )
    auth = {"Authorization": f"Bearer {settings.operator_token.decode('ascii')}"}
    query = urlencode({"source_id": settings.source_id, "delivery_id": delivery_id})
    deadline = time.monotonic() + timeout
    event: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        event = _request(port, "GET", f"/events?{query}", headers=auth)
        decision = event.get("decision")
        if isinstance(decision, dict):
            if decision.get("outcome") != "accepted":
                raise DemoError(
                    f"simulated event was not accepted: {decision.get('reason_code')}"
                )
            break
        time.sleep(0.2)
    else:
        raise DemoError("timed out waiting for the local Router")

    ticket_id = event.get("ticket_id") if event is not None else None
    try:
        ticket_uuid = UUID(ticket_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise DemoError("accepted event has no valid ticket ID") from exc
    while time.monotonic() < deadline:
        ticket = _request(port, "GET", f"/tickets/{ticket_uuid}", headers=auth)
        state = ticket.get("state")
        if state == "shadow_completed":
            return {"event": event, "ticket": ticket}
        if state in {"blocked", "failed", "cancelled"}:
            raise DemoError(
                f"simulation ended in state {state}: {ticket.get('reason_code')}"
            )
        time.sleep(0.2)
    raise DemoError("timed out waiting for the local Worker")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Send a synthetic event to the local shadow service"
    )
    parser.add_argument("--port", type=int, default=8000, help="local API port")
    parser.add_argument(
        "--timeout", type=float, default=30, help="maximum wait in seconds"
    )
    args = parser.parse_args()
    try:
        result = run_demo(Settings.from_env(), args.port, args.timeout)
    except (ConfigurationError, DemoError, OSError) as exc:
        print(f"Demo failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
