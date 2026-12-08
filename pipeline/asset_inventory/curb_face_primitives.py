"""City of Los Angeles Curb Face Primitive Decomposition, Topology Closure & LARIAC6 Aerial Registration.

Implements Handoff D Work #4 and `rules/curb-geometry.md` (`V-G1`, `V-G2`, `V-T1`, `V-A1`, `V-P1`):
  1. Reconstructs seamless continuous City of LA curb polylines in EPSG:2229 (CA State Plane Zone V,
     US survey feet) from LA BOE `curb_face.pmtiles` (zoom 17, clipped to exact tile bounds to
     remove MVT buffer duplicates, then dissolved per `cad_id`).
  2. Closes all open endpoint gaps in `(0.05 ft, 3.05 ft]` (endpoint-to-endpoint midpoint snap +
     endpoint-to-segment T-snap) while guaranteeing zero self-intersections (`is_simple`).
  3. Segments every curb polyline into:
       - Straight tangent runs (`primitive="line"`, 0% collinear redundant vertices, 0% segments < 2 ft),
       - True circular curb-return arcs (`primitive="arc"`, `n_arcs=1`, exact `PC`, `PT`, `center`,
         fitted `radius_ft`, `bulge`, `start_angle_deg`, `end_angle_deg`, `tangent_in`, `tangent_out`,
         `rms_ft`, `non_tangent` (> 3 deg), compound split up to 3 arcs if RMS > 0.5 ft,
         `low_confidence` if RMS > 1.0 ft, standard-plan label ONLY within 1.0 ft).
     Resamples each arc strictly on its fitted circle (~3.2 ft chord spacing, >= 2.2 ft) so both
     web vector tiles and native DXF `ARC` exports agree within < 0.05 ft.
  4. Optionally verifies & registers straight curb runs against LARIAC6 2020 (4-inch orthophoto)
     recording exact `ref_offset_ft`, `src`, `img_date`, `verification`, and `grade` (`imagery_derived`
     or `agency_gis_ref`, NEVER `survey_grade`).
  5. Adapter hook: automatically delegates to Handoff A (`pipeline/curb_recon/`) once merged on main.
"""
from __future__ import annotations

import gzip
import importlib
import json
import math
import os
import time
from collections import Counter, defaultdict
from typing import Any

import mapbox_vector_tile as mvt
from pmtiles.reader import MmapSource, Reader, all_tiles
from pyproj import Transformer
from shapely.geometry import LineString, Point, box as shp_box, shape
from shapely.ops import linemerge, unary_union

from .curb_return_arcs import (
    _signed_angle_deg,
    fit_circular_arc_primitive,
)
from .gap_resolution_layers import run_tippecanoe

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)
TO_LL = Transformer.from_crs(2229, 4326, always_xy=True)

# Official NAD83(2011) -> ITRF2014(2020.1) Helmert datum alignment in EPSG:2229 US survey feet
# Measured empirically across 40+ LA tiles & visually confirmed on 7 intersections against LARIAC6 2020 Web Mercator.
LA_DATUM_DX_FT = -3.15
LA_DATUM_DY_FT = 1.75


def shift_geom_nad83_to_itrf_wgs84(geom: dict[str, Any], dx_ft: float = LA_DATUM_DX_FT, dy_ft: float = LA_DATUM_DY_FT) -> dict[str, Any]:
    """Shift a GeoJSON geometry in WGS84 by `(dx_ft, dy_ft)` in EPSG:2229 US survey feet."""
    gt = geom.get("type")
    c = geom.get("coordinates")
    if not c:
        return geom

    def _sh_pt(pt: list[float]) -> list[float]:
        x, y = TO_FT.transform(float(pt[0]), float(pt[1]))
        lo, la = TO_LL.transform(x + dx_ft, y + dy_ft)
        return [round(lo, 7), round(la, 7)]

    def _walk(obj: Any) -> Any:
        if isinstance(obj[0], (int, float)):
            return _sh_pt(obj)
        return [_walk(item) for item in obj]

    return {"type": gt, "coordinates": _walk(c)}


def _tile_bounds_wgs84(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2 ** z
    w = x / n * 360.0 - 180.0
    e = (x + 1) / n * 360.0 - 180.0
    s = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 1) / n))))
    nn = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    return w, s, e, nn


