"""Retarget an animated skeleton (mocap/BVH/Mixamo/any rig) onto another rig, constraint-free.

Each mapped target bone gets the source bone's world-space rotation *change from rest* applied to its
own rest orientation (so different rolls, axes, object rotation/scale don't matter); the hips also
get the source hips' translation scaled by the hips-height ratio. Keys are written straight into a
new slotted action (quaternions, linear) on the target. Rest poses must match in spirit (T vs A pose
matters most): pose the target's rest to the source's first, or use a source rest-pose frame.
Bone map: auto (Mixamo, VRM J_Bip_*, Rigify DEF-/ORG-, UE Mannequin/Unity-style names, BVH) or JSON.
Auto mapping fails closed: candidates must sit on the anatomical ancestor chain and on their own
side of the pelvis (left axis from validated feet, else the armature's local X); constrained target
bones are skipped, deform bones preferred; equal scores on one chain keep the root-most bone, on
separate branches they raise ValueError (pass --map). Body-part bones rejected by these checks are
never mapped by the same-name fallback. JSON is {target: source} or the --save-map form
{"map": {...}, "target_fingerprint": sha256, "source_fingerprint": sha256}; a fingerprint key that
is present must be a 64-hex SHA-256 of the current rest skeleton (names, parents, rest head/tail,
deform, constrained), else ValueError.
Usage:
  blender -b f.blend -P retarget.py -- --source Mocap --target GAME_RIG [--map auto|map.json]
      [--frames 1 120] [--in-place] [--name Walk] [--save-map map.json] [--save out.blend]
  blender -b f.blend -P retarget.py -- --source Mocap --target GAME_RIG --show-map [--save-map map.json]
  MCP: import retarget; print(retarget.run(source="Armature", target="GAME_RIG", name="Walk"))
"""
# The fail-closed mapping checks and the rest-skeleton fingerprint follow the design of the
# MIT-licensed scripts/rigmap.py in github.com/dextune/mov2rig (pin 440b1e4); implemented independently.
import hashlib
import json
import math
import os
import re
import sys

import bpy
from bpy_extras import anim_utils
from mathutils import Matrix, Quaternion, Vector  # noqa: F401

sys.path.insert(0, os.path.dirname(__file__))
import _bpyx as bx  # noqa: E402

CANON = {  # normalized core name -> canonical body part
    "hips": "hips", "pelvis": "hips", "root": None, "neck": "neck", "head": "head",
    "shoulder": "shoulder", "clavicle": "shoulder", "collar": "shoulder",
    "upperarm": "upperarm", "arm": "upperarm", "uparm": "upperarm",
    "forearm": "forearm", "lowerarm": "forearm", "elbow": "forearm",
    "hand": "hand", "wrist": "hand",
    "thigh": "thigh", "upleg": "thigh", "upperleg": "thigh", "hip": "thigh",
    "shin": "shin", "leg": "shin", "calf": "shin", "lowerleg": "shin", "knee": "shin",
    "foot": "foot", "ankle": "foot", "toe": "toe", "toebase": "toe", "toes": "toe", "ball": "toe",
}
SPINE = re.compile(r"^(spine\d*|chest|upperchest|torso|abdomen|back)$")
PREFIX = re.compile(r"^(mixamorig\d*:|def[-_]|org[-_]|cc_base_|bip0?1[ _]?|b_|bn_)")
VRM = re.compile(r"^j_?bip_?([clr])_")  # VRM/VRoid: J_Bip_C_Hips, J_Bip_L_UpperArm
SIDES = ((r"(^left|left$|^l[_. ]|[_.]l$|\.l\.|_l_)", "L"), (r"(^right|right$|^r[_. ]|[_.]r$|\.r\.|_r_)", "R"))
# Resolution order (ancestors first; hips and spine come before) and, per part, its canonical
# ancestors nearest first. A candidate must descend from the nearest one mapped on its rig
# ("spine" = any mapped spine bone).
ORDER = ("neck", "head", "shoulder", "upperarm", "forearm", "hand", "thigh", "shin", "foot", "toe")
ANCESTORS = {
    "neck": ("spine", "hips"), "head": ("neck", "spine", "hips"), "shoulder": ("spine", "hips"),
    "upperarm": ("shoulder", "spine", "hips"), "forearm": ("upperarm", "shoulder", "spine", "hips"),
    "hand": ("forearm", "upperarm", "shoulder", "spine", "hips"),
    "thigh": ("hips",), "shin": ("thigh", "hips"), "foot": ("shin", "thigh", "hips"),
    "toe": ("foot", "shin", "thigh", "hips"),
}
SIDE_TOL = 1e-4  # world units a sided bone's rest head may sit past the pelvis midline
KEY_PARTS = ("hips", "upperarm", "forearm", "thigh", "shin", "head")
MAP_HINT = "pass --map map.json {target_bone: source_bone} (write one with --show-map --save-map)"


