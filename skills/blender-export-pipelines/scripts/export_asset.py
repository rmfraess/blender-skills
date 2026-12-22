"""Export objects/collections with engine presets, then verify the file.

Presets: roblox (FBX), roblox_gltf, unity (FBX), unity_skeletal, unreal (FBX), unreal_skeletal,
godot (GLB), web (GLB + meshopt + WebP), gltf (plain GLB), usd (USDZ/USD).
Selection: --objects (children included) or --collection; default = selected/visible meshes+armatures.
Hidden / viewport-disabled / unselectable members (e.g. LODs from make_lods) are shown for the export and
restored after; `objects` in the report lists what was really written.
--batch exports each top-level object to its own file at the world origin.
Usage:
  blender -b f.blend -P export_asset.py -- --preset unreal --objects SM_Crate --out //export/SM_Crate.fbx
      [--collection Export] [--batch] [--no-anim] [--draco] [--set key=value ...]
  MCP: import export_asset; print(export_asset.run(preset="godot", objects=["Hero"], out="//export/Hero.glb"))
       print(export_asset.verify_fbx_anim("//export/SK_Hero.fbx", expected_range=(0, 30), bones=["pelvis"]))
GLB results include a parsed summary (meshes, materials, images, animations, skins, extensions).
FBX/glTF exports that carry animation (actions, NLA strips, drivers, constraints, unassigned clips the
exporter adds; not a bare static armature) warn when scene.render.fps_base != 1 (Blender 5.3 fractional-FPS timing bugs).
verify_fbx_anim re-imports an FBX with anim_offset=0.0 and checks each action's frame range and the
requested bones.
"""
import json
import os
import struct
import sys

import bpy
from mathutils import Vector

sys.path.insert(0, os.path.dirname(__file__))
import _bpyx as bx  # noqa: E402

FBX_BASE = dict(use_selection=True, object_types={"MESH", "ARMATURE", "EMPTY"}, use_mesh_modifiers=True,
                mesh_smooth_type="FACE", add_leaf_bones=False, use_armature_deform_only=True,
                armature_nodetype="NULL", use_triangles=True, use_tspace=True, use_custom_props=False,
                bake_anim=True, bake_anim_use_all_actions=False, bake_anim_use_nla_strips=False,
                bake_anim_force_startend_keying=True, bake_anim_simplify_factor=0.0, path_mode="AUTO")
GLTF_BASE = dict(use_selection=True, export_format="GLB", export_yup=True, export_apply=True,
                 export_texcoords=True, export_normals=True, export_tangents=False,
                 export_materials="EXPORT", export_image_format="AUTO", export_animations=True,
                 export_animation_mode="ACTIONS", export_skins=True, export_morph=True,
                 export_influence_nb=4, export_def_bones=True, export_leaf_bone=False,
                 export_extras=False, export_cameras=False, export_lights=False)

PRESETS = {
    # Roblox: FBX Unit Scale imports at the same scale (Creator Hub); embed textures; no leaf bones
    "roblox": ("fbx", dict(apply_scale_options="FBX_SCALE_UNITS", path_mode="COPY", embed_textures=True,
                           use_tspace=False)),
    "roblox_gltf": ("gltf", dict(export_influence_nb=4)),
    # Unity: FBX All + Apply Transform -> scale 1, no -90 X rotation on import
    "unity": ("fbx", dict(apply_scale_options="FBX_SCALE_ALL", bake_space_transform=True,
                          axis_forward="-Z", axis_up="Y")),
    "unity_skeletal": ("fbx", dict(apply_scale_options="FBX_SCALE_ALL", bake_space_transform=False,
                                   axis_forward="-Z", axis_up="Y")),
    # Unreal: unit scale in the FBX header (no 100x root scale); smoothing groups; deform bones only
    "unreal": ("fbx", dict(apply_scale_options="FBX_SCALE_UNITS", axis_forward="-Z", axis_up="Y")),
    "unreal_skeletal": ("fbx", dict(apply_scale_options="FBX_SCALE_UNITS", axis_forward="-Z", axis_up="Y",
                                    primary_bone_axis="Y", secondary_bone_axis="X")),
    "godot": ("gltf", dict(export_extras=True)),
    "web": ("gltf", dict(export_image_format="WEBP", export_image_quality=85,
                         export_meshopt_compression_enable=True)),
    "gltf": ("gltf", {}),
    "usd": ("usd", dict(selected_objects_only=True, export_materials=True, generate_preview_surface=True,
                        export_armatures=True, only_deform_bones=True, export_shapekeys=True,
                        export_textures_mode="NEW", relative_paths=True, convert_orientation=False)),
}
EXT = {"fbx": ".fbx", "gltf": ".glb", "usd": ".usdz"}