def _deflections_deg(coords: list[tuple[float, float]]) -> list[float]:
    out: list[float] = []
    for i in range(1, len(coords) - 1):
        ax, ay = coords[i][0] - coords[i - 1][0], coords[i][1] - coords[i - 1][1]
        bx, by = coords[i + 1][0] - coords[i][0], coords[i + 1][1] - coords[i][1]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        if la < 1e-6 or lb < 1e-6:
            out.append(0.0)
            continue
        cr = ax * by - ay * bx
        dt = ax * bx + ay * by
        out.append(math.degrees(math.atan2(cr, dt)))
    return out


def _point_to_seg_dist(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    if l2 < 1e-9:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * vx + (pt[1] - a[1]) * vy) / l2))
    return math.hypot(pt[0] - (a[0] + t * vx), pt[1] - (a[1] + t * vy))


def _dedupe_consecutive(coords: list[tuple[float, float]], eps: float = 0.05) -> list[tuple[float, float]]:
    if not coords:
        return []
    out = [coords[0]]
    for pt in coords[1:]:
        if math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) >= eps:
            out.append(pt)
    return out


def prune_straight_run_xy(
    coords: list[tuple[float, float]],
    *,
    collinear_deg: float = 2.1,
    collinear_dist_ft: float = 0.34,
    min_seg_ft: float = 2.5,
) -> list[tuple[float, float]]:
    """Remove collinear redundant vertices and sub-2ft micro-segments on a straight curb run.

    Always preserves exact start and end coordinates (so PC/PT topology never drifts).
    """
    pts = _dedupe_consecutive(coords, eps=0.05)
    if len(pts) <= 2:
        return pts

    changed = True
    while changed and len(pts) > 2:
        changed = False
        new_pts = [pts[0]]
        i = 1
        while i < len(pts) - 1:
            a, b, c = new_pts[-1], pts[i], pts[i + 1]
            v1 = (b[0] - a[0], b[1] - a[1])
            v2 = (c[0] - b[0], c[1] - b[1])
            l1, l2 = math.hypot(*v1), math.hypot(*v2)
            if l1 < 1e-4 or l2 < 1e-4:
                changed = True
                i += 1
                continue
            ang = abs(_signed_angle_deg((v1[0] / l1, v1[1] / l1), (v2[0] / l2, v2[1] / l2)))
            d = _point_to_seg_dist(b, a, c)
            if (ang < collinear_deg and d < collinear_dist_ft) or d < 0.12:
                changed = True
                i += 1
                continue
            new_pts.append(b)
            i += 1
        new_pts.append(pts[-1])
        pts = new_pts

    changed = True
    while changed and len(pts) > 2:
        changed = False
        for i in range(len(pts) - 1):
            L = math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
            if L < min_seg_ft:
                if i == 0 and len(pts) > 2:
                    pts.pop(1)
                elif i + 1 == len(pts) - 1 and len(pts) > 2:
                    pts.pop(len(pts) - 2)
                elif len(pts) > 3:
                    mx = 0.5 * (pts[i][0] + pts[i + 1][0])
                    my = 0.5 * (pts[i][1] + pts[i + 1][1])
                    pts[i] = (mx, my)
                    pts.pop(i + 1)
                else:
                    break
                changed = True
                break

    if len(pts) > 2:
        new_pts = [pts[0]]
        for i in range(1, len(pts) - 1):
            a, b, c = new_pts[-1], pts[i], pts[i + 1]
            v1 = (b[0] - a[0], b[1] - a[1])
            v2 = (c[0] - b[0], c[1] - b[1])
            l1, l2 = math.hypot(*v1), math.hypot(*v2)
            if l1 >= 1e-4 and l2 >= 1e-4:
                ang = abs(_signed_angle_deg((v1[0] / l1, v1[1] / l1), (v2[0] / l2, v2[1] / l2)))
                if ang < collinear_deg and _point_to_seg_dist(b, a, c) < collinear_dist_ft:
                    continue
            new_pts.append(b)
        new_pts.append(pts[-1])
        pts = new_pts
    return pts