def _split(name):
    """'mixamorig:LeftUpLeg' -> ('upleg', 'L'); 'DEF-upper_arm.L' -> ('upperarm', 'L');
    'J_Bip_L_UpperArm' -> ('upperarm', 'L'); 'calf_r' -> ('calf', 'R')."""
    n = PREFIX.sub("", name.lower())
    side = ""
    m = VRM.match(n)
    if m:
        side, n = {"l": "L", "r": "R"}.get(m.group(1), ""), n[m.end():]
    else:
        for pat, s in SIDES:
            if re.search(pat, n):
                side = s
                n = re.sub(pat, "", n)
                break
    n = n.replace("left", "").replace("right", "")
    core = re.sub(r"[^a-z0-9]", "", n)
    core = re.sub(r"0+(\d)", r"\1", core)  # spine.001 -> spine1
    return core, side


def _alias(core):
    """(part, exact): exact when the whole core is an alias, not only after dropping a number."""
    if SPINE.match(core):
        return "spine", True
    if core in CANON:
        return CANON[core], True
    return CANON.get(re.sub(r"\d+$", "", core)), False


def _candidates(arm):
    """Name-only candidates: {(part, side): [(bone, exact)]} and spine bones, in bone order."""
    out, spine = {}, []
    for b in arm.data.bones:
        core, side = _split(b.name)
        part, exact = _alias(core)
        if part == "spine":
            spine.append(b.name)
        elif part:
            out.setdefault((part, side), []).append((b.name, exact))
    return out, spine


def _constrained(arm, name):
    pb = arm.pose.bones.get(name) if arm.pose else None
    return bool(pb and pb.constraints)


def _ancestors(arm, name):
    return {p.name for p in arm.data.bones[name].parent_recursive}


def _label(part, side):
    return f"{part}{'.' + side if side else ''}"


def _chain(arm, names):
    """names sorted root-most first, plus the first pair that is NOT on one ancestor chain (two
    siblings, or bones on separate branches), or None when every bone descends from the previous."""
    bones = arm.data.bones
    names = sorted(names, key=lambda n: (len(bones[n].parent_recursive), n))
    for a, b in zip(names, names[1:]):
        if a not in _ancestors(arm, b):
            return names, (a, b)
    return names, None


def _pick(arm, label, cands, anc):
    """Best candidate by (deform, exact alias, direct child of the required ancestor).
    Equal scores: if the tied bones are one segmented chain (neck_01 -> neck_02, each the ancestor
    of the next) keep the root-most; if any two sit on separate branches, fail closed."""
    if not cands:
        return None
    bones = arm.data.bones

    def score(c):
        b = bones[c[0]]
        return (bool(b.use_deform), c[1], bool(anc) and b.parent is not None and b.parent.name in anc)
    best = max(score(c) for c in cands)
    top, split = _chain(arm, [c[0] for c in cands if score(c) == best])
    if split is None:
        return top[0]
    raise ValueError(f"{arm.name}: ambiguous {label}: {split[0]} and {split[1]} score the same on separate "
                     f"branches (tied: {', '.join(sorted(top))}); {MAP_HINT}")


