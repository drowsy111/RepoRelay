import hashlib
import hmac
import re


def verify_webhook_signature(body: bytes, signature: str | None, secret: bytes) -> bool:
    if signature is None or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        return False
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_operator(authorization: str | None, token: bytes) -> bool:
    if authorization is None or len(authorization) > 1024:
        return False
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return False
    return hmac.compare_digest(authorization[len(prefix) :].encode("utf-8"), token)
