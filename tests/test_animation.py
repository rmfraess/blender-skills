import math

import bpy
import fixtures as fx
from run_all import ROOT, TMP, skill_module


def _walk(rig, name, dist):
    """Keyframe the hips ('spine', child of root) moving dist metres toward -Y over 24 frames."""
    from mathutils import Matrix
    act = bpy.data.actions.new(name)
    act.use_fake_user = True
    rig.animation_data_create()
    rig.animation_data.action = act
    pb = rig.pose.bones["spine"]
    rest = rig.data.bones["spine"].matrix_local.copy()
    for f, d in ((1, 0.0), (24, dist)):
        bpy.context.scene.frame_set(f)
        pb.matrix = Matrix.Translation((0, -d, 0)) @ rest
        bpy.context.view_layer.update()
        pb.keyframe_insert("location", frame=f)
    return act


def test_bake_to_copy_with_root_motion_and_export():
    body, rig = fx.simple_character()  # CharRig: root > spine > chest
    tgt_data = rig.data.copy()
    tgt = bpy.data.objects.new("GAME_CharRig", tgt_data)
    bpy.context.scene.collection.objects.link(tgt)
    bpy.context.view_layer.update()
    for b in tgt.pose.bones:
        c = b.constraints.new("COPY_TRANSFORMS")
        c.target, c.subtarget = rig, b.name
    _walk(rig, "Walk", 1.0)
    _walk(rig, "Run", 2.0)
    ba = skill_module("blender-animation", "bake_action")
    lst = ba.run(list=True)["actions"]
    assert {"Walk", "Run"} <= {a["name"] for a in lst}
    r = ba.run(source="CharRig", target="GAME_CharRig", actions=["Walk", "Run"], root_motion="xy", hips="spine")
    assert [b["action"] for b in r["baked"]] == ["GAME_CharRig|Walk", "GAME_CharRig|Run"], r
    assert all("carries" in b["root_motion"] for b in r["baked"]), r
    tracks = [t.name for t in tgt.animation_data.nla_tracks]
    assert tracks == ["CLIP_Walk", "CLIP_Run"]
    # constraints muted -> target plays its own baked action; root moved, spine world pos preserved
    tgt.animation_data.action = bpy.data.actions["GAME_CharRig|Run"]
    sc = bpy.context.scene
    sc.frame_set(24)
    bpy.context.view_layer.update()
    root_moved = tgt.pose.bones["root"].matrix.translation.length
    rig.animation_data.action = bpy.data.actions["Run"]
    sc.frame_set(24)
    bpy.context.view_layer.update()
    src_spine = rig.pose.bones["spine"].matrix.translation
    assert root_moved > 1.5, root_moved
    assert (tgt.pose.bones["spine"].matrix.translation - src_spine).length < 1e-3
    ex = skill_module("blender-export-pipelines", "export_asset")
    e = ex.run(preset="gltf", objects=["GAME_CharRig"], out=str(TMP / "anim.glb"))
    names = e["files"][0]["summary"]["animation_names"]
    assert len(names) >= 2, e


HUMANOID = {  # canonical -> (head, tail, parent) in world meters, Z-up, facing -Y
    "hips": ((0, 0, 1.0), (0, 0, 1.12), None), "spine": ((0, 0, 1.12), (0, 0, 1.3), "hips"),
    "chest": ((0, 0, 1.3), (0, 0, 1.5), "spine"), "neck": ((0, 0, 1.5), (0, 0, 1.6), "chest"),
    "head": ((0, 0, 1.6), (0, 0, 1.8), "neck"),
    "upperarm.L": ((0.18, 0, 1.45), (0.45, 0, 1.45), "chest"), "forearm.L": ((0.45, 0, 1.45), (0.7, 0, 1.45), "upperarm.L"),
    "hand.L": ((0.7, 0, 1.45), (0.8, 0, 1.45), "forearm.L"),
    "upperarm.R": ((-0.18, 0, 1.45), (-0.45, 0, 1.45), "chest"), "forearm.R": ((-0.45, 0, 1.45), (-0.7, 0, 1.45), "upperarm.R"),
    "hand.R": ((-0.7, 0, 1.45), (-0.8, 0, 1.45), "forearm.R"),
    "thigh.L": ((0.1, 0, 1.0), (0.1, 0, 0.55), "hips"), "shin.L": ((0.1, 0, 0.55), (0.1, 0, 0.1), "thigh.L"),
    "foot.L": ((0.1, 0, 0.1), (0.1, -0.15, 0.0), "shin.L"),
    "thigh.R": ((-0.1, 0, 1.0), (-0.1, 0, 0.55), "hips"), "shin.R": ((-0.1, 0, 0.55), (-0.1, 0, 0.1), "thigh.R"),
    "foot.R": ((-0.1, 0, 0.1), (-0.1, -0.15, 0.0), "shin.R"),
}
MIXAMO = {"hips": "Hips", "spine": "Spine", "chest": "Spine1", "neck": "Neck", "head": "Head",
          "upperarm.L": "LeftArm", "forearm.L": "LeftForeArm", "hand.L": "LeftHand",
          "upperarm.R": "RightArm", "forearm.R": "RightForeArm", "hand.R": "RightHand",
          "thigh.L": "LeftUpLeg", "shin.L": "LeftLeg", "foot.L": "LeftFoot",
          "thigh.R": "RightUpLeg", "shin.R": "RightLeg", "foot.R": "RightFoot"}


