"""Hourly housekeeping, so the disk (shared with the OS, Docker and CasaOS) never fills up.

- finished render jobs older than BLENDER_MCP_JOB_RETENTION_DAYS (default 7) are deleted,
- projects not used for BLENDER_MCP_PROJECT_RETENTION_DAYS (default 30) are deleted (by the
  worker, so it never saves a deleted project back),
- leftover preview files older than an hour are deleted.
New renders and downloads are refused separately when free space drops below
BLENDER_MCP_MIN_FREE_GB (see jobs.low_disk_message).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from .config import Settings
from .jobs import JobManager
from .worker_client import WorkerClient, WorkerError

log = logging.getLogger("blender_remote_mcp.maintenance")

PREVIEW_MAX_AGE_S = 3600


def purge_stale_previews(tmp_dir: Path, now: float | None = None) -> int:
    now = time.time() if now is None else now
    removed = 0
    if tmp_dir.is_dir():
        for p in tmp_dir.iterdir():
            if p.is_file() and now - p.stat().st_mtime > PREVIEW_MAX_AGE_S:
                p.unlink(missing_ok=True)
                removed += 1
    return removed


async def run_once(settings: Settings, jobs: JobManager, worker: WorkerClient) -> dict:
    report: dict = {"jobs": jobs.purge_expired(), "projects": [], "previews": 0}
    try:
        res = await worker.call("expire_projects", timeout=60, max_age_days=settings.project_retention_days)
        report["projects"] = res["deleted"]
    except WorkerError as e:
        log.warning("project expiry skipped: %s", e)
    report["previews"] = purge_stale_previews(settings.root / "run" / "tmp")
    free_gb = shutil.disk_usage(settings.root).free / 1e9
    if report["jobs"] or report["projects"] or report["previews"]:
        log.info("cleanup: removed %d jobs, %d projects (%s), %d previews; %.1f GB free",
                 len(report["jobs"]), len(report["projects"]), ", ".join(report["projects"]) or "-",
                 report["previews"], free_gb)
    if free_gb < settings.min_free_gb:
        log.warning("low disk: %.1f GB free (minimum %g GB) - new renders are refused", free_gb,
                    settings.min_free_gb)
    return report


async def maintenance_forever(settings: Settings, jobs: JobManager, worker: WorkerClient) -> None:
    await asyncio.sleep(30)  # let the worker finish starting
    while True:
        try:
            await run_once(settings, jobs, worker)
        except Exception:  # housekeeping must never take the server down
            log.exception("cleanup failed")
        await asyncio.sleep(settings.cleanup_interval_s)
