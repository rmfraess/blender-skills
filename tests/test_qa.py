import os

import bmesh
import bpy
import fixtures as fx
import numpy as np
from mathutils import Matrix, Vector
from run_all import TMP, requires_gpu, skill_module


def _qa():
    return skill_module("blender-asset-qa", "qa_check")


def test_clean_cube_passes():
    c = fx.cube("SM_Box", location=(0, 0, 1))
    fx.unwrap(c)
    c.data.materials.append(bpy.data.materials.new("M_Box"))
    r = _qa().run(objects=["SM_Box"])
    assert r["pass"], r
    assert r["objects"]["SM_Box"]["tris"] == 12 and r["ground_z"] == 0


def test_detects_zfighting_between_objects_and_within_mesh():
    fx.zfight_pair()
    r = _qa().run(objects=["ZF_A", "ZF_B"], uv=False)
    assert any("ZF_A<->ZF_B" in z["where"] for z in r["zfighting"]), r["zfighting"]
    r = _qa().run(objects=["ZF_Self"], uv=False)
    assert any(z["where"] == "ZF_Self" for z in r["zfighting"]), r
    assert not r["pass"]


def test_slightly_offset_coplanar_is_zfighting_but_far_is_not():
    fx.plane("P1")
    fx.plane("P2", location=(0.3, 0, 0.0004))
    fx.plane("P3", location=(0, 0, 0.05))
    r = _qa().run(objects=["P1", "P2"], uv=False)
    assert r["zfighting"], r
    r = _qa().run(objects=["P1", "P3"], uv=False)
    assert not r["zfighting"], r


def test_detects_floating_parts_and_objects():
    fx.detached_part()
    r = _qa().run(objects=["Body", "Floater"], uv=False)
    objs = sorted(f["object"] for f in r["floating"])
    assert objs == ["Body", "Floater"], r["floating"]


def test_touching_parts_are_not_floating():
    fx.cube("Base", size=2, location=(0, 0, 1))
    fx.cube("Top", size=1, location=(0, 0, 2.5))   # rests exactly on Base
    fx.cube("Pierce", size=0.5, location=(1, 0, 1))  # intersects Base
    r = _qa().run(objects=["Base", "Top", "Pierce"], uv=False)
    assert not r["floating"], r["floating"]


def test_enclosed_part_is_not_floating():
    fx.uv_sphere("Head", radius=1, location=(0, 0, 1))
    fx.uv_sphere("Eye", radius=0.2, location=(0, -0.6, 1.2))
    r = _qa().run(objects=["Head", "Eye"], uv=False)
    assert not r["floating"] and r["enclosed"], r


def test_detects_inverted_and_inconsistent_normals_and_back_to_back():
    c = fx.cube("Inv", location=(0, 0, 1))
    bm = bmesh.new()
    bm.from_mesh(c.data)
    bmesh.ops.reverse_faces(bm, faces=bm.faces[:])
    bm.to_mesh(c.data)
    bm.free()
    r = _qa().run(objects=["Inv"], uv=False)
    assert r["objects"]["Inv"]["inside_out_islands"] == 1
    d = fx.cube("Inc", location=(4, 0, 1))
    bm = bmesh.new()
    bm.from_mesh(d.data)
    bmesh.ops.reverse_faces(bm, faces=bm.faces[:1])
    bm.to_mesh(d.data)
    bm.free()
    r = _qa().run(objects=["Inc"], uv=False)
    assert r["objects"]["Inc"]["inconsistent_normals_edges"] == 4
    fx.cube("BB1", size=1, location=(10, 0, 0.5))
    fx.cube("BB2", size=1, location=(11, 0, 0.5))
    r = _qa().run(objects=["BB1", "BB2"], uv=False)
    assert r["back_to_back"] and not r["zfighting"], r


def test_small_part_far_from_origin_is_not_inside_out():
    # 3 mm joint spheres ~2.4 m out: origin-based float32 volume used to come out negative
    for k in range(12):
        fx.uv_sphere(f"Joint{k}", radius=0.003, segs=5, rings=4, location=(2.37 + 0.011 * k, 0.81, 0.97))
    r = _qa().run(objects=[f"Joint{k}" for k in range(12)], uv=False)
    assert sum(o["inside_out_islands"] for o in r["objects"].values()) == 0, r["objects"]


