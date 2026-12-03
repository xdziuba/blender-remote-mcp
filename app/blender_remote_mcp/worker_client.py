"""Async client for the Blender Worker's Unix socket (one request per connection)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any


class WorkerError(Exception):
    """The worker refused or failed the request; the message is safe to show to clients."""


class WorkerClient:
    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        self._lock = asyncio.Lock()  # Blender is single-threaded: one request at a time

    async def call(self, op: str, timeout: float = 120.0, **args: Any) -> Any:
        payload = (json.dumps({"op": op, "args": args}) + "\n").encode()
        async with self._lock:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(self.socket_path), limit=64 * 1024 * 1024), 5)
            except (FileNotFoundError, ConnectionRefusedError, TimeoutError) as e:
                raise WorkerError("the Blender worker is not running (it may be restarting); "
                                  "try again in a few seconds") from e
            try:
                writer.write(payload)
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout)
            except TimeoutError:
                raise WorkerError(f"Blender did not answer within {timeout:.0f}s; "
                                  "the operation may still finish in the background") from None
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        if not line:
            raise WorkerError("the Blender worker closed the connection (it may have crashed and is restarting)")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise WorkerError(resp.get("error") or "unknown worker error")
        return resp.get("result")
