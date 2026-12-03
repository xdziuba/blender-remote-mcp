"""Run by the installers inside Blender to see which GPU paths really work on this machine.

    blender -b --factory-startup --python detect_gpu.py -- <output.png>

Prints one line:  DETECT cycles=<METAL|OPTIX|CUDA|HIP|ONEAPI|CPU> eevee=<gpu|software|no> renderer=<name>
"eevee=software" means EEVEE rendered on a CPU rasterizer (Mesa llvmpipe, e.g. in a VM without a GPU),
which works but is slow, so the installers then default to Cycles.
"""

import os
import sys

import bpy

out = sys.argv[sys.argv.index("--") + 1]
candidates = ["METAL"] if sys.platform == "darwin" else ["OPTIX", "CUDA", "HIP", "ONEAPI"]

cycles = "CPU"
try:
    cprefs = bpy.context.preferences.addons["cycles"].preferences
    for kind in candidates:
        try:
            cprefs.compute_device_type = kind
        except TypeError:
            continue  # this Blender build has no such backend
        cprefs.get_devices()
        if any(d.type == kind for d in cprefs.devices):
            cycles = kind
            break
except Exception as e:  # noqa: BLE001 - detection must never abort the installer
    print(f"DETECT_WARN cycles: {e}", flush=True)

eevee, renderer = "no", "-"
scene = bpy.context.scene
try:
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.render.resolution_percentage = 100
    scene.render.filepath = out
    bpy.ops.render.render(write_still=True)
    if os.path.exists(out) and os.path.getsize(out) > 0:
        eevee = "gpu"
except Exception as e:  # noqa: BLE001
    print(f"DETECT_WARN eevee: {e}", flush=True)

if eevee == "gpu":
    try:
        import gpu

        renderer = gpu.platform.renderer_get().replace(" ", "_")
        if any(w in renderer.lower() for w in ("llvmpipe", "softpipe", "swrast", "software")):
            eevee = "software"
    except Exception as e:  # noqa: BLE001
        print(f"DETECT_WARN renderer: {e}", flush=True)

print(f"DETECT cycles={cycles} eevee={eevee} renderer={renderer}", flush=True)
