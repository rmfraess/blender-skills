import json
import os
import struct

import bpy
import fixtures as fx
from run_all import TMP, fresh, skill_module


def _reimport_dims(path):
    fresh()
    if path.endswith(".fbx"):
        bpy.ops.import_scene.fbx(filepath=path)
    elif path.endswith(".glb"):
        bpy.ops.import_scene.gltf(filepath=path)
    else:
        bpy.ops.wm.usd_import(filepath=path)
    bpy.context.view_layer.update()
    meshes = [o for o in bpy.data.objects if o.type == "MESH"]
    return {o.name: tuple(round(d, 3) for d in o.dimensions) for o in meshes}, \
        {o.name: tuple(round(s, 3) for s in o.scale) for o in bpy.data.objects if o.type == "ARMATURE"}


def test_all_presets_roundtrip_scale():
    ex = skill_module("blender-export-pipelines", "export_asset")
    for preset in ex.PRESETS:
        fresh()
        fx.cube("SM_Box", size=2, location=(0, 0, 1))
        body, arm = fx.simple_character()
        r = ex.run(preset=preset, objects=["SM_Box", "Char"], out=str(TMP / "exp" / f"{preset}{ex.EXT[ex.PRESETS[preset][0]]}"))
        assert r["ok"], (preset, r)
        f = r["files"][0]
        assert f["kb"] > 0
        if "summary" in f:
            assert f["summary"]["meshes"] == 2 and f["summary"]["skins"] == 1, (preset, f["summary"])
        dims, arm_scales = _reimport_dims(f["file"])
        box = next(v for k, v in dims.items() if k.startswith("SM_Box"))
        assert all(abs(d - 2) < 0.01 for d in box), (preset, dims)
        for s in arm_scales.values():  # no 100x armature scale (Unreal/Roblox symptom)
            assert all(abs(x - 1) < 0.01 or abs(x - 0.01) < 1e-4 for x in s), (preset, s)


def test_batch_export_at_origin():
    ex = skill_module("blender-export-pipelines", "export_asset")
    fx.cube("SM_A", location=(5, 0, 0))
    fx.cube("SM_B", location=(-5, 0, 0))
    r = ex.run(preset="gltf", objects=["SM_A", "SM_B"], out=str(TMP / "batch" / "x.glb"), batch=True)
    names = sorted(os.path.basename(f["file"]) for f in r["files"])
    assert names == ["SM_A.glb", "SM_B.glb"]
    assert tuple(bpy.data.objects["SM_A"].location) == (5, 0, 0)  # restored


def test_static_fbx_has_no_animation_take():
    c = fx.unwrap(fx.cube("SM_Static"))
    path = str(TMP / "SM_Static.fbx")
    assert skill_module("blender-export-pipelines", "export_asset").run(
        preset="unreal", objects=[c.name], out=path)["files"][0]["ok"]
    fresh()
    bpy.ops.import_scene.fbx(filepath=path)
    assert not bpy.data.actions, [a.name for a in bpy.data.actions]


def test_hidden_lods_are_exported_and_flags_restored():
    ex = skill_module("blender-export-pipelines", "export_asset")
    for preset in ("unity", "gltf", "usd"):
        fresh()
        fx.uv_sphere("SM_Rock_LOD0", segs=16, rings=8)
        skill_module("blender-game-optimization", "make_lods").run(objects=["SM_Rock_LOD0"], ratios=[0.5])
        lod1 = bpy.data.objects["SM_Rock_LOD1"]
        assert lod1.hide_get() and lod1.hide_render
        lod1.hide_select = True   # also unselectable and disabled in viewports
        lod1.hide_viewport = True
        r = ex.run(preset=preset, objects=["SM_Rock_LOD0", "SM_Rock_LOD1"],
                   out=str(TMP / "exp_lod" / f"{preset}{ex.EXT[ex.PRESETS[preset][0]]}"))
        assert r["ok"] and r["files"][0]["objects"] == ["SM_Rock_LOD0", "SM_Rock_LOD1"], (preset, r)
        assert lod1.hide_get() and lod1.hide_select and lod1.hide_viewport and lod1.hide_render
        dims, _ = _reimport_dims(r["files"][0]["file"])
        assert len(dims) == 2, (preset, dims)  # LOD1 really is in the file


def test_objects_outside_the_view_layer_are_reported_not_listed_as_exported():
    ex = skill_module("blender-export-pipelines", "export_asset")
    fresh()
    fx.cube("SM_Keep", size=1)
    gone = fx.cube("SM_Gone", size=1, location=(3, 0, 0))
    col = bpy.data.collections.new("Excluded")
    bpy.context.scene.collection.children.link(col)
    for c in list(gone.users_collection):
        c.objects.unlink(gone)
    col.objects.link(gone)
    bpy.context.view_layer.layer_collection.children["Excluded"].exclude = True
    r = ex.run(preset="unity", objects=["SM_Keep", "SM_Gone"], out=str(TMP / "exp_excl" / "keep.fbx"))
    assert r["ok"] and r["files"][0]["objects"] == ["SM_Keep"], r
    assert any("SM_Gone" in w for w in r["warnings"]), r["warnings"]