def test_stacked_uvs_are_overlap_and_stay_cheap():
    import time
    ob = fx.plane("Grid")
    bm = bmesh.new()
    bm.from_mesh(ob.data)
    bmesh.ops.subdivide_edges(bm, edges=bm.edges[:], cuts=59, use_grid_fill=True)   # 3600 quads
    bm.to_mesh(ob.data)
    bm.free()
    lay = ob.data.uv_layers.new(name="UVMap")   # per-face "reset" UVs: every quad covers 0-1
    for p in ob.data.polygons:
        for i, li in enumerate(p.loop_indices):
            lay.data[li].uv = ((0, 0), (1, 0), (1, 1), (0, 1))[i]
    t = time.time()
    m = _qa().run(objects=["Grid"])["objects"]["Grid"]
    assert m["uv_overlap_pct"] == 100.0 and m["uv_coverage_pct"] == 100.0, m
    assert time.time() - t < 60, time.time() - t


def test_roblox_profile_flags_open_mesh_and_ngons():
    p = fx.plane("Flat")
    r = _qa().run(objects=["Flat"], profile="roblox", uv=False)
    assert r["objects"]["Flat"]["boundary_edges"] == 4
    assert any("watertight" in error for error in r["errors"])
    assert p


def test_incomplete_qa_and_extra_roblox_uv_sets_fail_review():
    c = fx.unwrap(fx.cube("SM_Box", location=(0, 0, 1)))
    c.data.materials.append(bpy.data.materials.new("M_Box"))
    r = _qa().run(objects=[c.name], max_tris=1)
    assert r["ok"] and not r["pass"] and not r["errors"] and "zfighting" in r["skipped"], r
    c.data.uv_layers.new(name="Lightmap")
    r = _qa().run(objects=[c.name], profile="roblox")
    assert not r["pass"] and any("one UV set" in e for e in r["errors"]), r


def test_review_shots_renders_sheet():
    requires_gpu()
    fx.cube("SM_Box", location=(0, 0, 1))
    r = skill_module("blender-asset-qa", "review_shots").run(out=str(TMP / "qa.png"), res=128, mode="wire")
    assert os.path.getsize(r["sheet"]) > 1000 and len(r["views"]) == 4
    assert "QA_Cam" not in bpy.data.objects and len(bpy.data.objects) == 1
    rs = skill_module("blender-asset-qa", "review_shots")
    assert rs.run(out=str(TMP / "qa3.png"), res=64, views=["front", "right", "top"])["layout"] == "3x1"
    r = rs.run(out=str(TMP / "qa5.png"), res=64, views=["front", "right", "back", "left", "top"])
    assert r["layout"] == "3x2", r
    im = bpy.data.images.load(r["sheet"])
    px = im.pixels[:]
    bpy.data.images.remove(im)
    corner = px[(64 * 3 - 1) * 4:(64 * 3 - 1) * 4 + 3]  # bottom-right cell is the unused one
    assert max(corner) < 0.99, corner  # background, not white


def test_review_shots_wire_stays_near_skinny_triangles():
    from unittest import mock

    def wedge(bm):
        a, b, c, d = [bm.verts.new(p) for p in ((-1, 0, 0), (1, 0, 0), (0, 0.001, 0), (0, 0, 1))]
        for face in ((a, c, b), (a, b, d), (b, c, d), (c, a, d)):
            bm.faces.new(face)

    source = fx.mesh_object("Wedge", wedge)

    def measure_wire(**_):
        wire, = (o for o in bpy.context.scene.objects if o.type == "MESH" and o != source)
        mesh = wire.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        thickness = wire.modifiers[-1].thickness
        gap = max((v.co - source.closest_point_on_mesh(v.co)[1]).length for v in mesh.vertices)
        assert 0 < gap <= thickness, gap / thickness
        return {"CANCELLED"}

    # Inspect the temporary geometry at render time without requiring a GPU.
    rs = skill_module("blender-asset-qa", "review_shots")
    with mock.patch.object(bpy.ops, "render") as render:
        render.render.side_effect = measure_wire
        try:
            rs.run(objects=[source.name], mode="wire", views=["front"], out=str(TMP / "wedge.png"))
        except RuntimeError as err:
            assert "review render failed" in str(err)
        render.render.assert_called_once()


