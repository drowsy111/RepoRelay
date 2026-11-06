"""Local alert receiver for cloud keepalive and operations alerts."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from reporelay.ops_alert import AlertError, emit_alert


class AlertHandler(BaseHTTPRequestHandler):
    server_version = "RepoRelayAlert/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format: str, *args: object) -> None:
        status = args[0] if args else ""
        sys.stderr.write(f"{self.command} {self.path} {status}\n")

    def _send(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        value = self.headers.get("Authorization", "")
        return hmac.compare_digest(
            value,
            f"Bearer {self.server.alert_token}",  # type: ignore[attr-defined]
        )

    def do_GET(self) -> None:
        if self.path != "/healthz":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        self._send(200, {"status": "ok"})

    def do_POST(self) -> None:
        if self.path != "/alert":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        length = self.headers.get("Content-Length")
        if length is None or not length.isdecimal():
            self._send(400, {"error": "content length required"})
            return
        size = int(length)
        if not 0 < size <= 16 * 1024:
            self._send(400, {"error": "request body is too large"})
            return
        body = self.rfile.read(size)
        if len(body) != size:
            self._send(400, {"error": "request body is truncated"})
            return
        try:
            value = json.loads(body.decode("utf-8"))
            if not isinstance(value, dict):
                raise AlertError("alert request is not an object")
            kind = value.get("kind")
            message = value.get("message")
            severity = value.get("severity", "error")
            details = value.get("details")
            if not isinstance(kind, str) or not isinstance(message, str):
                raise AlertError("alert kind or message is invalid")
            if details is not None and not isinstance(details, dict):
                raise AlertError("alert details must be an object")
            record = emit_alert(
                kind,
                message,
                severity=severity if isinstance(severity, str) else "error",
                details=details,
                log_file=self.server.alert_log,  # type: ignore[attr-defined]
                forward_webhook=False,
            )
        except (AlertError, UnicodeDecodeError, ValueError) as exc:
            self._send(400, {"error": str(exc)[:200]})
            return
        except Exception:  # noqa: BLE001 - never leak an exception to the caller
            self._send(500, {"error": "alert receiver failed"})
            return
        self._send(202, {"status": "accepted", "delivered": record["delivered"]})


def create_server(
    host: str, port: int, token: str, log_file: str
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), AlertHandler)
    server.daemon_threads = True
    server.alert_token = token  # type: ignore[attr-defined]
    server.alert_log = log_file  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Local RepoRelay alert receiver")
    parser.add_argument("--host", default="100.97.216.36")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument(
        "--token-file",
        default=os.environ.get(
            "REPORELAY_ALERT_TOKEN_FILE",
            "/root/.config/reporrelay/creds/alert-token",
        ),
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get(
            "REPORELAY_ALERT_LOG_FILE", "/var/log/reporelay/alerts.jsonl"
        ),
    )
    args = parser.parse_args()
    token_path = Path(args.token_file)
    metadata = token_path.stat()
    if metadata.st_mode & 0o077 or not token_path.is_file():
        raise SystemExit("alert token must be a restricted regular file")
    token = token_path.read_text(encoding="ascii").rstrip("\r\n")
    if not token or not token.isprintable():
        raise SystemExit("alert token is invalid")
    server = create_server(args.host, args.port, token, args.log_file)
    sys.stderr.write(f"alert receiver listening on {args.host}:{args.port}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
