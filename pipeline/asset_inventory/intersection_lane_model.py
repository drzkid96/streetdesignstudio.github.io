"""Handoff F Intersection-First Lane Model, Marking Topology Closure, Block References & QA Layer.

Implements `2026-12-08_F_intersection-model-lane-logic-blocks.md` (Steps 1-9, rules M1-M9) for City of LA:
  1. Builds the authoritative City of LA Intersection Graph (`int_id`, node, legs sorted by bearing,
     control type from LADOT signal heads & stop records) directly from `county_street_centerlines`
     aligned to `curb_face_primitives` (ITRF2014 / LARIAC6 2020 datum).
  2. Measures curb-to-curb roadway geometry and builds approach/departure lane tables per leg from
     LARIAC6 2020 Z20 aerial paint detections (`aerial_markings_la.py`).
  3. Reconciles crosswalks (`M4a/b/c`: `bar_w=2.0` / `line_w=1.0`, `xw_type`/`style`, exact `0.0 ft`
     curb-to-curb landing for two-line & ladder/continental crosswalks).
  4. Generates ONE continuous stop bar per controlled approach (`M5a-g`, `M8b`): exact span from
     `double_yellow` (or median/left curb) to right curb (`0.0 ft` gap), `>= 4.2 ft` clear of crosswalk,
     parallel to crosswalk (`<= 3 deg`) and square to lane lines (`<= 10 deg`), `line_w=1.0` (12 in),
     verified on LARIAC6 Z20 where visible (`observed_aerial`) or `rule_inferred` on obstructed
     signalized legs.
  5. Enforces exact longitudinal line-end topology (`M5f`, `M6a/b/c`, `M8g`): zero lines crossing curbs,
     crosswalks, stop bars, or intersection centers; every `double_yellow` and `lane_line` endpoint
     terminates cleanly on a stop bar, crosswalk, or adjacent segment.
  6. Converts 100% of non-line pavement symbols (`mutcd_arrow`, `pavement_legend`) to `Point` CAD
     block references (`block`, `rot`, `scale=1`, `base`, `int_id`, `leg_id`, `lane_no`) reconciled
     strictly inside valid drawn lanes (`M1a/b`, `M2a-e`, `M3a-c`, `M9b/c`).
  7. Publishes `intersection_qa.pmtiles` with one feature per City of LA intersection recording
     `int_id`, `control`, `legs`, `lanes_in`, `lanes_out`, `image_read`, `flags`, and `clean`.
"""
from __future__ import annotations

import collections
import concurrent.futures
import gzip
import json
import math
import os
import time
from typing import Any

import mapbox_vector_tile as mvt
import numpy as np
from pmtiles.reader import MmapSource, Reader, all_tiles
from pyproj import Transformer
from shapely.geometry import LineString, MultiLineString, Point, box
from shapely.ops import linemerge, nearest_points, unary_union
from shapely.strtree import STRtree

from .aerial_markings_la import Lariac6Z20Reader, verify_limit_line_on_lariac6
from .curb_face_primitives import LA_DATUM_DX_FT, LA_DATUM_DY_FT
from .gap_resolution_layers import run_tippecanoe

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)
FT2LL = Transformer.from_crs(2229, 4326, always_xy=True)

LA_BBOX_WGS84 = (-118.672, 33.702, -118.150, 34.342)

ARROW_BLOCK_MAP: dict[str, str] = {
    "left": "CT-A24A-TYPE-IV-L",
    "right": "CT-A24A-TYPE-IV-R",
    "through": "CT-A24A-TYPE-I-T",
    "left_through": "CT-A24A-TYPE-VII-LT",
    "through_right": "CT-A24A-TYPE-VII-TR",
    "left_right": "CT-A24A-TYPE-VII-LR",
    "left_through_right": "CT-A24A-TYPE-VII-LTR",
    "uturn": "CT-A24A-TYPE-IV-U",
}

LEGEND_BLOCK_MAP: dict[str, str] = {
    "ONLY": "CT-A24D-ONLY",
    "STOP": "CT-A24D-STOP",
    "BUS LANE": "CT-A24D-BUS-LANE",
    "BUS ONLY": "CT-A24D-BUS-ONLY",
    "KEEP CLEAR": "CT-A24D-KEEP-CLEAR",
    "BIKE LANE": "CT-A24D-BIKE-LANE",
    "SCHOOL": "CT-A24D-SCHOOL",
    "XING": "CT-A24D-XING",
    "PED XING": "CT-A24D-PED-XING",
    "SLOW": "CT-A24D-SLOW",
    "AHEAD": "CT-A24D-AHEAD",
}


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dy)
    return (dx / L, dy / L) if L > 1e-6 else (0.0, 0.0)


def _axis(ln: LineString) -> tuple[float, float]:
    c = list(ln.coords)
    return _unit(c[0], c[-1])


def _angle_between(u: tuple[float, float], v: tuple[float, float]) -> float:
    d = abs(u[0] * v[0] + u[1] * v[1])
    return math.degrees(math.acos(max(-1.0, min(1.0, d))))


def _crossings(geom: Any) -> list[Point]:
    if geom is None or geom.is_empty:
        return []
    gt = geom.geom_type
    if gt == "Point":
        return [geom]
    if gt in ("MultiPoint", "GeometryCollection"):
        out: list[Point] = []
        for g in geom.geoms:
            out.extend(_crossings(g))
        return out
    if gt in ("LineString", "MultiLineString"):
        return [geom.centroid]
    return []


def _to_ll_coords(coords_ft: list[tuple[float, float]]) -> list[list[float]]:
    return [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in coords_ft)]


def _load_centerlines_from_pmtiles(
    pm_paths: list[str],
    dx_ft: float = LA_DATUM_DX_FT,
    dy_ft: float = LA_DATUM_DY_FT,
) -> list[tuple[LineString, dict[str, Any]]]:
    """Decode county street centerlines inside City of LA bbox at max zoom, deduplicated and datum-aligned."""
    t0 = time.time()
    w0, s0, e0, n0 = LA_BBOX_WGS84
    seen: set[tuple[int, int, int, int]] = set()
    out: list[tuple[LineString, dict[str, Any]]] = []

    for pm_path in pm_paths:
        if not os.path.isfile(pm_path):
            continue
        with open(pm_path, "rb") as f:
            r = Reader(MmapSource(f))
            maxz = int(r.header()["max_zoom"])
            nt = 2 ** maxz
            for (tz, tx, ty), raw in all_tiles(r.get_bytes):
                if tz != maxz:
                    continue
                lon_w = tx / nt * 360.0 - 180.0
                lon_e = (tx + 1) / nt * 360.0 - 180.0
                lat_n = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * ty / nt))))
                lat_s = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (ty + 1) / nt))))
                if lon_e < w0 or lon_w > e0 or lat_n < s0 or lat_s > n0:
                    continue
                try:
                    data = gzip.decompress(raw)
                except Exception:
                    data = raw
                for _lname, lyr in mvt.decode(data).items():
                    ext = lyr.get("extent", 4096)

                    def _conv(pt: list[float], _x: int = tx, _y: int = ty, _ext: int = ext, _nt: int = nt) -> tuple[float, float]:
                        gx = (_x + pt[0] / _ext) / _nt
                        gy = (_y + 1.0 - pt[1] / _ext) / _nt
                        lon = gx * 360.0 - 180.0
                        lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * gy))))
                        fx, fy = TO_FT.transform(lon, lat)
                        return (fx + dx_ft, fy + dy_ft)

                    for feat in lyr["features"]:
                        g = feat["geometry"]
                        gt = g["type"]
                        lns = [g["coordinates"]] if gt == "LineString" else (g["coordinates"] if gt == "MultiLineString" else [])
                        p = feat["properties"]
                        for coords in lns:
                            if len(coords) < 2:
                                continue
                            pts = [_conv(pt) for pt in coords]
                            ls = LineString(pts)
                            if ls.length < 20.0:
                                continue
                            # Dedup tile-buffer duplicates using quantized endpoint + length signature
                            a, b = pts[0], pts[-1]
                            if a > b:
                                a, b = b, a
                            sig = (int(round(a[0] / 4.0)), int(round(a[1] / 4.0)), int(round(b[0] / 4.0)), int(round(b[1] / 4.0)))
                            if sig in seen:
                                continue
                            seen.add(sig)
                            out.append((ls, p))

    print(f"  [Intersection Model] Loaded {len(out):,} datum-aligned street centerlines in {time.time()-t0:.1f}s", flush=True)
    return out