def test_review_wire_thickness_accounts_for_parent_scale_and_restores_state():
    from unittest import mock
    ob = fx.cube("Scaled")
    parent = bpy.data.objects.new("Parent", None)
    bpy.context.scene.collection.objects.link(parent)
    ob.parent = parent
    ob.scale = (5, 2, 1)
    parent.scale = (4, 4, 4)
    parent.hide_render = True
    mesh, color = ob.data, tuple(ob.color)
    review = skill_module("blender-asset-qa", "review_shots")
    expected = review._bounds([ob])[1] * 0.006

    def measure(**_):
        wire, = (o for o in bpy.context.scene.objects if o.type == "MESH" and o != ob)
        assert abs(20 * wire.modifiers[-1].thickness - expected) < 1e-6
        return {"CANCELLED"}

    with mock.patch.object(bpy.ops, "render") as op:
        op.render.side_effect = measure
        for _ in range(2):
            try:
                review.run(objects=[ob.name], mode="wire", views=["right"], out=str(TMP / "scaled.png"))
            except RuntimeError as err:
                assert "review render failed" in str(err)
            else:
                raise AssertionError("cancelled render returned success")
            assert tuple(ob.color) == color and ob.data == mesh and not ob.modifiers
            assert parent.hide_render and len(bpy.context.scene.objects) == 2
            assert not bpy.data.cameras
        assert op.render.call_count == 2


def test_reviews_reject_partial_scope_and_unsafe_output():
    ob = fx.cube("Part")
    helper = bpy.data.objects.new("Pivot", None)
    bpy.context.scene.collection.objects.link(helper)
    review = skill_module("blender-asset-qa", "review_shots")
    for fn, kwargs in [(_qa().run, {"objects": [ob.name, helper.name]}),
                       (_qa().run, {"objects": [ob.name], "eps": float("nan")}),
                       (review.run, {"objects": [ob.name, helper.name]}),
                       (review.run, {"objects": [ob.name], "out": str(TMP / "source.blend")})]:
        try:
            fn(**kwargs)
        except ValueError:
            continue
        raise AssertionError(kwargs)


def test_material_and_texture_delivery_checks():
    ob = fx.unwrap(fx.cube("Crate"))
    good, bad = bpy.data.materials.new("M_Good"), bpy.data.materials.new("M_Bad")
    ob.data.materials.append(good)
    ob.data.materials.append(bad)
    ob.data.materials.append(None)  # unused empty slot
    for p in ob.data.polygons:
        p.material_index = 0 if p.index < 3 else 1
    nt = bad.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    rough = nt.nodes.new("ShaderNodeTexImage")
    rough.image = bpy.data.images.new("T_Crate_R", 8, 8)  # generated image, default sRGB
    nt.links.new(rough.outputs["Color"], bsdf.inputs["Roughness"])
    nrm, nmap = nt.nodes.new("ShaderNodeTexImage"), nt.nodes.new("ShaderNodeNormalMap")
    nrm.image = bpy.data.images.load(__file__)  # any existing file, then point it at a missing one
    nrm.image.filepath = "//textures/T_Crate_N_missing.png"
    nrm.image.colorspace_settings.is_data = True
    nt.links.new(nrm.outputs["Color"], nmap.inputs["Color"])
    nt.links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])
    qa = skill_module("blender-asset-qa", "qa_check")
    r = qa.run(objects=["Crate"])
    errs, warns = " | ".join(r["errors"]), " | ".join(r["warnings"])
    assert "T_Crate_R feeds ['Roughness'] but is sRGB" in errs, errs
    assert "missing texture file" in errs and "unused material slot" in warns, (errs, warns)
    rough.image.colorspace_settings.is_data = True
    nt.nodes.remove(nrm)
    ob.data.materials.pop(index=2)
    r = qa.run(objects=["Crate"])
    assert not any("M_" in e or "slot" in e for e in r["errors"] + r["warnings"]), r
    ob.data.polygons[0].material_index = 1
    ob.data.materials[1] = None
    r = qa.run(objects=["Crate"])
    assert any("empty/missing material slot" in e for e in r["errors"]), r["errors"]


def test_mirrored_object_is_not_inside_out_and_empty_mesh_is_flagged():
    c = fx.cube("Mirror", location=(0, 0, 1))
    c.scale = (-1, 1, 1)
    r = _qa().run(objects=["Mirror"], uv=False)
    assert r["objects"]["Mirror"]["inside_out_islands"] == 0, r
    assert any("negative scale" in e for e in r["errors"]), r
    fx.mesh_object("Hollow", lambda bm: None)
    r = _qa().run(objects=["Hollow"], uv=False)
    assert r["errors"] == ["Hollow: mesh has no faces"], r


