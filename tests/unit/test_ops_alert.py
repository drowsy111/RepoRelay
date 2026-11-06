from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from reporelay.ops_alert import AlertError, emit_alert
from reporelay.ops_alert_receiver import create_server


def test_emit_alert_writes_jsonl(tmp_path: Path) -> None:
    log = tmp_path / "alerts.jsonl"
    record = emit_alert(
        "TEST_ALERT",
        "synthetic alert",
        severity="warning",
        details={"ticket": "abc"},
        log_file=str(log),
    )
    assert record["kind"] == "TEST_ALERT"
    assert record["delivered"] is False
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    stored = json.loads(lines[0])
    assert stored["message"] == "synthetic alert"
    assert stored["details"] == {"ticket": "abc"}
    assert (log.stat().st_mode & 0o777) == 0o600


def test_invalid_alert_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AlertError):
        emit_alert("bad kind", "x", log_file=str(tmp_path / "a.jsonl"))
    with pytest.raises(AlertError):
        emit_alert(
            "TEST",
            "x",
            details={"payload": "a" * 5000},
            log_file=str(tmp_path / "a.jsonl"),
        )


def test_emit_alert_forwards_with_receiver_token(tmp_path: Path) -> None:
    receiver_log = tmp_path / "receiver.jsonl"
    local_log = tmp_path / "local.jsonl"
    token_file = tmp_path / "alert-token"
    token_file.write_text("test-token", encoding="ascii")
    token_file.chmod(0o600)
    server = create_server("127.0.0.1", 0, "test-token", str(receiver_log))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        url_file = tmp_path / "alert-url"
        url_file.write_text(f"http://127.0.0.1:{port}/alert", encoding="ascii")
        url_file.chmod(0o600)
        record = emit_alert(
            "TEST_FORWARD",
            "forwarded alert",
            details={"ticket": "abc"},
            log_file=str(local_log),
            webhook_url_file=str(url_file),
            webhook_token_file=str(token_file),
        )
        assert record["delivered"] is True
        stored = json.loads(receiver_log.read_text(encoding="utf-8").splitlines()[0])
        assert stored["kind"] == "TEST_FORWARD"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_receiver_accepts_authenticated_alert(tmp_path: Path) -> None:
    log = tmp_path / "alerts.jsonl"
    server = create_server("127.0.0.1", 0, "test-token", str(log))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        body = json.dumps(
            {"kind": "CLOUD_ALERT", "message": "sandbox failed", "severity": "error"}
        )
        connection.request(
            "POST",
            "/alert",
            body=body,
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        assert response.status == 202
        response.read()
        connection.close()
        stored = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        assert stored["kind"] == "CLOUD_ALERT"
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request(
            "POST",
            "/alert",
            body=body,
            headers={
                "Authorization": "Bearer wrong-token",
                "Content-Type": "application/json",
            },
        )
        assert connection.getresponse().status == 401
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