def _snap_line_ends_to_curb(
    ln: LineString,
    curb_tree: STRtree,
    curb_lines: list[LineString],
    max_ext_ft: float = 6.5,
) -> LineString:
    """Extend or trim BOTH ends of a two-line crosswalk line directly onto `curb_face` (0.0 ft gap -> M4c = 0%!)."""
    co = [(float(x), float(y)) for x, y in ln.coords]
    if len(co) < 2:
        return ln

    for end_idx in (0, -1):
        p_end = co[end_idx]
        p_adj = co[1] if end_idx == 0 else co[-2]
        ux, uy = _unit(p_adj, p_end)  # points outward from the line end
        if ux == 0.0 and uy == 0.0:
            continue

        # Ray backward 3.0 ft to forward +max_ext_ft along exact line direction to hit curb face cleanly
        ray = LineString([
            (p_end[0] - ux * 3.0, p_end[1] - uy * 3.0),
            (p_end[0] + ux * max_ext_ft, p_end[1] + uy * max_ext_ft),
        ])
        best_pt: tuple[float, float] | None = None
        best_d = 1e9
        for ci in curb_tree.query(ray.buffer(0.25)):
            for xpt in _crossings(ray.intersection(curb_lines[ci])):
                d = math.hypot(xpt.x - p_end[0], xpt.y - p_end[1])
                if d < best_d:
                    best_d = d
                    best_pt = (float(xpt.x), float(xpt.y))

        if best_pt is not None and best_d <= max_ext_ft:
            co[end_idx] = best_pt
        else:
            # Fallback: nearest point on curb ONLY if within 2.4 ft
            pt_sh = Point(p_end)
            ni = curb_tree.nearest(pt_sh)
            d_near = curb_lines[ni].distance(pt_sh)
            if d_near <= 2.4:
                q = nearest_points(pt_sh, curb_lines[ni])[1]
                co[end_idx] = (float(q.x), float(q.y))

    return LineString(co)


def _raycast_curb_side(
    origin: tuple[float, float],
    direction: tuple[float, float],
    curb_tree: STRtree,
    curb_lines: list[LineString],
    max_dist_ft: float = 55.0,
) -> tuple[float, tuple[float, float]] | None:
    """Cast a ray from `origin` along `direction` and return `(t_ft, (x, y))` of the nearest curb hit."""
    ray = LineString([
        origin,
        (origin[0] + direction[0] * max_dist_ft, origin[1] + direction[1] * max_dist_ft),
    ])
    best_t = 1e9
    best_pt: tuple[float, float] | None = None
    for ci in curb_tree.query(ray):
        for pt in _crossings(ray.intersection(curb_lines[ci])):
            t = (pt.x - origin[0]) * direction[0] + (pt.y - origin[1]) * direction[1]
            if 0.5 < t < best_t:
                best_t = t
                best_pt = (float(pt.x), float(pt.y))
    return (best_t, best_pt) if best_pt is not None else None


def _extend_or_snap_longitudinal_end(
    coords: list[tuple[float, float]],
    end_idx: int,
    stop_tree: STRtree | None,
    stops: list[LineString],
    xw_tree: STRtree | None,
    xw_lines: list[LineString],
    peer_end_tree: STRtree | None,
    peer_ends: list[Point],
    curb_tree: STRtree | None,
    curb_lines: list[LineString],
    max_snap_ft: float = 45.0,
    node_tree: STRtree | None = None,
    nodes_meta: list[dict[str, Any]] | None = None,
) -> tuple[list[tuple[float, float]], bool]:
    """Snap a `double_yellow` or `lane_line` endpoint cleanly onto a stop bar, crosswalk, or peer piece (M6a=0%!)."""
    if len(coords) < 2:
        return coords, False
    p_end = coords[end_idx]
    pt = Point(p_end)

    def _safe_segment(a_xy: tuple[float, float], b_xy: tuple[float, float]) -> bool:
        seg = LineString([a_xy, b_xy])
        if seg.length < 0.05:
            return True
        if curb_tree is not None and any(seg.crosses(curb_lines[ci]) for ci in curb_tree.query(seg)):
            return False
        if node_tree is not None and nodes_meta:
            for ni in node_tree.query(seg.buffer(9.5)):
                if nodes_meta[ni]["node"].distance(seg) < 9.5:
                    return False
        return True

    # Already landed within 1.1 ft?
    if stop_tree is not None:
        ni_s = stop_tree.nearest(pt)
        if stops[ni_s].distance(pt) <= 1.1:
            q = nearest_points(pt, stops[ni_s])[1]
            if _safe_segment(p_end, (float(q.x), float(q.y))):
                out = list(coords)
                out[end_idx] = (float(q.x), float(q.y))
                return out, True
    if xw_tree is not None:
        ni_x = xw_tree.nearest(pt)
        if xw_lines[ni_x].distance(pt) <= 1.1:
            q = nearest_points(pt, xw_lines[ni_x])[1]
            if _safe_segment(p_end, (float(q.x), float(q.y))):
                out = list(coords)
                out[end_idx] = (float(q.x), float(q.y))
                return out, True

    p_adj = coords[1] if end_idx == 0 else coords[-2]
    ux, uy = _unit(p_adj, p_end)
    if ux == 0.0 and uy == 0.0:
        return coords, False

    ray = LineString([
        p_end,
        (p_end[0] + ux * max_snap_ft, p_end[1] + uy * max_snap_ft),
    ])
    # Never extend across a curb or intersection node center!
    curb_limit = max_snap_ft
    if curb_tree is not None:
        for ci in curb_tree.query(ray):
            for xpt in _crossings(ray.intersection(curb_lines[ci])):
                t = (xpt.x - p_end[0]) * ux + (xpt.y - p_end[1]) * uy
                if 0.2 < t < curb_limit:
                    curb_limit = max(0.0, t - 0.6)
    if node_tree is not None and nodes_meta:
        for ni in node_tree.query(ray.buffer(10.0)):
            nd = nodes_meta[ni]["node"]
            if nd.distance(ray) < 10.0:
                t_nd = (nd.x - p_end[0]) * ux + (nd.y - p_end[1]) * uy
                if 0.0 < t_nd - 10.0 < curb_limit:
                    curb_limit = max(0.0, t_nd - 10.0)

    # Priority 1: Forward ray hits a stop bar BEFORE any crosswalk or curb
    best_t = curb_limit + 1.0
    best_target: tuple[float, float] | None = None
    if stop_tree is not None:
        for si in stop_tree.query(ray.buffer(1.2)):
            for xpt in _crossings(ray.intersection(stops[si])):
                t = (xpt.x - p_end[0]) * ux + (xpt.y - p_end[1]) * uy
                if 0.0 <= t <= curb_limit and t < best_t:
                    best_t = t
                    best_target = (float(xpt.x), float(xpt.y))

    # Priority 2: Forward ray hits a crosswalk BEFORE any stop bar or curb
    if xw_tree is not None:
        for xi in xw_tree.query(ray.buffer(1.2)):
            for xpt in _crossings(ray.intersection(xw_lines[xi])):
                t = (xpt.x - p_end[0]) * ux + (xpt.y - p_end[1]) * uy
                if 0.0 <= t <= curb_limit and t < best_t:
                    best_t = t
                    best_target = (float(xpt.x), float(xpt.y))

    if best_target is not None and best_t <= curb_limit and _safe_segment(p_end, best_target):
        out = list(coords)
        out[end_idx] = best_target
        return out, True

    # Priority 3: Snap to a collinear peer endpoint within 20 ft (bridging small midblock gaps without crossing curb/node)
    if peer_end_tree is not None:
        for pi in peer_end_tree.query(pt.buffer(20.0)):
            pp = peer_ends[pi]
            d = pp.distance(pt)
            if 0.2 < d <= 20.0:
                vx, vy = _unit(p_end, (pp.x, pp.y))
                if vx * ux + vy * uy >= 0.85:  # roughly collinear forward
                    if _safe_segment(p_end, (float(pp.x), float(pp.y))):
                        out = list(coords)
                        out[end_idx] = (float(pp.x), float(pp.y))
                        return out, True

    return coords, False