def _rig(name, names, obj_matrix, legs=1.0, roll=0.0):
    from mathutils import Vector
    arm = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    bpy.context.scene.collection.objects.link(arm)
    arm.matrix_world = obj_matrix
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    inv = obj_matrix.inverted()

    def w(p):  # stretch legs below the hips to test proportions
        p = Vector(p)
        return Vector((p.x, p.y, p.z * legs if p.z <= 1.0 else p.z - 1.0 + legs))
    for canon, (h, t, par) in HUMANOID.items():
        eb = arm.data.edit_bones.new(names[canon])
        eb.head, eb.tail = inv @ w(h), inv @ w(t)
        eb.roll = roll
        if par:
            eb.parent = arm.data.edit_bones[names[par]]
            eb.use_connect = canon not in ("upperarm.L", "upperarm.R", "thigh.L", "thigh.R")
    bpy.ops.object.mode_set(mode="OBJECT")
    return arm


def test_retarget_mixamo_to_rigify_names():
    import math as m
    from mathutils import Euler, Matrix
    src = _rig("Mocap", {k: "mixamorig:" + v for k, v in MIXAMO.items()},
               Matrix.Rotation(m.pi / 2, 4, "X") @ Matrix.Scale(0.01, 4), roll=0.7)  # Mixamo FBX: Y-up bones, cm
    tgt = _rig("GAME_RIG", {k: ("DEF-" + k.replace("upperarm", "upper_arm")) for k in HUMANOID},
               Matrix.Identity(4), legs=1.15)
    sc = bpy.context.scene
    for f, sp, la, th, hx in ((1, (0, 0, 0), (0, 0, 0), (0, 0, 0), 0.0), (10, (0.4, 0.2, 0), (0, 0.9, 0.5), (-0.8, 0, 0), 5.0),
                              (20, (-0.3, 0, 0.3), (0.6, -0.4, 0), (0.5, 0.1, 0), 12.0)):
        for bn, e in (("mixamorig:Spine", sp), ("mixamorig:LeftArm", la), ("mixamorig:RightUpLeg", th)):
            pb = src.pose.bones[bn]
            pb.rotation_mode, pb.rotation_euler = "XYZ", Euler(e)
            pb.keyframe_insert("rotation_euler", frame=f)
        hp = src.pose.bones["mixamorig:Hips"]
        hp.location = (hx, 0, 0)  # local units are cm-scaled
        hp.keyframe_insert("location", frame=f)
    rt = skill_module("blender-animation", "retarget")
    shown = rt.run(source="Mocap", target="GAME_RIG", show_map=True)
    assert shown["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm" and shown["map"]["DEF-shin.R"] == "mixamorig:RightLeg"
    assert shown["hips"] == "DEF-hips" and not shown["unmapped_key_parts"], shown
    r = rt.run(source="Mocap", target="GAME_RIG", name="Walk")
    assert r["mapped"] == 17 and r["frames"] == [1, 20] and abs(r["hips_scale"] - 1.15) < 1e-3, r
    assert r["max_error_deg"] < 0.1, r
    def delta(ob, pb):  # world rotation change from rest
        q = lambda mt: mt.to_3x3().normalized().to_quaternion()  # noqa: E731
        return q(ob.matrix_world @ pb.matrix) @ q(ob.matrix_world @ pb.bone.matrix_local).inverted()
    moved = 0
    for f in (1, 7, 10, 15, 20):  # every bone turns by the same world rotation as its source
        sc.frame_set(f)
        for canon, mx in MIXAMO.items():
            sb, tb = src.pose.bones["mixamorig:" + mx], tgt.pose.bones["DEF-" + canon.replace("upperarm", "upper_arm")]
            ds, dt = delta(src, sb), delta(tgt, tb)
            a = ds.rotation_difference(dt).angle
            a = min(a, 2 * m.pi - a)  # q and -q are the same rotation
            assert m.degrees(a) < 0.5, (f, canon, m.degrees(a))
            moved += ds.angle > 0.1
    assert moved > 20  # the clip actually moves several bones (incl. children of rotated parents)
    sh = src.matrix_world @ src.pose.bones["mixamorig:Hips"].head
    th = tgt.matrix_world @ tgt.pose.bones["DEF-hips"].head
    assert abs(th.x - sh.x * 1.15) < 1e-3  # hips travel scaled by the hips-height ratio
    assert tgt.animation_data.action.name == "GAME_RIG|Walk" and tgt.animation_data.action.use_fake_user


def test_loop_check_pops_fix_and_root_motion():
    _body, arm = fx.simple_character()
    sc = bpy.context.scene
    chest, spine = arm.pose.bones["chest"], arm.pose.bones["spine"]
    chest.rotation_mode = "XYZ"
    for f, rx, y in ((1, 0.0, 0.0), (12, 0.5, 0.5), (24, 0.1, 1.0)):  # ends 0.1 rad off; hips travel 1 m
        chest.rotation_euler = (rx, 0, 0)
        chest.keyframe_insert("rotation_euler", frame=f)
        spine.location = (y, 0, 0)  # the upright spine's local X lies along the ground
        spine.keyframe_insert("location", frame=f)
    lc = skill_module("blender-animation", "loop_check")
    r = lc.run(object="CharRig")
    assert not r["loops"] and {p["bone"] for p in r["pops"]} >= {"chest", "spine"}, r
    r = lc.run(object="CharRig", root_motion="spine")
    assert not r["loops"] and r["pops"][0]["bone"] == "chest" and abs(r["pops"][0]["rot_deg"] - 5.73) < 0.05, r
    r = lc.run(object="CharRig", root_motion="spine", fix=True)
    assert r["loops"] and r["fixed_curves"] >= 3, r
    sc.frame_set(24)
    assert abs(spine.location.x - 1.0) < 1e-6  # root travel kept


def test_loop_check_hitches_kink_dip_and_smooth_reversal():
    _body, arm = fx.simple_character()
    chest = arm.pose.bones["chest"]
    chest.rotation_mode = "XYZ"
    lc = skill_module("blender-animation", "loop_check")

    def keys(vals, interp=None, axis=0):
        arm.animation_data_clear()
        for f, v in vals:
            e = [0.0, 0.0, 0.0]
            e[axis] = v
            chest.rotation_euler = e
            chest.keyframe_insert("rotation_euler", frame=f)
        if interp:
            for fc in arm.animation_data.action.layers[0].strips[0].channelbags[0].fcurves:
                for k in fc.keyframe_points:
                    k.interpolation = interp
        return [h for h in lc.run(object="CharRig", frames=[1, 25])["hitches"] if h["bone"] == "chest"]


    # smooth cycle whose extreme sits right at the seam: a reversal, not a hitch
    smooth = keys([(f, 0.6 * math.cos(2 * math.pi * (f - 1) / 24 + 0.3)) for f in range(1, 26)])
    assert not smooth, smooth
    # linear up-and-back: velocity flips sharply at the seam
    kink = keys([(1, 0.0), (7, 0.6), (25, 0.0)], "LINEAR")
    assert kink and kink[0]["kind"] == "kink", kink
    # continuous spin that eases out and back in at the seam
    dip = keys([(1, 0.0), (25, 2 * math.pi)], axis=2)
    assert dip and dip[0]["kind"] == "dip", dip


def test_clip_scope_and_loop_check_restores_original_slot():
    body, arm = fx.simple_character()
    walk = _walk(arm, "Walk", 1.0)
    active = _walk(arm, "Run", 2.0)
    body.keyframe_insert("location", frame=1)
    body.animation_data.action.use_fake_user = True
    target = bpy.data.objects.new("Game", arm.data.copy())
    bpy.context.scene.collection.objects.link(target)
    bpy.context.view_layer.update()
    for b in target.pose.bones:
        con = b.constraints.new("COPY_TRANSFORMS")
        con.target, con.subtarget = arm, b.name
    sc = bpy.context.scene
    sc.frame_set(9, subframe=0.25)
    slot = arm.animation_data.action_slot
    loop = skill_module("blender-animation", "loop_check")
    assert not loop.run(object=arm.name, action=walk.name)["pass"]
    assert arm.animation_data.action == active and arm.animation_data.action_slot == slot
    assert (sc.frame_current, sc.frame_subframe) == (9, 0.25)
    bake = skill_module("blender-animation", "bake_action")
    result = bake.run(source=arm.name, target=target.name, step=4, clean=False)
    assert {rec["clip"] for rec in result["baked"]} == {"Walk", "Run"}, result
    assert tuple(bpy.data.actions["Game|Run"].frame_range) == (1, 24)


def test_bake_missing_target_names_the_object():
    ba = skill_module("blender-animation", "bake_action")
    try:
        ba.run(source="NoSuchSource", target="NoSuchTarget")
    except KeyError as e:
        assert "object not found: NoSuchTarget" in str(e)
    else:
        raise AssertionError("missing target unexpectedly succeeded")


def _build(name, bones, obj_matrix=None, roll=0.0, constrained=(), nondeform=()):
    """Armature from {bone: (world head, world tail, parent)}; bones unconnected, deform unless listed."""
    from mathutils import Matrix, Vector
    obj_matrix = obj_matrix or Matrix.Identity(4)
    arm = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    bpy.context.scene.collection.objects.link(arm)
    arm.matrix_world = obj_matrix
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    inv = obj_matrix.inverted()
    for bn, (h, t, _par) in bones.items():
        eb = arm.data.edit_bones.new(bn)
        eb.head, eb.tail, eb.roll = inv @ Vector(h), inv @ Vector(t), roll
    for bn, (_h, _t, par) in bones.items():
        if par:
            arm.data.edit_bones[bn].parent = arm.data.edit_bones[par]
    bpy.ops.object.mode_set(mode="OBJECT")
    for bn in constrained:
        arm.pose.bones[bn].constraints.new("COPY_ROTATION")
    for bn in nondeform:
        arm.data.bones[bn].use_deform = False
    return arm


def _def_name(canon):
    return "DEF-" + canon.replace("upperarm", "upper_arm")


def _def_rig(name, extra=None, moved=None, reparent=None, constrained=(), nondeform=(), obj_matrix=None,
             drop=(), turn=None):
    """HUMANOID as Rigify DEF- bones; moved {canon: (head, tail)}, reparent {canon: canon parent},
    drop canon bones, turn = Matrix applied to every rest position (bones turned inside the armature)."""
    from mathutils import Vector
    bones = {}
    for canon, (h, t, par) in HUMANOID.items():
        if canon in drop:
            continue
        h, t = (moved or {}).get(canon, (h, t))
        if turn is not None:
            h, t = tuple(turn @ Vector(h)), tuple(turn @ Vector(t))
        par = (reparent or {}).get(canon, par)
        bones[_def_name(canon)] = (h, t, _def_name(par) if par else None)
    bones.update(extra or {})
    return _build(name, bones, obj_matrix, constrained=constrained, nondeform=nondeform)


def _mixamo_source(animate=False):
    import math as m
    from mathutils import Euler, Matrix
    src = _rig("Mocap", {k: "mixamorig:" + v for k, v in MIXAMO.items()},
               Matrix.Rotation(m.pi / 2, 4, "X") @ Matrix.Scale(0.01, 4), roll=0.7)
    if animate:
        for f, e in ((1, (0, 0, 0)), (10, (0.3, 0.6, 0.2))):
            for bn in ("mixamorig:Spine", "mixamorig:LeftArm", "mixamorig:RightLeg"):
                pb = src.pose.bones[bn]
                pb.rotation_mode, pb.rotation_euler = "XYZ", Euler(e)
                pb.keyframe_insert("rotation_euler", frame=f)
    return src


def _vrm_ue_skeletons():
    """Same body as VRM J_Bip_* bones and as UE Mannequin bones (Z-up, facing -Y, left = +X)."""
    vrm = {"J_Bip_C_Hips": ((0, 0, 1.0), (0, 0, 1.1), None),
           "J_Bip_C_Spine": ((0, 0, 1.1), (0, 0, 1.22), "J_Bip_C_Hips"),
           "J_Bip_C_Chest": ((0, 0, 1.22), (0, 0, 1.34), "J_Bip_C_Spine"),
           "J_Bip_C_UpperChest": ((0, 0, 1.34), (0, 0, 1.48), "J_Bip_C_Chest"),
           "J_Bip_C_Neck": ((0, 0, 1.48), (0, 0, 1.58), "J_Bip_C_UpperChest"),
           "J_Bip_C_Head": ((0, 0, 1.58), (0, 0, 1.8), "J_Bip_C_Neck")}
    ue = {"root": ((0, 0, 0), (0, 0.1, 0), None), "pelvis": ((0, 0, 1.0), (0, 0, 1.1), "root"),
          "spine_01": ((0, 0, 1.1), (0, 0, 1.22), "pelvis"), "spine_02": ((0, 0, 1.22), (0, 0, 1.34), "spine_01"),
          "spine_03": ((0, 0, 1.34), (0, 0, 1.48), "spine_02"), "neck_01": ((0, 0, 1.48), (0, 0, 1.53), "spine_03"),
          "neck_02": ((0, 0, 1.53), (0, 0, 1.58), "neck_01"), "head": ((0, 0, 1.58), (0, 0, 1.8), "neck_02"),
          "ik_foot_root": ((0, 0, 0), (0, 0, 0.1), "root")}
    pairs = []  # (vrm, ue) per limb bone
    for s, sx in (("L", 1), ("R", -1)):
        lo = s.lower()
        limb = (("Shoulder", "clavicle", (0.03, 0, 1.45), (0.16, 0, 1.45), ("J_Bip_C_UpperChest", "spine_03")),
                ("UpperArm", "upperarm", (0.16, 0, 1.45), (0.44, 0, 1.45), None),
                ("LowerArm", "lowerarm", (0.44, 0, 1.45), (0.7, 0, 1.45), None),
                ("Hand", "hand", (0.7, 0, 1.45), (0.8, 0, 1.45), None),
                ("UpperLeg", "thigh", (0.1, 0, 1.0), (0.1, 0, 0.55), ("J_Bip_C_Hips", "pelvis")),
                ("LowerLeg", "calf", (0.1, 0, 0.55), (0.1, 0, 0.1), None),
                ("Foot", "foot", (0.1, 0, 0.1), (0.1, -0.12, 0.02), None),
                ("ToeBase", "ball", (0.1, -0.12, 0.02), (0.1, -0.2, 0.02), None))
        prev = None
        for vn, un, h, t, par in limb:
            h, t = (h[0] * sx, h[1], h[2]), (t[0] * sx, t[1], t[2])
            v, u = f"J_Bip_{s}_{vn}", f"{un}_{lo}"
            vp, up = par or prev
            vrm[v], ue[u] = (h, t, vp), (h, t, up)
            pairs.append((v, u))
            prev = (v, u)
        ue[f"upperarm_twist_01_{lo}"] = ((0.3 * sx, 0, 1.45), (0.4 * sx, 0, 1.45), f"upperarm_{lo}")
        ue[f"ik_foot_{lo}"] = ((0.1 * sx, 0, 0.1), (0.1 * sx, -0.1, 0.1), "ik_foot_root")
    return vrm, ue, pairs


def test_retarget_vrm_and_ue_aliases():
    import math as m
    from mathutils import Euler, Matrix
    vrm, ue, pairs = _vrm_ue_skeletons()
    src = _build("VRM", vrm)
    tgt = _build("SK_Mannequin", ue, Matrix.Scale(0.01, 4), roll=0.3)  # UE FBX: centimetre bones
    sc = bpy.context.scene
    for f, sp, la, th, cl, hx in ((1, (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), 0.0),
                                  (10, (0.4, 0.2, 0), (0, 0.9, 0.5), (-0.8, 0, 0), (0, 0, 0.2), 0.05),
                                  (20, (-0.3, 0, 0.3), (0.6, -0.4, 0), (0.5, 0.1, 0), (0.1, 0, -0.1), 0.12)):
        for bn, e in (("J_Bip_C_Chest", sp), ("J_Bip_L_UpperArm", la), ("J_Bip_R_UpperLeg", th),
                      ("J_Bip_L_Shoulder", cl), ("J_Bip_C_Head", sp)):
            pb = src.pose.bones[bn]
            pb.rotation_mode, pb.rotation_euler = "XYZ", Euler(e)
            pb.keyframe_insert("rotation_euler", frame=f)
        hp = src.pose.bones["J_Bip_C_Hips"]
        hp.location = (hx, 0, 0)
        hp.keyframe_insert("location", frame=f)
    rt = skill_module("blender-animation", "retarget")
    shown = rt.run(source="VRM", target="SK_Mannequin", show_map=True)
    want = {"pelvis": "J_Bip_C_Hips", "spine_01": "J_Bip_C_Spine", "spine_02": "J_Bip_C_Chest",
            "spine_03": "J_Bip_C_UpperChest", "neck_01": "J_Bip_C_Neck", "head": "J_Bip_C_Head",
            **{u: v for v, u in pairs}}
    assert shown["map"] == want, shown["map"]  # no twist, IK, root or second neck bone mapped
    assert shown["hips"] == "pelvis" and not shown["unmapped_key_parts"], shown
    r = rt.run(source="VRM", target="SK_Mannequin", name="Wave")
    assert r["mapped"] == 22 and r["frames"] == [1, 20] and abs(r["hips_scale"] - 1.0) < 1e-3, r
    assert r["max_error_deg"] < 0.5, r
    q = lambda mt: mt.to_3x3().normalized().to_quaternion()  # noqa: E731
    for f in (1, 10, 15, 20):  # every mapped bone turns by the same world rotation as its source
        sc.frame_set(f)
        for tb, sb in want.items():
            ds = q(src.matrix_world @ src.pose.bones[sb].matrix) @ q(src.matrix_world @ src.data.bones[sb].matrix_local).inverted()
            dt = q(tgt.matrix_world @ tgt.pose.bones[tb].matrix) @ q(tgt.matrix_world @ tgt.data.bones[tb].matrix_local).inverted()
            a = ds.rotation_difference(dt).angle
            assert m.degrees(min(a, 2 * m.pi - a)) < 0.5, (f, tb, m.degrees(a))


def _raises(fn, *needles):
    try:
        fn()
    except ValueError as e:
        assert all(n in str(e) for n in needles), (str(e), needles)
        return str(e)
    raise AssertionError(f"expected ValueError mentioning {needles}")


def test_retarget_rejects_ambiguous_tie():
    _mixamo_source()
    arm = HUMANOID["upperarm.L"]
    _def_rig("GAME_RIG", extra={"upperarm_l": (arm[0], arm[1], "DEF-chest")})  # same score as DEF-upper_arm.L
    rt = skill_module("blender-animation", "retarget")
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", show_map=True),
            "--map", "DEF-upper_arm.L", "upperarm_l", "ambiguous")


