"""Structured local operations alerts with optional webhook forwarding."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_KIND = re.compile(r"[A-Z0-9_]{1,64}")
_SEVERITIES = frozenset({"info", "warning", "error", "critical"})
_MAX_DETAILS = 4096
_DEFAULT_LOG = "/var/log/reporelay/alerts.jsonl"


class AlertError(ValueError):
    pass


def _restricted_text(path: str) -> str:
    file = Path(path)
    metadata = file.stat()
    if metadata.st_mode & 0o077 or not file.is_file():
        raise AlertError("alert webhook URL file must be restricted")
    value = file.read_text(encoding="utf-8").strip()
    if not value:
        raise AlertError("alert webhook URL is empty")
    return value


def emit_alert(
    kind: str,
    message: str,
    *,
    severity: str = "error",
    details: Mapping[str, Any] | None = None,
    log_file: str | None = None,
    webhook_url_file: str | None = None,
    webhook_token_file: str | None = None,
    forward_webhook: bool = True,
) -> dict[str, Any]:
    if not _KIND.fullmatch(kind):
        raise AlertError("alert kind is invalid")
    if severity not in _SEVERITIES:
        raise AlertError("alert severity is invalid")
    if not isinstance(message, str) or not message or len(message) > 1000:
        raise AlertError("alert message is invalid")
    detail_value = dict(details or {})
    encoded_details = json.dumps(detail_value, ensure_ascii=False)
    if len(encoded_details.encode("utf-8")) > _MAX_DETAILS:
        raise AlertError("alert details exceed the limit")
    record: dict[str, Any] = {
        "time": datetime.now(UTC).isoformat(),
        "host": socket.gethostname(),
        "kind": kind,
        "severity": severity,
        "message": message,
        "details": detail_value,
    }
    path = Path(log_file or os.environ.get("REPORELAY_ALERT_LOG_FILE", _DEFAULT_LOG))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as file:
        file.write(json.dumps(record, separators=(",", ":")) + "\n")
    path.chmod(0o600)
    delivered = False
    url_file = webhook_url_file or os.environ.get("REPORELAY_ALERT_WEBHOOK_URL_FILE")
    if forward_webhook and url_file:
        try:
            url = _restricted_text(url_file)
            if not url.startswith(("https://", "http://127.0.0.1", "http://100.")):
                raise AlertError("alert webhook URL must use HTTPS")
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "RepoRelay-Alert",
            }
            token_file = webhook_token_file or os.environ.get(
                "REPORELAY_ALERT_WEBHOOK_TOKEN_FILE"
            )
            if token_file:
                token = _restricted_text(token_file)
                if any(not 33 <= ord(character) <= 126 for character in token):
                    raise AlertError("alert webhook token is invalid")
                headers["Authorization"] = f"Bearer {token}"
            request = urllib.request.Request(
                url,
                data=json.dumps(record).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                delivered = 200 <= response.status < 300
        except (OSError, ValueError, AlertError):
            delivered = False
    return {**record, "delivered": delivered}


def main() -> None:
    parser = argparse.ArgumentParser(description="Emit a RepoRelay operations alert")
    parser.add_argument("--kind", required=True)
    parser.add_argument("--message", required=True)
    parser.add_argument("--severity", default="error")
    parser.add_argument("--log-file")
    parser.add_argument("--webhook-url-file")
    args = parser.parse_args()
    try:
        record = emit_alert(
            args.kind,
            args.message,
            severity=args.severity,
            log_file=args.log_file,
            webhook_url_file=args.webhook_url_file,
        )
    except AlertError as exc:
        raise SystemExit(f"alert failed: {exc}") from exc
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
