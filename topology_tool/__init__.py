# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Pesi (pesi3d.de)
"""Topology — terrain from contour lines, points or a plan, for IngeTrazo.

An independent implementation for IngeTrazo. Third-party code: only pypdf
(BSD-3-Clause, vendored in ``_vendor``) to read PDF plans.

* **Terrain from Contours** — select contour lines (loose edges and/or
  groups, e.g. an imported DWG) that lie at their altitudes. A regular grid
  is laid over them, every grid node gets its height by harmonic
  interpolation between the contours (linear ramps from one line to the
  next, no terraces), and the grid is turned into a triangulated surface
  clipped to the contours' envelope.
* **Terrain from Points** — select guide points (Tape Measure), survey
  points or the vertices of edges/groups. A Delaunay TIN goes exactly
  through every point; long edges on the rim can be trimmed.
* **Terrain from Plan** — the spot heights of a site plan (vector PDF):
  height texts paired with their point symbols, the plan scale read from
  the sheet or measured with two clicks; checked in a sheet view, then
  handed to Terrain from Points.

All: optional skirt (vertical sides down to a base) with a closed bottom,
the contours and a flat contour map inside the result, soft edges. The
terrain is ONE group that remembers its source and settings — select it
and run **Edit Terrain…** to change the resolution, skirt, etc. Every run
is one undo step; Preview shows the result live in the model.

Install: put the folder ``topology_tool`` into the plugins folder
(Extensions ▸ Open extensions folder; on Windows %APPDATA%\\ingetrazo\\plugins)
and restart IngeTrazo. Needs IngeTrazo ≥ 0.5 (extension API 2).
"""
from __future__ import annotations

import json
import math
import time

KEY = "topology_tool"
LEGACY_KEYS = ("terrain_tool", "topoform")   # terrains made before the renames
TITLE = "Topology"
VERSION = "1.3.1"
SETTINGS_KEY = "plugins/topology_tool/params"
LEGACY_SETTINGS_KEY = "plugins/topoform/params"
MAX_CELLS_SIDE = 2000          # finer grids bring no detail, only memory
MIN_CELLS_SIDE = 10            # a coarser grid is no terrain any more
MAX_TRIANGLES = 1_000_000      # hard limit: ~2 KB per triangle in IngeTrazo
WARN_TRIANGLES = 300_000       # above this: slow, shown in orange
EPS = 1e-9


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

def default_params() -> dict:
    return {
        "res_mode": "cells",      # "cells" | "size"
        "cells": 150,             # cells on the long side
        "cell_size": 1.0,         # metres
        "boundary": "hull",       # "hull" | "box" (interpolated) | "cut"
        "peaks": "round",         # "flat" | "round" (summits & pits)
        "simplify": 0.0,          # metres, 0 = off   (contour clean-up)
        "smooth": 0,              # passes, 0 = off
        "min_len": 0.0,           # metres, 0 = off
        "max_edge": 0.0,          # metres, 0 = off  (points)
        "soft": True,
        "quads": False,           # contours: one quad per grid cell
        "smooth_r": 0.0,          # contours: smoothing radius, 0 = raw
        "skirt": True,
        "skirt_depth": 1.0,       # metres below the lowest point
        "bottom": True,
        "contours": False,        # include the contours (contour mode)
        "map": False,             # include a flat contour map at the base
    }


def normalize_params(p) -> dict:
    out = default_params()
    if isinstance(p, dict):
        for k, v in p.items():
            if k in out and (type(v) is type(out[k]) or
                             (isinstance(out[k], float) and
                              isinstance(v, (int, float)))):
                out[k] = type(out[k])(v)
    out["force"] = bool(p.get("force", False)) if isinstance(p, dict) else False
    out["smooth"] = max(0, min(10, int(out["smooth"])))
    out["simplify"] = max(0.0, float(out["simplify"]))
    out["smooth_r"] = max(0.0, float(out["smooth_r"]))
    out["min_len"] = max(0.0, float(out["min_len"]))
    out["cells"] = max(MIN_CELLS_SIDE, min(MAX_CELLS_SIDE, int(out["cells"])))
    out["cell_size"] = max(1e-4, float(out["cell_size"]))
    out["skirt_depth"] = max(0.0, float(out["skirt_depth"]))
    out["max_edge"] = max(0.0, float(out["max_edge"]))
    if out["res_mode"] not in ("cells", "size"):
        out["res_mode"] = "cells"
    if out["peaks"] not in ("flat", "round"):
        out["peaks"] = "round"
    if out["boundary"] not in ("hull", "box", "cut"):
        out["boundary"] = "hull"
    return out


def load_params() -> dict:
    try:
        from PySide6.QtCore import QSettings
        q = QSettings()
        raw = (q.value(SETTINGS_KEY, "")
               or q.value("plugins/terrain_tool/params", "")
               or q.value(LEGACY_SETTINGS_KEY, ""))
        if raw:
            return normalize_params(json.loads(raw))
    except Exception:  # noqa: BLE001
        pass
    return default_params()


def save_params(p: dict) -> None:
    try:
        from PySide6.QtCore import QSettings
        p = {k: v for k, v in p.items() if k != "force"}
        QSettings().setValue(SETTINGS_KEY, json.dumps(p))
    except Exception:  # noqa: BLE001
        pass


class TopoError(Exception):
    """A user-facing refusal."""


# ---------------------------------------------------------------------------
# Source data from the selection
# ---------------------------------------------------------------------------

def _xyz(p) -> tuple:
    return (float(p.x()), float(p.y()), float(p.z()))


def terrain_data(group):
    ext = getattr(group, "ext", None) or {}
    data = ext.get(KEY)
    if data is None:
        for k in LEGACY_KEYS:
            data = ext.get(k)
            if data is not None:
                break
    return data if isinstance(data, dict) and "mode" in data else None


def _world_edges(group):
    from core.group import world_mesh
    try:
        return list(world_mesh(group).edges)
    except Exception:  # noqa: BLE001
        return list(group.mesh.edges)


def gather_segments(scene):
    """Contour segments ``[(x0,y0,z0,x1,y1,z1), ...]`` from the selection:
    loose edges and every edge inside selected groups (a terrain made by
    this plugin is skipped)."""
    from core.group import Group
    from core.mesh import Edge
    segs = []
    seen = set()
    for ent in scene.selection:
        if isinstance(ent, Edge):
            edges = [ent]
        elif isinstance(ent, Group) and terrain_data(ent) is None:
            edges = _world_edges(ent)
        else:
            continue
        for e in edges:
            a, b = _xyz(e.a), _xyz(e.b)
            k = (a, b) if a <= b else (b, a)
            if k in seen or a == b:
                continue
            seen.add(k)
            segs.append(a + b)
    return segs


def gather_points(scene):
    """Points ``[(x, y, z), ...]`` from the selection: guide points, the
    vertices of selected edges, faces and groups. Returns ``(points,
    source_label)``; with nothing usable selected, the document's survey
    points are used."""
    from core.group import Group
    from core.mesh import Edge, Face
    try:
        from core.guide import Guide
    except Exception:  # noqa: BLE001
        Guide = None
    pts = []
    n_guides = 0
    for ent in scene.selection:
        if Guide is not None and isinstance(ent, Guide):
            if not ent.is_line:
                pts.append(_xyz(ent.point))
                n_guides += 1
        elif isinstance(ent, Edge):
            pts.append(_xyz(ent.a))
            pts.append(_xyz(ent.b))
        elif isinstance(ent, Face):
            pts.extend(_xyz(v) for v in ent.vertices)
        elif isinstance(ent, Group) and terrain_data(ent) is None:
            for e in _world_edges(ent):
                pts.append(_xyz(e.a))
                pts.append(_xyz(e.b))
    label = "selection"
    if not pts:
        gps = list(getattr(scene, "geo_points", None) or [])
        if gps:
            pts = [_xyz(g.position) for g in gps]
            label = "survey points of the document"
    return dedupe_points(pts), label


def dedupe_points(pts, tol=1e-4):
    """One point per XY spot (within ``tol``); same spot, different heights
    → their mean."""
    acc: dict = {}
    for x, y, z in pts:
        k = (round(x / tol), round(y / tol))
        if k in acc:
            s = acc[k]
            s[2] += z
            s[3] += 1
        else:
            acc[k] = [x, y, z, 1]
    return [(s[0], s[1], s[2] / s[3]) for s in acc.values()]


def chain_segments(segs, tol=1e-6):
    """Join segments into polylines (lists of (x, y, z)); a closed loop
    repeats its first point at the end."""
    def key(x, y, z):
        return (round(x / tol), round(y / tol), round(z / tol))

    adj: dict = {}
    pos: dict = {}
    edges = []
    for i, s in enumerate(segs):
        ka, kb = key(*s[:3]), key(*s[3:])
        pos[ka] = tuple(s[:3])
        pos[kb] = tuple(s[3:])
        adj.setdefault(ka, []).append(i)
        adj.setdefault(kb, []).append(i)
        edges.append((ka, kb))
    used = [False] * len(segs)

    def walk(start_k, first_e):
        line = [start_k]
        k, e = start_k, first_e
        while e is not None:
            used[e] = True
            a, b = edges[e]
            k = b if a == k else a
            line.append(k)
            if len(adj[k]) != 2:
                break
            nxt = [j for j in adj[k] if not used[j]]
            e = nxt[0] if nxt else None
        return line

    lines = []
    # Open chains first (from ends / junctions), then the closed loops.
    for k, es in adj.items():
        if len(es) != 2:
            for e in es:
                if not used[e]:
                    lines.append(walk(k, e))
    for e in range(len(segs)):
        if not used[e]:
            lines.append(walk(edges[e][0], e))
    return [[pos[k] for k in ln] for ln in lines]


# ---------------------------------------------------------------------------
# Geometry helpers (numpy)
# ---------------------------------------------------------------------------

def convex_hull(xy):
    """Monotone chain; CCW, no repeated end point. ``xy``: (n, 2)."""
    pts = sorted(set(map(tuple, xy)))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _inside_convex(poly, X, Y, eps):
    """Vectorised point-in-convex-polygon (CCW) for arrays X, Y."""
    import numpy as np
    inside = np.ones(X.shape, dtype=bool)
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        inside &= ((bx - ax) * (Y - ay) - (by - ay) * (X - ax)) >= -eps
    return inside


def _clip_convex(subject, clip):
    """Sutherland–Hodgman: polygon ``subject`` clipped by CCW convex
    ``clip``. Lists of (x, y)."""
    out = list(subject)
    n = len(clip)
    for i in range(n):
        if not out:
            break
        ax, ay = clip[i]
        bx, by = clip[(i + 1) % n]

        def side(p):
            return (bx - ax) * (p[1] - ay) - (by - ay) * (p[0] - ax)

        inp, out = out, []
        for j in range(len(inp)):
            p, q = inp[j], inp[(j + 1) % len(inp)]
            sp, sq = side(p), side(q)
            if sp >= 0:
                out.append(p)
            if (sp >= 0) != (sq >= 0):
                t = sp / (sp - sq)
                out.append((p[0] + (q[0] - p[0]) * t,
                            p[1] + (q[1] - p[1]) * t))
    return out


# ---------------------------------------------------------------------------
# Contours → height grid (harmonic interpolation, multigrid cascade)
# ---------------------------------------------------------------------------

def _rasterize(S, x0, y0, h, nx, ny):
    """Contour samples onto the nodes of a grid: ``(fixed mask, values)``."""
    import numpy as np
    A, B = S[:, :3], S[:, 3:]
    L = np.hypot(B[:, 0] - A[:, 0], B[:, 1] - A[:, 1])
    n = np.ceil(L / (h * 0.3)).astype(np.int64) + 1
    seg = np.repeat(np.arange(len(S)), n)
    start = np.cumsum(n) - n
    t = (np.arange(int(n.sum())) - start[seg]) / np.maximum(n - 1, 1)[seg]
    P = A[seg] + (B[seg] - A[seg]) * t[:, None]
    ix = np.rint((P[:, 0] - x0) / h).astype(np.int64)
    iy = np.rint((P[:, 1] - y0) / h).astype(np.int64)
    ok = (ix >= 0) & (ix <= nx) & (iy >= 0) & (iy <= ny)
    ix, iy, z = ix[ok], iy[ok], P[ok, 2]
    flat = iy * (nx + 1) + ix
    size = (ny + 1) * (nx + 1)
    s = np.bincount(flat, weights=z, minlength=size)
    c = np.bincount(flat, minlength=size)
    fixed = c > 0
    vals = np.zeros(size)
    vals[fixed] = s[fixed] / c[fixed]
    return fixed.reshape(ny + 1, nx + 1), vals.reshape(ny + 1, nx + 1)


def _relax(Z, fixed, iters, omega, tol):
    """Red–black SOR for Laplace's equation; Neumann on the grid border,
    the contour nodes held."""
    import numpy as np
    ny1, nx1 = Z.shape
    jj, ii = np.meshgrid(np.arange(nx1), np.arange(ny1))
    masks = [((ii + jj) % 2 == par) & ~fixed for par in (0, 1)]
    for _ in range(iters):
        change = 0.0
        for m in masks:
            P = np.pad(Z, 1, mode="edge")
            avg = (P[:-2, 1:-1] + P[2:, 1:-1] + P[1:-1, :-2] + P[1:-1, 2:]) * 0.25
            d = (avg - Z)[m]
            Z[m] += omega * d
            if d.size:
                change = max(change, float(np.abs(d).max()))
        if change < tol:
            break
    return Z


def _upsample(Zc, ny, nx, factor):
    """Bilinear: coarse grid (spacing ``factor``·h) → fine (ny+1, nx+1)."""
    import numpy as np
    cy, cx = Zc.shape
    u = np.minimum(np.arange(nx + 1) / factor, cx - 1)
    v = np.minimum(np.arange(ny + 1) / factor, cy - 1)
    j0 = np.minimum(np.floor(u).astype(int), cx - 2) if cx > 1 else np.zeros(nx + 1, int)
    i0 = np.minimum(np.floor(v).astype(int), cy - 2) if cy > 1 else np.zeros(ny + 1, int)
    fu = (u - j0)[None, :]
    fv = (v - i0)[:, None]
    j1 = np.minimum(j0 + 1, cx - 1)
    i1 = np.minimum(i0 + 1, cy - 1)
    z00 = Zc[np.ix_(i0, j0)]
    z01 = Zc[np.ix_(i0, j1)]
    z10 = Zc[np.ix_(i1, j0)]
    z11 = Zc[np.ix_(i1, j1)]
    return (z00 * (1 - fu) * (1 - fv) + z01 * fu * (1 - fv)
            + z10 * (1 - fu) * fv + z11 * fu * fv)


def solve_height_grid(S, x0, y0, h, nx, ny):
    """Height of every node of the (ny+1)×(nx+1) grid from contour segments
    ``S`` (m, 6)."""
    import numpy as np
    zr = float(S[:, [2, 5]].max() - S[:, [2, 5]].min()) or 1.0
    tol = zr * 1e-5
    levels = 0
    while max(nx, ny) / (2 ** (levels + 1)) >= 24:
        levels += 1
    Z = None
    for lev in range(levels, -1, -1):
        f = 2 ** lev
        cnx, cny = math.ceil(nx / f), math.ceil(ny / f)
        fixed, vals = _rasterize(S, x0, y0, h * f, cnx, cny)
        if Z is None:
            Z = np.full((cny + 1, cnx + 1), float(vals[fixed].mean()))
            iters = 4000
        else:
            Z = _upsample(Z, cny, cnx, 2)
            iters = 400
        Z[fixed] = vals[fixed]
        omega = 2.0 / (1.0 + math.sin(math.pi / max(cnx, cny, 2)))
        Z = _relax(Z, fixed, iters, min(omega, 1.97), tol)
    return Z, fixed


def _components(free):
    """4-connected components of the True cells of ``free`` → label array
    (-1 = not free) and the component count."""
    import numpy as np
    ny1, nx1 = free.shape
    lab = np.full(free.shape, -1, dtype=np.int64)
    fl = free.ravel()
    lb = lab.ravel()
    n = 0
    for start in np.flatnonzero(fl).tolist():
        if lb[start] >= 0:
            continue
        lb[start] = n
        stack = [start]
        while stack:
            k = stack.pop()
            r, c = divmod(k, nx1)
            if c > 0 and fl[k - 1] and lb[k - 1] < 0:
                lb[k - 1] = n
                stack.append(k - 1)
            if c < nx1 - 1 and fl[k + 1] and lb[k + 1] < 0:
                lb[k + 1] = n
                stack.append(k + 1)
            if r > 0 and fl[k - nx1] and lb[k - nx1] < 0:
                lb[k - nx1] = n
                stack.append(k - nx1)
            if r < ny1 - 1 and fl[k + nx1] and lb[k + nx1] < 0:
                lb[k + nx1] = n
                stack.append(k + nx1)
        n += 1
    return lab, n


def _chamfer(region, seed):
    """Distance (in cells, chamfer 1/√2) of every ``region`` cell from the
    ``seed`` cells — two raster passes."""
    import numpy as np
    INF = 1e18
    d = np.where(seed, 0.0, INF)
    ny1, nx1 = d.shape
    r2 = math.sqrt(2.0)
    D = d.tolist()
    R = (region | seed).tolist()
    for i in range(ny1):
        row, up = D[i], D[i - 1] if i else None
        for j in range(nx1):
            if not R[i][j]:
                continue
            v = row[j]
            if j and row[j - 1] + 1 < v:
                v = row[j - 1] + 1
            if up is not None:
                if up[j] + 1 < v:
                    v = up[j] + 1
                if j and up[j - 1] + r2 < v:
                    v = up[j - 1] + r2
                if j < nx1 - 1 and up[j + 1] + r2 < v:
                    v = up[j + 1] + r2
            row[j] = v
    for i in range(ny1 - 1, -1, -1):
        row, dn = D[i], D[i + 1] if i < ny1 - 1 else None
        for j in range(nx1 - 1, -1, -1):
            if not R[i][j]:
                continue
            v = row[j]
            if j < nx1 - 1 and row[j + 1] + 1 < v:
                v = row[j + 1] + 1
            if dn is not None:
                if dn[j] + 1 < v:
                    v = dn[j] + 1
                if j < nx1 - 1 and dn[j + 1] + r2 < v:
                    v = dn[j + 1] + r2
                if j and dn[j - 1] + r2 < v:
                    v = dn[j - 1] + r2
            row[j] = v
    return np.asarray(D)


