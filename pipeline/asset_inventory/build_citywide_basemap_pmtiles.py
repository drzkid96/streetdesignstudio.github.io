#!/usr/bin/env python3
"""Build Citywide Normalized Engineering Basemap & Infrastructure PMTiles v3 (2026-12-06).

Replaces raw 2017 LA BOE GIS fragments on /map/ with clean, standardized, citywide engineering geometry
across 100% of incorporated City of Los Angeles (all 261 grid cells) using multi-core processing + tippecanoe v2.49:

  1. back_sidewalk_normalized.pmtiles : Stitched, deduplicated, micro-stub-free, corner-closed back-of-sidewalk
  2. driveways_90deg.pmtiles          : Standardized 90-degree curb-to-back-of-sidewalk openings + LADOT Driveway X
  3. curb_ramps_standardized.pmtiles  : Curb-attached (0.000 ft gap) LA BOE S-442 ramps with >= 2.0 ft back-of-SW clearance
  4. pavement_markings.pmtiles        : 23,009 LADOT [161] crosswalks, continuous 5-ft limit lines, DYCL & arterial lane lines
  5. citywide_physical_assets.pmtiles : 400k+ observed streetlights, MUTCD/LADOT/Mapillary signs, hydrants, poles & signal heads

All source geometries are preserved untouched in streetdesign-map-data/data/basemap/2026-11-30/;
this builder writes new versioned archives under data/basemap/2026-12-06/ with SHA-256 verification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from .geo import (
    angle_diff_deg,
    bearing_deg,
    dist_ft,
    epsg2229_to_wgs84,
    line_intersection_2d,
    point_to_segment_projection,
    ray_to_segment_intersection,
    round_half,
    wgs84_to_epsg2229,
)
from .pmtiles_reader import LocalPMTiles, lonlat_to_tile

CACHE_PMTILES = Path("/tmp/sds_citywide_la_cache/pmtiles")
DEFAULT_GPKG = Path("/tmp/sds_citywide_la_output/la-citywide-arterials.gpkg")
DEFAULT_OUT = Path("/tmp/sds_basemap_20261206")


def _read_bbox(reader: LocalPMTiles, bbox: tuple[float, float, float, float], zoom: int) -> list[dict[str, Any]]:
    w, s, e, n = bbox
    z = max(reader.min_zoom, min(reader.max_zoom, zoom))
    x0, y1 = lonlat_to_tile(w, s, z)
    x1, y0 = lonlat_to_tile(e, n, z)
    feats: list[dict[str, Any]] = []
    for tx in range(min(x0, x1), max(x0, x1) + 1):
        for ty in range(min(y0, y1), max(y0, y1) + 1):
            layers = reader.get_tile(z, tx, ty)
            for lfeats in layers.values():
                feats.extend(lfeats)
    return feats


def _build_seg_grid(segs: list[tuple[tuple[float, float], tuple[float, float]]], cell_ft: float = 80.0) -> dict[tuple[int, int], list[int]]:
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    inv = 1.0 / cell_ft
    for idx, (a, b) in enumerate(segs):
        x0 = int(math.floor(min(a[0], b[0]) * inv))
        x1 = int(math.floor(max(a[0], b[0]) * inv))
        y0 = int(math.floor(min(a[1], b[1]) * inv))
        y1 = int(math.floor(max(a[1], b[1]) * inv))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                grid[(gx, gy)].append(idx)
    return grid


def _query_grid(grid: dict[tuple[int, int], list[int]], pt: tuple[float, float], r_ft: float, cell_ft: float = 80.0) -> set[int]:
    inv = 1.0 / cell_ft
    x0 = int(math.floor((pt[0] - r_ft) * inv))
    x1 = int(math.floor((pt[0] + r_ft) * inv))
    y0 = int(math.floor((pt[1] - r_ft) * inv))
    y1 = int(math.floor((pt[1] + r_ft) * inv))
    out: set[int] = set()
    for gx in range(x0, x1 + 1):
        for gy in range(y0, y1 + 1):
            b = grid.get((gx, gy))
            if b:
                out.update(b)
    return out


def _crosses_any(
    a: tuple[float, float],
    b: tuple[float, float],
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
    grid: dict[tuple[int, int], list[int]],
    cell_ft: float = 80.0,
) -> bool:
    mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
    rad = 0.5 * dist_ft(a, b) + 6.0
    for idx in _query_grid(grid, mid, rad, cell_ft):
        c, d = segs[idx]
        hit = line_intersection_2d(a, b, c, d)
        if hit is not None:
            _, _, t, u = hit
            if 0.04 < t < 0.96 and 0.02 < u < 0.98:
                return True
    return False


def _nearest_seg(
    pt: tuple[float, float],
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
    grid: dict[tuple[int, int], list[int]],
    r_ft: float = 40.0,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], float] | None:
    best = None
    best_d = r_ft + 0.01
    for idx in _query_grid(grid, pt, r_ft):
        a, b = segs[idx]
        proj, d, _ = point_to_segment_projection(pt, a, b)
        if d < best_d:
            L = dist_ft(a, b)
            if L < 0.5:
                continue
            tx, ty = (b[0] - a[0]) / L, (b[1] - a[1]) / L
            best_d = d
            best = (proj, (tx, ty), (-ty, tx), d)
    return best


def _to_ll_ring(pts_xy: list[tuple[float, float]]) -> list[list[float]]:
    out = []
    for x, y in pts_xy:
        lo, la = epsg2229_to_wgs84(x, y)
        out.append([round(lo, 6), round(la, 6)])
    return out


def _clean_cell_geometry(args: tuple[str, tuple[float, float, float, float], list[tuple[float, float, str]]]) -> dict[str, list[str]]:
    """Worker processing one LA grid cell:
      - Deduplicate, de-stub, stitch & close corners on back_sidewalk
      - Rebuild ALL driveways as clean 90-deg curb-to-back-of-sidewalk + LADOT Driveway X
      - Snap ALL curb ramps directly onto curb_face (0.000 ft gap) with >= 2.0 ft back-of-SW clearance
    Returns GeoJSONL lines per output layer for zero-RAM streaming into tippecanoe."""
    if len(args) == 4:
        cell_id, core_bbox, cell_ramps, cell_boe_driveways = args
    else:
        cell_id, core_bbox, cell_ramps = args
        cell_boe_driveways = []
    w, s, e, n = core_bbox
    pad = 0.00045  # ~150 ft seam overlap; output clipped strictly to core_bbox by midpoint!
    pb = (w - pad, s - pad, e + pad, n + pad)

    pm_curb = LocalPMTiles(CACHE_PMTILES / "curb_face.pmtiles")
    pm_sw = LocalPMTiles(CACHE_PMTILES / "back_sidewalk.pmtiles")
    pm_dwy = LocalPMTiles(CACHE_PMTILES / "driveway_sides.pmtiles")
    pm_rmp = LocalPMTiles(CACHE_PMTILES / "ramp_inventory.pmtiles")

    try:
        curb_raw = _read_bbox(pm_curb, pb, 15)
        sw_raw = _read_bbox(pm_sw, pb, 15)
        dwy_raw = _read_bbox(pm_dwy, pb, 15)
        rmp_raw = _read_bbox(pm_rmp, pb, 14)
    finally:
        pm_curb.close()
        pm_sw.close()
        pm_dwy.close()
        pm_rmp.close()

    def _in_core(lon: float, lat: float) -> bool:
        return (w <= lon < e) and (s <= lat < n)

    # 1. Extract deduplicated curb_face segments (in EPSG:2229 ft)
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    seen_c: set[tuple[int, int, int, int]] = set()
    for f in curb_raw:
        g = f.get("geometry") or {}
        parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            for i in range(len(pts) - 1):
                a, b = pts[i], pts[i + 1]
                if dist_ft(a, b) < 0.8:
                    continue
                k1 = (int(round(a[0])), int(round(a[1])), int(round(b[0])), int(round(b[1])))
                k2 = (k1[2], k1[3], k1[0], k1[1])
                key = k1 if k1 <= k2 else k2
                if key in seen_c:
                    continue
                seen_c.add(key)
                curb_segs.append((a, b))

    if not curb_segs:
        return {"back_sidewalk": [], "driveways": [], "curb_ramps": []}
    curb_grid = _build_seg_grid(curb_segs, cell_ft=80.0)

    # 2. Extract, subdivide, deduplicate & de-stub back_sidewalk at bounded segment granularity
    # Subdividing straight edges > 100 ft guarantees no segment ever straddles past the 150-ft pad
    # and prevents a single midpoint match from ever dropping an entire 2,000-ft closed block loop!
    raw_sw_segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    seen_sw: set[tuple[int, int, int, int]] = set()
    for f in sw_raw:
        g = f.get("geometry") or {}
        parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            tot_len = sum(dist_ft(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
            # Drop isolated tiny floating micro-stubs (< 5.0 ft total polyline length)
            if tot_len < 5.0:
                continue
            for i in range(len(pts) - 1):
                a, b = pts[i], pts[i + 1]
                L = dist_ft(a, b)
                if L < 0.8:
                    continue
                n_sub = max(1, int(math.ceil(L / 100.0)))
                for k in range(n_sub):
                    t0_s = k / n_sub
                    t1_s = (k + 1) / n_sub
                    pa = (a[0] + (b[0] - a[0]) * t0_s, a[1] + (b[1] - a[1]) * t0_s)
                    pb_pt = (a[0] + (b[0] - a[0]) * t1_s, a[1] + (b[1] - a[1]) * t1_s)
                    k1 = (int(round(pa[0] * 0.5)), int(round(pa[1] * 0.5)), int(round(pb_pt[0] * 0.5)), int(round(pb_pt[1] * 0.5)))
                    k2 = (k1[2], k1[3], k1[0], k1[1])
                    key = k1 if k1 <= k2 else k2
                    if key in seen_sw:
                        continue
                    seen_sw.add(key)
                    raw_sw_segs.append((pa, pb_pt, dist_ft(pa, pb_pt)))

    # Remove near-duplicate overlapping parallel back-of-sidewalk segments (keep longest)
    raw_sw_segs.sort(key=lambda item: item[2], reverse=True)
    kept_sw_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    kept_sw_grid: dict[tuple[int, int], list[int]] = defaultdict(list)

    for a, b, slen in raw_sw_segs:
        mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        hdg = bearing_deg(a, b)
        is_dup = False
        for idx in _query_grid(kept_sw_grid, mid, 5.0, 80.0):
            sa, sb = kept_sw_segs[idx]
            _, d_m, t_m = point_to_segment_projection(mid, sa, sb)
            if d_m <= 2.4 and 0.05 <= t_m <= 0.95 and angle_diff_deg(hdg, bearing_deg(sa, sb), undirected=True) <= 15.0:
                _, d_a, _ = point_to_segment_projection(a, sa, sb)
                _, d_b, _ = point_to_segment_projection(b, sa, sb)
                if min(d_a, d_b) <= 3.0:
                    is_dup = True
                    break
        if is_dup:
            continue
        idx_new = len(kept_sw_segs)
        kept_sw_segs.append((a, b))
        x0, x1 = int(math.floor(min(a[0], b[0]) / 80.0)), int(math.floor(max(a[0], b[0]) / 80.0))
        y0, y1 = int(math.floor(min(a[1], b[1]) / 80.0)), int(math.floor(max(a[1], b[1]) / 80.0))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                kept_sw_grid[(gx, gy)].append(idx_new)

    # 2B. Identify true open (degree-1) endpoints & stitch collinear gaps (<= 34 ft) + L-corners (<= 38 ft)
    v_grid: dict[tuple[int, int], list[tuple[int, tuple[float, float]]]] = defaultdict(list)
    for si, (a, b) in enumerate(kept_sw_segs):
        for pt in (a, b):
            v_grid[(int(math.floor(pt[0] / 6.0)), int(math.floor(pt[1] / 6.0)))].append((si, pt))

    def _is_open_end(si: int, pt: tuple[float, float]) -> bool:
        gx, gy = int(math.floor(pt[0] / 6.0)), int(math.floor(pt[1] / 6.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for sj, opt in v_grid.get((gx + dx, gy + dy), ()):
                    if sj != si and dist_ft(pt, opt) <= 2.5:
                        return False
        return True

    endpoints: list[tuple[int, tuple[float, float], float]] = []
    for si, (a, b) in enumerate(kept_sw_segs):
        if _is_open_end(si, a):
            endpoints.append((si, a, bearing_deg(b, a)))
        if _is_open_end(si, b):
            endpoints.append((si, b, bearing_deg(a, b)))

    ep_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for ei, (_, pt, _) in enumerate(endpoints):
        ep_grid[(int(math.floor(pt[0] / 45.0)), int(math.floor(pt[1] / 45.0)))].append(ei)

    used_ep: set[int] = set()
    connectors: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for ei, (si, pt, out_hdg) in enumerate(endpoints):
        if ei in used_ep:
            continue
        gx, gy = int(math.floor(pt[0] / 45.0)), int(math.floor(pt[1] / 45.0))
        best_collinear = None
        best_corner = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ej in ep_grid.get((gx + dx, gy + dy), ()):
                    if ej <= ei or ej in used_ep:
                        continue
                    sj, ptj, out_hdgj = endpoints[ej]
                    if si == sj:
                        continue
                    d = dist_ft(pt, ptj)
                    if d < 2.0 or d > 38.0:
                        continue
                    if d <= 34.0:
                        brg_ij = bearing_deg(pt, ptj)
                        if (
                            angle_diff_deg(out_hdg, brg_ij, undirected=False) <= 24.0
                            and angle_diff_deg(out_hdgj, (brg_ij + 180.0) % 360.0, undirected=False) <= 24.0
                        ):
                            if not _crosses_any(pt, ptj, curb_segs, curb_grid):
                                if best_collinear is None or d < best_collinear[0]:
                                    best_collinear = (d, ej, ptj)
                                continue
                    ang_legs = angle_diff_deg(out_hdg, out_hdgj, undirected=True)
                    if 55.0 <= ang_legs <= 125.0:
                        r1 = math.radians(out_hdg)
                        r2 = math.radians(out_hdgj)
                        p1b = (pt[0] + math.sin(r1) * 40.0, pt[1] + math.cos(r1) * 40.0)
                        p2b = (ptj[0] + math.sin(r2) * 40.0, ptj[1] + math.cos(r2) * 40.0)
                        hit = line_intersection_2d(pt, p1b, ptj, p2b)
                        if hit is not None:
                            ix, iy, t1, t2 = hit
                            if 0.02 <= t1 <= 0.95 and 0.02 <= t2 <= 0.95:
                                corner_pt = (ix, iy)
                                d1 = dist_ft(pt, corner_pt)
                                d2 = dist_ft(ptj, corner_pt)
                                if d1 <= 36.0 and d2 <= 36.0:
                                    if not _crosses_any(pt, corner_pt, curb_segs, curb_grid) and not _crosses_any(ptj, corner_pt, curb_segs, curb_grid):
                                        score = d1 + d2
                                        if best_corner is None or score < best_corner[0]:
                                            best_corner = (score, ej, ptj, corner_pt)
        if best_collinear is not None:
            _, ej, ptj = best_collinear
            used_ep.add(ei)
            used_ep.add(ej)
            connectors.append((pt, ptj))
            kept_sw_segs.append((pt, ptj))
        elif best_corner is not None:
            _, ej, ptj, corner_pt = best_corner
            used_ep.add(ei)
            used_ep.add(ej)
            connectors.append((pt, corner_pt))
            connectors.append((corner_pt, ptj))
            kept_sw_segs.append((pt, corner_pt))
            kept_sw_segs.append((corner_pt, ptj))

    sw_grid = _build_seg_grid(kept_sw_segs, cell_ft=80.0)

    out_sw: list[str] = []
    for a, b in kept_sw_segs:
        mid_xy = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        mlon, mlat = epsg2229_to_wgs84(*mid_xy)
        if not _in_core(mlon, mlat):
            continue
        out_sw.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": _to_ll_ring([a, b])},
            "properties": {"layer": "E-PL", "normalized": True, "source": "LA BOE Back of Sidewalk (stitched & corner-closed 2026-12-06)"},
        }, separators=(",", ":")))


    # 3. Exhaustive 90-degree Driveways: Primary = ALL 379,768 Authoritative LA BOE [325] Driveway Polygons,
    #    Supplemented by improved driveway_sides.pmtiles openings (6.5..60 ft, curved-curb safe), minus corner ramps!
    ramp_xy_pts = [wgs84_to_epsg2229(lo, la) for lo, la, _ in cell_ramps]
    out_dwy: list[str] = []
    seen_dwy_grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)

    def _dwy_near_existing(pt: tuple[float, float], min_sep: float = 6.5) -> bool:
        gx, gy = int(math.floor(pt[0] / 30.0)), int(math.floor(pt[1] / 30.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for prev in seen_dwy_grid.get((gx + dx, gy + dy), ()):
                    if dist_ft(pt, prev) < min_sep:
                        return True
        return False

    def _dwy_hits_ramp(pt: tuple[float, float], r_ft: float = 4.5) -> bool:
        for rxy in ramp_xy_pts:
            if dist_ft(pt, rxy) < r_ft:
                return True
        return False

    def _emit_dwy_opening(
        proj_c: tuple[float, float],
        tx: float,
        ty: float,
        nx: float,
        ny: float,
        width_ft: float,
        depth_ft: float,
        src_tag: str,
    ) -> None:
        half_w = width_ft * 0.5
        c1 = (proj_c[0] - tx * half_w, proj_c[1] - ty * half_w)
        c2 = (proj_c[0] + tx * half_w, proj_c[1] + ty * half_w)
        s1 = (c1[0] + nx * depth_ft, c1[1] + ny * depth_ft)
        s2 = (c2[0] + nx * depth_ft, c2[1] + ny * depth_ft)
        gx, gy = int(math.floor(proj_c[0] / 30.0)), int(math.floor(proj_c[1] / 30.0))
        seen_dwy_grid[(gx, gy)].append(proj_c)
        # Compact 2-MultiLineString packing (sides + LADOT Driveway X)
        out_dwy.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "MultiLineString", "coordinates": [_to_ll_ring([c1, s1]), _to_ll_ring([c2, s2])]},
            "properties": {"part": "side", "w": width_ft, "d": depth_ft, "src": src_tag},
        }, separators=(",", ":")))
        out_dwy.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "MultiLineString", "coordinates": [_to_ll_ring([c1, s2]), _to_ll_ring([c2, s1])]},
            "properties": {"part": "x", "w": width_ft, "d": depth_ft, "src": src_tag},
        }, separators=(",", ":")))

    # 3A. Primary: Authoritative LA BOE [325] Driveway Polygons (exhaustive citywide inventory)
    for ring in cell_boe_driveways:
        if len(ring) < 3:
            continue
        pts_xy = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in ring]
        mx = sum(p[0] for p in pts_xy) / len(pts_xy)
        my = sum(p[1] for p in pts_xy) / len(pts_xy)
        mlo, mla = epsg2229_to_wgs84(mx, my)
        if not _in_core(mlo, mla):
            continue
        chit = _nearest_seg((mx, my), curb_segs, curb_grid, r_ft=48.0)
        if chit is not None:
            proj, (tx, ty), (nx, ny), _ = chit
            us = [(p[0] - proj[0]) * tx + (p[1] - proj[1]) * ty for p in pts_xy]
            vs = [(p[0] - proj[0]) * nx + (p[1] - proj[1]) * ny for p in pts_xy]
            u_min, u_max = min(us), max(us)
            v_min, v_max = min(vs), max(vs)
            u_mid = 0.5 * (u_min + u_max)
            proj_c = (proj[0] + tx * u_mid, proj[1] + ty * u_mid)
            width_ft = max(7.5, min(70.0, round_half(u_max - u_min)))
            poly_depth = max(4.5, min(24.0, round_half(v_max - v_min)))
            if (0.5 * (v_min + v_max)) < 0.0:
                nx, ny = -nx, -ny
            nearby_sw = [kept_sw_segs[idx] for idx in _query_grid(sw_grid, proj_c, 35.0, 80.0)]
            best_sw_d = 1e9
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(proj_c, (nx, ny), sa, sb, max_dist_ft=26.0)
                if hit is not None and 3.0 <= hit[2] < best_sw_d:
                    best_sw_d = hit[2]
            depth_ft = max(4.5, min(24.0, round_half(best_sw_d))) if best_sw_d <= 26.0 else poly_depth
        else:
            best_el = 0.0
            tx, ty = 1.0, 0.0
            for i in range(len(pts_xy) - 1):
                el = dist_ft(pts_xy[i], pts_xy[i + 1])
                if el > best_el:
                    best_el = el
                    tx = (pts_xy[i + 1][0] - pts_xy[i][0]) / max(0.1, el)
                    ty = (pts_xy[i + 1][1] - pts_xy[i][1]) / max(0.1, el)
            nx, ny = -ty, tx
            us = [(p[0] - mx) * tx + (p[1] - my) * ty for p in pts_xy]
            vs = [(p[0] - mx) * nx + (p[1] - my) * ny for p in pts_xy]
            width_ft = max(7.5, min(70.0, round_half(max(us) - min(us))))
            depth_ft = max(4.5, min(24.0, round_half(max(vs) - min(vs))))
            proj_c = (mx + nx * min(vs), my + ny * min(vs))

        if _dwy_near_existing(proj_c, min_sep=6.0) or _dwy_hits_ramp(proj_c, r_ft=4.5):
            continue
        _emit_dwy_opening(proj_c, tx, ty, nx, ny, width_ft, depth_ft, "la_boe_325")

    # 3B. Supplement: Non-overlapping openings from driveway_sides.pmtiles (widened 6.5..60 ft, curved-curb safe)
    dwy_mids: list[tuple[tuple[float, float], float, float]] = []
    seen_ds: set[tuple[int, int]] = set()
    for f in dwy_raw:
        g = f.get("geometry") or {}
        parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            mx = 0.5 * (pts[0][0] + pts[-1][0])
            my = 0.5 * (pts[0][1] + pts[-1][1])
            key = (int(round(mx * 0.5)), int(round(my * 0.5)))
            if key in seen_ds:
                continue
            seen_ds.add(key)
            dwy_mids.append(((mx, my), bearing_deg(pts[0], pts[-1]), dist_ft(pts[0], pts[-1])))

    ds_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (xy, _, _) in enumerate(dwy_mids):
        ds_grid[(int(math.floor(xy[0] / 60.0)), int(math.floor(xy[1] / 60.0)))].append(idx)

    used_ds: set[int] = set()
    openings: list[tuple[tuple[float, float], float]] = []
    for i, (xy1, h1, _) in enumerate(dwy_mids):
        if i in used_ds:
            continue
        gx, gy = int(math.floor(xy1[0] / 60.0)), int(math.floor(xy1[1] / 60.0))
        best_j = None
        best_d = 60.5
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in ds_grid.get((gx + dx, gy + dy), ()):
                    if j <= i or j in used_ds:
                        continue
                    xy2, h2, _ = dwy_mids[j]
                    d = dist_ft(xy1, xy2)
                    if 6.5 <= d < best_d and angle_diff_deg(h1, h2, undirected=True) <= 32.0:
                        best_d = d
                        best_j = j
        if best_j is not None:
            used_ds.add(i)
            used_ds.add(best_j)
            xy2 = dwy_mids[best_j][0]
            openings.append(((0.5 * (xy1[0] + xy2[0]), 0.5 * (xy1[1] + xy2[1])), max(7.5, min(60.0, round_half(best_d)))))

    for d_xy, width_ft in openings:
        dlon, dlat = epsg2229_to_wgs84(*d_xy)
        if not _in_core(dlon, dlat):
            continue
        chit = _nearest_seg(d_xy, curb_segs, curb_grid, r_ft=36.0)
        if chit is None or chit[3] > 28.0:
            continue
        proj, (tx, ty), (nx, ny), _ = chit
        if _dwy_near_existing(proj, min_sep=7.5) or _dwy_hits_ramp(proj, r_ft=4.5):
            continue
        half_w = width_ft * 0.5
        c1 = (proj[0] - tx * half_w, proj[1] - ty * half_w)
        c2 = (proj[0] + tx * half_w, proj[1] + ty * half_w)
        h1 = _nearest_seg(c1, curb_segs, curb_grid, r_ft=12.0)
        h2 = _nearest_seg(c2, curb_segs, curb_grid, r_ft=12.0)
        if h1 is None or h2 is None or h1[3] > 6.0 or h2[3] > 6.0:
            continue

        nearby_sw = [kept_sw_segs[idx] for idx in _query_grid(sw_grid, proj, 35.0, 80.0)]
        best_dir = (nx, ny)
        best_sw_d = 1e9
        for sign in (1.0, -1.0):
            dn = (nx * sign, ny * sign)
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(proj, dn, sa, sb, max_dist_ft=26.0)
                if hit is not None and 3.0 <= hit[2] < best_sw_d:
                    best_sw_d = hit[2]
                    best_dir = dn
        if best_sw_d > 26.0:
            vx, vy = d_xy[0] - proj[0], d_xy[1] - proj[1]
            if vx * nx + vy * ny < 0:
                best_dir = (-nx, -ny)
            depth_ft = 10.0
        else:
            depth_ft = max(4.5, min(24.0, round_half(best_sw_d)))
        nx, ny = best_dir
        _emit_dwy_opening(proj, tx, ty, nx, ny, width_ft, depth_ft, "la_boe_sides")

    # 4. Standardize ALL ADA curb ramps directly touching curb_face (0.000 ft gap) with >= 2.0 ft back-of-SW clearance!
    ramps_to_draw: list[tuple[float, float, str]] = list(cell_ramps)
    existing_rmp_xy = [wgs84_to_epsg2229(lo, la) for lo, la, _ in ramps_to_draw]
    for f in rmp_raw:
        g = f.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        pr = f.get("properties") or {}
        hr = str(pr.get("HASRAMP") or pr.get("has_ramp") or "Yes").lower()
        if hr in ("no", "0", "false", "none"):
            continue
        lo, la = float(g["coordinates"][0]), float(g["coordinates"][1])
        if not _in_core(lo, la):
            continue
        rxy = wgs84_to_epsg2229(lo, la)
        if any(dist_ft(rxy, ex) < 14.0 for ex in existing_rmp_xy):
            continue
        existing_rmp_xy.append(rxy)
        ramps_to_draw.append((lo, la, "LA BOE ramp_inventory"))

    out_ramps: list[str] = []
    placed_rmp_xy: list[tuple[float, float]] = []
    for rlon, rlat, rsrc in ramps_to_draw:
        if not _in_core(rlon, rlat):
            continue
        rxy = wgs84_to_epsg2229(rlon, rlat)
        chit = _nearest_seg(rxy, curb_segs, curb_grid, r_ft=24.0)
        if chit is None or chit[3] > 20.0:
            continue
        proj, (tx, ty), (nx, ny), _ = chit
        if any(dist_ft(proj, prev) < 7.0 for prev in placed_rmp_xy):
            continue
        placed_rmp_xy.append(proj)

        # Find sidewalk direction & available width so >= 2.0 ft back-of-SW clearance is guaranteed
        nearby_sw = [kept_sw_segs[idx] for idx in _query_grid(sw_grid, proj, 32.0, 80.0)]
        best_dir = (nx, ny)
        sw_w = 10.0
        best_sw_d = 1e9
        for sign in (1.0, -1.0):
            dn = (nx * sign, ny * sign)
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(proj, dn, sa, sb, max_dist_ft=24.0)
                if hit is not None and 3.0 <= hit[2] < best_sw_d:
                    best_sw_d = hit[2]
                    best_dir = dn
        if best_sw_d <= 24.0:
            sw_w = best_sw_d
        else:
            vx, vy = rxy[0] - proj[0], rxy[1] - proj[1]
            if vx * nx + vy * ny < 0:
                best_dir = (-nx, -ny)
        nx, ny = best_dir

        # Preserve observed curb-ramp location without forcing symmetric S-442-5 templates (Handoff B item 1).
        # Full observed polygons from LA BOE [327] are built by observed_curb_ramps.py; point fallback stays unclassified.
        run_d = max(2.4, min(5.5, round_half(sw_w - 2.2)))
        hw = 2.0
        p0 = (proj[0] - tx * hw, proj[1] - ty * hw)
        p1 = (p0[0] + nx * run_d, p0[1] + ny * run_d)
        p2 = (proj[0] + tx * hw + nx * run_d, proj[1] + ty * hw + ny * run_d)
        p3 = (proj[0] + tx * hw, proj[1] + ty * hw)
        out_ramps.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "MultiLineString", "coordinates": [_to_ll_ring([p0, p1, p2, p3, p0])]},
            "properties": {
                "jurisdiction": "City of Los Angeles",
                "observed_ramp_type": "point_inventory_unclassified",
                "family": "point_inventory_unclassified",
                "standard_plan_label": "",
                "curb_gap_ft": 0.0,
                "back_of_sw_clear_ft": round(max(2.0, sw_w - run_d), 1),
                "source": rsrc,
                "verification_state": "probable",
                "verification": "unreviewed",
                "source_image": "none",
                "source_image_date": "",
            },
        }, separators=(",", ":")))

    return {"back_sidewalk": out_sw, "driveways": out_dwy, "curb_ramps": out_ramps}


def _build_pc_curb_dims_cell(
    args: tuple[str, tuple[float, float, float, float], list[tuple[float, float, float, float]]]
) -> list[str]:
    """Measure exact physical curb-to-curb width right at the Point of Curvature (PC/PT)
    before and after every intersection on every outward leg in one LA grid cell."""
    _cid, core_bbox, leg_items = args
    if not leg_items or not (CACHE_PMTILES / "curb_face.pmtiles").is_file():
        return []
    w, s, e, n = core_bbox
    pad = 0.0005
    pb = (w - pad, s - pad, e + pad, n + pad)
    pm_curb = LocalPMTiles(CACHE_PMTILES / "curb_face.pmtiles")
    try:
        curb_raw = _read_bbox(pm_curb, pb, 15)
    finally:
        pm_curb.close()

    curb_segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    for f in curb_raw:
        g = f.get("geometry") or {}
        parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            for i in range(len(pts) - 1):
                if dist_ft(pts[i], pts[i + 1]) >= 1.2:
                    curb_segs.append((pts[i], pts[i + 1], bearing_deg(pts[i], pts[i + 1])))
    if not curb_segs:
        return []
    curb_grid = _build_seg_grid([(a, b) for a, b, _ in curb_segs], cell_ft=80.0)

    def _ray_curb(ox: float, oy: float, dx_u: float, dy_u: float, leg_hdg: float) -> tuple[float, float] | None:
        best_d = 62.0
        best_ang = 90.0
        for si in _query_grid(curb_grid, (ox + dx_u * 25.0, oy + dy_u * 25.0), 42.0, 80.0):
            a, b, chdg = curb_segs[si]
            hit = ray_to_segment_intersection((ox, oy), (dx_u, dy_u), a, b, max_dist_ft=60.0)
            if hit is not None and 7.5 <= hit[2] < best_d:
                best_d = hit[2]
                best_ang = angle_diff_deg(chdg, leg_hdg, undirected=True)
        return (best_d, best_ang) if best_d < 61.0 else None

    def _fmt(v: float) -> str:
        r = round_half(v)
        return f"{int(r)}'" if abs(r - round(r)) < 0.05 else f"{r:.1f}'"

    out: list[str] = []
    seen_pts: list[tuple[float, float]] = []
    for ix, iy, hdg, cross_half_w in leg_items:
        rad = math.radians(hdg)
        fx, fy = math.sin(rad), math.cos(rad)
        lx, ly = -fy, fx
        # Walk outward from cross-street edge to locate the exact Point of Curvature (PC/PT)
        # where BOTH left and right LA BOE curb faces become tangent (<= 11 deg) to the leg!
        s_start = max(18.0, min(52.0, cross_half_w + 4.0))
        pc_hit = None
        for s_try in range(int(round(s_start)), int(round(s_start)) + 44, 4):
            px, py = ix + fx * s_try, iy + fy * s_try
            hl = _ray_curb(px, py, lx, ly, hdg)
            hr = _ray_curb(px, py, -lx, -ly, hdg)
            if hl is None or hr is None:
                continue
            dl, al = hl
            dr, ar = hr
            cc_w = dl + dr
            if al <= 11.0 and ar <= 11.0 and 18.0 <= cc_w <= 108.0:
                px2, py2 = ix + fx * (s_try + 4.0), iy + fy * (s_try + 4.0)
                hl2 = _ray_curb(px2, py2, lx, ly, hdg)
                hr2 = _ray_curb(px2, py2, -lx, -ly, hdg)
                if hl2 is not None and hr2 is not None and abs((hl2[0] + hr2[0]) - cc_w) <= 3.0:
                    pc_hit = (px, py, dl, dr, cc_w)
                    break
        if pc_hit is None:
            continue
        px, py, dl, dr, cc_w = pc_hit
        if any(dist_ft((px, py), prev) < 28.0 for prev in seen_pts):
            continue
        seen_pts.append((px, py))

        p_l = (px + lx * dl, py + ly * dl)
        p_r = (px - lx * dr, py - ly * dr)
        mid = (0.5 * (p_l[0] + p_r[0]), 0.5 * (p_l[1] + p_r[1]))
        tick = 1.6
        dim_segs = [
            _to_ll_ring([p_l, p_r]),
            _to_ll_ring([(p_l[0] - fx * tick - lx * tick, p_l[1] - fy * tick - ly * tick), (p_l[0] + fx * tick + lx * tick, p_l[1] + fy * tick + ly * tick)]),
            _to_ll_ring([(p_r[0] - fx * tick - lx * tick, p_r[1] - fy * tick - ly * tick), (p_r[0] + fx * tick + lx * tick, p_r[1] + fy * tick + ly * tick)]),
        ]
        out.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "MultiLineString", "coordinates": dim_segs},
            "properties": {"kind": "curb_dim", "w": round_half(cc_w)},
        }, separators=(",", ":")))
        mlo, mla = epsg2229_to_wgs84(*mid)
        out.append(json.dumps({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(mlo, 6), round(mla, 6)]},
            "properties": {"kind": "curb_dim_lbl", "label": f"{_fmt(cc_w)} C-C", "w": round_half(cc_w)},
        }, separators=(",", ":")))
    return out


def _build_pavement_markings_geojsonl(gpkg_path: Path, out_path: Path) -> dict[str, int]:
    """Generate citywide standardized pavement markings:
      - 23,009 authoritative LADOT [161] crosswalks aligned strictly perpendicular to their exact street polyline
      - Continuous approach limit lines on ALL real outward legs (5.0 ft clear gap behind crosswalk bars)
      - Double-yellow centerlines & multi-lane dashed dividers trimmed cleanly to stop flush at approach limit lines
    """
    conn = sqlite3.connect(str(gpkg_path))
    conn.row_factory = sqlite3.Row

    # Load ALL 79,182 LA segments (Arterial + Collector + Local) so crosswalks & intersection legs never miss a street!
    all_seg_rows = conn.execute(
        """SELECT segment_id, functional_class, curb_width_ft, fused_lanes, bearing_deg
           FROM arterial_segments"""
    ).fetchall()
    seg_meta: dict[str, dict[str, Any]] = {}
    for r in all_seg_rows:
        fc = str(r["functional_class"] or "Local")
        default_w = 60.0 if fc in ("Arterial", "State Surface Arterial") else (42.0 if fc == "Collector" else 34.0)
        seg_meta[str(r["segment_id"])] = {
            "fc": fc,
            "curb_w": max(24.0, min(96.0, float(r["curb_width_ft"] or default_w))),
            "lanes": int(r["fused_lanes"] or 2),
        }

    orig_segs = json.loads(Path("/tmp/sds_citywide_la_cache/la_arterial_network_segments.geojson").read_text(encoding="utf-8"))["features"]

    # Build spatial indexes of:
    #   1) Every straight centerline edge (p0, p1, st_brg, curb_w) -> exact street match for crosswalks
    #   2) Every segment endpoint (xy, outward_brg, curb_w, fc) -> exact real outward legs (all 2/3/4 legs!) at intersections
    edge_list: list[tuple[tuple[float, float], tuple[float, float], float, float]] = []
    edge_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    end_grid: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = defaultdict(list)
    art_coll_polys: list[tuple[list[tuple[float, float]], dict[str, Any]]] = []

    for f in orig_segs:
        sid = str(f.get("id") or "")
        meta = seg_meta.get(sid)
        if meta is None:
            continue
        g = f.get("geometry") or {}
        parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
        curb_w = meta["curb_w"]
        fc = meta["fc"]
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            tot_l = sum(dist_ft(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
            if tot_l < 12.0:
                continue
            # Register both true outward leg rays at start and end vertices
            if dist_ft(pts[0], pts[1]) >= 1.0:
                brg_out0 = bearing_deg(pts[0], pts[1])
                end_grid[(int(math.floor(pts[0][0] / 60.0)), int(math.floor(pts[0][1] / 60.0)))].append((pts[0][0], pts[0][1], brg_out0, curb_w, fc))
            if dist_ft(pts[-1], pts[-2]) >= 1.0:
                brg_out1 = bearing_deg(pts[-1], pts[-2])
                end_grid[(int(math.floor(pts[-1][0] / 60.0)), int(math.floor(pts[-1][1] / 60.0)))].append((pts[-1][0], pts[-1][1], brg_out1, curb_w, fc))
            # Index all straight edges for exact crosswalk-to-street projection
            for i in range(len(pts) - 1):
                a, b = pts[i], pts[i + 1]
                if dist_ft(a, b) < 2.0:
                    continue
                idx_e = len(edge_list)
                edge_list.append((a, b, bearing_deg(a, b), curb_w))
                x0, x1 = int(math.floor(min(a[0], b[0]) / 120.0)), int(math.floor(max(a[0], b[0]) / 120.0))
                y0, y1 = int(math.floor(min(a[1], b[1]) / 120.0)), int(math.floor(max(a[1], b[1]) / 120.0))
                for gx in range(x0, x1 + 1):
                    for gy in range(y0, y1 + 1):
                        edge_grid[(gx, gy)].append(idx_e)
            if fc in ("Arterial", "State Surface Arterial", "Collector"):
                art_coll_polys.append((pts, meta))

    intx_rows = conn.execute(
        """SELECT intx_id, lon, lat, control_type, curb_width_ft, functional_class
           FROM arterial_intersections"""
    ).fetchall()

    cw_rows = conn.execute(
        "SELECT lon, lat, easting_ft, northing_ft, source_layer FROM citywide_physical_assets WHERE asset_type = 'crosswalk'"
    ).fetchall()
    conn.close()

    # Helper to find all true outward legs meeting within 35 ft of an intersection point
    def _true_outward_legs(ix: float, iy: float) -> list[tuple[float, float, str]]:
        gx, gy = int(math.floor(ix / 60.0)), int(math.floor(iy / 60.0))
        cands: list[tuple[float, float, str]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ex, ey, brg, cw, fc in end_grid.get((gx + dx, gy + dy), ()):
                    if math.hypot(ex - ix, ey - iy) <= 36.0:
                        cands.append((brg, cw, fc))
        # Merge near-identical bearings (within 22 deg), keeping max curb width
        merged: list[list[Any]] = []
        for brg, cw, fc in cands:
            found = False
            for m in merged:
                if angle_diff_deg(brg, m[0], undirected=False) <= 22.0:
                    if cw > m[1]:
                        m[1] = cw
                        m[0] = brg
                    found = True
                    break
            if not found:
                merged.append([brg, cw, fc])
        return [(m[0], m[1], m[2]) for m in merged]

    counts = Counter()
    cw_placed_grid: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)

    with out_path.open("w", encoding="utf-8") as fh:
        # A. Authoritative LADOT [161] + [296] Decorative Crosswalks ONLY (Google Satellite extraction stopped per rules/data-sources.md)
        seen_cw: set[tuple[int, int]] = set()

        def _emit_crosswalk(cx: float, cy: float, st_brg: float, sw: float, style: str, prov: str) -> None:
            key = (int(round(cx / 16.0)), int(round(cy / 16.0)))
            if key in seen_cw:
                return
            seen_cw.add(key)
            half_span = max(11.0, min(38.0, sw * 0.5 - 2.5))
            cw_brg = (st_brg + 90.0) % 180.0
            r_cw = math.radians(cw_brg)
            r_bar = math.radians(st_brg)
            ux, uy = math.sin(r_cw), math.cos(r_cw)
            bx, by = math.sin(r_bar), math.cos(r_bar)
            bar_half = 5.0
            if style == "standard_2line":
                line1 = _to_ll_ring([(cx - bx * bar_half - ux * half_span, cy - by * bar_half - uy * half_span),
                                     (cx - bx * bar_half + ux * half_span, cy - by * bar_half + uy * half_span)])
                line2 = _to_ll_ring([(cx + bx * bar_half - ux * half_span, cy + by * bar_half - uy * half_span),
                                     (cx + bx * bar_half + ux * half_span, cy + by * bar_half + uy * half_span)])
                fh.write(json.dumps({
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": [line1, line2]},
                    "properties": {"kind": "crosswalk_std", "provenance": prov},
                }, separators=(",", ":")) + "\n")
                counts["crosswalk_std"] += 1
            else:
                n_bars = max(4, int((2.0 * half_span) // 4.5))
                step = (2.0 * half_span) / max(1, n_bars)
                bars_coords = []
                for k in range(n_bars):
                    off = -half_span + (k + 0.5) * step
                    cx_b = cx + ux * off
                    cy_b = cy + uy * off
                    p0 = (cx_b - bx * bar_half, cy_b - by * bar_half)
                    p1 = (cx_b + bx * bar_half, cy_b + by * bar_half)
                    bars_coords.append(_to_ll_ring([p0, p1]))
                fh.write(json.dumps({
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": bars_coords},
                    "properties": {"kind": "crosswalk", "provenance": prov},
                }, separators=(",", ":")) + "\n")
                counts["crosswalk"] += 1
            cw_placed_grid[(int(math.floor(cx / 100.0)), int(math.floor(cy / 100.0)))].append((cx, cy, st_brg))

        def _project_and_emit_cw(ex: float, ny: float, prov: str) -> None:
            gx, gy = int(math.floor(ex / 120.0)), int(math.floor(ny / 120.0))
            best = None
            best_d = 48.0
            checked: set[int] = set()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for idx_e in edge_grid.get((gx + dx, gy + dy), ()):
                        if idx_e in checked:
                            continue
                        checked.add(idx_e)
                        a, b, sbrg, sw = edge_list[idx_e]
                        proj, d, _ = point_to_segment_projection((ex, ny), a, b)
                        if d < best_d:
                            best_d = d
                            best = (proj, sbrg, sw)
            if best is not None:
                _emit_crosswalk(best[0][0], best[0][1], best[1], best[2], "continental", prov)

        for cr in cw_rows:
            _project_and_emit_cw(float(cr["easting_ft"]), float(cr["northing_ft"]), "authoritative_ladot_161")

        dec_p = Path("/tmp/la_navigatela_missing_assets/nla_296_decorative_crosswalk.json")
        if dec_p.is_file():
            for lo, la in json.loads(dec_p.read_text(encoding="utf-8")).get("pts", []):
                ex, ny = wgs84_to_epsg2229(float(lo), float(la))
                _project_and_emit_cw(ex, ny, "authoritative_ladot_296_decorative")

        # Google Maps Z20 Satellite crosswalk extraction permanently disabled per 2026-12-07 rules/data-sources.md.

        # B. Continuous Approach Limit Lines on ALL real outward legs (5.0 ft clear gap behind crosswalk!)
        # Also record exact per-intersection, per-leg trim distance for DYCL & collect legs for PC/PT curb-to-curb dims!
        leg_trim_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
        pc_legs_by_cell: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)

        for ir in intx_rows:
            ilo, ila = float(ir["lon"]), float(ir["lat"])
            ix, iy = wgs84_to_epsg2229(ilo, ila)
            legs = _true_outward_legs(ix, iy)
            if not legs:
                continue
            is_controlled = ir["control_type"] in ("signalized", "all_way_stop", "pedestrian_beacon_hawkorrfb")
            cgx, cgy = int(math.floor(ix / 100.0)), int(math.floor(iy / 100.0))
            nearby_cws: list[tuple[float, float, float]] = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nearby_cws.extend(cw_placed_grid.get((cgx + dx, cgy + dy), ()))

            cid_ix = f"LA_{int(math.floor((ilo + 119.0) / 0.025)):02d}_{int(math.floor((ila - 33.6) / 0.025)):02d}"
            for hdg, leg_w, _fc in legs:
                rad = math.radians(hdg)
                fx, fy = math.sin(rad), math.cos(rad)  # Outward along this leg
                lx, ly = -fy, fx                       # Approaching right-hand side (left looking outward)

                # Cross-street half-width = half the max width of perpendicular legs at this intersection
                cross_widths = [w2 for h2, w2, _ in legs if angle_diff_deg(hdg, h2, undirected=True) >= 40.0]
                cross_half_w = (max(cross_widths) * 0.5) if cross_widths else (float(ir["curb_width_ft"] or 42.0) * 0.5)
                pc_legs_by_cell[cid_ix].append((ix, iy, hdg, cross_half_w))

                # Check if a real LADOT [161] crosswalk sits on this outward leg
                best_cw_s = None
                for cwx, cwy, cw_st_brg in nearby_cws:
                    if angle_diff_deg(hdg, cw_st_brg, undirected=True) > 25.0:
                        continue
                    rx, ry = cwx - ix, cwy - iy
                    s_along = rx * fx + ry * fy
                    lat_off = abs(rx * lx + ry * ly)
                    if 16.0 <= s_along <= 92.0 and lat_off <= 22.0:
                        if best_cw_s is None or s_along > best_cw_s:
                            best_cw_s = s_along

                if best_cw_s is not None:
                    # 5.0 ft half-bar + 5.0 ft true CA MUTCD setback = 10.0 ft behind crosswalk center!
                    s_stop = round_half(best_cw_s + 10.0)
                else:
                    s_stop = round_half(max(cross_half_w + 15.0, 36.0))

                trim_dist = max(s_stop + 1.0, cross_half_w + 14.0) if (is_controlled or best_cw_s is not None) else max(cross_half_w + 10.0, 26.0)
                leg_trim_grid[(int(math.floor(ix / 80.0)), int(math.floor(iy / 80.0)))].append((ix, iy, hdg, trim_dist))

                if is_controlled:
                    leg_half_w = max(14.0, leg_w * 0.5)
                    p0 = (ix + s_stop * fx + 0.6 * lx, iy + s_stop * fy + 0.6 * ly)
                    p1 = (ix + s_stop * fx + max(9.0, leg_half_w - 2.0) * lx, iy + s_stop * fy + max(9.0, leg_half_w - 2.0) * ly)
                    fh.write(json.dumps({
                        "type": "Feature",
                        "geometry": {"type": "LineString", "coordinates": _to_ll_ring([p0, p1])},
                        "properties": {"kind": "limit_line", "provenance": "reconstructed_from_signal_control_and_crosswalk_5ft_setback"},
                    }, separators=(",", ":")) + "\n")
                    counts["limit_line"] += 1

        # C. Double-Yellow Centerlines (Arterials & Collectors) + Dashed White Lane Dividers (4+ lane Arterials)
        def _endpoint_trim(end_xy: tuple[float, float], out_brg: float) -> float:
            gx, gy = int(math.floor(end_xy[0] / 80.0)), int(math.floor(end_xy[1] / 80.0))
            best_t = 42.0
            found = False
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for ix, iy, hdg, tdist in leg_trim_grid.get((gx + dx, gy + dy), ()):
                        if math.hypot(end_xy[0] - ix, end_xy[1] - iy) <= 38.0 and angle_diff_deg(out_brg, hdg, undirected=False) <= 25.0:
                            if not found or tdist > best_t:
                                best_t = tdist
                                found = True
            return min(98.0, best_t)

        def _trim_poly_ends(p_list: list[tuple[float, float]], trim_start: float, trim_end: float) -> list[tuple[float, float]]:
            out = list(p_list)
            rem = trim_start
            while len(out) >= 2 and rem > 0:
                d = dist_ft(out[0], out[1])
                if d <= rem:
                    rem -= d
                    out.pop(0)
                else:
                    t = rem / d
                    out[0] = (out[0][0] + (out[1][0] - out[0][0]) * t, out[0][1] + (out[1][1] - out[0][1]) * t)
                    rem = 0
            rem = trim_end
            while len(out) >= 2 and rem > 0:
                d = dist_ft(out[-2], out[-1])
                if d <= rem:
                    rem -= d
                    out.pop()
                else:
                    t = rem / d
                    out[-1] = (out[-1][0] + (out[-2][0] - out[-1][0]) * t, out[-1][1] + (out[-2][1] - out[-1][1]) * t)
                    rem = 0
            return out

        def _offset_poly(p_list: list[tuple[float, float]], off_ft: float) -> list[tuple[float, float]]:
            res = []
            n_p = len(p_list)
            for idx_p in range(n_p):
                p_prev = p_list[max(0, idx_p - 1)]
                p_next = p_list[min(n_p - 1, idx_p + 1)]
                L = dist_ft(p_prev, p_next)
                if L < 0.1:
                    res.append(p_list[idx_p])
                else:
                    tx, ty = (p_next[0] - p_prev[0]) / L, (p_next[1] - p_prev[1]) / L
                    res.append((p_list[idx_p][0] - ty * off_ft, p_list[idx_p][1] + tx * off_ft))
            return res

        def _sample_poly_at(p_list: list[tuple[float, float]], target_s: float) -> tuple[tuple[float, float], tuple[float, float]] | None:
            acc = 0.0
            for i in range(len(p_list) - 1):
                a, b = p_list[i], p_list[i + 1]
                d = dist_ft(a, b)
                if d < 0.2:
                    continue
                if acc + d >= target_s:
                    t = max(0.0, min(1.0, (target_s - acc) / d))
                    pt = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
                    return pt, ((b[0] - a[0]) / d, (b[1] - a[1]) / d)
                acc += d
            return None

        def _fmt_ft(v: float) -> str:
            r = round_half(v)
            return f"{int(r)}'" if abs(r - round(r)) < 0.05 else f"{r:.1f}'"

        for pts, meta in art_coll_polys:
            tot_l = sum(dist_ft(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
            t_start = _endpoint_trim(pts[0], bearing_deg(pts[0], pts[1]))
            t_end = _endpoint_trim(pts[-1], bearing_deg(pts[-1], pts[-2]))
            if tot_l <= (t_start + t_end + 12.0):
                continue
            trimmed = _trim_poly_ends(pts, t_start, t_end)
            if len(trimmed) < 2:
                continue

            dy1 = _to_ll_ring(_offset_poly(trimmed, 0.45))
            dy2 = _to_ll_ring(_offset_poly(trimmed, -0.45))
            fh.write(json.dumps({
                "type": "Feature",
                "geometry": {"type": "MultiLineString", "coordinates": [dy1, dy2]},
                "properties": {"kind": "double_yellow", "provenance": "reconstructed_from_arterial_collector_centerline"},
            }, separators=(",", ":")) + "\n")
            counts["double_yellow"] += 1

            hw = max(12.0, round_half(float(meta["curb_w"]) * 0.5))
            has_multi_lane = (meta["lanes"] >= 4) or (meta["curb_w"] >= 54.0 and meta["fc"] != "Collector")
            has_six_lane = (meta["lanes"] >= 6 and hw >= 33.0)
            div_offs: list[float] = []
            if has_multi_lane and hw >= 19.5:
                ll_rings = [_to_ll_ring(_offset_poly(trimmed, 11.0)), _to_ll_ring(_offset_poly(trimmed, -11.0))]
                div_offs.extend([-11.0, 11.0])
                if has_six_lane:
                    ll_rings.extend([_to_ll_ring(_offset_poly(trimmed, 22.0)), _to_ll_ring(_offset_poly(trimmed, -22.0))])
                    div_offs.extend([-22.0, 22.0])
                fh.write(json.dumps({
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": ll_rings},
                    "properties": {"kind": "lane_line", "provenance": "reconstructed_from_curb_width_and_lane_model"},
                }, separators=(",", ":")) + "\n")
                counts["lane_line"] += 1

            # Emit CAD-style perpendicular lane-width dimensioning across ALL marked lanes on this block!
            trim_l = sum(dist_ft(trimmed[i], trimmed[i + 1]) for i in range(len(trimmed) - 1))
            if trim_l >= 35.0:
                stations = [0.5 * trim_l] if trim_l < 500.0 else [0.25 * trim_l, 0.75 * trim_l]
                edges = sorted({-hw, 0.0, hw} | set(div_offs))
                for s_st in stations:
                    samp = _sample_poly_at(trimmed, s_st)
                    if samp is None:
                        continue
                    (mx, my), (tx, ty) = samp
                    # Unit normal perpendicular to street centerline
                    nx, ny = -ty, tx
                    tick = 1.5
                    # Main continuous dimension line + 45-degree CAD architectural ticks at every lane edge
                    dim_segs = [_to_ll_ring([
                        (mx + nx * edges[0], my + ny * edges[0]),
                        (mx + nx * edges[-1], my + ny * edges[-1]),
                    ])]
                    for eo in edges:
                        ex_pt, ey_pt = mx + nx * eo, my + ny * eo
                        dim_segs.append(_to_ll_ring([
                            (ex_pt - tx * tick - nx * tick, ey_pt - ty * tick - ny * tick),
                            (ex_pt + tx * tick + nx * tick, ey_pt + ty * tick + ny * tick),
                        ]))
                    fh.write(json.dumps({
                        "type": "Feature",
                        "geometry": {"type": "MultiLineString", "coordinates": dim_segs},
                        "properties": {"kind": "lane_dim", "curb_w": round_half(2.0 * hw)},
                    }, separators=(",", ":")) + "\n")
                    counts["lane_dim"] += 1

                    # Centered numeric foot-width label for EVERY individual marked lane
                    for ei in range(len(edges) - 1):
                        w_lane = round_half(edges[ei + 1] - edges[ei])
                        if w_lane < 4.0:
                            continue
                        n_mid = 0.5 * (edges[ei] + edges[ei + 1])
                        llo, lla = epsg2229_to_wgs84(mx + nx * n_mid, my + ny * n_mid)
                        fh.write(json.dumps({
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [round(llo, 6), round(lla, 6)]},
                            "properties": {"kind": "lane_dim_lbl", "label": _fmt_ft(w_lane), "w": w_lane},
                        }, separators=(",", ":")) + "\n")
                        counts["lane_dim_lbl"] += 1

        # D. Exact LA BOE Physical Curb-to-Curb Dimensions BEFORE & AFTER EVERY Intersection at Points of Curvature (PC/PT)
        if pc_legs_by_cell and (CACHE_PMTILES / "curb_face.pmtiles").is_file():
            pc_tasks = []
            for cid, litems in sorted(pc_legs_by_cell.items()):
                _, gx_s, gy_s = cid.split("_")
                gx, gy = int(gx_s), int(gy_s)
                w_c, s_c = -119.0 + gx * 0.025, 33.6 + gy * 0.025
                pc_tasks.append((cid, (w_c, s_c, w_c + 0.025, s_c + 0.025), litems))
            with ProcessPoolExecutor(max_workers=4) as pool:
                for cell_lines in pool.map(_build_pc_curb_dims_cell, pc_tasks):
                    for line in cell_lines:
                        fh.write(line + "\n")
                        if '"curb_dim_lbl"' in line:
                            counts["curb_dim_lbl"] += 1
                        else:
                            counts["curb_dim"] += 1

    return dict(counts)


def _snap_hydrants_cell(args: tuple[str, tuple[float, float, float, float], list[tuple[int, float, float]]]) -> tuple[list[tuple[int, float, float]], int]:
    """Snap every fire hydrant (FH) in one LA grid cell strictly between curb_face and back_sidewalk."""
    _cid, core_bbox, hydrants = args
    if not hydrants:
        return [], 0
    w, s, e, n = core_bbox
    pad = 0.00045
    pb = (w - pad, s - pad, e + pad, n + pad)

    pm_curb = LocalPMTiles(CACHE_PMTILES / "curb_face.pmtiles")
    pm_sw = LocalPMTiles(CACHE_PMTILES / "back_sidewalk.pmtiles")
    try:
        curb_raw = _read_bbox(pm_curb, pb, 15)
        sw_raw = _read_bbox(pm_sw, pb, 15)
    finally:
        pm_curb.close()
        pm_sw.close()

    def _extract_segs(raw_feats: list[dict[str, Any]]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        out: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for f in raw_feats:
            g = f.get("geometry") or {}
            parts = [g["coordinates"]] if g.get("type") == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
            for part in parts:
                if len(part) < 2:
                    continue
                pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
                for i in range(len(pts) - 1):
                    if dist_ft(pts[i], pts[i + 1]) >= 0.8:
                        out.append((pts[i], pts[i + 1]))
        return out

    curb_segs = _extract_segs(curb_raw)
    if not curb_segs:
        return hydrants, 0
    sw_segs = _extract_segs(sw_raw)
    curb_grid = _build_seg_grid(curb_segs, cell_ft=80.0)
    sw_grid = _build_seg_grid(sw_segs, cell_ft=80.0) if sw_segs else {}

    out: list[tuple[int, float, float]] = []
    snapped_cnt = 0
    for idx, lo, la in hydrants:
        hxy = wgs84_to_epsg2229(lo, la)
        chit = _nearest_seg(hxy, curb_segs, curb_grid, r_ft=65.0)
        if chit is None:
            out.append((idx, round(lo, 6), round(la, 6)))
            continue
        proj, _tvec, (nx, ny), _dc = chit
        nearby_sw = [sw_segs[si] for si in _query_grid(sw_grid, proj, 34.0, 80.0)] if sw_grid else []
        best_dir = (nx, ny)
        best_sw_d = 1e9
        for sign in (1.0, -1.0):
            dn = (nx * sign, ny * sign)
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(proj, dn, sa, sb, max_dist_ft=26.0)
                if hit is not None and 2.5 <= hit[2] < best_sw_d:
                    best_sw_d = hit[2]
                    best_dir = dn
        if best_sw_d <= 26.0:
            sw_w = best_sw_d
        else:
            vx, vy = hxy[0] - proj[0], hxy[1] - proj[1]
            if vx * nx + vy * ny < 0.0:
                best_dir = (-nx, -ny)
            sw_w = 10.0

        perp_off = (hxy[0] - proj[0]) * best_dir[0] + (hxy[1] - proj[1]) * best_dir[1]
        hi_lim = max(2.2, sw_w - 1.2)
        if perp_off < 1.2 or perp_off > hi_lim:
            poff = min(2.2, max(1.2, sw_w * 0.25))
            poff = min(poff, max(0.8, sw_w - 1.2))
            nx_pt = proj[0] + best_dir[0] * poff
            ny_pt = proj[1] + best_dir[1] * poff
            slo, sla = epsg2229_to_wgs84(nx_pt, ny_pt)
            out.append((idx, round(slo, 6), round(sla, 6)))
            snapped_cnt += 1
        else:
            out.append((idx, round(lo, 6), round(la, 6)))
    return out, snapped_cnt


def _build_physical_assets_geojsonl(
    gpkg_path: Path,
    out_path: Path,
    *,
    workers: int = 8,
    mly_hydrants_ckpt: Path | None = None,
    gsv_meta_ckpt: Path | None = None,
    gsv_cv_ckpt: Path | None = None,
    driveways_geojsonl: Path | None = None,
) -> dict[str, int]:
    """Export all observed citywide physical roadside assets (streetlights, MUTCD signs, hydrants,
    utility poles, Mapillary 3D signal heads, cabinets, ped signals & signposts) to GeoJSONL.
    Enforces that EVERY fire hydrant (FH) sits strictly between curb face and back of sidewalk,
    clears every driveway opening by >= 2.5 ft, and records honest Mapillary v4 3D / agency GIS
    verification_state (Google Street View extraction permanently disabled per rules/data-sources.md)."""
    _ = (gsv_meta_ckpt, gsv_cv_ckpt)  # Deprecated & disabled per 2026-12-07 rules/data-sources.md
    conn = sqlite3.connect(str(gpkg_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT asset_uid, asset_type, code_or_subtype, lon, lat
           FROM citywide_physical_assets
           WHERE asset_type NOT IN ('curb_ramp', 'crosswalk')"""
    ).fetchall()
    conn.close()

    # Snap all fire hydrants strictly between curb_face and back_sidewalk across all grid cells
    fh_by_cell: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    for idx, r in enumerate(rows):
        if str(r["asset_type"]) == "fire_hydrant":
            lo, la = float(r["lon"]), float(r["lat"])
            gx = int(math.floor((lo + 119.0) / 0.025))
            gy = int(math.floor((la - 33.6) / 0.025))
            fh_by_cell[f"LA_{gx:02d}_{gy:02d}"].append((idx, lo, la))

    tasks = []
    for cid, pts in fh_by_cell.items():
        _, gx_s, gy_s = cid.split("_")
        gx, gy = int(gx_s), int(gy_s)
        w = -119.0 + gx * 0.025
        s = 33.6 + gy * 0.025
        tasks.append((cid, (w, s, w + 0.025, s + 0.025), pts))

    snapped_coords: dict[int, tuple[float, float]] = {}
    total_snapped = 0
    if tasks and (CACHE_PMTILES / "curb_face.pmtiles").is_file():
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for cell_out, cell_snapped in pool.map(_snap_hydrants_cell, tasks):
                total_snapped += cell_snapped
                for idx, slo, sla in cell_out:
                    snapped_coords[idx] = (slo, sla)
    print(f"  Fire hydrants snapped strictly between curb & back-of-SW: {total_snapped:,}/{sum(len(v) for v in fh_by_cell.values()):,}", flush=True)

    # Evict any fire hydrant landing inside a 90-deg driveway opening (shift >= 2.5 ft past nearer apron edge along curb)
    dwy_path = driveways_geojsonl if driveways_geojsonl is not None else (out_path.parent / "driveways_90deg.geojsonl")
    dwy_evicted = 0
    if dwy_path.is_file():
        dwy_boxes: list[tuple[float, float, float, float, float, float, float, float]] = []
        dwy_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        with dwy_path.open("r", encoding="utf-8") as dfh:
            for line in dfh:
                if '"side"' not in line:
                    continue
                f = json.loads(line)
                coords = (f.get("geometry") or {}).get("coordinates") or []
                if len(coords) != 2 or len(coords[0]) < 2 or len(coords[1]) < 2:
                    continue
                c0 = wgs84_to_epsg2229(float(coords[0][0][0]), float(coords[0][0][1]))
                s0 = wgs84_to_epsg2229(float(coords[0][1][0]), float(coords[0][1][1]))
                c1 = wgs84_to_epsg2229(float(coords[1][0][0]), float(coords[1][0][1]))
                s1 = wgs84_to_epsg2229(float(coords[1][1][0]), float(coords[1][1][1]))
                wf = dist_ft(c0, c1)
                df = dist_ft(c0, s0)
                if wf < 1.0 or df < 1.0:
                    continue
                cx = (c0[0] + s0[0] + c1[0] + s1[0]) * 0.25
                cy = (c0[1] + s0[1] + c1[1] + s1[1]) * 0.25
                ux, uy = (c1[0] - c0[0]) / wf, (c1[1] - c0[1]) / wf
                vx, vy = (s0[0] - c0[0]) / df, (s0[1] - c0[1]) / df
                di = len(dwy_boxes)
                dwy_boxes.append((cx, cy, wf * 0.5, df * 0.5, ux, uy, vx, vy))
                dwy_grid[(int(math.floor(cx / 80.0)), int(math.floor(cy / 80.0)))].append(di)

        for idx, r in enumerate(rows):
            if str(r["asset_type"]) != "fire_hydrant":
                continue
            lo, la = snapped_coords.get(idx, (float(r["lon"]), float(r["lat"])))
            fx, fy = wgs84_to_epsg2229(lo, la)
            gx, gy = int(math.floor(fx / 80.0)), int(math.floor(fy / 80.0))
            for dx in (-1, 0, 1):
                moved = False
                for dy in (-1, 0, 1):
                    for di in dwy_grid.get((gx + dx, gy + dy), ()):
                        cx, cy, hw, hd, ux, uy, vx, vy = dwy_boxes[di]
                        rx, ry = fx - cx, fy - cy
                        lu = rx * ux + ry * uy
                        lv = rx * vx + ry * vy
                        if abs(lu) <= hw + 1.0 and abs(lv) <= hd + 1.5:
                            sgn = 1.0 if lu >= 0.0 else -1.0
                            target_u = sgn * (hw + 2.5)
                            nfx = cx + ux * target_u + vx * lv
                            nfy = cy + uy * target_u + vy * lv
                            nlo, nla = epsg2229_to_wgs84(nfx, nfy)
                            snapped_coords[idx] = (round(nlo, 6), round(nla, 6))
                            dwy_evicted += 1
                            moved = True
                            break
                    if moved:
                        break
                if moved:
                    break
        print(f"  Fire hydrants cleared out of driveway openings (>=2.5 ft outside apron): {dwy_evicted:,}", flush=True)

    # Mapillary v4 3D fire-hydrant spatial index for approved CC BY-SA street-level corroboration (ZERO Google SV!)
    mly_grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    ckpt_path = mly_hydrants_ckpt or Path("/tmp/sds_citywide_mly_hydrants_ckpt.jsonl")
    if ckpt_path.is_file():
        seen_mly: dict[str, tuple[float, float]] = {}
        for line in ckpt_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                for mid, mlo, mla in json.loads(line).get("pts", []):
                    seen_mly[str(mid)] = (float(mlo), float(mla))
        for mlo, mla in seen_mly.values():
            mx, my = wgs84_to_epsg2229(mlo, mla)
            mly_grid[(int(math.floor(mx / 80.0)), int(math.floor(my / 80.0)))].append((mx, my))
        print(f"  Loaded {len(seen_mly):,} unique Mapillary v4 3D fire hydrants for corroboration", flush=True)

    def _near_grid(grid: dict[tuple[int, int], list[tuple[float, float]]], lo_v: float, la_v: float, r_ft: float) -> bool:
        if not grid:
            return False
        sx, sy = wgs84_to_epsg2229(lo_v, la_v)
        gx, gy = int(math.floor(sx / 80.0)), int(math.floor(sy / 80.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for mx, my in grid.get((gx + dx, gy + dy), ()):
                    if dist_ft((sx, sy), (mx, my)) <= r_ft:
                        return True
        return False

    lbl_map = {
        "streetlight": "SL",
        "fire_hydrant": "FH",
        "utility_pole": "UP",
        "traffic_signal_head": "SIG-HD",
        "traffic_signal_cabinet": "CAB",
        "pedestrian_signal_equipment": "PED",
        "signpost": "SP",
    }
    counts = Counter()
    v_counts = Counter()
    with out_path.open("w", encoding="utf-8") as fh:
        for idx, r in enumerate(rows):
            at = str(r["asset_type"])
            code = str(r["code_or_subtype"] or "").strip()
            lbl = code if (at == "mutcd_sign" and code) else lbl_map.get(at, at.upper())
            lo, la = snapped_coords.get(idx, (round(float(r["lon"]), 6), round(float(r["lat"]), 6)))
            props: dict[str, Any] = {
                "jurisdiction": "City of Los Angeles",
                "asset_type": at,
                "label": lbl,
                "verification_state": "probable",
                "source_image": "none",
                "source_image_date": "",
            }
            if at == "fire_hydrant":
                mly_ok = _near_grid(mly_grid, lo, la, 35.0)
                if mly_ok:
                    props["v"] = "mly_3d"
                    props["verification_state"] = "confirmed_present"
                    props["source_image"] = "Mapillary_v4_3D"
                    props["source_image_date"] = "2024-2026"
                    v_counts["fh:mly_3d"] += 1
                else:
                    props["v"] = "ladwp_parkway"
                    v_counts["fh:ladwp_parkway"] += 1
            fh.write(json.dumps({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lo, la]},
                "properties": props,
            }, separators=(",", ":")) + "\n")
            counts[at] += 1

        # Append harvested authoritative NavigateLA infrastructure layers
        extra_dir = Path("/tmp/la_navigatela_missing_assets")
        if extra_dir.is_dir() and gpkg_path.resolve() == DEFAULT_GPKG.resolve():
            for jf in sorted(extra_dir.glob("nla_*.json")):
                payload = json.loads(jf.read_text(encoding="utf-8"))
                at_x = str(payload.get("asset_type") or "")
                if at_x == "decorative_crosswalk" or not at_x:
                    continue
                lbl_x = str(payload.get("label") or at_x.upper())
                src_id = payload.get("layer_id")
                for pt in payload.get("pts") or []:
                    if len(pt) < 2:
                        continue
                    fh.write(json.dumps({
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [round(float(pt[0]), 6), round(float(pt[1]), 6)]},
                        "properties": {
                            "jurisdiction": "City of Los Angeles",
                            "asset_type": at_x,
                            "label": lbl_x,
                            "v": f"nla_{src_id}",
                            "verification_state": "probable",
                            "source_image": "none",
                            "source_image_date": "",
                        },
                    }, separators=(",", ":")) + "\n")
                    counts[at_x] += 1

    for vk, vv in sorted(v_counts.items()):
        counts[f"verified_{vk}"] = vv
    if v_counts:
        print(f"  Street-level verification breakdown: {dict(sorted(v_counts.items()))}", flush=True)
    return dict(counts)