def _spine(arm, names, hips):
    """Spine bones below the hips (deform preferred), root to top. They must be one segmented
    chain (spine_01 -> spine_02 -> spine_03); parallel or sibling spine chains fail closed."""
    bones = arm.data.bones
    if hips:
        names = [n for n in names if hips in _ancestors(arm, n)]
    if any(bones[n].use_deform for n in names):
        names = [n for n in names if bones[n].use_deform]
    names, split = _chain(arm, names)
    if split:
        raise ValueError(f"{arm.name}: spine bones {split[0]} and {split[1]} are not one chain "
                         f"(parallel spines); {MAP_HINT}")
    return names


def _flat(v, up):
    """v without its component along up (None: unchanged)."""
    return v - up * v.dot(up) if up is not None else v.copy()


def _lateral(arm, cands, hips, spine, usable):
    """(pelvis, left): world-space origin and the character's left axis, from validated bones only
    (usable and below the resolved hips; no world axis is assumed, so any object rotation works).
    up = pelvis -> top of the spine chain. forward = feet that hang below a thigh/shin (foot -> toe,
    else foot head -> tail), flattened against up; left = up x forward. Without such feet, left is
    the armature's local +X (Blender, Rigify, Mixamo and UE rigs all put the character's left there),
    checked against each validated L/R shoulder/upper-arm/thigh pair on its own: if any pair runs
    across it rather than along it (either way round), left/right is indeterminate: fail closed."""
    mw, bones = arm.matrix_world, arm.data.bones
    origin = mw @ bones[hips].head_local if hips else mw.translation.copy()

    def ok(part, side):
        return [n for n, _ in cands.get((part, side), []) if usable(n) and (not hips or hips in _ancestors(arm, n))]
    up = None
    if hips and spine:
        u = mw @ bones[spine[-1]].tail_local - origin
        up = u.normalized() if u.length > 1e-9 else None
    fwd = Vector()
    if up is not None:
        for s in ("L", "R"):
            legs, toes = set(ok("thigh", s) + ok("shin", s)), ok("toe", s)
            for f in ok("foot", s):
                if not legs & _ancestors(arm, f):
                    continue
                t = next((t for t in toes if f in _ancestors(arm, t)), None)
                v = _flat(mw @ (bones[t].head_local if t else bones[f].tail_local) - mw @ bones[f].head_local, up)
                if v.length > 1e-9:
                    fwd += v.normalized()
    if fwd.length > 1e-6:
        return origin, up.cross(fwd.normalized()).normalized()
    left = _flat(mw.to_3x3() @ Vector((1.0, 0.0, 0.0)), up)
    if left.length < 1e-6:
        raise ValueError(f"{arm.name}: cannot tell the character's left from right (no validated feet, and the "
                         f"armature's local X runs along its spine); {MAP_HINT}")
    left.normalize()
    # Each pair is judged on its own: summing them would let a swapped pair cancel a good one and
    # hide a perpendicular axis. Every pair must run along local X; its sign is left to the side
    # check in _resolve (one part flipped against the others = an inverted part, caught there).
    for part in ("shoulder", "upperarm", "thigh"):
        ls, rs = ok(part, "L"), ok(part, "R")
        if ls and rs:
            d = _flat(sum((mw @ bones[n].head_local for n in ls), Vector()) / len(ls)
                      - sum((mw @ bones[n].head_local for n in rs), Vector()) / len(rs), up)
            if d.length > 1e-9 and abs(d.normalized().dot(left)) < 0.7:
                raise ValueError(f"{arm.name}: cannot tell the character's left from right (no validated feet, and "
                                 f"the {part} pair {ls[0]}/{rs[0]} runs across the armature's local X instead of "
                                 f"along it); {MAP_HINT}")
    return origin, left


