"""Mesh/asset QA: z-fighting, detached parts, normals, topology, transforms, UVs, weights, materials
(faces on empty slots, unused slots, missing texture files, data maps set to sRGB).

Pass the objects of ONE asset. They are checked together: parts that touch form groups, and every group
except the one holding the largest part is floating.
Usage:
  blender -b f.blend -P qa_check.py -- [--objects A B] [--profile game|render|print|roblox]
      [--eps 0.001] [--tol 0.002] [--no-modifiers] [--max-tris 300000] [--max-pairs 20000000]
      [--allow-floating Boot_R Set@1.2,0,0.5]
  MCP: import qa_check; print(qa_check.run(objects=["Chair"], profile="game"))
Returns {"pass": bool, "errors": [...], "warnings": [...], "objects": {name: metrics}}.
"""
import math
import os
import sys
from collections import Counter, defaultdict

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

sys.path.insert(0, os.path.dirname(__file__))
import _bpyx as bx  # noqa: E402

# check -> severity per profile ("e" error, "w" warning, None skip)
PROFILES = {
    #               zfight floating inverted inconsist nonmanif boundary degen dupes ngons scale uv  weights materials
    "game":   dict(zf="e", fl="e", inv="e", inc="e", nm="w", bd=None, dg="e", dup="w", ng="w", sc="e", uv="e", wt="e", mt="e"),
    "render": dict(zf="e", fl="e", inv="w", inc="w", nm=None, bd=None, dg="w", dup="w", ng=None, sc="w", uv="w", wt="w", mt="e"),
    "print":  dict(zf="e", fl="e", inv="e", inc="e", nm="e", bd="e", dg="e", dup="e", ng=None, sc="w", uv=None, wt=None, mt=None),
    "roblox": dict(zf="e", fl="e", inv="e", inc="e", nm="e", bd="e", dg="e", dup="w", ng="e", sc="e", uv="e", wt="e", mt="e"),
}
TRI_LIMIT = {"roblox": 20000}
MAX_PAIRS = 20_000_000   # box and triangle pairs the contact check may compare
NEAR_LISTED = 10000      # near contacts listed one by one (all are counted)


DATA_INPUTS = {"Roughness", "Metallic", "Normal", "Alpha", "Specular IOR Level", "Coat Weight", "Coat Roughness",
               "Transmission Weight", "Subsurface Weight", "Anisotropic", "Sheen Weight", "IOR"}
DATA_NODES = {"NORMAL_MAP", "BUMP", "DISPLACEMENT", "VECTOR_DISPLACEMENT"}


def _feeds(sock, depth=4):
    """(node type, input name) pairs a socket reaches through up to `depth` nodes."""
    out = set()
    for lk in sock.links:
        n = lk.to_node
        out.add((n.type, lk.to_socket.name))
        if depth and n.type not in DATA_NODES and n.type != "BSDF_PRINCIPLED":
            for o in n.outputs:
                out |= _feeds(o, depth - 1)
    return out


def _material_issues(ob):
    """[(severity_is_error, message)] for slots, faces and image textures."""
    me, slots, out = ob.data, ob.material_slots, []
    if not me.polygons:
        return out
    idx = [0] * len(me.polygons)
    me.polygons.foreach_get("material_index", idx)
    used = set(idx)
    bad = sorted(i for i in used if i >= len(slots) or slots[i].material is None)
    if bad or not slots:
        out.append((True, f"{ob.name}: faces use empty/missing material slot(s) {bad or [0]} (grey in engines)"))
    unused = [s.name or str(i) for i, s in enumerate(slots) if i not in used]
    if unused:
        out.append((False, f"{ob.name}: unused material slot(s) {unused} (extra draw calls in some exporters)"))
    for i in sorted(used):
        mat = slots[i].material if i < len(slots) else None
        if mat is None or not mat.node_tree:
            continue
        for n in mat.node_tree.nodes:
            if n.type != "TEX_IMAGE":
                continue
            img = n.image
            if img is None:
                if n.outputs["Color"].is_linked or n.outputs["Alpha"].is_linked:
                    out.append((False, f"{mat.name}: image node {n.name!r} has no image"))
                continue
            if img.source == "FILE" and not img.packed_file and not os.path.isfile(
                    bpy.path.abspath(img.filepath, library=img.library)):
                out.append((True, f"{mat.name}: missing texture file {img.filepath!r}"))
            reach = _feeds(n.outputs["Color"])
            data_use = sorted({s for t, s in reach if t == "BSDF_PRINCIPLED" and s in DATA_INPUTS}
                              | {t.lower() for t, _s in reach if t in DATA_NODES})
            if data_use and not img.colorspace_settings.is_data:
                out.append((True, f"{mat.name}: {img.name} feeds {data_use} but is {img.colorspace_settings.name} "
                                  "(must be Non-Color)"))
            if img.colorspace_settings.is_data and ("BSDF_PRINCIPLED", "Base Color") in reach:
                out.append((False, f"{mat.name}: {img.name} is Non-Color but drives Base Color (looks washed out)"))
    return out


def _mesh_world(ob, use_mods):
    """bmesh of the (evaluated) object in world space, and its vertices as stored, in object space."""
    bm = bmesh.new()
    if use_mods:
        dg = bpy.context.evaluated_depsgraph_get()
        bm.from_object(ob, dg)
    else:
        bm.from_mesh(ob.data)
    local = np.array([v.co[:] for v in bm.verts]).reshape(-1, 3)
    bm.transform(ob.matrix_world)
    if ob.matrix_world.determinant() < 0:  # mirrored: Blender (and exporters) flip winding back
        bmesh.ops.reverse_faces(bm, faces=bm.faces[:])
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    return bm, local