def glb_summary(path):
    """Parse the JSON chunk of a .glb (no import needed)."""
    with open(path, "rb") as f:
        magic, version, length = struct.unpack("<4sII", f.read(12))
        if magic != b"glTF" or version != 2 or length != os.path.getsize(path):
            raise ValueError(f"{path}: invalid or truncated GLB 2.0 header")
        clen, ctype = struct.unpack("<II", f.read(8))
        if ctype != 0x4E4F534A or clen > length - 20:
            raise ValueError(f"{path}: invalid GLB JSON chunk")
        doc = json.loads(f.read(clen))
    tris = 0
    for m in doc.get("meshes", []):
        for p in m.get("primitives", []):
            mode = p.get("mode", 4)
            index = p.get("indices", p.get("attributes", {}).get("POSITION"))
            if index is None:
                continue
            count = doc["accessors"][index]["count"]
            if mode == 4:
                tris += count // 3
            elif mode in (5, 6):
                tris += max(count - 2, 0)
    return {k: len(doc.get(k, [])) for k in ("nodes", "meshes", "materials", "images", "animations", "skins")} | {
        "tris": tris, "extensions": doc.get("extensionsUsed", []),
        "animation_names": [a.get("name") for a in doc.get("animations", [])][:20]}


def _gather(objects, collection):
    if collection:
        col = bpy.data.collections[collection]
        return [o for o in col.all_objects if o.type in {"MESH", "ARMATURE", "EMPTY", "CURVE"}]
    obs = bx.objects(objects, types=("MESH", "ARMATURE", "EMPTY"))
    out = []
    for o in obs:
        out.append(o)
        out += [c for c in o.children_recursive if c.type in {"MESH", "ARMATURE", "EMPTY"}]
        if o.parent and o.parent.type == "ARMATURE":
            out.append(o.parent)
    return list(dict.fromkeys(out))


def _export(fmt, path, kw):
    if fmt == "fbx":
        return bpy.ops.export_scene.fbx(filepath=path, **kw)
    if fmt == "gltf":
        return bpy.ops.export_scene.gltf(filepath=path, **kw)
    return bpy.ops.wm.usd_export(filepath=path, **kw)


def _coerce(v):
    for t in (int, float):
        try:
            return t(v)
        except ValueError:
            pass
    return {"true": True, "false": False}.get(v.lower(), v)


def _has_anim(ad):
    """True if an AnimData block drives anything: an active action, an unmuted NLA strip, or a driver."""
    return bool(ad and (ad.action or ad.drivers or any(t.strips and not t.mute for t in ad.nla_tracks)))


def _live_constraints(constraints):
    return any(not c.mute and c.influence > 0 for c in constraints)


def _channelbags(act):
    """Per-slot F-Curve groups of a layered (Blender 4.4+) action."""
    return [bag for layer in getattr(act, "layers", ()) for strip in layer.strips for bag in strip.channelbags]


def _resolves(o, fc):
    try:
        value = o.path_resolve(fc.data_path)
    except ValueError:
        return False
    return not fc.array_index or (hasattr(value, "__len__") and fc.array_index < len(value))


def _fits(o, act):
    """True if one non-empty channelbag of act only animates paths that exist on o (FBX all-actions test)."""
    return any(bag.fcurves and all(_resolves(o, fc) for fc in bag.fcurves) for bag in _channelbags(act))


def _bone_action(act):
    """True if act has an object slot that keys at least one pose bone (glTF single-armature test)."""
    return any(bag.slot.target_id_type == "OBJECT" and any(fc.data_path.startswith("pose.bones[")
                                                           for fc in bag.fcurves) for bag in _channelbags(act))