def _resolve(arm, target=False):
    """Validated {(part, side): bone} and the spine chain of one rig. Raises ValueError (fail closed)
    on ambiguous ties, parallel spine chains and inverted left/right pairs."""
    cands, spine_all = _candidates(arm)
    used = set()

    def usable(name):  # constrained target bones would override the keys: never auto-map them
        return name not in used and not (target and _constrained(arm, name))
    parts = {}
    hips = _pick(arm, "hips", [c for c in cands.get(("hips", ""), []) if usable(c[0])], None)
    if hips:
        parts[("hips", "")] = hips
        used.add(hips)
    spine = _spine(arm, [n for n in spine_all if usable(n)], hips)
    used.update(spine)
    axis = []  # computed once, only when the rig has sided bones

    def lateral(name):  # > 0: character's left of the pelvis
        if not axis:
            axis.extend(_lateral(arm, cands, hips, spine, usable))
        return (arm.matrix_world @ arm.data.bones[name].head_local - axis[0]).dot(axis[1])

    def required(part, side):
        for a in ANCESTORS.get(part, ()):
            if a == "spine":
                if spine:
                    return set(spine)
            elif parts.get((a, side)) or parts.get((a, "")):
                return {parts.get((a, side)) or parts[(a, "")]}
        return None
    for part in ORDER:
        sided = {}
        for side in sorted({s for p, s in cands if p == part}):
            cs = [c for c in cands[(part, side)] if usable(c[0])]
            if side:
                ok = [c for c in cs if (lateral(c[0]) >= -SIDE_TOL if side == "L" else lateral(c[0]) <= SIDE_TOL)]
                sided[side] = (cs, ok)
                cs = ok
            anc = required(part, side)
            if anc:
                cs = [c for c in cs if anc & _ancestors(arm, c[0])]
            b = _pick(arm, _label(part, side), cs, anc)
            if b:
                parts[(part, side)] = b
                used.add(b)
        if all(s in sided and sided[s][0] and not sided[s][1] for s in ("L", "R")):
            raise ValueError(f"{arm.name}: {part} left/right inverted ({sided['L'][0][0][0]} sits on the "
                             f"character's right of the pelvis, {sided['R'][0][0][0]} on the left); {MAP_HINT}")
    return parts, spine


def _parts(arm, target=False):
    """{(part, side): bone}, plus the spine chain (hips -> neck order), validated."""
    return _resolve(arm, target)


def auto_map(src, tgt):
    sp, ss = _resolve(src)
    tp, ts = _resolve(tgt, target=True)
    m = {tb: sp[k] for k, tb in tp.items() if k in sp}
    for i, tb in enumerate(ts):  # spine chains of different lengths map proportionally
        if ss:
            m[tb] = ss[round(i * (len(ss) - 1) / max(1, len(ts) - 1))]
    # same normalized name (fingers, extras) maps directly. Every target bone the anatomical
    # recognizer knows (exact or numbered alias: forearm_l_01, neck_02, spine_04) is left to the
    # validated resolver above, so one it rejected (chain, side, constraint) never sneaks back here.
    sn, dup = {}, set()
    for b in sorted(src.data.bones, key=lambda b: not b.use_deform):  # deform wins a name clash
        k = _split(b.name)
        if k in sn and src.data.bones[sn[k]].use_deform == b.use_deform:
            dup.add(k)  # still ambiguous: don't guess
        sn.setdefault(k, b.name)
    for b in tgt.data.bones:
        k = _split(b.name)
        if b.name in m or _alias(k[0])[0] or _constrained(tgt, b.name):
            continue
        if k in sn and k not in dup:
            m[b.name] = sn[k]
    hips = tp.get(("hips", ""))
    return m, hips


def skeleton_fingerprint(arm):
    """SHA-256 (hex) of the rest skeleton: per bone name, parent, rest head/tail (armature space,
    6 decimals), deform, and whether its pose bone has constraints. Any such edit changes it."""
    def r(v):
        return [round(x, 6) + 0.0 for x in v]  # + 0.0 folds -0.0 into 0.0
    rows = [{"name": b.name, "parent": b.parent.name if b.parent else None, "head": r(b.head_local),
             "tail": r(b.tail_local), "deform": bool(b.use_deform), "constrained": _constrained(arm, b.name)}
            for b in sorted(arm.data.bones, key=lambda b: b.name)]
    blob = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


FP_KEYS = ("target_fingerprint", "source_fingerprint")
HEX64 = re.compile(r"[0-9a-f]{64}")