def test_review_shots_material_mode_shows_image_textures():
    requires_gpu()
    ob = fx.unwrap(fx.cube("SM_Box", location=(0, 0, 0)))
    img = bpy.data.images.new("Green", 8, 8)
    img.generated_color = (0, 1, 0, 1)
    mat = bpy.data.materials.new("M_Tex")  # viewport color stays default grey: only the texture is green
    tex = mat.node_tree.nodes.new("ShaderNodeTexImage")
    tex.image = img
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    mat.node_tree.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    ob.data.materials.append(mat)
    r = skill_module("blender-asset-qa", "review_shots").run(out=str(TMP / "qa_tex.png"), res=64, mode="material",
                                                             views=["three_quarter"])
    im = bpy.data.images.load(r["sheet"])
    px = np.array(im.pixels[:]).reshape(-1, 4)
    bpy.data.images.remove(im)
    green = int(((px[:, 1] > px[:, 0] + 0.2) & (px[:, 1] > px[:, 2] + 0.2)).sum())
    assert green > 300, f"texture colour not shown ({green} green pixels)"


# ---- contact between parts: every layout must read the same wherever the asset stands ----
_SPIN = Matrix.Rotation(0.7, 4, Vector((1, 2, 3)).normalized())
_POSES = {"built": Matrix(), "moved 50 m": Matrix.Translation(Vector((2, -1, 2)) * 50 / 3), "rotated": _SPIN,
          "mirrored": Matrix.Scale(-1, 4, Vector((1, 0, 0)))}


def _box(name, size, center):
    def build(bm):
        bmesh.ops.create_cube(bm, size=1, matrix=Matrix.Translation(center) @ Matrix.Diagonal((*size, 1)))
    return fx.mesh_object(name, build)


def _faces(name, *faces):
    def build(bm):
        for face in faces:
            bm.faces.new([bm.verts.new(p) for p in face])
    ob = fx.mesh_object(name, build)
    ob.data.materials.append(bpy.data.materials.new("M_" + name))
    return ob


def _contact(names, floating=(), enclosed=(), near=None, gap=None, **options):
    """Check one layout in every pose. `near` maps part pairs to gaps, `gap` is the floating distance."""
    placed = {n: bpy.data.objects[n].matrix_world.copy() for n in names}
    results = {}
    for pose, move in _POSES.items():
        for name, matrix in placed.items():
            bpy.data.objects[name].matrix_world = move @ matrix
        r = results[pose] = _qa().run(objects=names, uv=False, **options)
        assert sorted(f["object"] for f in r["floating"]) == sorted(floating), (pose, r["floating"])
        assert sorted(e["object"] for e in r["enclosed"]) == sorted(enclosed), (pose, r["enclosed"])
        assert all({"object", "island_verts", "center"} <= set(rec) for rec in r["floating"] + r["enclosed"])
        if gap is not None:
            assert all(abs(f["gap"] - gap) < 2e-5 for f in r["floating"]), (pose, r["floating"])
        if near is not None:
            found = {tuple(sorted((c["a"], c["b"]))): c["gap"] for c in r["near_contact"]}
            assert found.keys() == near.keys() and len(found) == len(r["near_contact"]), (pose, r["near_contact"])
            assert all(abs(found[k] - near[k]) < 2e-5 for k in near), (pose, found)
            assert sum("near contact" in w for w in r["warnings"]) == bool(near), r["warnings"]
        assert not any("near contact" in e for e in r["errors"]) and not r["skipped"], (pose, r)
    for name, matrix in placed.items():
        bpy.data.objects[name].matrix_world = matrix
    return results["built"]


def _rejects(**options):
    try:
        _qa().run(uv=False, **options)
    except ValueError as err:
        return str(err)
    raise AssertionError(f"accepted {options}")


def test_contact_attached_and_touching_parts():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    _box("Pierced", (0.2, 0.2, 0.2), (0.55, 0, 0.5))
    _box("Resting", (0.2, 0.2, 0.2), (0, 0, 1.1))
    _contact(["Body", "Pierced", "Resting"], near={})


def test_contact_far_part_reports_gap_and_neighbour():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    _box("Handle", (0.2, 0.2, 0.2), (0.65, 0, 0.5))
    r = _contact(["Body", "Handle"], floating=["Handle"], near={}, gap=0.05)
    assert r["floating"][0]["nearest"] == "Body", r["floating"]