def round_extrema(Z, fixed, h):
    """Summits and pits: the harmonic solution leaves the area inside the
    highest (lowest) closed contour flat. Each such area is lifted (lowered)
    into a dome that leaves the contour with the slope the terrain has just
    outside it and flattens out at the top:

        z = L ± s · (d − d² / 2D)

    d = distance from the contour, D = the largest d in the area, s = the
    mean slope in a ring just outside the contour. Areas open to the grid
    border are left as they are (no way to tell up from down there)."""
    import numpy as np
    ny1, nx1 = Z.shape
    lab, n = _components(~fixed)
    if n == 0:
        return Z
    gy, gx = np.gradient(Z, h)
    slope = np.hypot(gx, gy)
    Z = Z.copy()
    for k in range(n):
        reg = lab == k
        ys, xs = np.nonzero(reg)
        if (ys.min() == 0 or xs.min() == 0 or ys.max() == ny1 - 1
                or xs.max() == nx1 - 1):
            continue                                    # open to the border
        y0, y1 = max(ys.min() - 3, 0), min(ys.max() + 4, ny1)
        x0, x1 = max(xs.min() - 3, 0), min(xs.max() + 4, nx1)
        R = reg[y0:y1, x0:x1]
        F = fixed[y0:y1, x0:x1]
        P = np.pad(R, 1)
        near = (P[:-2, 1:-1] | P[2:, 1:-1] | P[1:-1, :-2] | P[1:-1, 2:]
                | P[:-2, :-2] | P[:-2, 2:] | P[2:, :-2] | P[2:, 2:])
        border = near & F & ~R                          # its contour nodes
        if not border.any():
            continue
        zb = Z[y0:y1, x0:x1][border]
        L = float(np.median(zb))
        if float(zb.max() - zb.min()) > 1e-6 * max(1.0, abs(L)):
            continue                                    # bounded by >1 level
        # A ring of free nodes just outside the contour: which way is down,
        # and how steep.
        Pb = np.pad(border, 2)
        ring = np.zeros_like(R)
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                ring |= Pb[2 + dy:Pb.shape[0] - 2 + dy, 2 + dx:Pb.shape[1] - 2 + dx]
        ring &= ~R & ~F
        if not ring.any():
            continue
        zo = Z[y0:y1, x0:x1][ring]
        sgn = 1.0 if float(zo.mean()) < L else -1.0     # summit / pit
        s = float(slope[y0:y1, x0:x1][ring].mean())
        if s <= 0:
            continue
        d = _chamfer(R, border) * h
        dmax = float(d[R].max())
        if dmax <= 0:
            continue
        dd = d[R]
        sub = Z[y0:y1, x0:x1]
        sub[R] = L + sgn * s * (dd - dd * dd / (2.0 * dmax))
    return Z


def largest_inner_rect(hull, res=400):
    """The largest axis-aligned rectangle inside the convex polygon
    ``hull`` → (x0, y0, x1, y1). Rasterised (``res`` nodes on the long
    side) + the classic largest-rectangle-in-a-histogram per row; the four
    corners are hull nodes, so the rectangle lies inside the hull."""
    import numpy as np
    hx = [q[0] for q in hull]
    hy = [q[1] for q in hull]
    bx0, bx1, by0, by1 = min(hx), max(hx), min(hy), max(hy)
    step = max(bx1 - bx0, by1 - by0) / res
    xs = bx0 + np.arange(int(math.floor((bx1 - bx0) / step)) + 1) * step
    ys = by0 + np.arange(int(math.floor((by1 - by0) / step)) + 1) * step
    X, Y = np.meshgrid(xs, ys)
    M = _inside_convex(hull, X, Y, step * 1e-6)
    ny1, nx1 = M.shape
    hgt = np.zeros(nx1, dtype=np.int64)
    best = (0.0, None)
    for i in range(ny1):
        hgt = np.where(M[i], hgt + 1, 0)
        H = hgt.tolist() + [0]
        stack = []
        for j, hj in enumerate(H):
            start = j
            while stack and stack[-1][1] >= hj:
                s0, sh = stack.pop()
                w = j - s0                       # nodes
                area = (w - 1) * (sh - 1)        # cells
                if sh >= 2 and w >= 2 and area > best[0]:
                    best = (area, (s0, i - sh + 1, j - 1, i))
                start = s0
            stack.append((start, hj))
    if best[1] is None:
        raise TopoError("No rectangle fits inside the data.")
    j0, i0, j1, i1 = best[1]
    return (float(xs[j0]), float(ys[i0]), float(xs[j1]), float(ys[i1]))


def clip_tin_to_rect(V, T, rect):
    """Cut a TIN at an axis-aligned rectangle; new rim vertices take their
    height from the triangle they lie in."""
    import numpy as np
    x0, y0, x1, y1 = rect
    A, B, C = V[T[:, 0]], V[T[:, 1]], V[T[:, 2]]
    tx0 = np.minimum(np.minimum(A[:, 0], B[:, 0]), C[:, 0])
    tx1 = np.maximum(np.maximum(A[:, 0], B[:, 0]), C[:, 0])
    ty0 = np.minimum(np.minimum(A[:, 1], B[:, 1]), C[:, 1])
    ty1 = np.maximum(np.maximum(A[:, 1], B[:, 1]), C[:, 1])
    inside = (tx0 >= x0) & (tx1 <= x1) & (ty0 >= y0) & (ty1 <= y1)
    outside = (tx1 <= x0) | (tx0 >= x1) | (ty1 <= y0) | (ty0 >= y1)
    keep = [T[inside]]
    rect_poly = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    extra_v, extra_t = [], []
    base = len(V)
    for t in np.nonzero(~inside & ~outside)[0].tolist():
        a, b, c = T[t].tolist()
        pa, pb, pc = V[a], V[b], V[c]
        poly = _clip_convex([(pa[0], pa[1]), (pb[0], pb[1]), (pc[0], pc[1])],
                            rect_poly)
        if len(poly) < 3:
            continue
        det = ((pb[1] - pc[1]) * (pa[0] - pc[0])
               + (pc[0] - pb[0]) * (pa[1] - pc[1]))
        if abs(det) < 1e-18:
            continue
        ids = []
        for (px, py) in poly:
            l1 = ((pb[1] - pc[1]) * (px - pc[0]) + (pc[0] - pb[0]) * (py - pc[1])) / det
            l2 = ((pc[1] - pa[1]) * (px - pc[0]) + (pa[0] - pc[0]) * (py - pc[1])) / det
            z = l1 * pa[2] + l2 * pb[2] + (1 - l1 - l2) * pc[2]
            ids.append(base + len(extra_v))
            extra_v.append((px, py, z))
        for k in range(1, len(ids) - 1):
            extra_t.append((ids[0], ids[k], ids[k + 1]))
    if extra_v:
        V = np.vstack([V, np.asarray(extra_v)])
        keep.append(np.asarray(extra_t, dtype=np.int64))
    T2 = np.vstack([k_.reshape(-1, 3) for k_ in keep]).astype(np.int64)
    span = max(x1 - x0, y1 - y0)
    return weld(V, T2, span * 1e-9)


def rim_points(V, spacing, k=12):
    """Extra points along the bounding box (corners included), their height
    by inverse-distance weighting of the ``k`` nearest data points — the
    surface is carried out to a full rectangle."""
    import numpy as np
    x0, y0 = V[:, 0].min(), V[:, 1].min()
    x1, y1 = V[:, 0].max(), V[:, 1].max()
    out = []
    for (ax, ay, bx, by) in ((x0, y0, x1, y0), (x1, y0, x1, y1),
                             (x1, y1, x0, y1), (x0, y1, x0, y0)):
        L = math.hypot(bx - ax, by - ay)
        m = max(1, int(math.ceil(L / spacing)))
        for i in range(m):                       # end = next side's start
            t = i / m
            out.append((ax + (bx - ax) * t, ay + (by - ay) * t))
    R = np.asarray(out, dtype=float)
    k = min(k, len(V))
    Z = np.empty(len(R))
    for s0 in range(0, len(R), 64):
        r = R[s0:s0 + 64]
        d2 = ((r[:, None, 0] - V[None, :, 0]) ** 2
              + (r[:, None, 1] - V[None, :, 1]) ** 2)
        idx = np.argpartition(d2, k - 1, axis=1)[:, :k]
        dk = np.take_along_axis(d2, idx, 1)
        w = 1.0 / np.maximum(dk, 1e-12)
        Z[s0:s0 + 64] = (w * V[idx, 2]).sum(1) / w.sum(1)
    pts = np.column_stack([R, Z])
    # Drop rim points that coincide with data points.
    key = {(round(x, 6), round(y, 6)) for x, y in V[:, :2].tolist()}
    keep = [i for i, (x, y) in enumerate(R.tolist())
            if (round(x, 6), round(y, 6)) not in key]
    return pts[keep]


def _box_blur(A, r, axis):
    """Moving average of width 2r+1 along ``axis`` (edges repeated)."""
    import numpy as np
    if r <= 0:
        return A
    pad = [(0, 0), (0, 0)]
    pad[axis] = (r + 1, r)
    c = np.cumsum(np.pad(A, pad, mode="edge"), axis=axis)
    n = A.shape[axis]
    hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
    lo = np.take(c, np.arange(0, n), axis=axis)
    return (hi - lo) / (2 * r + 1)


def _gauss(A, sigma_cells):
    """Gaussian blur ≈ three box blurs (fast at any radius)."""
    r = int(round((math.sqrt(4.0 * sigma_cells ** 2 + 1.0) - 1.0) / 2.0))
    for _ in range(3):
        A = _box_blur(_box_blur(A, r, 0), r, 1)
    return A


def smooth_surface(Z, fixed, vals, radius, h, iters=3):
    """«Perfect» instead of «raw»: blur away the creases the contours leave
    in the surface, then pull it back towards the contours (the residual at
    the contour nodes, spread out and blurred the same way). The surface no
    longer passes exactly through every line — a few centimetres off —
    but has no kinks, and real slopes have none either."""
    if radius <= 0:
        return Z
    sig = radius / h
    Zs = _gauss(Z, sig)
    for _ in range(iters):
        R = Z * 0.0
        R[fixed] = (vals - Zs)[fixed]
        C = _relax(R, fixed, 300, 1.9, 1e-7)
        Zs = Zs + _gauss(C, sig)
    return Zs


def grid_dims(bounds, p):
    """``(h, nx, ny)`` for the bounds ``(x0, y0, x1, y1)``."""
    x0, y0, x1, y1 = bounds
    w, d = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    if p["res_mode"] == "size":
        h = min(max(p["cell_size"], max(w, d) / MAX_CELLS_SIDE),
                max(w, d) / MIN_CELLS_SIDE)
    else:
        h = max(w, d) / p["cells"]
    nx = max(1, min(MAX_CELLS_SIDE, math.ceil(w / h - 1e-9)))
    ny = max(1, min(MAX_CELLS_SIDE, math.ceil(d / h - 1e-9)))
    return h, nx, ny


def estimate_triangles(segs, p):
    """Terrain triangles the grid will give (before anything is computed):
    2 per cell, times the share of the bounding box the hull covers."""
    import numpy as np
    bounds = contour_bounds(segs)
    h, nx, ny = grid_dims(bounds, p)
    fill = 1.0
    box = max((bounds[2] - bounds[0]) * (bounds[3] - bounds[1]), 1e-12)
    if p["boundary"] in ("hull", "cut"):
        S = np.asarray(segs, dtype=float)
        hull = convex_hull(np.round(np.concatenate([S[:, 0:2], S[:, 3:5]]), 9))
        if len(hull) >= 3:
            if p["boundary"] == "cut":
                r = largest_inner_rect(hull, 200)
                fill = min(1.0, (r[2] - r[0]) * (r[3] - r[1]) / box)
            else:
                a = 0.0
                for i in range(len(hull)):
                    x0, y0 = hull[i]
                    x1, y1 = hull[(i + 1) % len(hull)]
                    a += x0 * y1 - x1 * y0
                fill = min(1.0, abs(a) * 0.5 / box)
    return int(2 * nx * ny * fill), (h, nx, ny)


def check_size(n, force=False):
    if n > MAX_TRIANGLES and not force:
        raise TopoError(
            f"About {n:,} triangles — the limit is {MAX_TRIANGLES:,} "
            f"(each one needs about 2 KB of memory in IngeTrazo). "
            "Use fewer cells or a larger cell size.")


def contour_bounds(segs):
    import numpy as np
    S = np.asarray(segs, dtype=float)
    xs = np.concatenate([S[:, 0], S[:, 3]])
    ys = np.concatenate([S[:, 1], S[:, 4]])
    return float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())


def terrain_from_contours(segs, p):
    """``(V (k,3), T (m,3) CCW triangles)`` of the terrain."""
    import numpy as np
    S = np.asarray(segs, dtype=float)
    if len(S) == 0:
        raise TopoError("No contour lines in the selection.")
    zs = S[:, [2, 5]]
    if float(zs.max() - zs.min()) < 1e-6:
        raise TopoError(
            "All contours lie at the same altitude — give them their heights "
            "first with «Edit Contours».")
    check_size(estimate_triangles(segs, p)[0], p.get("force", False))
    bounds = contour_bounds(segs)
    h, nx, ny = grid_dims(bounds, p)
    x0, y0 = bounds[0], bounds[1]
    Z, fixed = solve_height_grid(S, x0, y0, h, nx, ny)
    if p["peaks"] == "round":
        Z = round_extrema(Z, fixed, h)
    if p.get("smooth_r", 0.0) > 0:
        _fx, vals = _rasterize(S, x0, y0, h, nx, ny)
        Z = smooth_surface(Z, fixed, vals, p["smooth_r"], h)

    xs = x0 + np.arange(nx + 1) * h
    ys = y0 + np.arange(ny + 1) * h
    X, Y = np.meshgrid(xs, ys)

    if p["boundary"] in ("hull", "cut"):
        xy = np.concatenate([S[:, 0:2], S[:, 3:5]])
        hull = convex_hull(np.round(xy, 9))
        if len(hull) < 3:
            raise TopoError("The contours do not span an area.")
        if p["boundary"] == "cut":
            rx0, ry0, rx1, ry1 = largest_inner_rect(hull)
            hull = [(rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1)]
    else:
        hull = [(bounds[0], bounds[1]), (bounds[2], bounds[1]),
                (bounds[2], bounds[3]), (bounds[0], bounds[3])]

    eps = h * 1e-7
    inside = _inside_convex(hull, X, Y, eps)
    full = inside[:-1, :-1] & inside[:-1, 1:] & inside[1:, :-1] & inside[1:, 1:]

    # Full cells: two triangles each, split along the diagonal whose ends
    # are closer in height (follows ridges and valleys).
    idx = np.arange((ny + 1) * (nx + 1)).reshape(ny + 1, nx + 1)
    a = idx[:-1, :-1][full]
    b = idx[:-1, 1:][full]
    c = idx[1:, 1:][full]
    d = idx[1:, :-1][full]
    Zf = Z.ravel()
    diag_ac = np.abs(Zf[a] - Zf[c]) <= np.abs(Zf[b] - Zf[d])
    # Both pairs are fans from their first vertex, so a cell can later be
    # given back as ONE quad (IngeTrazo draws a convex quad as the same fan).
    t1 = np.where(diag_ac[:, None], np.stack([a, b, c], 1), np.stack([b, c, d], 1))
    t2 = np.where(diag_ac[:, None], np.stack([a, c, d], 1), np.stack([b, d, a], 1))
    V = np.column_stack([X.ravel(), Y.ravel(), Zf])
    tris = [t1, t2]
    nfull = len(a)
    cells = [np.arange(nfull), np.arange(nfull)]
    next_cell = nfull

    # Partial cells along the boundary: clip the square, fan-triangulate.
    corner_in = (inside[:-1, :-1].astype(int) + inside[:-1, 1:] +
                 inside[1:, :-1] + inside[1:, 1:])
    # Partial cells: 1–3 corners inside, or crossed by the hull's outline
    # (a cell with no corner inside can still hold a sharp hull corner).
    part = (corner_in > 0) & (corner_in < 4)
    hp = np.asarray(hull + hull[:1], dtype=float)
    for k in range(len(hull)):
        (ax, ay), (bx, by) = hp[k], hp[k + 1]
        ns = int(math.ceil(math.hypot(bx - ax, by - ay) / (h * 0.25))) + 1
        t = np.linspace(0.0, 1.0, ns)
        cx_ = np.floor((ax + (bx - ax) * t - x0) / h).astype(np.int64)
        cy_ = np.floor((ay + (by - ay) * t - y0) / h).astype(np.int64)
        ok = (cx_ >= 0) & (cx_ < nx) & (cy_ >= 0) & (cy_ < ny)
        part[cy_[ok], cx_[ok]] = True
    part &= ~full
    extra_v = []
    extra_t = []
    extra_c = []
    base = len(V)
    iy_all, ix_all = np.nonzero(part)
    for iy, ix in zip(iy_all.tolist(), ix_all.tolist()):
        cx0, cy0 = x0 + ix * h, y0 + iy * h
        sq = [(cx0, cy0), (cx0 + h, cy0), (cx0 + h, cy0 + h), (cx0, cy0 + h)]
        poly = _clip_convex(sq, hull)
        if len(poly) < 3:
            continue
        area = 0.0
        for k in range(len(poly)):
            area += (poly[k][0] * poly[(k + 1) % len(poly)][1]
                     - poly[(k + 1) % len(poly)][0] * poly[k][1])
        if area * 0.5 < h * h * 1e-6:
            continue
        z00, z10 = Z[iy, ix], Z[iy, ix + 1]
        z01, z11 = Z[iy + 1, ix], Z[iy + 1, ix + 1]
        ids = []
        for (px, py) in poly:
            fu = min(max((px - cx0) / h, 0.0), 1.0)
            fv = min(max((py - cy0) / h, 0.0), 1.0)
            z = (z00 * (1 - fu) * (1 - fv) + z10 * fu * (1 - fv)
                 + z01 * (1 - fu) * fv + z11 * fu * fv)
            ids.append(base + len(extra_v))
            extra_v.append((px, py, z))
        for k in range(1, len(ids) - 1):
            extra_t.append((ids[0], ids[k], ids[k + 1]))
            extra_c.append(next_cell)
        next_cell += 1
    if extra_v:
        V = np.vstack([V, np.asarray(extra_v)])
        tris.append(np.asarray(extra_t, dtype=np.int64).reshape(-1, 3))
        cells.append(np.asarray(extra_c, dtype=np.int64))
    T = np.vstack([t.reshape(-1, 3) for t in tris]).astype(np.int64)
    C = np.concatenate(cells).astype(np.int64)
    V, T, ok = weld(V, T, h * 1e-6, with_mask=True)
    return V, T, C[ok]


# ---------------------------------------------------------------------------
# Points → Delaunay TIN (Bowyer–Watson, numpy-vectorised circle test)
# ---------------------------------------------------------------------------

def _circum(P, a, b, c):
    ax, ay = P[a]
    bx, by = P[b]
    cx, cy = P[c]
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-300:
        return (0.0, 0.0, math.inf)
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    return (ux, uy, (ax - ux) ** 2 + (ay - uy) ** 2)


def _incircle_ok(cx, cy, r2, px, py):
    return (cx - px) ** 2 + (cy - py) ** 2 < r2