def _load_map(path, src, tgt):
    """Legacy {target: source} or {"map": {...}, "target_fingerprint": ..., "source_fingerprint": ...}.
    A fingerprint key that is present is checked whatever its value: null, a non-string, an empty or
    non-64-hex string, or a different skeleton's hash all fail closed. An absent key is not checked."""
    with open(bpy.path.abspath(path), encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"--map {path}: expected a JSON object")
    for key, arm in zip(FP_KEYS, (tgt, src)):
        if key not in data:
            continue
        want = data[key]
        if not isinstance(want, str) or not HEX64.fullmatch(want.lower()):
            raise ValueError(f"--map {path}: {key} is {json.dumps(want)}, not a 64-hex SHA-256; "
                             "re-save with --save-map")
        if want.lower() != skeleton_fingerprint(arm):
            raise ValueError(f"--map {path}: {key} does not match {arm.name}'s rest skeleton (bones, parents, "
                             "rest head/tail, deform or constraints changed since it was saved); "
                             "re-check with --show-map and re-save with --save-map")
    if "map" in data and not isinstance(data["map"], str):  # wrapped form ("map" as a bone name is legacy)
        if not isinstance(data["map"], dict):
            raise ValueError(f"--map {path}: \"map\" must be an object {{target_bone: source_bone}}")
        bmap = data["map"]
    else:
        bmap = {t: s for t, s in data.items() if t not in FP_KEYS}
    if not all(isinstance(s, str) and s for s in bmap.values()):
        raise ValueError(f"--map {path}: map must be {{target_bone: source_bone}} strings")
    return bmap