def test_contact_parts_floating_together_are_one_finding():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    _box("Handle", (0.2, 0.2, 0.2), (0.65, 0, 0.5))
    _box("Bolt", (0.1, 0.1, 0.1), (0.8, 0, 0.5))   # touches the handle only
    r = _contact(["Body", "Handle", "Bolt"], floating=["Handle", "Bolt"], near={}, gap=0.05)
    message, = (e for e in r["errors"] if "floating" in e)
    assert all(word in message for word in ("Handle", "Bolt", "0.05", "Body")), message
    r = _qa().run(objects=["Body", "Handle", "Bolt"], uv=False, profile="game", tol=0.06)
    assert not r["floating"], r["floating"]


def test_contact_long_member_lists_are_capped_but_counted():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    for i in range(12):
        _box(f"Link{i:02}", (0.1, 0.1, 0.1), (0.6 + 0.1 * i, 0, 0.5))
    r = _qa().run(objects=["Body"] + [f"Link{i:02}" for i in range(12)], uv=False)
    message, = (e for e in r["errors"] if "floating" in e)
    assert len(r["floating"]) == 12 and "12 parts" in message and "Link11" not in message, message


def test_contact_hairline_gap_is_named():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    _box("Handle", (0.2, 0.2, 0.2), (0.6015, 0, 0.5))
    _contact(["Body", "Handle"], near={("Body", "Handle"): 0.0015})


def test_contact_near_limits_follow_tolerance_and_part_size():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    knob = _box("Knob", (0.2, 0.2, 0.2), (0, 0, 0.5))   # 2% of its diagonal is 6.9 mm
    for gap, tol, floats, near in ((0.00005, 0.002, 0, 0), (0.006, 0.002, 1, 1), (0.008, 0.002, 1, 0),
                                   (0.0005, 0.02, 0, 0), (0.0015, 0.02, 0, 1), (0.015, 0.02, 0, 1)):
        knob.location.x = 0.6 + gap
        r = _qa().run(objects=["Body", "Knob"], uv=False, tol=tol)
        assert (len(r["floating"]), len(r["near_contact"])) == (floats, near), (gap, tol, r)


def test_contact_side_gap_is_named_when_a_third_part_joins_both():
    _box("Board", (1, 1, 0.1), (0, 0, -0.05))
    _box("Cup", (0.1, 0.1, 0.1), (0, 0, 0.05))
    _box("Handle", (0.04, 0.02, 0.06), (0.0715, 0, 0.03))
    _contact(["Board", "Cup", "Handle"], near={("Cup", "Handle"): 0.0015})


def test_contact_part_in_closed_head_is_enclosed_and_not_near():
    fx.uv_sphere("Head", radius=1)
    fx.uv_sphere("Eye", radius=0.2, location=(0, -0.6, 0.2))
    fx.uv_sphere("Pupil", radius=0.05, location=(0, -0.4, 0.2))   # touches the eye
    _contact(["Head", "Eye", "Pupil"], enclosed=["Eye", "Pupil"], near={})
    _box("Case", (1, 1, 1), (5, 0, 0))
    _box("Core", (0.99, 0.99, 0.99), (5, 0, 0))   # 5 mm inside every wall
    _contact(["Case", "Core"], enclosed=["Core"], near={})


def test_contact_part_in_open_shell_is_floating():
    head = fx.uv_sphere("Head", radius=1)
    fx.uv_sphere("Eye", radius=0.2, location=(0, -0.6, 0.2))
    bm = bmesh.new()
    bm.from_mesh(head.data)
    bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.calc_center_median().z < -0.5], context="FACES")
    bm.to_mesh(head.data)
    bm.free()
    _contact(["Head", "Eye"], floating=["Eye"], near={})


def test_contact_boots_need_an_exemption():
    for side, x in (("L", -0.2), ("R", 0.2)):
        _box(f"Boot{side}", (0.1, 0.3, 0.3), (x, 0, 0.17))
        _box(f"Sole{side}", (0.1, 0.3, 0.02), (x, 0, 0.01))
    names = ["BootL", "SoleL", "BootR", "SoleR"]
    _contact(names, floating=["BootR", "SoleR"], near={}, gap=0.3)
    r = _contact(names, near={}, allow_floating=["BootR"])
    assert sorted(e["object"] for e in r["exempted"]) == ["BootR", "SoleR"], r["exempted"]
    assert any("allowed to float" in w and "BootR" in w and "SoleR" in w for w in r["warnings"]), r["warnings"]
    r = _qa().run(objects=names, uv=False, allow_floating="BootL")   # the body itself: nothing to exempt
    assert len(r["floating"]) == 2 and not r["exempted"], r
    assert any("no effect" in w and "BootL" in w for w in r["warnings"]), r["warnings"]