def delaunay(xy):
    """Delaunay triangulation of (n, 2) points → (m, 3) CCW index array.

    Bowyer–Watson with a neighbour map: each point is found by walking from
    the last new triangle (points inserted in a snake order over a grid, so
    the walk is short) and only the triangles around it are tested — about
    linear time instead of quadratic."""
    import numpy as np
    xy = np.asarray(xy, dtype=float)
    n = len(xy)
    if n < 3:
        raise TopoError("At least three points are needed.")
    mn, mx = xy.min(0), xy.max(0)
    span = float(max(mx - mn)) or 1.0
    c = (mn + mx) / 2
    P = ((xy - c) / span).tolist()
    big = 1.0e4
    P += [[-big, -big], [big, -big], [0.0, big]]
    X = [q[0] for q in P]
    Y = [q[1] for q in P]

    tri = []          # [a, b, c] CCW, or None when deleted
    cc = []           # (cx, cy, r2)
    edge = {}         # directed edge (a, b) -> triangle id

    def circ(a, b, c3):
        ax, ay, bx, by, cx_, cy_ = X[a], Y[a], X[b], Y[b], X[c3], Y[c3]
        d = 2.0 * (ax * (by - cy_) + bx * (cy_ - ay) + cx_ * (ay - by))
        if abs(d) < 1e-300:
            return (0.0, 0.0, math.inf)
        a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx_ * cx_ + cy_ * cy_
        ux = (a2 * (by - cy_) + b2 * (cy_ - ay) + c2 * (ay - by)) / d
        uy = (a2 * (cx_ - bx) + b2 * (ax - cx_) + c2 * (bx - ax)) / d
        return (ux, uy, (ax - ux) ** 2 + (ay - uy) ** 2)

    def add(a, b, c3):
        t = len(tri)
        tri.append([a, b, c3])
        cc.append(circ(a, b, c3))
        edge[(a, b)] = t
        edge[(b, c3)] = t
        edge[(c3, a)] = t
        return t

    last = add(n, n + 1, n + 2)

    # Insertion order: snake over a √n × √n grid of buckets (locality).
    k = max(1, int(math.sqrt(n / 4.0)))
    gx = np.minimum((((xy[:, 0] - mn[0]) / (span or 1)) * k).astype(int), k - 1)
    gy = np.minimum((((xy[:, 1] - mn[1]) / (span or 1)) * k).astype(int), k - 1)
    gx = np.where(gy % 2 == 1, k - 1 - gx, gx)
    order = np.lexsort((xy[:, 0], gx, gy)).tolist()

    def orient(a, b, px, py):
        return (X[b] - X[a]) * (py - Y[a]) - (Y[b] - Y[a]) * (px - X[a])

    for i in order:
        px, py = X[i], Y[i]
        # 1. Walk to the triangle that holds the point.
        t = last
        if tri[t] is None:
            t = next(j for j in range(len(tri) - 1, -1, -1) if tri[j] is not None)
        steps = 0
        while True:
            a, b, c3 = tri[t]
            if orient(a, b, px, py) < 0:
                nt = edge.get((b, a))
            elif orient(b, c3, px, py) < 0:
                nt = edge.get((c3, b))
            elif orient(c3, a, px, py) < 0:
                nt = edge.get((a, c3))
            else:
                break
            steps += 1
            if nt is None or steps > 4 * len(tri) + 10:
                # Fallback (degenerate walk): any triangle whose circle
                # holds the point.
                nt = next(j for j, tt in enumerate(tri) if tt is not None
                          and _incircle_ok(*cc[j], px, py))
                t = nt
                break
            t = nt
        # 2. The cavity: triangles around it whose circle holds the point.
        bad = {t}
        stack = [t]
        while stack:
            u = stack.pop()
            a, b, c3 = tri[u]
            for e0, e1 in ((a, b), (b, c3), (c3, a)):
                v = edge.get((e1, e0))
                if v is not None and v not in bad:
                    cx_, cy_, r2 = cc[v]
                    if (cx_ - px) ** 2 + (cy_ - py) ** 2 < r2:
                        bad.add(v)
                        stack.append(v)
        # 3. Its rim, then re-triangulate as a fan to the point.
        rim = []
        for u in bad:
            a, b, c3 = tri[u]
            for e0, e1 in ((a, b), (b, c3), (c3, a)):
                if edge.get((e1, e0)) not in bad:
                    rim.append((e0, e1))
        for u in bad:
            a, b, c3 = tri[u]
            for e in ((a, b), (b, c3), (c3, a)):
                if edge.get(e) == u:
                    del edge[e]
            tri[u] = None
        for e0, e1 in rim:
            last = add(e0, e1, i)

    T = np.asarray([tt for tt in tri if tt is not None], dtype=np.int64)
    T = T[(T < n).all(1)]
    A, B, C = xy[T[:, 0]], xy[T[:, 1]], xy[T[:, 2]]
    cr = (B[:, 0] - A[:, 0]) * (C[:, 1] - A[:, 1]) - (B[:, 1] - A[:, 1]) * (C[:, 0] - A[:, 0])
    T[cr < 0] = T[cr < 0][:, [0, 2, 1]]
    return T[np.abs(cr) > span * span * 1e-14]


def trim_long_edges(V, T, max_len):
    """Peel rim triangles with an edge longer than ``max_len`` (a concave
    outline instead of the convex hull)."""
    import numpy as np
    if max_len <= 0 or len(T) == 0:
        return T
    T = T.copy()
    while True:
        e = np.concatenate([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]])
        k = np.sort(e, 1)
        _u, inv, cnt = np.unique(k, axis=0, return_inverse=True,
                                 return_counts=True)
        inv = inv.ravel()
        rim = (cnt[inv] == 1)
        L = np.hypot(*(V[e[:, 0], :2] - V[e[:, 1], :2]).T)
        bad_e = rim & (L > max_len)
        m = len(T)
        bad_t = bad_e[:m] | bad_e[m:2 * m] | bad_e[2 * m:]
        if not bad_t.any():
            return T
        T = T[~bad_t]
        if len(T) == 0:
            raise TopoError("Max. edge length removed every triangle — "
                            "increase it or set it to 0.")


def peel_slivers(V, T, rel=0.02, max_nz=0.5):
    """Peel needle triangles off the rim: the corner opposite a rim edge
    lies almost ON that edge (closer than ``rel`` × the typical point
    spacing) and the face is steep (normal z < ``max_nz``). Points lying
    nearly in a line on the outline make such slivers; their steep, twisted
    faces show as creases. Long flat rim triangles stay."""
    import numpy as np
    if len(T) == 0:
        return T
    used = np.unique(T.ravel())
    ext = V[used, :2].max(0) - V[used, :2].min(0)
    spacing = math.sqrt(max(float(ext[0] * ext[1]), 1e-12) / max(len(used), 1))
    tol = rel * spacing
    T = T.copy()
    for _ in range(50):
        m = len(T)
        e = np.concatenate([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]])
        opp = np.concatenate([T[:, 2], T[:, 0], T[:, 1]])
        k = np.sort(e, 1)
        _u, inv, cnt = np.unique(k, axis=0, return_inverse=True, return_counts=True)
        rim = cnt[inv.ravel()] == 1
        a, b, c = V[e[:, 0], :2], V[e[:, 1], :2], V[opp, :2]
        d = b - a
        L = np.maximum(np.hypot(*d.T), 1e-300)
        dist = np.abs(d[:, 0] * (c[:, 1] - a[:, 1]) - d[:, 1] * (c[:, 0] - a[:, 0])) / L
        thin = rim & (dist < tol)
        n = np.cross(V[T[:, 1]] - V[T[:, 0]], V[T[:, 2]] - V[T[:, 0]])
        nz = np.abs(n[:, 2]) / np.maximum(np.linalg.norm(n, axis=1), 1e-300)
        bad = (thin[:m] | thin[m:2 * m] | thin[2 * m:]) & (nz < max_nz)
        if not bad.any() or bad.all():
            return T
        T = T[~bad]
    return T


def estimate_point_triangles(n_points):
    """A Delaunay TIN of n points has ≈ 2n triangles."""
    return max(0, 2 * int(n_points) - 2)


def terrain_from_points(points, p):
    import numpy as np
    V = np.asarray(points, dtype=float)
    if len(V) < 3:
        raise TopoError("Select at least three points (guide points, "
                        "vertices or survey points).")
    check_size(estimate_point_triangles(len(V)), p.get("force", False))
    mode = p["boundary"]
    if mode == "box":
        ext = V[:, :2].max(0) - V[:, :2].min(0)
        area = float(ext[0] * ext[1]) or float(max(ext)) ** 2 or 1.0
        spacing = max(math.sqrt(area / len(V)) * 1.5, float(max(ext)) / 400)
        V = np.vstack([V, rim_points(V, spacing)])
    T = delaunay(V[:, :2])
    if len(T) == 0:
        raise TopoError("The points are collinear — no surface.")
    T = peel_slivers(V, T)
    if mode == "hull":
        T = trim_long_edges(V, T, p["max_edge"])
    elif mode == "cut":
        hull = convex_hull(np.round(V[:, :2], 9))
        V, T = clip_tin_to_rect(V, T, largest_inner_rect(hull))
    return V, T


def weld(V, T, tol, with_mask=False):
    """Merge coincident vertices; drop degenerate triangles."""
    import numpy as np
    key = np.round(V / max(tol, 1e-9)).astype(np.int64)
    _u, first, inv = np.unique(key, axis=0, return_index=True,
                               return_inverse=True)
    inv = inv.ravel()
    V2 = V[first]
    T2 = inv[T]
    ok = (T2[:, 0] != T2[:, 1]) & (T2[:, 1] != T2[:, 2]) & (T2[:, 0] != T2[:, 2])
    if with_mask:
        return V2, T2[ok], ok
    return V2, T2[ok]


# ---------------------------------------------------------------------------
# Skirt, bottom, the group
# ---------------------------------------------------------------------------

def rim_loops(T):
    """Directed rim edges (interior on the left) chained into loops."""
    import numpy as np
    e = np.concatenate([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]])
    k = np.sort(e, 1)
    _u, inv, cnt = np.unique(k, axis=0, return_inverse=True, return_counts=True)
    rim = e[cnt[inv.ravel()] == 1]
    nxt: dict = {}
    for a, b in rim.tolist():
        nxt.setdefault(a, []).append(b)
    loops = []
    used = set()
    for a, b in rim.tolist():
        if (a, b) in used:
            continue
        loop = [a]
        cur, to = a, b
        while (cur, to) not in used:
            used.add((cur, to))
            loop.append(to)
            cur = to
            outs = [x for x in nxt.get(cur, []) if (cur, x) not in used]
            if not outs:
                break
            to = outs[0]
        if loop[-1] == loop[0]:
            loop.pop()
        loops.append(loop)
    return rim, loops


def cells_to_polys(T, C):
    """Triangles that fan from one cell (same id in ``C``, consecutive) →
    one polygon per cell: a quad for a full grid cell, the clipped polygon
    on the rim. IngeTrazo draws a convex polygon as the fan from its first
    vertex — exactly the triangles it was made of."""
    import numpy as np
    order = np.argsort(C, kind="stable")      # a cell's fan, in fan order
    T, C = T[order], C[order]
    polys = []
    cur, poly = None, None
    for (a, b, c), cid in zip(T.tolist(), C.tolist()):
        if cid == cur and poly is not None and poly[0] == a and poly[-1] == b:
            poly.append(c)
            continue
        if poly is not None:
            polys.append(poly)
        cur, poly = cid, [a, b, c]
    if poly is not None:
        polys.append(poly)
    return polys


def build_polygons(V, T, p, segs=None):
    """Extra polygons (skirt quads, bottom loops) as ``(rings, kinds)`` and
    extra edges — the terrain triangles themselves stay arrays."""
    import numpy as np
    polys, kinds = [], []
    zmin = float(V[:, 2].min())
    zmax = float(V[:, 2].max())
    base = zmin - p["skirt_depth"]
    edges = []
    if p["skirt"]:
        rim, loops = rim_loops(T)
        if p["skirt_depth"] > 1e-9:
            for a, b in rim.tolist():
                A, B = V[a].tolist(), V[b].tolist()
                polys.append([tuple(B), tuple(A), (A[0], A[1], base),
                              (B[0], B[1], base)])
                kinds.append("skirt")
        if p["bottom"]:
            for loop in loops:
                if len(loop) < 3:
                    continue
                xy = V[loop, :2]
                area = 0.5 * float(np.sum(xy[:, 0] * np.roll(xy[:, 1], -1)
                                          - np.roll(xy[:, 0], -1) * xy[:, 1]))
                if area <= 0:
                    continue                    # a hole in the rim
                polys.append([(float(V[i, 0]), float(V[i, 1]), base)
                              for i in reversed(loop)])
                kinds.append("bottom")
    map_z = base if p["skirt"] else zmin - max(1.0, 0.05 * (zmax - zmin))
    if segs:
        for s in segs:
            if p.get("contours"):
                edges.append((tuple(s[:3]), tuple(s[3:])))
            if p.get("map"):
                edges.append(((s[0], s[1], map_z), (s[3], s[4], map_z)))
    return polys, kinds, edges


def build_group(V, T, p, data, name="Terrain", C=None):
    """The terrain as a new classic Group (mesh in world coordinates)."""
    import numpy as np
    from PySide6.QtGui import QVector3D
    from core.group import Group
    from core.mesh import Mesh

    check_size(len(T), p.get("force", False))
    segs = data.get("segs") if data.get("mode") == "contours" else None
    polys, kinds, edges = build_polygons(V, T, p, segs)
    if C is not None and p.get("quads"):
        tp = cells_to_polys(T, C)
        pos = V[np.concatenate([np.asarray(q, dtype=np.int64) for q in tp])]
        sizes = np.asarray([len(q) for q in tp], dtype=np.int64)
    else:
        pos = V[T].reshape(-1, 3)
        sizes = np.full(len(T), 3, dtype=np.int64)
    nt = len(sizes)
    if polys:
        pos = np.vstack([pos, np.asarray([q for r in polys for q in r],
                                         dtype=float)])
        sizes = np.concatenate([sizes, np.asarray([len(r) for r in polys],
                                                  dtype=np.int64)])
    mesh = Mesh()
    faces = mesh.add_faces_bulk(np.ascontiguousarray(pos, dtype=float), sizes,
                                np.ones(len(sizes), dtype=np.int64))
    if p["soft"]:
        kind = {id(f): ("terrain" if i < nt else kinds[i - nt])
                for i, f in enumerate(faces)}
        for e in mesh.edges:
            fs = e.faces
            if len(fs) >= 2:
                k0 = kind.get(id(fs[0]))
                if k0 in ("terrain", "skirt") and all(
                        kind.get(id(f)) == k0 for f in fs[1:]):
                    e.soft = True
    for a, b in edges:
        try:
            mesh.add_edge(QVector3D(*a), QVector3D(*b))
        except ValueError:
            pass
    g = Group(mesh=mesh, name=name)
    g.ext = {KEY: data}
    g_faces = nt
    return g, g_faces


def make_terrain(data, p, name="Terrain"):
    """Source data (``{"mode", "segs"|"points"}``) + params →
    ``(Group, (triangles, seconds))``."""
    p = normalize_params(p)
    t0 = time.perf_counter()
    C = None
    if data["mode"] == "contours":
        V, T, C = terrain_from_contours(data["segs"], p)
    else:
        V, T = terrain_from_points(data["points"], p)
    rec = {"mode": data["mode"], "version": VERSION,
           "params": {k: v for k, v in p.items() if k != "force"}}
    if data["mode"] == "contours":
        rec["segs"] = [[round(float(v), 6) for v in s] for s in data["segs"]]
        if data.get("cset") is not None:
            rec["lines"] = data["cset"].to_record()
    else:
        rec["points"] = [[round(float(v), 6) for v in q] for q in data["points"]]
        if data.get("source"):
            rec["source"] = data["source"]
    g, nfaces = build_group(V, T, p, rec, name, C)
    unit = "quads" if (C is not None and p.get("quads")) else "triangles"
    return g, (nfaces, time.perf_counter() - t0, unit)


# ---------------------------------------------------------------------------
# Contour set — the lines the Altitude Editor works on
# ---------------------------------------------------------------------------

def _dp_keep(P, tol):
    """Douglas–Peucker on the XY of an open polyline → kept indices."""
    import numpy as np
    n = len(P)
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        seg = P[b, :2] - P[a, :2]
        L = float(np.hypot(*seg))
        q = P[a + 1:b, :2] - P[a, :2]
        if L < 1e-12:
            d = np.hypot(q[:, 0], q[:, 1])
        else:
            d = np.abs(q[:, 0] * seg[1] - q[:, 1] * seg[0]) / L
        k = int(np.argmax(d))
        if d[k] > tol:
            m = a + 1 + k
            keep[m] = True
            stack.append((a, m))
            stack.append((m, b))
    return keep


def simplify_line(xyz, tol, closed):
    """Fewer vertices, same shape: drop the ones closer than ``tol`` to the
    line through their neighbours (Douglas–Peucker, in plan)."""
    import numpy as np
    if tol <= 0 or len(xyz) < 3:
        return xyz
    if closed:
        P = xyz[:-1] if np.allclose(xyz[0], xyz[-1]) else xyz
        if len(P) < 4:
            return xyz
        far = int(np.argmax(np.hypot(*(P[:, :2] - P[0, :2]).T)))
        A = P[:far + 1]
        B = np.vstack([P[far:], P[:1]])
        ka, kb = _dp_keep(A, tol), _dp_keep(B, tol)
        out = np.vstack([A[ka], B[kb][1:]])
        if len(out) < 4:                  # keep at least a triangle
            return xyz
        return out
    return xyz[_dp_keep(xyz, tol)]


def smooth_line(xyz, passes, closed):
    """Remove small zigzags without shrinking the line: Taubin smoothing
    (a step towards the neighbours, then a slightly larger one back).
    Open lines keep their end points."""
    import numpy as np
    if passes <= 0 or len(xyz) < 3:
        return xyz
    loop = closed and np.allclose(xyz[0], xyz[-1])
    P = xyz[:-1].copy() if loop else xyz.copy()
    if len(P) < 3:
        return xyz
    for _ in range(int(passes)):
        for f in (0.5, -0.53):
            if closed:
                avg = (np.roll(P, 1, 0) + np.roll(P, -1, 0)) * 0.5
                P = P + f * (avg - P)
            else:
                avg = (P[:-2] + P[2:]) * 0.5
                P[1:-1] = P[1:-1] + f * (avg - P[1:-1])
    return np.vstack([P, P[:1]]) if loop else P


def line_length(xyz):
    import numpy as np
    return float(np.sum(np.hypot(*np.diff(xyz[:, :2], axis=0).T)))


class ContourSet:
    """The contour lines of one terrain: each line keeps its original
    vertices; ``alt`` (an altitude the user gave it, or None = keep its own
    heights) and ``on`` (included or not) are the edits."""

    def __init__(self, lines):
        import numpy as np
        self.lines = []
        for ln in lines:
            xyz = np.asarray(ln["xyz"], dtype=float).reshape(-1, 3)
            if len(xyz) < 2:
                continue
            closed = bool(ln.get("closed", np.allclose(xyz[0], xyz[-1])))
            alt = ln.get("alt")
            self.lines.append({"xyz": xyz, "closed": closed,
                               "alt": None if alt is None else float(alt),
                               "on": bool(ln.get("on", True))})
        self.clean = {"simplify": 0.0, "smooth": 0, "min_len": 0.0}
        self._geo = {}

    def set_clean(self, simplify=0.0, smooth=0, min_len=0.0):
        """Clean-up settings (metres / passes); True when they changed."""
        new = {"simplify": max(0.0, float(simplify)),
               "smooth": max(0, int(smooth)),
               "min_len": max(0.0, float(min_len))}
        if new == self.clean:
            return False
        if (new["simplify"], new["smooth"]) != (self.clean["simplify"],
                                                self.clean["smooth"]):
            self._geo = {}
        self.clean = new
        return True

    def length(self, i):
        return line_length(self.lines[i]["xyz"])

    def is_short(self, i):
        m = self.clean["min_len"]
        return m > 0 and self.length(i) < m

    def active(self, i):
        return self.lines[i]["on"] and not self.is_short(i)

    def cleaned(self, i):
        """Smoothed and simplified vertices (own heights), cached."""
        g = self._geo.get(i)
        if g is None:
            ln = self.lines[i]
            g = smooth_line(ln["xyz"], self.clean["smooth"], ln["closed"])
            g = simplify_line(g, self.clean["simplify"], ln["closed"])
            self._geo[i] = g
        return g

    def geom(self, i):
        """What the terrain is built from: cleaned, at the effective height."""
        ln = self.lines[i]
        g = self.cleaned(i)
        if ln["alt"] is None:
            return g
        q = g.copy()
        q[:, 2] = ln["alt"]
        return q

    def stats(self):
        """(vertices before, after, short lines ignored) of the lines on."""
        before = after = short = 0
        for i, ln in enumerate(self.lines):
            if not ln["on"]:
                continue
            if self.is_short(i):
                short += 1
                continue
            before += len(ln["xyz"])
            after += len(self.cleaned(i))
        return before, after, short

    @classmethod
    def from_segs(cls, segs):
        import numpy as np
        out = []
        for pl in chain_segments(segs):
            xyz = np.asarray(pl, dtype=float)
            out.append({"xyz": xyz, "closed": len(xyz) > 2 and
                        bool(np.allclose(xyz[0], xyz[-1]))})
        # Longest first: the list reads from the main lines down.
        out.sort(key=lambda d: -float(np.sum(np.hypot(
            *np.diff(d["xyz"][:, :2], axis=0).T))))
        return cls(out)

    @classmethod
    def from_record(cls, rec):
        return cls(rec)

    def to_record(self):
        return [{"xyz": [[round(float(v), 4) for v in q] for q in ln["xyz"]],
                 "closed": ln["closed"], "alt": ln["alt"], "on": ln["on"]}
                for ln in self.lines]

    def __len__(self):
        return len(self.lines)

    def own_z(self, i):
        """The line's own (mean) height and whether it varies (3D line)."""
        z = self.lines[i]["xyz"][:, 2]
        return float(z.mean()), float(z.max() - z.min()) > 1e-3

    def altitude(self, i):
        ln = self.lines[i]
        return ln["alt"] if ln["alt"] is not None else self.own_z(i)[0]

    def xyz(self, i):
        """Vertices at the effective height."""
        ln = self.lines[i]
        if ln["alt"] is None:
            return ln["xyz"]
        q = ln["xyz"].copy()
        q[:, 2] = ln["alt"]
        return q

    def segs(self):
        out = []
        for i, ln in enumerate(self.lines):
            if not self.active(i):
                continue
            q = self.geom(i)
            for a, b in zip(q[:-1], q[1:]):
                if (a[0], a[1]) != (b[0], b[1]):
                    out.append((float(a[0]), float(a[1]), float(a[2]),
                                float(b[0]), float(b[1]), float(b[2])))
        return out

    def all_flat(self):
        """True when every included line sits at one height (a 2D DWG)."""
        zs = {round(self.altitude(i), 4) for i in range(len(self.lines))
              if self.active(i)}
        return len(zs) <= 1


