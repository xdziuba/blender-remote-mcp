"""Blender Worker for the blender-remote MCP server.

Runs inside a long-lived `blender -b` process (blender-mcp-worker.service) and
answers one JSON request per connection on a Unix socket. It never opens a TCP
port and its systemd unit has no network access.

Every scene operation names a project. The worker opens that project's .blend
file when it is not the one already loaded and saves it after every change, so
render jobs and worker restarts always see the latest state.

Usage:
    blender -b --factory-startup --python worker.py -- \
        --socket /srv/blender-mcp/run/worker.sock --root /srv/blender-mcp
"""

import argparse
import contextlib
import io
import json
import math
import os
import re
import signal
import socket
import sys
import time
import traceback
import uuid

import bpy
import mathutils
from mathutils import Vector

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_CHARS = 20_000

PRESETS = {
    "reel_9x16": (1080, 1920),
    "portrait_4x5": (1080, 1350),
    "square": (1080, 1080),
    "landscape_16x9": (1920, 1080),
}
ENGINES = {"eevee": "BLENDER_EEVEE", "cycles": "CYCLES", "workbench": "BLENDER_WORKBENCH"}
ENGINE_NAMES = {v: k for k, v in ENGINES.items()}
SHADED_TYPES = {"MESH", "CURVE", "SURFACE", "META", "FONT"}
IMPORTERS = {
    ".glb": lambda p: bpy.ops.import_scene.gltf(filepath=p),
    ".gltf": lambda p: bpy.ops.import_scene.gltf(filepath=p),
    ".fbx": lambda p: bpy.ops.import_scene.fbx(filepath=p),
    ".obj": lambda p: bpy.ops.wm.obj_import(filepath=p),
    ".stl": lambda p: bpy.ops.wm.stl_import(filepath=p),
    ".ply": lambda p: bpy.ops.wm.ply_import(filepath=p),
    ".usd": lambda p: bpy.ops.wm.usd_import(filepath=p),
    ".usda": lambda p: bpy.ops.wm.usd_import(filepath=p),
    ".usdc": lambda p: bpy.ops.wm.usd_import(filepath=p),
    ".usdz": lambda p: bpy.ops.wm.usd_import(filepath=p),
    ".abc": lambda p: bpy.ops.wm.alembic_import(filepath=p),
    ".dae": lambda p: bpy.ops.wm.collada_import(filepath=p),
}


class OpError(Exception):
    """A problem with the request; the message goes back to the client."""


def log(msg):
    print(f"[worker] {msg}", flush=True)


# --------------------------------------------------------------------------- helpers


CYCLES_DEVICE = "CPU"  # set from --cycles-device in main(): CPU, METAL, CUDA, OPTIX, HIP, ONEAPI
CYCLES_GPU_OK = False


def apply_prefs():
    """Per-process preferences. read_factory_settings() resets them, so this runs after every load."""
    global CYCLES_GPU_OK
    prefs = bpy.context.preferences
    prefs.filepaths.save_version = 0  # no .blend1 backups next to projects
    CYCLES_GPU_OK = False
    if CYCLES_DEVICE == "CPU":
        return
    try:
        cprefs = prefs.addons["cycles"].preferences
        cprefs.compute_device_type = CYCLES_DEVICE
        cprefs.get_devices()
        for d in cprefs.devices:
            d.use = d.type == CYCLES_DEVICE
            CYCLES_GPU_OK = CYCLES_GPU_OK or d.use
    except (KeyError, TypeError, AttributeError) as e:
        log(f"Cycles {CYCLES_DEVICE} unavailable, using CPU: {e}")


def cycles_device_for_scene():
    return "GPU" if CYCLES_GPU_OK else "CPU"


def vec3(value, what):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise OpError(f"{what} must be a list of 3 numbers")
    try:
        return [float(v) for v in value]
    except (TypeError, ValueError):
        raise OpError(f"{what} must be a list of 3 numbers") from None


def parse_color(value, what="color"):
    """'#RRGGBB' (sRGB, like a design tool) or [r, g, b(, a)] linear 0-1 -> linear RGBA."""
    if isinstance(value, str):
        h = value.strip().lstrip("#")
        if len(h) != 6 or any(c not in "0123456789abcdefABCDEF" for c in h):
            raise OpError(f"{what} must be '#RRGGBB' or [r, g, b]")
        srgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in srgb]
        return (lin[0], lin[1], lin[2], 1.0)
    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        vals = [float(v) for v in value]
        return (vals[0], vals[1], vals[2], vals[3] if len(vals) == 4 else 1.0)
    raise OpError(f"{what} must be '#RRGGBB' or [r, g, b]")


