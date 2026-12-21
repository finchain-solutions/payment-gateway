"""Webhook signatures: `t=<unix time>,v1=<hmac-sha256 of "t.body">`."""
import hashlib
import hmac
import time
from typing import Optional


def _digest(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def sign(secret: str, body: bytes, timestamp: Optional[int] = None) -> str:
    t = str(int(time.time()) if timestamp is None else timestamp)
    return f"t={t},v1={_digest(secret, t, body)}"


def verify(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp, signature = parts["t"], parts["v1"]
        fresh = abs(time.time() - int(timestamp)) <= tolerance
    except (KeyError, ValueError):
        return False
    expected = _digest(secret, timestamp, body)
    return fresh and hmac.compare_digest(expected.encode(), signature.encode())