def test_contact_exemption_by_point_and_bad_exemptions():
    def build(bm):
        for size, x in ((1, 0), (0.2, 1), (0.2, 2)):
            bmesh.ops.create_cube(bm, size=size, matrix=Matrix.Translation((x, 0, 0)))
    fx.mesh_object("Set", build)
    fx.cube("Elsewhere", location=(9, 9, 9))
    for allow in (["Set@1.1,0,0"], [("Set", (1.1, 0, 0))]):
        r = _qa().run(objects=["Set"], uv=False, allow_floating=allow)
        assert [f["center"][0] for f in r["floating"]] == [2] and [e["center"][0] for e in r["exempted"]] == [1], r
    f, = r["floating"]   # the reported point can be passed back
    r = _qa().run(objects=["Set"], uv=False, allow_floating=["Set@1.1,0,0", ("Set", f["point"])])
    assert not r["floating"] and len(r["exempted"]) == 2, r
    for bad in ("Missing", "Elsewhere", "Set@1.5,0,0", "Set@1,2", "Set@a,b,c", "Set@nan,0,0"):
        assert bad in _rejects(objects=["Set"], allow_floating=[bad]), bad


def test_contact_crossed_cards_are_measured_between_edges():
    # closest points are 290 mm from any corner
    _faces("Along", [(-0.3, -0.005, 0), (0.3, -0.005, 0), (0.3, 0.005, 0), (-0.3, 0.005, 0)])
    _faces("Across", [(-0.005, -0.3, 0.0015), (0.005, -0.3, 0.0015), (0.005, 0.3, 0.0015), (-0.005, 0.3, 0.0015)])
    r = _contact(["Along", "Across"], near={("Across", "Along"): 0.0015})
    assert not r["errors"], r["errors"]


def test_contact_hair_cards_rooted_in_a_head():
    fx.uv_sphere("Head", radius=0.1, segs=64, rings=32)

    def cards(bm):
        for i in range(100):
            z = 1 - (i + 0.5) / 100
            turn = i * 2.39996
            out = Vector(((1 - z * z) ** 0.5 * np.cos(turn), (1 - z * z) ** 0.5 * np.sin(turn), z))
            side = out.orthogonal().normalized() * 0.003
            bm.faces.new([bm.verts.new(p) for p in (out * 0.095 - side, out * 0.095 + side,
                                                    out * 0.3 + side, out * 0.3 - side)])
    fx.mesh_object("Hair", cards)
    r = _contact(["Head", "Hair"])
    assert r["objects"]["Hair"]["islands"] == 100
    assert not any("Head" in (c["a"], c["b"]) for c in r["near_contact"]), r["near_contact"][:3]


def test_contact_decal_clearance():
    _box("Wall", (2, 0.2, 2), (0, 0, 1)).data.materials.append(bpy.data.materials.new("M_Wall"))
    decal = _faces("Decal", [(-0.15, -0.101, 0.85), (0.15, -0.101, 0.85), (0.15, -0.101, 1.15), (-0.15, -0.101, 1.15)])
    r = _contact(["Wall", "Decal"], near={("Decal", "Wall"): 0.001}, eps=0.0005)
    assert not r["errors"], r["errors"]
    decal.location.y = -0.002
    bpy.context.view_layer.update()
    r = _contact(["Wall", "Decal"], floating=["Decal"], near={("Decal", "Wall"): 0.003}, gap=0.003)
    assert len(r["errors"]) == 1 and "floating" in r["errors"][0], r["errors"]


def test_contact_islands_inside_one_object():
    def pair(gap):
        def build(bm):
            bmesh.ops.create_cube(bm, size=1)
            bmesh.ops.create_cube(bm, size=0.2, matrix=Matrix.Translation((0.6 + gap, 0, 0)))
        return build
    fx.mesh_object("Close", pair(0.0015))
    _contact(["Close"], near={("Close", "Close"): 0.0015})
    fx.mesh_object("Apart", pair(0.05))
    r = _contact(["Apart"], floating=["Apart"], near={}, gap=0.05)
    assert r["floating"][0]["island_verts"] == 8 and r["floating"][0]["nearest"] == "Apart", r["floating"]