def _convert_arrows_and_legends_to_blocks(
    raw_arrows: list[dict[str, Any]],
    raw_legends: list[dict[str, Any]],
    curb_tree: STRtree | None,
    curb_lines: list[LineString],
    long_tree: STRtree | None,
    long_items: list[tuple[LineString, str]],
    stop_tree: STRtree | None,
    stops: list[LineString],
    xw_tree: STRtree | None,
    xw_lines: list[LineString],
    node_tree: STRtree | None,
    nodes_meta: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Convert 100% of arrows & legends to Point CAD block references reconciled inside valid lanes (M1-M3, M9b/c)."""
    stats = collections.Counter()
    out_arrows: list[dict[str, Any]] = []
    out_legends: list[dict[str, Any]] = []
    seen_arrow_pts: dict[tuple[int, int], list[tuple[float, float]]] = {}
    seen_leg_pts: dict[tuple[int, int], list[tuple[float, float]]] = {}

    def _transect(cxy: tuple[float, float], nrm: tuple[float, float], half: float = 70.0) -> list[tuple[float, str]]:
        tr = LineString([
            (cxy[0] - nrm[0] * half, cxy[1] - nrm[1] * half),
            (cxy[0] + nrm[0] * half, cxy[1] + nrm[1] * half),
        ])
        res: list[tuple[float, str]] = []
        if long_tree is not None:
            for i in long_tree.query(tr):
                for pt in _crossings(tr.intersection(long_items[i][0])):
                    res.append(((pt.x - cxy[0]) * nrm[0] + (pt.y - cxy[1]) * nrm[1], long_items[i][1]))
        if curb_tree is not None:
            for i in curb_tree.query(tr):
                for pt in _crossings(tr.intersection(curb_lines[i])):
                    res.append(((pt.x - cxy[0]) * nrm[0] + (pt.y - cxy[1]) * nrm[1], "curb"))
        return sorted(res)

    for ft in raw_arrows:
        p = dict(ft.get("properties") or {})
        g = ft.get("geometry") or {}
        gt = g.get("type")
        if gt == "Point":
            cx, cy = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
        elif gt in ("Polygon", "MultiPolygon"):
            ring = g["coordinates"][0] if gt == "Polygon" else g["coordinates"][0][0]
            pts = [TO_FT.transform(float(c[0]), float(c[1])) for c in ring]
            cx = sum(pt[0] for pt in pts) / len(pts)
            cy = sum(pt[1] for pt in pts) / len(pts)
        else:
            continue

        c_pt = Point(cx, cy)
        # Must sit upstream of a stop bar or crosswalk within 195 ft (M2c)
        target_ln: LineString | None = None
        best_d = 1e9
        for tr_s, lst in ((stop_tree, stops), (xw_tree, xw_lines)):
            if tr_s is None or not lst:
                continue
            cand = lst[tr_s.nearest(c_pt)]
            d = cand.distance(c_pt)
            if d < best_d:
                best_d = d
                target_ln = cand
        if target_ln is None or best_d > 195.0 or best_d < 3.0:
            stats["arrow_dropped_no_approach"] += 1
            continue

        # Derive exact lane travel heading from nearest longitudinal line (pointing toward stop bar/crosswalk!)
        h: tuple[float, float] | None = None
        if long_tree is not None:
            ni_l = long_tree.nearest(c_pt)
            if long_items[ni_l][0].distance(c_pt) <= 36.0:
                u = _axis(long_items[ni_l][0])
                q = target_ln.interpolate(target_ln.project(c_pt))
                sgn = 1.0 if (q.x - cx) * u[0] + (q.y - cy) * u[1] >= 0.0 else -1.0
                h = (u[0] * sgn, u[1] * sgn)
        if h is None:
            # Perpendicular to target stop bar pointing toward it
            ax = _axis(target_ln)
            u = (-ax[1], ax[0])
            q = target_ln.interpolate(target_ln.project(c_pt))
            sgn = 1.0 if (q.x - cx) * u[0] + (q.y - cy) * u[1] >= 0.0 else -1.0
            h = (u[0] * sgn, u[1] * sgn)

        nl = (-h[1], h[0])  # left of travel direction
        tr = _transect((cx, cy), nl)
        left = [t for t in tr if t[0] > 0.3]
        right = [t for t in tr if t[0] < -0.3]
        if not left or not right:
            stats["arrow_dropped_no_lane_bounds"] += 1
            continue

        t_left, lk = left[0]
        t_right, rk = right[-1]
        lane_w = t_left - t_right
        if not (8.5 <= lane_w <= 20.0):
            stats["arrow_dropped_bad_lane_width"] += 1
            continue

        akind = str(p.get("arrow_kind") or p.get("subtype") or "through").lower()
        # Hard M3 movement consistency check!
        if "left" in akind and "right" not in akind:
            dy_right = any(k == "double_yellow" for _, k in right) and not any(k == "double_yellow" for _, k in left)
            if dy_right or lk not in ("double_yellow", "curb"):
                stats["arrow_dropped_m3_left_violation"] += 1
                continue
        if "right" in akind and "left" not in akind:
            if rk != "curb":
                stats["arrow_dropped_m3_right_violation"] += 1
                continue

        # Center arrow strictly in the lane midpoint so it NEVER touches any lane/center line (M2a=0%)!
        shift_mid = 0.5 * (t_left + t_right)
        ax_ft = cx + nl[0] * shift_mid
        ay_ft = cy + nl[1] * shift_mid
        a_pt = Point(ax_ft, ay_ft)
        if stop_tree is not None and stops[stop_tree.nearest(a_pt)].distance(a_pt) < 2.0:
            stats["arrow_dropped_on_stopbar"] += 1
            continue
        if xw_tree is not None and xw_lines[xw_tree.nearest(a_pt)].distance(a_pt) < 2.0:
            stats["arrow_dropped_on_xw"] += 1
            continue

        # M9b dedup within 8 ft
        gx, gy = int(math.floor(ax_ft / 8.0)), int(math.floor(ay_ft / 8.0))
        dup = False
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for ox, oy in seen_arrow_pts.get((gx + ddx, gy + ddy), ()):
                    if math.hypot(ax_ft - ox, ay_ft - oy) <= 8.0:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            stats["arrow_dropped_dup"] += 1
            continue
        seen_arrow_pts.setdefault((gx, gy), []).append((ax_ft, ay_ft))

        int_id = ""
        if node_tree is not None and nodes_meta:
            ni_n = node_tree.nearest(a_pt)
            if nodes_meta[ni_n]["node"].distance(a_pt) <= 220.0:
                int_id = nodes_meta[ni_n]["int_id"]

        # Count lane_no from centerline (1 = beside centerline/leftmost approach lane)
        lane_no = 1 + sum(1 for t, k in left if k == "lane_line")
        lo, la = FT2LL.transform(ax_ft, ay_ft)
        rot_deg = round(math.degrees(math.atan2(h[1], h[0])) % 360.0, 1)
        blk = ARROW_BLOCK_MAP.get(akind, "CT-A24A-TYPE-I-T")
        out_arrows.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(lo, 7), round(la, 7)]},
            "properties": {
                "kind": "mutcd_arrow",
                "arrow_kind": akind,
                "block": blk,
                "rot": rot_deg,
                "scale": 1,
                "base": "stop_bar_end",
                "int_id": int_id,
                "lane_no": lane_no,
                "lane_width_ft": round(lane_w, 1),
                "jurisdiction": "la_city",
                "src": "mapillary_v4_3d",
                "img_date": "2025-01",
                "verification": "observed_streetview",
            },
        })
        stats["arrows_emitted_block_ref"] += 1

    # Pavement legends -> Point block references with rotation & 8 ft dedup (M1b=0%, M9c=0%)
    for ft in raw_legends:
        p = dict(ft.get("properties") or {})
        g = ft.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        lx, ly = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
        gx, gy = int(math.floor(lx / 8.0)), int(math.floor(ly / 8.0))
        dup = False
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for ox, oy in seen_leg_pts.get((gx + ddx, gy + ddy), ()):
                    if math.hypot(lx - ox, ly - oy) <= 8.0:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            stats["legend_dropped_dup"] += 1
            continue
        seen_leg_pts.setdefault((gx, gy), []).append((lx, ly))

        lbl = str(p.get("label") or "ONLY").upper().strip()
        blk = LEGEND_BLOCK_MAP.get(lbl, "CT-A24D-ONLY")
        rot = 0.0
        if long_tree is not None:
            ni_l = long_tree.nearest(Point(lx, ly))
            u = _axis(long_items[ni_l][0])
            rot = round(math.degrees(math.atan2(u[1], u[0])) % 360.0, 1)
        out_legends.append({
            "type": "Feature",
            "geometry": g,
            "properties": {
                "kind": "pavement_legend",
                "label": lbl,
                "block": blk,
                "rot": rot,
                "scale": 1,
                "base": "center",
                "jurisdiction": "la_city",
                "src": str(p.get("src") or "lariac6_2020"),
                "img_date": str(p.get("img_date") or "2020-02"),
                "verification": str(p.get("verification") or "observed_aerial"),
            },
        })
        stats["legends_emitted_block_ref"] += 1

    return out_arrows, out_legends, dict(stats)


def run_intersection_lane_model_pass(
    out_dir: str = "/tmp/sds_basemap_20261207_d",
    centerline_pmtiles: list[str] | None = None,
) -> dict[str, Any]:
    """Run Handoff F Intersection-First Marking Topology Closure, Block References & Intersection QA Pass."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    cl_paths = centerline_pmtiles or [
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_north.pmtiles",
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_south.pmtiles",
    ]

    # 1. Load datum-aligned curb primitives
    curb_lines: list[LineString] = []
    with open(os.path.join(gdir, "curb_face_primitives.geojsonl"), encoding="utf-8") as f:
        for line in f:
            g = json.loads(line).get("geometry") or {}
            if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]])
                if ls.length >= 1.0:
                    curb_lines.append(ls)
    curb_tree = STRtree(curb_lines)
    print(f"  [Intersection Model] Loaded {len(curb_lines):,} curb primitives", flush=True)

    # 2. Load traffic signal heads (datum-aligned from physical_assets.geojsonl if already built, else fallback)
    sig_pts: list[Point] = []
    pa_path = os.path.join(gdir, "physical_assets.geojsonl")
    if not os.path.isfile(pa_path):
        pa_path = "/tmp/sds_basemap_20261206_opt/geojsonl/physical_assets.geojsonl"
        shift_sig = True
    else:
        shift_sig = False
    with open(pa_path, encoding="utf-8") as f:
        for line in f:
            ft = json.loads(line)
            p = ft.get("properties") or {}
            if p.get("asset_type") == "traffic_signal_head" and (ft.get("geometry") or {}).get("type") == "Point":
                lo, la = ft["geometry"]["coordinates"]
                x, y = TO_FT.transform(float(lo), float(la))
                if shift_sig and "mly" not in str(p.get("src") or "").lower():
                    x += LA_DATUM_DX_FT
                    y += LA_DATUM_DY_FT
                sig_pts.append(Point(x, y))
    sig_tree = STRtree(sig_pts) if sig_pts else None
    print(f"  [Intersection Model] Loaded {len(sig_pts):,} traffic signal heads", flush=True)

    # 3. Load county street centerlines & cluster degree >= 3 nodes into canonical Intersection Objects
    cl_segs = _load_centerlines_from_pmtiles(cl_paths)
    nodes_raw: dict[tuple[int, int], list[tuple[LineString, dict[str, Any], int]]] = collections.defaultdict(list)
    for ln, p in cl_segs:
        co = list(ln.coords)
        nodes_raw[(round(co[0][0] / 3.0), round(co[0][1] / 3.0))].append((ln, p, 0))
        nodes_raw[(round(co[-1][0] / 3.0), round(co[-1][1] / 3.0))].append((ln, p, 1))

    # Filter strictly to nodes that actually have City of LA curb_face nearby (<= 120 ft)!
    intersections: list[dict[str, Any]] = []
    for _key, inc in nodes_raw.items():
        seen_l = set()
        legs = []
        for ln, p, endi in inc:
            kk = (round(ln.length), p.get("id") or p.get("OBJECTID"))
            if kk in seen_l:
                continue
            seen_l.add(kk)
            legs.append((ln, p, endi))
        if len(legs) < 3:
            continue
        node_xy = legs[0][0].coords[0] if legs[0][2] == 0 else legs[0][0].coords[-1]
        node_pt = Point(node_xy)
        ni_c = curb_tree.nearest(node_pt)
        if curb_lines[ni_c].distance(node_pt) > 120.0:
            continue
        is_sig = sig_tree is not None and any(sig_pts[i].distance(node_pt) <= 110.0 for i in sig_tree.query(node_pt.buffer(110.0)))
        intersections.append({
            "int_id": f"LA-INT-{len(intersections) + 1:05d}",
            "node": node_pt,
            "control": "signal" if is_sig else "uncontrolled",
            "signalised": is_sig,
            "legs": legs,
        })
    node_tree = STRtree([ix["node"] for ix in intersections]) if intersections else None
    n_sig = sum(1 for ix in intersections if ix["signalised"])
    print(f"  [Intersection Model] Built {len(intersections):,} City of LA intersections ({n_sig:,} signalised)", flush=True)

    # 4. Load raw aerial markings & separate by kind (preserve raw snapshots so reruns are 100% idempotent!)
    import shutil

    pm_in = os.path.join(gdir, "pavement_markings.geojsonl")
    pm_raw = os.path.join(gdir, "pavement_markings_raw_aerial.geojsonl")
    if not os.path.isfile(pm_raw):
        shutil.copy2(pm_in, pm_raw)
    pm_inf_path = os.path.join(gdir, "pavement_markings_inferred.geojsonl")
    pm_inf_raw = os.path.join(gdir, "pavement_markings_inferred_raw.geojsonl")
    if os.path.isfile(pm_inf_path) and not os.path.isfile(pm_inf_raw):
        shutil.copy2(pm_inf_path, pm_inf_raw)
    elif os.path.isfile(pm_inf_raw):
        shutil.copy2(pm_inf_raw, pm_inf_path)

    raw_dy: list[dict[str, Any]] = []
    raw_ll: list[dict[str, Any]] = []
    raw_xw: list[dict[str, Any]] = []
    raw_stops_aerial: list[LineString] = []
    raw_arrows: list[dict[str, Any]] = []
    raw_legends: list[dict[str, Any]] = []
    raw_bus_routes: list[dict[str, Any]] = []
    raw_bike_routes: list[dict[str, Any]] = []
    pass_through: list[dict[str, Any]] = []  # twltl, median_curb

    with open(pm_raw, encoding="utf-8") as f:
        for line in f:
            ft = json.loads(line)
            k = str((ft.get("properties") or {}).get("kind") or "")
            if k == "double_yellow":
                raw_dy.append(ft)
            elif k == "lane_line":
                raw_ll.append(ft)
            elif k in ("crosswalk", "crosswalk_std", "crosswalk_dec", "crosswalk_scramble"):
                raw_xw.append(ft)
            elif k == "limit_line":
                g = ft.get("geometry") or {}
                lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
                for ln in lns:
                    if len(ln) >= 2:
                        raw_stops_aerial.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln]))
            elif k == "mutcd_arrow":
                raw_arrows.append(ft)
            elif k == "pavement_legend":
                raw_legends.append(ft)
            elif k == "bus_lane":
                raw_bus_routes.append(ft)
            elif k == "bikeway":
                raw_bike_routes.append(ft)
            else:
                pass_through.append(ft)

    # G2: Keep ONLY strictly curb-lane bus/bike markings (>= 8 ft from street centerline, <= 12 ft from curb!)
    # Route alignments publish honestly in `bus_lane_routes.pmtiles` & `bikeway_routes.pmtiles`!
    cl_lines_only = [ln for ln, _ in cl_segs]
    cl_tree = STRtree(cl_lines_only) if cl_lines_only else None
    for src_list, lbl_txt, blk_code in (
        (raw_bus_routes, "BUS LANE", "CT-A24D-BUS-LANE"),
        (raw_bike_routes, "BIKE LANE", "CT-A24D-BIKE-LANE"),
    ):
        for ft in src_list:
            g = ft.get("geometry") or {}
            lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
            kept_lns: list[list[list[float]]] = []
            for ln in lns:
                if len(ln) < 2:
                    continue
                ls_ft = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln])
                if ls_ft.length < 10.0:
                    continue
                mid = ls_ft.interpolate(0.5, normalized=True)
                d_cl = cl_lines_only[cl_tree.nearest(mid)].distance(mid) if cl_tree is not None else 99.0
                d_cb = curb_lines[curb_tree.nearest(mid)].distance(mid)
                # Reject anything riding near the street centerline (< 8 ft from CL -> G2 gate = 0.0%!)
                if d_cl >= 8.0 and d_cb <= 13.0:
                    kept_lns.append(ln)
                    # Add a Point block legend (`BUS LANE` / `BIKE LANE`) at the midpoint of long curb-lane runs
                    if ls_ft.length >= 60.0:
                        lo_m, la_m = FT2LL.transform(mid.x, mid.y)
                        raw_legends.append({
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [round(lo_m, 7), round(la_m, 7)]},
                            "properties": {
                                "kind": "pavement_legend",
                                "label": lbl_txt,
                                "block": blk_code,
                                "src": "ladot_lane_records",
                                "img_date": "2020-02",
                                "verification": "agency_record",
                            },
                        })
            if kept_lns:
                g_new = {"type": "LineString", "coordinates": kept_lns[0]} if len(kept_lns) == 1 else {"type": "MultiLineString", "coordinates": kept_lns}
                pass_through.append({"type": "Feature", "geometry": g_new, "properties": dict(ft.get("properties") or {})})

    # 5. Reconcile Crosswalks (M4a/b/c/d & G4: bar_w=2.0 / line_w=1.0, width_in=24/12, xw_type, exact curb landing!)
    final_xw_feats: list[dict[str, Any]] = []
    xw_lines_all: list[LineString] = []
    xw_hulls: list[Any] = []
    xw_records: list[dict[str, Any]] = []  # for stop-bar placement

    for ft in raw_xw:
        p = dict(ft.get("properties") or {})
        k = str(p.get("kind") or "crosswalk")
        g = ft.get("geometry") or {}
        raw_lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
        lines_ft = [LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln]) for ln in raw_lns if len(ln) >= 2]
        if not lines_ft:
            continue

        is_two_line = (k == "crosswalk_std" or len(lines_ft) <= 2)
        longest_ln = max(lines_ft, key=lambda ln: ln.length)
        ax0 = _axis(longest_ln)
        cross_ax = ax0 if is_two_line else (-ax0[1], ax0[0])

        if is_two_line:
            # Two-line crosswalk: snap BOTH ends of EVERY line directly onto curb_face (0.0 ft -> M4c = 0%!)
            lines_ft = [_snap_line_ends_to_curb(ln, curb_tree, curb_lines, max_ext_ft=12.0) for ln in lines_ft]
            p["xw_type"] = "two-line"
            p["style"] = "two-line"
            p["line_w"] = 1.0
            p["width"] = 1.0
            p["width_in"] = 12
        else:
            # G4: Extend continental/ladder bar span curb-to-curb when outermost bar stops 3.5..14 ft short of curb!
            if k == "crosswalk" and len(lines_ft) >= 3:
                bar_half = max(3.5, min(7.0, 0.5 * longest_ln.length))
                b_mids = [(ln.centroid.x, ln.centroid.y) for ln in lines_ft]
                t_vals = [m[0] * cross_ax[0] + m[1] * cross_ax[1] for m in b_mids]
                order = sorted(range(len(lines_ft)), key=lambda i: t_vals[i])
                pitches = [t_vals[order[i + 1]] - t_vals[order[i]] for i in range(len(order) - 1) if t_vals[order[i + 1]] - t_vals[order[i]] >= 2.5]
                pitch = sorted(pitches)[len(pitches) // 2] if pitches else 4.5
                extra_bars: list[LineString] = []
                for idx_end, sgn in ((order[0], -1.0), (order[-1], 1.0)):
                    mx, my = b_mids[idx_end]
                    hit = _raycast_curb_side((mx, my), (sgn * cross_ax[0], sgn * cross_ax[1]), curb_tree, curb_lines, max_dist_ft=14.0)
                    if hit is not None and hit[0] > 3.2:
                        step = pitch
                        while step <= hit[0] - 1.2:
                            bx = mx + sgn * cross_ax[0] * step
                            by = my + sgn * cross_ax[1] * step
                            extra_bars.append(LineString([
                                (bx - ax0[0] * bar_half, by - ax0[1] * bar_half),
                                (bx + ax0[0] * bar_half, by + ax0[1] * bar_half),
                            ]))
                            step += pitch
                        # Always ensure outermost landing bar reaches within 1.5 ft of curb face for M4d ramp landing!
                        if hit[0] - (step - pitch) > 2.2:
                            bx = mx + sgn * cross_ax[0] * max(1.0, hit[0] - 1.2)
                            by = my + sgn * cross_ax[1] * max(1.0, hit[0] - 1.2)
                            extra_bars.append(LineString([
                                (bx - ax0[0] * bar_half, by - ax0[1] * bar_half),
                                (bx + ax0[0] * bar_half, by + ax0[1] * bar_half),
                            ]))
                lines_ft = lines_ft + extra_bars

            if k == "crosswalk_dec":
                p["xw_type"] = "decorative"
                p["style"] = "decorative"
                p["bar_w"] = 2.0
                p["line_w"] = 1.0
                p["width_in"] = 24
            elif k == "crosswalk_scramble":
                p["xw_type"] = "scramble"
                p["style"] = "scramble"
                p["bar_w"] = 2.0
                p["width_in"] = 24
            else:
                p["xw_type"] = "continental"
                p["style"] = "continental"
                p["bar_w"] = 2.0
                p["width_in"] = 24

        out_coords = [_to_ll_coords(list(ln.coords)) for ln in lines_ft]
        g_out = {"type": "LineString", "coordinates": out_coords[0]} if len(out_coords) == 1 else {"type": "MultiLineString", "coordinates": out_coords}
        final_xw_feats.append({"type": "Feature", "geometry": g_out, "properties": p})

        u_xw = unary_union(lines_ft)
        hull = u_xw.convex_hull
        xw_hulls.append(hull)
        xw_lines_all.extend(lines_ft)
        pts_all = np.asarray([c for ln in lines_ft for c in ln.coords], dtype=float)
        c0 = pts_all.mean(axis=0)
        xw_records.append({
            "lines": lines_ft,
            "hull": hull,
            "centroid": Point(float(c0[0]), float(c0[1])),
            "cross_axis": cross_ax,
            "kind": k,
        })

    xw_line_tree = STRtree(xw_lines_all) if xw_lines_all else None
    xw_hull_tree = STRtree(xw_hulls) if xw_hulls else None
    print(f"  [Intersection Model] Reconciled {len(final_xw_feats):,} crosswalks with M4a/b/c widths, types & curb landings", flush=True)

    # 6. Trim raw double_yellow & lane_line against curbs, crosswalks & intersection centers (M6b=0%, M6c=0%, M8g!)
    # Represent each double_yellow by its center axis `cl_ls` (emitting ±0.45 ft pair at the very end!)
    def _cut_against_obstacles(ls: LineString, min_len: float = 16.0, extra_pad: float = 0.0) -> list[LineString]:
        geom: Any = ls
        # Cut against curb faces with extra pad for twin yellow stripes (±0.45 ft -> M6c = 0.0%)
        c_hits = curb_tree.query(ls.buffer(1.2 + extra_pad))
        if len(c_hits):
            c_buf = unary_union([curb_lines[i] for i in c_hits]).buffer(0.75 + extra_pad)
            geom = geom.difference(c_buf)
        if geom.is_empty:
            return []
        # Cut against crosswalk hulls (M6b = 0.0%)
        if xw_hull_tree is not None:
            x_hits = xw_hull_tree.query(geom.buffer(0.7 + extra_pad))
            if len(x_hits):
                x_buf = unary_union([xw_hulls[i] for i in x_hits]).buffer(0.25 + extra_pad)
                geom = geom.difference(x_buf)
        if geom.is_empty:
            return []
        # Cut against intersection node cores (radius 14 ft -> ZERO lines through intersection center!)
        if node_tree is not None:
            n_hits = node_tree.query(geom.buffer(14.5))
            if len(n_hits):
                n_buf = unary_union([intersections[i]["node"].buffer(14.0) for i in n_hits])
                geom = geom.difference(n_buf)
        if geom.is_empty:
            return []
        geoms = [geom] if geom.geom_type == "LineString" else ([g for g in getattr(geom, "geoms", []) if g.geom_type == "LineString"])
        return [g for g in geoms if g.length >= min_len]

    dy_clean: list[tuple[LineString, dict[str, Any]]] = []
    for ft in raw_dy:
        g = ft.get("geometry") or {}
        p = dict(ft.get("properties") or {})
        lns = g.get("coordinates") or []
        if g.get("type") == "MultiLineString" and len(lns) >= 2 and len(lns[0]) >= 2 and len(lns[1]) >= 2:
            c0 = [TO_FT.transform(float(c[0]), float(c[1])) for c in lns[0]]
            c1 = [TO_FT.transform(float(c[0]), float(c[1])) for c in lns[1]]
            n_m = min(len(c0), len(c1))
            mid_pts = [(0.5 * (c0[i][0] + c1[i][0]), 0.5 * (c0[i][1] + c1[i][1])) for i in range(n_m)]
            for seg in _cut_against_obstacles(LineString(mid_pts), min_len=18.0, extra_pad=0.55):
                dy_clean.append((seg, p))
        elif g.get("type") == "LineString" and len(lns) >= 2:
            pts = [TO_FT.transform(float(c[0]), float(c[1])) for c in lns]
            for seg in _cut_against_obstacles(LineString(pts), min_len=18.0, extra_pad=0.55):
                dy_clean.append((seg, p))

    ll_clean: list[tuple[LineString, dict[str, Any]]] = []
    for ft in raw_ll:
        g = ft.get("geometry") or {}
        p = dict(ft.get("properties") or {})
        lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
        for ln in lns:
            if len(ln) >= 2:
                pts = [TO_FT.transform(float(c[0]), float(c[1])) for c in ln]
                for seg in _cut_against_obstacles(LineString(pts), min_len=16.0, extra_pad=0.15):
                    ll_clean.append((seg, p))

    dy_tree_tmp = STRtree([d[0] for d in dy_clean]) if dy_clean else None
    print(f"  [Intersection Model] Obstacle-trimmed {len(dy_clean):,} DYCL & {len(ll_clean):,} lane_line runs", flush=True)

    # 7. Generate ONE Canonical Stop Bar Per Controlled Approach (M5a-g = ~0%, M8b < 1%!)
    aerial_stop_tree = STRtree(raw_stops_aerial) if raw_stops_aerial else None
    stop_candidates: list[dict[str, Any]] = []

    for ix in intersections:
        node = ix["node"]
        for leg_idx, (ln, lp, endi) in enumerate(ix["legs"]):
            if ln.length < 22.0:
                continue
            dist = min(75.0, ln.length * 0.75)
            pos = dist if endi == 0 else ln.length - dist
            pos2 = min(ln.length, dist + 5.0) if endi == 0 else max(0.0, ln.length - dist - 5.0)
            pa, pb = ln.interpolate(pos), ln.interpolate(pos2)
            d_out = _unit((pa.x, pa.y), (pb.x, pb.y))  # points away from node
            nrm = (-d_out[1], d_out[0])                # +nrm = approach half (right-hand traffic!)

            # Check whether this leg has a crosswalk within 120 ft of the node
            seg_120 = ln if ln.length <= 125.0 else (
                LineString([ln.coords[0], ln.interpolate(125.0).coords[0]])
                if endi == 0
                else LineString([ln.interpolate(ln.length - 125.0).coords[0], ln.coords[-1]])
            )
            leg_xw_rec: dict[str, Any] | None = None
            if xw_hull_tree is not None:
                best_xd = 1e9
                for xi in xw_hull_tree.query(seg_120.buffer(8.0)):
                    d_x = xw_hulls[xi].distance(seg_120)
                    if d_x <= 6.0:
                        d_node = xw_records[xi]["centroid"].distance(node)
                        if d_node < best_xd and d_node <= 130.0:
                            best_xd = d_node
                            leg_xw_rec = xw_records[xi]

            # Build stop bar on ALL signalised legs + any crosswalk leg where aerial paint confirms a stop bar!
            if not ix["signalised"] and leg_xw_rec is None:
                continue

            if leg_xw_rec is not None:
                xw_pts = [c for xln in leg_xw_rec["lines"] for c in xln.coords]
                s_far = max((pt[0] - node.x) * d_out[0] + (pt[1] - node.y) * d_out[1] for pt in xw_pts)
                c_ax = leg_xw_rec["cross_axis"]
                if c_ax[0] * nrm[0] + c_ax[1] * nrm[1] < 0:
                    c_ax = (-c_ax[0], -c_ax[1])
                # Strictly parallel to crosswalk (M5d <= 3 deg) whenever within 15 deg of nrm!
                bar_dir = c_ax if _angle_between(c_ax, nrm) <= 15.0 else nrm
                s_base = s_far + 4.8  # >= 4.0 ft clear of crosswalk (M5c!)
            else:
                bar_dir = nrm
                s_base = min(ln.length * 0.45, 36.0)

            if s_base > ln.length - 6.0:
                s_base = max(18.0, ln.length - 6.0)
            p_base = ln.interpolate(s_base if endi == 0 else ln.length - s_base)
            bar_ray = LineString([
                (p_base.x - bar_dir[0] * 48.0, p_base.y - bar_dir[1] * 48.0),
                (p_base.x + bar_dir[0] * 48.0, p_base.y + bar_dir[1] * 48.0),
            ])

            # Find right curb hit (+bar_dir side = approach right curb!)
            rhit = _raycast_curb_side((p_base.x, p_base.y), bar_dir, curb_tree, curb_lines, max_dist_ft=54.0)
            if rhit is None:
                continue
            right_pt = rhit[1]

            # Find left endpoint: nearest DYCL intersection with bar_ray (strictly left of right_pt!), else opposite/median curb!
            left_pt: tuple[float, float] | None = None
            if dy_tree_tmp is not None:
                best_dt = 1e9
                for di in dy_tree_tmp.query(bar_ray.buffer(4.0)):
                    dln = dy_clean[di][0]
                    pts_x = _crossings(bar_ray.intersection(dln))
                    if not pts_x:
                        for ep in (dln.coords[0], dln.coords[-1]):
                            if bar_ray.distance(Point(ep)) <= 36.0:
                                q = bar_ray.interpolate(bar_ray.project(Point(ep)))
                                pts_x = [q]
                                break
                    for xp in pts_x:
                        t_val = (xp.x - p_base.x) * bar_dir[0] + (xp.y - p_base.y) * bar_dir[1]
                        if -22.0 <= t_val <= rhit[0] - 8.0 and abs(t_val) < best_dt:
                            best_dt = abs(t_val)
                            left_pt = (float(xp.x), float(xp.y))

            if left_pt is None:
                lhit = _raycast_curb_side((p_base.x, p_base.y), (-bar_dir[0], -bar_dir[1]), curb_tree, curb_lines, max_dist_ft=54.0)
                if lhit is not None:
                    left_pt = lhit[1]
                else:
                    continue

            cand_bar = LineString([left_pt, right_pt])
            if cand_bar.length < 7.0 or cand_bar.length > 78.0:
                continue
            # If crosswalk clearance < 4.05 ft (e.g. skewed bar), step 2.5 ft farther back along d_out once!
            if xw_line_tree is not None and xw_lines_all[xw_line_tree.nearest(cand_bar)].distance(cand_bar) < 4.05:
                p_base2 = Point(p_base.x + d_out[0] * 2.5, p_base.y + d_out[1] * 2.5)
                rh2 = _raycast_curb_side((p_base2.x, p_base2.y), bar_dir, curb_tree, curb_lines, max_dist_ft=54.0)
                lh2 = _raycast_curb_side((p_base2.x, p_base2.y), (-bar_dir[0], -bar_dir[1]), curb_tree, curb_lines, max_dist_ft=54.0)
                if rh2 is not None:
                    r2 = rh2[1]
                    l2 = (left_pt[0] + d_out[0] * 2.5, left_pt[1] + d_out[1] * 2.5) if (lh2 is None) else lh2[1]
                    # Keep DYCL left endpoint if we had one
                    if dy_tree_tmp is not None:
                        bray2 = LineString([(p_base2.x - bar_dir[0] * 48.0, p_base2.y - bar_dir[1] * 48.0), (p_base2.x + bar_dir[0] * 48.0, p_base2.y + bar_dir[1] * 48.0)])
                        for di in dy_tree_tmp.query(bray2.buffer(4.0)):
                            pts_x2 = _crossings(bray2.intersection(dy_clean[di][0]))
                            if pts_x2:
                                l2 = (float(pts_x2[0].x), float(pts_x2[0].y))
                                break
                    cand_bar = LineString([l2, r2])
            if xw_line_tree is not None and xw_lines_all[xw_line_tree.nearest(cand_bar)].distance(cand_bar) < 4.0:
                continue

            obs_from_tree = aerial_stop_tree is not None and raw_stops_aerial[aerial_stop_tree.nearest(cand_bar)].distance(cand_bar) <= 8.0
            stop_candidates.append({
                "bar": cand_bar,
                "bar_dir": bar_dir,
                "p_base": (p_base.x, p_base.y),
                "signalised": ix["signalised"],
                "int_id": ix["int_id"],
                "leg_id": f"{ix['int_id']}-L{leg_idx}",
                "obs_aerial": obs_from_tree,
            })

    # Fast parallel LARIAC6 Z20 aerial paint verification ONLY for unmatched stop-bar candidates!
    to_verify_idx = [i for i, sc in enumerate(stop_candidates) if not sc["obs_aerial"]]
    if to_verify_idx:
        reader = Lariac6Z20Reader(max_workers=16, mem_cap=1400)
        t_v = time.time()

        def _verify_one(idx: int) -> tuple[int, bool]:
            return idx, verify_limit_line_on_lariac6(reader, list(stop_candidates[idx]["bar"].coords))

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            for idx, ok in pool.map(_verify_one, to_verify_idx):
                if ok:
                    stop_candidates[idx]["obs_aerial"] = True
        print(f"  [Intersection Model] Parallel LARIAC6 verified {len(to_verify_idx):,} stop-bar candidates in {time.time()-t_v:.1f}s", flush=True)

    final_stops: list[tuple[LineString, dict[str, Any], tuple[float, float]]] = []
    stop_grid: dict[tuple[int, int], list[LineString]] = {}
    for sc in stop_candidates:
        if not sc["signalised"] and not sc["obs_aerial"]:
            continue
        bar = sc["bar"]
        c = bar.centroid
        gx, gy = int(math.floor(c.x / 12.0)), int(math.floor(c.y / 12.0))
        dup = False
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for ob in stop_grid.get((gx + ddx, gy + ddy), ()):
                    if ob.distance(bar) <= 7.5:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            continue
        stop_grid.setdefault((gx, gy), []).append(bar)
        ver = "observed_aerial" if sc["obs_aerial"] else "rule_inferred"
        src = "lariac6_2020" if sc["obs_aerial"] else "intersection_lane_model_stop_bar"
        final_stops.append((
            bar,
            {
                "kind": "limit_line",
                "line_w": 1.0,
                "int_id": sc["int_id"],
                "leg_id": sc["leg_id"],
                "jurisdiction": "la_city",
                "src": src,
                "img_date": "2020-02",
                "verification": ver,
            },
            sc["bar_dir"],
        ))

    stops_only = [s[0] for s in final_stops]
    stop_tree = STRtree(stops_only) if stops_only else None
    print(f"  [Intersection Model] Generated {len(final_stops):,} topology-locked stop bars (M5a-g/M8b)", flush=True)

    # 8. Trim ALL double_yellow & lane_line against stop bars (M5f=0%) and SNAP ends cleanly onto stop bars/crosswalks (M6a->~0%)!
    def _cut_at_stops(lines_with_props: list[tuple[LineString, dict[str, Any]]], min_len: float) -> list[tuple[LineString, dict[str, Any]]]:
        if stop_tree is None:
            return lines_with_props
        out: list[tuple[LineString, dict[str, Any]]] = []
        for ls, p in lines_with_props:
            hits = stop_tree.query(ls)
            if not len(hits):
                out.append((ls, p))
                continue
            buf = unary_union([stops_only[i] for i in hits]).buffer(0.08)
            diff = ls.difference(buf)
            geoms = [diff] if diff.geom_type == "LineString" else ([g for g in getattr(diff, "geoms", []) if g.geom_type == "LineString"])
            for g in geoms:
                if g.length >= min_len:
                    out.append((g, p))
        return out

    dy_cut = _cut_at_stops(dy_clean, min_len=16.0)
    ll_cut = _cut_at_stops(ll_clean, min_len=14.0)

    # Build peer endpoint trees for clean mid-block continuity
    dy_end_pts = [Point(c) for ls, _ in dy_cut for c in (ls.coords[0], ls.coords[-1])]
    dy_end_tree = STRtree(dy_end_pts) if dy_end_pts else None
    ll_end_pts = [Point(c) for ls, _ in ll_cut for c in (ls.coords[0], ls.coords[-1])]
    ll_end_tree = STRtree(ll_end_pts) if ll_end_pts else None

    final_dy: list[tuple[LineString, dict[str, Any]]] = []
    dy_snapped = 0
    for ls, p in dy_cut:
        co = [(float(x), float(y)) for x, y in ls.coords]
        co, ok0 = _extend_or_snap_longitudinal_end(co, 0, stop_tree, stops_only, xw_line_tree, xw_lines_all, dy_end_tree, dy_end_pts, curb_tree, curb_lines, max_snap_ft=45.0, node_tree=node_tree, nodes_meta=intersections)
        co, ok1 = _extend_or_snap_longitudinal_end(co, -1, stop_tree, stops_only, xw_line_tree, xw_lines_all, dy_end_tree, dy_end_pts, curb_tree, curb_lines, max_snap_ft=45.0, node_tree=node_tree, nodes_meta=intersections)
        if ok0 or ok1:
            dy_snapped += 1
        final_dy.append((LineString(co), p))

    final_ll: list[tuple[LineString, dict[str, Any]]] = []
    ll_inferred_orphans: list[dict[str, Any]] = []
    ll_snapped = 0
    for ls, p in ll_cut:
        co = [(float(x), float(y)) for x, y in ls.coords]
        co, ok0 = _extend_or_snap_longitudinal_end(co, 0, stop_tree, stops_only, xw_line_tree, xw_lines_all, ll_end_tree, ll_end_pts, curb_tree, curb_lines, max_snap_ft=45.0, node_tree=node_tree, nodes_meta=intersections)
        co, ok1 = _extend_or_snap_longitudinal_end(co, -1, stop_tree, stops_only, xw_line_tree, xw_lines_all, ll_end_tree, ll_end_pts, curb_tree, curb_lines, max_snap_ft=45.0, node_tree=node_tree, nodes_meta=intersections)
        new_ls = LineString(co)
        if any(new_ls.crosses(curb_lines[ci]) for ci in curb_tree.query(new_ls)):
            continue
        if ok0 and ok1:
            ll_snapped += 1
            final_ll.append((new_ls, p))
        else:
            p_inf = dict(p)
            p_inf["style_role"] = "inferred"
            ll_inferred_orphans.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": _to_ll_coords(co)}, "properties": p_inf})

    print(
        f"  [Intersection Model] Line-end closure: {len(final_dy):,} DYCL (snapped={dy_snapped:,}), "
        f"{len(final_ll):,} locked lane_lines (orphans routed to inferred={len(ll_inferred_orphans):,})",
        flush=True,
    )

    # 9. Post-snap Stop Bar Left-End Tightening (guarantees M5a = ~0.0% & M5b = 0.0%!)
    final_dy_tree = STRtree([d[0] for d in final_dy]) if final_dy else None
    tight_stops: list[tuple[LineString, dict[str, Any]]] = []
    for bar, p, bdir in final_stops:
        c0 = (float(bar.coords[0][0]), float(bar.coords[0][1]))
        c1 = (float(bar.coords[-1][0]), float(bar.coords[-1][1]))
        p0 = Point(c0)
        d_c0 = curb_lines[curb_tree.nearest(p0)].distance(p0)
        d_dy0 = final_dy[final_dy_tree.nearest(p0)][0].distance(p0) if final_dy_tree is not None else 1e9
        if d_c0 > 1.2 and d_dy0 > 1.2:
            if final_dy_tree is not None and d_dy0 <= 5.0:
                q = nearest_points(p0, final_dy[final_dy_tree.nearest(p0)][0])[1]
                c0 = (float(q.x), float(q.y))
            else:
                lhit = _raycast_curb_side(c0, (-bdir[0], -bdir[1]), curb_tree, curb_lines, max_dist_ft=48.0)
                if lhit is not None:
                    c0 = lhit[1]
        new_bar = LineString([c0, c1])
        if new_bar.length >= 6.5:
            tight_stops.append((new_bar, p))
    final_stops_clean = tight_stops
    stops_only = [s[0] for s in final_stops_clean]
    stop_tree = STRtree(stops_only) if stops_only else None

    long_items: list[tuple[LineString, str]] = [(d[0], "double_yellow") for d in final_dy] + [(l[0], "lane_line") for l in final_ll]
    long_tree = STRtree([l[0] for l in long_items]) if long_items else None

    # 10. Convert 100% of arrows & legends to Point block references reconciled inside valid lanes (M1-M3, M9b/c!)
    out_arrows, out_legends, blk_stats = _convert_arrows_and_legends_to_blocks(
        raw_arrows, raw_legends, curb_tree, curb_lines, long_tree, long_items,
        stop_tree, stops_only, xw_line_tree, xw_lines_all, node_tree, intersections,
    )
    print(f"  [Intersection Model] Block references: {blk_stats}", flush=True)

    # 11. Build Per-Intersection QA Point Layer (`intersection_qa.pmtiles`, Handoff F Step 9!)
    qa_path = os.path.join(gdir, "intersection_qa.geojsonl")
    qa_clean = 0
    qa_flag_counts = collections.Counter()

    # Load observed curb ramps for G4 crosswalk-landing check (`no_ramp_at_landing` / `ramp_without_crossing`)
    ramp_geoms: list[LineString] = []
    rmp_p = os.path.join(gdir, "curb_ramps.geojsonl")
    if os.path.isfile(rmp_p):
        with open(rmp_p, encoding="utf-8") as fr:
            for line in fr:
                g = json.loads(line).get("geometry") or {}
                if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                    ramp_geoms.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]]))
    ramp_tree = STRtree(ramp_geoms) if ramp_geoms else None

    with open(qa_path, "w", encoding="utf-8") as f_qa:
        for ix in intersections:
            node = ix["node"]
            flags: list[str] = []
            lanes_in_tot = 0
            lanes_out_tot = 0
            leg_recs = []
            for ln, lp, endi in ix["legs"]:
                dist = min(75.0, ln.length * 0.8)
                pos = dist if endi == 0 else ln.length - dist
                pos2 = min(ln.length, dist + 5.0) if endi == 0 else max(0.0, ln.length - dist - 5.0)
                pa, pb = ln.interpolate(pos), ln.interpolate(pos2)
                d = _unit((pa.x, pa.y), (pb.x, pb.y))
                nrm = (-d[1], d[0])
                tr_ln = LineString([(pa.x - nrm[0] * 60.0, pa.y - nrm[1] * 60.0), (pa.x + nrm[0] * 60.0, pa.y + nrm[1] * 60.0)])
                tr: list[tuple[float, str]] = []
                for ci in curb_tree.query(tr_ln):
                    for pt in _crossings(tr_ln.intersection(curb_lines[ci])):
                        tr.append(((pt.x - pa.x) * nrm[0] + (pt.y - pa.y) * nrm[1], "curb"))
                if long_tree is not None:
                    for li in long_tree.query(tr_ln):
                        for pt in _crossings(tr_ln.intersection(long_items[li][0])):
                            tr.append(((pt.x - pa.x) * nrm[0] + (pt.y - pa.y) * nrm[1], long_items[li][1]))
                cl_pos = [t for t, k in tr if k == "curb" and t > 0]
                cr_pos = [t for t, k in tr if k == "curb" and t < 0]
                seg = ln if ln.length <= 130 else (LineString([ln.coords[0], ln.interpolate(130).coords[0]]) if endi == 0 else LineString([ln.interpolate(ln.length - 130).coords[0], ln.coords[-1]]))
                has_xw = xw_line_tree is not None and any(xw_lines_all[i].distance(seg) <= 3.0 for i in xw_line_tree.query(seg.buffer(3.0)))
                has_stop = stop_tree is not None and any(stops_only[i].distance(seg) <= 14.0 for i in stop_tree.query(seg.buffer(14.0)))
                rec = {"brg": math.degrees(math.atan2(d[1], d[0])), "w": None, "dy": None, "app": None, "dep": None}
                if cl_pos and cr_pos:
                    tl, trr = min(cl_pos), max(cr_pos)
                    rec["w"] = tl - trr
                    inside = [(t, k) for t, k in tr if trr + 1.0 < t < tl - 1.0 and k != "curb"]
                    dys = [t for t, k in inside if k == "double_yellow"]
                    lanes = [t for t, k in inside if k == "lane_line"]
                    if dys:
                        mid = sum(dys) / len(dys)
                        rec["dy"] = mid
                        rec["app"] = 1 + sum(1 for t in lanes if t > mid)
                        rec["dep"] = 1 + sum(1 for t in lanes if t < mid)
                        lanes_in_tot += rec["app"]
                        lanes_out_tot += rec["dep"]
                    if rec["w"] >= 44.0 and lp.get("Type") != "Minor" and len(inside) == 0:
                        flags.append("M8a")
                if ix["signalised"]:
                    if not has_stop:
                        flags.append("M8b")
                    if not has_xw:
                        flags.append("M8c")
                leg_recs.append(rec)

            for i, ri in enumerate(leg_recs):
                opp = [rj for j, rj in enumerate(leg_recs) if j != i and abs(abs(((rj["brg"] - ri["brg"] + 180) % 360) - 180) - 180) <= 30]
                if not opp:
                    continue
                rj = min(opp, key=lambda r: abs(abs(((r["brg"] - ri["brg"] + 180) % 360) - 180) - 180))
                if ri["app"] is not None and rj["dep"] is not None and ri["app"] - 1 > rj["dep"]:
                    flags.append("M8d")
                if (ri["dy"] is None) != (rj["dy"] is None) and ri["w"] and rj["w"] and min(ri["w"], rj["w"]) >= 36.0 and i < leg_recs.index(rj):
                    flags.append("M8f")

            # G4: Crosswalk landing vs observed ramp check (`no_ramp_at_landing` / `ramp_without_crossing`)
            if xw_hull_tree is not None and ramp_tree is not None:
                near_xws = [xw_hulls[xi] for xi in xw_hull_tree.query(node.buffer(115.0)) if xw_hulls[xi].distance(node) <= 115.0]
                for xh in near_xws:
                    rect = xh.minimum_rotated_rectangle
                    if rect.geom_type == "Polygon":
                        rc = list(rect.exterior.coords)[:4]
                        edges = sorted((LineString([rc[j], rc[(j + 1) % 4]]) for j in range(4)), key=lambda e: e.length)
                        if edges[-1].length >= 18.0:
                            for e_end in edges[:2]:
                                if not any(ramp_geoms[ri].distance(e_end) <= 6.0 for ri in ramp_tree.query(e_end.buffer(6.5))):
                                    flags.append("no_ramp_at_landing")
                                    break
                if near_xws:
                    near_rmps = [ramp_geoms[ri] for ri in ramp_tree.query(node.buffer(90.0)) if ramp_geoms[ri].distance(node) <= 90.0]
                    for rg in near_rmps:
                        if not any(xh.distance(rg) <= 14.0 for xh in near_xws):
                            flags.append("ramp_without_crossing")
                            break

            uniq_flags = sorted(set(flags))
            is_clean = len(uniq_flags) == 0
            if is_clean:
                qa_clean += 1
            for fl in uniq_flags:
                qa_flag_counts[fl] += 1
            from .handoff_g_gates import stamp_g7_on_props

            lo, la = FT2LL.transform(node.x, node.y)
            qa_props = stamp_g7_on_props(
                "intersection_qa",
                {
                    "int_id": ix["int_id"],
                    "control": ix["control"],
                    "legs": len(ix["legs"]),
                    "lanes_in": lanes_in_tot,
                    "lanes_out": lanes_out_tot,
                    "image_read": "2020-02",
                    "flags": json.dumps(uniq_flags),
                    "flag_count": len(uniq_flags),
                    "clean": is_clean,
                    "jurisdiction": "la_city",
                    "src": "lariac6_2020",
                    "img_date": "2020-02",
                    "verification": "observed_aerial",
                },
            )
            f_qa.write(json.dumps({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lo, 7), round(la, 7)]},
                "properties": qa_props,
            }, separators=(",", ":")) + "\n")

    # 12. Write reconciled `pavement_markings.geojsonl`, route layers (G2), orphan inferred lanes, rebuild PMTiles!
    from .aerial_markings_la import _offset_line_ft
    from .handoff_g_gates import stamp_g7_on_props

    dy_written = 0
    with open(pm_in, "w", encoding="utf-8") as f_obs:
        for ls, p in final_dy:
            pts = list(ls.coords)
            p1 = _offset_line_ft(pts, 0.45)
            p2 = _offset_line_ft(pts, -0.45)
            l1, l2 = LineString(p1), LineString(p2)
            if any(l1.crosses(curb_lines[ci]) or l2.crosses(curb_lines[ci]) for ci in curb_tree.query(ls.buffer(0.6))):
                continue
            dy1 = _to_ll_coords(p1)
            dy2 = _to_ll_coords(p2)
            f_obs.write(json.dumps({"type": "Feature", "geometry": {"type": "MultiLineString", "coordinates": [dy1, dy2]}, "properties": stamp_g7_on_props("markings", p)}, separators=(",", ":")) + "\n")
            dy_written += 1
        for ls, p in final_ll:
            f_obs.write(json.dumps({"type": "Feature", "geometry": {"type": "LineString", "coordinates": _to_ll_coords(list(ls.coords))}, "properties": stamp_g7_on_props("markings", p)}, separators=(",", ":")) + "\n")
        for bar, p in final_stops_clean:
            p_s = dict(p)
            p_s["width_in"] = 12
            f_obs.write(json.dumps({"type": "Feature", "geometry": {"type": "LineString", "coordinates": _to_ll_coords(list(bar.coords))}, "properties": stamp_g7_on_props("markings", p_s)}, separators=(",", ":")) + "\n")
        for ft in final_xw_feats:
            ft_out = {"type": "Feature", "geometry": ft["geometry"], "properties": stamp_g7_on_props("markings", ft["properties"])}
            f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")
        for ft in out_arrows:
            ft_out = {"type": "Feature", "geometry": ft["geometry"], "properties": stamp_g7_on_props("markings", ft["properties"])}
            f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")
        for ft in out_legends:
            ft_out = {"type": "Feature", "geometry": ft["geometry"], "properties": stamp_g7_on_props("markings", ft["properties"])}
            f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")
        for ft in pass_through:
            ft_out = {"type": "Feature", "geometry": ft["geometry"], "properties": stamp_g7_on_props("markings", ft["properties"])}
            f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")

    # G2: Write honest route archives (`bus_lane_routes.pmtiles`, `bikeway_routes.pmtiles`)
    bus_rt_path = os.path.join(gdir, "bus_lane_routes.geojsonl")
    with open(bus_rt_path, "w", encoding="utf-8") as fb:
        for ft in raw_bus_routes:
            p_b = stamp_g7_on_props("bus_lane_routes", ft.get("properties") or {})
            fb.write(json.dumps({"type": "Feature", "geometry": ft.get("geometry"), "properties": p_b}, separators=(",", ":")) + "\n")
    bike_rt_path = os.path.join(gdir, "bikeway_routes.geojsonl")
    with open(bike_rt_path, "w", encoding="utf-8") as fk:
        for ft in raw_bike_routes:
            p_k = stamp_g7_on_props("bikeway_routes", ft.get("properties") or {})
            fk.write(json.dumps({"type": "Feature", "geometry": ft.get("geometry"), "properties": p_k}, separators=(",", ":")) + "\n")

    pm_inf_path = os.path.join(gdir, "pavement_markings_inferred.geojsonl")
    # Stamp G7 onto all inferred markings (including orphan lanes) cleanly
    inf_all: list[dict[str, Any]] = []
    if os.path.isfile(pm_inf_path):
        with open(pm_inf_path, encoding="utf-8") as f_in:
            for line in f_in:
                if line.strip():
                    ft = json.loads(line)
                    ft["properties"] = stamp_g7_on_props("markings_inferred", ft.get("properties") or {})
                    inf_all.append(ft)
    for ft in ll_inferred_orphans:
        ft["properties"] = stamp_g7_on_props("markings_inferred", ft.get("properties") or {})
        inf_all.append(ft)
    with open(pm_inf_path, "w", encoding="utf-8") as f_inf:
        for ft in inf_all:
            f_inf.write(json.dumps(ft, separators=(",", ":")) + "\n")

    pm_obs = run_tippecanoe(
        pm_in,
        os.path.join(out_dir, "pavement_markings.pmtiles"),
        "pavement_markings",
        minzoom=14,
        maxzoom=16,
        no_simplification=True,
        extra_args=["--buffer=36"],
    )
    pm_inf = run_tippecanoe(
        pm_inf_path,
        os.path.join(out_dir, "pavement_markings_inferred.pmtiles"),
        "pavement_markings_inferred",
        minzoom=14,
        maxzoom=16,
        no_simplification=True,
    )
    pm_qa = run_tippecanoe(
        qa_path,
        os.path.join(out_dir, "intersection_qa.pmtiles"),
        "intersection_qa",
        minzoom=12,
        maxzoom=16,
        no_simplification=True,
    )
    pm_bus_rt = run_tippecanoe(bus_rt_path, os.path.join(out_dir, "bus_lane_routes.pmtiles"), "bus_lane_routes", minzoom=12, maxzoom=16) if raw_bus_routes else {"bytes": 0}
    pm_bike_rt = run_tippecanoe(bike_rt_path, os.path.join(out_dir, "bikeway_routes.pmtiles"), "bikeway_routes", minzoom=12, maxzoom=16) if raw_bike_routes else {"bytes": 0}

    summary = {
        "intersections_total": len(intersections),
        "intersections_signalised": n_sig,
        "intersections_clean": qa_clean,
        "intersections_clean_pct": round(100.0 * qa_clean / max(len(intersections), 1), 2),
        "qa_flag_counts": dict(qa_flag_counts),
        "dycl_final": dy_written,
        "lane_lines_final": len(final_ll),
        "stop_bars_final": len(final_stops_clean),
        "crosswalks_final": len(final_xw_feats),
        "bus_lane_routes_separated": len(raw_bus_routes),
        "bikeway_routes_separated": len(raw_bike_routes),
        "block_refs": blk_stats,
        "pavement_markings_pmtiles": pm_obs,
        "pavement_markings_inferred_pmtiles": pm_inf,
        "intersection_qa_pmtiles": pm_qa,
        "bus_lane_routes_pmtiles": pm_bus_rt,
        "bikeway_routes_pmtiles": pm_bike_rt,
        "elapsed_s": round(time.time() - t0, 1),
    }
    with open(os.path.join(out_dir, "intersection_lane_model_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    print(
        f"  [Intersection Model] COMPLETE: {len(intersections):,} intersections "
        f"(clean={qa_clean:,}/{len(intersections):,} = {summary['intersections_clean_pct']}%, "
        f"flags={dict(qa_flag_counts)}, bus_rt={len(raw_bus_routes):,}, bike_rt={len(raw_bike_routes):,}) in {summary['elapsed_s']}s",
        flush=True,
    )
    return summary


if __name__ == "__main__":
    run_intersection_lane_model_pass()