def test_retarget_rejects_inverted_side():
    _mixamo_source()
    ua, ub = HUMANOID["upperarm.L"], HUMANOID["upperarm.R"]
    _def_rig("SWAPPED", moved={"upperarm.L": (ub[0], ub[1]), "upperarm.R": (ua[0], ua[1])})
    rt = skill_module("blender-animation", "retarget")
    _raises(lambda: rt.run(source="Mocap", target="SWAPPED", show_map=True), "--map", "inverted")
    # one misplaced bone: skipped (not mapped across to the wrong arm), the rest still maps
    _def_rig("ONE_WRONG", moved={"upperarm.L": ((-0.2, 0.05, 1.45), (-0.4, 0.05, 1.45))})
    r = rt.run(source="Mocap", target="ONE_WRONG", show_map=True)
    assert "DEF-upper_arm.L" not in r["map"] and "upperarm.L" in r["unmapped_key_parts"], r
    assert r["map"]["DEF-upper_arm.R"] == "mixamorig:RightArm" and r["map"]["DEF-forearm.L"] == "mixamorig:LeftForeArm", r


def test_retarget_skips_constrained_bones():
    _mixamo_source()
    arm = HUMANOID["upperarm.L"]
    _def_rig("GAME_A", extra={"upperarm_l": (arm[0], arm[1], "DEF-chest")}, constrained=("upperarm_l",))
    rt = skill_module("blender-animation", "retarget")
    r = rt.run(source="Mocap", target="GAME_A", show_map=True)  # the constrained twin is not a tie
    assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm" and "upperarm_l" not in r["map"], r
    _def_rig("GAME_B", constrained=("DEF-upper_arm.L",))  # the only candidate is constrained
    r = rt.run(source="Mocap", target="GAME_B", show_map=True)
    assert "DEF-upper_arm.L" not in r["map"] and r["unmapped_key_parts"] == ["upperarm.L"], r