def project_lines(cset, to_pixels):
    """Screen polylines of every line: ``[(px, py, ok) arrays]``."""
    out = []
    for i in range(len(cset)):
        px, py, front = to_pixels(cset.geom(i))
        out.append((px, py, front))
    return out


def pick_line(proj, x, y, tol=8.0):
    """Index of the line nearest to the pixel (within ``tol``), or None."""
    import numpy as np
    best, best_d = None, tol
    for i, (px, py, ok) in enumerate(proj):
        if len(px) < 2:
            continue
        ax, ay, bx, by = px[:-1], py[:-1], px[1:], py[1:]
        good = ok[:-1] & ok[1:]
        if not good.any():
            continue
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        t = np.clip(((x - ax) * dx + (y - ay) * dy) / np.where(L2 > 0, L2, 1),
                    0, 1)
        d = np.hypot(ax + t * dx - x, ay + t * dy - y)
        d = np.where(good, d, np.inf)
        m = float(d.min())
        if m < best_d:
            best, best_d = i, m
    return best


def profile_order(proj, p0, p1, only=None):
    """Lines crossed by the screen segment p0→p1, in order from p0 (each
    line once, at its first crossing)."""
    import numpy as np
    (x0, y0), (x1, y1) = p0, p1
    rx, ry = x1 - x0, y1 - y0
    hits = []
    for i, (px, py, ok) in enumerate(proj):
        if only is not None and i not in only:
            continue
        if len(px) < 2:
            continue
        ax, ay, bx, by = px[:-1], py[:-1], px[1:], py[1:]
        sx, sy = bx - ax, by - ay
        den = rx * sy - ry * sx
        with np.errstate(divide="ignore", invalid="ignore"):
            t = ((ax - x0) * sy - (ay - y0) * sx) / den
            u = ((ax - x0) * ry - (ay - y0) * rx) / den
        good = (ok[:-1] & ok[1:] & (np.abs(den) > 1e-12)
                & (t >= 0) & (t <= 1) & (u >= 0) & (u <= 1))
        if good.any():
            hits.append((float(t[good].min()), i))
    hits.sort()
    return [i for _t, i in hits]


#: The open contour editor (one at a time) — what the overlay draws and the
#: viewport clicks talk to.
_EDITOR = None
_APP = None


def _overlay(viewport, painter):
    ed = _EDITOR
    if ed is None or _APP is None:
        return
    try:
        ed.paint(viewport, painter)
    except RuntimeError:            # the editor's widgets are gone
        pass


def _pick(viewport, px, py):
    ed = _EDITOR
    if ed is None:
        return None
    return ed.pick(px, py)


def _on_pick(item):
    ed = _EDITOR
    if ed is not None and item is not None:
        ed.picked(item)


def _on_delete(item):
    ed = _EDITOR
    if ed is not None and isinstance(item, int):
        ed.exclude([item])


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------

def _make_command_class():
    from core.history import Command, InsertGroupCommand

    class TerrainCommand(Command):
        """Insert a new terrain, or replace ``old`` by ``new`` in place."""

        def __init__(self, new, old=None):
            self.new = new
            self.old = old
            self._insert = InsertGroupCommand(new) if old is None else None
            self._owner = None
            self._index = None

        def _owner_of(self, scene, g):
            if g in scene.groups:
                return scene.groups
            ctx = getattr(scene, "edit_group", None)
            kids = getattr(ctx, "children", None)
            if kids is not None and g in kids:
                return kids
            return None

        def do(self, scene):
            if self._insert is not None:
                self._insert.do(scene)
            else:
                owner = self._owner_of(scene, self.old)
                if owner is None:
                    raise RuntimeError("The terrain is no longer in the model.")
                i = owner.index(self.old)
                owner[i] = self.new
                self._owner, self._index = owner, i
                scene.selection.discard(self.old)
            scene.selection.clear()
            scene.selection.add(self.new)
            scene.version += 1

        def undo(self, scene):
            if self._insert is not None:
                self._insert.undo(scene)
            elif self._owner is not None and self.new in self._owner:
                self._owner[self._owner.index(self.new)] = self.old
            scene.selection.discard(self.new)
            if self.old is not None:
                scene.selection.add(self.old)
            scene.version += 1

    return TerrainCommand


_CMD = None


def run_terrain(viewport, data, p, old=None):
    """Build and insert (or replace ``old``) as one undo step. Returns the
    command; raises TopoError / RuntimeError."""
    global _CMD
    if _CMD is None:
        _CMD = _make_command_class()
    name = old.name if old is not None else _next_name(viewport.scene)
    g, stats = make_terrain(data, p, name)
    if old is not None:
        g.layer = old.layer
        g.material = getattr(old, "material", None)
    cmd = _CMD(g, old)
    cmd.stats = stats
    hist = viewport.history
    hist.execute(cmd)
    err = getattr(hist, "last_error", None)
    if err:
        raise RuntimeError(err)
    notify = getattr(viewport, "notify_scene_changed", None)
    if notify:
        notify()
    viewport.update()
    return cmd


def _next_name(scene):
    used = {g.name for g in scene.groups}
    if "Terrain" not in used:
        return "Terrain"
    n = 2
    while f"Terrain {n}" in used:
        n += 1
    return f"Terrain {n}"


# ---------------------------------------------------------------------------
# The dialog
# ---------------------------------------------------------------------------

def _unit():
    try:
        from core import units
        code = units.model_unit()
        short = {"in": "in", "in-frac": "in", "ft": "ft", "ft-in": "ft",
                 "ft-in-frac": "ft"}.get(code, code)
        return units.bare_number_scale(), short
    except Exception:  # noqa: BLE001
        return 1.0, "m"


def _fmt(v, scale, unit):
    U = _pesi3d_units()
    if U and not unit:                     # document units
        return U["len"](v)
    return f"{v / scale:,.2f} {unit}"


