import http.client
import json
import os
import socket
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import func, update
from sqlalchemy.engine import URL

from reporelay.models import Assignment
from tests.conftest import DatabaseFixture
from tests.helpers import event_body, headers, operator_headers

pytestmark = pytest.mark.e2e


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict | None = None,
) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _run_module(env: dict[str, str], module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", module, "--once"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, (
        f"{module} exited with {result.returncode}: {result.stderr}"
    )


def test_separate_processes_and_worker_restart(
    database: DatabaseFixture, tmp_path: Path
) -> None:
    webhook_file = tmp_path / "webhook"
    operator_file = tmp_path / "operator"
    for path, value in (
        (webhook_file, database.settings.webhook_secret),
        (operator_file, database.settings.operator_token),
    ):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(value)
    env = os.environ.copy()
    test_url = database.settings.database.url
    passwordless_url = URL.create(
        drivername=test_url.drivername,
        username=test_url.username,
        host=test_url.host,
        port=test_url.port,
        database=test_url.database,
        query=test_url.query,
    )
    env.update(
        {
            "DATABASE_URL": passwordless_url.render_as_string(hide_password=False),
            "DATABASE_PASSWORD_FILE": os.environ[
                "REPORELAY_TEST_DATABASE_PASSWORD_FILE"
            ],
            "REPORELAY_DATABASE_SCHEMA": database.schema,
            "WEBHOOK_SECRET_FILE": str(webhook_file),
            "OPERATOR_CREDENTIAL_FILE": str(operator_file),
            "REPORELAY_ALLOWED_REPOSITORY_IDS": "1001",
            "REPORELAY_ALLOWED_USER_IDS": "2001",
            "REPORELAY_MODE": "shadow",
            "REPORELAY_PUBLISH_ENABLED": "false",
            "REPORELAY_GITHUB_BACKEND": "fake",
            "REPORELAY_MODEL_BACKEND": "fake",
        }
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "reporelay.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
            "--no-access-log",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            if server.poll() is not None:
                details = server.stderr.read() if server.stderr is not None else ""
                raise RuntimeError(
                    f"API process exited with status {server.returncode}: {details}"
                )
            try:
                status, _ = _request(port, "GET", "/readyz")
                if status == 200:
                    break
            except (ConnectionError, OSError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("API process did not become ready")
            time.sleep(0.1)

        body = event_body(issue_number=42)
        status, _ = _request(
            port, "POST", "/webhooks/github", body, headers(database, body, "separate")
        )
        assert status == 202
        _run_module(env, "reporelay.router")
        _run_module(env, "reporelay.worker")
        status, routed = _request(
            port,
            "GET",
            "/events?source_id=local-github&delivery_id=separate",
            headers=operator_headers(database),
        )
        assert status == 200
        status, completed = _request(
            port,
            "GET",
            f"/tickets/{routed['ticket_id']}",
            headers=operator_headers(database),
        )
        assert status == 200
        assert completed["state"] == "shadow_completed"
        assert completed["pull_request"] is None

        body = event_body(issue_number=43)
        status, _ = _request(
            port, "POST", "/webhooks/github", body, headers(database, body, "crash")
        )
        assert status == 202
        _run_module(env, "reporelay.router")
        _, routed = _request(
            port,
            "GET",
            "/events?source_id=local-github&delivery_id=crash",
            headers=operator_headers(database),
        )
        ticket_id = UUID(routed["ticket_id"])
        crash_script = (
            "import os; from reporelay.config import Settings; "
            "from reporelay.db import create_database_engine; "
            "from reporelay.worker import claim_next; "
            "s=Settings.from_env(); e=create_database_engine(s.database); "
            "assert claim_next(e,s,'crashing-worker') is not None; os._exit(17)"
        )
        crashed = subprocess.run(
            [sys.executable, "-c", crash_script],
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert crashed.returncode == 17
        with database.engine.begin() as connection:
            connection.execute(
                update(Assignment)
                .where(Assignment.ticket_id == ticket_id, Assignment.state == "running")
                .values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1))
            )
        _run_module(env, "reporelay.worker")
        _, recovered = _request(
            port, "GET", f"/tickets/{ticket_id}", headers=operator_headers(database)
        )
        assert recovered["state"] == "queued"
        with database.engine.begin() as connection:
            connection.execute(
                update(Assignment)
                .where(Assignment.ticket_id == ticket_id, Assignment.state == "queued")
                .values(available_at=func.clock_timestamp() - timedelta(seconds=1))
            )
        _run_module(env, "reporelay.worker")
        _, recovered = _request(
            port, "GET", f"/tickets/{ticket_id}", headers=operator_headers(database)
        )
        assert recovered["state"] == "shadow_completed"

        services: list[subprocess.Popen[str]] = []
        try:
            for module in ("reporelay.router", "reporelay.worker"):
                services.append(
                    subprocess.Popen(
                        [sys.executable, "-m", module],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                )
            time.sleep(0.2)
            assert all(service.poll() is None for service in services)
            demo = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "reporelay.demo",
                    "--port",
                    str(port),
                    "--timeout",
                    "15",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert demo.returncode == 0, demo.stderr
            demo_result = json.loads(demo.stdout)
            assert demo_result["ticket"]["state"] == "shadow_completed"
            assert demo_result["ticket"]["simulation"] is True
            assert database.settings.operator_token.decode() not in demo.stdout
        finally:
            for service in services:
                if service.poll() is None:
                    service.terminate()
                    try:
                        service.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        service.kill()
                        service.wait(timeout=5)
                if service.stderr is not None:
                    service.stderr.close()
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        if server.stderr is not None:
            server.stderr.close()