def test_retarget_rejects_broken_ancestor_chain():
    _mixamo_source()
    rt = skill_module("blender-animation", "retarget")
    _def_rig("HAND_ON_HIPS", reparent={"hand.L": "hips"})
    r = rt.run(source="Mocap", target="HAND_ON_HIPS", show_map=True)
    assert "DEF-hand.L" not in r["map"] and r["map"]["DEF-hand.R"] == "mixamorig:RightHand", r
    assert r["map"]["DEF-forearm.L"] == "mixamorig:LeftForeArm", r
    _def_rig("FOREARM_ON_CHEST", reparent={"forearm.L": "chest"})  # forearm not under the upper arm
    r = rt.run(source="Mocap", target="FOREARM_ON_CHEST", show_map=True)
    assert "DEF-forearm.L" not in r["map"] and "DEF-hand.L" not in r["map"], r
    assert "forearm.L" in r["unmapped_key_parts"] and r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm", r


def test_retarget_fingerprint_save_load_and_stale():
    import json
    import re
    src = _mixamo_source(animate=True)
    tgt = _def_rig("GAME_RIG")
    rt = skill_module("blender-animation", "retarget")
    path = str(TMP / "rt_map.json")
    shown = rt.run(source="Mocap", target="GAME_RIG", show_map=True, save_map=path)
    fp_t, fp_s = shown["target_fingerprint"], shown["source_fingerprint"]
    assert re.fullmatch(r"[0-9a-f]{64}", fp_t) and re.fullmatch(r"[0-9a-f]{64}", fp_s) and fp_t != fp_s, shown
    assert fp_t == rt.skeleton_fingerprint(tgt) and shown["saved_map"] == path, shown
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    assert doc == {"map": shown["map"], "target_fingerprint": fp_t, "source_fingerprint": fp_s}, doc
    loaded = rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True)
    assert loaded["map"] == shown["map"] and loaded["hips"] == "DEF-hips", loaded
    r = rt.run(source="Mocap", target="GAME_RIG", map=path, name="Walk")
    assert r["mapped"] == 17 and r["max_error_deg"] < 0.1, r
    legacy = str(TMP / "rt_legacy.json")
    with open(legacy, "w", encoding="utf-8") as f:
        json.dump(shown["map"], f)
    assert rt.run(source="Mocap", target="GAME_RIG", map=legacy, show_map=True)["map"] == shown["map"]
    # a pose constraint on the target makes the saved map stale; removing it restores the fingerprint
    c = tgt.pose.bones["DEF-hand.L"].constraints.new("COPY_ROTATION")
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True), "target_fingerprint")
    tgt.pose.bones["DEF-hand.L"].constraints.remove(c)
    assert rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True)["target_fingerprint"] == fp_t
    # an edited rest position too
    bpy.context.view_layer.objects.active = tgt
    bpy.ops.object.mode_set(mode="EDIT")
    tgt.data.edit_bones["DEF-hand.L"].tail.z += 0.02
    bpy.ops.object.mode_set(mode="OBJECT")
    assert rt.skeleton_fingerprint(tgt) != fp_t
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True), "target_fingerprint", "--save-map")
    # and the source side: re-save against the edited target, then edit the source rest
    rt.run(source="Mocap", target="GAME_RIG", show_map=True, save_map=path)
    bpy.context.view_layer.objects.active = src
    bpy.ops.object.mode_set(mode="EDIT")
    src.data.edit_bones["mixamorig:LeftHand"].tail.x += 1.0
    bpy.ops.object.mode_set(mode="OBJECT")
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path), "source_fingerprint")


