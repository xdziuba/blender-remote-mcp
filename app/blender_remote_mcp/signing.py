"""Expiring HMAC-signed download links for render results."""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import quote


def _mac(key: bytes, job_id: str, filename: str, exp: int) -> str:
    return hmac.new(key, f"{job_id}/{filename}/{exp}".encode(), hashlib.sha256).hexdigest()


def signed_url(base_url: str, key: bytes, job_id: str, filename: str, ttl_s: int,
               now: float | None = None) -> tuple[str, int]:
    exp = int((time.time() if now is None else now) + ttl_s)
    sig = _mac(key, job_id, filename, exp)
    return f"{base_url}/files/{job_id}/{quote(filename)}?exp={exp}&sig={sig}", exp


def verify(key: bytes, job_id: str, filename: str, exp: str | None, sig: str | None,
           now: float | None = None) -> bool:
    try:
        exp_i = int(exp or "")
    except ValueError:
        return False
    if exp_i < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(_mac(key, job_id, filename, exp_i), sig or "")
