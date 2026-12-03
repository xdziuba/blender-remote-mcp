"""Entry point: `python -m blender_remote_mcp` (run by blender-mcp.service)."""

import asyncio
import logging

import uvicorn

from .config import load_settings
from .jobs import JobManager
from .maintenance import maintenance_forever
from .server import build_app, build_server
from .worker_client import WorkerClient


async def run() -> None:
    settings = load_settings()
    worker = WorkerClient(settings.worker_socket)
    jobs = JobManager(settings, worker)
    jobs.load()
    await jobs.start()
    housekeeping = asyncio.create_task(maintenance_forever(settings, jobs, worker), name="cleanup")
    app = build_app(build_server(settings, worker, jobs), settings)
    config = uvicorn.Config(app, host=settings.host, port=settings.port, access_log=False, server_header=False,
                            log_level="info", lifespan="on", timeout_graceful_shutdown=10)
    logging.getLogger("blender_remote_mcp").info(
        "serving MCP on http://%s:%d/mcp for clients: %s", settings.host, settings.port,
        ", ".join(c.name for c in settings.clients))
    await uvicorn.Server(config).serve()
    housekeeping.cancel()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