def _numbered(name, reparent=None, moved=None):
    """HUMANOID with numbered UE-style names (pelvis, spine_01, upperarm_l_01, forearm_l_01, ...)."""
    def nm(canon):
        part, _, side = canon.partition(".")
        part = {"hips": "pelvis", "spine": "spine_01", "chest": "spine_02", "neck": "neck_01", "shin": "calf"}.get(part, part)
        return f"{part}_{side.lower()}_01" if side else part
    bones = {}
    for canon, (h, t, par) in HUMANOID.items():
        h, t = (moved or {}).get(canon, (h, t))
        par = (reparent or {}).get(canon, par)
        bones[nm(canon)] = (h, t, nm(par) if par else None)
    return _build(name, bones)


def test_retarget_deform_preferred_over_non_deform_twin():
    src = _mixamo_source()
    arm = HUMANOID["upperarm.L"]
    rt = skill_module("blender-animation", "retarget")
    # a non-deform helper with the same name score loses to the deform bone (no tie) and stays unmapped
    _def_rig("GAME_A", extra={"upperarm_l": (arm[0], arm[1], "DEF-chest")}, nondeform=("upperarm_l",))
    r = rt.run(source="Mocap", target="GAME_A", show_map=True)
    assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm" and "upperarm_l" not in r["map"], r
    # the same on the source side: a deform twin beats a non-deform one with an exact alias
    src.data.bones["mixamorig:LeftArm"].use_deform = False
    bpy.context.view_layer.objects.active = src
    bpy.ops.object.mode_set(mode="EDIT")
    eb = src.data.edit_bones.new("mixamorig:LeftArm1")
    ref = src.data.edit_bones["mixamorig:LeftArm"]
    eb.head, eb.tail, eb.parent = ref.head.copy(), ref.tail.copy(), ref.parent
    src.data.edit_bones["mixamorig:LeftForeArm"].parent = eb
    bpy.ops.object.mode_set(mode="OBJECT")
    r = rt.run(source="Mocap", target="GAME_A", show_map=True)
    assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm1", r
    # a rig with no deform candidate at all still maps (non-deform bones are a fallback, not excluded)
    _def_rig("ORG_ONLY", nondeform=tuple(_def_name(c) for c in HUMANOID))
    r = rt.run(source="Mocap", target="ORG_ONLY", show_map=True)
    assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm1" and not r["unmapped_key_parts"], r


