"""One render job, run in its own `blender -b` process by the MCP server.

    blender -b --factory-startup --disable-autoexec <job>/scene.blend \
        --python-exit-code 1 --python render_job.py -- <job>/job.json

The .blend is a snapshot of the project taken when the job was submitted.
Python stored inside it never runs (--disable-autoexec); only this script does.
Progress goes to stdout as `MCP_PROGRESS <done> <total>`, the result as
`MCP_DONE {json}`.
"""

import glob
import json
import os
import sys

import bpy

ENGINES = {"eevee": "BLENDER_EEVEE", "cycles": "CYCLES", "workbench": "BLENDER_WORKBENCH"}


def emit(tag, payload=""):
    print(f"{tag} {payload}".rstrip(), flush=True)


def set_media(image_settings, media):
    if hasattr(image_settings, "media_type"):  # Blender 5.0+
        image_settings.media_type = media


def configure_cycles_device():
    """GPU for Cycles from BLENDER_MCP_CYCLES_DEVICE (METAL on a Mac, CUDA/OPTIX/HIP on Linux); CPU if absent."""
    wanted = os.environ.get("BLENDER_MCP_CYCLES_DEVICE", "CPU").upper()
    if wanted == "CPU":
        return "CPU"
    try:
        cprefs = bpy.context.preferences.addons["cycles"].preferences
        cprefs.compute_device_type = wanted
        cprefs.get_devices()
        found = False
        for d in cprefs.devices:
            d.use = d.type == wanted
            found = found or d.use
        if found:
            emit("MCP_INFO", f"cycles device {wanted}")
            return "GPU"
    except (KeyError, TypeError, AttributeError) as e:
        emit("MCP_WARN", f"cycles {wanted} unavailable: {e}")
    return "CPU"


def write_thumbnail(src, dst, max_size=512):
    try:
        img = bpy.data.images.load(src)
        w, h = img.size
        scale = max_size / max(w, h)
        if scale < 1:
            img.scale(max(1, int(w * scale)), max(1, int(h * scale)))
        img.filepath_raw = dst
        img.file_format = "JPEG"
        img.save()
    except Exception as e:  # a missing thumbnail must not fail the render
        emit("MCP_WARN", f"thumbnail failed: {e}")


def main():
    job_path = sys.argv[sys.argv.index("--") + 1]
    with open(job_path) as f:
        job = json.load(f)
    job_dir = os.path.dirname(os.path.abspath(job_path))
    scene = bpy.context.scene
    r = scene.render
    ov = job.get("overrides") or {}

    if ov.get("engine"):
        r.engine = ENGINES[ov["engine"]]
    if r.engine == "CYCLES":
        scene.cycles.device = configure_cycles_device()
    if ov.get("samples"):
        if r.engine == "CYCLES":
            scene.cycles.samples = int(ov["samples"])
        elif r.engine == "BLENDER_EEVEE":
            scene.eevee.taa_render_samples = int(ov["samples"])
    if ov.get("resolution_percentage"):
        r.resolution_percentage = int(ov["resolution_percentage"])
    if ov.get("frame_start") is not None:
        scene.frame_start = int(ov["frame_start"])
    if ov.get("frame_end") is not None:
        scene.frame_end = int(ov["frame_end"])
    r.use_file_extension = True

    kind = job["kind"]
    total = 1 if kind == "still" else scene.frame_end - scene.frame_start + 1
    done = [0]

    def on_frame(_scene, *_args):
        done[0] += 1
        emit("MCP_PROGRESS", f"{done[0]} {total}")

    bpy.app.handlers.render_post.append(on_frame)
    im = r.image_settings
    emit("MCP_START", json.dumps({"engine": r.engine, "frames": total,
                                  "resolution": [r.resolution_x * r.resolution_percentage // 100,
                                                 r.resolution_y * r.resolution_percentage // 100]}))

    if kind == "still":
        set_media(im, "IMAGE")
        im.file_format = "PNG"
        im.color_mode = "RGBA" if r.film_transparent else "RGB"
        frame = job.get("frame")
        scene.frame_set(int(frame) if frame is not None else scene.frame_current)
        out = os.path.join(job_dir, "output.png")
        r.filepath = out
        bpy.ops.render.render(write_still=True)
        write_thumbnail(out, os.path.join(job_dir, "thumb.jpg"))
    else:
        set_media(im, "VIDEO")
        im.file_format = "FFMPEG"
        ff = r.ffmpeg
        ff.format = "MPEG4"
        ff.codec = "H264"
        ff.constant_rate_factor = "HIGH"
        ff.ffmpeg_preset = "GOOD"
        ff.gopsize = max(1, round(r.fps / r.fps_base))
        ff.audio_codec = "NONE"
        r.filepath = os.path.join(job_dir, "output_")
        bpy.ops.render.render(animation=True)
        produced = sorted(glob.glob(os.path.join(job_dir, "output_*.mp4")))
        if not produced:
            raise RuntimeError("Blender finished but wrote no .mp4 file")
        out = os.path.join(job_dir, "output.mp4")
        os.replace(produced[-1], out)

    emit("MCP_DONE", json.dumps({"output": os.path.basename(out), "bytes": os.path.getsize(out)}))


main()