def test_set_selection_off_fails_instead_of_exporting_everything():
    ex = skill_module("blender-export-pipelines", "export_asset")
    fresh()
    fx.cube("SM_Keep", size=1)
    fx.cube("SM_Other", size=1, location=(3, 0, 0))
    for preset, name, flag in (("unity", "sel.fbx", "use_selection=false"),
                               ("gltf", "sel.glb", "use_selection=0"),
                               ("usd", "sel.usda", "selected_objects_only=false")):
        out = str(TMP / "exp_sel" / name)
        try:
            ex.run(preset=preset, objects=["SM_Keep"], out=out, set=[flag])
        except ValueError as e:
            assert flag.split("=")[0] in str(e), e
        else:
            raise AssertionError(f"{flag} unexpectedly exported")
        assert not os.path.exists(out), out


def _pelvis_rig(frames=3, step=0.05, fps=30, fps_base=1.0, animate=True, name="Rig", bone="pelvis"):
    """Armature 'Rig' with one vertical bone 'pelvis' whose head moves +X by `step` per frame from 0.
    animate=False leaves it a bare static rig (no action, NLA, drivers or constraints)."""
    sc = bpy.context.scene
    sc.render.fps, sc.render.fps_base = fps, fps_base
    sc.frame_start, sc.frame_end = 0, max(frames - 1, 0)
    arm = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    sc.collection.objects.link(arm)
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    b = arm.data.edit_bones.new(bone)
    b.head, b.tail = (0, 0, 1), (0, 0, 1.2)
    bpy.ops.object.mode_set(mode="POSE")
    pb = arm.pose.bones[bone]
    for f in range(frames if animate else 0):
        pb.location = (f * step, 0, 0)  # bone X == world X for a vertical, zero-roll bone
        pb.keyframe_insert("location", frame=f)
    bpy.ops.object.mode_set(mode="OBJECT")
    return arm


def _head_x(rig, frames):
    xs = []
    for f in frames:
        bpy.context.scene.frame_set(f)
        xs.append((rig.matrix_world @ rig.pose.bones["pelvis"].head).x)
    return xs


def _glb_max_time(path):
    with open(path, "rb") as fh:
        fh.read(12)
        clen, _ = struct.unpack("<II", fh.read(8))
        doc = json.loads(fh.read(clen))
    return max(doc["accessors"][s["input"]]["max"][0] for a in doc["animations"] for s in a["samplers"])


def _has_fps_warning(r):
    return any("fractional" in w and "fps_base" in w for w in r["warnings"])


def test_fbx_anim_roundtrip_anim_offset():
    ex = skill_module("blender-export-pipelines", "export_asset")
    expected = [0.0, 0.05, 0.1]
    assert all(abs(a - b) < 1e-6 for a, b in zip(_head_x(_pelvis_rig(), range(3)), expected))
    path = str(TMP / "anim" / "pelvis_0_2.fbx")
    r = ex.run(preset="unreal_skeletal", objects=["Rig"], out=path)
    assert r["ok"] and not _has_fps_warning(r), r
    # Blender 5.3 default anim_offset=1.0: the clip lands one frame late (0..2 -> 1..3)
    fresh()
    bpy.context.scene.render.fps = 30
    bpy.ops.import_scene.fbx(filepath=path)
    assert tuple(round(f, 4) for f in bpy.data.actions[0].frame_range) == (1.0, 3.0)
    rig = next(o for o in bpy.data.objects if o.type == "ARMATURE")
    err = [abs(a - b) for a, b in zip(_head_x(rig, range(3)), expected)]
    assert abs(err[1] - 0.05) < 1e-4 and abs(err[2] - 0.05) < 1e-4, err  # 50 mm off at frames 1-2
    # verify_fbx_anim re-imports with anim_offset=0.0: exact range and joint positions
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(0, 2), fps=30, bones=["pelvis"])
    assert v["ok"] and v["anim_offset"] == 0.0 and not v["warnings"], v
    assert v["frame_range"] == (0.0, 2.0) and v["fps"] == 30 and v["fps_base"] == 1.0, v
    xs = [h[0] for h in v["heads"]["pelvis"]]
    assert len(xs) == 3 and all(abs(a - b) < 1e-4 for a, b in zip(xs, expected)), xs
    assert set(v["action_ranges"].values()) == {(0.0, 2.0)}, v