def test_retarget_numbered_alias_not_rescued_by_name_fallback():
    _numbered("SRC")
    rt = skill_module("blender-animation", "retarget")
    _numbered("OK")
    r = rt.run(source="SRC", target="OK", show_map=True)
    assert r["map"]["forearm_l_01"] == "forearm_l_01" and r["map"]["hand_l_01"] == "hand_l_01", r
    assert len(r["map"]) == 17 and not r["unmapped_key_parts"], r
    # wrong parent chain: forearm_l_01 under the chest -> rejected, and so is its hand; the
    # same-name fallback (source has forearm_l_01 too) must not bring either back
    _numbered("BAD_CHAIN", reparent={"forearm.L": "chest"})
    r = rt.run(source="SRC", target="BAD_CHAIN", show_map=True)
    assert "forearm_l_01" not in r["map"] and "hand_l_01" not in r["map"], r
    assert "forearm.L" in r["unmapped_key_parts"] and r["map"]["forearm_r_01"] == "forearm_r_01", r
    # wrong side: forearm_l_01 sits on the character's right -> rejected, not rescued by name
    fr = HUMANOID["forearm.R"]
    _numbered("BAD_SIDE", moved={"forearm.L": (fr[0], fr[1])})
    r = rt.run(source="SRC", target="BAD_SIDE", show_map=True)
    assert "forearm_l_01" not in r["map"] and r["map"]["upperarm_l_01"] == "upperarm_l_01", r
    # constrained: skipped by the resolver and by the fallback
    tgt = _numbered("CONSTRAINED")
    tgt.pose.bones["forearm_l_01"].constraints.new("COPY_ROTATION")
    r = rt.run(source="SRC", target="CONSTRAINED", show_map=True)
    assert "forearm_l_01" not in r["map"] and r["map"]["hand_l_01"] == "hand_l_01", r