def _imperial_label(n):
    """« (1/4\" = 1'-0\")» for the 1:N of a common imperial scale."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    from fractions import Fraction
    if n in (8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 384):
        f = Fraction(12, n)
        txt = (f"{f.numerator}/{f.denominator}" if f.denominator > 1
               else str(f.numerator))
        if f > 1 and f.denominator > 1:
            w = f.numerator // f.denominator
            r = f - w
            txt = f"{w} {r.numerator}/{r.denominator}"
        return f' ({txt}" = 1\'-0")'
    if n % 12 == 0 and n >= 120:
        return f' (1" = {n // 12}\')'
    return ""


def _alt_txt(v, scale, dec=3):
    """An altitude for a table cell or a label: the document's units, or
    the bare number in the plain unit of older builds."""
    U = _pesi3d_units()
    if U:
        return U["len"](v, fine=True)
    return f"{v / scale:.{dec}f}"


def _alt_read(text, scale):
    """A typed altitude → metres, or None."""
    U = _pesi3d_units()
    if U:
        r = U["units"].parse(text, "length")
        return r.value if r.ok else None
    try:
        return float(text.replace(",", ".").split()[0]) * scale
    except (ValueError, IndexError):
        return None


def _make_editor_class():
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QFont, QPen
    from PySide6.QtWidgets import (QAbstractItemView, QCheckBox,
                                   QDoubleSpinBox, QGridLayout, QGroupBox,
                                   QHBoxLayout, QHeaderView, QLabel,
                                   QPushButton, QTableWidget,
                                   QTableWidgetItem, QVBoxLayout)

    class ContourEditor(QGroupBox):
        """Altitude Editor: the contour lines in a list and in the viewport
        — include/exclude, altitudes typed, clicked in order or along a
        profile."""

        COL_ON, COL_ALT, COL_INFO = 0, 1, 2

        def __init__(self, dialog, cset):
            super().__init__("Contours — Altitude Editor", dialog)
            self.dlg = dialog
            self.cset = cset
            self.scale_m, self.ulabel = dialog.scale_m, dialog.ulabel
            self.sel: set = set()
            self.mode = None              # None | "seq" | "profile"
            self.seq_k = 0
            self.prof_pts: list = []
            self._filling = False
            self._build()
            self.fill()

        # ---- UI ------------------------------------------------------------
        def _spin(self, lo=-1e6, hi=1e6):
            U = _pesi3d_units()
            if U:                          # metres, shown in document units
                return U["Length"](self, minimum=lo, maximum=hi)
            s = QDoubleSpinBox(self)
            s.setRange(lo, hi)
            s.setDecimals(3)
            s.setSuffix(f" {self.ulabel}")
            s.setKeyboardTracking(False)
            return s

        def _build(self):
            lay = QVBoxLayout(self)
            hint = QLabel(
                "Click a line in the viewport (Select tool) or in the list; "
                "Shift/Ctrl-click selects a range. Double-click an altitude "
                "to type it. Del in the viewport ignores the picked line.",
                self)
            hint.setWordWrap(True)
            lay.addWidget(hint)

            self.table = QTableWidget(0, 3, self)
            self.table.setHorizontalHeaderLabels(["On", "Altitude", "Line"])
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
            self.table.verticalHeader().setDefaultSectionSize(22)
            hh = self.table.horizontalHeader()
            hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(2, QHeaderView.Stretch)
            self.table.setMinimumWidth(300)
            self.table.setMinimumHeight(220)
            self.table.itemSelectionChanged.connect(self._table_sel)
            self.table.itemChanged.connect(self._item_changed)
            lay.addWidget(self.table, 1)

            # Selected lines
            g = QGridLayout()
            g.addWidget(QLabel("Selected:"), 0, 0)
            self.alt = self._spin()
            g.addWidget(self.alt, 0, 1)
            b = QPushButton("Set altitude", self)
            b.clicked.connect(self._set_alt)
            g.addWidget(b, 0, 2)
            b = QPushButton("✓ Use selected lines", self)
            b.setToolTip("Switch ON every selected line (one or a whole "
                         "range) — they shape the terrain.")
            b.clicked.connect(lambda: self._set_on(True))
            g.addWidget(b, 1, 1)
            b = QPushButton("✗ Ignore selected lines", self)
            b.setToolTip("Switch OFF every selected line (one or a whole "
                         "range) — the terrain is made without them.")
            b.clicked.connect(lambda: self._set_on(False))
            g.addWidget(b, 1, 2)
            b = QPushButton("Reset to original height", self)
            b.setToolTip("Forget the altitude set here: the selected lines "
                         "go back to the heights they had in the model "
                         "(not to 0 — unless they were at 0).")
            b.clicked.connect(self._reset_alt)
            g.addWidget(b, 2, 1, 1, 2)
            lay.addLayout(g)

            # Automatic numbering
            auto = QGroupBox("Number the lines", self)
            al = QGridLayout(auto)
            al.addWidget(QLabel("Start:"), 0, 0)
            self.start = self._spin()
            al.addWidget(self.start, 0, 1)
            al.addWidget(QLabel("Interval:"), 0, 2)
            self.step = self._spin(-1e5, 1e5)
            self.step.setValue(1.0 / self.scale_m)
            al.addWidget(self.step, 0, 3)
            self.b_seq = QPushButton("Click lines in order", self)
            self.b_seq.setCheckable(True)
            self.b_seq.setToolTip(
                "Each line you click in the viewport gets the next altitude: "
                "Start, Start + Interval, …  Click the button again to stop.")
            self.b_seq.toggled.connect(self._seq_toggled)
            al.addWidget(self.b_seq, 1, 0, 1, 2)
            self.b_prof = QPushButton("Profile: click 2 points", self)
            self.b_prof.setCheckable(True)
            self.b_prof.setToolTip(
                "Click two points in the viewport, e.g. from the foot of a "
                "hill to its top: every line the profile crosses is numbered "
                "in that order — Start, Start + Interval, …")
            self.b_prof.toggled.connect(self._prof_toggled)
            al.addWidget(self.b_prof, 1, 2, 1, 2)
            self.mode_lbl = QLabel(self)
            self.mode_lbl.setWordWrap(True)
            al.addWidget(self.mode_lbl, 2, 0, 1, 4)
            lay.addWidget(auto)

            row = QHBoxLayout()
            self.show_alt = QCheckBox("Altitudes in the viewport", self)
            self.show_alt.setChecked(True)
            self.show_alt.toggled.connect(lambda _c: self._repaint())
            row.addWidget(self.show_alt)
            row.addStretch(1)
            lay.addLayout(row)
            self._mode_text()

        # ---- list ----------------------------------------------------------
        def _info(self, i):
            ln = self.cset.lines[i]
            _z, varies = self.cset.own_z(i)
            kind = "closed" if ln["closed"] else "open"
            extra = []
            if ln["alt"] is not None:
                extra.append("set")
            elif varies:
                extra.append("3D")
            if self.cset.is_short(i):
                extra.append("too short")
            return f"#{i + 1} · {kind}" + (f" · {', '.join(extra)}" if extra else "")

        def fill(self):
            self._filling = True
            t = self.table
            t.setRowCount(len(self.cset))
            for i, ln in enumerate(self.cset.lines):
                on = QTableWidgetItem()
                on.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                            | Qt.ItemIsSelectable)
                on.setCheckState(Qt.Checked if ln["on"] else Qt.Unchecked)
                t.setItem(i, self.COL_ON, on)
                a = QTableWidgetItem(
                    _alt_txt(self.cset.altitude(i), self.scale_m))
                a.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                t.setItem(i, self.COL_ALT, a)
                info = QTableWidgetItem(self._info(i))
                info.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                t.setItem(i, self.COL_INFO, info)
                grey = QColor(140, 140, 140)
                for c in range(3):
                    it = t.item(i, c)
                    if not self.cset.active(i):
                        it.setForeground(grey)
            self._filling = False

        def _refresh_rows(self, rows):
            self._filling = True
            for i in rows:
                ln = self.cset.lines[i]
                self.table.item(i, self.COL_ON).setCheckState(
                    Qt.Checked if ln["on"] else Qt.Unchecked)
                self.table.item(i, self.COL_ALT).setText(
                    _alt_txt(self.cset.altitude(i), self.scale_m))
                self.table.item(i, self.COL_INFO).setText(self._info(i))
                col = QColor(140, 140, 140) if not self.cset.active(i) else \
                    self.table.palette().text().color()
                for c in range(3):
                    self.table.item(i, c).setForeground(col)
            self._filling = False

        def _table_sel(self):
            if self._filling:
                return
            self.sel = {ix.row() for ix in self.table.selectionModel().selectedRows()}
            if len(self.sel) == 1:
                i = next(iter(self.sel))
                self.alt.setValue(self.cset.altitude(i) / self.scale_m)
            self._repaint()

        def select(self, rows, scroll=True):
            from PySide6.QtCore import QItemSelectionModel
            self._filling = True
            self.table.clearSelection()
            sm = self.table.selectionModel()
            flags = (QItemSelectionModel.Select | QItemSelectionModel.Rows)
            for i in rows:
                sm.select(self.table.model().index(i, 0), flags)
            self._filling = False
            self.sel = set(rows)
            if rows and scroll:
                self.table.scrollToItem(self.table.item(min(rows), 0))
            if len(self.sel) == 1:
                self.alt.setValue(
                    self.cset.altitude(next(iter(self.sel))) / self.scale_m)
            self._repaint()

        def _item_changed(self, item):
            if self._filling:
                return
            i = item.row()
            ln = self.cset.lines[i]
            if item.column() == self.COL_ON:
                on = item.checkState() == Qt.Checked
                rows = self.sel if i in self.sel and len(self.sel) > 1 else {i}
                for r in rows:
                    self.cset.lines[r]["on"] = on
                self._refresh_rows(rows)
                self._edited()
                return
            elif item.column() == self.COL_ALT:
                v = _alt_read(item.text(), self.scale_m)
                if v is not None:
                    ln["alt"] = v
            self._refresh_rows([i])
            self._edited()

        # ---- edits -----------------------------------------------------------
        def _edited(self):
            self._repaint()
            self.dlg.contours_changed()

        def _set_alt(self):
            for i in self.sel:
                self.cset.lines[i]["alt"] = self.alt.value() * self.scale_m
            self._refresh_rows(self.sel)
            self._edited()

        def _reset_alt(self):
            for i in self.sel:
                self.cset.lines[i]["alt"] = None
            self._refresh_rows(self.sel)
            self._edited()

        def _set_on(self, on):
            for i in self.sel:
                self.cset.lines[i]["on"] = on
            self._refresh_rows(self.sel)
            self._edited()

        def exclude(self, rows):
            for i in rows:
                self.cset.lines[i]["on"] = False
            self._refresh_rows(rows)
            self._edited()

        def assign(self, order, start, step):
            for k, i in enumerate(order):
                self.cset.lines[i]["alt"] = start + k * step
            self._refresh_rows(order)
            self.select(order, scroll=True)
            self._edited()

        # ---- numbering modes ---------------------------------------------------
        def _seq_toggled(self, on):
            if on:
                self.b_prof.setChecked(False)
                self.mode, self.seq_k = "seq", 0
                self.dlg.activate_select_tool()
            elif self.mode == "seq":
                self.mode = None
            self._mode_text()

        def _prof_toggled(self, on):
            if on:
                self.b_seq.setChecked(False)
                self.mode, self.prof_pts = "profile", []
                self.dlg.activate_select_tool()
            elif self.mode == "profile":
                self.mode, self.prof_pts = None, []
            self._mode_text()
            self._repaint()

        def _mode_text(self):
            s, u = self.scale_m, self.ulabel
            if self.mode == "seq":
                nxt = self.start.value() + self.seq_k * self.step.value()
                self.mode_lbl.setText(
                    f"<b>Click the lines in order.</b> Next: "
                    f"{_alt_txt(nxt * s, s)}{' ' + u if u else ''}")
                self.mode_lbl.setStyleSheet("color: #e8912d;")
            elif self.mode == "profile":
                n = len(self.prof_pts)
                self.mode_lbl.setText(
                    f"<b>Click point {n + 1} of 2</b> in the viewport.")
                self.mode_lbl.setStyleSheet("color: #e8912d;")
            else:
                self.mode_lbl.setText("")
                self.mode_lbl.setStyleSheet("")

        # ---- viewport ------------------------------------------------------------
        def _to_px(self, pts):
            import numpy as np
            return _APP.world_to_pixels(np.asarray(pts, dtype=float))

        def pick(self, px, py):
            if self.mode == "profile":
                return ("pt", float(px), float(py))
            proj = project_lines(self.cset, self._to_px)
            return pick_line(proj, px, py)

        def picked(self, item):
            if isinstance(item, tuple):                     # a profile point
                self.prof_pts.append(item[1:])
                _APP.release_pick()
                if len(self.prof_pts) == 2:
                    proj = project_lines(self.cset, self._to_px)
                    on = {i for i in range(len(self.cset)) if self.cset.active(i)}
                    order = profile_order(proj, *self.prof_pts, only=on)
                    p0, p1 = self.prof_pts
                    self.prof_pts = []
                    self.b_prof.setChecked(False)
                    if order:
                        self.assign(order, self.start.value() * self.scale_m,
                                    self.step.value() * self.scale_m)
                        self.mode_lbl.setText(
                            f"Profile: {len(order)} lines numbered.")
                    else:
                        self.mode_lbl.setText("The profile crossed no line.")
                self._mode_text() if self.mode else None
                self._repaint()
                return
            i = int(item)
            if self.mode == "seq":
                _APP.release_pick()
                v = (self.start.value() + self.seq_k * self.step.value())
                self.seq_k += 1
                self.cset.lines[i]["alt"] = v * self.scale_m
                self._refresh_rows([i])
                self.select([i])
                self._mode_text()
                self._edited()
                return
            self.select([i])

        def _repaint(self):
            if _APP is not None:
                _APP.viewport.update()

        def paint(self, viewport, painter):
            import numpy as np
            proj = project_lines(self.cset, self._to_px)
            painter.setRenderHint(painter.RenderHint.Antialiasing, True)
            f = QFont(painter.font())
            f.setPointSizeF(max(7.0, f.pointSizeF() * 0.9))
            painter.setFont(f)
            for i, (px, py, ok) in enumerate(proj):
                ln = self.cset.lines[i]
                sel = i in self.sel
                if not self.cset.active(i):
                    pen = QPen(QColor(150, 150, 150, 200), 1.2, Qt.DashLine)
                elif sel:
                    pen = QPen(QColor(255, 128, 0), 3.5)
                elif ln["alt"] is not None:
                    pen = QPen(QColor(30, 160, 80), 1.8)
                else:
                    pen = QPen(QColor(40, 110, 220), 1.5)
                painter.setPen(pen)
                pts = [QPointF(float(x), float(y))
                       for x, y, o in zip(px, py, ok) if o]
                if len(pts) >= 2:
                    painter.drawPolyline(pts)
                if self.show_alt.isChecked() and self.cset.active(i) and len(pts) >= 2:
                    m = pts[len(pts) // 2]
                    txt = _alt_txt(self.cset.altitude(i), self.scale_m, 2)
                    painter.setPen(QColor(0, 0, 0, 170))
                    painter.drawText(m + QPointF(4, -3), txt)
                    painter.setPen(QColor(255, 255, 255) if not sel
                                   else QColor(255, 140, 0))
                    painter.drawText(m + QPointF(3, -4), txt)
            if self.mode == "profile" and self.prof_pts:
                painter.setPen(QPen(QColor(255, 128, 0), 2))
                for (x, y) in self.prof_pts:
                    painter.drawEllipse(QPointF(x, y), 5, 5)

    return ContourEditor


def _make_dialog_class():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox,
                                   QDialog, QDoubleSpinBox, QFormLayout,
                                   QGroupBox, QHBoxLayout, QLabel,
                                   QMessageBox, QPushButton, QRadioButton,
                                   QSpinBox, QVBoxLayout)

    class TopoDialog(QDialog):
        def __init__(self, viewport, data, old=None, parent=None):
            super().__init__(parent)
            self.viewport = viewport
            self.data = data
            self.old = old
            self.mode = data["mode"]
            self.scale_m, self.ulabel = _unit()
            if _pesi3d_units():            # fields in the document's units
                self.scale_m, self.ulabel = 1.0, ""
            self.cset = None
            self.editor = None
            if self.mode == "contours":
                self.cset = data.get("cset") or ContourSet.from_segs(data["segs"])
                data["cset"] = self.cset
                data["segs"] = self.cset.segs()
            if old is not None:
                self.p = normalize_params(terrain_data(old).get("params"))
            else:
                self.p = load_params()
                if (self.mode == "contours" and self.data["segs"] and
                        estimate_triangles(self.data["segs"], self.p)[0]
                        > MAX_TRIANGLES):
                    d = default_params()
                    self.p["res_mode"] = d["res_mode"]
                    self.p["cells"] = d["cells"]
            if self.cset is not None:
                self.cset.set_clean(self.p["simplify"], self.p["smooth"],
                                    self.p["min_len"])
                data["segs"] = self.cset.segs()
            self._preview_cmd = None
            self._safe_res = None
            self._block = None          # why nothing can be built now
            self._busy = False
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.setInterval(250)
            self._timer.timeout.connect(self._refresh_preview)
            what = ("Terrain from Contours" if self.mode == "contours"
                    else "Terrain from Points")
            self.setWindowTitle(f"{TITLE} {VERSION} — {'Edit Terrain' if old else what}")
            self.setModal(False)
            self.setAttribute(Qt.WA_DeleteOnClose, True)
            self._build_ui()
            self._load_into_ui()
            if self.cset is not None and self.cset.all_flat():
                # A flat DWG: the heights have to be given first.
                self.b_edit.setChecked(True)

        # ---- UI ------------------------------------------------------------
        def _dspin(self, lo, hi, dec):
            U = _pesi3d_units()
            if U:                          # metres, shown in document units
                s = U["Length"](self, minimum=lo, maximum=hi)
                s.setMinimumWidth(110)
                s.valueChanged.connect(self._changed)
                return s
            s = QDoubleSpinBox(self)
            s.setRange(lo, hi)
            s.setDecimals(dec)
            s.setSuffix(f" {self.ulabel}")
            s.setKeyboardTracking(False)
            s.setMinimumWidth(110)
            s.valueChanged.connect(self._changed)
            return s

        def _footprint_combo(self, outline_text):
            c = QComboBox(self)
            c.addItem(outline_text, "hull")
            c.addItem("Rectangle — interpolated to the full box", "box")
            c.addItem("Rectangle — cut inside the data", "cut")
            c.setToolTip(
                "Outline: the terrain ends where the data ends.\n"
                "Interpolated: the surface is carried out to the bounding "
                "box.\nCut: the largest rectangle that fits inside the data.")
            c.currentIndexChanged.connect(self._changed)
            return c

        def _check(self, text):
            c = QCheckBox(text, self)
            c.toggled.connect(self._changed)
            return c

        def _build_ui(self):
            root = QHBoxLayout(self)
            if self.cset is not None:
                self.editor = _make_editor_class()(self, self.cset)
                self.editor.setVisible(False)
                root.addWidget(self.editor, 1)
            lay = QVBoxLayout()
            root.addLayout(lay)
            src = QGroupBox("Source", self)
            sl = QVBoxLayout(src)
            self.src_lbl = QLabel(self._source_text(), self)
            self.src_lbl.setWordWrap(True)
            self.src_lbl.setMinimumWidth(330)
            sl.addWidget(self.src_lbl)
            if self.cset is not None:
                self.b_edit = QPushButton("◂ Edit Contours (altitudes, on/off)", self)
                self.b_edit.setCheckable(True)
                self.b_edit.toggled.connect(self._editor_toggled)
                sl.addWidget(self.b_edit)
            lay.addWidget(src)

            if self.mode == "contours":
                cbox = QGroupBox("Clean up lines", self)
                cl = QFormLayout(cbox)
                self.simplify = self._dspin(0.0, 1e4, 3)
                self.simplify.setSpecialValueText("Off")
                self.simplify.setToolTip(
                    "Drop vertices that lie closer than this to the line "
                    "through their neighbours — fewer points, same shape.")
                cl.addRow("Simplify (tolerance):", self.simplify)
                self.smooth = QSpinBox(self)
                self.smooth.setRange(0, 10)
                self.smooth.setSpecialValueText("Off")
                self.smooth.setSuffix(" passes")
                self.smooth.setKeyboardTracking(False)
                self.smooth.setToolTip(
                    "Remove small zigzags and steps (scanned or vectorised "
                    "plans) without shrinking the lines. 1–3 passes are "
                    "usually enough.")
                self.smooth.valueChanged.connect(self._changed)
                cl.addRow("Smooth:", self.smooth)
                self.min_len = self._dspin(0.0, 1e6, 3)
                self.min_len.setSpecialValueText("Off")
                self.min_len.setToolTip(
                    "Lines shorter than this are ignored automatically "
                    "(tiny fragments, text leftovers).")
                cl.addRow("Ignore lines shorter than:", self.min_len)
                self.clean_lbl = QLabel(self)
                self.clean_lbl.setWordWrap(True)
                cl.addRow(self.clean_lbl)
                lay.addWidget(cbox)

                gbox = QGroupBox("Grid", self)
                gl = QFormLayout(gbox)
                self.r_cells = QRadioButton("Cells on long side", self)
                self.r_size = QRadioButton("Cell size", self)
                grp = QButtonGroup(self)
                grp.addButton(self.r_cells)
                grp.addButton(self.r_size)
                self.r_cells.toggled.connect(self._changed)
                self.cells = QSpinBox(self)
                self.cells.setRange(MIN_CELLS_SIDE, MAX_CELLS_SIDE)
                self.cells.setKeyboardTracking(False)
                self.cells.valueChanged.connect(self._changed)
                b = contour_bounds(self.data["segs"])
                long_side = max(b[2] - b[0], b[3] - b[1], 1e-6)
                self.cell_size = self._dspin(
                    long_side / MAX_CELLS_SIDE / self.scale_m,
                    long_side / MIN_CELLS_SIDE / self.scale_m, 3)
                gl.addRow(self.r_cells, self.cells)
                gl.addRow(self.r_size, self.cell_size)
                self.boundary = self._footprint_combo("Outline (convex hull)")
                gl.addRow("Footprint:", self.boundary)
                self.peaks = QComboBox(self)
                self.peaks.addItem("Rounded (interpolated)", "round")
                self.peaks.addItem("Flat", "flat")
                self.peaks.setToolTip(
                    "Inside the highest / lowest closed contour: a dome that "
                    "continues the slope of the terrain, or a flat top.")
                self.peaks.currentIndexChanged.connect(self._changed)
                gl.addRow("Summits && pits:", self.peaks)
                self.smooth_r = self._dspin(0.0, 1e4, 2)
                self.smooth_r.setSpecialValueText("Off (raw)")
                self.smooth_r.setToolTip(
                    "Off: the surface runs exactly through every contour "
                    "line, with a slight crease at each one (raw, honest).\n"
                    "A radius (e.g. 2–5 m): the whole surface is rounded "
                    "off without creases and then pulled back to the lines "
                    "— it may miss a line by a few centimetres, but looks "
                    "calm and is usually closer to the real ground.")
                gl.addRow("Smooth surface (radius):", self.smooth_r)
                self.quads = QCheckBox("Quads instead of triangles", self)
                self.quads.setToolTip(
                    "One four-sided face per grid cell instead of two "
                    "triangles: half the faces, same shape — handy for "
                    "export to 3ds Max, Blender & co.")
                self.quads.toggled.connect(self._changed)
                gl.addRow("Faces:", self.quads)
                self.grid_lbl = QLabel(self)
                self.grid_lbl.setWordWrap(True)
                gl.addRow(self.grid_lbl)
                self.warn_lbl = QLabel(self)
                gl.addRow(self.warn_lbl)
                self.force = QCheckBox("Build anyway — at my own risk", self)
                self.force.setToolTip(
                    "Each triangle needs about 2 KB of memory in IngeTrazo; "
                    "millions of them can freeze or crash the program. "
                    "Save your model first.")
                self.force.setStyleSheet("color: #e0483e;")
                self.force.toggled.connect(self._changed)
                gl.addRow(self.force)
                lay.addWidget(gbox)
            else:
                tbox = QGroupBox("Triangulation", self)
                tl = QFormLayout(tbox)
                import numpy as np
                pts = np.asarray(self.data["points"], dtype=float)
                ext = pts[:, :2].max(0) - pts[:, :2].min(0)
                diag = float(np.hypot(*ext)) or 1.0
                area = float(ext[0] * ext[1]) or diag * diag
                self._spacing = math.sqrt(area / max(len(pts), 1))
                # Longer than the diagonal = no edge is ever cut = «Off».
                self.max_edge = self._dspin(0.0, diag / self.scale_m, 3)
                self.max_edge.setSpecialValueText("Off")
                self.boundary = self._footprint_combo("Outline of the points")
                tl.addRow("Footprint:", self.boundary)
                tl.addRow("Max. edge length on the rim:", self.max_edge)
                self.grid_lbl = QLabel(self)
                self.grid_lbl.setWordWrap(True)
                tl.addRow(self.grid_lbl)
                self.warn_lbl = QLabel(self)
                tl.addRow(self.warn_lbl)
                self.force = QCheckBox("Build anyway — at my own risk", self)
                self.force.setStyleSheet("color: #e0483e;")
                self.force.setToolTip(
                    "Each triangle needs about 2 KB of memory in IngeTrazo; "
                    "millions of them can freeze or crash the program. "
                    "Save your model first.")
                self.force.toggled.connect(self._changed)
                tl.addRow(self.force)
                lay.addWidget(tbox)

            obox = QGroupBox("Output", self)
            ol = QVBoxLayout(obox)
            self.soft = self._check("Soft edges (smooth look)")
            ol.addWidget(self.soft)
            row = QHBoxLayout()
            self.skirt = self._check("Skirt, depth below the lowest point:")
            self.depth = self._dspin(0.0, 1e6, 3)
            row.addWidget(self.skirt)
            row.addWidget(self.depth)
            row.addStretch(1)
            ol.addLayout(row)
            self.bottom = self._check("Close the bottom (solid)")
            ol.addWidget(self.bottom)
            # Only meaningful for contours — not even created for points
            # (a widget outside every layout floats over «Source»).
            self.contours = self.map = None
            if self.mode == "contours":
                self.contours = self._check("Include the contours")
                self.map = self._check(
                    "Include a contour map (flat, at the base)")
                ol.addWidget(self.contours)
                ol.addWidget(self.map)
            lay.addWidget(obox)

            # Live-preview banner: impossible to miss while the preview runs.
            self.pv_lbl = QLabel(self)
            self.pv_lbl.setWordWrap(True)
            self.pv_lbl.setVisible(False)
            from PySide6.QtWidgets import QSizePolicy
            self.pv_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            lay.addStretch(1)
            lay.addWidget(self.pv_lbl)

            bl = QHBoxLayout()
            self.preview = QPushButton("Preview", self)
            self.preview.setCheckable(True)
            self.preview.setMinimumWidth(130)
            self.preview.toggled.connect(self._preview_toggled)
            reset = QPushButton("Reset", self)
            reset.clicked.connect(self._reset)
            ok = QPushButton("OK", self)
            self.ok_btn = ok
            ok.setDefault(True)
            ok.clicked.connect(self.accept)
            cancel = QPushButton("Cancel", self)
            cancel.clicked.connect(self.reject)
            bl.addWidget(self.preview)
            bl.addWidget(reset)
            bl.addStretch(1)
            bl.addWidget(ok)
            bl.addWidget(cancel)
            lay.addLayout(bl)

        def _editor_toggled(self, on):
            global _EDITOR
            self.editor.setVisible(on)
            self.b_edit.setText("▸ Hide Contour Editor" if on else
                                "◂ Edit Contours (altitudes, on/off)")
            _EDITOR = self.editor if on else None
            if on:
                self.activate_select_tool()
            elif _APP is not None:
                _APP.release_pick()
            if _APP is not None:
                _APP.viewport.update()
            QTimer.singleShot(0, self.adjustSize)

        def contours_changed(self):
            """The editor changed altitudes or on/off: new source."""
            self.data["segs"] = self.cset.segs()
            self.src_lbl.setText(self._source_text())
            self._changed()

        def activate_select_tool(self):
            win = _APP.window if _APP is not None else None
            fn = getattr(win, "_activate_tool", None)
            if fn is not None:
                try:
                    fn("select")
                except Exception:  # noqa: BLE001
                    pass

        def done(self, r):
            global _EDITOR
            if _EDITOR is self.editor:
                _EDITOR = None
            if _APP is not None:
                try:
                    _APP.release_pick()
                    _APP.viewport.update()
                except Exception:  # noqa: BLE001
                    pass
            super().done(r)

        def _source_text(self):
            s, u = self.scale_m, self.ulabel
            if self.mode == "contours":
                segs = self.data["segs"]
                n = len(self.cset)
                off = sum(1 for i in range(n) if not self.cset.active(i))
                head = f"{n} contour lines" + (f" ({off} not used)" if off else "")
                if not segs:
                    return head + " — none included."
                zs = [v for sg in segs for v in (sg[2], sg[5])]
                levels = len({round(z, 3) for z in zs})
                txt = (f"{head}, {len(segs):,} segments, {levels} "
                       f"{'altitude' if levels == 1 else 'altitudes'} "
                       f"from {_fmt(min(zs), s, u)} to {_fmt(max(zs), s, u)}")
                if levels <= 1:
                    txt += ("<br><b style='color:#e8912d'>All at one height — "
                            "give the lines their altitudes in the editor.</b>")
                return txt
            pts = self.data["points"]
            zs = [q[2] for q in pts]
            return (f"{len(pts):,} points ({self.data.get('label', 'selection')}), "
                    f"altitude {_fmt(min(zs), s, u)} – {_fmt(max(zs), s, u)}")

        # ---- params <-> UI ---------------------------------------------------
        def _load_into_ui(self):
            self._busy = True
            p, s = self.p, self.scale_m
            if self.mode == "contours":
                (self.r_size if p["res_mode"] == "size" else self.r_cells).setChecked(True)
                self.cells.setValue(p["cells"])
                self.cell_size.setValue(p["cell_size"] / s)

                self.peaks.setCurrentIndex(max(0, self.peaks.findData(p["peaks"])))
                self.quads.setChecked(p["quads"])
                self.smooth_r.setValue(p["smooth_r"] / s)
                self.simplify.setValue(p["simplify"] / s)
                self.smooth.setValue(p["smooth"])
                self.min_len.setValue(p["min_len"] / s)
            else:
                self.max_edge.setValue(p["max_edge"] / s)
            self.boundary.setCurrentIndex(
                max(0, self.boundary.findData(p["boundary"])))
            if getattr(self, "force", None) is not None:
                self.force.setChecked(False)
                p["force"] = False
            self.soft.setChecked(p["soft"])
            self.skirt.setChecked(p["skirt"])
            self.depth.setValue(p["skirt_depth"] / s)
            self.bottom.setChecked(p["bottom"])
            if self.contours is not None:
                self.contours.setChecked(p["contours"])
                self.map.setChecked(p["map"])
            self._busy = False
            self._sync()

        def _read_ui(self):
            p, s = self.p, self.scale_m
            if self.mode == "contours":
                p["res_mode"] = "size" if self.r_size.isChecked() else "cells"
                p["cells"] = self.cells.value()
                p["cell_size"] = self.cell_size.value() * s
                p["peaks"] = self.peaks.currentData()
                p["force"] = self.force.isChecked()
                p["quads"] = self.quads.isChecked()
                p["smooth_r"] = self.smooth_r.value() * s
                p["simplify"] = self.simplify.value() * s
                p["smooth"] = self.smooth.value()
                p["min_len"] = self.min_len.value() * s
            else:
                p["max_edge"] = self.max_edge.value() * s
                p["force"] = self.force.isChecked()
            p["boundary"] = self.boundary.currentData()
            p["soft"] = self.soft.isChecked()
            p["skirt"] = self.skirt.isChecked()
            p["skirt_depth"] = self.depth.value() * s
            p["bottom"] = self.bottom.isChecked()
            if self.contours is not None:
                p["contours"] = self.contours.isChecked()
                p["map"] = self.map.isChecked()
            self.p = normalize_params(p)

        def _limit(self, n, hint):
            """Colour the info line, show the warning and the own-risk box,
            enable OK / Preview — the same for both modes."""
            p = self.p
            too_big = n > MAX_TRIANGLES
            if too_big:
                warn = (f"<b>Too many triangles</b> — safe limit "
                        f"{MAX_TRIANGLES:,}. {hint}")
                color = "#e0483e"
            elif n > WARN_TRIANGLES:
                warn = "Large: slow to build and to orbit."
                color = "#e8912d"
            else:
                warn, color = "", ""
            style = f"color: {color};" if color else ""
            self.grid_lbl.setStyleSheet(style)
            self.warn_lbl.setStyleSheet(style)
            self.warn_lbl.setText(warn)
            self.warn_lbl.setVisible(bool(warn))
            if not too_big and self.force.isChecked():
                self.force.blockSignals(True)
                self.force.setChecked(False)
                self.force.blockSignals(False)
                p["force"] = False
            self.force.setVisible(too_big)
            allowed = (not too_big) or self.force.isChecked()
            self.ok_btn.setEnabled(allowed)
            self.preview.setEnabled(True)
            self._block = None if allowed else (
                f"Over the safe limit of {MAX_TRIANGLES:,} triangles — "
                f"{hint[:-1].lower() if hint.endswith('.') else hint} "
                f"or tick «Build anyway».")
            if self.isVisible():
                QTimer.singleShot(0, self.adjustSize)
            return too_big

        def _sync(self):
            p = self.p
            if self.mode == "contours":
                b, a, short = self.cset.stats()
                txt = (f"Vertices: {b:,}" if (b == a) else
                       f"Vertices: {b:,} → <b>{a:,}</b> "
                       f"({100 * (1 - a / max(b, 1)):.0f} % fewer)")
                if short:
                    txt += f" · {short} short line{'s' if short > 1 else ''} ignored"
                self.clean_lbl.setText(txt)
                self.cells.setEnabled(p["res_mode"] == "cells")
                self.cell_size.setEnabled(p["res_mode"] == "size")
                flat = bool(self.data["segs"]) and self.cset.all_flat()
                if not self.data["segs"] or flat:
                    self.grid_lbl.setText(
                        "No contour line is included." if not flat else
                        "All included lines are at one height — give them "
                        "their altitudes first (Edit Contours).")
                    self.warn_lbl.setVisible(False)
                    self.force.setVisible(False)
                    self.ok_btn.setEnabled(False)
                    self.preview.setEnabled(True)
                    self._block = (
                        "No contour line is included — tick at least two."
                        if not flat else
                        "All included lines are at one height — give at "
                        "least two of them different altitudes.")
                    return
                n, (h, nx, ny) = estimate_triangles(self.data["segs"], p)
                faces = (f"≈ {n // 2:,} quads" if p.get("quads")
                         else f"≈ {n:,} triangles")
                self.grid_lbl.setText(
                    f"Grid: {nx} × {ny} cells, "
                    f"{_fmt(h, self.scale_m, self.ulabel)} each ({faces})")
                if not self._limit(n, "Use fewer cells."):
                    self._safe_res = (p["res_mode"], p["cells"], p["cell_size"])
            else:
                n = estimate_point_triangles(len(self.data["points"]))
                sp = _fmt(self._spacing, self.scale_m, self.ulabel)
                self.grid_lbl.setText(
                    f"The surface goes exactly through every point "
                    f"(≈ {n:,} triangles). Typical point spacing ≈ {sp} — "
                    f"for a concave rim try 2–3× that.")
                self._limit(n, "Thin out the points first.")
                self.max_edge.setEnabled(p["boundary"] == "hull")
            self.depth.setEnabled(p["skirt"])
            self.bottom.setEnabled(p["skirt"])

        _PV_ON = ("QPushButton { background: #2e9e4f; color: white; "
                  "font-weight: bold; border: 1px solid #1f7a3a; "
                  "border-radius: 3px; padding: 3px 8px; }")
        _BANNER = {
            "live": "background: #1f5f33; color: #e8ffe9;",
            "busy": "background: #7a5a12; color: #fff6e0;",
            "paused": "background: #5c4a1a; color: #ffe9b8;",
            "error": "background: #7a1f1f; color: #ffecec;",
        }

        def _banner(self, kind, text):
            self.pv_lbl.setStyleSheet(
                self._BANNER[kind] + " padding: 6px 8px; border-radius: 3px;")
            self.pv_lbl.setText(text)
            self.pv_lbl.setVisible(True)

        def _style_preview(self, on):
            if on:
                self.preview.setText("● Live Preview ON")
                self.preview.setStyleSheet(self._PV_ON)
                self.preview.setToolTip(
                    "The preview follows every change by itself — "
                    "click to switch it off.")
            else:
                self.preview.setText("Preview")
                self.preview.setStyleSheet("")
                self.preview.setToolTip(
                    "Show the terrain in the model; it then updates by "
                    "itself on every change.")
                self.pv_lbl.setVisible(False)
            if self.isVisible():
                QTimer.singleShot(0, self.adjustSize)

        def _changed(self, *_a):
            if self._busy:
                return
            self._read_ui()
            if self.cset is not None and self.cset.set_clean(
                    self.p["simplify"], self.p["smooth"], self.p["min_len"]):
                self.data["segs"] = self.cset.segs()
                self.src_lbl.setText(self._source_text())
                if self.editor is not None:
                    self.editor.fill()
                if _APP is not None:
                    _APP.viewport.update()
            self._sync()
            if self.preview.isChecked():
                if not self._block:
                    self._banner("busy", "⟳ Updating the preview…")
                self._timer.start()

        def _reset(self):
            self.p = default_params()
            self._load_into_ui()
            self._changed()

        # ---- preview ---------------------------------------------------------
        def _undo_preview(self):
            cmd = self._preview_cmd
            self._preview_cmd = None
            if cmd is None:
                return
            stack = getattr(self.viewport.history, "undo_stack", [])
            if stack and stack[-1] is cmd:
                self.viewport.history.undo()
                self.viewport.update()

        def _run(self):
            return run_terrain(self.viewport, self.data, self.p, self.old)

        def _refresh_preview(self):
            self._undo_preview()
            if not self.preview.isChecked():
                return
            if self._block:
                self._banner("paused", f"⏸ <b>Preview paused</b> — "
                             f"{self._block} It comes back by itself.")
                return
            self._banner("busy", "⟳ Updating the preview…")
            from PySide6.QtWidgets import QApplication
            QApplication.processEvents()
            try:
                self._preview_cmd = self._run()
                tris, sec, unit = self._preview_cmd.stats
                self._banner(
                    "live",
                    f"● <b>LIVE PREVIEW</b> — {tris:,} {unit} "
                    f"({sec:.1f} s) · changes apply instantly")
            except Exception as exc:  # noqa: BLE001
                self._preview_cmd = None
                self._banner("error", f"Preview failed: {exc}")

        def _preview_toggled(self, on):
            self._style_preview(on)
            if on:
                self._refresh_preview()
            else:
                self._timer.stop()
                self._undo_preview()

        # ---- close -------------------------------------------------------------
        def _save(self):
            """Remember the settings — but never a resolution over the safe
            limit: one that crashed IngeTrazo must not come back."""
            p = dict(self.p)
            if self.mode == "contours" and self.data["segs"] and estimate_triangles(
                    self.data["segs"], p)[0] > MAX_TRIANGLES:
                if self._safe_res is not None:
                    p["res_mode"], p["cells"], p["cell_size"] = self._safe_res
                else:
                    d = default_params()
                    p["res_mode"], p["cells"] = d["res_mode"], d["cells"]
            save_params(p)

        def accept(self):
            self._read_ui()
            self._timer.stop()
            self._undo_preview()
            self._save()
            try:
                cmd = self._run()
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, TITLE, str(exc))
                return
            tris, sec, unit = cmd.stats
            self.viewport.flash_status(
                f"{TITLE}: «{cmd.new.name}» — {tris:,} {unit} "
                f"in {sec:.1f} s (one undo step)", 5000)
            super().accept()

        def reject(self):
            self._timer.stop()
            self._undo_preview()
            self._read_ui()
            self._save()
            super().reject()

    return TopoDialog


_DIALOG = None


_OPEN = None


def _dialog(viewport, data, old, parent):
    """Non-modal: the viewport stays usable (clicking contours, orbiting)
    while the dialog is open. One dialog at a time."""
    global _DIALOG, _OPEN
    if _DIALOG is None:
        _DIALOG = _make_dialog_class()
    if _OPEN is not None:
        try:
            _OPEN.reject()
        except RuntimeError:
            pass
    dlg = _DIALOG(viewport, data, old, parent or viewport.window())
    _OPEN = dlg
    dlg.show()
    dlg.raise_()
    return dlg


def selected_terrain(scene):
    from core.group import Group
    for ent in scene.selection:
        if isinstance(ent, Group) and terrain_data(ent) is not None:
            return ent
    return None


def show_contours(viewport, parent=None):
    segs = gather_segments(viewport.scene)
    if not segs:
        viewport.flash_status(
            f"{TITLE}: select contour lines (edges or a group of them) first.",
            5000)
        return
    _dialog(viewport, {"mode": "contours", "segs": segs}, None, parent)


def show_points(viewport, parent=None):
    pts, label = gather_points(viewport.scene)
    if len(pts) < 3:
        viewport.flash_status(
            f"{TITLE}: select at least three guide points or vertices first.",
            5000)
        return
    _dialog(viewport, {"mode": "points", "points": pts, "label": label},
            None, parent)


def show_edit(viewport, parent=None):
    g = selected_terrain(viewport.scene)
    if g is None:
        viewport.flash_status(
            f"{TITLE}: select a terrain made with this plugin first.", 5000)
        return
    rec = terrain_data(g)
    data = {"mode": rec["mode"]}
    if rec["mode"] == "contours":
        data["segs"] = [tuple(s) for s in rec.get("segs", [])]
        if rec.get("lines"):
            data["cset"] = ContourSet.from_record(rec["lines"])
    else:
        data["points"] = [tuple(q) for q in rec.get("points", [])]
        src = rec.get("source") or {}
        data["label"] = (f"plan {src['file']}" if src.get("file")
                         else "stored with the terrain")
        if src:
            data["source"] = src
    _dialog(viewport, data, g, parent)

# ---------------------------------------------------------------------------
# Terrain from Plan: spot heights read from a site plan (PDF)
# ---------------------------------------------------------------------------
# survey_pdf finds the height texts and their point symbols on the sheet;
# here they become point records (metres via the plan scale), get checked,
# and the dialog lets the user correct them before the terrain is built.
# Survey point lists (CSV) are read by IngeTrazo itself (Georef panel ▸
# Import); «Terrain from Points» uses those points when nothing is selected.


def _survey_checks(recs):
    """Switch off suspicious points and write the reason into ``note``."""
    good = [r for r in recs if r["use"]]
    if not good:
        return
    hs = sorted(r["h"] for r in good)
    med = hs[len(hs) // 2]
    mad = sorted(abs(h - med) for h in hs)[len(hs) // 2] or 0.1
    lim = max(15 * mad, 25.0)
    seen_xy = {}
    for r in recs:
        if not r["use"]:
            continue
        notes = []
        if abs(r["h"]) < 1e-9 and abs(med) > 5:
            notes.append("height 0")
            r["use"] = False
            r["hard"] = True
        elif r["h"] <= -999 or r["h"] >= 9000:
            notes.append("no height")
            r["use"] = False
            r["hard"] = True
        elif abs(r["h"] - med) > lim:
            notes.append("height far off")
            r["use"] = False
            r["hard"] = True
        k = (round(r["e"], 2), round(r["n"], 2))
        if k in seen_xy and r["use"]:
            o = recs[seen_xy[k]]
            if r["h"] > o["h"] + 0.05:
                # same spot, higher: a roof / top point over a ground point
                notes.append(f"same spot as row {o['row'] + 1}, higher")
                r["use"] = False
                r["hard"] = True
            elif o["h"] > r["h"] + 0.05:
                o["use"] = False
                o["hard"] = True
                o["note"] = ", ".join(x for x in (
                    o["note"], f"same spot as row {r['row'] + 1}, higher") if x)
                seen_xy[k] = r["row"]
            else:
                notes.append(f"duplicate of row {o['row'] + 1}")
                r["use"] = False
                r["hard"] = True
        elif r["use"]:
            seen_xy[k] = r["row"]
        r["note"] = ", ".join(x for x in (r["note"], *notes) if x)


def survey_codes(recs):
    """Code → (count, used count), sorted by count."""
    out = {}
    for r in recs:
        c = r["code"] or "(none)"
        n, u = out.get(c, (0, 0))
        out[c] = (n + 1, u + (1 if r["use"] else 0))
    return dict(sorted(out.items(), key=lambda kv: -kv[1][0]))


def survey_to_local(recs, origin="min", keep_height=False):
    """Used records → local points ``[(x, y, z)]`` and the offset
    ``(e0, n0, h0)`` that was subtracted. origin: "min" (south-west corner
    of the points, lowest point at z 0) or a tuple (e0, n0, h0)."""
    use = [r for r in recs if r["use"]]
    if isinstance(origin, tuple):
        e0, n0, h0 = origin
    else:
        e0 = min(r["e"] for r in use)
        n0 = min(r["n"] for r in use)
        h0 = min(r["h"] for r in use)
    if keep_height:
        h0 = 0.0
    pts = [(r["e"] - e0, r["n"] - n0, r["h"] - h0) for r in use]
    return pts, (e0, n0, h0)


#: The unit the heights are WRITTEN in on a plan. «Automatic» takes it
#: from the plan itself (feet on an imperial plan, else metres); the
#: others only convert an odd plan. Any other unit can be typed in
#: (survey_pdf.length_unit_metres).
HEIGHT_UNITS = (("auto", "Automatic (from the plan)", None),
                ("m", "m (as written)", 1.0), ("cm", "cm", 0.01),
                ("mm", "mm", 0.001), ("ft", "ft", 0.3048),
                ("in", "in", 0.0254))


def survey_from_pdf(precs, scale, hfactor=1.0):
    """Spot heights read from a plan (paper points, see survey_pdf) →
    survey records in metres. ``scale`` = the plan scale number (200 for
    1:200)."""
    from .survey_pdf import NOT_GROUND_CODES, PT_TO_MM
    k = PT_TO_MM / 1000.0 * float(scale)
    ng = {c.upper() for c in NOT_GROUND_CODES}
    recs = []
    for i, p in enumerate(sorted(precs, key=lambda q: (-q["py"], q["px"]))):
        r = {"row": i, "no": str(i + 1), "e": p["px"] * k, "n": p["py"] * k,
             "h": p["value"] * hfactor, "h_raw": p["value"],
             "code": p["code"], "use": True, "note": "",
             "hard": False, "code_off": False, "manual": None,
             "label": p["label"], "px": p["px"], "py": p["py"],
             "symbol": p["symbol"]}
        if p["code"].upper() in ng:
            r["code_off"] = True
            r["use"] = False
            r["note"] = ("floor level — not the ground"
                         if p["code"] == "Floor level" else
                         f"«{p['code']}» — not the ground?")
        if not p["symbol"]:
            r["note"] = ", ".join(x for x in (
                r["note"], "no point symbol found — text position used") if x)
        recs.append(r)
    _survey_checks(recs)
    return recs


def survey_rescale(recs, scale):
    from .survey_pdf import PT_TO_MM
    k = PT_TO_MM / 1000.0 * float(scale)
    for r in recs:
        if "px" in r:
            r["e"], r["n"] = r["px"] * k, r["py"] * k


def survey_apply(recs, codes_on):
    """Recompute ``use`` from the checks, the codes switched on and the
    user's own ticks (``manual`` wins)."""
    for r in recs:
        if r["manual"] is not None:
            r["use"] = bool(r["manual"])
        else:
            r["use"] = (not r["hard"]) and codes_on.get(r["code"] or "(none)", True)
    return sum(1 for r in recs if r["use"])