def test_verify_fbx_anim_missing_bone_fails():
    ex = skill_module("blender-export-pipelines", "export_asset")
    _pelvis_rig()
    path = str(TMP / "anim" / "pelvis_missing_bone.fbx")
    assert ex.run(preset="unreal_skeletal", objects=["Rig"], out=path)["ok"]
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(0, 2), fps=30, bones=["nonexistent_bone"])
    assert v["ok"] is False, v
    assert v["frame_range"] == (0.0, 2.0), v  # timing alone would have passed
    assert any("nonexistent_bone" in w and "not found" in w for w in v["warnings"]), v
    assert "nonexistent_bone" not in v["heads"], v


def test_verify_fbx_anim_checks_each_action():
    """Two broken clips at 0..1 and 1..2 must not pass as one 0..2 clip."""
    ex = skill_module("blender-export-pipelines", "export_asset")
    sc = bpy.context.scene
    sc.render.fps, sc.frame_start, sc.frame_end = 30, 0, 2
    # Blender's FBX exporter zero-bases per-action takes, so build the case from the scene take: two
    # objects keyed over 0..1 and 1..2; simplification drops their constant tails, giving one imported
    # action per object with its own range.
    for name, frames in (("Clip_A", (0, 1)), ("Clip_B", (1, 2))):
        e = bpy.data.objects.new(name, None)
        sc.collection.objects.link(e)
        for i, f in enumerate(frames):
            e.location = (i * 0.5, 0, 0)
            e.keyframe_insert("location", frame=f)
    path = str(TMP / "anim" / "two_clips.fbx")
    r = ex.run(preset="unreal", objects=["Clip_A", "Clip_B"], out=path,
               set=["bake_anim_force_startend_keying=false", "bake_anim_simplify_factor=1.0"])
    assert r["ok"], r
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(0, 2), fps=30)
    ranges = {n.split("|")[0]: rng for n, rng in v["action_ranges"].items()}
    assert ranges == {"Clip_A": (0.0, 1.0), "Clip_B": (1.0, 2.0)}, v
    assert v["frame_range"] == (0.0, 2.0), v  # the union alone would mask both clips
    assert v["ok"] is False, v
    assert any("no single imported action" in w for w in v["warnings"]), v
    # One clip matching is enough without action_name; the off-range one is still reported
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(1, 2), fps=30)
    assert v["ok"] and any("Clip_A" in w for w in v["warnings"]), v
    # action_name selects one clip and checks it alone
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(1, 2), fps=30, action_name="Clip_B")
    assert v["ok"] and not v["warnings"], v
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(0, 2), fps=30, action_name="Clip_A")
    assert v["ok"] is False and any("Clip_A" in w for w in v["warnings"]), v
    fresh()
    v = ex.verify_fbx_anim(path, expected_range=(0, 1), fps=30, action_name="Clip_X")
    assert v["ok"] is False and any("Clip_X" in w for w in v["warnings"]), v


def test_fractional_fps_warning_animated_vs_static():
    ex = skill_module("blender-export-pipelines", "export_asset")
    out = TMP / "fracfps"
    _pelvis_rig(frames=3, fps=30, fps_base=1.001)
    fbx = str(out / "rig_frac.fbx")
    r = ex.run(preset="unreal_skeletal", objects=["Rig"], out=fbx)
    assert r["ok"] and _has_fps_warning(r), r
    r = ex.run(preset="gltf", objects=["Rig"], out=str(out / "rig_frac3.glb"))
    assert r["ok"] and _has_fps_warning(r), r
    for preset in ("unreal_skeletal", "gltf"):  # --no-anim: no timing to skew
        r = ex.run(preset=preset, objects=["Rig"], out=str(out / f"rig_noanim_{preset}{ex.EXT[ex.PRESETS[preset][0]]}"),
                   no_anim=True)
        assert r["ok"] and not _has_fps_warning(r), (preset, r)
    fresh()
    bpy.context.scene.render.fps, bpy.context.scene.render.fps_base = 30, 1.001
    fx.cube("SM_Static")
    for preset in ("unreal", "gltf"):
        r = ex.run(preset=preset, objects=["SM_Static"], out=str(out / f"static_{preset}{ex.EXT[ex.PRESETS[preset][0]]}"))
        assert r["ok"] and not _has_fps_warning(r), (preset, r)
    # A bare static armature (no action, NLA, drivers or constraints) has no timing to skew either
    fresh()
    _pelvis_rig(frames=3, fps=30, fps_base=1.001, animate=False)
    assert bpy.data.objects["Rig"].animation_data is None
    for preset in ("unreal_skeletal", "gltf"):
        r = ex.run(preset=preset, objects=["Rig"], out=str(out / f"rig_static_{preset}{ex.EXT[ex.PRESETS[preset][0]]}"))
        assert r["ok"] and not _has_fps_warning(r), (preset, r)
    # Live evidence for the warning. FBX import scales key times by integer fps: 0..2 -> 0..2.002
    fresh()
    v = ex.verify_fbx_anim(fbx, expected_range=(0, 2), fps=30, fps_base=1.001)
    assert not v["ok"] and v["fps_base"] != 1.0, v
    assert abs(v["frame_range"][1] - 2.002) < 1e-4, v
    assert any("clock skew" in w for w in v["warnings"]) and any("expected" in w for w in v["warnings"]), v
    # glTF export uses fps * fps_base: 10 frames at 29.97 fps should end at 0.333667 s, Blender writes 0.333
    fresh()
    _pelvis_rig(frames=11, step=0.01, fps=30, fps_base=1.001)
    glb = str(out / "rig_frac11.glb")
    r = ex.run(preset="gltf", objects=["Rig"], out=glb)
    assert r["ok"] and _has_fps_warning(r), r
    t, right, buggy = _glb_max_time(glb), 10 / (30 / 1.001), 10 / (30 * 1.001)
    assert abs(t - buggy) < 1e-5 and abs(t - right) > 5e-4, (t, right, buggy)


