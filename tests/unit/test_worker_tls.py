import hashlib
import shutil
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from reporelay.worker_tls import (
    WorkerAuthenticationError,
    accept_worker,
    worker_client_context,
    worker_server_context,
)


def test_contexts_require_explicit_ca_and_mutual_authentication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(
        ssl.SSLContext,
        "load_verify_locations",
        lambda self, **kwargs: calls.append(("ca", kwargs)),
    )
    monkeypatch.setattr(
        ssl.SSLContext,
        "load_cert_chain",
        lambda self, **kwargs: calls.append(("cert", kwargs)),
    )
    args = {
        "ca": tmp_path / "ca.pem",
        "certificate": tmp_path / "worker.pem",
        "private_key": tmp_path / "key.pem",
    }
    server = worker_server_context(**args)
    client = worker_client_context(**args)
    assert server.verify_mode == ssl.CERT_REQUIRED
    assert client.verify_mode == ssl.CERT_REQUIRED
    assert client.check_hostname
    assert server.minimum_version == client.minimum_version == ssl.TLSVersion.TLSv1_2
    assert len(calls) == 4
    with pytest.raises(ValueError, match="absolute"):
        worker_client_context(**{**args, "private_key": Path("relative")})


def test_worker_certificate_must_match_explicit_pin() -> None:
    certificate = b"synthetic client certificate"
    pin = hashlib.sha256(certificate).hexdigest()
    context = Mock(spec=ssl.SSLContext)
    context.verify_mode = ssl.CERT_REQUIRED
    context.protocol = ssl.PROTOCOL_TLS_SERVER
    secured = Mock(spec=ssl.SSLSocket)
    secured.getpeercert.return_value = certificate
    context.wrap_socket.return_value = secured
    connection = Mock(spec=socket.socket)
    connection.gettimeout.return_value = 5.0
    assert accept_worker(connection, context, certificate_sha256=pin) is secured
    secured.close.assert_not_called()
    with pytest.raises(WorkerAuthenticationError):
        accept_worker(connection, context, certificate_sha256="0" * 64)
    secured.close.assert_called_once()


def test_worker_handshake_failure_closes_connection() -> None:
    context = Mock(spec=ssl.SSLContext)
    context.verify_mode = ssl.CERT_REQUIRED
    context.protocol = ssl.PROTOCOL_TLS_SERVER
    context.wrap_socket.side_effect = ssl.SSLError("handshake failed")
    connection = Mock(spec=socket.socket)
    connection.gettimeout.return_value = 5.0
    with pytest.raises(ssl.SSLError):
        accept_worker(connection, context, certificate_sha256="a" * 64)
    connection.close.assert_called_once()


@pytest.mark.parametrize("failure", ["pin", "verification", "timeout"])
def test_invalid_worker_security_configuration_fails_closed(failure: str) -> None:
    context = Mock(spec=ssl.SSLContext)
    context.verify_mode = (
        ssl.CERT_NONE if failure == "verification" else ssl.CERT_REQUIRED
    )
    context.protocol = ssl.PROTOCOL_TLS_SERVER
    connection = Mock(spec=socket.socket)
    connection.gettimeout.return_value = None if failure == "timeout" else 5.0
    pin = "invalid" if failure == "pin" else "a" * 64
    with pytest.raises(ValueError):
        accept_worker(connection, context, certificate_sha256=pin)
    connection.close.assert_called_once()
    context.wrap_socket.assert_not_called()


@pytest.mark.parametrize("authorized", [True, False])
def test_real_mutual_tls_handshake_on_local_socket(
    tmp_path: Path, authorized: bool
) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip(
            "OpenSSL command is required to generate temporary test certificates"
        )
    key = tmp_path / "key.pem"
    certificate = tmp_path / "certificate.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    args = {"ca": certificate, "certificate": certificate, "private_key": key}
    server = worker_server_context(**args)
    client = worker_client_context(**args)
    der = ssl.PEM_cert_to_DER_cert(certificate.read_text())
    pin = hashlib.sha256(der).hexdigest() if authorized else "0" * 64
    server_socket, client_socket = socket.socketpair()
    server_socket.settimeout(5)
    client_socket.settimeout(5)

    def serve() -> bytes:
        with accept_worker(server_socket, server, certificate_sha256=pin) as connection:
            return connection.recv(4)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(serve)
        with client.wrap_socket(
            client_socket, server_hostname="localhost"
        ) as connection:
            if authorized:
                connection.sendall(b"test")
        if authorized:
            assert future.result(timeout=10) == b"test"
        else:
            with pytest.raises(WorkerAuthenticationError):
                future.result(timeout=10)