def _animated(o, fmt=None, kw=None, obs=()):
    """True if exporting o (one of obs) carries animation: an active action, NLA strips or drivers on the
    object, its data or its shape keys, or enabled object/pose-bone constraints (their result is baked).
    A bare armature with none of these is static. Unassigned actions count only where the exporter picks
    them up for an object with an (even empty) animation_data block:
    - FBX with bake_anim_use_all_actions: every action whose F-Curves all resolve on the object.
    - glTF in ACTIONS mode with export_anim_single_armature (both defaults) and exactly one exported
      armature: every object action that keys a pose bone."""
    kw = kw or {}
    sk = getattr(o.data, "shape_keys", None)
    if _has_anim(o.animation_data) or _has_anim(getattr(o.data, "animation_data", None)) or \
            (sk and _has_anim(sk.animation_data)) or _live_constraints(o.constraints):
        return True
    if o.type == "ARMATURE" and any(_live_constraints(pb.constraints) for pb in o.pose.bones):
        return True
    if o.animation_data is None:
        return False
    if fmt == "fbx" and kw.get("bake_anim_use_all_actions"):
        return any(_fits(o, a) for a in bpy.data.actions)
    if fmt == "gltf" and o.type == "ARMATURE" and kw.get("export_animation_mode", "ACTIONS") == "ACTIONS" \
            and kw.get("export_anim_single_armature", True) \
            and sum(1 for x in obs if x.type == "ARMATURE") == 1:
        return any(_bone_action(a) for a in bpy.data.actions)
    return False


FRACTIONAL_FPS_WARNING = (
    "scene.render.fps_base={base:g} (fps={fps}, {rate:.4f} fps) is fractional: Blender 5.3 mistimes "
    "fractional-FPS animation. export_scene.gltf writes key times with fps * fps_base instead of "
    "fps / fps_base, and import_scene.fbx scales key times by the integer fps (a 0..2 clip re-imports as "
    "0..2.002). Use integer FPS (fps_base=1) for interchange, or verify timing after re-import "
    "(verify_fbx_anim / GLB sampler max time).")


def _fractional_fps_warning(scene=None):
    """Warning text when the scene clock is fractional (fps_base != 1), else None."""
    r = (scene or bpy.context.scene).render
    if abs(r.fps_base - 1.0) <= 1e-6:
        return None
    return FRACTIONAL_FPS_WARNING.format(base=r.fps_base, fps=r.fps, rate=r.fps / r.fps_base)


def _anim_enabled(fmt, kw):
    return (fmt == "fbx" and bool(kw.get("bake_anim"))) or (fmt == "gltf" and bool(kw.get("export_animations")))