def test_contact_budget_exhaustion_is_not_a_pass():
    mat = bpy.data.materials.new("M_Box")
    names = [f"Row{i}" for i in range(6)]
    for i, name in enumerate(names):
        _box(name, (0.1, 0.1, 0.1), (0.1 * i, 0, 0.05)).data.materials.append(mat)
    assert _qa().run(objects=names, uv=False)["pass"]
    for budget in (1, 40):
        r = _qa().run(objects=names, uv=False, max_pairs=budget)
        assert not r["pass"] and not r["errors"] and {"floating", "near_contact"} <= set(r["skipped"]), r
        assert not r["floating"] and not r["near_contact"] and any("max_pairs" in w for w in r["warnings"]), r


def test_contact_budget_covers_the_nearest_part_and_enclosure_searches():
    _box("Body", (1, 1, 1), (0, 0, 0.5))
    _box("Other", (1, 1, 1), (3, 0, 0.5))
    r = _qa().run(objects=["Body", "Other"], uv=False, max_pairs=6)
    f, = r["floating"]
    assert not r["pass"] and r["skipped"] == ["floating"] and f["gap"] is None and f["nearest"] is None, r

    def nest(bm):
        for i in range(60):
            bmesh.ops.create_cube(bm, size=1 + 0.1 * i)
    fx.mesh_object("Nest", nest)
    r = _qa().run(objects=["Nest"], uv=False)
    assert len(r["enclosed"]) == 59 and not r["floating"] and not r["skipped"], r
    # enough to compare the parts with each other, not to find out which lie inside which
    r = _qa().run(objects=["Nest"], uv=False, max_pairs=40000)
    assert not r["pass"] and r["skipped"] == ["floating"] and not r["floating"] and not r["enclosed"], r
    assert any("max_pairs" in w and "enclosed" in w for w in r["warnings"]), r["warnings"]


def test_contact_lists_the_smallest_of_very_many_near_contacts():
    _faces("Stack", *[[(0, 0, 4e-5 * i), (1, 0, 4e-5 * i), (0, 1, 4e-5 * i)] for i in range(200)])
    r = _qa().run(objects=["Stack"], uv=False, eps=0.0, tol=1e-6)
    gaps = [c["gap"] for c in r["near_contact"]]
    assert len(gaps) == 10000 and gaps == sorted(gaps) and abs(gaps[0] - 4e-5) < 1e-8, (len(gaps), gaps[:3])
    assert any("19900 pair(s)" in w and "10000" in w for w in r["warnings"]), r["warnings"]


def test_contact_body_is_the_largest_part_whatever_the_order():
    _box("Inner", (99.994,) * 3, (0, 0, 0))
    _box("Outer", (100,) * 3, (0, 0, 0))   # 3 mm around the inner one
    for names in (["Inner", "Outer"], ["Outer", "Inner"]):
        _contact(names, enclosed=["Inner"], near={})
    bpy.data.objects["Outer"].location.x = 150
    for names in (["Inner", "Outer"], ["Outer", "Inner"]):
        r = _qa().run(objects=names, uv=False, allow_floating=["Outer"])
        assert [f["object"] for f in r["floating"]] == ["Inner"] and not r["exempted"] and not r["pass"], r
    # small differences count as well 50 m from the origin, placed by the object or in the mesh
    for in_mesh, in_object in ((0, 0), (0, 50), (50, 0)):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        x = in_mesh
        _faces("Less", [(x, 0, 0), (x, 0.01, 0), (x, 0, 0.01)])
        _faces("More", [(x, 0.02, 0), (x, 0.03002, 0), (x, 0.02, 0.01002)])
        _box("Inner", (0.01998,) * 3, (x, 1, 0))
        _box("Outer", (0.02,) * 3, (x, 1, 0))
        for ob in bpy.data.objects:
            ob.location.x = in_object
        r = _qa().run(objects=["Less", "More"], uv=False, allow_floating=["More"])
        assert [f["object"] for f in r["floating"]] == ["Less"] and not r["exempted"] and not r["pass"], r
        r = _qa().run(objects=["Inner", "Outer"], uv=False, eps=0.0, tol=1e-6)
        assert [e["object"] for e in r["enclosed"]] == ["Inner"] and not r["floating"], (in_mesh, in_object, r)


