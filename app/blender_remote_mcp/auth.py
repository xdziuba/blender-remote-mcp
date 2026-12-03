"""Bearer-token check in front of every MCP request, plus a one-line access log.

Tokens are compared by SHA-256 digest, so the server only ever holds hashes.
Download links under /files/ are public paths but carry their own HMAC
signature (see signing.py). The log never contains headers or query strings.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Iterable

from .config import Client

current_client: contextvars.ContextVar[Client | None] = contextvars.ContextVar("current_client", default=None)
# Host header of the current request (e.g. the ngrok or tailnet name), so download links point back
# through the same route the client used: a tailnet client then never spends ngrok bandwidth.
current_host: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_host", default=None)
log = logging.getLogger("blender_remote_mcp.http")

PUBLIC_PATHS = frozenset({"/healthz"})
PUBLIC_PREFIXES = ("/files/",)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def find_client(authorization: str | None, clients: Iterable[Client]) -> Client | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    digest = hash_token(token)
    found = None
    for client in clients:  # check every client so timing does not depend on which one matched
        if hmac.compare_digest(digest, client.token_sha256):
            found = client
    return found


class BearerAuthMiddleware:
    def __init__(self, app, clients: Iterable[Client]):
        self.app = app
        self.clients = tuple(clients)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        started = time.monotonic()
        status = 0

        async def send_logged(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        client = None
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            await self.app(scope, receive, send_logged)
        else:
            auth = next((v for k, v in scope.get("headers", []) if k == b"authorization"), b"")
            client = find_client(auth.decode("latin-1"), self.clients)
            if client is None:
                await _unauthorized(send_logged)
            else:
                host = next((v for k, v in scope.get("headers", []) if k == b"host"), b"").decode("latin-1")
                token = current_client.set(client)
                host_token = current_host.set(host or None)
                try:
                    await self.app(scope, receive, send_logged)
                finally:
                    current_host.reset(host_token)
                    current_client.reset(token)
        log.info("%s %s -> %s client=%s %.0fms", scope.get("method"), path, status,
                 client.name if client else "-", (time.monotonic() - started) * 1000)


async def _unauthorized(send):
    body = json.dumps({"error": "unauthorized", "detail": "missing or invalid bearer token"}).encode()
    await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", b'Bearer realm="blender-remote"'),
        ],
    })
    await send({"type": "http.response.body", "body": body})