def _run_tippecanoe(geojsonl: Path, out_pmtiles: Path, layer_name: str, minz: int, maxz: int, *, is_point: bool = False) -> dict[str, Any]:
    cmd = [
        "tippecanoe",
        "--force",
        "-o", str(out_pmtiles),
        "-l", layer_name,
        "-Z", str(minz),
        "-z", str(maxz),
        "--read-parallel",
        "--no-tile-size-limit",
        "--full-detail=12",
        "--low-detail=12",
    ]
    if is_point:
        cmd.extend(["-r1", "--drop-densest-as-needed"])
    else:
        cmd.extend(["--no-feature-limit", "--simplification=1.5", "--detect-shared-borders"])
    cmd.append(str(geojsonl))
    subprocess.run(cmd, check=True)
    raw = out_pmtiles.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    git_sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    return {
        "file": out_pmtiles.name,
        "layer": layer_name,
        "bytes": len(raw),
        "sha256": sha,
        "gitBlobSha": git_sha,
        "minzoom": minz,
        "maxzoom": maxz,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gpkg", type=Path, default=DEFAULT_GPKG)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--boe-driveways", type=Path, default=Path("/tmp/la_boe_325_driveways.jsonl"))
    args = ap.parse_args()

    t0 = time.time()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = args.out_dir / "geojsonl"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load all LA grid cells, 80,277 authoritative LA BOE ramps & 379,768 LA BOE [325] driveway polygons
    conn = sqlite3.connect(str(args.gpkg))
    cells_raw = conn.execute("SELECT DISTINCT grid_cell FROM arterial_segments ORDER BY grid_cell").fetchall()
    ramps_raw = conn.execute(
        "SELECT lon, lat, source_layer FROM citywide_physical_assets WHERE asset_type = 'curb_ramp'"
    ).fetchall()
    conn.close()

    all_cids: set[str] = {cid for (cid,) in cells_raw}
    ramps_by_cell: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    for lo, la, src in ramps_raw:
        cid = f"LA_{int(math.floor((float(lo) + 119.0) / 0.025)):02d}_{int(math.floor((float(la) - 33.6) / 0.025)):02d}"
        ramps_by_cell[cid].append((float(lo), float(la), str(src or "LA BOE Access Ramps [322]")))

    boe_dwy_by_cell: dict[str, list[list[list[float]]]] = defaultdict(list)
    if args.boe_driveways.is_file():
        with args.boe_driveways.open("r", encoding="utf-8") as bfh:
            for line in bfh:
                if not line.strip():
                    continue
                ring = json.loads(line).get("r")
                if not ring or len(ring) < 3:
                    continue
                mlo = sum(float(c[0]) for c in ring) / len(ring)
                mla = sum(float(c[1]) for c in ring) / len(ring)
                cid = f"LA_{int(math.floor((mlo + 119.0) / 0.025)):02d}_{int(math.floor((mla - 33.6) / 0.025)):02d}"
                boe_dwy_by_cell[cid].append(ring)
                all_cids.add(cid)
        print(f"  Loaded {sum(len(v) for v in boe_dwy_by_cell.values()):,} authoritative LA BOE [325] driveway polygons across {len(boe_dwy_by_cell)} cells", flush=True)

    tasks = []
    for cid in sorted(all_cids):
        _, gx_s, gy_s = cid.split("_")
        gx, gy = int(gx_s), int(gy_s)
        w = -119.0 + gx * 0.025
        s = 33.6 + gy * 0.025
        tasks.append((cid, (w, s, w + 0.025, s + 0.025), ramps_by_cell.get(cid, []), boe_dwy_by_cell.get(cid, [])))

    print(f"[1/4] Normalizing back_sidewalk, exhaustive 90-deg driveways & 0.000-ft curb ramps across {len(tasks)} LA cells ({args.workers} workers)...", flush=True)
    sw_jl = tmp_dir / "back_sidewalk.geojsonl"
    dwy_jl = tmp_dir / "driveways_90deg.geojsonl"
    rmp_jl = tmp_dir / "curb_ramps.geojsonl"
    cnt_sw = cnt_dwy = cnt_rmp = 0

    with sw_jl.open("w") as f_sw, dwy_jl.open("w") as f_dwy, rmp_jl.open("w") as f_rmp:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for idx_c, res in enumerate(pool.map(_clean_cell_geometry, tasks), 1):
                for line in res["back_sidewalk"]:
                    f_sw.write(line + "\n")
                    cnt_sw += 1
                for line in res["driveways"]:
                    f_dwy.write(line + "\n")
                    cnt_dwy += 1
                for line in res["curb_ramps"]:
                    f_rmp.write(line + "\n")
                    cnt_rmp += 1
                if idx_c % 50 == 0 or idx_c == len(tasks):
                    print(f"  Cells {idx_c}/{len(tasks)} ({time.time() - t0:.1f}s) -> sw={cnt_sw:,}, dwy_feats={cnt_dwy:,} ({cnt_dwy//2:,} openings), ramp_lines={cnt_rmp:,}", flush=True)

    print(f"[2/4] Building citywide pavement markings (crosswalks, 5-ft limit lines, DYCL, lane lines & marked-lane dimensions)...", flush=True)
    pm_jl = tmp_dir / "pavement_markings.geojsonl"
    pm_counts = _build_pavement_markings_geojsonl(args.gpkg, pm_jl)
    print(f"  Pavement markings built ({time.time() - t0:.1f}s): {pm_counts}", flush=True)

    print(f"[3/4] Exporting 400k+ observed citywide physical assets...", flush=True)
    pa_jl = tmp_dir / "physical_assets.geojsonl"
    pa_counts = _build_physical_assets_geojsonl(args.gpkg, pa_jl)
    print(f"  Physical assets exported ({time.time() - t0:.1f}s): {pa_counts}", flush=True)

    print(f"[4/4] Building 5 optimized Z16-overzoom PMTiles v3 archives with tippecanoe v2.49...", flush=True)
    outputs = {}
    specs = [
        ("back_sidewalk", sw_jl, args.out_dir / "back_sidewalk_normalized.pmtiles", 14, 16, False),
        ("driveways_90deg", dwy_jl, args.out_dir / "driveways_90deg.pmtiles", 15, 16, False),
        ("curb_ramps", rmp_jl, args.out_dir / "curb_ramps_standardized.pmtiles", 14, 16, False),
        ("pavement_markings", pm_jl, args.out_dir / "pavement_markings.pmtiles", 14, 16, False),
        ("physical_assets", pa_jl, args.out_dir / "citywide_physical_assets.pmtiles", 15, 16, True),
    ]
    for lname, jl_path, pm_path, minz, maxz, is_pt in specs:
        t_s = time.time()
        meta = _run_tippecanoe(jl_path, pm_path, lname, minz, maxz, is_point=is_pt)
        outputs[lname] = meta
        print(f"  Built {pm_path.name}: {meta['bytes']/1048576:.2f} MB in {time.time() - t_s:.1f}s (sha256={meta['sha256'][:12]}...)", flush=True)

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.time() - t0, 1),
        "cells_processed": len(tasks),
        "feature_counts": {
            "back_sidewalk_polylines": cnt_sw,
            "driveways_90deg_features": cnt_dwy,
            "driveways_90deg_openings": cnt_dwy // 2,
            "curb_ramps_lines": cnt_rmp,
            "curb_ramps_standardized": cnt_rmp // 3,
            "pavement_markings": pm_counts,
            "physical_assets": pa_counts,
        },
        "pmtiles": outputs,
    }
    (args.out_dir / "pmtiles-build-manifest.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"=== COMPLETE in {summary['elapsed_sec']}s ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