def test_retarget_map_fingerprint_present_but_invalid_fails_closed():
    import json
    _mixamo_source(animate=True)
    _def_rig("GAME_RIG")
    rt = skill_module("blender-animation", "retarget")
    shown = rt.run(source="Mocap", target="GAME_RIG", show_map=True)
    good_t, good_s = shown["target_fingerprint"], shown["source_fingerprint"]
    path = str(TMP / "rt_bad_fp.json")
    for key in ("target_fingerprint", "source_fingerprint"):
        for bad in (None, "", 123, ["x"], "abc", "z" * 64, good_t[:-1], good_t + "0"):
            doc = {"map": shown["map"], "target_fingerprint": good_t, "source_fingerprint": good_s, key: bad}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True), key)
    # a fingerprinted legacy-style object (no "map" key) is checked too
    with open(path, "w", encoding="utf-8") as f:
        json.dump({**shown["map"], "target_fingerprint": None}, f)
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True), "target_fingerprint")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"map": None, "target_fingerprint": good_t}, f)
    _raises(lambda: rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True), "map")
    # absent keys are not checked; valid ones (any hex case) pass
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"map": shown["map"], "target_fingerprint": good_t.upper()}, f)
    assert rt.run(source="Mocap", target="GAME_RIG", map=path, show_map=True)["map"] == shown["map"]


def test_retarget_rotated_footless_rig_sides():
    import math as m
    from mathutils import Matrix
    _mixamo_source()
    rt = skill_module("blender-animation", "retarget")
    feet = ("foot.L", "foot.R")
    ua, ub = HUMANOID["upperarm.L"], HUMANOID["upperarm.R"]
    for deg in (180, 90, -90):
        rot = Matrix.Rotation(m.radians(deg), 4, "Z")
        # the whole character turned about Z (object rotation; bones unchanged in the armature), no
        # feet: no world -Y is assumed, so left/right is not inverted
        _def_rig(f"TURN_{deg}", drop=feet, obj_matrix=rot, turn=rot)
        r = rt.run(source="Mocap", target=f"TURN_{deg}", show_map=True)
        assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm" and r["map"]["DEF-thigh.R"] == "mixamorig:RightUpLeg", (deg, r)
        assert not r["unmapped_key_parts"] and len(r["map"]) == 15, (deg, r)
        # and a genuinely swapped pair is still caught on the turned rig
        _def_rig(f"TURN_SWAP_{deg}", drop=feet, obj_matrix=rot, turn=rot,
                 moved={"upperarm.L": (ub[0], ub[1]), "upperarm.R": (ua[0], ua[1])})
        _raises(lambda: rt.run(source="Mocap", target=f"TURN_SWAP_{deg}", show_map=True), "inverted", "--map")
    # feet present on a 90-degree turned rig: the feet's direction drives the axis
    _def_rig("TURN_FEET", obj_matrix=Matrix.Rotation(m.pi / 2, 4, "Z"), turn=Matrix.Rotation(m.pi / 2, 4, "Z"))
    r = rt.run(source="Mocap", target="TURN_FEET", show_map=True)
    assert r["map"]["DEF-foot.L"] == "mixamorig:LeftFoot" and not r["unmapped_key_parts"], r
    # bones turned inside the armature (local X runs front-to-back) and no feet: indeterminate, fail closed
    _def_rig("BONES_TURNED", drop=feet, turn=Matrix.Rotation(m.pi / 2, 4, "Z"))
    _raises(lambda: rt.run(source="Mocap", target="BONES_TURNED", show_map=True), "left from right", "--map")
    # same, with the upper arms swapped: the swapped pair must not cancel the thighs' pair and let
    # local X through (which would map both arms inverted); every pair is checked on its own
    _def_rig("BONES_TURNED_SWAP", drop=feet, turn=Matrix.Rotation(m.pi / 2, 4, "Z"),
             moved={"upperarm.L": (ub[0], ub[1]), "upperarm.R": (ua[0], ua[1])})
    _raises(lambda: rt.run(source="Mocap", target="BONES_TURNED_SWAP", show_map=True), "left from right", "--map")
    # ... but its feet (validated: below a shin) resolve it
    _def_rig("BONES_TURNED_FEET", turn=Matrix.Rotation(m.pi / 2, 4, "Z"))
    r = rt.run(source="Mocap", target="BONES_TURNED_FEET", show_map=True)
    assert r["map"]["DEF-upper_arm.L"] == "mixamorig:LeftArm" and not r["unmapped_key_parts"], r
    # a foot that does not hang below a thigh/shin is not a forward cue
    _def_rig("STRAY_FOOT", drop=feet, turn=Matrix.Rotation(m.pi / 2, 4, "Z"),
             extra={"foot.L": ((0.0, 0.1, 0.1), (0.15, 0.1, 0.0), "DEF-hips")})
    _raises(lambda: rt.run(source="Mocap", target="STRAY_FOOT", show_map=True), "left from right")