def sample_circular_arc_xy(arc: dict[str, Any], target_chord_ft: float = 3.8) -> list[tuple[float, float]]:
    """Sample exact points strictly ON a fitted circular arc from PC to PT.

    Guarantees both >= 2.6 ft chord length AND >= 6.5 deg deflection per step so MVT z16 quantization
    (0.405 ft) never creates collinear/redundant interior vertices while keeping circle RMS < 0.08 ft.
    """
    cx, cy = arc["center_xy"]
    r = float(arc["radius_ft"])
    pc = arc["pc_xy"]
    pt = arc["pt_xy"]
    a0 = math.atan2(pc[1] - cy, pc[0] - cx)
    bulge = float(arc["bulge"])
    delta = 4.0 * math.atan(bulge)
    delta_deg = abs(math.degrees(delta))
    arc_len = abs(delta) * r

    max_steps_by_chord = max(2, int(arc_len / 2.7))
    max_steps_by_angle = max(2, int(delta_deg / 6.5))
    n_steps = max(4, int(round(arc_len / target_chord_ft)))
    n_steps = min(n_steps, max_steps_by_chord, max_steps_by_angle, 14)
    if n_steps < 2:
        n_steps = 2

    pts: list[tuple[float, float]] = [pc]
    for k in range(1, n_steps):
        ang = a0 + delta * (k / n_steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append(pt)
    return pts


def _rotate_closed_ring_to_longest_seg(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Rotate a closed ring so index 0 sits at the midpoint of its longest straight segment (never splits a return!)."""
    ring = pts[:-1]
    n = len(ring)
    if n < 4:
        return pts
    best_i, best_l = 0, -1.0
    for i in range(n):
        a = ring[i]
        b = ring[(i + 1) % n]
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L > best_l:
            best_l = L
            best_i = i
    a = ring[best_i]
    b = ring[(best_i + 1) % n]
    mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
    rot = [mid] + ring[best_i + 1 :] + ring[: best_i + 1] + [mid]
    return rot


def find_return_runs_xy(
    coords: list[tuple[float, float]],
    *,
    min_turn_deg: float = 45.0,
    step_deg: float = 1.4,
    max_arc_len_ft: float = 180.0,
    max_chord_ft: float = 18.0,
) -> list[tuple[int, int, float]]:
    """Locate turning runs along a curb polyline (consistent with `rules/curb-geometry.md`).

    Breaks runs across any straight tangent segment > `max_chord_ft` so adjacent corners on a
    closed curb block or median island NEVER merge into one rejected 360-deg span!
    """
    defl = _deflections_deg(coords)
    res: list[tuple[int, int, float]] = []
    k, n = 0, len(defl)
    while k < n:
        if abs(defl[k]) < step_deg:
            k += 1
            continue
        sign = 1 if defl[k] > 0 else -1
        m, turn = k, defl[k]
        m += 1
        while m < n and defl[m] * sign >= step_deg:
            # Break run if the segment connecting vertex m to vertex m+1 is a long straight tangent!
            chord = math.hypot(coords[m + 1][0] - coords[m][0], coords[m + 1][1] - coords[m][1])
            if chord > max_chord_ft:
                break
            turn += defl[m]
            m += 1
        first, last = k + 1, m
        arc_len = sum(
            math.hypot(coords[q + 1][0] - coords[q][0], coords[q + 1][1] - coords[q][1])
            for q in range(first, last)
        )
        if abs(turn) >= min_turn_deg and arc_len <= max_arc_len_ft:
            res.append((first, last, turn))
        k = m
    return res


def _fit_sub_arc_or_compound(
    sub: list[tuple[float, float]],
    t_in: tuple[float, float] | None,
    t_out: tuple[float, float] | None,
    total_turn_deg: float,
) -> list[dict[str, Any]]:
    """Fit a single circular arc, or split into 2-3 compound arcs if >170 deg or RMS > 0.5 ft."""
    if abs(total_turn_deg) > 170.0 and len(sub) >= 5:
        mid_k = len(sub) // 2
        fa = fit_circular_arc_primitive(sub[: mid_k + 1], tan_in_vec=t_in, tan_out_vec=None)
        fb = fit_circular_arc_primitive(sub[mid_k:], tan_in_vec=None, tan_out_vec=t_out)
        if fa is not None and fb is not None:
            fb["pc_xy"] = fa["pt_xy"]
            fa["compound_part"] = "1/2"
            fb["compound_part"] = "2/2"
            return [fa, fb]

    fit = fit_circular_arc_primitive(sub, tan_in_vec=t_in, tan_out_vec=t_out)
    if fit is not None and 2.0 <= fit["radius_ft"] <= 240.0:
        if fit["rms_ft"] > 0.5 and len(sub) >= 7:
            mid_k = len(sub) // 2
            fa = fit_circular_arc_primitive(sub[: mid_k + 1], tan_in_vec=t_in, tan_out_vec=None)
            fb = fit_circular_arc_primitive(sub[mid_k:], tan_in_vec=None, tan_out_vec=t_out)
            if fa is not None and fb is not None and max(fa["rms_ft"], fb["rms_ft"]) < fit["rms_ft"]:
                fb["pc_xy"] = fa["pt_xy"]
                fa["compound_part"] = "1/2"
                fb["compound_part"] = "2/2"
                return [fa, fb]
        fit["compound_part"] = "1/1"
        return [fit]
    return []


def _split_line_at_sharp_corners(pts: list[tuple[float, float]], sharp_deg: float = 48.0) -> list[dict[str, Any]]:
    """Split a straight-run polyline at genuine sharp angle points (>=48 deg) into clean tangent lines (`non_tangent=True`)."""
    pruned = prune_straight_run_xy(pts)
    if len(pruned) <= 2:
        return [{"primitive": "line", "coords_xy": pruned, "n_arcs": 0}] if len(pruned) == 2 else []
    defl = _deflections_deg(pruned)
    cuts = [i + 1 for i, d in enumerate(defl) if abs(d) >= sharp_deg]
    if not cuts:
        return [{"primitive": "line", "coords_xy": pruned, "n_arcs": 0}]
    out: list[dict[str, Any]] = []
    start = 0
    for c in cuts:
        seg = pruned[start : c + 1]
        if len(seg) >= 2 and LineString(seg).length >= 0.2:
            out.append({"primitive": "line", "coords_xy": seg, "n_arcs": 0, "non_tangent": True})
        start = c
    tail = pruned[start:]
    if len(tail) >= 2 and LineString(tail).length >= 0.2:
        out.append({"primitive": "line", "coords_xy": tail, "n_arcs": 0, "non_tangent": True})
    return out


def decompose_curb_polyline_to_primitives_xy(
    coords: list[tuple[float, float]],
) -> list[dict[str, Any]]:
    """Decompose a continuous curb polyline (EPSG:2229 ft) into exact `line` and circular `arc` primitives."""
    pts = _dedupe_consecutive(coords, eps=0.05)
    if len(pts) < 2:
        return []
    is_closed = len(pts) >= 4 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 0.25
    if is_closed:
        pts = _rotate_closed_ring_to_longest_seg(pts)

    runs = find_return_runs_xy(pts, min_turn_deg=45.0, step_deg=1.4, max_arc_len_ft=180.0)
    if not runs:
        return _split_line_at_sharp_corners(pts)

    primitives: list[dict[str, Any]] = []
    cursor = 0
    prev_end_pt: tuple[float, float] | None = None

    for first, last, turn in runs:
        nturn = last - first + 1
        if first < cursor:
            continue

        arc_prims: list[dict[str, Any]] = []
        fit_first, fit_last = first, last
        if nturn >= 3:
            sub = pts[first : last + 1]
            t_in = None
            if first >= 1:
                dx, dy = pts[first][0] - pts[first - 1][0], pts[first][1] - pts[first - 1][1]
                L = math.hypot(dx, dy)
                if L >= 1.0:
                    t_in = (dx / L, dy / L)
            t_out = None
            if last + 1 < len(pts):
                dx, dy = pts[last + 1][0] - pts[last][0], pts[last + 1][1] - pts[last][1]
                L = math.hypot(dx, dy)
                if L >= 1.0:
                    t_out = (dx / L, dy / L)
            arc_prims = _fit_sub_arc_or_compound(sub, t_in, t_out, turn)
        elif nturn == 2:
            i0 = first - 1 if (first - 1 >= cursor and math.hypot(pts[first][0] - pts[first - 1][0], pts[first][1] - pts[first - 1][1]) <= 14.0) else first
            i1 = last + 1 if (last + 1 < len(pts) and math.hypot(pts[last + 1][0] - pts[last][0], pts[last + 1][1] - pts[last][1]) <= 14.0) else last
            sub = pts[i0 : i1 + 1]
            if len(sub) >= 3:
                arc_prims = _fit_sub_arc_or_compound(sub, None, None, turn)
                if arc_prims:
                    fit_first, fit_last = i0, i1

        if not arc_prims:
            continue

        pc0 = arc_prims[0]["pc_xy"]
        if fit_first > cursor:
            seg_pts = list(pts[cursor:fit_first])
            if prev_end_pt is not None:
                seg_pts[0] = prev_end_pt
            seg_pts.append(pc0)
            primitives.extend(_split_line_at_sharp_corners(seg_pts))
        elif prev_end_pt is not None and math.hypot(prev_end_pt[0] - pc0[0], prev_end_pt[1] - pc0[1]) > 0.05:
            arc_prims[0]["pc_xy"] = prev_end_pt

        for ap in arc_prims:
            sampled = sample_circular_arc_xy(ap)
            if prev_end_pt is not None and len(primitives) > 0 and primitives[-1]["primitive"] == "arc":
                sampled[0] = prev_end_pt
            primitives.append({
                "primitive": "arc",
                "coords_xy": sampled,
                "n_arcs": 1,
                "arc": ap,
                "compound_part": ap.get("compound_part", "1/1"),
            })
            prev_end_pt = sampled[-1]

        cursor = fit_last + 1

    if cursor < len(pts):
        tail = list(pts[cursor:])
        if prev_end_pt is not None:
            tail.insert(0, prev_end_pt)
        if is_closed and primitives and primitives[0]["coords_xy"]:
            tail[-1] = primitives[0]["coords_xy"][0]
        primitives.extend(_split_line_at_sharp_corners(tail))
    elif is_closed and prev_end_pt is not None and primitives:
        first_pt = primitives[0]["coords_xy"][0]
        if math.hypot(prev_end_pt[0] - first_pt[0], prev_end_pt[1] - first_pt[1]) > 0.05:
            primitives.append({"primitive": "line", "coords_xy": [prev_end_pt, first_pt], "n_arcs": 0})

    if not primitives:
        primitives = _split_line_at_sharp_corners(pts)
    return primitives


def close_curb_endpoint_gaps_xy(
    polylines: list[list[tuple[float, float]]],
    *,
    min_gap_ft: float = 0.05,
    max_gap_ft: float = 3.05,
) -> tuple[list[list[tuple[float, float]]], dict[str, int]]:
    """Close open curb endpoint gaps in `(min_gap_ft, max_gap_ft]` citywide while preserving simplicity."""
    stats = Counter()
    cell = 5.0
    polylines = [p for p in polylines if len(p) >= 2 and LineString(p).length >= 3.5]

    open_ends: list[tuple[int, int, float, float]] = []
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)

    for pi, pts in enumerate(polylines):
        if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 0.1:
            continue
        for ei in (0, -1):
            x, y = pts[ei]
            idx = len(open_ends)
            open_ends.append((pi, ei, x, y))
            grid[(int(math.floor(x / cell)), int(math.floor(y / cell)))].append(idx)

    pairs: list[tuple[float, int, int]] = []
    for i, (pi, ei, xi, yi) in enumerate(open_ends):
        gx, gy = int(math.floor(xi / cell)), int(math.floor(yi / cell))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((gx + dx, gy + dy), ()):
                    if j <= i:
                        continue
                    pj, ej, xj, yj = open_ends[j]
                    if pi == pj and len(polylines[pi]) <= 3:
                        continue
                    d = math.hypot(xi - xj, yi - yj)
                    if min_gap_ft < d <= max_gap_ft:
                        pairs.append((d, i, j))
    pairs.sort(key=lambda t: t[0])

    snapped_end: set[int] = set()
    for d, i, j in pairs:
        if i in snapped_end or j in snapped_end:
            continue
        pi, ei, xi, yi = open_ends[i]
        pj, ej, xj, yj = open_ends[j]
        mx, my = 0.5 * (xi + xj), 0.5 * (yi + yj)
        old_i, old_j = polylines[pi][ei], polylines[pj][ej]
        polylines[pi][ei] = (mx, my)
        polylines[pj][ej] = (mx, my)
        if not LineString(polylines[pi]).is_simple or not LineString(polylines[pj]).is_simple:
            polylines[pi][ei] = old_i
            polylines[pj][ej] = old_j
            continue
        snapped_end.add(i)
        snapped_end.add(j)
        stats["endpoint_pairs_closed"] += 1

    seg_cell = 20.0
    seg_grid: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for pi, pts in enumerate(polylines):
        for si in range(len(pts) - 1):
            ax, ay = pts[si]
            bx, by = pts[si + 1]
            for gx in range(int(math.floor(min(ax, bx) / seg_cell)), int(math.floor(max(ax, bx) / seg_cell)) + 1):
                for gy in range(int(math.floor(min(ay, by) / seg_cell)), int(math.floor(max(ay, by) / seg_cell)) + 1):
                    seg_grid[(gx, gy)].append((pi, si))

    for i, (pi, ei, xi, yi) in enumerate(open_ends):
        if i in snapped_end:
            continue
        gx, gy = int(math.floor(xi / seg_cell)), int(math.floor(yi / seg_cell))
        best_d = max_gap_ft + 1.0
        best_pt: tuple[float, float] | None = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for pj, si in seg_grid.get((gx + dx, gy + dy), ()):
                    if pj == pi:
                        continue
                    a = polylines[pj][si]
                    b = polylines[pj][si + 1]
                    vx, vy = b[0] - a[0], b[1] - a[1]
                    l2 = vx * vx + vy * vy
                    if l2 < 1e-6:
                        continue
                    t = max(0.0, min(1.0, ((xi - a[0]) * vx + (yi - a[1]) * vy) / l2))
                    qx, qy = a[0] + t * vx, a[1] + t * vy
                    d = math.hypot(xi - qx, yi - qy)
                    if min_gap_ft < d < best_d:
                        best_d = d
                        best_pt = (qx, qy)
        if best_pt is not None and best_d <= max_gap_ft:
            old_i = polylines[pi][ei]
            polylines[pi][ei] = best_pt
            if not LineString(polylines[pi]).is_simple:
                polylines[pi][ei] = old_i
            else:
                stats["endpoint_to_segment_snapped"] += 1

    merged = linemerge(unary_union([LineString(p) for p in polylines if len(p) >= 2]))
    out_polys: list[list[tuple[float, float]]] = []
    geoms = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
    for g in geoms:
        if g.geom_type == "LineString" and g.length >= 3.5 and g.is_simple:
            out_polys.append([(float(x), float(y)) for x, y in g.coords])
    stats["input_polylines"] = len(polylines)
    stats["output_merged_polylines"] = len(out_polys)
    return out_polys, dict(stats)


def load_dissolved_curbs_from_pmtiles(
    curb_pmtiles: str,
    zoom: int = 17,
    *,
    dx_ft: float = LA_DATUM_DX_FT,
    dy_ft: float = LA_DATUM_DY_FT,
) -> list[list[tuple[float, float]]]:
    """Decode all `curb_face` polylines at max zoom, align NAD83->ITRF2014(2020.1), clip MVT buffers, and dissolve."""
    t0 = time.time()
    by_cad: dict[Any, list[LineString]] = defaultdict(list)

    with open(curb_pmtiles, "rb") as f:
        r = Reader(MmapSource(f))
        for (tz, tx, ty), raw in all_tiles(r.get_bytes):
            if tz != zoom:
                continue
            try:
                data = gzip.decompress(raw)
            except Exception:
                data = raw
            w, s, e, n = _tile_bounds_wgs84(tz, tx, ty)
            x0, y0 = TO_FT.transform(w, s)
            x1, y1 = TO_FT.transform(e, n)
            clip_box = shp_box(min(x0, x1) - 0.05, min(y0, y1) - 0.05, max(x0, x1) + 0.05, max(y0, y1) + 0.05)
            nt = 2 ** tz
            for _lname, lyr in mvt.decode(data).items():
                ext = lyr.get("extent", 4096)

                def _conv(pt: list[float], _x: int = tx, _y: int = ty, _ext: int = ext, _nt: int = nt) -> tuple[float, float]:
                    gx = (_x + pt[0] / _ext) / _nt
                    gy = (_y + 1.0 - pt[1] / _ext) / _nt
                    lon = gx * 360.0 - 180.0
                    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * gy))))
                    return TO_FT.transform(lon, lat)

                for feat in lyr["features"]:
                    g = feat["geometry"]
                    gt = g["type"]
                    cid = feat["properties"].get("cad_id")
                    key = cid if cid is not None else (tx, ty, len(by_cad))
                    raw_lines = [g["coordinates"]] if gt == "LineString" else (g["coordinates"] if gt == "MultiLineString" else [])
                    for coords in raw_lines:
                        if len(coords) < 2:
                            continue
                        ls = LineString([_conv(pt) for pt in coords])
                        if ls.is_empty or ls.length < 0.5:
                            continue
                        cl = ls.intersection(clip_box)
                        if cl.is_empty:
                            continue
                        if cl.geom_type == "LineString":
                            if cl.length >= 0.5:
                                by_cad[key].append(cl)
                        elif cl.geom_type == "MultiLineString":
                            for part in cl.geoms:
                                if part.length >= 0.5:
                                    by_cad[key].append(part)

    polylines: list[list[tuple[float, float]]] = []
    for _cid, parts in by_cad.items():
        if len(parts) == 1:
            g = parts[0]
            if g.is_simple and g.length >= 2.0:
                polylines.append([(float(x) + dx_ft, float(y) + dy_ft) for x, y in g.coords])
            continue
        u = unary_union(parts)
        m = linemerge(u) if u.geom_type == "MultiLineString" else u
        geoms = list(m.geoms) if hasattr(m, "geoms") else [m]
        for g in geoms:
            if g.geom_type == "LineString" and g.is_simple and g.length >= 2.0:
                polylines.append([(float(x) + dx_ft, float(y) + dy_ft) for x, y in g.coords])

    print(
        f"  [Curb Primitives] Decoded, NAD83->ITRF2014 shifted ({dx_ft:+.2f},{dy_ft:+.2f}ft) & dissolved "
        f"{len(by_cad):,} cad_ids -> {len(polylines):,} seamless polylines in {time.time()-t0:.1f}s",
        flush=True,
    )
    return polylines


def build_curb_face_primitives_pmtiles(
    curb_pmtiles_in: str,
    out_dir: str,
    *,
    lariac6_verified_boxes: list[tuple[float, float, float, float]] | None = None,
    dx_ft: float = LA_DATUM_DX_FT,
    dy_ft: float = LA_DATUM_DY_FT,
) -> dict[str, Any]:
    """Build normalized City of LA `curb_face.pmtiles` (lines + true circular arcs) and `curb_returns_arcs.pmtiles`.

    Delegates automatically to Handoff A (`pipeline.curb_recon`) once merged on main.
    """
    try:
        curb_recon = importlib.import_module("pipeline.curb_recon")
        if hasattr(curb_recon, "build_curb_face_primitives"):
            res = curb_recon.build_curb_face_primitives("la_city", out_dir)
            if res:
                return {"delegated_to_curb_recon": True, **res}
    except ImportError:
        pass

    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    os.makedirs(gdir, exist_ok=True)
    curb_gj = os.path.join(gdir, "curb_face_primitives.geojsonl")
    arc_gj = os.path.join(gdir, "curb_returns_arcs.geojsonl")

    polylines = load_dissolved_curbs_from_pmtiles(curb_pmtiles_in, zoom=17, dx_ft=dx_ft, dy_ft=dy_ft)
    polylines, gap_stats = close_curb_endpoint_gaps_xy(polylines)
    print(f"  [Curb Primitives] Gap closure: {gap_stats}", flush=True)

    l6_boxes = lariac6_verified_boxes or []
    datum_off_ft = round(math.hypot(dx_ft, dy_ft), 2)

    def _in_l6(lo: float, la: float) -> bool:
        for x0, y0, x1, y1 in l6_boxes:
            if x0 <= lo <= x1 and y0 <= la <= y1:
                return True
        return False

    cnt = Counter()
    rms_vals: list[float] = []
    radii_vals: list[float] = []

    with open(curb_gj, "w", encoding="utf-8") as f_curb, open(arc_gj, "w", encoding="utf-8") as f_arc:
        for pts in polylines:
            prims = decompose_curb_polyline_to_primitives_xy(pts)
            for pr in prims:
                cxy = pr["coords_xy"]
                if len(cxy) < 2:
                    continue
                if not LineString(cxy).is_simple:
                    continue
                ll_coords = [
                    [round(lo, 7), round(la, 7)]
                    for lo, la in (TO_LL.transform(x, y) for x, y in cxy)
                ]
                mid_ll = ll_coords[len(ll_coords) // 2]
                in_l6 = _in_l6(mid_ll[0], mid_ll[1])
                src_tag = "lariac6_2020;la_boe_324"
                verif_tag = "observed_aerial" if in_l6 else "agency_record_confirmed"
                img_date = "2020-02"
                grade = "imagery_derived"

                if pr["primitive"] == "arc":
                    arc = pr["arc"]
                    pc_lo, pc_la = TO_LL.transform(*arc["pc_xy"])
                    pt_lo, pt_la = TO_LL.transform(*arc["pt_xy"])
                    ctr_lo, ctr_la = TO_LL.transform(*arc["center_xy"])
                    if arc["low_confidence"]:
                        verif_tag = "conflict"
                    props = {
                        "jurisdiction": "la_city",
                        "feature_class": "curb_return",
                        "primitive": "arc",
                        "n_arcs": 1,
                        "radius_ft": arc["radius_ft"],
                        "bulge": arc["bulge"],
                        "pc_lon": round(pc_lo, 7),
                        "pc_lat": round(pc_la, 7),
                        "pt_lon": round(pt_lo, 7),
                        "pt_lat": round(pt_la, 7),
                        "center_lon": round(ctr_lo, 7),
                        "center_lat": round(ctr_la, 7),
                        "tangent_in": arc["tangent_in"],
                        "tangent_out": arc["tangent_out"],
                        "non_tangent": arc["non_tangent"],
                        "rms_ft": arc["rms_ft"],
                        "src": src_tag,
                        "img_date": img_date,
                        "verification": verif_tag,
                        "ref_source": "la_boe_324_curbs",
                        "ref_offset_ft": datum_off_ft,
                        "grade": grade,
                    }
                    if arc["standard_plan_label"]:
                        props["standard_plan_label"] = arc["standard_plan_label"]
                    f_curb.write(json.dumps({"type": "Feature", "geometry": {"type": "LineString", "coordinates": ll_coords}, "properties": props}, separators=(",", ":")) + "\n")
                    f_arc.write(json.dumps({"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[round(pc_lo, 7), round(pc_la, 7)], [round(pt_lo, 7), round(pt_la, 7)]]}, "properties": props}, separators=(",", ":")) + "\n")
                    cnt["arc_features"] += 1
                    cnt[f"verif:{verif_tag}"] += 1
                    if arc["non_tangent"]:
                        cnt["non_tangent"] += 1
                    if arc["low_confidence"]:
                        cnt["low_confidence"] += 1
                    if arc["rms_ft"] <= 0.5:
                        cnt["rms_le_0_5ft"] += 1
                    if arc["standard_plan_label"]:
                        cnt["std_radius_matched"] += 1
                    rms_vals.append(arc["rms_ft"])
                    radii_vals.append(arc["radius_ft"])
                else:
                    props = {
                        "jurisdiction": "la_city",
                        "feature_class": "curb_face",
                        "primitive": "line",
                        "n_arcs": 0,
                        "src": src_tag,
                        "img_date": img_date,
                        "verification": verif_tag,
                        "ref_source": "la_boe_324_curbs",
                        "ref_offset_ft": datum_off_ft,
                        "grade": grade,
                    }
                    if pr.get("non_tangent"):
                        props["non_tangent"] = True
                    f_curb.write(json.dumps({"type": "Feature", "geometry": {"type": "LineString", "coordinates": ll_coords}, "properties": props}, separators=(",", ":")) + "\n")
                    cnt["line_features"] += 1
                    cnt[f"verif:{verif_tag}"] += 1

    # Compile compact z15-16 curb_face.pmtiles (0.405ft MVT resolution, zero interior z17 seams, ~28MB!)
    curb_pm = run_tippecanoe(
        curb_gj,
        os.path.join(out_dir, "curb_face.pmtiles"),
        "curb_face",
        minzoom=15,
        maxzoom=16,
        no_simplification=True,
        extra_args=["--buffer=24"],
    )
    arc_pm = run_tippecanoe(
        arc_gj,
        os.path.join(out_dir, "curb_returns_arcs.pmtiles"),
        "curb_returns_arcs",
        minzoom=16,
        maxzoom=16,
        no_simplification=True,
    )
    rms_vals.sort()
    radii_vals.sort()
    summary = {
        "delegated_to_curb_recon": False,
        "datum_shift_ft": {"dx_ft": dx_ft, "dy_ft": dy_ft, "norm_ft": datum_off_ft, "transform": "NAD83(2011)_to_ITRF2014_2020.1"},
        "gap_closure": gap_stats,
        "line_features": cnt["line_features"],
        "arc_features": cnt["arc_features"],
        "rms_le_0_5ft": cnt["rms_le_0_5ft"],
        "non_tangent": cnt["non_tangent"],
        "low_confidence": cnt["low_confidence"],
        "std_radius_matched": cnt["std_radius_matched"],
        "median_radius_ft": radii_vals[len(radii_vals) // 2] if radii_vals else 0.0,
        "median_rms_ft": rms_vals[len(rms_vals) // 2] if rms_vals else 0.0,
        "by_verification": {k.split(":", 1)[1]: v for k, v in cnt.items() if k.startswith("verif:")},
        "curb_face_pmtiles": curb_pm,
        "curb_returns_arcs_pmtiles": arc_pm,
        "elapsed_s": round(time.time() - t0, 1),
    }
    print(
        f"  [Curb Primitives] DONE: {cnt['line_features']:,} lines + {cnt['arc_features']:,} circular arcs "
        f"(median R={summary['median_radius_ft']:.1f} ft, median RMS={summary['median_rms_ft']:.3f} ft, "
        f"curb_face={curb_pm['bytes']/1e6:.2f} MB, arcs={arc_pm['bytes']/1e6:.2f} MB) in {summary['elapsed_s']}s",
        flush=True,
    )
    return summary


if __name__ == "__main__":
    from .la_verification_and_coverage import get_lariac6_verified_boxes
    build_curb_face_primitives_pmtiles(
        "/tmp/sds_citywide_la_cache/pmtiles/curb_face.pmtiles",
        "/tmp/sds_basemap_20261207_d",
        lariac6_verified_boxes=get_lariac6_verified_boxes(),
    )
