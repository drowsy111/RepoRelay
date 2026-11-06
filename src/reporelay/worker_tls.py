"""TLS building blocks for a future, separately authorized remote worker."""

from __future__ import annotations

import hashlib
import hmac
import re
import socket
import ssl
from pathlib import Path


class WorkerAuthenticationError(RuntimeError):
    pass


def _context(
    purpose: ssl.Purpose, *, ca: Path, certificate: Path, private_key: Path
) -> ssl.SSLContext:
    if not all(path.is_absolute() for path in (ca, certificate, private_key)):
        raise ValueError("TLS certificate paths must be absolute")
    protocol = (
        ssl.PROTOCOL_TLS_SERVER
        if purpose == ssl.Purpose.CLIENT_AUTH
        else ssl.PROTOCOL_TLS_CLIENT
    )
    context = ssl.SSLContext(protocol)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(ca))
    context.load_cert_chain(certfile=str(certificate), keyfile=str(private_key))
    return context


def worker_server_context(
    *, ca: Path, certificate: Path, private_key: Path
) -> ssl.SSLContext:
    return _context(
        ssl.Purpose.CLIENT_AUTH, ca=ca, certificate=certificate, private_key=private_key
    )


def worker_client_context(
    *, ca: Path, certificate: Path, private_key: Path
) -> ssl.SSLContext:
    return _context(
        ssl.Purpose.SERVER_AUTH, ca=ca, certificate=certificate, private_key=private_key
    )


def accept_worker(
    connection: socket.socket, context: ssl.SSLContext, *, certificate_sha256: str
) -> ssl.SSLSocket:
    """Authenticate an already accepted socket before processing any application data.

    The caller must set a finite handshake timeout and use a dedicated worker CA.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", certificate_sha256):
        connection.close()
        raise ValueError("worker certificate fingerprint must be lowercase SHA-256")
    if (
        context.verify_mode != ssl.CERT_REQUIRED
        or context.protocol != ssl.PROTOCOL_TLS_SERVER
    ):
        connection.close()
        raise ValueError("worker client certificate verification is required")
    timeout = connection.gettimeout()
    if timeout is None or timeout <= 0:
        connection.close()
        raise ValueError("worker handshake timeout is required")
    try:
        secured = context.wrap_socket(connection, server_side=True)
    except (OSError, ssl.SSLError):
        connection.close()
        raise
    authorized = False
    try:
        certificate = secured.getpeercert(binary_form=True)
        if certificate is None or not hmac.compare_digest(
            hashlib.sha256(certificate).hexdigest(), certificate_sha256
        ):
            raise WorkerAuthenticationError("worker certificate is not authorized")
        authorized = True
        return secured
    finally:
        if not authorized:
            secured.close()
