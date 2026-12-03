"""MCP tools and the HTTP app (Streamable HTTP at /mcp, signed downloads at /files/)."""

import asyncio
import json
import shutil
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import __version__, assets, signing
from .auth import BearerAuthMiddleware, current_client, current_host
from .config import Settings
from .jobs import JobError, JobManager, iso, low_disk_message
from .worker_client import WorkerClient, WorkerError

Project = Annotated[str, Field(
    description="Project name (lowercase letters, digits, _ and -). One project = one saved .blend scene.",
    pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
Vec3 = Annotated[list[float], Field(min_length=3, max_length=3, description="[x, y, z]")]
Color = Annotated[str | list[float], Field(description="'#RRGGBB' (sRGB) or [r, g, b] in linear 0-1")]
Engine = Literal["eevee", "cycles", "workbench"]
JobId = Annotated[str, Field(description="job_id returned by render_still / render_animation")]

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
EDIT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

INSTRUCTIONS = """\
Remote headless Blender 5 on a small Linux server (4 CPU threads, AMD iGPU), no GUI.
Work is organised in projects: one project = one saved .blend scene, and every scene
tool takes `project`. Changes are saved automatically after every call.

Typical flow:
1. blender_status, then list_projects or create_project (presets: reel_9x16 = 1080x1920
   for Instagram Reels/Stories, portrait_4x5, square, landscape_16x9).
2. Build the scene with add_object, set_material, add_light, set_camera, set_world,
   animate_object, download_asset + import_asset, or execute_blender_code for anything
   else (full bpy API).
3. Check it with render_preview (small, fast JPEG you can see). Iterate.
4. render_still / render_animation start a background job and return a job_id at once.
   Poll get_job every 15-60 s: full-size renders take minutes, an MP4 much longer on this
   CPU. When status is "done", get_job_result gives a signed download URL (valid 24 h).

execute_blender_code: print() output and a variable named `result` are returned. Look
shader nodes up by type (n.type == "BSDF_PRINCIPLED"), never by name. Material colors go
on shader node inputs. Blender has no network access; get files in with download_asset.

The server is a temporary buffer, not an archive: finished render results are deleted after
{job_days} days and projects unused for {project_days} days are deleted automatically, so
download what you want to keep. New renders are refused when free disk drops below {min_free_gb:g} GB.
"""


class Keyframe(BaseModel):
    frame: int = Field(description="Frame number (the scene starts at frame 1)")
    value: list[float] | float | bool = Field(
        description="[x, y, z] for location/rotation_deg/scale, a number for light_energy/lens_mm, "
                    "true/false for visible")


def _public_base_url(settings: Settings) -> str:
    """https://<host the client connected through>, if it is one of ours; else the configured URL."""
    host = (current_host.get() or "").lower()
    if host in {h.lower() for h in settings.allowed_hosts}:
        return f"https://{host}"
    return settings.public_url


def _client_name() -> str:
    client = current_client.get()
    return client.name if client else "local"


def build_server(settings: Settings, worker: WorkerClient, jobs: JobManager) -> MCPServer:
    mcp = MCPServer(name="blender-remote", title="Blender (remote, headless)", version=__version__,
                    instructions=INSTRUCTIONS.format(job_days=settings.job_retention_days,
                                                     project_days=settings.project_retention_days,
                                                     min_free_gb=settings.min_free_gb))
    project_ttl_s = settings.project_retention_days * 86400
    preview_dir = (settings.root / "run" / "tmp").resolve()

    async def call(op: str, timeout: float = 120.0, **args: Any) -> Any:
        try:
            return await worker.call(op, timeout=timeout, **{k: v for k, v in args.items() if v is not None})
        except WorkerError as e:
            raise ToolError(str(e)) from None

    def job_or_error(job_id: str):
        try:
            return jobs.get(job_id)
        except JobError as e:
            raise ToolError(str(e)) from None

    async def submit(project: str, kind: str, overrides: dict[str, Any], frame: int | None = None) -> dict:
        try:
            job = await jobs.submit(project, kind, _client_name(),
                                    {k: v for k, v in overrides.items() if v is not None}, frame)
        except (JobError, WorkerError) as e:
            raise ToolError(str(e)) from None
        out = jobs.describe(job)
        out["next_step"] = "Poll get_job with this job_id until status is 'done', then call get_job_result."
        return out

    # ------------------------------------------------------------------ status & projects

    @mcp.tool(annotations=READ_ONLY)
    async def blender_status() -> dict[str, Any]:
        """Check the remote Blender: versions, render engines, default engine, render queue and free disk.
        Call this first."""
        info = await call("ping", timeout=15)
        active = [j for j in jobs.jobs.values() if j.status in ("queued", "running")]
        disk = shutil.disk_usage(settings.root)
        return {
            "worker": info,
            "render_queue": {"running": sum(j.status == "running" for j in active),
                             "queued": sum(j.status == "queued" for j in active)},
            "storage": {
                "disk_total_gb": round(disk.total / 1e9, 1),
                "disk_free_gb": round(disk.free / 1e9, 1),
                "renders_refused_below_free_gb": settings.min_free_gb,
                "render_results_on_server": len(jobs.jobs),
                "render_results_mb": round(sum(j.output_bytes or 0 for j in jobs.jobs.values()) / 1e6, 1),
                "results_kept_days": settings.job_retention_days,
                "unused_projects_kept_days": settings.project_retention_days,
            },
            "client": _client_name(),
            "server_version": __version__,
        }

    @mcp.tool(annotations=READ_ONLY)
    async def list_projects() -> list[dict[str, Any]]:
        """List saved projects with size, last use and when they will be deleted if left unused."""
        projects = await call("list_projects")
        for p in projects:
            p["deleted_if_unused_after"] = iso(p["last_used"] + project_ttl_s)
            p["last_used"] = iso(p["last_used"])
        return projects

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_project(project: Project) -> dict[str, Any]:
        """Delete a project's .blend scene from the server. Render results already made are kept."""
        return await call("delete_project", project=project)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def create_project(
        project: Project,
        preset: Annotated[Literal["reel_9x16", "portrait_4x5", "square", "landscape_16x9"], Field(
            description="reel_9x16=1080x1920 (Reels/Stories), portrait_4x5=1080x1350, square=1080x1080, "
                        "landscape_16x9=1920x1080")] = "reel_9x16",
        fps: Annotated[int, Field(ge=1, le=120)] = 30,
        duration_s: Annotated[float, Field(gt=0, le=600, description="Sets the frame range")] = 5.0,
        engine: Literal["auto", "eevee", "cycles", "workbench"] = "auto",
        overwrite: Annotated[bool, Field(description="Replace an existing project of the same name")] = False,
    ) -> dict[str, Any]:
        """Create a project: an empty scene with a camera, two area lights and a dark background,
        sized for the preset."""
        return await call("create_project", project=project, preset=preset, fps=fps, duration_s=duration_s,
                          engine=engine, overwrite=overwrite)

    @mcp.tool(annotations=READ_ONLY)
    async def get_scene_info(project: Project) -> dict[str, Any]:
        """Describe a project's scene: objects with transforms, materials, lights, camera, world and
        render settings."""
        return await call("scene_info", project=project)

    # ------------------------------------------------------------------ scene building

    @mcp.tool(annotations=EDIT)
    async def add_object(
        project: Project,
        primitive: Literal["cube", "sphere", "ico_sphere", "cylinder", "cone", "torus", "plane", "monkey",
                           "text", "empty"],
        name: str | None = None,
        location: Vec3 | None = None,
        rotation_deg: Vec3 | None = None,
        scale: Vec3 | None = None,
        size: Annotated[float, Field(gt=0, description="Overall size in meters (text: font size)")] = 1.0,
        text: Annotated[str | None, Field(description="Text body when primitive='text'")] = None,
        color: Color | None = None,
    ) -> dict[str, Any]:
        """Add a primitive object (Z is up, units are meters). Optionally give it a simple colored material."""
        return await call("add_object", project=project, primitive=primitive, name=name, location=location,
                          rotation_deg=rotation_deg, scale=scale, size=size, text=text, color=color)

    @mcp.tool(annotations=EDIT)
    async def update_object(
        project: Project,
        name: str,
        location: Vec3 | None = None,
        rotation_deg: Vec3 | None = None,
        scale: Vec3 | None = None,
        look_at: Annotated[Vec3 | None, Field(description="Rotate the object to point at this point")] = None,
        visible: bool | None = None,
        parent: Annotated[str | None, Field(description="Parent object name; '' to unparent")] = None,
        new_name: str | None = None,
    ) -> dict[str, Any]:
        """Move, rotate, scale, hide, rename or re-parent an existing object."""
        return await call("update_object", project=project, name=name, location=location,
                          rotation_deg=rotation_deg, scale=scale, look_at=look_at, visible=visible,
                          parent=parent, new_name=new_name)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_object(project: Project, name: str, with_children: bool = False) -> dict[str, Any]:
        """Delete an object (and optionally its children) from the scene."""
        return await call("delete_object", project=project, name=name, with_children=with_children)

    @mcp.tool(annotations=EDIT)
    async def set_material(
        project: Project,
        object_name: str,
        base_color: Color | None = None,
        metallic: Annotated[float | None, Field(ge=0, le=1)] = None,
        roughness: Annotated[float | None, Field(ge=0, le=1)] = None,
        emission_color: Color | None = None,
        emission_strength: Annotated[float | None, Field(ge=0)] = None,
        alpha: Annotated[float | None, Field(ge=0, le=1)] = None,
        material_name: Annotated[str | None, Field(description="Reuse/share a material by name")] = None,
    ) -> dict[str, Any]:
        """Give an object a Principled BSDF material (created or updated)."""
        return await call("set_material", project=project, object_name=object_name, base_color=base_color,
                          metallic=metallic, roughness=roughness, emission_color=emission_color,
                          emission_strength=emission_strength, alpha=alpha, material_name=material_name)

    @mcp.tool(annotations=EDIT)
    async def add_light(
        project: Project,
        light_type: Literal["AREA", "POINT", "SPOT", "SUN"] = "AREA",
        name: str | None = None,
        location: Vec3 | None = None,
        look_at: Vec3 | None = None,
        energy: Annotated[float | None, Field(ge=0, description="Watts (SUN: strength, ~1-10)")] = None,
        color: Color | None = None,
        size: Annotated[float, Field(gt=0, description="Area size / soft shadow radius in meters")] = 1.0,
    ) -> dict[str, Any]:
        """Add a light pointing at look_at (default: the origin)."""
        return await call("add_light", project=project, light_type=light_type, name=name, location=location,
                          look_at=look_at, energy=energy, color=color, size=size)

    @mcp.tool(annotations=EDIT)
    async def set_camera(
        project: Project,
        location: Vec3 | None = None,
        look_at: Vec3 | None = None,
        rotation_deg: Vec3 | None = None,
        lens_mm: Annotated[float | None, Field(gt=1, le=500)] = None,
        name: str = "Camera",
    ) -> dict[str, Any]:
        """Position the scene camera (created if missing) and make it the active camera."""
        return await call("set_camera", project=project, location=location, look_at=look_at,
                          rotation_deg=rotation_deg, lens_mm=lens_mm, name=name)

    @mcp.tool(annotations=EDIT)
    async def set_world(
        project: Project,
        color: Color | None = None,
        strength: Annotated[float | None, Field(ge=0)] = None,
        hdri_asset: Annotated[str | None, Field(description="An .hdr/.exr from list_assets to light the scene")] = None,
    ) -> dict[str, Any]:
        """Set the background: a flat color or an HDRI environment, and its strength."""
        return await call("set_world", project=project, color=color, strength=strength, hdri_asset=hdri_asset)

    @mcp.tool(annotations=EDIT)
    async def animate_object(
        project: Project,
        object_name: str,
        property: Literal["location", "rotation_deg", "scale", "visible", "light_energy", "lens_mm"],
        keyframes: Annotated[list[Keyframe], Field(min_length=1)],
        interpolation: Literal["BEZIER", "LINEAR", "CONSTANT"] = "BEZIER",
        clear_existing: Annotated[bool, Field(description="Remove the object's existing animation first")] = False,
    ) -> dict[str, Any]:
        """Insert keyframes on an object. The scene's frame range grows if keyframes go past its end."""
        return await call("animate", project=project, object_name=object_name, property=property,
                          keyframes=[k.model_dump() for k in keyframes], interpolation=interpolation,
                          clear_existing=clear_existing)

    @mcp.tool(annotations=EDIT)
    async def set_render_settings(
        project: Project,
        engine: Engine | None = None,
        samples: Annotated[int | None, Field(ge=1, le=4096)] = None,
        resolution_x: Annotated[int | None, Field(ge=16, le=7680)] = None,
        resolution_y: Annotated[int | None, Field(ge=16, le=7680)] = None,
        resolution_percentage: Annotated[int | None, Field(ge=1, le=100)] = None,
        fps: Annotated[int | None, Field(ge=1, le=120)] = None,
        frame_start: int | None = None,
        frame_end: int | None = None,
        film_transparent: bool | None = None,
    ) -> dict[str, Any]:
        """Change render engine, samples, resolution, fps or frame range of a project."""
        return await call("render_settings", project=project, engine=engine, samples=samples,
                          resolution_x=resolution_x, resolution_y=resolution_y,
                          resolution_percentage=resolution_percentage, fps=fps, frame_start=frame_start,
                          frame_end=frame_end, film_transparent=film_transparent)

    # ------------------------------------------------------------------ assets

    @mcp.tool(annotations=READ_ONLY)
    async def list_assets() -> list[dict[str, Any]]:
        """List files downloaded with download_asset (models, HDRIs, textures)."""
        return await asyncio.to_thread(assets.list_assets, settings.root / "assets")

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def download_asset(
        url: Annotated[str, Field(description="Public https URL of a .glb/.fbx/.obj/.usdz/... model, "
                                              ".hdr/.exr HDRI or image")],
        filename: Annotated[str | None, Field(description="Name to save as (keeps the extension rule)")] = None,
    ) -> dict[str, Any]:
        """Download a file onto the Blender server so import_asset / set_world can use it.
        Prefer single-file .glb models."""
        low = low_disk_message(settings.root, settings.min_free_gb)
        if low:
            raise ToolError(low)
        try:
            path = await asyncio.to_thread(assets.download, url, settings.root / "assets",
                                           settings.max_asset_bytes, filename)
        except assets.AssetError as e:
            raise ToolError(str(e)) from None
        return {"asset": path.name, "bytes": path.stat().st_size}

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_asset(asset: Annotated[str, Field(description="File name from list_assets")]) -> dict[str, Any]:
        """Delete a downloaded asset file from the server (scenes that already imported it keep their copy)."""
        assets_dir = (settings.root / "assets").resolve()
        path = (assets_dir / asset).resolve()
        if path.parent != assets_dir or not path.is_file():
            raise ToolError(f"asset '{asset}' not found; see list_assets")
        path.unlink()
        return {"deleted": path.name}

    @mcp.tool(annotations=EDIT)
    async def import_asset(
        project: Project,
        asset: Annotated[str, Field(description="File name from list_assets")],
        name: Annotated[str | None, Field(description="Name of the empty that groups the import")] = None,
        location: Annotated[Vec3 | None, Field(description="Where the bottom center of the model goes")] = None,
        target_size: Annotated[float | None, Field(gt=0, description="Scale so the largest side is this many meters")] = None,
        rotation_deg: Vec3 | None = None,
    ) -> dict[str, Any]:
        """Import a downloaded model into the scene, grouped under one empty, optionally rescaled and
        placed on the ground. Returns its world bounding box."""
        return await call("import_asset", timeout=300, project=project, asset=asset, name=name,
                          location=location, target_size=target_size, rotation_deg=rotation_deg)

    # ------------------------------------------------------------------ code

    @mcp.tool(annotations=DESTRUCTIVE)
    async def execute_blender_code(
        project: Project,
        code: Annotated[str, Field(description="Python using bpy; runs in the project's scene")],
        timeout_s: Annotated[int, Field(ge=1, le=600)] = 120,
    ) -> dict[str, Any]:
        """Run Python inside Blender for anything the other tools do not cover. print() output and a
        variable named `result` come back. The project is saved afterwards."""
        client = current_client.get()
        if client is not None and "exec" not in client.scopes:
            raise ToolError("this client's token does not allow execute_blender_code")
        return await call("exec", timeout=timeout_s + 15, project=project, code=code, timeout_s=timeout_s)

    # ------------------------------------------------------------------ rendering

    @mcp.tool(structured_output=False, annotations=READ_ONLY)
    async def render_preview(
        project: Project,
        frame: int | None = None,
        max_size: Annotated[int, Field(ge=64, le=2048, description="Longest side in pixels")] = 768,
        samples: Annotated[int | None, Field(ge=1, le=512)] = None,
        engine: Engine | None = None,
    ) -> list[Any]:
        """Render a small, fast JPEG preview of one frame and return it as an image. Nothing is saved."""
        info = await call("preview", timeout=300, project=project, frame=frame, max_size=max_size,
                          samples=samples, engine=engine)
        path = Path(info.pop("path")).resolve()
        if path.parent != preview_dir:
            raise ToolError("worker returned an unexpected preview path")
        try:
            data = await asyncio.to_thread(path.read_bytes)
        finally:
            path.unlink(missing_ok=True)
        return [json.dumps(info), Image(data=data, format="jpeg")]

    @mcp.tool(annotations=EDIT)
    async def render_still(
        project: Project,
        frame: int | None = None,
        engine: Engine | None = None,
        samples: Annotated[int | None, Field(ge=1, le=4096)] = None,
        resolution_percentage: Annotated[int | None, Field(ge=1, le=100)] = None,
    ) -> dict[str, Any]:
        """Start a full-quality PNG render of one frame as a background job. Returns a job_id at once."""
        return await submit(project, "still", {"engine": engine, "samples": samples,
                                               "resolution_percentage": resolution_percentage}, frame)

    @mcp.tool(annotations=EDIT)
    async def render_animation(
        project: Project,
        engine: Engine | None = None,
        samples: Annotated[int | None, Field(ge=1, le=4096)] = None,
        frame_start: int | None = None,
        frame_end: int | None = None,
        resolution_percentage: Annotated[int | None, Field(ge=1, le=100)] = None,
    ) -> dict[str, Any]:
        """Start rendering the frame range to an H.264 MP4 as a background job. Returns a job_id at once."""
        return await submit(project, "animation", {"engine": engine, "samples": samples,
                                                   "frame_start": frame_start, "frame_end": frame_end,
                                                   "resolution_percentage": resolution_percentage})

    @mcp.tool(annotations=READ_ONLY)
    async def get_job(job_id: JobId) -> dict[str, Any]:
        """Status, progress and ETA of a render job."""
        return jobs.describe(job_or_error(job_id))

    @mcp.tool(annotations=READ_ONLY)
    async def list_jobs(limit: Annotated[int, Field(ge=1, le=100)] = 20) -> list[dict[str, Any]]:
        """Most recent render jobs, newest first."""
        return [jobs.describe(j) for j in jobs.recent(limit)]

    @mcp.tool(annotations=DESTRUCTIVE)
    async def cancel_job(job_id: JobId) -> dict[str, Any]:
        """Cancel a queued or running render job."""
        try:
            return jobs.describe(await jobs.cancel(job_id))
        except JobError as e:
            raise ToolError(str(e)) from None

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_job(job_id: JobId) -> dict[str, Any]:
        """Delete a finished job and its result file from the server now, instead of waiting for
        automatic cleanup. Use it after the result has been downloaded and stored elsewhere."""
        try:
            job = jobs.delete(job_id)
        except JobError as e:
            raise ToolError(str(e)) from None
        return {"deleted": job.id, "project": job.project}

    @mcp.tool(structured_output=False, annotations=READ_ONLY)
    async def get_job_result(job_id: JobId, include_preview: bool = True) -> list[Any]:
        """For a finished job: a signed download URL (no token needed, valid 24 h) and, for stills, a
        small preview image. The file itself is never sent inline."""
        job = job_or_error(job_id)
        path = jobs.output_path(job)
        if path is None:
            raise ToolError(f"job {job_id} is {job.status}; the result is available when status is 'done'")
        url, exp = signing.signed_url(_public_base_url(settings), settings.signing_key, job.id, path.name,
                                      settings.download_ttl_s)
        info = {
            "job_id": job.id,
            "project": job.project,
            "file": path.name,
            "content_type": "video/mp4" if path.suffix == ".mp4" else "image/png",
            "bytes": path.stat().st_size,
            "download_url": url,
            "expires_at": iso(exp),
            "deleted_from_server_at": iso(jobs.expires_at(job)),
            "how_to_download": f"curl -fL -o {job.project}{path.suffix} '<download_url>'",
        }
        content: list[Any] = [json.dumps(info)]
        thumb = path.parent / "thumb.jpg"
        if include_preview and thumb.is_file():
            content.append(Image(data=await asyncio.to_thread(thumb.read_bytes), format="jpeg"))
        return content

    # ------------------------------------------------------------------ plain HTTP routes

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    @mcp.custom_route("/files/{job_id}/{filename}", methods=["GET", "HEAD"])
    async def download(request: Request) -> Response:
        job_id, filename = request.path_params["job_id"], request.path_params["filename"]
        q = request.query_params
        if not signing.verify(settings.signing_key, job_id, filename, q.get("exp"), q.get("sig")):
            return JSONResponse({"error": "invalid or expired link"}, status_code=403)
        try:
            job = jobs.get(job_id)
        except JobError:
            return JSONResponse({"error": "not found"}, status_code=404)
        path = jobs.output_path(job)
        if path is None or path.name != filename:
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(path, filename=f"{job.project}-{job.id}{path.suffix}",
                            media_type="video/mp4" if path.suffix == ".mp4" else "image/png")

    return mcp


def build_app(mcp: MCPServer, settings: Settings):
    hosts = [f"127.0.0.1:{settings.port}", f"localhost:{settings.port}", *settings.allowed_hosts]
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=[f"https://{h}" for h in settings.allowed_hosts],
        ),
        host=settings.host,
    )
    return BearerAuthMiddleware(inner, settings.clients)
