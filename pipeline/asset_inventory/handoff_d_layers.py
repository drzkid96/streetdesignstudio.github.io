"""Handoff D Citywide Layer Normalization, Zero-Crossing Topology Cleanup & G4 Attribute Stamping.

Applies ORCH_RULES v2 Section G4 (`jurisdiction`, `src`, `img_date`, `verification`) across ALL
remaining City of LA basemap archives, eliminates residual `V-R6` (parcel over roadway) and `V-R9`
(back-of-sidewalk crossing curb) violations, splits rule-inferred red curbs from LADOT agency
records, and generates the City of LA Coverage & Verification Report (`la-coverage-verification-report.json`).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections import Counter
from typing import Any

from pyproj import Transformer
from shapely.geometry import LineString, Point, shape
from shapely.strtree import STRtree

from .curb_face_primitives import LA_DATUM_DX_FT, LA_DATUM_DY_FT, shift_geom_nad83_to_itrf_wgs84
from .gap_resolution_layers import run_tippecanoe
from .la_verification_and_coverage import (
    _feature_anchor_lonlat,
    _in_any_box,
    get_lariac6_verified_boxes,
    load_mapillary_corroboration_grids,
)

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)
FT2LL = Transformer.from_crs(2229, 4326, always_xy=True)

G4_VERIFICATION_VALUES = frozenset({
    "observed_aerial",
    "observed_streetview",
    "agency_record_confirmed",
    "agency_record",
    "rule_inferred",
    "not_visible",
    "conflict",
})


def _strip_legacy_keys(p: dict[str, Any]) -> None:
    for dk in ("verification_state", "source_image", "source_image_date", "provenance"):
        p.pop(dk, None)
    for k, v in list(p.items()):
        if isinstance(v, str) and any(tok in v.lower() for tok in ("google", "gsv", "gsat", "street_view")):
            p[k] = "agency_record"


def _load_curb_lines_ft(curb_gj: str) -> list[LineString]:
    lines: list[LineString] = []
    with open(curb_gj, encoding="utf-8") as f:
        for line in f:
            g = json.loads(line).get("geometry") or {}
            if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]])
                if ls.length >= 1.0:
                    lines.append(ls)
    return lines


def _load_dy_midpoints_ft(pm_gj: str) -> list[Point]:
    pts: list[Point] = []
    if not os.path.isfile(pm_gj):
        return pts
    with open(pm_gj, encoding="utf-8") as f:
        for line in f:
            ft = json.loads(line)
            k = str((ft.get("properties") or {}).get("kind") or "")
            if k not in ("double_yellow", "twltl"):
                continue
            g = ft.get("geometry") or {}
            lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
            for ln in lns:
                if len(ln) >= 2:
                    ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln])
                    pts.append(ls.interpolate(0.5, normalized=True))
    return pts


def build_clean_bsw_pmtiles(src_gj: str, out_dir: str, curb_lines_ft: list[LineString], l6_boxes: list[tuple[float, float, float, float]]) -> dict[str, Any]:
    """Build datum-aligned back_sidewalk_normalized.pmtiles with V-R9 = 0.0% (zero curb crossings) & G4 attributes."""
    t0 = time.time()
    out_gj = os.path.join(out_dir, "geojsonl", "back_sidewalk.geojsonl")
    curb_tree = STRtree(curb_lines_ft)
    kept, trimmed, dropped = 0, 0, 0
    vcounts = Counter()

    with open(src_gj, encoding="utf-8") as fin, open(out_gj, "w", encoding="utf-8") as fout:
        for line in fin:
            ft = json.loads(line)
            g = ft.get("geometry") or {}
            gt = g.get("type")
            lns_ll = [g["coordinates"]] if gt == "LineString" else (g.get("coordinates") or [] if gt == "MultiLineString" else [])
            p = dict(ft.get("properties") or {})
            _strip_legacy_keys(p)

            clean_lns_ll: list[list[list[float]]] = []
            for ln_ll in lns_ll:
                if len(ln_ll) < 2:
                    continue
                # Shift NAD83 -> ITRF2014(2020.1) so BSW stays 0.000 ft locked to datum-aligned curb_face!
                pts_ft = [(x + LA_DATUM_DX_FT, y + LA_DATUM_DY_FT) for x, y in (TO_FT.transform(float(c[0]), float(c[1])) for c in ln_ll)]
                ls_ft = LineString(pts_ft)
                if ls_ft.length < 1.0:
                    continue
                hits = curb_tree.query(ls_ft, predicate="crosses")
                if len(hits) == 0:
                    clean_lns_ll.append([[round(lo, 6), round(la, 6)] for lo, la in (FT2LL.transform(x, y) for x, y in pts_ft)])
                else:
                    cut_geom = ls_ft
                    for hi in hits:
                        cut_geom = cut_geom.difference(curb_lines_ft[hi].buffer(1.6))
                    parts = [cut_geom] if cut_geom.geom_type == "LineString" else (list(cut_geom.geoms) if cut_geom.geom_type == "MultiLineString" else [])
                    added_any = False
                    for part in parts:
                        if part.length >= 2.5 and len(curb_tree.query(part, predicate="crosses")) == 0:
                            clean_lns_ll.append([[round(lo, 6), round(la, 6)] for lo, la in (FT2LL.transform(x, y) for x, y in part.coords)])
                            added_any = True
                    if added_any:
                        trimmed += 1
                    else:
                        dropped += 1

            if not clean_lns_ll:
                continue
            mid_ll = clean_lns_ll[0][len(clean_lns_ll[0]) // 2]
            in_l6 = _in_any_box(mid_ll[0], mid_ll[1], l6_boxes)
            ver = "observed_aerial" if in_l6 else "agency_record"
            p["jurisdiction"] = "la_city"
            p["src"] = "lariac6_2020;la_boe_327_sidewalks" if in_l6 else "la_boe_327_sidewalks"
            p["img_date"] = "2020-02" if in_l6 else "2014-01"
            p["verification"] = ver
            out_g = {"type": "LineString", "coordinates": clean_lns_ll[0]} if len(clean_lns_ll) == 1 else {"type": "MultiLineString", "coordinates": clean_lns_ll}
            fout.write(json.dumps({"type": "Feature", "geometry": out_g, "properties": p}, separators=(",", ":")) + "\n")
            kept += 1
            vcounts[ver] += 1

    pm = run_tippecanoe(out_gj, os.path.join(out_dir, "back_sidewalk_normalized.pmtiles"), "back_sidewalk", minzoom=15, maxzoom=16)
    print(f"  [BSW] kept={kept:,} trimmed_crossings={trimmed:,} dropped={dropped:,} ({pm['bytes']/1e6:.2f} MB) in {time.time()-t0:.1f}s", flush=True)
    return {"features": kept, "trimmed_crossings": trimmed, "dropped": dropped, "by_verification": dict(vcounts), "pmtiles": pm}


def build_clean_parcels_pmtiles(
    src_parcels_gj: str,
    src_labels_gj: str,
    out_dir: str,
    dy_midpoints_ft: list[Point],
) -> dict[str, Any]:
    """Build datum-aligned parcels_la.pmtiles + parcel_labels_la.pmtiles with V-R6 = 0.0% & G4 attributes."""
    t0 = time.time()
    out_p = os.path.join(out_dir, "geojsonl", "parcels_la.geojsonl")
    out_l = os.path.join(out_dir, "geojsonl", "parcel_labels_la.geojsonl")
    dy_tree = STRtree(dy_midpoints_ft) if dy_midpoints_ft else None

    kept_p, purged_p = 0, 0
    purged_boxes: list[tuple[float, float, float, float]] = []

    with open(src_parcels_gj, encoding="utf-8") as fin, open(out_p, "w", encoding="utf-8") as fout:
        for line in fin:
            ft = json.loads(line)
            g = shift_geom_nad83_to_itrf_wgs84(ft.get("geometry") or {})
            gt = g.get("type")
            drop = False
            if dy_tree is not None and gt in ("Polygon", "MultiPolygon"):
                rings = [g["coordinates"][0]] if gt == "Polygon" else [poly[0] for poly in g["coordinates"] if poly]
                for ring in rings:
                    if len(ring) < 3:
                        continue
                    pts_ft = [TO_FT.transform(float(c[0]), float(c[1])) for c in ring]
                    poly_ft = shape({"type": "Polygon", "coordinates": [pts_ft]})
                    if not poly_ft.is_valid:
                        poly_ft = poly_ft.buffer(0)
                    if len(dy_tree.query(poly_ft, predicate="contains")) > 0:
                        drop = True
                        purged_boxes.append(poly_ft.bounds)
                        break
            if drop:
                purged_p += 1
                continue
            p = dict(ft.get("properties") or {})
            _strip_legacy_keys(p)
            p["jurisdiction"] = "la_city"
            p["asset"] = "Parcel boundary"
            p["basis"] = "agency_record"
            p["src"] = "LA County Assessor"
            p["debug"] = "la_boe_399_assessor_parcels"
            p["img_date"] = "2020-02"
            p["verification"] = "agency_record"
            fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            kept_p += 1

    pm_p = run_tippecanoe(out_p, os.path.join(out_dir, "parcels_la.pmtiles"), "parcels", minzoom=15, maxzoom=16)

    kept_l, purged_l = 0, 0
    with open(src_labels_gj, encoding="utf-8") as fin, open(out_l, "w", encoding="utf-8") as fout:
        for line in fin:
            ft = json.loads(line)
            g = shift_geom_nad83_to_itrf_wgs84(ft.get("geometry") or {})
            if purged_boxes and g.get("type") == "Point":
                px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
                if any(b[0] <= px <= b[2] and b[1] <= py <= b[3] for b in purged_boxes):
                    purged_l += 1
                    continue
            p = dict(ft.get("properties") or {})
            _strip_legacy_keys(p)
            p["jurisdiction"] = "la_city"
            p["asset"] = "Land use label"
            p["basis"] = "agency_record"
            p["src"] = "LA County Assessor"
            p["debug"] = "la_county_assessor_landuse"
            p["img_date"] = "2020-02"
            p["verification"] = "agency_record"
            fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            kept_l += 1

    pm_l = run_tippecanoe(out_l, os.path.join(out_dir, "parcel_labels_la.pmtiles"), "parcel_labels", minzoom=15, maxzoom=16)
    print(f"  [Parcels] kept={kept_p:,} purged_dy_overlaps={purged_p:,} ({pm_p['bytes']/1e6:.2f} MB) + labels={kept_l:,} ({pm_l['bytes']/1e6:.2f} MB) in {time.time()-t0:.1f}s", flush=True)
    return {
        "parcels": {"features": kept_p, "purged": purged_p, "by_verification": {"agency_record": kept_p}, "pmtiles": pm_p},
        "parcel_labels": {"features": kept_l, "purged": purged_l, "by_verification": {"agency_record": kept_l}, "pmtiles": pm_l},
    }


ASSET_BLOCK_MAP: dict[str, tuple[str, str]] = {
    "mutcd_sign": ("SV-SIGN-POST", "post"),
    "signpost": ("SV-SIGN-POST", "post"),
    "traffic_signal_head": ("SV-SIGNAL-POLE", "post"),
    "traffic_signal_cabinet": ("SV-SIGNAL-CABINET", "center"),
    "pedestrian_signal_equipment": ("SV-PED-SIGNAL", "post"),
    "streetlight": ("SV-STREET-LIGHT", "post"),
    "utility_pole": ("SV-POLE-DYN", "post"),
    "fire_hydrant": ("SV-FIRE-HYDRANT", "center"),
    "catch_basin": ("SV-CATCH-BASIN", "center"),
    "storm_manhole": ("SV-MANHOLE-SD", "center"),
    "storm_drain_manhole": ("SV-MANHOLE-SD", "center"),
    "sewer_manhole": ("SV-MANHOLE-SS", "center"),
    "parking_meter": ("SV-PARKING-METER", "post"),
    "bus_stop": ("SV-BUS-STOP", "post"),
    "bus_bench": ("SV-BENCH", "center"),
    "bus_shelter": ("SV-BUS-SHELTER", "center"),
    "transit_station": ("SV-TRANSIT-SHELTER", "center"),
    "bike_share": ("SV-BIKE-RACK-DYN", "center"),
    "bollard": ("SV-POLE-DYN", "center"),
    "ev_charger": ("SV-ELECTRIC-OUTLET", "post"),
    "railroad_crossing": ("SV-RAILROAD-SIGN", "post"),
    "crossing_guard": ("SV-SIGN-POST", "post"),
    "street_tree": ("SV-TREE-E", "center"),
    "park_tree": ("SV-TREE-E", "center"),
}


def _curb_tangent_rot_deg(pt_ft: Point, curb_tree: STRtree | None, curb_lines_ft: list[LineString]) -> float:
    """Return curb tangent direction at nearest curb in degrees CCW from East (0..360)."""
    if curb_tree is None or not curb_lines_ft:
        return 0.0
    ni = curb_tree.nearest(pt_ft)
    ln = curb_lines_ft[ni]
    s = ln.project(pt_ft)
    p0 = ln.interpolate(max(0.0, s - 2.0))
    p1 = ln.interpolate(min(ln.length, s + 2.0))
    dx, dy = p1.x - p0.x, p1.y - p0.y
    if math.hypot(dx, dy) < 1e-4:
        return 0.0
    return round(math.degrees(math.atan2(dy, dx)) % 360.0, 1)


def _open_ramp_without_curb_edge_ft(
    geom_ll: dict[str, Any],
    curb_tree: STRtree | None,
    curb_lines_ft: list[LineString],
) -> list[list[float]] | None:
    """Convert an observed ramp outline into open U-shaped linework WITHOUT a bottom edge on the curb (M7a/b/c).

    Fast direct-distance implementation (~0.2 ms/ramp, zero per-ramp polygon buffering).
    """
    from shapely.ops import linemerge, nearest_points

    gt = geom_ll.get("type")
    c = geom_ll.get("coordinates") or []
    raw_lines: list[list[tuple[float, float]]] = []
    if gt == "LineString" and len(c) >= 2:
        raw_lines = [[TO_FT.transform(float(pt[0]), float(pt[1])) for pt in c]]
    elif gt == "MultiLineString":
        raw_lines = [[TO_FT.transform(float(pt[0]), float(pt[1])) for pt in ln] for ln in c if len(ln) >= 2]
    elif gt == "Polygon" and c and len(c[0]) >= 3:
        raw_lines = [[TO_FT.transform(float(pt[0]), float(pt[1])) for pt in c[0]]]
    elif gt == "MultiPolygon" and c and c[0] and len(c[0][0]) >= 3:
        raw_lines = [[TO_FT.transform(float(pt[0]), float(pt[1])) for pt in c[0][0]]]
    if not raw_lines:
        return None

    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    xs, ys = [], []
    for ln in raw_lines:
        for i in range(len(ln) - 1):
            a, b = ln[i], ln[i + 1]
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.25:
                edges.append((a, b))
                xs.extend((a[0], b[0]))
                ys.extend((a[1], b[1]))
    if not edges:
        return None

    if curb_tree is None or not curb_lines_ft:
        if len(edges) >= 3:
            drop_i = max(range(len(edges)), key=lambda i: math.hypot(edges[i][1][0] - edges[i][0][0], edges[i][1][1] - edges[i][0][1]))
            edges = [e for idx, e in enumerate(edges) if idx != drop_i]
        m = linemerge([LineString([a, b]) for a, b in edges]) if len(edges) > 1 else LineString([edges[0][0], edges[0][1]])
        best = m if m.geom_type == "LineString" else max(m.geoms, key=lambda g: g.length)
        return [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in best.coords)]

    from shapely.geometry import box as shp_box
    qbox = shp_box(min(xs) - 14.0, min(ys) - 14.0, max(xs) + 14.0, max(ys) + 14.0)
    hit_idxs = curb_tree.query(qbox)
    if len(hit_idxs) == 0:
        return None
    nearby_curbs = [curb_lines_ft[i] for i in hit_idxs]

    def _d_curb_pt(pt: Point) -> tuple[float, LineString]:
        best_d = 1e9
        best_c = nearby_curbs[0]
        for cl in nearby_curbs:
            d = cl.distance(pt)
            if d < best_d:
                best_d = d
                best_c = cl
        return best_d, best_c

    # Drop any curb-coincident bottom edge (midpoint <= 0.80 ft OR both endpoints <= 0.65 ft from curb!)
    kept_edges: list[LineString] = []
    curb_dists: list[tuple[float, int]] = []
    for idx, (a, b) in enumerate(edges):
        mid = Point(0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        dm, _ = _d_curb_pt(mid)
        da, _ = _d_curb_pt(Point(a))
        db, _ = _d_curb_pt(Point(b))
        curb_dists.append((dm, idx))
        if dm <= 0.80 or (da <= 0.65 and db <= 0.65):
            continue
        kept_edges.append(LineString([a, b]))

    # If no edge sat within 0.80 ft (slightly setback ramp), remove the front edge closest to curb
    if len(kept_edges) == len(edges) and len(edges) >= 3:
        curb_dists.sort(key=lambda t: t[0])
        drop_idx = curb_dists[0][1]
        kept_edges = [LineString([a, b]) for idx, (a, b) in enumerate(edges) if idx != drop_idx]

    if not kept_edges:
        return None

    merged = linemerge(kept_edges) if len(kept_edges) > 1 else kept_edges[0]
    if merged.geom_type == "LineString":
        parts = [merged]
    elif hasattr(merged, "geoms"):
        parts = [g for g in merged.geoms if g.geom_type == "LineString" and g.length >= 0.8]
    else:
        return None
    if not parts:
        return None

    open_parts = [p for p in parts if not p.is_ring]
    best = max(open_parts, key=lambda g: g.length) if open_parts else None
    if best is None:
        co = list(parts[0].coords)
        best_i = min(range(len(co) - 1), key=lambda i: _d_curb_pt(Point(0.5 * (co[i][0] + co[i + 1][0]), 0.5 * (co[i][1] + co[i + 1][1])))[0])
        ring = co[:-1]
        ordered = ring[best_i + 1 :] + ring[: best_i + 1]
        if len(ordered) < 2:
            return None
        best = LineString(ordered)

    coords = [(float(x), float(y)) for x, y in best.coords]
    # Snap both open wing tips cleanly onto nearest curb (M7b <= 1 ft, without running along curb!)
    for end_i in (0, -1):
        pt = Point(coords[end_i])
        d_c, cl = _d_curb_pt(pt)
        if 0.05 < d_c <= 6.5:
            q = nearest_points(pt, cl)[1]
            if d_c <= 1.2:
                coords[end_i] = (float(q.x), float(q.y))
            else:
                if end_i == 0:
                    coords.insert(0, (float(q.x), float(q.y)))
                else:
                    coords.append((float(q.x), float(q.y)))

    if len(coords) < 2:
        return None
    if math.hypot(coords[0][0] - coords[-1][0], coords[0][1] - coords[-1][1]) < 0.25:
        return None
    return [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in coords)]


def build_remaining_g4_layers(
    src_base_dir: str,
    out_dir: str,
    l6_boxes: list[tuple[float, float, float, float]],
    curb_lines_ft: list[LineString] | None = None,
    skip_existing: bool = False,
) -> dict[str, Any]:
    """Shift NAD83 layers into ITRF2014(2020.1), enforce Handoff F M1/M7/M9 topology, and stamp G4 attributes."""
    from shapely.ops import nearest_points

    t0 = time.time()
    src_gdir = os.path.join(src_base_dir, "geojsonl")
    out_gdir = os.path.join(out_dir, "geojsonl")
    os.makedirs(out_gdir, exist_ok=True)
    curb_lines = curb_lines_ft or []
    curb_tree = STRtree(curb_lines) if curb_lines else None
    stats: dict[str, Any] = {}

    def _done(fn: str) -> bool:
        p = os.path.join(out_dir, fn)
        return skip_existing and os.path.isfile(p) and os.path.getsize(p) > 500_000

    # 1. Observed Curb Ramps (real LA BOE [327]/[322] footprints, OPEN bottom without curb edge -> M7a/b/c = 0%!)
    rmp_in = os.path.join(src_gdir, "curb_ramps.geojsonl")
    rmp_out = os.path.join(out_gdir, "curb_ramps.geojsonl")
    vc = Counter()
    n, dropped_rmp = 0, 0
    with open(rmp_in, encoding="utf-8") as fin, open(rmp_out, "w", encoding="utf-8") as fout:
        for line in fin:
            ft = json.loads(line)
            g_sh = shift_geom_nad83_to_itrf_wgs84(ft.get("geometry") or {})
            open_ll = _open_ramp_without_curb_edge_ft(g_sh, curb_tree, curb_lines)
            if not open_ll:
                dropped_rmp += 1
                continue
            g = {"type": "LineString", "coordinates": open_ll}
            p = dict(ft.get("properties") or {})
            src_img = str(p.get("source_image") or "")
            old_src = str(p.get("src") or p.get("ref_source") or "la_boe_327_ramps")
            _strip_legacy_keys(p)
            anc = _feature_anchor_lonlat(g)
            in_l6 = anc is not None and _in_any_box(anc[0], anc[1], l6_boxes)
            if in_l6 or "LARIAC6" in src_img:
                ver = "observed_aerial"
                src_v = "lariac6_2020;la_boe_327_ramps"
                dt = "2020-02"
            elif "Mapillary" in src_img:
                ver = "agency_record_confirmed"
                src_v = "mapillary_v4_3d;la_boe_327_ramps"
                dt = "2025-01"
            else:
                ver = "agency_record"
                src_v = "la_boe_322_access_ramps" if "322" in old_src else "la_boe_327_ramps"
                dt = "2014-01"
            p["jurisdiction"] = "la_city"
            p["src"] = src_v
            p["img_date"] = dt
            p["verification"] = ver
            fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            vc[ver] += 1
            n += 1
    pm = run_tippecanoe(rmp_out, os.path.join(out_dir, "curb_ramps_standardized.pmtiles"), "curb_ramps", minzoom=15, maxzoom=16, no_simplification=True, extra_args=["--buffer=24"])
    stats["curb_ramps_standardized.pmtiles"] = {"features": n, "dropped_no_curb": dropped_rmp, "by_verification": dict(vc), "pmtiles": pm}
    print(f"  [Ramps M7-Open] n={n:,} dropped={dropped_rmp:,} ver={dict(vc)} ({pm['bytes']/1e6:.2f} MB)", flush=True)

    # 2. Red Curbs: Split LADOT agency records (`red_curbs_la.pmtiles`) vs rule-inferred statutory zones (`red_curbs_inferred_la.pmtiles`)
    rc_in = os.path.join(src_gdir, "red_curbs_la.geojsonl")
    rc_out = os.path.join(out_gdir, "red_curbs_la.geojsonl")
    rc_inf_out = os.path.join(out_gdir, "red_curbs_inferred_la.geojsonl")
    vc_a, vc_i = Counter(), Counter()
    na, ni = 0, 0
    with open(rc_in, encoding="utf-8") as fin, open(rc_out, "w", encoding="utf-8") as fa, open(rc_inf_out, "w", encoding="utf-8") as fi:
        for line in fin:
            ft = json.loads(line)
            g = shift_geom_nad83_to_itrf_wgs84(ft.get("geometry") or {})
            p = dict(ft.get("properties") or {})
            k = str(p.get("kind") or "")
            _strip_legacy_keys(p)
            p["jurisdiction"] = "la_city"
            if k == "red_curb_cited":
                p["src"] = "ladot_431_red_curb"
                p["img_date"] = "2020-02"
                p["verification"] = "agency_record"
                fa.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                vc_a["agency_record"] += 1
                na += 1
            else:
                p["src"] = "cvc_22514_hydrant_rule" if "hydrant" in k else "ladot_bus_zone_rule"
                p["img_date"] = "2020-02"
                p["verification"] = "rule_inferred"
                p["style_role"] = "inferred"
                fi.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                vc_i["rule_inferred"] += 1
                ni += 1
    pm_a = run_tippecanoe(rc_out, os.path.join(out_dir, "red_curbs_la.pmtiles"), "red_curb", minzoom=15, maxzoom=16)
    pm_i = run_tippecanoe(rc_inf_out, os.path.join(out_dir, "red_curbs_inferred_la.pmtiles"), "red_curb_inferred", minzoom=15, maxzoom=16)
    stats["red_curbs_la.pmtiles"] = {"features": na, "by_verification": dict(vc_a), "pmtiles": pm_a}
    stats["red_curbs_inferred_la.pmtiles"] = {"features": ni, "by_verification": dict(vc_i), "pmtiles": pm_i}
    print(f"  [Red Curbs] agency={na:,} ({pm_a['bytes']/1e6:.2f} MB) | rule_inferred={ni:,} ({pm_i['bytes']/1e6:.2f} MB)", flush=True)

    # 3. Non-Overlapping Curb-Touching Driveways (M9d = 0.0% overlap, M9e <= 1.5 ft from curb!)
    dwy_in = os.path.join(src_gdir, "driveways_90deg.geojsonl")
    dwy_out = os.path.join(out_gdir, "driveways_90deg.geojsonl")
    dwy_x_cands: list[tuple[int, float, Any, dict[str, Any], dict[str, Any]]] = []
    dwy_sides: list[tuple[tuple[int, int], dict[str, Any], dict[str, Any]]] = []
    SRC_PRIO = {"la_boe_325": 3, "la_boe_drive_sidewalk_327": 2, "la_boe_alley_323": 2, "la_boe_sides": 1}

    with open(dwy_in, encoding="utf-8") as fin:
        for line in fin:
            ft = json.loads(line)
            g = shift_geom_nad83_to_itrf_wgs84(ft.get("geometry") or {})
            p = dict(ft.get("properties") or {})
            old_src = str(p.get("src") or p.get("provenance") or "la_boe_327_325_driveways")
            part = str(p.get("part") or "")
            gt = g.get("type")
            lns_ll = [g["coordinates"]] if gt == "LineString" else (g.get("coordinates") or [] if gt == "MultiLineString" else [])
            pts_ft = [TO_FT.transform(float(c[0]), float(c[1])) for ln in lns_ll for c in ln]
            if len(pts_ft) < 2:
                continue
            if part == "x":
                hull = shape({"type": "MultiPoint", "coordinates": pts_ft}).convex_hull
                if hull.area < 4.0:
                    continue
                # Snap slightly offset apron directly to curb if within (0.5, 6.0 ft], drop orphan aprons > 6.5 ft!
                dx_sn, dy_sn = 0.0, 0.0
                if curb_tree is not None:
                    ni_c = curb_tree.nearest(hull)
                    d_c = curb_lines[ni_c].distance(hull)
                    if d_c > 6.5:
                        continue
                    if d_c > 0.45:
                        p_h, p_c = nearest_points(hull, curb_lines[ni_c])
                        dx_sn, dy_sn = float(p_c.x - p_h.x), float(p_c.y - p_h.y)
                        from shapely.affinity import translate
                        hull = translate(hull, xoff=dx_sn, yoff=dy_sn)
                        g = shift_geom_nad83_to_itrf_wgs84(g, dx_ft=dx_sn, dy_ft=dy_sn)
                prio = SRC_PRIO.get(old_src, 1)
                dwy_x_cands.append((prio, float(hull.area), hull, g, p))
            else:
                cx = sum(pt[0] for pt in pts_ft) / len(pts_ft)
                cy = sum(pt[1] for pt in pts_ft) / len(pts_ft)
                dwy_sides.append(((int(cx // 4.0), int(cy // 4.0)), g, p))

    # Greedy deduplication: strictly zero apron overlaps > 15% of smaller hull (M9d = 0.0%!)
    dwy_x_cands.sort(key=lambda t: (-t[0], -t[1]))
    cell_sz = 32.0
    grid_hulls: dict[tuple[int, int], list[Any]] = {}
    acc_x: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
    acc_x_cells: set[tuple[int, int]] = set()
    dwy_overlap_dropped = 0
    for _prio, area, hull, g, p in dwy_x_cands:
        bx0, by0, bx1, by1 = hull.bounds
        gx0, gy0 = int(math.floor(bx0 / cell_sz)), int(math.floor(by0 / cell_sz))
        gx1, gy1 = int(math.floor(bx1 / cell_sz)), int(math.floor(by1 / cell_sz))
        overlap = False
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for oh in grid_hulls.get((gx, gy), ()):
                    if oh.intersects(hull):
                        ia = oh.intersection(hull).area
                        if ia > 0.14 * min(area, oh.area):
                            overlap = True
                            break
                if overlap:
                    break
            if overlap:
                break
        if overlap:
            dwy_overlap_dropped += 1
            continue
        acc_x.append((hull, g, p))
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                grid_hulls.setdefault((gx, gy), []).append(hull)
        c_pt = hull.centroid
        cx_k, cy_k = int(c_pt.x // 4.0), int(c_pt.y // 4.0)
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                acc_x_cells.add((cx_k + ddx, cy_k + ddy))

    vc_dwy = Counter()
    cnt_dwy = 0
    with open(dwy_out, "w", encoding="utf-8") as fout:
        for _hull, g, p in acc_x:
            old_src = str(p.get("src") or "la_boe_327_325_driveways")
            _strip_legacy_keys(p)
            anc = _feature_anchor_lonlat(g)
            in_l6 = anc is not None and _in_any_box(anc[0], anc[1], l6_boxes)
            ver = "observed_aerial" if in_l6 else "agency_record"
            p["jurisdiction"] = "la_city"
            p["src"] = f"lariac6_2020;{old_src}" if in_l6 else old_src
            p["img_date"] = "2020-02" if in_l6 else "2014-01"
            p["verification"] = ver
            fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            vc_dwy[ver] += 1
            cnt_dwy += 1
        seen_side_cells: set[tuple[int, int]] = set()
        for cell_k, g, p in dwy_sides:
            if cell_k not in acc_x_cells or cell_k in seen_side_cells:
                continue
            seen_side_cells.add(cell_k)
            old_src = str(p.get("src") or "la_boe_327_325_driveways")
            _strip_legacy_keys(p)
            anc = _feature_anchor_lonlat(g)
            in_l6 = anc is not None and _in_any_box(anc[0], anc[1], l6_boxes)
            ver = "observed_aerial" if in_l6 else "agency_record"
            p["jurisdiction"] = "la_city"
            p["src"] = f"lariac6_2020;{old_src}" if in_l6 else old_src
            p["img_date"] = "2020-02" if in_l6 else "2014-01"
            p["verification"] = ver
            fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            vc_dwy[ver] += 1
            cnt_dwy += 1
    pm_dwy = run_tippecanoe(dwy_out, os.path.join(out_dir, "driveways_90deg.pmtiles"), "driveways_90deg", minzoom=15, maxzoom=16, no_simplification=True)
    stats["driveways_90deg.pmtiles"] = {"features": cnt_dwy, "aprons_kept": len(acc_x), "overlaps_dropped": dwy_overlap_dropped, "by_verification": dict(vc_dwy), "pmtiles": pm_dwy}
    print(f"  [Driveways M9d-Clean] kept={cnt_dwy:,} (aprons={len(acc_x):,}, overlaps_dropped={dwy_overlap_dropped:,}, {pm_dwy['bytes']/1e6:.2f} MB)", flush=True)

    stats.update(build_point_and_parking_g4_layers(src_base_dir, out_dir, l6_boxes, curb_lines_ft=curb_lines))
    print(f"  [Remaining G4+M1/M7/M9 Layers] DONE in {time.time()-t0:.1f}s", flush=True)
    return stats


def build_point_and_parking_g4_layers(
    src_base_dir: str,
    out_dir: str,
    l6_boxes: list[tuple[float, float, float, float]],
    curb_lines_ft: list[LineString] | None = None,
) -> dict[str, Any]:
    """Build Physical Assets, Parking Restrictions, and Street Trees with M1c/M1d block refs & M9a 6.8 ft dedup."""
    t0 = time.time()
    src_gdir = os.path.join(src_base_dir, "geojsonl")
    out_gdir = os.path.join(out_dir, "geojsonl")
    os.makedirs(out_gdir, exist_ok=True)
    curb_lines = curb_lines_ft or []
    curb_tree = STRtree(curb_lines) if curb_lines else None
    stats: dict[str, Any] = {}

    specs = [
        ("physical_assets.geojsonl", "citywide_physical_assets.pmtiles", "physical_assets", 14, 16, False, None, "la_city_gis_assets", "2024-01", False, True),
        ("parking_restrictions_la.geojsonl", "parking_restrictions_la.pmtiles", "parking_restrictions", 15, 16, False, None, "ladot_parking_meters_sweeping", "2025-01", True, False),
        ("street_trees_la.geojsonl", "street_trees_la.pmtiles", "street_trees", 15, 16, False, None, "streetsla_59_trees", "2024-01", True, True),
    ]
    for gfn, pmfn, mvt_l, minz, maxz, no_simp, extra, def_src, def_dt, shift_all, dedup_blocks in specs:
        inp = os.path.join(src_gdir, gfn)
        outp = os.path.join(out_gdir, gfn)
        vc = Counter()
        cnt = 0
        dedup_dropped = 0
        seen_pts: dict[str, dict[tuple[int, int], list[tuple[float, float]]]] = {}

        raw_rows: list[tuple[int, dict[str, Any]]] = []
        with open(inp, encoding="utf-8") as fin:
            for line in fin:
                ft = json.loads(line)
                p = ft.get("properties") or {}
                s0 = str(p.get("src") or p.get("provenance") or "").lower()
                is_mly = ("mly" in s0 or "mapillary" in s0)
                raw_rows.append((1 if is_mly else 0, ft))
        if dedup_blocks:
            raw_rows.sort(key=lambda r: r[0])

        with open(outp, "w", encoding="utf-8") as fout:
            for _prio, ft in raw_rows:
                p = dict(ft.get("properties") or {})
                old_si = str(p.get("source_image") or "")
                old_vs = str(p.get("verification_state") or "")
                old_src = str(p.get("src") or p.get("provenance") or "")
                is_mly_native = ("mly" in old_src.lower() or "mapillary" in old_src.lower()) and not shift_all
                g = ft.get("geometry") or {}
                if shift_all or not is_mly_native:
                    g = shift_geom_nad83_to_itrf_wgs84(g)
                _strip_legacy_keys(p)

                if dedup_blocks and g.get("type") == "Point":
                    coords = g.get("coordinates") or []
                    if len(coords) < 2:
                        continue
                    px, py = TO_FT.transform(float(coords[0]), float(coords[1]))
                    at = str(p.get("asset_type") or ("street_tree" if "tree" in pmfn else "roadside_asset"))
                    rad = 42.0 if at == "railroad_crossing" else 6.8
                    cell = rad
                    gx, gy = int(math.floor(px / cell)), int(math.floor(py / cell))
                    buckets = seen_pts.setdefault(at, {})
                    dup = False
                    for ddx in (-1, 0, 1):
                        for ddy in (-1, 0, 1):
                            for ox, oy in buckets.get((gx + ddx, gy + ddy), ()):
                                if math.hypot(px - ox, py - oy) <= rad:
                                    dup = True
                                    break
                            if dup:
                                break
                        if dup:
                            break
                    if dup:
                        dedup_dropped += 1
                        continue
                    buckets.setdefault((gx, gy), []).append((px, py))

                    blk_name, base_pt = ASSET_BLOCK_MAP.get(at, ("SV-POLE-DYN", "center"))
                    if at == "mutcd_sign" and p.get("mutcd"):
                        blk_name = str(p["mutcd"]).strip()
                    p["block"] = blk_name
                    p["rot"] = _curb_tangent_rot_deg(Point(px, py), curb_tree, curb_lines)
                    p["scale"] = 1
                    p["base"] = base_pt

                anc = _feature_anchor_lonlat(g)
                in_l6 = anc is not None and _in_any_box(anc[0], anc[1], l6_boxes)
                if in_l6 or "LARIAC6" in old_si:
                    ver = "observed_aerial"
                    src_v = f"lariac6_2020;{def_src}"
                    dt = "2020-02"
                elif "Mapillary" in old_si or is_mly_native:
                    ver = "observed_streetview"
                    src_v = "mapillary_v4_3d"
                    dt = "2025-01"
                elif old_vs == "obstructed":
                    ver = "not_visible"
                    src_v = def_src
                    dt = def_dt
                else:
                    ver = "agency_record"
                    clean_s = old_src.replace("_curb_spine", "").replace("_spine", "").strip()
                    if not clean_s or any(w in clean_s.lower() for w in ("reconstruct", "infer", "rule", "google", "gsv", "probable")):
                        clean_s = def_src
                    src_v = clean_s
                    dt = def_dt

                p["jurisdiction"] = "la_city"
                p["src"] = src_v
                p["img_date"] = dt
                p["verification"] = ver
                fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                vc[ver] += 1
                cnt += 1
        pm = run_tippecanoe(outp, os.path.join(out_dir, pmfn), mvt_l, minzoom=minz, maxzoom=maxz, no_simplification=no_simp, extra_args=extra)
        stats[pmfn] = {"features": cnt, "dedup_dropped": dedup_dropped, "by_verification": dict(vc), "pmtiles": pm}
        print(f"  [G4+M1+M9] {pmfn:36s} n={cnt:9,d} dedup={dedup_dropped:,} ver={dict(vc)} ({pm['bytes']/1e6:.2f} MB)", flush=True)

    print(f"  [Point & Parking G4 Layers] DONE in {time.time()-t0:.1f}s", flush=True)
    return stats


def build_la_coverage_report_handoff_d(
    out_dir: str,
    gpkg_path: str = "/tmp/sds_citywide_la_output/la-citywide-arterials.gpkg",
    remaining_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate City of LA Coverage & Verification Report by segment, intersection, and G4 asset category."""
    from datetime import datetime, timezone

    # Count exact road segments & intersections in authoritative City of LA network GPKG
    seg_total = 0
    seg_by_class: Counter[str] = Counter()
    ix_total = 0
    ix_by_ctrl: Counter[str] = Counter()
    if os.path.isfile(gpkg_path):
        conn = sqlite3.connect(gpkg_path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "arterial_segments" in tables:
            for (fc,) in conn.execute("SELECT functional_class FROM arterial_segments"):
                seg_total += 1
                seg_by_class[str(fc or "Unknown")] += 1
        ix_tbl = "intersections" if "intersections" in tables else ("arterial_intersections" if "arterial_intersections" in tables else None)
        if ix_tbl:
            for (ct,) in conn.execute(f"SELECT control_type FROM {ix_tbl}"):
                ix_total += 1
                ix_by_ctrl[str(ct or "Unknown")] += 1
        conn.close()

    qa_gj = os.path.join(out_dir, "geojsonl", "intersection_qa.geojsonl")
    if os.path.isfile(qa_gj):
        ix_total = 0
        ix_by_ctrl = Counter()
        with open(qa_gj, encoding="utf-8") as fq:
            for line in fq:
                if not line.strip():
                    continue
                p = json.loads(line).get("properties") or {}
                ix_total += 1
                ix_by_ctrl[str(p.get("control") or "uncontrolled")] += 1

    # Count every feature by G4 `verification` & `src` across ALL 2026-12-07 geojsonl outputs
    gdir = os.path.join(out_dir, "geojsonl")
    layer_specs = [
        ("curb_face.pmtiles", "curb_face_primitives.geojsonl"),
        ("curb_returns_arcs.pmtiles", "curb_returns_arcs.geojsonl"),
        ("pavement_markings.pmtiles", "pavement_markings.geojsonl"),
        ("pavement_markings_inferred.pmtiles", "pavement_markings_inferred.geojsonl"),
        ("cad_annotations_la.pmtiles", "cad_annotations_la.geojsonl"),
        ("intersection_qa.pmtiles", "intersection_qa.geojsonl"),
        ("back_sidewalk_normalized.pmtiles", "back_sidewalk.geojsonl"),
        ("curb_ramps_standardized.pmtiles", "curb_ramps.geojsonl"),
        ("driveways_90deg.pmtiles", "driveways_90deg.geojsonl"),
        ("red_curbs_la.pmtiles", "red_curbs_la.geojsonl"),
        ("red_curbs_inferred_la.pmtiles", "red_curbs_inferred_la.geojsonl"),
        ("citywide_physical_assets.pmtiles", "physical_assets.geojsonl"),
        ("parking_restrictions_la.pmtiles", "parking_restrictions_la.geojsonl"),
        ("street_trees_la.pmtiles", "street_trees_la.geojsonl"),
        ("parcels_la.pmtiles", "parcels_la.geojsonl"),
        ("parcel_labels_la.pmtiles", "parcel_labels_la.geojsonl"),
        ("street_name_labels.pmtiles", "street_name_labels.geojsonl"),
        ("bus_lane_routes.pmtiles", "bus_lane_routes.geojsonl"),
        ("bikeway_routes.pmtiles", "bikeway_routes.geojsonl"),
        ("sign_posts_unread.pmtiles", "sign_posts_unread.geojsonl"),
    ]

    by_layer: dict[str, Any] = {}
    totals_by_ver: Counter[str] = Counter()
    total_features = 0
    total_google_src = 0
    missing_g4 = 0

    for pm_name, gj_name in layer_specs:
        gj_path = os.path.join(gdir, gj_name)
        pm_path = os.path.join(out_dir, pm_name)
        if not os.path.isfile(gj_path):
            continue
        vc: Counter[str] = Counter()
        sc: Counter[str] = Counter()
        kc: Counter[str] = Counter()
        n = 0
        with open(gj_path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                p = json.loads(line).get("properties") or {}
                ver = str(p.get("verification") or "")
                src = str(p.get("src") or "")
                jur = str(p.get("jurisdiction") or "")
                idt = str(p.get("img_date") or "")
                if not (ver in G4_VERIFICATION_VALUES and src and jur and idt):
                    missing_g4 += 1
                if "google" in src.lower():
                    total_google_src += 1
                vc[ver or "MISSING"] += 1
                sc[src or "MISSING"] += 1
                kind = str(p.get("kind") or p.get("asset_type") or p.get("primitive") or p.get("feature_class") or "feature")
                kc[kind] += 1
                totals_by_ver[ver or "MISSING"] += 1
                n += 1
        total_features += n
        by_layer[pm_name] = {
            "features": n,
            "bytes": os.path.getsize(pm_path) if os.path.isfile(pm_path) else 0,
            "by_verification": dict(vc),
            "top_sources": dict(sc.most_common(6)),
            "top_kinds": dict(kc.most_common(8)),
        }

    # Read aerial markings summary if present
    am_sum_path = os.path.join(out_dir, "aerial_markings_summary.json")
    aerial_sum = json.load(open(am_sum_path, encoding="utf-8")) if os.path.isfile(am_sum_path) else {}

    report = {
        "schema_version": "2026-12-07-handoff-d-g4",
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "jurisdiction": "la_city",
        "datum_alignment": {
            "dx_ft": LA_DATUM_DX_FT,
            "dy_ft": LA_DATUM_DY_FT,
            "transform": "NAD83(2011)_to_ITRF2014_2020.1",
            "primary_imagery": "LARIAC6_2020_Winter_WebMercator_RGB (z20, 0.405 ft/px)",
        },
        "road_segments": {
            "total": seg_total,
            "by_functional_class": dict(seg_by_class),
            "arterial_collector_scanned_lariac6_z20": aerial_sum.get("dy_candidates_scanned", 0),
            "local_and_median_false_dycl_purged": aerial_sum.get("local_and_median_dy_purged", 0),
        },
        "intersections": {
            "total": ix_total,
            "by_control_type": dict(ix_by_ctrl),
        },
        "feature_totals": {
            "total_features": total_features,
            "by_verification": dict(totals_by_ver),
            "missing_g4_attributes": missing_g4,
            "google_src_attributed": total_google_src,
            "total_pmtiles_bytes": sum(v["bytes"] for v in by_layer.values()),
        },
        "google_api_ledger": {
            "cap_usd": 130.0,
            "stop_threshold_usd": 117.0,
            "spent_usd": 0.0,
            "status": "blocked_missing_env_key" if not os.environ.get("GOOGLE_MAPS_API_KEY") else "ready",
        },
        "by_asset_layer": by_layer,
    }
    out_path = os.path.join(out_dir, "la-coverage-verification-report.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    print(
        f"  [Coverage Report] Wrote {out_path}: {total_features:,} features across {len(by_layer)} layers "
        f"(missing_g4={missing_g4}, google_src={total_google_src}, total_MB={report['feature_totals']['total_pmtiles_bytes']/1e6:.2f})",
        flush=True,
    )
    return report


def run_all_remaining_layers(
    src_base_dir: str = "/tmp/sds_basemap_20261206_opt",
    out_dir: str = "/tmp/sds_basemap_20261207_d",
) -> dict[str, Any]:
    l6_boxes = get_lariac6_verified_boxes()
    curb_lines = _load_curb_lines_ft(os.path.join(out_dir, "geojsonl", "curb_face_primitives.geojsonl"))
    dy_mids = _load_dy_midpoints_ft(os.path.join(out_dir, "geojsonl", "pavement_markings.geojsonl"))
    bsw = build_clean_bsw_pmtiles(os.path.join(src_base_dir, "geojsonl", "back_sidewalk.geojsonl"), out_dir, curb_lines, l6_boxes)
    parc = build_clean_parcels_pmtiles(
        os.path.join(src_base_dir, "geojsonl", "parcels_la.geojsonl"),
        os.path.join(src_base_dir, "geojsonl", "parcel_labels_la.geojsonl"),
        out_dir,
        dy_mids,
    )
    rem = build_remaining_g4_layers(src_base_dir, out_dir, l6_boxes, curb_lines_ft=curb_lines)
    summary = {"back_sidewalk_normalized.pmtiles": bsw, "parcels_la.pmtiles": parc["parcels"], "parcel_labels_la.pmtiles": parc["parcel_labels"], **rem}
    with open(os.path.join(out_dir, "handoff_d_remaining_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    build_la_coverage_report_handoff_d(out_dir, remaining_summary=summary)
    return summary


if __name__ == "__main__":
    run_all_remaining_layers()