def point_at(obj, target):
    direction = Vector(target) - obj.location
    if direction.length < 1e-6:
        raise OpError("look_at target is at the object's own location")
    obj.rotation_mode = "XYZ"
    obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def rounded(seq, nd=4):
    return [round(float(v), nd) for v in seq]


def get_object(name):
    obj = bpy.data.objects.get(name)
    if obj is None:
        names = ", ".join(o.name for o in list(bpy.data.objects)[:30])
        raise OpError(f"object '{name}' not found; objects in scene: {names or '(none)'}")
    return obj


def object_summary(obj):
    info = {
        "name": obj.name,
        "type": obj.type,
        "location": rounded(obj.location),
        "rotation_deg": [round(math.degrees(a), 2) for a in obj.rotation_euler],
        "scale": rounded(obj.scale),
        "dimensions": rounded(obj.dimensions),
        "parent": obj.parent.name if obj.parent else None,
        "visible_in_render": not obj.hide_render,
        "animated": bool(obj.animation_data and obj.animation_data.action),
    }
    if obj.type in SHADED_TYPES and obj.data is not None:
        info["materials"] = [m.name for m in obj.data.materials if m]
    if obj.type == "LIGHT":
        info["light"] = {"type": obj.data.type, "energy": obj.data.energy, "color": rounded(obj.data.color)}
    if obj.type == "CAMERA":
        info["camera"] = {"lens_mm": obj.data.lens, "is_active": bpy.context.scene.camera == obj}
    if obj.type == "FONT":
        info["text"] = obj.data.body
    return info


def world_bbox(objects):
    bpy.context.view_layer.update()
    pts = []
    for o in objects:
        if o.type in SHADED_TYPES:
            pts.extend(o.matrix_world @ Vector(c) for c in o.bound_box)
    if not pts:
        return None
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return lo, hi


def principled(mat):
    if mat.node_tree is None:
        mat.use_nodes = True  # Blender < 5 creates the node tree on demand
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nodes.new("ShaderNodeBsdfPrincipled")
        out = next((n for n in nodes if n.type == "OUTPUT_MATERIAL"), None) or nodes.new("ShaderNodeOutputMaterial")
        links.new(bsdf.outputs[0], out.inputs[0])
    return bsdf


def world_background(world):
    if world.node_tree is None:
        world.use_nodes = True
    nodes, links = world.node_tree.nodes, world.node_tree.links
    bg = next((n for n in nodes if n.type == "BACKGROUND"), None)
    if bg is None:
        bg = nodes.new("ShaderNodeBackground")
        out = next((n for n in nodes if n.type == "OUTPUT_WORLD"), None) or nodes.new("ShaderNodeOutputWorld")
        links.new(bg.outputs[0], out.inputs[0])
    return bg


def set_engine(scene, engine, samples=None):
    ident = ENGINES.get(engine)
    if ident is None:
        raise OpError(f"engine must be one of {sorted(ENGINES)}")
    try:
        scene.render.engine = ident
    except TypeError as e:
        raise OpError(f"engine '{engine}' is not available in this Blender: {e}") from None
    if ident == "CYCLES":
        scene.cycles.device = cycles_device_for_scene()
        scene.cycles.use_denoising = True
        if samples:
            scene.cycles.samples = int(samples)
    elif ident == "BLENDER_EEVEE" and samples:
        scene.eevee.taa_render_samples = int(samples)


def render_summary(scene):
    r = scene.render
    engine = ENGINE_NAMES.get(r.engine, r.engine)
    samples = None
    if r.engine == "CYCLES":
        samples = scene.cycles.samples
    elif r.engine == "BLENDER_EEVEE":
        samples = scene.eevee.taa_render_samples
    return {
        "engine": engine,
        "samples": samples,
        "resolution": [r.resolution_x, r.resolution_y],
        "resolution_percentage": r.resolution_percentage,
        "fps": round(r.fps / r.fps_base, 3),
        "frame_range": [scene.frame_start, scene.frame_end],
        "duration_s": round((scene.frame_end - scene.frame_start + 1) * r.fps_base / r.fps, 3),
        "film_transparent": r.film_transparent,
    }


def jsonable(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)[:MAX_OUTPUT_CHARS]


def truncate(text):
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n... [truncated {len(text) - MAX_OUTPUT_CHARS} chars]"


# --------------------------------------------------------------------------- worker