_SURVEY = None
_SURVEY_OPEN = None
SURVEY_DIR_KEY = "plugins/topology_tool/survey_dir"


def _make_survey_view_class():
    """The sheet (Plan Import's page view) with the found points on it:
    green = used, orange = left out; a click selects the point."""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QPainter, QPen
    from .page_view import make_page_view_class

    Base = make_page_view_class()

    class SurveyView(Base):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._marks = []          # [(x_pt, y_pt, used, label)]
            self._sel = -1
            self.on_pick = None

        def set_marks(self, marks, sel=-1):
            self._marks = list(marks)
            self._sel = sel
            self.update()

        def set_selected(self, i):
            self._sel = i
            self.update()

        def paintEvent(self, ev):
            super().paintEvent(ev)
            if self._img is None or self._page is None or not self._marks:
                return
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            green, orange = QColor(40, 170, 70), QColor(240, 140, 30)
            for i, (x, y, used, _lab) in enumerate(self._marks):
                c = self._to_screen(x, y)
                col = green if used else orange
                p.setPen(QPen(QColor(255, 255, 255), 1.5))
                p.setBrush(col if used else Qt.BrushStyle.NoBrush)
                if not used:
                    p.setPen(QPen(col, 2.5))
                p.drawEllipse(c, 5.5, 5.5)
            if 0 <= self._sel < len(self._marks):
                x, y, used, lab = self._marks[self._sel]
                c = self._to_screen(x, y)
                p.setPen(QPen(QColor(40, 110, 230), 3))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(c, 11, 11)
                if lab:
                    r = p.fontMetrics().boundingRect(lab)
                    box = QRectF(c.x() + 14, c.y() - 10 - r.height(),
                                 r.width() + 10, r.height() + 6)
                    p.fillRect(box, QColor(40, 110, 230))
                    p.setPen(QColor(255, 255, 255))
                    p.drawText(box, Qt.AlignmentFlag.AlignCenter, lab)
            p.end()

        def mouseReleaseEvent(self, ev):
            drag = self._drag
            busy = self.measuring() or self.drawing_rect()
            super().mouseReleaseEvent(ev)
            if busy or (drag is not None and drag[2]) or self.on_pick is None:
                return
            if ev.button() != Qt.MouseButton.LeftButton or self._img is None:
                return
            pos = ev.position()
            best, bd = -1, 14.0
            for i, (x, y, _u, _l) in enumerate(self._marks):
                c = self._to_screen(x, y)
                d = ((c.x() - pos.x()) ** 2 + (c.y() - pos.y()) ** 2) ** 0.5
                if d < bd:
                    best, bd = i, d
            if best >= 0:
                self.on_pick(best)

    return SurveyView


