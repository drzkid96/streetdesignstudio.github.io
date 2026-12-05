"""Reproducible LADOT / LA BOE CAD Inspector Audit Gate for Street Design Studio.

Checks every corridor or intersection GeoJSON against 22 hard cross-asset engineering invariants:
  1-14. Curb/sidewalk topology (zero back-of-SW crossing curb, continuous lines, 0 dups),
        S-442 proportional curb ramps reaching curb (0.0 ft gap), 90-deg driveways,
        same-code sign dedup, non-crossing striping, and 0.5/0.0 ft global rounding.
  15-17. Crosswalk <-> Curb Ramp ADA linkage: explicit ramp_status flags, zero unverified
        0-ramp Mapillary phantoms, roadway containment, and 1-per-leg deduplication.
  18-21. Curb ramps & roadside furniture clear of driveway aprons and snapped out of
        roadway lanes into parkways; signal cabinets/heads/ped-signals anchored near poles.
  22. Pavement arrows/symbols inside travel lanes with zero stacked CV overlaps.

Usage:
  python3 -m pipeline.asset_inventory.topology_audit public/poc/sunset-blvd/existing-conditions.geojson
  python3 -m pipeline.asset_inventory.topology_audit --all-corridors
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
from typing import Any

from .geo import angle_diff_deg, bearing_deg, dist_ft, line_intersection_2d, wgs84_to_epsg2229


def _segs_from_geom(g: dict[str, Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    t = g.get("type")
    c = g.get("coordinates") or []
    if t == "LineString":
        pts = [wgs84_to_epsg2229(p[0], p[1]) for p in c]
        for i in range(len(pts) - 1):
            if dist_ft(pts[i], pts[i + 1]) >= 0.2:
                out.append((pts[i], pts[i + 1]))
    elif t == "MultiLineString":
        for line in c:
            pts = [wgs84_to_epsg2229(p[0], p[1]) for p in line]
            for i in range(len(pts) - 1):
                if dist_ft(pts[i], pts[i + 1]) >= 0.2:
                    out.append((pts[i], pts[i + 1]))
    return out


def _grid_segs(
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
    cell: float = 60.0,
) -> dict[tuple[int, int], list[int]]:
    gr: dict[tuple[int, int], list[int]] = {}
    for idx, (a, b) in enumerate(segs):
        x0, x1 = int(math.floor(min(a[0], b[0]) / cell)), int(math.floor(max(a[0], b[0]) / cell))
        y0, y1 = int(math.floor(min(a[1], b[1]) / cell)), int(math.floor(max(a[1], b[1]) / cell))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                gr.setdefault((gx, gy), []).append(idx)
    return gr


def _query_grid(
    gr: dict[tuple[int, int], list[int]],
    a: tuple[float, float],
    b: tuple[float, float],
    cell: float = 60.0,
    pad: float = 0.0,
) -> set[int]:
    x0 = int(math.floor((min(a[0], b[0]) - pad) / cell))
    x1 = int(math.floor((max(a[0], b[0]) + pad) / cell))
    y0 = int(math.floor((min(a[1], b[1]) - pad) / cell))
    y1 = int(math.floor((max(a[1], b[1]) + pad) / cell))
    out: set[int] = set()
    for gx in range(x0, x1 + 1):
        for gy in range(y0, y1 + 1):
            out.update(gr.get((gx, gy), ()))
    return out


def _count_duplicate_segments(segs: list[tuple[tuple[float, float], tuple[float, float]]]) -> int:
    gr = _grid_segs(segs, 25.0)
    dups = 0
    for i, (a, b) in enumerate(segs):
        mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
        hdg1 = bearing_deg(a, b)
        l1 = dist_ft(a, b)
        if l1 < 0.5:
            continue
        for j in _query_grid(gr, a, b, cell=25.0, pad=2.0):
            if j <= i:
                continue
            c, d = segs[j]
            l2 = dist_ft(c, d)
            if abs(l1 - l2) > 2.0:
                continue
            if dist_ft((mx, my), (0.5 * (c[0] + d[0]), 0.5 * (c[1] + d[1]))) > 1.5:
                continue
            if angle_diff_deg(hdg1, bearing_deg(c, d), undirected=True) <= 10.0:
                dups += 1
    return dups


def _count_continuity_gaps(
    polylist: list[dict[str, Any]],
    *,
    max_gap_ft: float = 8.0,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
) -> int:
    """Count open polyline endpoints that have another endpoint within 0.3..max_gap_ft
    along a valid continuation (for sidewalks, ignoring pairs separated by a curb)."""
    ends: list[tuple[int, tuple[float, float], float]] = []
    for idx, f in enumerate(polylist):
        g = f["geometry"]
        if g["type"] == "LineString" and len(g["coordinates"]) >= 2:
            pts = [wgs84_to_epsg2229(p[0], p[1]) for p in g["coordinates"]]
            if dist_ft(pts[0], pts[-1]) < 0.5:
                continue
            ends.append((idx, pts[0], bearing_deg(pts[1], pts[0])))
            ends.append((idx, pts[-1], bearing_deg(pts[-2], pts[-1])))

    pt_grid: dict[tuple[int, int], list[int]] = {}
    for ei, (_, pt, _) in enumerate(ends):
        cell = (int(math.floor(pt[0] / 15.0)), int(math.floor(pt[1] / 15.0)))
        pt_grid.setdefault(cell, []).append(ei)

    gap_pairs: set[tuple[int, int]] = set()
    for i, (idx1, p1, _) in enumerate(ends):
        gx, gy = int(math.floor(p1[0] / 15.0)), int(math.floor(p1[1] / 15.0))
        best_j = -1
        best_d = max_gap_ft + 1.0
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in pt_grid.get((gx + dx, gy + dy), ()):
                    idx2, p2, _ = ends[j]
                    if idx2 == idx1:
                        continue
                    d = dist_ft(p1, p2)
                    if d < best_d:
                        best_d = d
                        best_j = j
        if best_j >= 0 and 0.3 <= best_d <= max_gap_ft:
            p2 = ends[best_j][1]
            # For back-of-sidewalk, ignore pairs that sit across a curb line (e.g., opposite sides of a driveway/street)
            if curb_segs is not None and curb_grid is not None:
                crosses = False
                for cid in _query_grid(curb_grid, p1, p2, cell=60.0, pad=1.0):
                    ca, cb = curb_segs[cid]
                    hit = line_intersection_2d(p1, p2, ca, cb)
                    if hit and 0.01 < hit[2] < 0.99 and 0.0 <= hit[3] <= 1.0:
                        crosses = True
                        break
                if crosses:
                    continue
            pair = (min(i, best_j), max(i, best_j))
            gap_pairs.add(pair)
    return len(gap_pairs)


ROADSIDE_TYPES = {
    "fire_hydrant",
    "streetlight",
    "utility_pole",
    "traffic_signal_cabinet",
    "pedestrian_signal_equipment",
    "signpost",
    "mutcd_sign",
}


def _is_mly_cv_feat(f: dict[str, Any]) -> bool:
    p = f.get("properties") or {}
    attrs = p.get("attributes") or {}
    src = (str(p.get("primary_source") or "") + " " + str(attrs.get("detection_source") or "")).lower()
    return "mapillary street-level" in src or "street_level_cv" in src


def _is_cw_aerial_or_official(f: dict[str, Any]) -> bool:
    p = f.get("properties") or {}
    attrs = p.get("attributes") or {}
    src = (str(p.get("primary_source") or "") + " " + str(attrs.get("detection_source") or "")).lower()
    if "opencv" in src or "aerial" in src:
        return True
    if "mapillary" in src and not ("ladot" in src or "boe" in src):
        return False
    return ("ladot" in src or "boe" in src or "rt-detr" in src or "manual" in src or "mock" in src or "osm" in src)


def _poly_centroid_xy(ring: list[list[float]]) -> tuple[float, float] | None:
    if not ring:
        return None
    pts = [wgs84_to_epsg2229(c[0], c[1]) for c in ring]
    if len(pts) >= 2 and dist_ft(pts[0], pts[-1]) < 0.05:
        pts = pts[:-1]
    if not pts:
        return None
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def _cw_axis_and_center(g: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], float] | None:
    t = g.get("type")
    c = g.get("coordinates") or []
    if t == "LineString" and len(c) >= 2:
        pts = [wgs84_to_epsg2229(p[0], p[1]) for p in c]
        e0, e1 = pts[0], pts[-1]
        mid = (0.5 * (e0[0] + e1[0]), 0.5 * (e0[1] + e1[1]))
        return e0, e1, mid, bearing_deg(e0, e1) % 180.0
    if t == "MultiPolygon" and c:
        bars = [b for b in (_poly_centroid_xy(poly[0]) for poly in c if poly) if b is not None]
        if bars:
            e0, e1 = bars[0], bars[-1]
            mid = (0.5 * (e0[0] + e1[0]), 0.5 * (e0[1] + e1[1]))
            if len(bars) == 2 and c[0] and len(c[0][0]) >= 3:
                bpts = [wgs84_to_epsg2229(p[0], p[1]) for p in c[0][0]]
                best_pair = None
                best_l = 0.0
                for k in range(len(bpts) - 1):
                    lk = dist_ft(bpts[k], bpts[k + 1])
                    if lk > best_l:
                        best_l = lk
                        best_pair = (bpts[k], bpts[k + 1])
                if best_pair is not None and best_l > dist_ft(bars[0], bars[1]) * 1.15:
                    va, vb = best_pair
                    return va, vb, mid, bearing_deg(va, vb) % 180.0
            hdg = bearing_deg(e0, e1) % 180.0 if dist_ft(e0, e1) > 0.5 else 0.0
            return e0, e1, mid, hdg
    if t == "MultiLineString" and c:
        lines = [[wgs84_to_epsg2229(p[0], p[1]) for p in seg] for seg in c if len(seg) >= 2]
        if lines:
            c0 = (sum(p[0] for p in lines[0]) / len(lines[0]), sum(p[1] for p in lines[0]) / len(lines[0]))
            c1 = (sum(p[0] for p in lines[-1]) / len(lines[-1]), sum(p[1] for p in lines[-1]) / len(lines[-1]))
            mid = (0.5 * (c0[0] + c1[0]), 0.5 * (c0[1] + c1[1]))
            hdg = bearing_deg(c0, c1) % 180.0 if dist_ft(c0, c1) > 0.5 else 0.0
            return c0, c1, mid, hdg
    if t == "Polygon" and c:
        mid = _poly_centroid_xy(c[0])
        if mid is not None:
            return mid, mid, mid, 0.0
    if t == "Point" and len(c) >= 2:
        pt = wgs84_to_epsg2229(c[0], c[1])
        return pt, pt, pt, 0.0
    return None


def _extract_driveway_boxes(dwys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    for d in dwys:
        g = d.get("geometry") or {}
        if g.get("type") == "MultiLineString" and len(g.get("coordinates") or []) >= 2:
            segs = g["coordinates"]
            if len(segs[0]) >= 2 and len(segs[1]) >= 2:
                c1 = wgs84_to_epsg2229(segs[0][0][0], segs[0][0][1])
                s1 = wgs84_to_epsg2229(segs[0][-1][0], segs[0][-1][1])
                c2 = wgs84_to_epsg2229(segs[1][0][0], segs[1][0][1])
                s2 = wgs84_to_epsg2229(segs[1][-1][0], segs[1][-1][1])
                w = dist_ft(c1, c2)
                depth = 0.5 * (dist_ft(c1, s1) + dist_ft(c2, s2))
                if w >= 2.0 and depth >= 1.5:
                    tx, ty = (c2[0] - c1[0]) / w, (c2[1] - c1[1]) / w
                    dn = dist_ft(c1, s1)
                    nx, ny = ((s1[0] - c1[0]) / dn, (s1[1] - c1[1]) / dn) if dn > 0.5 else (-ty, tx)
                    boxes.append({
                        "proj": (0.5 * (c1[0] + c2[0]), 0.5 * (c1[1] + c2[1])),
                        "tx": tx,
                        "ty": ty,
                        "nx": nx,
                        "ny": ny,
                        "half_w": w * 0.5,
                        "depth_ft": depth,
                    })
    return boxes


def audit_geojson(
    data: dict[str, Any],
    label: str = "dataset",
    intersection_controls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from .normalize import classify_point_zone

    feats = data.get("features") or []
    curbs = [
        f for f in feats
        if f["properties"].get("asset_type") == "curb"
        and str(f["properties"].get("attributes", {}).get("subtype", "")).lower() != "driveway"
        and not f["properties"].get("attributes", {}).get("is_driveway")
    ]
    dwys = [
        f for f in feats
        if f["properties"].get("asset_type") == "curb"
        and (
            str(f["properties"].get("attributes", {}).get("subtype", "")).lower() == "driveway"
            or f["properties"].get("attributes", {}).get("is_driveway")
        )
    ]
    sws = [
        f for f in feats
        if f["properties"].get("asset_type") == "sidewalk"
        and f["properties"].get("attributes", {}).get("presence_state", "present") == "present"
    ]
    ramps = [f for f in feats if f["properties"].get("asset_type") == "curb_ramp"]
    cws = [f for f in feats if f["properties"].get("asset_type") == "crosswalk"]
    stripes = [
        f for f in feats
        if f["properties"].get("asset_type") == "pavement_marking"
        and not f["properties"].get("attributes", {}).get("symbol_type")
    ]
    syms = [
        f for f in feats
        if f["properties"].get("asset_type") == "pavement_marking"
        and f["properties"].get("attributes", {}).get("symbol_type")
    ]
    signs = [f for f in feats if f["properties"].get("asset_type") == "mutcd_sign"]
    sig_poles = [f for f in feats if f["properties"].get("asset_type") == "traffic_signal_pole"]

    curb_segs = [s for f in curbs for s in _segs_from_geom(f["geometry"])]
    sw_segs = [s for f in sws for s in _segs_from_geom(f["geometry"])]
    stripe_segs = [s for f in stripes for s in _segs_from_geom(f["geometry"])]

    c_grid = _grid_segs(curb_segs)
    sw_grid = _grid_segs(sw_segs)
    s_grid = _grid_segs(stripe_segs)
    dwy_boxes = _extract_driveway_boxes(dwys)

    # 1. Back-of-sidewalk crossing curb (MUST BE 0)
    sw_cross_curb = 0
    for sa, sb in sw_segs:
        for cid in _query_grid(c_grid, sa, sb):
            ca, cb = curb_segs[cid]
            hit = line_intersection_2d(sa, sb, ca, cb)
            if hit and 0.01 < hit[2] < 0.99 and 0.01 < hit[3] < 0.99:
                sw_cross_curb += 1

    # 2. Continuity gaps & duplicate segments
    curb_gaps = _count_continuity_gaps(curbs, max_gap_ft=8.0)
    sw_gaps = _count_continuity_gaps(sws, max_gap_ft=8.0, curb_segs=curb_segs, curb_grid=c_grid)
    dup_curb_segs = _count_duplicate_segments(curb_segs)
    dup_sw_segs = _count_duplicate_segments(sw_segs)

    # 3. Curb ramps: reach curb, never cross back-of-SW, proportional scale, zero duplicates (<8 ft), driveway overlap
    ramps_not_reaching_curb = 0
    ramps_cross_sw = 0
    ramps_bad_scale = 0
    ramps_overlap_dwys = 0
    ramp_pts: list[tuple[float, float]] = []
    for r in ramps:
        attrs = r["properties"].get("attributes") or {}
        if not attrs.get("reaches_curb_line", False):
            ramps_not_reaching_curb += 1
        w = float(attrs.get("width_ft") or 0.0)
        d = float(attrs.get("depth_ft") or 0.0)
        if not (3.5 <= w <= 5.0 and 2.5 <= d <= 6.5):
            ramps_bad_scale += 1
        r_segs = _segs_from_geom(r["geometry"])
        r_center = None
        if r_segs:
            r_center = (
                sum(0.5 * (a[0] + b[0]) for a, b in r_segs) / len(r_segs),
                sum(0.5 * (a[1] + b[1]) for a, b in r_segs) / len(r_segs),
            )
            ramp_pts.append(r_center)
        g = r.get("geometry") or {}
        lip_pt = r_center
        if g.get("type") == "MultiLineString" and g.get("coordinates") and len(g["coordinates"][0]) >= 3:
            c_lip = g["coordinates"][0][2]
            lip_pt = wgs84_to_epsg2229(c_lip[0], c_lip[1])
        if lip_pt is not None and dwy_boxes:
            for db in dwy_boxes:
                dx, dy = lip_pt[0] - db["proj"][0], lip_pt[1] - db["proj"][1]
                along = dx * db["tx"] + dy * db["ty"]
                perp = dx * db["nx"] + dy * db["ny"]
                if abs(along) < db["half_w"] + 2.0 and -2.5 <= perp <= db["depth_ft"] + 2.0:
                    ramps_overlap_dwys += 1
                    break
        crossed = False
        for a, b in r_segs:
            for sid in _query_grid(sw_grid, a, b):
                sa, sb = sw_segs[sid]
                hit = line_intersection_2d(a, b, sa, sb)
                if hit and 0.02 < hit[2] < 0.98 and 0.02 < hit[3] < 0.98:
                    crossed = True
                    break
            if crossed:
                break
        if crossed:
            ramps_cross_sw += 1

    dup_ramps = 0
    for i in range(len(ramp_pts)):
        for j in range(i + 1, len(ramp_pts)):
            if dist_ft(ramp_pts[i], ramp_pts[j]) < 8.0:
                dup_ramps += 1

    # 4. Duplicate driveways (<10 ft)
    dwy_pts: list[tuple[float, float]] = []
    for d in dwys:
        ds = _segs_from_geom(d["geometry"])
        if ds:
            dwy_pts.append((
                sum(0.5 * (a[0] + b[0]) for a, b in ds) / len(ds),
                sum(0.5 * (a[1] + b[1]) for a, b in ds) / len(ds),
            ))
    dup_dwys = 0
    for i in range(len(dwy_pts)):
        for j in range(i + 1, len(dwy_pts)):
            if dist_ft(dwy_pts[i], dwy_pts[j]) < 10.0:
                dup_dwys += 1

    # 5. Duplicate same-code MUTCD signs (<= 18 ft)
    sign_pts = [
        (wgs84_to_epsg2229(*f["geometry"]["coordinates"]), str((f["properties"].get("attributes") or {}).get("mutcd_code") or ""))
        for f in signs
        if f["geometry"].get("type") == "Point"
    ]
    dup_same_code_signs = 0
    for i in range(len(sign_pts)):
        for j in range(i + 1, len(sign_pts)):
            if sign_pts[i][1] and sign_pts[i][1] == sign_pts[j][1] and dist_ft(sign_pts[i][0], sign_pts[j][0]) <= 18.0:
                dup_same_code_signs += 1

    # 6. Striping crossing striping perpendicularly (>= 40 deg) & striping crossing curb
    stripe_cross_stripe = 0
    for i, (a, b) in enumerate(stripe_segs):
        hdg1 = bearing_deg(a, b)
        for j in _query_grid(s_grid, a, b):
            if j <= i:
                continue
            c, d = stripe_segs[j]
            if angle_diff_deg(hdg1, bearing_deg(c, d), undirected=True) < 40.0:
                continue
            hit = line_intersection_2d(a, b, c, d)
            if hit and 0.02 < hit[2] < 0.98 and 0.02 < hit[3] < 0.98:
                stripe_cross_stripe += 1

    stripe_cross_curb = 0
    for a, b in stripe_segs:
        for cid in _query_grid(c_grid, a, b):
            ca, cb = curb_segs[cid]
            hit = line_intersection_2d(a, b, ca, cb)
            if hit and 0.02 < hit[2] < 0.98 and 0.02 < hit[3] < 0.98:
                stripe_cross_curb += 1

    # 7. Global 0.5 / 0.0 ft rounding audit on normalized dimensions
    unrounded_dims = 0
    for f in feats:
        norm = f["properties"].get("normalized") or {}
        for k in ("width_ft", "depth_ft", "span_ft", "length_ft"):
            val = norm.get(k)
            if isinstance(val, (int, float)):
                if abs(val * 2.0 - round(val * 2.0)) > 1e-6:
                    unrounded_dims += 1

    # 8. Crosswalk <-> Curb Ramp ADA verification, roadway containment & 1-per-leg deduplication (#15-17)
    cw_unverified_zero_ramps = 0
    cw_on_sw_or_off_road = 0
    cw_stacked_parallel = 0
    cw_both = 0
    cw_missing_one = 0
    cw_missing_both = 0
    cw_meta: list[tuple[tuple[float, float], float]] = []

    for cw in cws:
        p = cw.get("properties") or {}
        attrs = p.get("attributes") or {}
        rels = p.get("relationships") or {}
        ramp_status = attrs.get("ramp_status")
        n_ramps = int(attrs.get("ramps_connected") or 0)
        is_aer_or_off = _is_cw_aerial_or_official(cw)

        if ramp_status not in ("both_ends", "missing_one_end", "missing_both_ends"):
            cw_unverified_zero_ramps += 1
        elif (not is_aer_or_off) and n_ramps == 0:
            cw_unverified_zero_ramps += 1
        elif n_ramps > 0 and len(rels.get("curb_ramp_ids") or []) < min(n_ramps, 2):
            cw_unverified_zero_ramps += 1
        elif n_ramps == 0 and attrs.get("inspector_flag") != "ADA_MISSING_RAMPS_BOTH_ENDS":
            cw_unverified_zero_ramps += 1

        if ramp_status == "both_ends":
            cw_both += 1
        elif ramp_status == "missing_one_end":
            cw_missing_one += 1
        elif ramp_status == "missing_both_ends":
            cw_missing_both += 1

        ax = _cw_axis_and_center(cw.get("geometry") or {})
        if ax is not None:
            _, _, mid, hdg = ax
            cw_meta.append((mid, hdg))
            if curb_segs and sw_segs:
                z, _ = classify_point_zone(mid, curb_segs, c_grid, sw_segs, sw_grid)
                if z in ("sidewalk_parkway", "private_property") and not is_aer_or_off:
                    cw_on_sw_or_off_road += 1
                elif z in ("sidewalk_parkway", "private_property") and is_aer_or_off:
                    # Even aerial crossings must not sit off-road unless manually pinned official polygon without street bounds
                    src_l = str(p.get("primary_source") or "").lower()
                    if "opencv" in src_l or "aerial" in src_l:
                        cw_on_sw_or_off_road += 1

    for i in range(len(cw_meta)):
        mid_i, hdg_i = cw_meta[i]
        for j in range(i + 1, len(cw_meta)):
            mid_j, hdg_j = cw_meta[j]
            d = dist_ft(mid_i, mid_j)
            if d < 22.0 or (d < 40.0 and angle_diff_deg(hdg_i, hdg_j, undirected=True) <= 27.0):
                cw_stacked_parallel += 1

    # 9. Roadside furniture parkway containment, driveway clearance & signal proximity (#19-21)
    roadside_in_roadway = 0
    roadside_in_driveways = 0
    sig_orphaned = 0
    sig_pts = [
        wgs84_to_epsg2229(*f["geometry"]["coordinates"])
        for f in sig_poles
        if (f.get("geometry") or {}).get("type") == "Point"
    ]
    cw_centers = [m for m, _ in cw_meta]
    cab_pts: list[tuple[float, float]] = []
    sig_cab_count = 0
    ped_sig_count = 0
    sig_head_count = 0

    for f in feats:
        p = f.get("properties") or {}
        atype = p.get("asset_type")
        g = f.get("geometry") or {}
        if g.get("type") == "Point":
            pt = wgs84_to_epsg2229(g["coordinates"][0], g["coordinates"][1])
        elif atype == "traffic_signal_cabinet" and g.get("type") == "Polygon" and g.get("coordinates"):
            ring = g["coordinates"][0]
            rxy = [wgs84_to_epsg2229(c[0], c[1]) for c in ring[:-1]] if len(ring) > 1 else []
            if not rxy:
                continue
            pt = (sum(x for x, _ in rxy) / len(rxy), sum(y for _, y in rxy) / len(rxy))
        else:
            continue

        if atype == "traffic_signal_cabinet":
            sig_cab_count += 1
        elif atype == "pedestrian_signal_equipment":
            ped_sig_count += 1
        elif atype == "traffic_signal_head":
            sig_head_count += 1

        if atype in ROADSIDE_TYPES:
            if curb_segs and sw_segs:
                z, _ = classify_point_zone(pt, curb_segs, c_grid, sw_segs, sw_grid)
                if z == "roadway":
                    roadside_in_roadway += 1
            for db in dwy_boxes:
                dx, dy = pt[0] - db["proj"][0], pt[1] - db["proj"][1]
                along = dx * db["tx"] + dy * db["ty"]
                perp = dx * db["nx"] + dy * db["ny"]
                if abs(along) < db["half_w"] + 1.0 and -1.5 <= perp <= db["depth_ft"] + 1.5:
                    roadside_in_driveways += 1
                    break

        if sig_pts:
            min_sig = min(dist_ft(pt, sp) for sp in sig_pts)
            if atype == "traffic_signal_cabinet":
                if min_sig > 86.0 or any(dist_ft(pt, kp) <= 64.0 for kp in cab_pts):
                    sig_orphaned += 1
                else:
                    cab_pts.append(pt)
            elif atype == "pedestrian_signal_equipment":
                min_cw = min((dist_ft(pt, cp) for cp in cw_centers), default=999.0)
                if min_sig > 86.0 and min_cw > 26.0:
                    sig_orphaned += 1
            elif atype == "traffic_signal_head":
                if min_sig > 96.0:
                    sig_orphaned += 1

    # 10. Pavement symbol off-road & stacked label collision check (#22)
    sym_off_road_or_stacked = 0
    sym_pts: list[tuple[tuple[float, float], bool]] = []
    for f in syms:
        g = f.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        pt = wgs84_to_epsg2229(g["coordinates"][0], g["coordinates"][1])
        is_mly = _is_mly_cv_feat(f)
        if curb_segs and sw_segs:
            z, _ = classify_point_zone(pt, curb_segs, c_grid, sw_segs, sw_grid)
            if z in ("sidewalk_parkway", "private_property"):
                sym_off_road_or_stacked += 1
        sym_pts.append((pt, is_mly))

    for i in range(len(sym_pts)):
        pt_i, mly_i = sym_pts[i]
        for j in range(i + 1, len(sym_pts)):
            pt_j, mly_j = sym_pts[j]
            d = dist_ft(pt_i, pt_j)
            if d < 7.4 or ((mly_i or mly_j) and d <= 15.8):
                sym_off_road_or_stacked += 1

    # 11. Intersection control & lane configuration topology invariants (#23-#28)
    from .corridor_priors import CONTROL_TOPOLOGY_RULES

    signal_stop_sign_conflict = 0
    if sig_pts:
        for s in signs:
            g = s.get("geometry") or {}
            if g.get("type") != "Point":
                continue
            attrs = (s.get("properties") or {}).get("attributes") or {}
            if str(attrs.get("mutcd_code") or "").upper() != "R1-1":
                continue
            if attrs.get("inspector_flag") == "CONTROL_CONFLICT_STOP_AT_SIGNAL":
                continue
            spt = wgs84_to_epsg2229(g["coordinates"][0], g["coordinates"][1])
            if min(dist_ft(spt, sp) for sp in sig_pts) <= 55.0:
                signal_stop_sign_conflict += 1

    twsc_false_stop_bar = 0
    oneway_dycl_conflict = 0
    travel_lane_spans: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    for m in stripes:
        attrs = (m.get("properties") or {}).get("attributes") or {}
        pat = str(attrs.get("pattern") or "").lower()
        app_ctrl = str(attrs.get("approach_control") or "").lower()
        if pat in ("stop_bar", "limit_line") and app_ctrl in ("free_flow", "yield"):
            twsc_false_stop_bar += 1
        if pat == "double_yellow" and bool(attrs.get("one_way", False)):
            oneway_dycl_conflict += 1
        if str(attrs.get("lane_role") or "") == "travel_lane" and pat in ("solid", "broken", "dashed", "lane_line"):
            ms = _segs_from_geom(m.get("geometry") or {})
            if ms:
                p0, p1 = ms[0][0], ms[-1][1]
                if dist_ft(p0, p1) >= 12.0:
                    travel_lane_spans.append((p0, p1, bearing_deg(p0, p1) % 180.0))

    impossible_travel_lane_width = 0
    for i in range(len(travel_lane_spans)):
        p0, p1, h1 = travel_lane_spans[i]
        m1 = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
        rad = math.radians(h1)
        ux, uy = math.sin(rad), math.cos(rad)
        nx, ny = math.cos(rad), -math.sin(rad)
        s0, s1 = sorted((p0[0] * ux + p0[1] * uy, p1[0] * ux + p1[1] * uy))
        for j in range(i + 1, len(travel_lane_spans)):
            q0, q1, h2 = travel_lane_spans[j]
            if angle_diff_deg(h1, h2, undirected=True) > 12.0:
                continue
            m2 = (0.5 * (q0[0] + q1[0]), 0.5 * (q0[1] + q1[1]))
            if dist_ft(m1, m2) > 160.0:
                continue
            lat_sep = abs((m1[0] - m2[0]) * nx + (m1[1] - m2[1]) * ny)
            if lat_sep >= 7.4:
                continue
            qs0, qs1 = sorted((q0[0] * ux + q0[1] * uy, q1[0] * ux + q1[1] * uy))
            ov = min(s1, qs1) - max(s0, qs0)
            if ov >= 0.50 * min(max(1.0, s1 - s0), max(1.0, qs1 - qs0)):
                impossible_travel_lane_width += 1

    lane_exceeds_curb = 0
    control_incomplete = 0
    control_type_counts: dict[str, int] = {}
    agreements: list[float] = []
    for it in (intersection_controls or []):
        ct = str(it.get("control_type") or "")
        if ct not in CONTROL_TOPOLOGY_RULES or not isinstance(it.get("source_scores"), dict):
            control_incomplete += 1
        else:
            control_type_counts[ct] = control_type_counts.get(ct, 0) + 1
        lcfgs = it.get("lane_configurations")
        if lcfgs is None or not isinstance(lcfgs, list):
            control_incomplete += 1
            continue
        for lc in lcfgs:
            w_c = float(lc.get("curb_to_curb_ft") or 0.0)
            alloc = float(lc.get("allocated_width_ft") or 0.0)
            if w_c > 0.0 and alloc > w_c + 3.5:
                lane_exceeds_curb += 1
            ag = lc.get("prior_vs_image_agreement")
            if isinstance(ag, (int, float)):
                agreements.append(float(ag))

    violations = {
        "back_of_sw_crossing_curb": sw_cross_curb,
        "curb_continuity_gaps": curb_gaps,
        "back_of_sw_continuity_gaps": sw_gaps,
        "duplicate_curb_segments": dup_curb_segs,
        "duplicate_back_of_sw_segments": dup_sw_segs,
        "duplicate_curb_ramps": dup_ramps,
        "curb_ramps_not_reaching_curb": ramps_not_reaching_curb,
        "curb_ramps_crossing_back_of_sw": ramps_cross_sw,
        "curb_ramps_out_of_scale": ramps_bad_scale,
        "curb_ramps_overlapping_driveways": ramps_overlap_dwys,
        "duplicate_driveways": dup_dwys,
        "duplicate_same_code_signs": dup_same_code_signs,
        "striping_crossing_striping": stripe_cross_stripe,
        "striping_crossing_curb": stripe_cross_curb,
        "unrounded_dimensions": unrounded_dims,
        "crosswalks_unverified_zero_ramps": cw_unverified_zero_ramps,
        "crosswalks_on_sidewalk_or_off_road": cw_on_sw_or_off_road,
        "crosswalks_stacked_parallel": cw_stacked_parallel,
        "roadside_furniture_in_roadway": roadside_in_roadway,
        "roadside_furniture_in_driveways": roadside_in_driveways,
        "signal_equipment_orphaned_midblock": sig_orphaned,
        "pavement_symbols_off_road_or_stacked": sym_off_road_or_stacked,
        "signal_stop_sign_conflict": signal_stop_sign_conflict,
        "twsc_major_approach_false_stop_bar": twsc_false_stop_bar,
        "oneway_dycl_conflict": oneway_dycl_conflict,
        "impossible_travel_lane_width": impossible_travel_lane_width,
        "lane_count_exceeds_curb_envelope": lane_exceeds_curb,
        "control_classification_completeness": control_incomplete,
    }
    passed = all(v == 0 for v in violations.values())
    inspector_findings = {
        "crosswalks_total": len(cws),
        "crosswalks_ada_both_ramps": cw_both,
        "crosswalks_missing_one_ramp": cw_missing_one,
        "crosswalks_missing_both_ramps": cw_missing_both,
        "crosswalks_flagged_ada_deficiency": cw_missing_one + cw_missing_both,
        "ramps_linked_to_crosswalk": sum(
            1 for r in ramps if (r.get("properties", {}).get("relationships") or {}).get("crosswalk_id")
        ),
        "ramps_unlinked_midblock_or_corner": sum(
            1 for r in ramps if not (r.get("properties", {}).get("relationships") or {}).get("crosswalk_id")
        ),
        "pavement_symbols_total": len(sym_pts),
        "signal_cabinets_total": sig_cab_count,
        "pedestrian_signals_total": ped_sig_count,
        "signal_heads_total": sig_head_count,
        "roadside_assets_snapped_to_parkway": sum(
            1 for f in feats
            if "snapped_from_roadway_to_parkway" in ((f.get("properties", {}).get("normalized") or {}).get("actions") or [])
        ),
        "curb_ramps_cleared_from_driveways": sum(
            1 for r in ramps
            if "curb_ramp_cleared_from_driveway" in ((r.get("properties", {}).get("normalized") or {}).get("actions") or [])
        ),
        "intersections_classified": len(intersection_controls or []),
        "control_types_summary": control_type_counts,
        "mean_prior_vs_image_agreement": round(sum(agreements) / len(agreements), 2) if agreements else None,
    }
    return {
        "label": label,
        "passed": passed,
        "invariants_total": len(violations),
        "violations_total": sum(violations.values()),
        "feature_count": len(feats),
        "counts": {
            "curbs": len(curbs),
            "sidewalks": len(sws),
            "driveways": len(dwys),
            "curb_ramps": len(ramps),
            "crosswalks": len(cws),
            "striping": len(stripes),
            "pavement_symbols": len(sym_pts),
            "mutcd_signs": len(signs),
        },
        "violations": violations,
        "inspector_findings": inspector_findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit LADOT / LA BOE CAD Inspector topology invariants.")
    parser.add_argument("paths", nargs="*", help="GeoJSON paths to audit")
    parser.add_argument("--all-corridors", action="store_true", help="Audit all 3 LA corridors + 1st & Spring demo")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args(argv)

    targets: list[pathlib.Path] = [pathlib.Path(p) for p in args.paths]
    if args.all_corridors or not targets:
        targets = [
            pathlib.Path("public/poc/sunset-blvd/existing-conditions.geojson"),
            pathlib.Path("public/poc/westwood-blvd/existing-conditions.geojson"),
            pathlib.Path("public/poc/cesar-chavez-ave/existing-conditions.geojson"),
            pathlib.Path("public/poc/la-existing-conditions/existing-conditions.geojson"),
        ]

    reports = []
    all_ok = True
    for p in targets:
        if not p.exists():
            print(f"MISSING: {p}", file=sys.stderr)
            all_ok = False
            continue
        inter_list = None
        qa_path = p.parent / "qa-report.json"
        if qa_path.exists():
            qa_obj = json.loads(qa_path.read_text())
            if isinstance(qa_obj.get("intersections"), list):
                inter_list = qa_obj["intersections"]
        elif (p.parent / "intersections.json").exists():
            inter_list = json.loads((p.parent / "intersections.json").read_text())
        rep = audit_geojson(json.loads(p.read_text()), label=p.parent.name, intersection_controls=inter_list)
        reports.append(rep)
        if not rep["passed"]:
            all_ok = False

    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        for rep in reports:
            status = "PASS" if rep["passed"] else "FAIL"
            print(f"[{status}] {rep['label']} ({rep['feature_count']} features)")
            for k, v in rep["violations"].items():
                if v != 0:
                    print(f"  - {k}: FAIL ({v})")
            if rep["passed"]:
                print(f"  - All {rep['invariants_total']} hard LADOT/LA BOE Inspector invariants: 0 violations")
            inf = rep.get("inspector_findings") or {}
            ctrl_txt = f" | Controls={inf['control_types_summary']}" if inf.get("control_types_summary") else ""
            ag_txt = f" | Prior/Img agree={inf['mean_prior_vs_image_agreement']:.0%}" if inf.get("mean_prior_vs_image_agreement") is not None else ""
            print(
                f"  - Crosswalks: {inf.get('crosswalks_total', 0)} "
                f"(2-ramp ADA ok={inf.get('crosswalks_ada_both_ramps', 0)}, "
                f"1-ramp flag={inf.get('crosswalks_missing_one_ramp', 0)}, "
                f"0-ramp flag={inf.get('crosswalks_missing_both_ramps', 0)}) | "
                f"Snapped to parkway={inf.get('roadside_assets_snapped_to_parkway', 0)}{ctrl_txt}{ag_txt}"
            )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