def test_retarget_spine_chain_vs_parallel_tie():
    _mixamo_source()
    rt = skill_module("blender-animation", "retarget")
    # one segmented spine (DEF-spine -> DEF-spine.001 -> DEF-chest) maps whole, root to top
    _def_rig("SEGMENTED", extra={"DEF-spine.001": ((0, 0, 1.2), (0, 0, 1.3), "DEF-spine")},
             reparent={"chest": "spine.001"})
    r = rt.run(source="Mocap", target="SEGMENTED", show_map=True)
    assert r["map"]["DEF-spine"] == "mixamorig:Spine" and r["map"]["DEF-chest"] == "mixamorig:Spine1", r
    assert r["map"]["DEF-spine.001"] in ("mixamorig:Spine", "mixamorig:Spine1"), r
    # a sibling spine beside DEF-spine: parallel chains, fail closed naming both
    _def_rig("PARALLEL", extra={"DEF-spine.001": ((0, 0.05, 1.12), (0, 0.05, 1.3), "DEF-hips")})
    _raises(lambda: rt.run(source="Mocap", target="PARALLEL", show_map=True), "DEF-spine", "DEF-spine.001", "not one chain")
    # equal-score hips candidates on one chain (DEF-hips -> DEF-pelvis): the root-most wins
    hp = HUMANOID["hips"]
    _def_rig("HIPS_CHAIN", extra={"DEF-pelvis": (hp[0], hp[1], "DEF-hips")})
    r = rt.run(source="Mocap", target="HIPS_CHAIN", show_map=True)
    assert r["hips"] == "DEF-hips" and "DEF-pelvis" not in r["map"], r
    # equal-score hips candidates on separate branches: ambiguous, both named
    _def_rig("HIPS_SIBLINGS", extra={"DEF-pelvis": (hp[0], hp[1], None)})
    _raises(lambda: rt.run(source="Mocap", target="HIPS_SIBLINGS", show_map=True),
            "ambiguous hips", "DEF-hips", "DEF-pelvis", "--map")


def test_retarget_custom_map_rescues_rejected_rig():
    import json
    _mixamo_source(animate=True)
    ua, ub = HUMANOID["upperarm.L"], HUMANOID["upperarm.R"]
    _def_rig("SWAPPED", moved={"upperarm.L": (ub[0], ub[1]), "upperarm.R": (ua[0], ua[1])})
    rt = skill_module("blender-animation", "retarget")
    _raises(lambda: rt.run(source="Mocap", target="SWAPPED", show_map=True), "inverted")
    # the rig is deliberately mirrored: an explicit map is trusted as written
    bmap = {_def_name(c): "mixamorig:" + mx for c, mx in MIXAMO.items()}
    path = str(TMP / "rt_custom.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(bmap, f)
    shown = rt.run(source="Mocap", target="SWAPPED", map=path, show_map=True)
    assert shown["map"] == bmap and shown["hips"] == "DEF-hips" and not shown["unmapped_key_parts"], shown
    r = rt.run(source="Mocap", target="SWAPPED", map=path, name="Walk")
    assert r["ok"] and r["mapped"] == 17 and r["frames"] == [1, 10], r


def test_retarget_cli_save_map_round_trip_and_stale():
    import json
    import subprocess
    _mixamo_source(animate=True)
    tgt = _def_rig("GAME_RIG")
    blend, mp = str(TMP / "rt_cli.blend"), str(TMP / "rt_cli_map.json")
    script = str(ROOT / "skills" / "blender-animation" / "scripts" / "retarget.py")

    def cli(*args):
        bpy.ops.wm.save_as_mainfile(filepath=blend, copy=True)
        p = subprocess.run([bpy.app.binary_path, "-b", "--factory-startup", blend, "-P", script, "--",
                            "--source", "Mocap", "--target", "GAME_RIG", *args],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("@@JSON@@")), None)
        assert line, (p.returncode, p.stdout[-2000:], p.stderr[-2000:])
        return p.returncode, json.loads(line[len("@@JSON@@"):])
    code, shown = cli("--show-map", "--save-map", mp)
    assert code == 0 and shown["ok"] and len(shown["map"]) == 17 and shown["saved_map"] == mp, shown
    with open(mp, encoding="utf-8") as f:
        doc = json.load(f)
    assert doc == {"map": shown["map"], "target_fingerprint": shown["target_fingerprint"],
                   "source_fingerprint": shown["source_fingerprint"]}, doc
    code, r = cli("--map", mp, "--name", "Walk")
    assert code == 0 and r["ok"] and r["mapped"] == 17 and r["action"] == "GAME_RIG|Walk", r
    assert r["max_error_deg"] < 0.1, r
    # edit the target's rest skeleton in the saved file: the CLI rejects the stale map (exit 1)
    bpy.context.view_layer.objects.active = tgt
    bpy.ops.object.mode_set(mode="EDIT")
    tgt.data.edit_bones["DEF-hand.L"].tail.z += 0.02
    bpy.ops.object.mode_set(mode="OBJECT")
    code, r = cli("--map", mp, "--name", "Walk")
    assert code == 1 and not r["ok"] and "target_fingerprint" in r["error"] and "--save-map" in r["error"], r