def _make_survey_class():
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QBrush, QColor
    from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                                   QDialog, QDoubleSpinBox,
                                   QGroupBox, QHBoxLayout, QHeaderView,
                                   QInputDialog, QLabel, QListWidget,
                                   QListWidgetItem, QPushButton,
                                   QSplitter, QTableWidget,
                                   QTableWidgetItem, QVBoxLayout, QWidget)
    from .survey_pdf import length_unit_metres
    SurveyView = _make_survey_view_class()

    MAX_ROWS = 20000          # rows shown in the table (all are imported)

    class SurveyDialog(QDialog):
        """Step 1 of «Terrain from Plan»: read the spot heights of a plan
        (PDF), show them on the sheet and in a table (codes, suspicious
        ones in orange) and let the user correct them and the scale.
        «Build Terrain ▸» hands the points to the Terrain from Points
        dialog with its live preview."""

        def __init__(self, viewport, path, parent=None):
            super().__init__(parent)
            self.viewport = viewport
            self.path = path
            self.recs = []
            self.info = {}
            self.codes_on = {}
            self._busy = False
            self.pdf = None            # PDF mode: what survey_pdf read
            self.scale = None
            self._notes = []
            self._found_bits = []
            self.setWindowTitle(f"{TITLE} {VERSION} — Terrain from Plan")
            self.setModal(False)
            self.setAttribute(Qt.WA_DeleteOnClose, True)
            self._build_ui()
            self.resize(860, 640)
            self.load(path)

        # ---- UI ------------------------------------------------------------
        def _build_ui(self):
            lay = QVBoxLayout(self)
            top = QHBoxLayout()
            self.l_file = QLabel(self)
            self.l_file.setTextInteractionFlags(Qt.TextSelectableByMouse)
            b_open = QPushButton("Open…", self)
            b_open.clicked.connect(self._open_other)
            top.addWidget(self.l_file, 1)
            top.addWidget(b_open)
            lay.addLayout(top)
            self.l_found = QLabel(self)
            self.l_found.setWordWrap(True)
            lay.addWidget(self.l_found)

            # plan scale (PDF)
            gs = QGroupBox("Plan", self)
            self.g_scale = gs
            sl = QHBoxLayout(gs)
            self.c_sheet = QComboBox(gs)
            self.c_sheet.currentIndexChanged.connect(self._sheet_changed)
            self.l_sheet = QLabel("Sheet:", gs)
            sl.addWidget(self.l_sheet)
            sl.addWidget(self.c_sheet)
            sl.addSpacing(12)
            sl.addWidget(QLabel("Scale  1 :", gs))
            self.s_scale = QDoubleSpinBox(gs)
            self.s_scale.setRange(1.0, 100000.0)
            self.s_scale.setDecimals(1)
            self.s_scale.setValue(200.0)
            self.s_scale.setKeyboardTracking(False)
            self.s_scale.valueChanged.connect(self._scale_changed)
            sl.addWidget(self.s_scale)
            self.l_scale = QLabel(gs)
            sl.addWidget(self.l_scale, 1)
            self.b_measure = QPushButton("Measure scale…", gs)
            self.b_measure.setToolTip(
                "Click two points on the sheet whose real distance you know "
                "and type that distance.")
            self.b_measure.clicked.connect(self._measure)
            sl.addWidget(self.b_measure)
            sl.addSpacing(12)
            sl.addWidget(QLabel("Heights in:", gs))
            self.c_hunit = QComboBox(gs)
            for code, label, _f in HEIGHT_UNITS:
                self.c_hunit.addItem(label, code)
            self.c_hunit.setEditable(True)
            self.c_hunit.setInsertPolicy(QComboBox.NoInsert)
            self.c_hunit.setCompleter(None)
            self.c_hunit.setMinimumWidth(170)
            self.c_hunit.setToolTip(
                "The unit the heights are written in on the plan. Automatic: "
                "read from the plan — metres on a metric plan, feet on an "
                "imperial one («1\" = 20'», «512'-6\"»). Pick a unit only "
                "when a plan needs converting.\nOr type any unit: dm, yd, "
                "US survey ft, a number with a unit («10 cm») or a number "
                "of metres («0.3048»).")
            self.c_hunit.editTextChanged.connect(self._hunit_changed)
            sl.addWidget(self.c_hunit)
            self._plan_unit = None
            self.c_docunit = QCheckBox("", gs)
            self.c_docunit.setChecked(True)
            self.c_docunit.setVisible(False)
            self.c_docunit.setToolTip(
                "The plan is drawn in another unit than this document: work "
                "on in the plan's unit (the document's units, Preferences ▸ "
                "Units, are switched when the terrain is built — lengths "
                "themselves do not change).")
            sl.addWidget(self.c_docunit)
            lay.addWidget(gs)

            # table | codes
            self.c_notes = QCheckBox("Show only points with a note", self)
            self.c_notes.toggled.connect(self._filter_rows)
            lay.addWidget(self.c_notes)
            split = QSplitter(Qt.Horizontal, self)
            self.table = QTableWidget(0, 7, split)
            self.table.setHorizontalHeaderLabels(
                ["Use", "Point / text", "Easting", "Northing", "Height",
                 "Code", "Note"])
            self.table.verticalHeader().setVisible(False)
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            hh = self.table.horizontalHeader()
            for c in range(6):
                hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
            hh.setSectionResizeMode(6, QHeaderView.Stretch)
            self.table.itemChanged.connect(self._item_changed)
            cw = QWidget(split)
            cl = QVBoxLayout(cw)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.addWidget(QLabel("Codes (untick = leave out):", cw))
            self.codes = QListWidget(cw)
            self.codes.itemChanged.connect(self._code_changed)
            cl.addWidget(self.codes, 1)
            self.view = SurveyView(split)
            self.view.on_pick = self._picked
            split.insertWidget(0, self.view)
            split.addWidget(self.table)
            split.addWidget(cw)
            split.setStretchFactor(0, 5)
            split.setStretchFactor(1, 4)
            split.setStretchFactor(2, 1)
            self.split = split
            self.table.itemSelectionChanged.connect(self._row_selected)
            lay.addWidget(split, 1)

            # placement
            gp = QGroupBox("Placement", self)
            pl = QVBoxLayout(gp)
            self.r_origin = QLabel(
                "The south-west corner of the heights goes to x 0 / y 0, "
                "the lowest height to z 0.", gp)
            self.c_real = QCheckBox("Keep real heights (z = height above "
                                    "sea level)", gp)
            pl.addWidget(self.r_origin)
            pl.addWidget(self.c_real)
            lay.addWidget(gp)

            self.banner = QLabel(self)
            self.banner.setWordWrap(True)
            lay.addWidget(self.banner)
            row = QHBoxLayout()
            row.addStretch(1)
            self.b_build = QPushButton("Build Terrain ▸", self)
            self.b_build.setDefault(True)
            self.b_build.clicked.connect(self._build)
            b_cancel = QPushButton("Cancel", self)
            b_cancel.clicked.connect(self.reject)
            row.addWidget(self.b_build)
            row.addWidget(b_cancel)
            lay.addLayout(row)

        def _banner(self, kind, text):
            # the colours of the terrain dialog's preview banner
            css = {"ok": "background: #1f5f33; color: #e8ffe9;",
                   "warn": "background: #5c4a1a; color: #ffe9b8;",
                   "error": "background: #7a1f1f; color: #ffecec;"}[kind]
            self.banner.setText(text)
            self.banner.setStyleSheet(css + " padding: 6px 8px; border-radius: 3px;")

        # ---- file ------------------------------------------------------------
        def _open_other(self):
            p = survey_ask_file(self)
            if p:
                self.load(p)

        def load(self, path):
            import os
            self.path = path
            self.l_file.setText(f"<b>{os.path.basename(path)}</b> "
                                f"<span style='color:gray'>{os.path.dirname(path)}</span>")
            self.resize(max(self.width(), 1280), max(self.height(), 760))
            self._load_pdf(path, 0)

        # ---- PDF plans -----------------------------------------------------
        def _load_pdf(self, path, page):
            from PySide6.QtWidgets import QApplication
            from .survey_pdf import read_pdf
            self._banner("warn", "Reading the plan…")
            QApplication.processEvents()
            try:
                self.pdf = read_pdf(path, page)
            except Exception as exc:                       # noqa: BLE001
                self.pdf = None
                self.recs = []
                self.table.setRowCount(0)
                self.codes.clear()
                self.view.set_message("Could not read the PDF.")
                self._banner("error", f"Could not read the PDF: {exc}")
                self.b_build.setEnabled(False)
                return
            d = self.pdf
            self._busy = True
            if self.c_sheet.count() != d["pages"]:
                self.c_sheet.clear()
                for i in range(d["pages"]):
                    self.c_sheet.addItem(f"{i + 1} / {d['pages']}", i)
            self.c_sheet.setCurrentIndex(page)
            self.c_sheet.setVisible(d["pages"] > 1)
            self.l_sheet.setVisible(d["pages"] > 1)
            self._plan_unit = d["info"].get("unit")
            self._update_docunit()
            if d["scale"]:
                self.scale = float(d["scale"])
                self.s_scale.setValue(self.scale)
                self._scale_src = ("green", f"read from the plan: «1:{d['scale']}»"
                                   + _imperial_label(d["scale"]
                                                     if self._plan_unit
                                                     == "imperial" else 0))
            else:
                self.scale = float(self.s_scale.value())
                self._scale_src = ("orange", "not found on the plan — "
                                   "check it or use Measure scale")
            self._busy = False
            self._show_scale_src()
            from .page_view import page_points, render_page
            img = render_page(d["vec"], d["texts"])
            self.view.set_image(img, d["info"].get("name") or "",
                                page=(d["vec"].width, d["vec"].height))
            self._snap = page_points(d["vec"])
            n = len(d["recs"])
            nsym = sum(1 for r in d["recs"] if r["symbol"])
            self._found_bits = [f"{n} height texts on the sheet",
                                f"{nsym} with a point symbol",
                                "heights above sea level" if d["info"].get("absolute")
                                else "relative heights (±0.00 system)"]
            self._notes = []
            if n < 3:
                self.recs = []
                self.table.setRowCount(0)
                self.codes.clear()
                self.view.set_marks([])
                self._show_found()
                self._banner("error", "Fewer than three heights found on "
                             "this sheet — is it a vector PDF (not a scan)?")
                self.b_build.setEnabled(False)
                return
            self.recs = survey_from_pdf(d["recs"], self.scale,
                                        self._hfactor() or 1.0)
            xs = [r["e"] for r in self.recs]
            ys = [r["n"] for r in self.recs]
            self.info = {"zone": None, "grid": "local",
                         "extent": (max(xs) - min(xs), max(ys) - min(ys))}
            self.codes_on = {}
            for r in self.recs:
                c = r["code"] or "(none)"
                self.codes_on[c] = self.codes_on.get(c, False) or not r["code_off"]
            survey_apply(self.recs, self.codes_on)
            self._fill_codes()
            self._busy = True
            self.c_notes.setChecked(False)
            self._busy = False
            self._fill_table()
            self._show_found()
            self._update_summary()

        def _show_scale_src(self):
            col, txt = self._scale_src
            c = {"green": "#2e9d4a", "orange": "#e8912d", "blue": "#3a7bd5"}[col]
            self.l_scale.setText(f"<span style='color:{c}'>{txt}</span>")

        def _sheet_changed(self, i):
            if self._busy or self.pdf is None or i < 0:
                return
            self._load_pdf(self.path, int(self.c_sheet.itemData(i)))

        def _scale_changed(self, v):
            if self._busy or self.pdf is None or not self.recs:
                return
            self.scale = float(v)
            if self._scale_src[0] != "blue" or abs(v - getattr(self, "_measured", -1)) > 0.05:
                self._scale_src = ("orange", "typed in")
            self._show_scale_src()
            survey_rescale(self.recs, self.scale)
            xs = [r["e"] for r in self.recs]
            ys = [r["n"] for r in self.recs]
            self.info["extent"] = (max(xs) - min(xs), max(ys) - min(ys))
            self._fill_table()
            self._update_summary()

        def _hfactor(self):
            """Metres per height unit on the plan — None when a typed unit
            cannot be read."""
            code = "auto"
            if hasattr(self, "c_hunit"):
                text = self.c_hunit.currentText().strip()
                i = self.c_hunit.findText(text)
                if i < 0:                          # typed in freely
                    return length_unit_metres(text)
                code = self.c_hunit.itemData(i)
            if code in (None, "auto"):
                code = "ft" if self._plan_unit == "imperial" else "m"
            return dict((c, f) for c, _l, f in HEIGHT_UNITS
                        if f is not None).get(code, 1.0)

        def _docunit_target(self):
            """The document units the plan calls for — or None."""
            if not _pesi3d_units() or self._plan_unit not in (
                    "metric", "imperial"):
                return None
            try:
                from core import units as cu
                cur = cu.model_units_of(self.viewport.scene)
            except Exception:                              # noqa: BLE001
                return None
            imperial = cur.get("length") in ("in", "ft", "ft-in", "in-frac",
                                             "ft-in-frac", "us-ft")
            if self._plan_unit == "imperial" and not imperial:
                return cu.with_profile(cur, "imperial")
            if self._plan_unit == "metric" and imperial:
                return cu.with_profile(cur, "metric")
            return None

        def _update_docunit(self):
            target = self._docunit_target()
            if target is None:
                self.c_docunit.setVisible(False)
                return
            self.c_docunit.setText(
                "Plan in feet — work on in ft-in"
                if self._plan_unit == "imperial" else
                "Metric plan — work on in metres")
            self.c_docunit.setVisible(True)

        def _apply_docunit(self, vp):
            if not (self.c_docunit.isVisible() and self.c_docunit.isChecked()):
                return
            target = self._docunit_target()
            if target is None:
                return
            try:
                from core import units as cu
                cu.apply_units(vp.scene, target)
                vp.scene.version += 1
                notify = getattr(vp, "notify_scene_changed", None)
                if callable(notify):
                    notify()
                else:
                    vp.update()
            except Exception:                              # noqa: BLE001
                pass

        def _hunit_changed(self, *_a):
            f = self._hfactor()
            self.c_hunit.setStyleSheet(
                "" if f else "QComboBox { border: 1px solid #d04040; }")
            if not f:
                self._update_summary()
                return
            for r in self.recs or []:
                if r.get("h_raw") is not None:
                    r["h"] = r["h_raw"] * f
            if self.recs:
                _survey_checks(self.recs)
                survey_apply(self.recs, self.codes_on)
                self._fill_table()
                self._update_summary()

        def _measure(self):
            if self.pdf is None:
                return

            def done(d_pt, _a, _b):
                from .survey_pdf import PT_TO_MM
                mm = d_pt * PT_TO_MM
                U = _pesi3d_units()
                if U:                      # typed in the document's units
                    txt, ok = QInputDialog.getText(
                        self, "Measure scale",
                        f"The two points are {mm:.1f} mm apart on paper.\n"
                        "Real distance between them (any unit, e.g. «10», "
                        "«10 m», «32'»):", text=U["len"](10.0))
                    r = U["units"].parse(txt, "length") if ok else None
                    real = r.value if (r is not None and r.ok) else 0.0
                else:
                    real, ok = QInputDialog.getDouble(
                        self, "Measure scale",
                        f"The two points are {mm:.1f} mm apart on paper.\n"
                        "Real distance between them (m):", 10.0, 0.001,
                        1_000_000.0, 3)
                if not ok or real <= 0:
                    return
                n = real * 1000.0 / mm
                self._measured = round(n, 1)
                self._scale_src = ("blue", f"measured: {mm:.1f} mm on paper = "
                                   f"{_alt_txt(real, 1.0)}"
                                   f"{'' if _pesi3d_units() else ' m'}")
                self.s_scale.setValue(self._measured)
                self._show_scale_src()

            self.view.start_measure(self._snap, done)

        def _marks(self):
            return [(r["px"], r["py"], r["use"],
                     f"{r.get('label') or r['h']}  ·  {r['code']}")
                    for r in self.recs if "px" in r]

        def _picked(self, i):
            if 0 <= i < self.table.rowCount():
                if self.table.isRowHidden(i):
                    self.c_notes.setChecked(False)
                self.table.selectRow(i)
                self.table.scrollToItem(self.table.item(i, 1))

        def _row_selected(self):
            rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
            if self.pdf is not None:
                self.view.set_selected(rows[0] if rows else -1)

        def _show_found(self):
            bits = list(self._found_bits)
            txt = "Recognised: " + " · ".join(bits)
            if self._notes:
                txt += "<br><span style='color:#e8912d'>" + \
                    "<br>".join(self._notes) + "</span>"
            self.l_found.setText(txt)

        def _fill_codes(self):
            self._busy = True
            self.codes.clear()
            for c, (n, _u) in survey_codes(self.recs).items():
                it = QListWidgetItem(f"{c}  ({n})", self.codes)
                it.setData(Qt.UserRole, c)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(Qt.Checked if self.codes_on.get(c, True)
                                 else Qt.Unchecked)
                if not self.codes_on.get(c, True):
                    it.setToolTip("Not the ground (floor level, pipe "
                                  "invert …) — left out. Tick to use.")
                    it.setForeground(QBrush(QColor("#e8912d")))
            self._busy = False

        def _fill_table(self):
            self._busy = True
            t = self.table
            t.setUpdatesEnabled(False)
            recs = self.recs[:MAX_ROWS]
            t.setRowCount(len(recs))
            orange = QBrush(QColor("#e8912d"))
            gray = QBrush(QColor(128, 128, 128))
            for i, r in enumerate(recs):
                it = QTableWidgetItem()
                it.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled |
                            Qt.ItemIsSelectable)
                it.setCheckState(Qt.Checked if r["use"] else Qt.Unchecked)
                t.setItem(i, 0, it)
                vals = [r.get("label") or r["no"],
                        "" if r["e"] is None else _alt_txt(r["e"], 1.0),
                        "" if r["n"] is None else _alt_txt(r["n"], 1.0),
                        "" if r["h"] is None else _alt_txt(r["h"], 1.0),
                        r["code"], r["note"]]
                for c, v in enumerate(vals, start=1):
                    cell = QTableWidgetItem(v)
                    if c in (2, 3, 4):
                        cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if r["note"] and not r["use"]:
                        cell.setForeground(orange)
                    elif not r["use"]:
                        cell.setForeground(gray)
                    t.setItem(i, c, cell)
            t.setUpdatesEnabled(True)
            self._busy = False
            self._filter_rows()
            if self.pdf is not None:
                self.view.set_marks(self._marks(), self.view._sel)

        def _filter_rows(self, *_a):
            only = self.c_notes.isChecked()
            n = sum(1 for r in self.recs if r["note"])
            self.c_notes.setText(f"Show only points with a note ({n})")
            for i, r in enumerate(self.recs[:MAX_ROWS]):
                self.table.setRowHidden(i, only and not r["note"])

        def _restyle_row(self, i):
            r = self.recs[i]
            orange = QBrush(QColor("#e8912d"))
            gray = QBrush(QColor(128, 128, 128))
            normal = QBrush(self.palette().text().color())
            for c in range(1, 7):
                cell = self.table.item(i, c)
                if cell is None:
                    continue
                cell.setForeground(orange if (r["note"] and not r["use"])
                                   else gray if not r["use"] else normal)

        def _item_changed(self, item):
            if self._busy or item.column() != 0:
                return
            i = item.row()
            if not 0 <= i < len(self.recs):
                return
            self.recs[i]["manual"] = item.checkState() == Qt.Checked
            survey_apply(self.recs, self.codes_on)
            self._restyle_row(i)
            if self.pdf is not None:
                self.view.set_marks(self._marks(), self.view._sel)
            self._update_summary()

        def _code_changed(self, item):
            if self._busy:
                return
            c = item.data(Qt.UserRole)
            self.codes_on[c] = item.checkState() == Qt.Checked
            for r in self.recs:
                if (r["code"] or "(none)") == c:
                    r["manual"] = None
            survey_apply(self.recs, self.codes_on)
            self._fill_table()
            self._update_summary()

        def _update_summary(self, *_a):
            if not self.recs:
                return
            used = sum(1 for r in self.recs if r["use"])
            off = len(self.recs) - used
            ex = self.info.get("extent", (0, 0))
            if used < 3:
                self._banner("error", f"Only {used} points ticked — "
                             "a terrain needs at least three.")
                self.b_build.setEnabled(False)
                return
            if not self._hfactor():
                self._banner("error", "Heights in: unknown unit — pick one or "
                             "type e.g. dm, yd, US survey ft, 10 cm or 0.3048 "
                             "(metres).")
                self.b_build.setEnabled(False)
                return
            txt = (f"<b>{used:,} of {len(self.recs):,} heights</b> go into "
                   f"the terrain · area {ex[0]:,.0f} × {ex[1]:,.0f} m")
            if off:
                txt += f" · {off} left out (orange — see Note)"
            if len(self.recs) > MAX_ROWS:
                txt += f" · table shows the first {MAX_ROWS:,} rows"
            if self._scale_src[0] == "orange":
                txt += " · <b>check the scale</b>"
            self._banner("warn" if self._scale_src[0] == "orange" else "ok", txt)
            self.b_build.setEnabled(True)

        # ---- hand over ---------------------------------------------------------
        def points(self):
            """Local points and a description of the placement."""
            pts, origin = survey_to_local(self.recs,
                                          keep_height=self.c_real.isChecked())
            return pts, origin, "origin"

        def _build(self):
            import os
            if not self._hfactor():
                return
            pts, origin, how = self.points()
            if len(pts) < 3:
                return
            pts = dedupe_points(pts)
            data = {"mode": "points", "points": pts,
                    "label": f"plan {os.path.basename(self.path)}",
                    "source": {"file": os.path.basename(self.path),
                               "placement": how,
                               "origin": list(origin) if origin else None,
                               "scale": self.scale}}
            vp, parent = self.viewport, self.parent()
            self._apply_docunit(vp)
            self.accept()
            _dialog(vp, data, None, parent)
            if origin is not None:
                _e0, _n0, h0 = origin
                vp.flash_status(
                    f"{TITLE}: lowest height {_alt_txt(h0, 1.0, 2)} is at z 0."
                    if h0 else
                    f"{TITLE}: heights kept above sea level.",
                    8000)

        def done(self, r):
            global _SURVEY_OPEN
            if _SURVEY_OPEN is self:
                _SURVEY_OPEN = None
            super().done(r)

    return SurveyDialog