def _park_action(arm):
    """Unassign arm's clip but keep it in the file (fake user) and an empty animation_data block."""
    act = arm.animation_data.action
    act.use_fake_user = True
    arm.animation_data.action = None
    assert arm.animation_data is not None and arm.animation_data.action is None
    return act


def _fbx_action_count(path):
    fresh()
    bpy.ops.import_scene.fbx(filepath=path)
    return len(bpy.data.actions)


def test_fbx_all_actions_exports_unassigned_clip():
    ex = skill_module("blender-export-pipelines", "export_asset")
    out = TMP / "allactions"
    # Empty animation_data + an unassigned clip that fits the rig: bake_anim_use_all_actions exports it
    _park_action(_pelvis_rig(frames=3, fps=30, fps_base=1.001))
    path = str(out / "parked_all.fbx")
    r = ex.run(preset="unreal_skeletal", objects=["Rig"], out=path, set=["bake_anim_use_all_actions=true"])
    assert r["ok"] and _has_fps_warning(r), r
    assert _fbx_action_count(path) >= 1, "unassigned clip was not exported"
    # Without all-actions the exporter ignores the parked clip: static rig, no take, no warning
    fresh()
    _park_action(_pelvis_rig(frames=3, fps=30, fps_base=1.001))
    path = str(out / "parked_default.fbx")
    r = ex.run(preset="unreal_skeletal", objects=["Rig"], out=path)
    assert r["ok"] and not _has_fps_warning(r), r
    assert _fbx_action_count(path) == 0
    # All-actions, but the only clip keys a bone this rig lacks: still static, bake_anim stays off
    fresh()
    _park_action(_pelvis_rig(frames=3, fps=30, fps_base=1.001, name="Other", bone="spine"))
    bpy.data.objects.remove(bpy.data.objects["Other"])
    arm = _pelvis_rig(fps=30, fps_base=1.001, animate=False)
    arm.animation_data_create()
    path = str(out / "static_all.fbx")
    r = ex.run(preset="unreal_skeletal", objects=["Rig"], out=path, set=["bake_anim_use_all_actions=true"])
    assert r["ok"] and not _has_fps_warning(r), r
    assert _fbx_action_count(path) == 0


def test_gltf_unassigned_clip_needs_single_armature_actions_mode():
    ex = skill_module("blender-export-pipelines", "export_asset")
    out = TMP / "gltf_parked"
    _park_action(_pelvis_rig(frames=3, fps=30, fps_base=1.001))

    def export(name, objects, **kw):
        r = ex.run(preset="gltf", objects=objects, out=str(out / name), **kw)
        assert r["ok"], r
        return r, r["files"][0]["summary"]["animations"]

    # Lone armature in ACTIONS mode (default): glTF adds the parked clip, so the warning is real
    r, n = export("one.glb", ["Rig"])
    assert n >= 1 and _has_fps_warning(r), (n, r)
    # ACTIVE_ACTIONS mode exports active actions only: nothing to mistime
    r, n = export("active.glb", ["Rig"], set=["export_animation_mode=ACTIVE_ACTIONS"])
    assert n == 0 and not _has_fps_warning(r), (n, r)
    # Two static armatures: the single-armature branch is off, no clip and no false warning
    _pelvis_rig(fps=30, fps_base=1.001, animate=False, name="Rig2").animation_data_create()
    r, n = export("two.glb", ["Rig", "Rig2"])
    assert n == 0 and not _has_fps_warning(r), (n, r)