class Worker:
    MUTATING = {
        "add_object", "update_object", "delete_object", "set_material", "add_light", "set_camera",
        "set_world", "animate", "render_settings", "import_asset", "exec",
    }
    NO_PROJECT = {"ping", "list_projects", "create_project", "delete_project", "expire_projects"}

    def __init__(self, root, default_engine):
        self.root = root
        self.projects_dir = os.path.join(root, "projects")
        self.assets_dir = os.path.join(root, "assets")
        self.tmp_dir = os.path.join(root, "run", "tmp")
        for d in (self.projects_dir, self.tmp_dir):
            os.makedirs(d, exist_ok=True)
        self.default_engine = default_engine
        self.current = None
        self.ops = {
            "ping": self.op_ping,
            "list_projects": self.op_list_projects,
            "create_project": self.op_create_project,
            "scene_info": self.op_scene_info,
            "add_object": self.op_add_object,
            "update_object": self.op_update_object,
            "delete_object": self.op_delete_object,
            "set_material": self.op_set_material,
            "add_light": self.op_add_light,
            "set_camera": self.op_set_camera,
            "set_world": self.op_set_world,
            "animate": self.op_animate,
            "render_settings": self.op_render_settings,
            "import_asset": self.op_import_asset,
            "exec": self.op_exec,
            "preview": self.op_preview,
            "snapshot": self.op_snapshot,
            "delete_project": self.op_delete_project,
            "expire_projects": self.op_expire_projects,
        }

    # ---- project files

    def project_path(self, name):
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise OpError("project must match [a-z0-9][a-z0-9_-]{0,63} (lowercase, digits, _ and -)")
        return os.path.join(self.projects_dir, name + ".blend")

    def use_project(self, name):
        path = self.project_path(name)
        if not os.path.exists(path):
            raise OpError(f"project '{name}' does not exist (projects unused for a long time are "
                          "deleted automatically); call create_project first")
        os.utime(path)  # mtime = last use; projects unused for N days expire (expire_projects)
        if self.current == name and bpy.data.filepath == path:
            return
        bpy.ops.wm.open_mainfile(filepath=path, load_ui=False, use_scripts=False)
        apply_prefs()
        if bpy.context.scene.render.engine == "CYCLES":
            bpy.context.scene.cycles.device = cycles_device_for_scene()
        self.current = name

    def unload(self):
        """Drop the open project so a deleted file is never saved back by a later call."""
        bpy.ops.wm.read_factory_settings(use_empty=True)
        apply_prefs()
        self.current = None

    def save(self):
        bpy.ops.wm.save_as_mainfile(filepath=self.project_path(self.current), check_existing=False)

    def handle(self, req):
        op = req.get("op")
        args = dict(req.get("args") or {})
        fn = self.ops.get(op)
        if fn is None:
            raise OpError(f"unknown op {op!r}")
        if op not in self.NO_PROJECT:
            self.use_project(args.pop("project", None))
        result = fn(**args)
        if op in self.MUTATING:
            self.save()
        return result

    # ---- ops

    def op_ping(self):
        engines = [i.identifier for i in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
        return {
            "blender": bpy.app.version_string,
            "python": sys.version.split()[0],
            "current_project": self.current,
            "default_engine": self.default_engine,
            "cycles_device": CYCLES_DEVICE if CYCLES_GPU_OK else "CPU",
            "engines": [ENGINE_NAMES.get(e, e) for e in engines],
        }

    def op_list_projects(self):
        out = []
        for fn in sorted(os.listdir(self.projects_dir)):
            if fn.endswith(".blend"):
                st = os.stat(os.path.join(self.projects_dir, fn))
                out.append({"project": fn[:-6], "bytes": st.st_size, "last_used": int(st.st_mtime)})
        return out

    def op_delete_project(self, project):
        path = self.project_path(project)
        if not os.path.exists(path):
            raise OpError(f"project '{project}' does not exist")
        if self.current == project:
            self.unload()
        os.remove(path)
        return {"deleted": project}

    def op_expire_projects(self, max_age_days):
        cutoff = time.time() - float(max_age_days) * 86400
        deleted = []
        for fn in sorted(os.listdir(self.projects_dir)):
            path = os.path.join(self.projects_dir, fn)
            if fn.endswith(".blend") and os.path.isfile(path) and os.stat(path).st_mtime < cutoff:
                if self.current == fn[:-6]:
                    self.unload()
                os.remove(path)
                deleted.append(fn[:-6])
        return {"deleted": deleted}

    def op_create_project(self, project, preset="reel_9x16", fps=30, duration_s=5.0, engine="auto",
                          overwrite=False):
        path = self.project_path(project)
        if os.path.exists(path) and not overwrite:
            raise OpError(f"project '{project}' already exists (pass overwrite=true to replace it)")
        if preset not in PRESETS:
            raise OpError(f"preset must be one of {sorted(PRESETS)}")
        fps = int(fps)
        if not 1 <= fps <= 120:
            raise OpError("fps must be between 1 and 120")
        bpy.ops.wm.read_factory_settings(use_empty=True)
        apply_prefs()
        scene = bpy.context.scene
        w, h = PRESETS[preset]
        r = scene.render
        r.resolution_x, r.resolution_y, r.resolution_percentage = w, h, 100
        r.fps, r.fps_base = fps, 1.0
        scene.frame_start, scene.frame_current = 1, 1
        scene.frame_end = max(1, round(float(duration_s) * fps))

        world = bpy.data.worlds.new("World")
        scene.world = world
        bg = world_background(world)
        bg.inputs["Color"].default_value = parse_color("#101014")
        bg.inputs["Strength"].default_value = 1.0

        cam = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
        scene.collection.objects.link(cam)
        cam.location = (0.0, -9.0, 1.6)
        point_at(cam, (0.0, 0.0, 1.0))
        cam.data.lens = 50
        scene.camera = cam

        for name, loc, energy, size in (("Key", (3.5, -4.0, 5.0), 900.0, 3.0), ("Rim", (-4.0, 3.5, 4.0), 500.0, 2.0)):
            light = bpy.data.objects.new(name, bpy.data.lights.new(name, type="AREA"))
            light.data.energy, light.data.size = energy, size
            scene.collection.objects.link(light)
            light.location = loc
            point_at(light, (0.0, 0.0, 0.8))

        # Factory Cycles uses 4096 samples: far too slow for this CPU. Sane defaults for both engines.
        scene.cycles.samples, scene.cycles.use_denoising = 64, True
        scene.cycles.device = cycles_device_for_scene()
        scene.eevee.taa_render_samples = 64
        set_engine(scene, self.default_engine if engine == "auto" else engine)
        self.current = project
        self.save()
        return {"project": project, "preset": preset, "objects": [o.name for o in scene.objects],
                "render": render_summary(scene)}

    def op_scene_info(self):
        scene = bpy.context.scene
        world = None
        if scene.world and scene.world.node_tree:
            bg = next((n for n in scene.world.node_tree.nodes if n.type == "BACKGROUND"), None)
            if bg:
                world = {"color": rounded(bg.inputs["Color"].default_value),
                         "strength": bg.inputs["Strength"].default_value,
                         "uses_texture": bg.inputs["Color"].is_linked}
        return {
            "project": self.current,
            "camera": scene.camera.name if scene.camera else None,
            "render": render_summary(scene),
            "world": world,
            "objects": [object_summary(o) for o in scene.objects],
            "materials": [m.name for m in bpy.data.materials],
        }

    def op_add_object(self, primitive, name=None, location=(0, 0, 0), rotation_deg=(0, 0, 0), scale=(1, 1, 1),
                      size=1.0, text=None, color=None, smooth=True):
        loc = vec3(location, "location")
        rot = [math.radians(a) for a in vec3(rotation_deg, "rotation_deg")]
        size = float(size)
        if size <= 0:
            raise OpError("size must be positive")
        ops = bpy.ops
        if primitive == "cube":
            ops.mesh.primitive_cube_add(size=size, location=loc, rotation=rot)
        elif primitive == "sphere":
            ops.mesh.primitive_uv_sphere_add(radius=size / 2, segments=64, ring_count=32, location=loc, rotation=rot)
        elif primitive == "ico_sphere":
            ops.mesh.primitive_ico_sphere_add(radius=size / 2, subdivisions=3, location=loc, rotation=rot)
        elif primitive == "cylinder":
            ops.mesh.primitive_cylinder_add(radius=size / 2, depth=size, vertices=64, location=loc, rotation=rot)
        elif primitive == "cone":
            ops.mesh.primitive_cone_add(radius1=size / 2, depth=size, vertices=64, location=loc, rotation=rot)
        elif primitive == "torus":
            ops.mesh.primitive_torus_add(major_radius=size / 2, minor_radius=size / 8, major_segments=64,
                                         minor_segments=24, location=loc, rotation=rot)
        elif primitive == "plane":
            ops.mesh.primitive_plane_add(size=size, location=loc, rotation=rot)
        elif primitive == "monkey":
            ops.mesh.primitive_monkey_add(size=size, location=loc, rotation=rot)
        elif primitive == "text":
            ops.object.text_add(location=loc, rotation=rot)
        elif primitive == "empty":
            ops.object.empty_add(type="PLAIN_AXES", location=loc, rotation=rot)
        else:
            raise OpError("primitive must be one of cube, sphere, ico_sphere, cylinder, cone, torus, plane, "
                          "monkey, text, empty")
        obj = bpy.context.view_layer.objects.active
        if primitive == "text":
            obj.data.body = text or "Text"
            obj.data.size = size
            obj.data.extrude = 0.04 * size
            obj.data.align_x, obj.data.align_y = "CENTER", "CENTER"
        obj.scale = vec3(scale, "scale")
        if name:
            obj.name = name
            if obj.data is not None:
                obj.data.name = name
        if smooth and obj.type == "MESH" and primitive not in ("cube", "plane"):
            for poly in obj.data.polygons:
                poly.use_smooth = True
        if color is not None:
            self.apply_material(obj, base_color=color)
        return object_summary(obj)

    def op_update_object(self, name, location=None, rotation_deg=None, scale=None, look_at=None, visible=None,
                         parent=None, new_name=None):
        obj = get_object(name)
        if location is not None:
            obj.location = vec3(location, "location")
        if rotation_deg is not None:
            obj.rotation_mode = "XYZ"
            obj.rotation_euler = [math.radians(a) for a in vec3(rotation_deg, "rotation_deg")]
        if look_at is not None:
            point_at(obj, vec3(look_at, "look_at"))
        if scale is not None:
            obj.scale = vec3(scale, "scale")
        if visible is not None:
            obj.hide_render = obj.hide_viewport = not bool(visible)
        if parent is not None:
            if parent == "":
                mw = obj.matrix_world.copy()
                obj.parent = None
                obj.matrix_world = mw
            else:
                p = get_object(parent)
                obj.parent = p
                obj.matrix_parent_inverse = p.matrix_world.inverted()
        if new_name:
            obj.name = new_name
        return object_summary(obj)

    def op_delete_object(self, name, with_children=False):
        obj = get_object(name)
        doomed = [obj] + (list(obj.children_recursive) if with_children else [])
        names = [o.name for o in doomed]
        for o in doomed:
            bpy.data.objects.remove(o, do_unlink=True)
        return {"deleted": names}

    def apply_material(self, obj, material_name=None, base_color=None, metallic=None, roughness=None,
                       emission_color=None, emission_strength=None, alpha=None):
        if obj.type not in SHADED_TYPES:
            raise OpError(f"object '{obj.name}' is a {obj.type} and cannot have a material")
        mat_name = material_name or f"{obj.name}_material"
        mat = bpy.data.materials.get(mat_name) or bpy.data.materials.new(mat_name)
        bsdf = principled(mat)
        if base_color is not None:
            c = parse_color(base_color, "base_color")
            bsdf.inputs["Base Color"].default_value = c
            mat.diffuse_color = c
        if metallic is not None:
            bsdf.inputs["Metallic"].default_value = float(metallic)
        if roughness is not None:
            bsdf.inputs["Roughness"].default_value = float(roughness)
        if emission_color is not None:
            bsdf.inputs["Emission Color"].default_value = parse_color(emission_color, "emission_color")
            if emission_strength is None and bsdf.inputs["Emission Strength"].default_value == 0:
                bsdf.inputs["Emission Strength"].default_value = 1.0
        if emission_strength is not None:
            bsdf.inputs["Emission Strength"].default_value = float(emission_strength)
        if alpha is not None:
            bsdf.inputs["Alpha"].default_value = float(alpha)
        obj.data.materials.clear()
        obj.data.materials.append(mat)
        return mat

    def op_set_material(self, object_name, **kwargs):
        mat = self.apply_material(get_object(object_name), **kwargs)
        bsdf = principled(mat)
        return {"object": object_name, "material": mat.name,
                "base_color": rounded(bsdf.inputs["Base Color"].default_value),
                "metallic": bsdf.inputs["Metallic"].default_value,
                "roughness": bsdf.inputs["Roughness"].default_value,
                "emission_strength": bsdf.inputs["Emission Strength"].default_value}

    def op_add_light(self, light_type="AREA", name=None, location=(4, -4, 5), look_at=(0, 0, 0), energy=None,
                     color="#ffffff", size=1.0):
        light_type = str(light_type).upper()
        if light_type not in ("POINT", "SUN", "SPOT", "AREA"):
            raise OpError("light_type must be POINT, SUN, SPOT or AREA")
        name = name or light_type.title()
        data = bpy.data.lights.new(name, type=light_type)
        data.energy = float(energy if energy is not None else (4.0 if light_type == "SUN" else 800.0))
        data.color = parse_color(color)[:3]
        if light_type == "AREA":
            data.size = float(size)
        elif light_type in ("POINT", "SPOT"):
            data.shadow_soft_size = float(size) / 2
        obj = bpy.data.objects.new(name, data)
        bpy.context.scene.collection.objects.link(obj)
        obj.location = vec3(location, "location")
        if look_at is not None:
            point_at(obj, vec3(look_at, "look_at"))
        return object_summary(obj)

    def op_set_camera(self, location=None, look_at=None, rotation_deg=None, lens_mm=None, name="Camera"):
        scene = bpy.context.scene
        cam = bpy.data.objects.get(name)
        if cam is None:
            cam = bpy.data.objects.new(name, bpy.data.cameras.new(name))
            scene.collection.objects.link(cam)
        elif cam.type != "CAMERA":
            raise OpError(f"object '{name}' exists but is not a camera")
        if location is not None:
            cam.location = vec3(location, "location")
        if rotation_deg is not None:
            cam.rotation_mode = "XYZ"
            cam.rotation_euler = [math.radians(a) for a in vec3(rotation_deg, "rotation_deg")]
        if look_at is not None:
            point_at(cam, vec3(look_at, "look_at"))
        if lens_mm is not None:
            cam.data.lens = float(lens_mm)
        scene.camera = cam
        return object_summary(cam)

    def op_set_world(self, color=None, strength=None, hdri_asset=None):
        scene = bpy.context.scene
        world = scene.world or bpy.data.worlds.new("World")
        scene.world = world
        bg = world_background(world)
        nodes, links = world.node_tree.nodes, world.node_tree.links
        if hdri_asset:
            path = self.asset_path(hdri_asset)
            env = next((n for n in nodes if n.type == "TEX_ENVIRONMENT"), None) or nodes.new("ShaderNodeTexEnvironment")
            env.image = bpy.data.images.load(path, check_existing=True)
            links.new(env.outputs["Color"], bg.inputs["Color"])
        elif color is not None:
            for link in list(bg.inputs["Color"].links):
                links.remove(link)
            bg.inputs["Color"].default_value = parse_color(color)
        if strength is not None:
            bg.inputs["Strength"].default_value = float(strength)
        return {"strength": bg.inputs["Strength"].default_value, "uses_texture": bg.inputs["Color"].is_linked,
                "color": rounded(bg.inputs["Color"].default_value)}

    def op_animate(self, object_name, property, keyframes, interpolation="BEZIER", clear_existing=False,
                   extend_scene=True):
        obj = get_object(object_name)
        interpolation = str(interpolation).upper()
        if interpolation not in ("BEZIER", "LINEAR", "CONSTANT"):
            raise OpError("interpolation must be BEZIER, LINEAR or CONSTANT")
        if not isinstance(keyframes, list) or not keyframes:
            raise OpError("keyframes must be a non-empty list of {frame, value}")
        if clear_existing:
            obj.animation_data_clear()
        prefs = bpy.context.preferences.edit
        old_interp = prefs.keyframe_new_interpolation_type
        prefs.keyframe_new_interpolation_type = interpolation
        frames = []
        try:
            for kf in keyframes:
                try:
                    frame, value = int(kf["frame"]), kf["value"]
                except (KeyError, TypeError, ValueError):
                    raise OpError("each keyframe needs 'frame' (int) and 'value'") from None
                frames.append(frame)
                if property == "location":
                    obj.location = vec3(value, "value")
                    obj.keyframe_insert("location", frame=frame)
                elif property == "rotation_deg":
                    obj.rotation_mode = "XYZ"
                    obj.rotation_euler = [math.radians(a) for a in vec3(value, "value")]
                    obj.keyframe_insert("rotation_euler", frame=frame)
                elif property == "scale":
                    obj.scale = vec3(value, "value")
                    obj.keyframe_insert("scale", frame=frame)
                elif property == "visible":
                    obj.hide_render = obj.hide_viewport = not bool(value)
                    obj.keyframe_insert("hide_render", frame=frame)
                    obj.keyframe_insert("hide_viewport", frame=frame)
                elif property == "light_energy" and obj.type == "LIGHT":
                    obj.data.energy = float(value)
                    obj.data.keyframe_insert("energy", frame=frame)
                elif property == "lens_mm" and obj.type == "CAMERA":
                    obj.data.lens = float(value)
                    obj.data.keyframe_insert("lens", frame=frame)
                else:
                    raise OpError("property must be location, rotation_deg, scale or visible "
                                  "(light_energy for lights, lens_mm for cameras)")
        finally:
            prefs.keyframe_new_interpolation_type = old_interp
        scene = bpy.context.scene
        if extend_scene and max(frames) > scene.frame_end:
            scene.frame_end = max(frames)
        return {"object": obj.name, "property": property, "keyframes": len(frames),
                "frames": [min(frames), max(frames)], "scene_frame_range": [scene.frame_start, scene.frame_end]}

    def op_render_settings(self, engine=None, samples=None, resolution_x=None, resolution_y=None,
                           resolution_percentage=None, fps=None, frame_start=None, frame_end=None,
                           film_transparent=None):
        scene = bpy.context.scene
        r = scene.render
        if engine is not None:
            set_engine(scene, engine, samples)
        elif samples is not None:
            set_engine(scene, ENGINE_NAMES.get(r.engine, "cycles"), samples)
        for attr, val in (("resolution_x", resolution_x), ("resolution_y", resolution_y)):
            if val is not None:
                val = int(val)
                if not 16 <= val <= 7680 or val % 2:
                    raise OpError(f"{attr} must be an even number between 16 and 7680 (H.264 needs even sizes)")
                setattr(r, attr, val)
        if resolution_percentage is not None:
            r.resolution_percentage = max(1, min(100, int(resolution_percentage)))
        if fps is not None:
            r.fps, r.fps_base = int(fps), 1.0
        if frame_start is not None:
            scene.frame_start = int(frame_start)
        if frame_end is not None:
            scene.frame_end = int(frame_end)
        if scene.frame_end < scene.frame_start:
            raise OpError("frame_end must be >= frame_start")
        if film_transparent is not None:
            r.film_transparent = bool(film_transparent)
        return render_summary(scene)

    def asset_path(self, asset):
        base = os.path.realpath(self.assets_dir)
        path = os.path.realpath(os.path.join(base, str(asset)))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            raise OpError(f"asset '{asset}' not found; use list_assets / download_asset first")
        return path

    def op_import_asset(self, asset, name=None, location=(0, 0, 0), target_size=None, rotation_deg=(0, 0, 0)):
        path = self.asset_path(asset)
        ext = os.path.splitext(path)[1].lower()
        importer = IMPORTERS.get(ext)
        if importer is None:
            raise OpError(f"cannot import '{ext}' files; supported: {sorted(IMPORTERS)}")
        before = set(bpy.data.objects)
        try:
            importer(path)
        except (AttributeError, RuntimeError) as e:
            raise OpError(f"import of {ext} failed: {e}") from None
        new = [o for o in bpy.data.objects if o not in before]
        if not new:
            raise OpError("the file imported no objects")
        root = bpy.data.objects.new(name or os.path.splitext(os.path.basename(path))[0], None)
        bpy.context.scene.collection.objects.link(root)
        for o in new:
            if o.parent is None:
                o.parent = root
        box = world_bbox(new)
        if box and target_size:
            biggest = max(box[1] - box[0])
            if biggest > 0:
                s = float(target_size) / biggest
                root.scale = (s, s, s)
                box = world_bbox(new)
        if box:
            lo, hi = box
            target = Vector(vec3(location, "location"))
            root.location += Vector((target.x - (lo.x + hi.x) / 2, target.y - (lo.y + hi.y) / 2, target.z - lo.z))
            root.rotation_euler = [math.radians(a) for a in vec3(rotation_deg, "rotation_deg")]
            box = world_bbox(new)
        summary = object_summary(root)
        summary["imported_objects"] = [o.name for o in new][:50]
        if box:
            summary["world_bounding_box"] = {"min": rounded(box[0]), "max": rounded(box[1]),
                                             "size": rounded(box[1] - box[0])}
        return summary

    def op_exec(self, code, timeout_s=120):
        if not isinstance(code, str) or not code.strip():
            raise OpError("code must be a non-empty string")
        timeout_s = max(1, min(600, int(timeout_s)))
        ns = {"__name__": "__mcp__", "bpy": bpy, "mathutils": mathutils, "Vector": Vector, "math": math,
              "PROJECT": self.current, "ASSETS_DIR": self.assets_dir}
        buf = io.StringIO()
        error = None

        def on_alarm(signum, frame):
            raise TimeoutError(f"code ran longer than {timeout_s}s")

        old_handler = signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(timeout_s)
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                exec(compile(code, "<mcp-code>", "exec"), ns)
        except BaseException as e:  # keep the worker alive whatever the code raises
            tb = traceback.extract_tb(e.__traceback__)
            lines = [f"line {fr.lineno}" for fr in tb if fr.filename == "<mcp-code>"]
            where = f" (at {lines[-1]})" if lines else ""
            error = f"{type(e).__name__}: {e}{where}"
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)
        return {"ok": error is None, "error": error, "output": truncate(buf.getvalue()),
                "result": jsonable(ns.get("result"))}

    def op_preview(self, frame=None, max_size=768, samples=None, engine=None):
        scene = bpy.context.scene
        r = scene.render
        max_size = max(64, min(2048, int(max_size)))
        r.resolution_percentage = max(1, min(100, int(100 * max_size / max(r.resolution_x, r.resolution_y))))
        if engine:
            set_engine(scene, engine)
        if r.engine == "CYCLES":
            scene.cycles.samples = int(samples or 16)
        elif r.engine == "BLENDER_EEVEE":
            scene.eevee.taa_render_samples = int(samples or 16)
        if frame is not None:
            scene.frame_set(int(frame))
        im = r.image_settings
        if hasattr(im, "media_type"):
            im.media_type = "IMAGE"
        im.file_format = "JPEG"
        im.color_mode = "RGB"
        im.quality = 85
        out = os.path.join(self.tmp_dir, f"preview-{uuid.uuid4().hex}.jpg")
        r.filepath = out
        started = time.monotonic()
        try:
            bpy.ops.render.render(write_still=True)
        finally:
            # Preview settings must never reach the saved project: reload it next time.
            self.current = None
        return {"path": out, "frame": scene.frame_current, "engine": ENGINE_NAMES.get(r.engine, r.engine),
                "size": [r.resolution_x * r.resolution_percentage // 100,
                         r.resolution_y * r.resolution_percentage // 100],
                "seconds": round(time.monotonic() - started, 2)}

    def op_snapshot(self):
        self.save()
        scene = bpy.context.scene
        return {"path": self.project_path(self.current), "render": render_summary(scene),
                "samples_by_engine": {"cycles": scene.cycles.samples, "eevee": scene.eevee.taa_render_samples}}


# --------------------------------------------------------------------------- socket server


def recv_line(conn):
    chunks, total = [], 0
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl >= 0:
            chunks.append(chunk[:nl])
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise OpError("request too large")
    return b"".join(chunks)


def serve(worker, sock_path):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o117)  # socket file 0660: owner + blender-mcp group
    try:
        srv.bind(sock_path)
    finally:
        os.umask(old_umask)
    srv.listen(16)
    log(f"ready on {sock_path} (blender {bpy.app.version_string}, default engine {worker.default_engine})")
    while True:
        conn, _ = srv.accept()
        with conn:
            op = "?"
            started = time.monotonic()
            try:
                conn.settimeout(30)
                req = json.loads(recv_line(conn))
                conn.settimeout(None)
                op = req.get("op", "?")
                resp = {"ok": True, "result": worker.handle(req)}
            except OpError as e:
                resp = {"ok": False, "error": str(e)}
            except TypeError as e:
                resp = {"ok": False, "error": f"invalid arguments: {e}"}
            except Exception as e:
                log(traceback.format_exc())
                resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            log(f"op={op} ok={resp['ok']} {time.monotonic() - started:.2f}s")
            try:
                conn.sendall((json.dumps(resp, default=str) + "\n").encode())
            except OSError:
                log(f"op={op}: client went away before the answer")


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser(prog="worker.py")
    p.add_argument("--socket", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--default-engine", default="cycles", choices=sorted(ENGINES))
    p.add_argument("--cycles-device", default="CPU", type=str.upper,
                   choices=["CPU", "METAL", "CUDA", "OPTIX", "HIP", "ONEAPI"])
    args = p.parse_args(argv)
    global CYCLES_DEVICE
    CYCLES_DEVICE = args.cycles_device
    apply_prefs()
    log(f"Cycles device: {CYCLES_DEVICE if CYCLES_GPU_OK else 'CPU'} (requested {CYCLES_DEVICE})")
    serve(Worker(args.root, args.default_engine), args.socket)


main()