def survey_ask_file(parent):
    from PySide6.QtCore import QSettings
    try:
        from views.filedialogs import file_dialogs as fd
    except Exception:  # noqa: BLE001
        from PySide6.QtWidgets import QFileDialog as fd
    st = QSettings()
    start = str(st.value(SURVEY_DIR_KEY, "") or "")
    path, _ = fd.getOpenFileName(
        parent, f"{TITLE} — Open a plan with spot heights", start,
        "Plan with spot heights (*.pdf);;All files (*)")
    if path:
        import os
        st.setValue(SURVEY_DIR_KEY, os.path.dirname(path))
    return path


def show_survey(viewport, parent=None, path=None):
    """Extensions ▸ Topology ▸ Terrain from Plan…"""
    global _SURVEY, _SURVEY_OPEN
    parent = parent or viewport.window()
    if path is None:
        path = survey_ask_file(parent)
    if not path:
        return None
    if _SURVEY is None:
        _SURVEY = _make_survey_class()
    if _SURVEY_OPEN is not None:
        try:
            _SURVEY_OPEN.reject()
        except RuntimeError:
            pass
    dlg = _SURVEY(viewport, path, parent)
    _SURVEY_OPEN = dlg
    dlg.show()
    dlg.raise_()
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, dlg.view.fit)          # whole sheet once laid out
    return dlg


# ---------------------------------------------------------------------------
# Toolbar (PESI3D): icons drawn in IngeTrazo's own icon style
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# PESI3D unit fields — keep this block identical in every PESI3D plugin.
# Every length, angle and number field shows and reads the units of the
# open document (IngeTrazo ▸ Preferences ▸ Units: length unit and form,
# precision, angle unit, decimal separator). value() stays in metres /
# degrees, so the code behind a dialog never converts anything.
# ---------------------------------------------------------------------------
_PESI3D_UNITS = {}


def _pesi3d_units():
    """``{"Length", "Angle", "Area", "Number", "len", "area", "angle",
    "num"}`` —
    field classes and formatters in the document's units, or ``None`` on
    IngeTrazo builds before 0.5.8 (then the plain fields are used)."""
    if "ok" in _PESI3D_UNITS:
        return _PESI3D_UNITS["ok"]
    try:
        import math as _m
        from core import units
        from views.length_field import LengthSpinBox
        from PySide6.QtGui import QValidator
        from PySide6.QtWidgets import QDoubleSpinBox
    except Exception:  # noqa: BLE001 - an older IngeTrazo
        _PESI3D_UNITS["ok"] = None
        return None

    def _read_number(text, suffix):
        t = text.strip()
        if suffix and t.endswith(suffix.strip()):
            t = t[: -len(suffix.strip())]
        t = t.replace(" ", "").replace(",", ".")
        try:
            return float(t)
        except ValueError:
            return None

    class _Field(QDoubleSpinBox):
        def _read(self, text):                     # → value or None
            raise NotImplementedError

        def valueFromText(self, text):
            v = self._read(text)
            return self.value() if v is None else v

        def validate(self, text, pos):
            v = self._read(text)
            ok = v is not None and \
                self.minimum() - 1e-9 <= v <= self.maximum() + 1e-9
            return (QValidator.Acceptable if ok else QValidator.Intermediate,
                    text, pos)

        def fixup(self, text):
            return text

    class AngleSpinBox(_Field):
        """value() in degrees; text in the document's angle unit (°, rad,
        gon) and angle precision (at least ``decimals``)."""

        def __init__(self, parent=None, minimum=-360.0, maximum=360.0,
                     decimals=1):
            super().__init__(parent)
            self._unit = units.unit_setting("angle") or "deg"
            self._shown = max(int(decimals),
                              int(units.unit_setting("angle_precision") or 1))
            super().setDecimals(9)
            self.setRange(minimum, maximum)
            self.setSingleStep({"deg": 1.0, "grad": 0.9}.get(
                self._unit, _m.degrees(0.01)))
            self.setKeyboardTracking(False)

        def textFromValue(self, value):
            return units.localized(units.format_angle(
                _m.radians(value), self._unit, self._shown))

        def _read(self, text):
            r = units.parse(text, "angle", self._unit)
            return _m.degrees(r.value) if r.ok else None

    class AreaSpinBox(_Field):
        """value() in m²; text in the document's area unit and precision."""

        def __init__(self, parent=None, minimum=0.0, maximum=1e6):
            super().__init__(parent)
            u = units.unit_setting("area") or "auto"
            self._unit = (units.area_unit_for(units.model_unit())
                          if u == "auto" else u)
            self._shown = max(2, int(units.unit_setting("area_precision")
                                     or 2))
            super().setDecimals(9)
            self.setRange(minimum, maximum)
            self.setSingleStep(units.convert(
                10 ** -self._shown, self._unit, "m2"))
            self.setKeyboardTracking(False)

        def textFromValue(self, value):
            return units.localized(units.format_area(
                value, self._unit, self._shown))

        def _read(self, text):
            r = units.parse(text, "area", self._unit)
            return r.value if r.ok else None

    class NumberSpinBox(_Field):
        """A plain number (%, passes, factor …) with the document's decimal
        separator; «1,5» and «1.5» are both read."""

        def __init__(self, parent=None, minimum=0.0, maximum=1e6,
                     decimals=2, suffix=""):
            super().__init__(parent)
            self._dec, self._suf = int(decimals), suffix
            super().setDecimals(max(int(decimals), 6))
            self.setRange(minimum, maximum)
            self.setSingleStep(1.0 if decimals == 0 else 10 ** -min(decimals, 1))
            self.setKeyboardTracking(False)

        def textFromValue(self, value):
            return units.localized(f"{value:.{self._dec}f}{self._suf}")

        def _read(self, text):
            pre = self.prefix()
            if pre and text.startswith(pre):
                text = text[len(pre):]
            return _read_number(text, self._suf)

    class Length(LengthSpinBox):
        def __init__(self, parent=None, minimum=0.0, maximum=1000.0,
                     decimals=None):
            super().__init__(parent, minimum=minimum, maximum=maximum,
                             decimals=decimals)
            self.setKeyboardTracking(False)

    def fmt_len(metres, fine=False):
        if fine:
            return units.fmt_len_fine(float(metres))
        return units.fmt_len(float(metres))

    def fmt_area(m2):
        return units.fmt_area(float(m2))

    def fmt_angle(deg):
        return units.fmt_angle_deg(float(deg))

    def fmt_num(v, dec=2):
        return units.localized(f"{float(v):,.{dec}f}".replace(",", " ")
                               if abs(v) >= 1e4 else f"{float(v):.{dec}f}")

    res = {"Length": Length, "Angle": AngleSpinBox, "Number": NumberSpinBox,
           "Area": AreaSpinBox,
           "len": fmt_len, "area": fmt_area, "angle": fmt_angle,
           "num": fmt_num, "units": units}
    _PESI3D_UNITS["ok"] = res
    return res


def _pesi3d_icons():
    """Icon key → draw(painter, ink, accent) on a 48 px canvas."""
    import math  # noqa: F401
    from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: F401
    from PySide6.QtGui import (QBrush, QColor, QPainterPath, QPen,  # noqa: F401
                               QPolygonF)

    def _a(c, alpha):
        return QColor(c.red(), c.green(), c.blue(), alpha)

    def _dot(p, acc, x, y, r=3.2, color=None):
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(color or acc)
        p.drawEllipse(QPointF(x, y), r, r)
        p.restore()

    def _poly(pts):
        return QPolygonF([QPointF(x, y) for x, y in pts])

    def _thin(p, ink, alpha=120, width=1.8, dashed=False):
        pen = QPen(_a(ink, alpha), width, Qt.DashLine if dashed else Qt.SolidLine)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)

    def _pencil(p, ink, acc):
        """Small pencil in the lower right corner = «Edit …»."""
        p.save()
        p.translate(35.5, 34.5)
        p.rotate(45)
        pen = QPen(ink, 2.2)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(acc)
        p.drawRect(QRectF(-3.6, -11.0, 7.2, 13.0))
        p.setBrush(QBrush(ink))
        p.drawPolygon(_poly([(-3.6, 2.0), (3.6, 2.0), (0.0, 8.0)]))
        p.restore()

    def _blob(cx, cy, rx, ry, wob):
        path = QPainterPath()
        import math
        n = 48
        for i in range(n + 1):
            t = 2 * math.pi * i / n
            r = 1 + wob * math.sin(3 * t + 0.6) + wob * 0.6 * math.cos(2 * t)
            x, y = cx + rx * r * math.cos(t), cy + ry * r * math.sin(t)
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        path.closeSubpath()
        return path

    def topo_contours(p, ink, acc):
        p.setBrush(Qt.NoBrush)
        p.drawPath(_blob(24, 25, 17, 14, 0.07))
        p.drawPath(_blob(25, 24, 10.5, 8.5, 0.09))
        p.save()
        p.setBrush(_a(acc, 200))
        p.setPen(Qt.NoPen)
        p.drawPath(_blob(26, 23, 4.5, 3.6, 0.1))
        p.restore()

    def topo_points(p, ink, acc):
        pts = [(9, 34), (18, 22), (26, 36), (31, 16), (39, 30), (24, 27)]
        tris = [(0, 1, 5), (0, 5, 2), (1, 3, 5), (3, 4, 5), (5, 4, 2)]
        p.save()
        _thin(p, ink, 150, 1.8)
        p.setBrush(_a(acc, 70))
        for a, b, c in tris:
            p.drawPolygon(_poly([pts[a], pts[b], pts[c]]))
        p.restore()
        for x, y in pts:
            _dot(p, acc, x, y, 3.6)

    def _hill(p, ink, acc):
        path = QPainterPath()
        path.moveTo(6, 34)
        path.cubicTo(12, 32, 14, 16, 21, 15)
        path.cubicTo(27, 14, 28, 25, 33, 24)
        path.cubicTo(36, 23.5, 38, 20, 42, 21)
        fill = QPainterPath(path)
        fill.lineTo(42, 34)
        fill.closeSubpath()
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(_a(acc, 120))
        p.drawPath(fill)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.drawLine(QPointF(6, 37), QPointF(42, 37))

    def topo_edit(p, ink, acc):
        p.save()
        p.translate(-2, -3)
        _hill(p, ink, acc)
        p.restore()
        _pencil(p, ink, acc)

    def topo_survey(p, ink, acc):
        """A plan sheet with spot heights — each row starts with a point."""
        p.setBrush(Qt.NoBrush)
        path = QPainterPath()
        path.moveTo(9, 6)
        path.lineTo(31, 6)
        path.lineTo(39, 14)
        path.lineTo(39, 42)
        path.lineTo(9, 42)
        path.closeSubpath()
        p.drawPath(path)
        p.drawPolyline(_poly([(31, 6), (31, 14), (39, 14)]))
        p.save()
        _thin(p, ink, 150, 2.2)
        for y in (19, 26, 33):
            p.drawLine(QPointF(19, y), QPointF(33, y))
        p.restore()
        for y in (19, 26, 33):
            _dot(p, acc, 14.5, y, 2.9)

    return {"contours": topo_contours, "points": topo_points,
            "survey": topo_survey, "edit": topo_edit}


def _pesi3d_toolbar(app, title, entries):
    """A toolbar of this plugin's own — one icon per command (PESI3D).

    ``entries`` = (icon key, text, tip, callable). The icons are drawn
    like IngeTrazo's own (views/icons.py: 48 px, ink = the palette's text
    colour, 3 px pen, the orange accent) and redrawn when the theme flips.
    The toolbar moves, floats and hides like the built-in ones (right-click
    on any toolbar); its place is kept by its objectName."""
    try:
        from PySide6.QtCore import QEvent, QObject, QSize, Qt
        from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap
        from PySide6.QtWidgets import QApplication, QToolBar
    except Exception:  # noqa: BLE001 — no Qt, no toolbar
        return None
    win = getattr(app, "window", None)
    if win is None:
        return None
    draws = _pesi3d_icons()

    def make_icon(key):
        draw = draws.get(key)
        if draw is None:
            return QIcon()
        qa = QApplication.instance()
        ink = (QColor(qa.palette().windowText().color()) if qa is not None
               else QColor(40, 44, 52))
        pm = QPixmap(48, 48)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(ink, 3.0)
        pen.setJoinStyle(Qt.RoundJoin)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        try:
            draw(p, ink, QColor(243, 115, 41))
        finally:
            p.end()
        return QIcon(pm)

    name = f"pesi3d_{getattr(app, 'key', title)}"
    tb = None
    make = getattr(win, "_new_toolbar", None)     # the host's own builder
    if callable(make):
        try:
            tb = make(title, name)
        except Exception:  # noqa: BLE001
            tb = None
    if tb is None:
        tb = QToolBar(title, win)
        tb.setObjectName(name)
        tb.setMovable(True)
        tb.setFloatable(True)
        try:
            from views.icons import toolbar_icon_px
            px = int(toolbar_icon_px())
        except Exception:  # noqa: BLE001
            px = 24
        tb.setIconSize(QSize(px, px))
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)
        win.addToolBar(Qt.TopToolBarArea, tb)

    actions = []
    for key, text, tip, fn in entries:
        act = QAction(make_icon(key), text, tb)
        act.setToolTip(f"{text}\n{tip}" if tip else text)
        if tip:
            act.setStatusTip(tip)
        act.triggered.connect(lambda _c=False, f=fn: f())
        tb.addAction(act)
        actions.append((act, key))

    class _ThemeWatch(QObject):
        def eventFilter(self, obj, event):  # noqa: N802 — Qt override
            if event.type() in (QEvent.PaletteChange,
                                QEvent.ApplicationPaletteChange,
                                QEvent.StyleChange):
                for a, k in actions:
                    a.setIcon(make_icon(k))
            return False

    watch = _ThemeWatch(tb)
    tb.installEventFilter(watch)
    tb._pesi3d_watch = watch
    _pesi3d_place_later(win)
    return tb


def _pesi3d_place_later(win):
    """A toolbar the saved window layout does not know yet lands at the end
    of the top row, squeezed behind the built-in ones. Once the window is
    laid out, put new PESI3D toolbars on a row of their own under the
    built-in ones — only the first time each one appears; after that the
    user's own arrangement (saved with the window) wins. Every PESI3D
    plugin carries this code; the first one to get here does it for all."""
    if getattr(win, "_pesi3d_place_pending", False):
        return
    win._pesi3d_place_pending = True
    from PySide6.QtCore import QSettings, Qt, QTimer
    from PySide6.QtWidgets import QToolBar

    def place():
        win._pesi3d_place_pending = False
        try:
            st = QSettings()
            key = "plugins/pesi3d/placed_toolbars"
            placed = st.value(key) or []
            if isinstance(placed, str):
                placed = [placed]
            placed = list(placed)
            bars = [t for t in win.findChildren(QToolBar)
                    if t.objectName().startswith("pesi3d_")]
            new = [t for t in bars if t.objectName() not in placed]
            if not new:
                return
            fresh = not placed            # no PESI3D row yet → open one
            for i, t in enumerate(sorted(new, key=lambda t: t.objectName())):
                shown = not t.isHidden()
                win.removeToolBar(t)
                if fresh and i == 0:
                    win.addToolBarBreak(Qt.TopToolBarArea)
                win.addToolBar(Qt.TopToolBarArea, t)
                t.setVisible(shown)
            st.setValue(key, placed + [t.objectName() for t in new])
        except Exception:  # noqa: BLE001 — layout only, never break the app
            pass

    QTimer.singleShot(0, place)


def setup(app) -> None:
    global _APP
    from PySide6.QtCore import QTimer
    _APP = app
    app.add_overlay(_overlay)
    app.add_pickable(_pick, on_select=_on_pick, delete=_on_delete)
    sub = app.add_menu(TITLE)
    sub.addAction("Terrain from Contours…",
                  lambda: show_contours(app.viewport, app.window))
    sub.addAction("Terrain from Points…",
                  lambda: show_points(app.viewport, app.window))
    sub.addAction("Terrain from Plan…",
                  lambda: show_survey(app.viewport, app.window))
    sub.addSeparator()
    sub.addAction("Edit Terrain…", lambda: show_edit(app.viewport, app.window))

    def later(fn):
        return lambda _c=False: QTimer.singleShot(
            0, lambda: fn(app.viewport, app.window))

    def context(menu, selection) -> None:
        scene = app.viewport.scene
        if not scene.selection:
            return
        menu.addSeparator()
        if selected_terrain(scene) is not None:
            menu.addAction("Edit Terrain…").triggered.connect(
                later(show_edit))
            return
        sm = menu.addMenu(TITLE)
        sm.addAction("Terrain from Contours…").triggered.connect(
            later(show_contours))
        sm.addAction("Terrain from Points…").triggered.connect(
            later(show_points))

    app.add_context_menu(context)

    _pesi3d_toolbar(app, TITLE, [
        ("contours", "Terrain from Contours…",
         "Build a terrain from the selected contour lines.",
         lambda: show_contours(app.viewport, app.window)),
        ("points", "Terrain from Points…",
         "Build a terrain from the selected points.",
         lambda: show_points(app.viewport, app.window)),
        ("survey", "Terrain from Plan…",
         "Read the spot heights of a site plan (PDF) and build a terrain.",
         lambda: show_survey(app.viewport, app.window)),
        ("edit", "Edit Terrain…",
         "Change the settings of the selected terrain.",
         lambda: show_edit(app.viewport, app.window)),
    ])