def test_contact_body_of_two_equal_parts_does_not_depend_on_the_pose():
    parts = [_box(name, (0.1, 0.3, 0.3), (x, 0, 0.17)) for name, x in (("Left", -0.2), ("Right", 0.2))]
    for i in range(40):   # rounding makes either one the larger by a hair
        turn = Matrix.Translation((i % 2 * 30, 7, i)) @ Matrix.Rotation(0.37 * i, 4, Vector((1 + i % 3, 2, i % 5)))
        for ob in parts:
            ob.matrix_world = turn
        r = _qa().run(objects=["Left", "Right"], uv=False)
        assert [f["object"] for f in r["floating"]] == ["Right"], (i, r["floating"])


def test_contact_nearly_parallel_long_edges():
    _faces("Low", [(-5000, 0, 0), (5000, 0, 0), (0, 0, -1)])
    _faces("High", [(-5000, -0.004, 0.0015), (5000, 0.004, 0.0015), (0, 0, 1)])
    r = _qa().run(objects=["Low", "High"], uv=False)
    assert not r["floating"] and [c["gap"] for c in r["near_contact"]] == [0.0015], r
    _faces("Low1", [(-1, 0, 0), (1, 0, 0), (0, 0, -1)])
    _faces("High1", [(-1, -8e-7, 3e-7), (1, 8e-7, 3e-7), (0, 0, 1)])
    r = _qa().run(objects=["Low1", "High1"], uv=False, eps=0.0, tol=4e-7)
    assert not r["floating"] and [c["gap"] for c in r["near_contact"]] == [3e-7], r


def test_contact_nearest_part_wins_by_a_hair():
    def flag(name, x):
        return _faces(name, [(x, 0, 0), (x, 0.1, 0), (x, 0, 0.1)])
    flag("Flag", 0)
    flag("Far", 1.0000005)
    _faces("Wall", *[[(-1, y, -1), (-1, y + 2, -1), (-1, y + 2, 1), (-1, y, 1)] for y in (-5, -3, -1, 1, 3)])
    r = _qa().run(objects=["Flag", "Far", "Wall"], uv=False)
    assert {f["object"]: f["nearest"] for f in r["floating"]} == {"Flag": "Wall", "Far": "Flag"}, r["floating"]


def test_contact_reported_points_are_exact():
    _faces("Set", *[[(0, 0, z), (1, 0, z), (0, 1, z)] for z in (0, 0.000004, 0.1)])
    options = {"objects": ["Set"], "uv": False, "eps": 0.0, "tol": 0.000001}
    first, second = _qa().run(**options)["floating"]
    for allow in (("Set", first["point"]), "Set@" + ",".join(map(str, first["point"]))):
        r = _qa().run(**options, allow_floating=[allow])
        assert [f["point"] for f in r["floating"]] == [second["point"]] and len(r["exempted"]) == 1, (allow, r)


def test_contact_zero_tolerance_accepts_intersecting_parts_only():
    for scale in (1, 1e-4, 1e4):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _faces("A", [(0, 0, 0), (3 * scale, scale, 0), (3 * scale, 1.01 * scale, 0)])
        b = _faces("B", [(0, scale, 0), (2 * scale, -0.01 * scale, 0), (2 * scale, 0, 0)])
        r = _qa().run(objects=["A", "B"], uv=False, eps=0.0, tol=0.0)
        assert not r["floating"] and not r["near_contact"], (scale, r)
        b.location.z = 1e-6 * scale
        r = _qa().run(objects=["A", "B"], uv=False, eps=0.0, tol=0.0)
        assert len(r["floating"]) == len(r["near_contact"]) == 1, (scale, r)


def test_contact_loose_geometry_and_thousands_of_parts():
    import time

    def cards(bm):
        for i in range(3000):
            x, y = (i % 60) * 0.05, (i // 60) * 0.05
            bm.faces.new([bm.verts.new(p) for p in ((x, y, 0), (x + 0.02, y, 0), (x + 0.02, y, 0.04), (x, y, 0.04))])
        bmesh.ops.create_cube(bm, size=1, matrix=Matrix.Translation((1.5, 1.25, -0.5)) @ Matrix.Diagonal((4, 4, 1, 1)))
        bm.verts.new((1, 1, 0.5))
    fx.mesh_object("Field", cards)
    t = time.time()
    r = _qa().run(objects=["Field"], uv=False)
    assert [f["island_verts"] for f in r["floating"]] == [1] and not r["skipped"], r["floating"][:3]
    assert time.time() - t < 60, time.time() - t