def verify_fbx_anim(path, expected_range=None, fps=None, fps_base=1.0, *, clear=False, bones=None,
                    action_name=None):
    """Re-import an animated FBX with a zero frame offset and report the timing it lands at.

    Calls bpy.ops.import_scene.fbx(filepath=path, use_anim=True, anim_offset=0.0). Blender 5.3 still
    defaults anim_offset=1.0, which shifts every imported key by +1 frame (frames 0..2 come back as 1..3).
    The import goes into the CURRENT scene: call it on an empty scene, or pass clear=True to reset to
    empty factory settings first (this discards unsaved work in a live session).
    The importer resets scene.render.fps/fps_base to the frame rate stored in the file, so the returned
    fps/fps_base are the file's clock. `fps` (None keeps the current fps) and `fps_base` set the scene
    clock before importing; if the file's rate differs from that requested rate, a warning says so.
    Every imported action is reported with its own range (action_ranges {name: (start, end)});
    frame_range is only their union. expected_range: (start, end) frames the exported clip should cover.
    Each action is checked on its own (tolerance 1e-3 frames): ok needs at least one action that
    matches, so clips at 0..1 and 1..2 never pass as 0..2; every off-range action is a warning.
    action_name: check only the actions named action_name (or "<object>|action_name" from the FBX
    importer), and every one of them must match. bones: pose-bone names that must exist on an imported
    armature (a missing one makes ok False); their world head positions are sampled at every whole frame
    of expected_range (or of frame_range without it) from the rig's active action, returned as
    "heads": {bone: [(x, y, z), ...]}.
    Returns {ok, file, actions, action_ranges, frame_range, fps, fps_base, anim_offset, objects,
    warnings[, heads]}.
    """
    path = bpy.path.abspath(path)
    if clear:
        bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    if fps is not None:
        scene.render.fps = int(fps)
    scene.render.fps_base = float(fps_base)
    wanted = scene.render.fps / scene.render.fps_base
    before_actions, before_objects = set(bpy.data.actions), set(bpy.data.objects)
    res = bpy.ops.import_scene.fbx(filepath=path, use_anim=True, anim_offset=0.0)
    actions = [a for a in bpy.data.actions if a not in before_actions]
    new_objects = [o for o in bpy.data.objects if o not in before_objects]
    warns = []
    got = scene.render.fps / scene.render.fps_base
    if fps is not None and abs(got - wanted) > 1e-3:
        warns.append(f"file frame rate {got:.4f} fps differs from the requested {wanted:.4f} fps")
    ok = res == {"FINISHED"}
    ranges = {a.name: (float(a.frame_range[0]), float(a.frame_range[1])) for a in actions}
    frame_range = None
    if ranges:
        frame_range = (min(r[0] for r in ranges.values()), max(r[1] for r in ranges.values()))
    else:
        ok = False
        warns.append("no actions imported (exported without bake_anim, or nothing was animated)")
    skew = _fractional_fps_warning(scene)
    if skew:
        warns.append("import clock skew: " + skew)
    checked = ranges
    if action_name is not None and ranges:
        checked = {n: r for n, r in ranges.items() if action_name == n or action_name in n.split("|")}
        if not checked:
            ok = False
            warns.append(f"no imported action matches action_name {action_name!r}: {sorted(ranges)}")
    sample_range = frame_range
    if expected_range is not None and checked:
        exp = (float(expected_range[0]), float(expected_range[1]))

        def err(r):
            return max(abs(r[0] - exp[0]), abs(r[1] - exp[1]))

        good = sorted(n for n, r in checked.items() if err(r) <= 1e-3)
        bad = {n: r for n, r in checked.items() if err(r) > 1e-3}
        # Judge each clip on its own: clips at 0..1 and 1..2 must not pass as one 0..2 clip.
        for n, r in bad.items():
            warns.append(f"action {n!r} frame range {tuple(round(f, 4) for f in r)} != expected "
                         f"{exp} (off by {err(r):.4f} frames)")
        if not good or (action_name is not None and bad):
            ok = False
        if not good:
            warns.append(f"no single imported action covers the expected range {exp}")
        else:
            sample_range = exp
    # Requested bones must exist before ok is final: verification without them proves nothing.
    rigs = {}
    for name in bones or []:
        rig = next((o for o in new_objects if o.type == "ARMATURE" and name in o.pose.bones), None)
        if rig is None:
            ok = False
            warns.append(f"bone {name!r} not found on an imported armature")
        else:
            rigs[name] = rig
    out = {"ok": ok, "file": path, "actions": list(ranges), "action_ranges": ranges,
           "frame_range": frame_range, "fps": scene.render.fps, "fps_base": scene.render.fps_base,
           "anim_offset": 0.0, "objects": [o.name for o in new_objects], "warnings": warns}
    if bones:
        heads = {}
        if sample_range is not None:
            frames = range(int(round(sample_range[0])), int(round(sample_range[1])) + 1)
            for name, rig in rigs.items():
                heads[name] = []
                for f in frames:
                    scene.frame_set(f)
                    heads[name].append(tuple(rig.matrix_world @ rig.pose.bones[name].head))
        out["heads"] = heads
    return out