def _islands(bm):
    parent = list(range(len(bm.verts)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for e in bm.edges:
        a, b = find(e.verts[0].index), find(e.verts[1].index)
        if a != b:
            parent[a] = b
    roots = [find(i) for i in range(len(bm.verts))]
    remap = {r: n for n, r in enumerate(dict.fromkeys(roots))}
    return [remap[r] for r in roots]


def _point_in_tri(p, a, b, c, n):
    for u, v in ((a, b), (b, c), (c, a)):
        if (v - u).cross(p - u).dot(n) < -1e-9:
            return False
    return True


def _uv_stats(ob, bm_local):
    me = ob.data
    if not me.uv_layers:
        return {"uv_maps": 0}
    uv = bm_local.loops.layers.uv.active
    oob = total = zero = 0
    n = 128
    # coarse raster: a cell is used when its centre lies in a face, overlapped when in 2+ faces.
    # Fixed-size arrays: memory does not grow with faces stacked on the same cells.
    owner = np.full((n, n), -1, dtype=np.int64)
    over = np.zeros((n, n), dtype=bool)
    step = max(1, len(bm_local.faces) // 30000)  # sample huge meshes
    for f in list(bm_local.faces)[::step]:
        pts = [loop[uv].uv.copy() for loop in f.loops]
        for p in pts:
            total += 1
            if p.x < -1e-4 or p.y < -1e-4 or p.x > 1.0001 or p.y > 1.0001:
                oob += 1
        a2 = sum(pts[i].x * pts[(i + 1) % len(pts)].y - pts[(i + 1) % len(pts)].x * pts[i].y
                 for i in range(len(pts)))
        if abs(a2) < 1e-12:
            zero += 1
            continue
        xs, ys = [p.x for p in pts], [p.y for p in pts]
        x0, x1 = max(0, int(min(xs) * n)), min(n, int(max(xs) * n) + 1)
        y0, y1 = max(0, int(min(ys) * n)), min(n, int(max(ys) * n) + 1)
        if x0 >= x1 or y0 >= y1:
            continue
        cx, cy = np.meshgrid((np.arange(x0, x1) + .5) / n, (np.arange(y0, y1) + .5) / n, indexing="ij")
        inside = np.zeros(cx.shape, dtype=bool)
        for i in range(1, len(pts) - 1):   # fan triangles
            t = (pts[0], pts[i], pts[i + 1])
            d = [(t[(k + 1) % 3].x - t[k].x) * (cy - t[k].y) - (t[(k + 1) % 3].y - t[k].y) * (cx - t[k].x)
                 for k in range(3)]
            inside |= ((d[0] >= 0) & (d[1] >= 0) & (d[2] >= 0)) | ((d[0] <= 0) & (d[1] <= 0) & (d[2] <= 0))
        win, ov = owner[x0:x1, y0:y1], over[x0:x1, y0:y1]   # views
        ov |= inside & (win >= 0) & (win != f.index)
        win[inside & (win < 0)] = f.index
    used = int((owner >= 0).sum())
    overlap = int(over.sum())
    return {"uv_maps": len(me.uv_layers), "uv_oob_pct": round(100 * oob / max(total, 1), 2),
            "uv_zero_area_faces": zero, "uv_overlap_pct": round(100 * overlap / max(used, 1), 2),
            "uv_coverage_pct": round(100 * used / n / n, 1)}


# ---- contact between parts ---------------------------------------------------------------
# A box tree over all triangles (parts are subtrees) is walked in numpy batches. Triangles are measured
# exactly, edges included. Wire edges and loose vertices are triangles with repeated corners.
BATCH = 8192
TIE = 1 - 1e-12              # boxes that can only repeat the best distance, to within rounding, are not opened


class _OutOfPairs(Exception):
    pass


class _Budget:
    def __init__(self, pairs):
        self.left = pairs

    def spend(self, pairs):
        self.left -= pairs
        if self.left < 0:
            raise _OutOfPairs


def _dot(a, b):
    return np.einsum("...i,...i->...", a, b)


def _cross(a, b):
    (ax, ay, az), (bx_, by, bz) = np.moveaxis(a, -1, 0), np.moveaxis(b, -1, 0)
    return np.stack((ay * bz - az * by, az * bx_ - ax * bz, ax * by - ay * bx_), -1)


def _against_faces(x, dx, t, dt):
    """Corners and edges of triangles x against the faces t: squared distances (n, 6), points on x and on t."""
    nrm = _cross(dt[:, 0], dt[:, 1])
    nn = _dot(nrm, nrm)
    ok = nn > 1e-20 * _dot(dt, dt).max(1) ** 2      # slivers without a usable normal: their edges are enough
    nn = np.where(ok, nn, 1.0)
    h = _dot(x - t[:, :1], nrm[:, None])            # height of each corner times |nrm|
    h2 = np.roll(h, -1, 1)
    cut = h * h2 < 0
    at = x + dx * np.where(cut, h / np.where(cut, h - h2, 1.0), 0.0)[..., None]
    on_x = np.concatenate((x, at), 1)
    on_t = np.concatenate((x - (h / nn[:, None])[..., None] * nrm[:, None], at), 1)
    inside = ok[:, None] & np.concatenate((np.ones_like(cut), cut), 1)
    for i in range(3):
        inside &= _dot(_cross(dt[:, None, i], on_t - t[:, None, i]), nrm[:, None]) >= 0
    d2 = np.concatenate((h * h / nn[:, None], np.zeros_like(h)), 1)
    return np.where(inside, d2, np.inf), on_x, on_t


def _tri_gaps(p, q):
    """Distance between triangle pairs (n, 3, 3) and the closest point on each."""
    origin = p[:, :1]                                # rounding then depends on the size of the pair only
    p, q = p - origin, q - origin
    dp, dq = np.roll(p, -1, 1) - p, np.roll(q, -1, 1) - q
    a, u = np.repeat(p, 3, 1), np.repeat(dp, 3, 1)   # nine edge pairs
    b, v = np.tile(q, (1, 3, 1)), np.tile(dq, (1, 3, 1))
    w = a - b
    uu, vv, uv, uw, vw = _dot(u, u), _dot(v, v), _dot(u, v), _dot(u, w), _dot(v, w)
    # The cross product keeps the angle of nearly parallel edges, which uu * vv - uv * uv rounds away. For
    # parallel edges any start will do: the two projections below end at a closest pair.
    n = _cross(u, v)
    nn = _dot(n, n)
    f = np.clip(_dot(_cross(v, w), n) / np.where(nn > 0, nn, 1.0), 0, 1)
    g = np.clip((uv * f + vw) / np.where(vv > 0, vv, 1.0), 0, 1)
    f = np.clip((uv * g - uw) / np.where(uu > 0, uu, 1.0), 0, 1)
    ea, eb = a + u * f[..., None], b + v * g[..., None]
    d1, pa, qa = _against_faces(p, dp, q, dq)
    d2, qb, pb = _against_faces(q, dq, p, dp)
    d = np.concatenate((_dot(ea - eb, ea - eb), d1, d2), 1)
    row, i = np.arange(len(p)), d.argmin(1)
    d = np.sqrt(d[row, i])
    # less than the rounding of this calculation: the triangles meet
    d[d <= 16 * np.finfo(float).eps * np.maximum(np.abs(p).max((1, 2)), np.abs(q).max((1, 2)))] = 0
    pa, pb = np.concatenate((ea, pa, pb), 1)[row, i], np.concatenate((eb, qa, qb), 1)[row, i]
    return d, pa + origin[:, 0], pb + origin[:, 0]


class _Tree:
    """Boxes over triangles, then parts, then the asset. The children of a node have consecutive numbers."""

    def __init__(self, corners, part_of, n_parts, diag):
        self.cols, self.total = [[] for _ in range(6)], 0
        lo, hi, mid = corners.min(1), corners.max(1), corners.mean(1)
        base, span = np.full((n_parts, 3), np.inf), np.full((n_parts, 3), -np.inf)
        np.minimum.at(base, part_of, mid)
        np.maximum.at(span, part_of, mid)
        span = (span - base).max(1)
        self.tri = tri = np.lexsort((self._curve(mid - base[part_of], span[part_of]), part_of))   # leaf -> triangle
        zero = np.zeros(len(tri), np.int64)
        row = self._add(lo[tri], hi[tri], zero, zero, tri, part_of[tri])
        top = [np.empty((n_parts, *c.shape[1:]), c.dtype) for c in row]
        while len(row[0]):
            owner = row[5]
            first = np.flatnonzero(np.r_[True, owner[1:] != owner[:-1]])
            count = np.diff(np.r_[first, len(owner)])
            for full, c in zip(top, row):            # parts that have come down to one node
                full[owner[first[count == 1]]] = c[first[count == 1]]
            more = np.repeat(count > 1, count)
            pos = np.arange(len(owner)) - np.repeat(first, count)
            row = self._parents([c[more] for c in row], np.flatnonzero(pos[more] % 4 == 0))
        self.first_part, self.levels = self.total, []
        mid = (top[0] + top[1]) / 2
        order = np.argsort(self._curve(mid - mid.min(0), np.full(n_parts, np.ptp(mid, 0).max())), kind="stable")
        lo, hi, ids, _, rep, part = (c[order] for c in top)
        self.node = np.empty(n_parts, np.int64)      # part -> its node, with the subtree as only child
        self.node[order] = self.total + np.arange(n_parts)
        row = self._add(lo, hi, ids, np.ones(n_parts, np.int64), rep, part)
        spans = [(np.arange(n_parts), np.arange(n_parts) + 1, diag[order])]
        while len(row[0]) > 1:
            cut = np.arange(0, len(row[0]), 4)
            row = self._parents(row, cut)
            row[5][:] = -1
            self.levels.append(row[2])
            rank, end, big = spans[-1]
            spans.append((rank[cut], np.maximum.reduceat(end, cut), np.maximum.reduceat(big, cut)))
        self.rank, self.end, self.big = (np.concatenate(c) for c in zip(*spans))   # numbered from first_part
        self.lo, self.hi, self.start, self.count, self.rep, self.part = (np.concatenate(c) for c in self.cols)
        self.rep_part, self.rep = part_of[self.rep], corners[self.rep, 0]
        self.part_count = np.where(np.arange(self.total) < self.first_part + n_parts, 0, self.count)   # stops at parts
        self.root, self.size = self.total - 1, _dot(self.hi - self.lo, self.hi - self.lo)

    @staticmethod
    def _curve(offset, span):
        """Z-order code, so that consecutive numbers are close together in space."""
        cell = (offset / np.maximum(span, 1e-30)[:, None] * 1023).astype(np.int64)
        return sum((cell[:, axis] >> bit & 1) << (3 * bit + axis) for bit in range(10) for axis in range(3))

    def _add(self, lo, hi, start, count, rep, part):
        for col, new in zip(self.cols, (lo, hi, start, count, rep, part)):
            col.append(new)
        self.total += len(lo)
        return [lo, hi, np.arange(self.total - len(lo), self.total), count, rep, part]

    def _parents(self, row, cut):
        """One node over each run of children that starts at `cut`."""
        lo, hi, ids, _, rep, part = row
        if not len(cut):
            return row
        return self._add(np.minimum.reduceat(lo, cut), np.maximum.reduceat(hi, cut), ids[cut],
                         np.diff(np.r_[cut, len(ids)]), rep[cut], part[cut])

    def label(self, group):
        """Group of each node, -1 where its parts belong to several."""
        out = np.where(self.part >= 0, group[self.part], -1)
        for ids in self.levels:
            cut = np.r_[0, np.cumsum(self.count[ids])[:-1]]
            kids = out[self.start[ids[0]]:self.start[ids[0]] + int(self.count[ids].sum())]
            low, high = np.minimum.reduceat(kids, cut), np.maximum.reduceat(kids, cut)
            out[ids] = np.where(low == high, low, -1)
        return out

    def gap(self, a, b):
        """Distance between node boxes: never more than the distance between their triangles."""
        d = np.maximum(np.maximum(self.lo[a] - self.hi[b], self.lo[b] - self.hi[a]), 0)
        return np.sqrt(_dot(d, d))

    def split(self, a, b, count):
        """Replace the larger node of each pair by its children: (source row, a, b)."""
        on_a = (count[a] > 0) & ((count[b] == 0) | (self.size[a] >= self.size[b]))
        x = np.where(on_a, a, b)
        n = count[x]
        row = np.repeat(np.arange(len(x)), n)
        child = self.start[x][row] + np.arange(len(row)) - np.repeat(np.cumsum(n) - n, n)
        on_a = on_a[row]
        return row, np.where(on_a, child, a[row]), np.where(on_a, b[row], child)


def _pairs_in_reach(tree, tol, budget):
    """Batches of part pairs whose boxes are close enough for contact or a near-contact warning, and that reach."""
    base, found, waiting = tree.first_part, [], 0
    stack = [(np.array([tree.root]), np.array([tree.root]))]
    while stack:
        a, b = stack.pop()
        if len(a) > BATCH:
            stack += [(a[i:i + BATCH], b[i:i + BATCH]) for i in range(0, len(a), BATCH)]
            continue
        budget.spend(len(a))
        reach = np.maximum(tol, 0.02 * np.minimum(tree.big[a - base], tree.big[b - base]))
        keep = (tree.rank[a - base] < tree.end[b - base] - 1) & (tree.gap(a, b) <= reach)   # each pair once
        a, b, reach = a[keep], b[keep], reach[keep]
        done = (tree.part_count[a] == 0) & (tree.part_count[b] == 0)
        found.append((a[done], b[done], reach[done]))
        waiting += int(done.sum())
        if not done.all():
            stack.append(tree.split(a[~done], b[~done], tree.part_count)[1:])
        if waiting >= BATCH or not stack:
            yield [np.concatenate(c) for c in zip(*found)]
            found, waiting = [], 0


def _descend(tree, query, node, count, passes, budget):
    """Batches of (query, end node) for the nodes below `node` reached through boxes that satisfy `passes`."""
    stack = [(query, node)]
    while stack:
        query, node = stack.pop()
        if len(query) > BATCH:
            stack += [(query[i:i + BATCH], node[i:i + BATCH]) for i in range(0, len(query), BATCH)]
            continue
        keep = passes(query, node)
        query, node = query[keep], node[keep]
        budget.spend(len(query))                     # each lets at most four more in
        end = count[node] == 0
        if not end.all():
            row, below, _ = tree.split(node[~end], np.zeros(int((~end).sum()), np.int64), count)
            stack.append((query[~end][row], below))
        if end.any():
            yield query[end], node[end]


def _closest(tree, corners, query, a, b, reach, enough, budget, skip=None):
    """Smallest triangle distance per query over its node pairs, if within reach[query] (else inf).

    A distance of `enough` or less ends that query. `skip` = (group per query, per node and per part): leave
    out nodes of the query's own group. Returns distances, closest points on a and b, and the triangle in b.
    """
    n = len(reach)
    best, bound = np.full(n, np.inf), np.array(reach, float)
    at = np.zeros((2, n, 3))
    hit = np.full(n, -1)
    stack = [(query, a, b, tree.gap(a, b))]
    while stack:
        query, a, b, low = stack.pop()
        keep = low <= bound[query]
        if skip is not None:
            keep &= skip[1][b] != skip[0][query]
        query, a, b, low = query[keep], a[keep], b[keep], low[keep]
        if len(query) > BATCH:                       # nearest boxes first
            order = np.argsort(-low, kind="stable")
            stack += [tuple(c[order[max(i - BATCH, 0):i]] for c in (query, a, b, low))
                      for i in range((len(query) - 1) % BATCH + 1, len(query) + 1, BATCH)]
            continue
        if not len(query):
            continue
        budget.spend(len(query))
        leaf = (tree.count[a] == 0) & (tree.count[b] == 0)
        if leaf.any():
            q, ta, tb = query[leaf], tree.tri[a[leaf]], tree.tri[b[leaf]]
            d, pa, pb = _tri_gaps(corners[ta], corners[tb])
            order = np.lexsort((d, q))
            order = order[np.r_[True, q[order][1:] != q[order][:-1]]]   # the smallest of each query
            order = order[d[order] < best[q[order]]]
            q = q[order]
            best[q], at[0][q], at[1][q], hit[q] = d[order], pa[order], pb[order], tb[order]
            bound[q] = np.where(best[q] <= enough, -1.0, np.minimum(bound[q], best[q] * TIE))
            query, a, b = query[~leaf], a[~leaf], b[~leaf]
        if len(query):
            row, a, b = tree.split(a, b, tree.count)
            query = query[row]
            low = tree.gap(a, b)
            # any two surface points limit the answer from above
            d = tree.rep[a] - tree.rep[b]
            d = np.sqrt(_dot(d, d)) * (1 + 1e-9) + 1e-12
            if skip is not None:
                d[skip[2][tree.rep_part[b]] == skip[0][query]] = np.inf
            np.minimum.at(bound, query, d)
            stack.append((query, a, b, low))
    best[best > reach] = np.inf
    return best, at, hit


_FRAME = np.linalg.qr(np.array([[0.137, 0.9, 0.2], [0.271, 0.1, 0.9], [0.953, -0.3, 0.1]]))[0][:, [1, 2, 0]]


def _surrounds(tree, corners, corner_ids, part, points, budget):
    """True for each point inside its closed part: a skew ray crosses the surface an odd number of times."""
    ray, flat = _FRAME[:, 2], points @ _FRAME
    crossings = np.zeros(len(points), np.int64)

    def meets(k, node):
        enter, leave = (tree.lo[node] - points[k]) / ray, (tree.hi[node] - points[k]) / ray
        slack = 1e-9 * np.maximum(np.abs(enter), np.abs(leave)).max(1)
        return np.maximum(enter, leave).min(1) + slack >= np.maximum(np.minimum(enter, leave).max(1), 0)

    for k, leaf in _descend(tree, np.arange(len(points)), tree.node[part], tree.count, meets, budget):
        t = tree.tri[leaf]
        low_first = np.argsort(corner_ids[t], 1)     # both faces of an edge must compute it alike
        t = np.take_along_axis(corners[t], low_first[..., None], 1) @ _FRAME
        x, y, z = flat[k].T
        odd = np.zeros(len(t), bool)
        for i, j in ((0, 1), (0, 2), (1, 2)):
            (xi, yi), (xj, yj) = t[:, i, :2].T, t[:, j, :2].T
            span = (yi > y) != (yj > y)
            odd ^= span & (x < xi + (y - yi) * (xj - xi) / np.where(span, yj - yi, 1.0))
        n = _cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        height = t[:, 0, 2] - (n[:, 0] * (x - t[:, 0, 0]) + n[:, 1] * (y - t[:, 0, 1])) / np.where(n[:, 2], n[:, 2], 1)
        np.add.at(crossings, k, odd & (height > z))
    return crossings % 2 == 1


def _allowed(spec, names):
    """[(text, object name, point or None)] from names, "name@x,y,z" or (name, point)."""
    out = []
    for item in [spec] if isinstance(spec, str) else spec or []:
        name, point = (item, None) if isinstance(item, str) else item
        if point is None and name not in names and "@" in name:
            name, _, point = name.rpartition("@")
            point = point.split(",")
        if name not in names:
            raise ValueError(f"--allow-floating {item}: no checked object has that name")
        if point is not None:
            try:
                point = np.array([float(x) for x in point])
            except ValueError:
                point = np.empty(0)
            if point.shape != (3,) or not np.isfinite(point).all():
                raise ValueError(f"--allow-floating {item}: expected NAME or NAME@x,y,z in world space")
        out.append((item if isinstance(item, str) else f"{name}@{','.join(map(str, point.tolist()))}", name, point))
    return out


def _contact(parts, corners, corner_ids, owner, tol, allowed, max_pairs):
    """Group parts that touch. Returns the floating, enclosed, exempted and near-contact records, one message per
    floating group, warnings and the names of the checks that did not finish."""
    res = {"floating": [], "enclosed": [], "exempted": [], "near_contact": [],
           "messages": [], "warnings": [], "skipped": []}
    n = len(parts)
    middle = (corners.min((0, 1)) + corners.max((0, 1))) / 2     # precision far from the world origin
    world, corners = corners, corners - middle
    lo, hi = np.full((n, 3), np.inf), np.full((n, 3), -np.inf)
    np.minimum.at(lo, owner, corners.min(1))
    np.maximum.at(hi, owner, corners.max(1))
    diag = np.linalg.norm(hi - lo, axis=1)
    closed = np.array([p["closed"] for p in parts])
    rows = np.argsort(owner, kind="stable")
    first = np.searchsorted(owner[rows], np.arange(n + 1))
    sample = rows[first[:-1]]                        # the first corner of this triangle stands for the part
    several = Counter(p["ob"] for p in parts)

    def place(point):
        return bx.r((point + middle).tolist(), 5)

    def text(i, verts=True):
        p = parts[i]
        where = f"at {bx.r(tuple(p['center']), 3)}"
        return f"{p['ob']} ({len(p['verts'])} verts {where})" if verts else (
            f"{p['ob']} ({where})" if several[p["ob"]] > 1 else p["ob"])

    def listed(members):
        return ", ".join(text(i) for i in members[:5]) + (f" and {len(members) - 5} more" if len(members) > 5 else "")

    def record(i, **extra):
        p = parts[i]
        return {"object": p["ob"], "island_verts": len(p["verts"]), "center": bx.r(tuple(p["center"]), 3), **extra}

    def inside(outer, inner):
        """Which `inner` parts lie in the closed part `outer` (they do not touch it)."""
        out = closed[outer] & (lo[outer] <= lo[inner]).all(1) & (hi[outer] >= hi[inner]).all(1)
        out[out] = _surrounds(tree, corners, corner_ids, outer[out], corners[sample[inner[out]], 0], budget)
        return out

    def ran_out(task, *checks):
        res["skipped"] += checks
        res["warnings"].append(f"max_pairs budget of {max_pairs} ran out while {task}: "
                               f"{'/'.join(checks)} check incomplete (raise --max-pairs)")
        return res

    # exemptions name an object, or the one part of it at a point
    exempt = []
    for item, name, point in allowed:
        members = [i for i, p in enumerate(parts) if p["ob"] == name]
        if not members:
            raise ValueError(f"--allow-floating {item}: {name} has no geometry")
        if point is not None:
            near = max(tol, 1e-4)
            t = np.flatnonzero(np.isin(owner, members))
            box = corners[t]
            t = t[((box.min(1) - near <= point - middle) & (box.max(1) + near >= point - middle)).all(1)]
            d = _tri_gaps(np.broadcast_to(point - middle, (len(t), 3, 3)), corners[t])[0]
            if not len(t) or d.min() > near:
                raise ValueError(f"--allow-floating {item}: no part of {name} within {near:g} of that point")
            members = [int(owner[t[d.argmin()]])]
        exempt.append((item, members))

    group = list(range(n))

    def find(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i

    budget, total, near = _Budget(max_pairs), 0, np.empty((0, 6))    # near: gap, parts, place
    tree = _Tree(corners, owner, n, diag)
    try:
        for a, b, reach in _pairs_in_reach(tree, tol, budget):
            gap, at, _ = _closest(tree, corners, np.arange(len(a)), a, b, reach, tol / 20, budget)
            a, b = tree.part[a], tree.part[b]
            for i, j in zip(*(c[gap <= tol].tolist() for c in (a, b))):
                group[find(i)] = find(j)
            k = np.flatnonzero((gap > tol / 20) & (gap < reach))
            k = k[~(inside(a[k], b[k]) | inside(b[k], a[k]))]
            total += len(k)
            near = np.concatenate((near, np.column_stack((gap, np.minimum(a, b), np.maximum(a, b), at.mean(0)))[k]))
            near = near[np.lexsort(near[:, 2::-1].T)[:NEAR_LISTED]]
    except _OutOfPairs:
        return ran_out(f"measuring contact between {n} parts", "floating", "near_contact")
    group = np.array([find(i) for i in range(n)])

    for d, i, j, *point in near.tolist():
        res["near_contact"].append({"a": parts[int(i)]["ob"], "b": parts[int(j)]["ob"], "gap": float(f"{d:.4g}"),
                                    "at": place(point)})
    if total:
        more = f" (near_contact lists the {NEAR_LISTED} smallest)" if total > NEAR_LISTED else ""
        res["warnings"].append(f"near contact: {total} pair(s) of parts almost touch{more}, smallest gaps: "
                               + "; ".join(f"{c['a']}<->{c['b']} {c['gap']:g} at {c['at']}"
                                           for c in res["near_contact"][:10]))

    # The largest part is the body. Input order decides between parts whose sizes differ by no more than the
    # rounding of their stored coordinates: turning the asset can change such a difference.
    size, blur = (np.array([p[key] for p in parts]) for key in ("size", "blur"))
    top = size.argmax()
    body = group[np.flatnonzero(size + blur + blur[top] >= size[top])[0]]
    members = defaultdict(list)
    for i, g in enumerate(group.tolist()):
        if g != body:
            members[g].append(i)
    for item, named in exempt:
        gone = [i for g in dict.fromkeys(group[named].tolist()) for i in members.pop(g, [])]
        res["exempted"] += [record(i, allowed_by=item) for i in gone]
        if gone:
            res["warnings"].append(f"allowed to float: {len(gone)} part(s) exempted by {item}: {listed(gone)}")
        elif (group[named] == body).all():
            res["warnings"].append(f"--allow-floating {item} had no effect: attached to the main body")

    # inside another closed part? (eyes in a head, internal parts)
    loose = list(members)
    label = tree.label(group)
    if loose:
        ends = np.array([(lo[members[g]].min(0), hi[members[g]].max(0)) for g in loose])
        own, one = np.array(loose), np.array([members[g][0] for g in loose])
        found = np.zeros(len(loose), bool)

        def holds(k, node):
            around = (tree.lo[node] <= ends[k, 0]).all(1) & (tree.hi[node] >= ends[k, 1]).all(1)
            return around & ~found[k] & (label[node] != own[k])
        try:
            for k, node in _descend(tree, np.arange(len(loose)), np.full(len(loose), tree.root), tree.part_count,
                                    holds, budget):
                found[k[inside(tree.part[node], one[k])]] = True
        except _OutOfPairs:
            return ran_out("looking for enclosed parts", "floating")
        for g in own[found].tolist():
            res["enclosed"] += [record(i) for i in members.pop(g)]
    if res["enclosed"]:
        res["warnings"].append(f"{len(res['enclosed'])} parts fully enclosed, not touching (eyes/internals?): "
                               f"{[e['object'] for e in res['enclosed']][:5]}")
    if not members:
        return res

    loose = list(members.values())
    query = np.repeat(np.arange(len(loose)), [len(m) for m in loose])
    a = tree.node[np.concatenate(loose)]
    try:
        gap, at, hit = _closest(tree, corners, query, a, np.full(len(a), tree.root), np.full(len(loose), np.inf), 0.0,
                                budget, (group[[m[0] for m in loose]], label, group))
    except _OutOfPairs:                              # the groups are known, their distances are not
        ran_out("measuring how far floating parts are from the rest", "floating")
        gap = None
    for k, m in enumerate(loose):
        extra, where = {"group": k, "gap": None, "nearest": None}, "gap not measured"
        if gap is not None:
            other = int(owner[hit[k]])
            extra = {"group": k, "gap": float(f"{gap[k]:.4g}"), "nearest": parts[other]["ob"],
                     "gap_at": place(at[0, k])}
            where = f"gap {extra['gap']:g} to {text(other, verts=False)}, measured at {extra['gap_at']}"
        res["floating"] += [record(i, **extra, point=world[sample[i], 0].tolist()) for i in m]
        kind = "part in" if len(m) == 1 else f"group of {len(m)} parts:"
        res["messages"].append(f"floating/detached {kind} {listed(m)}; {where}")
    return res


def run(objects=None, profile="game", eps=0.001, tol=0.002, no_modifiers=False, max_tris=300000,
        uv=True, allow_floating=None, max_pairs=MAX_PAIRS, **_):
    sev = PROFILES[profile]
    bpy.context.view_layer.update()
    obs = bx.objects(objects)
    if not obs:
        raise ValueError("no mesh objects to check")
    invalid = [ob.name for ob in obs if ob.type != "MESH" or ob.name not in bpy.context.view_layer.objects]
    if invalid:
        raise ValueError(f"expected meshes in the active view layer: {invalid}")
    if any(not math.isfinite(value) or value < 0 for value in (tol, eps)):
        raise ValueError("--eps and --tol must be finite non-negative distances in scene units")
    allowed = _allowed(allow_floating, {ob.name for ob in obs})
    bx.object_mode()
    errors, warnings, per = [], [], {}

    def flag(key, msg):
        s = sev.get(key)
        if s == "e":
            errors.append(msg)
        elif s == "w":
            warnings.append(msg)

    # ---- gather world-space triangles of all objects --------------------------------
    verts, tris, tri_meta = [], [], []      # tri_meta: (obj_i, island_gid, normal)
    bare = []                                # wire edges and loose verts, as triangles: (gid, corners)
    island_info = {}                         # gid -> dict(ob, verts, center, closed, size, blur)
    gid_base = 0
    min_z = math.inf
    for oi, ob in enumerate(obs):
        bm, local = _mesh_world(ob, not no_modifiers)
        linear = np.array(ob.matrix_world.to_3x3())
        m = {}
        isl = _islands(bm)
        n_isl = max(isl) + 1 if isl else 0
        base_v = len(verts)
        verts.extend(v.co.copy() for v in bm.verts)
        if bm.verts:
            min_z = min(min_z, min(v.co.z for v in bm.verts))
        # topology
        ecount = Counter(len(e.link_faces) for e in bm.edges)
        m["verts"], m["faces"] = len(bm.verts), len(bm.faces)
        m["tris"] = sum(len(f.verts) - 2 for f in bm.faces)
        m["ngons"] = sum(1 for f in bm.faces if len(f.verts) > 4)
        m["boundary_edges"] = ecount.get(1, 0)
        m["nonmanifold_edges"] = sum(c for k, c in ecount.items() if k > 2)
        m["wire_edges"] = ecount.get(0, 0)
        m["loose_verts"] = sum(1 for v in bm.verts if not v.link_edges)
        m["degenerate_faces"] = sum(1 for f in bm.faces if f.calc_area() < 1e-10)
        m["zero_length_edges"] = sum(1 for e in bm.edges if e.calc_length() < 1e-7)
        directed = Counter((loop.vert.index, loop.link_loop_next.vert.index) for f in bm.faces for loop in f.loops)
        m["inconsistent_normals_edges"] = sum(1 for k, c in directed.items() if c > 1)
        kd = KDTree(len(bm.verts))
        for v in bm.verts:
            kd.insert(v.co, v.index)
        kd.balance()
        m["duplicate_verts"] = sum(1 for v in bm.verts
                                   if len(kd.find_range(v.co, 1e-5)) > 1) // 2
        m["islands"] = n_isl
        # per-island volume sign + bbox (closed islands only for inversion test)
        vol, closed = defaultdict(float), defaultdict(lambda: True)
        for e in bm.edges:
            if len(e.link_faces) != 2:
                closed[isl[e.verts[0].index]] = False
        bm_t = bm.copy()
        bmesh.ops.triangulate(bm_t, faces=bm_t.faces[:])
        bm_t.verts.ensure_lookup_table()
        # signed volume about a point of the island itself: about the world origin, float32
        # cancellation turns small parts far from it (3 mm parts 2 m out) "inside out"
        ref = {}
        for v in bm.verts:
            ref.setdefault(isl[v.index], v.co.copy())
        for f in bm_t.faces:
            g = isl[f.verts[0].index]
            o = ref[g]
            a, b, c = (v.co - o for v in f.verts)
            vol[g] += a.dot(b.cross(c)) / 6.0
            tris.append(tuple(base_v + v.index for v in f.verts))
            tri_meta.append((oi, gid_base + g, f.normal.copy()))
        bm_t.free()
        bare += [(gid_base + isl[e.verts[0].index], [base_v + e.verts[i].index for i in (0, 1, 1)])
                 for e in bm.edges if not e.link_faces]
        bare += [(gid_base + isl[v.index], [base_v + v.index] * 3) for v in bm.verts if not v.link_edges]
        m["inside_out_islands"] = sum(1 for g in range(n_isl) if closed[g] and vol[g] < -1e-9)
        groups = defaultdict(list)
        for i, g in enumerate(isl):
            groups[g].append(i)
        for g, idx in groups.items():
            pts = [bm.verts[i].co for i in idx]
            lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
            hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
            island_info[gid_base + g] = {"ob": ob.name, "verts": [base_v + i for i in idx],
                                         "center": (lo + hi) / 2, "closed": closed[g]}
            # Bounding diagonal without the object's location, and how far rounding can shift it: both ends of
            # an extent are off by at most half a float32 step, so an extent is off by at most one.
            own = local[idx]
            step = np.spacing(np.abs(own).max(0).astype(np.float32)).astype(float)
            island_info[gid_base + g].update(size=np.linalg.norm(np.ptp(own @ linear.T, axis=0)),
                                             blur=np.linalg.norm(np.abs(linear) @ step))
        gid_base += n_isl
        # transforms
        s = ob.scale
        m["scale"] = bx.r(tuple(s), 3)
        if any(abs(x - 1) > 1e-4 for x in s):
            flag("sc", f"{ob.name}: unapplied scale {m['scale']}")
        if s.x * s.y * s.z < 0:
            errors.append(f"{ob.name}: negative scale (flips normals on export)")
        # materials
        m["materials"] = len(ob.material_slots)
        for is_err, msg in _material_issues(ob):
            if is_err:
                flag("mt", msg)
            else:
                warnings.append(msg)
        # weights
        arm_mod = next((md for md in ob.modifiers if md.type == "ARMATURE" and md.object), None)
        if arm_mod and arm_mod.use_vertex_groups and not arm_mod.use_bone_envelopes:
            deform = {b.name for b in arm_mod.object.data.bones if b.use_deform}
            gidx = {g.index for g in ob.vertex_groups if g.name in deform}
            unweighted = over4 = 0
            for v in ob.data.vertices:
                ws = [g for g in v.groups if g.group in gidx and g.weight > 1e-4]
                unweighted += not ws
                over4 += len(ws) > 4
            m["unweighted_verts"], m["verts_over_4_influences"] = unweighted, over4
            if unweighted:
                flag("wt", f"{ob.name}: {unweighted} verts with no deform weights")
            if over4:
                flag("wt", f"{ob.name}: {over4} verts with >4 bone influences")
        # uv
        if uv:
            bm_l = bmesh.new()
            bm_l.from_mesh(ob.data)
            m.update(_uv_stats(ob, bm_l))
            bm_l.free()
            if m["uv_maps"] == 0:
                flag("uv", f"{ob.name}: no UV map")
            else:
                if profile == "roblox" and m["uv_maps"] != 1:
                    flag("uv", f"{ob.name}: expected one UV set, found {m['uv_maps']}")
                if m["uv_zero_area_faces"]:
                    flag("uv", f"{ob.name}: {m['uv_zero_area_faces']} zero-area UV faces")
                if m["uv_oob_pct"] > 0 and profile in ("roblox",):
                    flag("uv", f"{ob.name}: {m['uv_oob_pct']}% UVs outside 0-1")
                if m["uv_overlap_pct"] > 5:
                    warnings.append(f"{ob.name}: ~{m['uv_overlap_pct']}% UV overlap "
                                    "(ok only if mirrored/stacked on purpose; bakes break)")
        bm.free()
        # flags
        if not m["faces"]:
            errors.append(f"{ob.name}: mesh has no faces")
        if m["inside_out_islands"]:
            flag("inv", f"{ob.name}: {m['inside_out_islands']} closed parts with normals pointing inward")
        if m["inconsistent_normals_edges"]:
            flag("inc", f"{ob.name}: {m['inconsistent_normals_edges']} edges with inconsistent face winding")
        if m["nonmanifold_edges"] or m["wire_edges"]:
            flag("nm", f"{ob.name}: non-manifold edges={m['nonmanifold_edges']} wire={m['wire_edges']}")
        if m["boundary_edges"]:
            flag("bd", f"{ob.name}: {m['boundary_edges']} open boundary edges (not watertight)")
        if m["degenerate_faces"] or m["zero_length_edges"]:
            flag("dg", f"{ob.name}: degenerate faces={m['degenerate_faces']} zero-len edges={m['zero_length_edges']}")
        if m["duplicate_verts"] or m["loose_verts"]:
            flag("dup", f"{ob.name}: duplicate verts={m['duplicate_verts']} loose verts={m['loose_verts']}")
        if m["ngons"]:
            flag("ng", f"{ob.name}: {m['ngons']} n-gons")
        lim = TRI_LIMIT.get(profile)
        if lim and m["tris"] > lim:
            errors.append(f"{ob.name}: {m['tris']} tris > {profile} limit {lim}")
        per[ob.name] = m

    if len(tris) > max_tris:
        warnings.append(f"{len(tris)} tris > max_tris {max_tris}: z-fighting/floating/near-contact checks skipped")
        return _result(errors, warnings, per, min_z, tol, [], [], skipped=["zfighting", "floating", "near_contact"])

    bvh = BVHTree.FromPolygons(verts, tris, epsilon=0.0)
    tri_sets = [set(t) for t in tris]

    # ---- z-fighting: parallel faces within eps whose areas overlap --------------------
    zf_pairs, contact_pairs = set(), set()
    for ti, t in enumerate(tris):
        a, b, c = (verts[i] for i in t)
        n = tri_meta[ti][2]
        if n.length < 0.5:
            continue
        cen = (a + b + c) / 3
        for p in (cen, cen.lerp(a, .6), cen.lerp(b, .6), cen.lerp(c, .6)):
            for _, _, tj, _ in bvh.find_nearest_range(p, eps):
                if tj is None or tj == ti:
                    continue
                if tri_sets[ti] & tri_sets[tj]:
                    continue
                n2 = tri_meta[tj][2]
                d = n.dot(n2)
                if abs(d) < 0.999:
                    continue
                a2, b2, c2 = (verts[i] for i in tris[tj])
                q = p - n2 * n2.dot(p - a2)
                if _point_in_tri(q, a2, b2, c2, n2):
                    (zf_pairs if d > 0 else contact_pairs).add((min(ti, tj), max(ti, tj)))

    def _describe(pairs):
        out = Counter()
        for i, j in pairs:
            oa, ob_ = obs[tri_meta[i][0]].name, obs[tri_meta[j][0]].name
            out[f"{oa}<->{ob_}" if oa != ob_ else oa] += 1
        return [{"where": k, "tri_pairs": v} for k, v in out.most_common(20)]
    zf = _describe(zf_pairs)
    for z in zf:
        flag("zf", f"z-fighting: {z['where']} ({z['tri_pairs']} overlapping coplanar tri pairs)")
    contact = _describe(contact_pairs)
    for z in contact:
        warnings.append(f"hidden back-to-back faces: {z['where']} ({z['tri_pairs']} pairs) - delete to save tris")

    # ---- floating groups, enclosed parts, near contacts -----------------------------------
    parts = [island_info[g] for g in range(gid_base)]
    found = None
    if parts:
        # every part needs a row, even one whose faces all vanished in triangulation
        bare += [(g, parts[g]["verts"][:1] * 3) for g in
                 set(range(gid_base)) - {m_[1] for m_ in tri_meta} - {g for g, _ in bare}]
        owner = [m_[1] for m_ in tri_meta] + [g for g, _ in bare]
        corner_ids = np.array(tris + [t for _, t in bare], np.int64)
        corners = np.array([v[:] for v in verts])[corner_ids]
        found = _contact(parts, corners, corner_ids, np.array(owner, np.int64), tol, allowed, max_pairs)
        for msg in found["messages"]:
            flag("fl", msg)
        warnings.extend(found["warnings"])
    return _result(errors, warnings, per, min_z, tol, zf, contact, found, found["skipped"] if found else None)


def _result(errors, warnings, per, min_z, tol, zf, contact, found=None, skipped=None):
    ground = None if min_z == math.inf else round(min_z, 4)
    if ground is not None and abs(ground) > max(tol, 1e-3):
        warnings.append(f"asset lowest point z={ground} (not resting on ground plane z=0)")
    found = found or {}
    return {"ok": True, "pass": not errors and not skipped, "errors": errors,
            "warnings": warnings, "skipped": skipped or [],
            "ground_z": ground, "zfighting": zf, "floating": found.get("floating", []),
            "near_contact": found.get("near_contact", []), "back_to_back": contact,
            "enclosed": found.get("enclosed", []), "exempted": found.get("exempted", []), "objects": per}


if __name__ == "__main__":
    p = bx.add_common(bx.parser(__doc__), save=False)
    p.add_argument("--profile", default="game", choices=list(PROFILES))
    p.add_argument("--eps", type=float, default=0.001, help="z-fight plane distance in scene units")
    p.add_argument("--tol", type=float, default=0.002, help="contact tolerance in scene units")
    p.add_argument("--no-modifiers", action="store_true")
    p.add_argument("--max-tris", type=int, default=300000)
    p.add_argument("--max-pairs", type=int, default=MAX_PAIRS,
                   help="box and triangle pairs the contact check may compare before it gives up")
    p.add_argument("--allow-floating", nargs="+", default=None, metavar="NAME[@x,y,z]",
                   help="parts meant to be separate: object names, or NAME@x,y,z with a world-space point on the part")
    p.add_argument("--no-uv", dest="uv", action="store_false")
    bx.cli(run, p)