def _save_map(path, bmap, src, tgt):
    path = bpy.path.abspath(path)
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    doc = {"map": bmap, "target_fingerprint": skeleton_fingerprint(tgt),
           "source_fingerprint": skeleton_fingerprint(src)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    return path


def _rot(mat):
    return mat.to_3x3().normalized().to_quaternion()


def run(source=None, target=None, map="auto", frames=None, in_place=False, name=None, show_map=False,
        save_map=None, **_):
    bx.object_mode()
    if not source or not target:
        raise ValueError("--source and --target are required")
    src, tgt = bpy.data.objects[source], bpy.data.objects[target]
    if map == "auto":
        bmap, hips = auto_map(src, tgt)
    else:
        bmap = _load_map(map, src, tgt)
        hcands = sorted(_candidates(tgt)[0].get(("hips", ""), []), key=lambda c: len(tgt.data.bones[c[0]].parent_recursive))
        hips = next((b for b, _ in hcands if b in bmap), None)
    bmap = {t: s for t, s in bmap.items() if t in tgt.data.bones and s in src.data.bones}
    hips = hips if hips in bmap else None
    missing = sorted(_label(p, sd) for (p, sd), cs in _candidates(tgt)[0].items()
                     if p in KEY_PARTS and not any(c[0] in bmap for c in cs))
    saved = _save_map(save_map, bmap, src, tgt) if save_map else None
    if show_map:
        out = {"ok": True, "map": bmap, "hips": hips, "unmapped_key_parts": missing,
               "target_fingerprint": skeleton_fingerprint(tgt), "source_fingerprint": skeleton_fingerprint(src)}
        if saved:
            out["saved_map"] = saved
        return out
    if not bmap:
        raise ValueError(f"no bones mapped: {MAP_HINT}")
    act_src = src.animation_data.action if src.animation_data else None
    if frames:
        f0, f1 = int(frames[0]), int(frames[1])
    elif act_src:
        f0, f1 = (int(round(v)) for v in act_src.frame_range)
    else:
        raise ValueError("source has no action: pass --frames")
    tw_rot = _rot(tgt.matrix_world)
    order = sorted(tgt.data.bones, key=lambda b: len(b.parent_recursive))  # parents first
    rest_rel = {b.name: (b.parent.matrix_local.inverted() @ b.matrix_local if b.parent else b.matrix_local.copy())
                for b in order}
    t_rest_w = {b: _rot(tgt.matrix_world @ tgt.data.bones[b].matrix_local) for b in bmap}
    sc = bpy.context.scene
    sc.frame_set(f0)
    s_rest_w = {s: _rot(src.matrix_world @ src.data.bones[s].matrix_local) for s in bmap.values()}
    ratio = 1.0
    if hips:
        sh = (src.matrix_world @ src.data.bones[bmap[hips]].head_local).z
        th = (tgt.matrix_world @ tgt.data.bones[hips].head_local).z
        ratio = th / sh if abs(sh) > 1e-6 else 1.0
        s_hips_rest = src.matrix_world @ src.data.bones[bmap[hips]].head_local
        t_hips_rest = tgt.matrix_world @ tgt.data.bones[hips].head_local
    keys = {b: [] for b in bmap}
    locs = []
    err = 0.0
    for f in range(f0, f1 + 1):
        sc.frame_set(f)
        pose = {}
        for b in order:
            M_parent = pose.get(b.parent.name, Matrix.Identity(4)) if b.parent else Matrix.Identity(4)
            base = M_parent @ rest_rel[b.name]
            if b.name not in bmap:
                pose[b.name] = base
                continue
            s = bmap[b.name]
            sw = _rot(src.matrix_world @ src.pose.bones[s].matrix)
            dw = sw @ s_rest_w[s].inverted() @ t_rest_w[b.name]  # source's change from rest, on our rest
            da = tw_rot.inverted() @ dw
            lq = _rot(base).inverted() @ da
            prev = keys[b.name][-1][1] if keys[b.name] else None
            if prev is not None and lq.dot(prev) < 0:
                lq.negate()  # keep quaternions continuous for linear interpolation
            loc = Vector()
            if b.name == hips and not in_place:
                hs = src.matrix_world @ src.pose.bones[s].head
                want_w = t_hips_rest + (hs - s_hips_rest) * ratio
                want_a = tgt.matrix_world.inverted() @ want_w
                loc = base.to_3x3().inverted() @ (want_a - base.translation)
                locs.append((f, loc.copy()))
            pose[b.name] = base @ Matrix.Translation(loc) @ lq.to_matrix().to_4x4()
            keys[b.name].append((f, lq))
            got = tw_rot @ _rot(pose[b.name])
            a = (got @ t_rest_w[b.name].inverted()).rotation_difference(sw @ s_rest_w[s].inverted()).angle
            err = max(err, math.degrees(min(a, 2 * math.pi - a)))  # q and -q are the same rotation
    name = name or (act_src.name if act_src else "Retarget")
    act = bpy.data.actions.new(f"{tgt.name}|{name}")
    act.use_fake_user = True
    tgt.animation_data_create()
    tgt.animation_data.action = act
    slot = tgt.animation_data.action_slot or act.slots.new(id_type="OBJECT", name=tgt.name)
    tgt.animation_data.action_slot = slot
    cb = anim_utils.action_ensure_channelbag_for_slot(act, slot)

    def write(path, idx, group, pts):
        fc = cb.fcurves.ensure(path, index=idx, group_name=group)
        fc.keyframe_points.add(len(pts))
        fc.keyframe_points.foreach_set("co", [v for p in pts for v in p])
        fc.keyframe_points.foreach_set("interpolation", [bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items["LINEAR"].value] * len(pts))
        fc.update()
    for b, ks in keys.items():
        tgt.pose.bones[b].rotation_mode = "QUATERNION"
        for i in range(4):
            write(f'pose.bones["{b}"].rotation_quaternion', i, b, [(f, q[i]) for f, q in ks])
    if locs:
        for i in range(3):
            write(f'pose.bones["{hips}"].location', i, hips, [(f, v[i]) for f, v in locs])
    sc.frame_set(f0)
    out = {"ok": True, "action": act.name, "frames": [f0, f1], "mapped": len(bmap), "hips": hips,
           "hips_scale": round(ratio, 4), "unmapped_key_parts": missing, "max_error_deg": round(err, 3)}
    if saved:
        out["saved_map"] = saved
    return out


if __name__ == "__main__":
    p = bx.parser(__doc__)
    p.add_argument("--source", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--map", default="auto", help="auto, or JSON {target_bone: source_bone} / a --save-map file")
    p.add_argument("--frames", type=int, nargs=2, default=None)
    p.add_argument("--in-place", action="store_true", help="no hips translation")
    p.add_argument("--name", default=None)
    p.add_argument("--show-map", action="store_true")
    p.add_argument("--save-map", default=None, help="write the bone map + rest-skeleton fingerprints (JSON)")
    p.add_argument("--save", default=None)
    bx.cli(run, p)