def run(preset="gltf", objects=None, collection=None, out="", batch=False, no_anim=False,
        draco=False, set=None, **_):  # noqa: A002
    if objects and collection:
        raise ValueError("use one export scope: --objects or --collection")
    bx.object_mode()
    fmt, extra = PRESETS[preset]
    kw = dict(FBX_BASE if fmt == "fbx" else GLTF_BASE if fmt == "gltf" else {})
    kw.update(extra)
    if no_anim:
        kw.update({"bake_anim": False} if fmt == "fbx" else {"export_animations": False} if fmt == "gltf"
                  else {"export_animation": False})
    if draco and fmt == "gltf":
        kw.update(export_draco_mesh_compression_enable=True, export_meshopt_compression_enable=False)
    for item in set or []:
        k, v = item.split("=", 1)
        kw[k] = _coerce(v)
    for key in ("use_selection", "selected_objects_only"):  # FBX/glTF and USD names
        if key in kw and not kw[key]:  # also catches 0, which the exporters accept as false
            raise ValueError(f"--set {key}={kw[key]} would export the whole scene and misreport the "
                             "objects list; narrow the export with --objects/--collection instead")
    obs = _gather(objects, collection)
    if not obs:
        raise ValueError("nothing to export")
    warn = [f"{o.name}: unapplied scale {tuple(round(s, 3) for s in o.scale)}" for o in obs
            if o.type == "MESH" and any(abs(s - 1) > 1e-4 for s in o.scale)]
    warn += [f"{o.name}: n-gons present; tangents need tris/quads" for o in obs
             if o.type == "MESH" and fmt == "fbx" and kw.get("use_tspace") and not kw.get("use_triangles")
             and any(len(p.vertices) > 4 for p in o.data.polygons)]
    # glTF single-armature mode adds EVERY armature action in the file, even ones driving other rigs
    # (e.g. the Rigify control rig's clip baked onto GAME_*): it lands as a bogus extra clip.
    if fmt == "gltf" and kw.get("export_animations") and "export_anim_single_armature" not in kw:
        names = {o.name for o in obs}
        foreign = []
        for a in bpy.data.actions:
            users = [u.name for s in a.slots if s.target_id_type == "OBJECT" for u in s.users()]
            if users and not names.intersection(users):
                foreign.append(a.name)
        if foreign:
            kw["export_anim_single_armature"] = False
            warn.append(f"skipped actions that animate non-exported objects: {foreign[:10]}; only the "
                        "exported objects' active action + NLA strips are exported (bake_action adds strips)")
    default_name = bpy.path.clean_name(obs[0].name) + EXT[fmt]
    out = bpy.path.abspath(out) if out else os.path.join(
        os.path.dirname(bpy.data.filepath) or os.getcwd(), "export", default_name)
    if out.endswith(("/", os.sep)) or os.path.isdir(out):
        out = os.path.join(out, default_name)
    out = os.path.abspath(out)
    if fmt == "usd" and not out.endswith((".usd", ".usda", ".usdc", ".usdz")):
        out += ".usdz"
    jobs = []
    if batch:
        roots = [o for o in obs if o.parent is None or o.parent not in obs]
        for r in roots:
            members = [r] + [c for c in r.children_recursive if c in obs]
            filename = bpy.path.clean_name(r.name) + EXT[fmt]
            jobs.append((os.path.join(os.path.dirname(out), filename), members, r))
    else:
        jobs.append((out, obs, None))
    if len({os.path.normcase(path) for path, _, _ in jobs}) != len(jobs):
        raise ValueError("batch names resolve to the same output file. Rename the conflicting roots")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    # Per file: exporters decide what animation to write from that file's objects (e.g. armature count).
    animated = [any(_animated(m, fmt, kw, members) for m in members) for _, members, _ in jobs]
    if _anim_enabled(fmt, kw) and any(animated):
        skew = _fractional_fps_warning()
        if skew:
            warn.append(skew)
    files = []
    for path, members, root in jobs:
        loc = None
        with bx.keep_selection(), bx.revealed(members):
            vl = bpy.context.view_layer  # objects of other scenes / excluded collections are not in it
            present = [m for m in members if vl.objects.get(m.name) == m]
            bx.select_only(present)
            exported = [m for m in present if m.select_get()]
            if not exported:
                raise ValueError(f"none of {[m.name for m in members]} can be selected for export "
                                 "(excluded collection or not in the active scene?)")
            vl.objects.active = exported[0]
            lost = [m.name for m in members if m not in exported]
            if lost:
                warn.append(f"not exported (cannot be selected: excluded collection or other scene): {lost}")
            if root is not None:
                loc = root.location.copy()
                root.location = Vector()
            jkw = kw
            if fmt == "fbx" and kw.get("bake_anim") and not any(_animated(m, fmt, kw, exported) for m in exported):
                jkw = dict(kw, bake_anim=False)  # static props: no baked transform "take" in the FBX
            try:
                res = _export(fmt, path, jkw)
            finally:
                if loc is not None:
                    root.location = loc
        rec = {"file": path, "ok": res == {"FINISHED"} and os.path.isfile(path) and os.path.getsize(path) > 0,
               "kb": round(os.path.getsize(path) / 1024, 1) if os.path.exists(path) else 0,
               "objects": [m.name for m in exported]}
        if path.lower().endswith(".glb") and rec["ok"]:
            rec["summary"] = glb_summary(path)
        files.append(rec)
    return {"ok": all(f["ok"] for f in files), "preset": preset, "format": fmt, "files": files,
            "warnings": warn}


if __name__ == "__main__":
    p = bx.add_common(bx.parser(__doc__), save=False)
    p.add_argument("--preset", default="gltf", choices=list(PRESETS))
    p.add_argument("--collection", default=None)
    p.add_argument("--out", default="")
    p.add_argument("--batch", action="store_true")
    p.add_argument("--no-anim", action="store_true")
    p.add_argument("--draco", action="store_true")
    p.add_argument("--set", nargs="*", default=None, help="extra exporter kwargs key=value")
    bx.cli(run, p)
