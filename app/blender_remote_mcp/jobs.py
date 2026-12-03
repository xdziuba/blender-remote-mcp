"""Background render jobs.

A job renders a snapshot of a project in its own `blender -b` process, so long
renders never block the interactive worker or an HTTP request. Jobs run one at
a time (the machine has 4 threads), state is kept in <root>/jobs/<id>/status.json
and survives restarts; jobs interrupted by a restart are marked failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .worker_client import WorkerClient

log = logging.getLogger("blender_remote_mcp.jobs")

JOB_ID_RE = re.compile(r"^[0-9a-f]{16}$")
ACTIVE = ("queued", "running")


class JobError(Exception):
    """A job request that cannot be served; the message is safe to show to clients."""


def iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


@dataclass
class Job:
    id: str
    project: str
    kind: str  # "still" | "animation"
    client: str
    created_at: float
    overrides: dict[str, Any] = field(default_factory=dict)
    frame: int | None = None
    render: dict[str, Any] = field(default_factory=dict)
    status: str = "queued"  # queued | running | done | failed | cancelled
    started_at: float | None = None
    finished_at: float | None = None
    progress_done: int = 0
    progress_total: int = 0
    output: str | None = None
    output_bytes: int | None = None
    error: str | None = None

    def public(self, queue_position: int | None = None) -> dict[str, Any]:
        d: dict[str, Any] = {
            "job_id": self.id,
            "project": self.project,
            "kind": self.kind,
            "status": self.status,
            "created_at": iso(self.created_at),
            "started_at": iso(self.started_at),
            "finished_at": iso(self.finished_at),
            "render": self.render,
        }
        if queue_position is not None:
            d["queue_position"] = queue_position
        if self.progress_total:
            d["progress"] = {"frames_done": self.progress_done, "frames_total": self.progress_total,
                             "percent": round(100 * self.progress_done / self.progress_total, 1)}
        if self.started_at:
            elapsed = (self.finished_at or time.time()) - self.started_at
            d["elapsed_s"] = round(elapsed, 1)
            if self.status == "running" and self.progress_done:
                per_frame = elapsed / self.progress_done
                d["eta_s"] = round(per_frame * (self.progress_total - self.progress_done), 1)
        if self.status == "done":
            d["output"] = {"file": self.output, "bytes": self.output_bytes}
        if self.error:
            d["error"] = self.error
        return d


class JobManager:
    def __init__(self, settings: Settings, worker: WorkerClient):
        self.settings = settings
        self.worker = worker
        self.dir = settings.root / "jobs"
        self.jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._runner: asyncio.Task[None] | None = None

    # ---- lifecycle

    def load(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        for jdir in self.dir.iterdir():
            status_file = jdir / "status.json"
            if not JOB_ID_RE.match(jdir.name) or not status_file.is_file():
                continue
            try:
                job = Job(**json.loads(status_file.read_text()))
            except (ValueError, TypeError):
                log.warning("skipping unreadable job %s", jdir.name)
                continue
            if job.status in ACTIVE:
                job.status, job.finished_at = "failed", time.time()
                job.error = "interrupted: the server restarted while this job was pending; submit it again"
                self._persist(job)
            self.jobs[job.id] = job
        removed = self.purge_expired()
        log.info("loaded %d jobs, removed %d expired", len(self.jobs), len(removed))

    def expires_at(self, job: Job) -> float | None:
        if job.status in ACTIVE:
            return None
        return (job.finished_at or job.created_at) + self.settings.job_retention_days * 86400

    def purge_expired(self, now: float | None = None) -> list[str]:
        """Delete finished jobs past retention, plus job dirs nobody tracks (e.g. a failed submit)."""
        now = time.time() if now is None else now
        removed = []
        for job in list(self.jobs.values()):
            exp = self.expires_at(job)
            if exp is not None and exp < now:
                shutil.rmtree(self.dir / job.id, ignore_errors=True)
                del self.jobs[job.id]
                removed.append(job.id)
        for jdir in self.dir.iterdir():
            if jdir.is_dir() and jdir.name not in self.jobs and now - jdir.stat().st_mtime > 86400:
                shutil.rmtree(jdir, ignore_errors=True)
                removed.append(jdir.name)
        return removed

    def delete(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.status in ACTIVE:
            raise JobError(f"job {job_id} is {job.status}; cancel it first")
        shutil.rmtree(self.dir / job.id, ignore_errors=True)
        del self.jobs[job.id]
        return job

    def describe(self, job: Job) -> dict[str, Any]:
        out = job.public(self.queue_position(job))
        exp = self.expires_at(job)
        if exp is not None:
            out["deleted_from_server_at"] = iso(exp)
        return out

    async def start(self) -> None:
        self._runner = asyncio.create_task(self._run_forever(), name="render-jobs")

    # ---- public API

    async def submit(self, project: str, kind: str, client: str, overrides: dict[str, Any],
                     frame: int | None = None) -> Job:
        pending = sum(j.status in ACTIVE for j in self.jobs.values())
        if pending >= self.settings.max_pending_jobs:
            raise JobError(f"{pending} jobs are already queued or running; wait for some to finish")
        low = low_disk_message(self.dir, self.settings.min_free_gb)
        if low:
            raise JobError(low)
        snap = await self.worker.call("snapshot", project=project)
        start = overrides.get("frame_start", snap["render"]["frame_range"][0])
        end = overrides.get("frame_end", snap["render"]["frame_range"][1])
        if kind == "animation" and end < start:
            raise JobError("frame_end must be >= frame_start")
        # What will actually be rendered: the project's settings with this job's overrides applied.
        render = dict(snap["render"], frame_range=[start, end])
        if overrides.get("engine"):
            render["engine"] = overrides["engine"]
            render["samples"] = snap.get("samples_by_engine", {}).get(overrides["engine"], render["samples"])
        if overrides.get("samples"):
            render["samples"] = overrides["samples"]
        if overrides.get("resolution_percentage"):
            render["resolution_percentage"] = overrides["resolution_percentage"]
        job = Job(id=secrets.token_hex(8), project=project, kind=kind, client=client, created_at=time.time(),
                  overrides=overrides, frame=frame, render=render)
        job.progress_total = 1 if kind == "still" else end - start + 1
        jdir = self.dir / job.id
        jdir.mkdir()
        await asyncio.to_thread(shutil.copyfile, snap["path"], jdir / "scene.blend")
        (jdir / "job.json").write_text(json.dumps({"kind": kind, "frame": frame, "overrides": overrides}))
        self.jobs[job.id] = job
        self._persist(job)
        self._queue.put_nowait(job.id)
        log.info("job %s queued: %s %s for client=%s", job.id, kind, project, client)
        return job

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id) if isinstance(job_id, str) and JOB_ID_RE.match(job_id) else None
        if job is None:
            raise JobError(f"unknown job_id '{job_id}'")
        return job

    def queue_position(self, job: Job) -> int | None:
        if job.status != "queued":
            return None
        queued = sorted((j for j in self.jobs.values() if j.status == "queued"), key=lambda j: j.created_at)
        return next(i for i, j in enumerate(queued, 1) if j.id == job.id)

    def recent(self, limit: int = 20) -> list[Job]:
        return sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)[:limit]

    def output_path(self, job: Job) -> Path | None:
        if job.status != "done" or not job.output:
            return None
        path = self.dir / job.id / job.output
        return path if path.is_file() else None

    async def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.status not in ACTIVE:
            raise JobError(f"job {job_id} is already {job.status}")
        job.status, job.finished_at = "cancelled", time.time()
        self._persist(job)
        proc = self._procs.get(job_id)
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
        return job

    # ---- internals

    def _persist(self, job: Job) -> None:
        jdir = self.dir / job.id
        tmp = jdir / "status.json.tmp"
        tmp.write_text(json.dumps(asdict(job)))
        os.replace(tmp, jdir / "status.json")

    async def _run_forever(self) -> None:
        while True:
            job_id = await self._queue.get()
            job = self.jobs.get(job_id)
            if job is None or job.status != "queued":
                continue
            try:
                await self._run(job)
            except Exception as e:  # never let one job kill the queue
                log.exception("job %s crashed", job_id)
                job.status, job.finished_at, job.error = "failed", time.time(), f"internal error: {e}"
                self._persist(job)

    async def _run(self, job: Job) -> None:
        jdir = self.dir / job.id
        cmd = [
            "nice", "-n", "10", self.settings.blender_bin, "-b", "--factory-startup", "--disable-autoexec",
            str(jdir / "scene.blend"), "--python-exit-code", "1",
            "--python", str(self.settings.app_dir / "blender_side" / "render_job.py"), "--", str(jdir / "job.json"),
        ]
        job.status, job.started_at = "running", time.time()
        self._persist(job)
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=jdir, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True, limit=1024 * 1024,
            env={**os.environ, "BLENDER_MCP_CYCLES_DEVICE": self.settings.cycles_device})
        self._procs[job.id] = proc
        done_info = None
        last_persist = 0.0
        rc = None
        try:
            async with asyncio.timeout(self.settings.max_render_seconds):
                with open(jdir / "render.log", "wb") as logf:
                    assert proc.stdout is not None
                    async for raw in proc.stdout:
                        logf.write(raw)
                        line = raw.decode("utf-8", "replace").strip()
                        if line.startswith("MCP_PROGRESS "):
                            _, done, total = line.split()
                            job.progress_done, job.progress_total = int(done), int(total)
                            if time.monotonic() - last_persist > 2:
                                self._persist(job)
                                last_persist = time.monotonic()
                        elif line.startswith("MCP_DONE "):
                            done_info = json.loads(line.removeprefix("MCP_DONE "))
                rc = await proc.wait()
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            job.error = f"the render took longer than {self.settings.max_render_seconds}s and was stopped"
        finally:
            self._procs.pop(job.id, None)

        job.finished_at = time.time()
        if job.status != "cancelled":
            if rc == 0 and done_info:
                job.status, job.output, job.output_bytes = "done", done_info["output"], int(done_info["bytes"])
                job.progress_done = job.progress_total
                (jdir / "scene.blend").unlink(missing_ok=True)
            else:
                job.status = "failed"
                job.error = job.error or f"Blender exited with code {rc}. Last log lines:\n{_tail(jdir / 'render.log')}"
        self._persist(job)
        log.info("job %s %s after %.1fs", job.id, job.status, job.finished_at - (job.started_at or job.finished_at))


def low_disk_message(path: Path, min_free_gb: float) -> str | None:
    """A refusal message when free space on path's filesystem is below min_free_gb, else None."""
    free_gb = shutil.disk_usage(path).free / 1e9
    if free_gb >= min_free_gb:
        return None
    return (f"the server is low on disk space ({free_gb:.1f} GB free, minimum {min_free_gb:g} GB); "
            "delete old jobs/projects/assets (delete_job, delete_project, delete_asset) and try again")


def _tail(path: Path, lines: int = 12) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return "(no log)"
    return "\n".join(text.strip().splitlines()[-lines:])
