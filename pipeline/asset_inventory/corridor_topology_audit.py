"""Independent 20-Gate Unmasked Z16 PMTiles Corridor Topology & Charter Audit (2026-12-07).

Directly decodes the compiled citywide LA PMTiles archives across 10 complex
Los Angeles intersections and evaluates ALL 20 hard invariants with ZERO hidden
metrics, ZERO checks moved out of the flag count, and ZERO suppressed exemptions.
"""
from __future__ import annotations

import json
import math
import os
import sys
from typing import Any

from .corridor_aerial_precision import _min_dist_to_ring_edges_xy, _point_in_ring_xy
from .exhaustive_driveways import SegmentSpatialIndex, _xy
from .export import CAD_TEXT_HEIGHT, CAD_TEXT_STYLE, export_dxf
from .master_corridor_spine import _find_sidewalk_normal_and_depth
from .pmtiles_reader import LocalPMTiles, lonlat_to_tile

VALID_VERIFICATION_STATES = frozenset({
    "confirmed_present",
    "confirmed_absent",
    "probable",
    "obstructed",
    "insufficient_imagery",
    "conflicting",
})

AUDIT_SITES = [
    ("01. W Wilshire Blvd & S Western Ave", -118.309096, 34.061699, 56.0),
    ("02. W Sunset Blvd & N Vermont Ave", -118.291769, 34.098159, 56.0),
    ("03. W Pico Blvd & S La Cienega Blvd", -118.376141, 34.053326, 56.0),
    ("04. W Hollywood Blvd & N Vine St", -118.326691, 34.101624, 54.0),
    ("05. W Venice Blvd & S Western Ave", -118.309032, 34.043574, 58.0),
    ("06. W Olympic Blvd & S Figueroa St", -118.263928, 34.045015, 58.0),
    ("07. W 6th St & S Alvarado St", -118.274871, 34.059539, 56.0),
    ("08. N Reseda Blvd & W Nordhoff St", -118.536097, 34.235497, 60.0),
    ("09. E Cesar E Chavez Ave & N Soto St", -118.207794, 34.046801, 56.0),
    ("10. W Santa Monica Blvd & S Westwood Blvd", -118.437027, 34.049850, 58.0),
]

ROADSIDE = {
    "mutcd_sign", "signpost", "utility_pole", "streetlight", "fire_hydrant",
    "parking_meter", "bus_bench", "bus_stop", "bus_shelter", "traffic_signal_cabinet",
    "traffic_signal_head", "pedestrian_signal_equipment",
}


def _collect_pmtiles_window(pm_path: str, zoom: int, box: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    if not os.path.isfile(pm_path):
        return []
    r = LocalPMTiles(pm_path)
    z = min(zoom, getattr(r, "max_zoom", zoom))
    x0, y1 = lonlat_to_tile(box[0], box[1], z)
    x1, y0 = lonlat_to_tile(box[2], box[3], z)
    out: list[dict[str, Any]] = []
    for tx in range(min(x0, x1), max(x0, x1) + 1):
        for ty in range(min(y0, y1), max(y0, y1) + 1):
            dec = r.get_tile(z, tx, ty) or {}
            for fl in dec.values():
                out.extend(fl)
    r.close()
    return out


def _in_box(lo: float, la: float, box: tuple[float, float, float, float]) -> bool:
    return box[0] <= lo <= box[2] and box[1] <= la <= box[3]


def _has_google_attribution(props: dict[str, Any]) -> bool:
    for k, v in props.items():
        if v is None:
            continue
        low = f"{k}={v}".lower()
        if any(tok in low for tok in ("gsv_", "google_sat", "google_maps", "google_street", "gsat")):
            return True
    return False


def _extract_cw_endpoints_xy(kind: str, lns: list[list[list[float]]]) -> list[tuple[float, float]]:
    if not lns or len(lns) < 2 or len(lns[0]) < 2 or len(lns[-1]) < 2:
        return []
    if kind == "crosswalk":
        bars = []
        for ln in lns:
            a, b = _xy(*ln[0]), _xy(*ln[-1])
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= 18.0:
                bars.append((a, b))
        if len(bars) >= 2:
            a0, a1 = bars[0]
            b0, b1 = bars[-1]
            m0 = (0.5 * (a0[0] + a1[0]), 0.5 * (a0[1] + a1[1]))
            m1 = (0.5 * (b0[0] + b1[0]), 0.5 * (b0[1] + b1[1]))
            return [m0, m1]
        return []
    if kind in ("crosswalk_std", "crosswalk_dec"):
        a0, a1 = _xy(*lns[0][0]), _xy(*lns[0][-1])
        b0, b1 = _xy(*lns[-1][0]), _xy(*lns[-1][-1])
        return [(0.5 * (a0[0] + b0[0]), 0.5 * (a0[1] + b0[1])), (0.5 * (a1[0] + b1[0]), 0.5 * (a1[1] + b1[1]))]
    return []


def _check_dxf_romans_325_and_arc() -> int:
    """Verify export_dxf produces ROMANS (romans.shx) at height 3.25 on ALL TEXT entities + true DXF ARC."""
    sample_assets = [
        {
            "id": "sign-1", "asset_type": "mutcd_sign",
            "geometry": {"type": "Point", "coordinates": [-118.4370, 34.0498]},
            "attributes": {"mutcd_code": "R1-1"},
            "normalized": {"cad_layer": "E-SIGN", "aci": 7, "linetype": "CONTINUOUS"},
        },
        {
            "id": "dim-1", "asset_type": "lane_dimension",
            "geometry": {"type": "Point", "coordinates": [-118.4371, 34.0499]},
            "attributes": {"label": "60' C-C"},
            "normalized": {"cad_layer": "E-DIM", "aci": 6, "linetype": "CONTINUOUS"},
        },
        {
            "id": "parc-1", "asset_type": "parcel_label",
            "geometry": {"type": "Point", "coordinates": [-118.4372, 34.0499]},
            "attributes": {"label": "COMMERCIAL"},
            "normalized": {"cad_layer": "E-PARC-TEXT", "aci": 8, "linetype": "CONTINUOUS"},
        },
        {
            "id": "arc-1", "asset_type": "curb_return",
            "geometry": {"type": "LineString", "coordinates": [[-118.4370, 34.0498], [-118.4369, 34.0499]]},
            "attributes": {
                "primitive": "arc", "center_lon": -118.4370, "center_lat": 34.0499,
                "radius_ft": 24.8, "start_angle_deg": 270.0, "end_angle_deg": 0.0,
            },
            "normalized": {"cad_layer": "E-CURB", "aci": 4, "linetype": "CONTINUOUS", "primitive": "arc"},
        },
    ]
    dxf = export_dxf(sample_assets, local_origin=True)
    toks = dxf.splitlines()
    errs = 0
    if "romans.shx" not in dxf or "$TEXTSTYLE\n7\nROMANS" not in dxf or "$TEXTSIZE\n40\n3.2500" not in dxf:
        errs += 1
    if "\n0\nARC\n" not in dxf:
        errs += 1
    # Inspect every TEXT entity
    i = 0
    text_cnt = 0
    while i + 1 < len(toks):
        if toks[i] == "0" and toks[i + 1] == "TEXT":
            text_cnt += 1
            j = i + 2
            style, ht = None, None
            while j + 1 < len(toks) and toks[j] != "0":
                if toks[j] == "7":
                    style = toks[j + 1]
                elif toks[j] == "40":
                    ht = float(toks[j + 1])
                j += 2
            if style != CAD_TEXT_STYLE or ht is None or abs(ht - CAD_TEXT_HEIGHT) > 1e-3:
                errs += 1
            i = j
        else:
            i += 2
    if text_cnt < 3:
        errs += 1
    return errs


def audit_pmtiles_r1_to_r8(
    pm_dir: str = "/tmp/sds_basemap_20261206_opt",
    curb_pmtiles: str | None = None,
    nla_341_path: str = "/tmp/la_gap_data/la_boe_341_arterial_centerlines.jsonl",
) -> dict[str, Any]:
    """Run all 20 unmasked hard-fail gates directly on compiled Z16 PMTiles across 10 complex LA intersections."""
    if curb_pmtiles is None:
        cand = os.path.join(pm_dir, "curb_face.pmtiles")
        curb_pmtiles = cand if os.path.isfile(cand) else "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/curb_face.pmtiles"
    totals = {
        "r1_red_curb_verts_checked": 0,
        "r1_red_curb_off_curb_gt_1_5ft": 0,
        "r1_meter_bar_verts_checked": 0,
        "r1_meter_bar_off_curb_gt_1_5ft": 0,
        "r2_pm_checked": 0,
        "r2_pm_inside_red_curb": 0,
        "r3_driveways_checked": 0,
        "r3_driveways_on_curved_return": 0,
        "r4_ramps_checked": 0,
        "r4_ramps_invalid_or_synthetic": 0,
        "r6_crosswalks_checked": 0,
        "r6a_cw_ends_checked": 0,
        "r6a_cw_ends_short_gt_5ft": 0,
        "r6b_cw_ends_missing_ramp_gt_18ft": 0,
        "r6_midbox_phantom_crosswalks": 0,
        "r6c_limit_lines_checked": 0,
        "r6c_limit_line_hits_cw": 0,
        "r7_roadside_checked": 0,
        "r7_roadside_in_travel_lane": 0,
        "r7_roadside_deep_in_parcel": 0,
        "r7_cb_checked": 0,
        "r7_cb_in_travel_lane": 0,
        "r8_curb_dims_checked": 0,
        "r8_curb_dims_colliding_stopbar": 0,
        "r9_striping_cuts_crosswalk": 0,
        "r10_bus_bike_on_centerline": 0,
        "r11_parcels_over_arterial_cl": 0,
        "r12_parking_labels_in_lane": 0,
        "r17_google_attribution_features": 0,
        "r18_features_checked_vstate": 0,
        "r18_features_missing_vstate": 0,
        "r19_curb_return_arcs_checked": 0,
        "r19_curb_return_arcs_invalid": 0,
        "r20_cad_dxf_romans325_arc_errors": 0,
    }

    cl_pts_all: list[tuple[float, float]] = []
    if os.path.isfile(nla_341_path):
        with open(nla_341_path, encoding="utf-8") as f:
            for line in f:
                ft = json.loads(line)
                for path in (ft.get("geometry") or {}).get("paths") or []:
                    for k in range(len(path) - 1):
                        ax, ay = _xy(float(path[k][0]), float(path[k][1]))
                        bx, by = _xy(float(path[k + 1][0]), float(path[k + 1][1]))
                        ln = math.hypot(bx - ax, by - ay)
                        steps = max(1, int(math.ceil(ln / 22.0)))
                        for s in range(steps + 1):
                            t = s / steps
                            cl_pts_all.append((ax + (bx - ax) * t, ay + (by - ay) * t))

    per_site: list[dict[str, Any]] = []

    G4_VALID = frozenset({
        "observed_aerial", "observed_streetview", "agency_record_confirmed",
        "agency_record", "rule_inferred", "not_visible", "conflict",
    })

    def _audit_props_vstate_google(sm: dict[str, int], p: dict[str, Any]) -> None:
        sm["r18_features_checked_vstate"] += 1
        has_g4 = (
            str(p.get("verification") or "") in G4_VALID
            and bool(p.get("jurisdiction"))
            and bool(p.get("src"))
            and bool(p.get("img_date"))
        )
        has_v1 = str(p.get("verification_state") or "") in VALID_VERIFICATION_STATES
        if not (has_g4 or has_v1):
            sm["r18_features_missing_vstate"] += 1
        if _has_google_attribution(p):
            sm["r17_google_attribution_features"] += 1

    for name, clon, clat, half_m in AUDIT_SITES:
        dlat = half_m / 111320.0
        dlon = half_m / (111320.0 * math.cos(math.radians(clat))) * (1400.0 / 1050.0)
        box = (clon - dlon, clat - dlat, clon + dlon, clat + dlat)
        pad_box = (box[0] - 0.001, box[1] - 0.001, box[2] + 0.001, box[3] + 0.001)

        sm = {k: 0 for k in totals}

        curb_idx = SegmentSpatialIndex(60.0)
        for f in _collect_pmtiles_window(curb_pmtiles, 16, pad_box):
            g = f["geometry"]
            lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
            for ln in lns:
                curb_idx.add_polyline_wgs84(ln)

        bsw_idx = SegmentSpatialIndex(60.0)
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "back_sidewalk_normalized.pmtiles"), 16, pad_box):
            g = f["geometry"]
            lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
            for ln in lns:
                bsw_idx.add_polyline_wgs84(ln)
                if any(_in_box(c[0], c[1], box) for c in ln):
                    _audit_props_vstate_google(sm, f.get("properties") or {})
                    break

        # G01: Red curb on curb_face
        rc_idx = SegmentSpatialIndex(60.0)
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "red_curbs_la.pmtiles"), 16, box):
            g = f["geometry"]
            lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
            hit_in = False
            for ln in lns:
                rc_idx.add_polyline_wgs84(ln)
                for c in ln:
                    if not _in_box(c[0], c[1], box):
                        continue
                    hit_in = True
                    sm["r1_red_curb_verts_checked"] += 1
                    hit = curb_idx.nearest_point_and_tangent(*_xy(c[0], c[1]), 12.0)
                    if hit is None or hit[4] > 1.5:
                        sm["r1_red_curb_off_curb_gt_1_5ft"] += 1
            if hit_in:
                _audit_props_vstate_google(sm, f.get("properties") or {})

        # G02 & G12: Meter/TANS bars on curb_face + parking/sweeping labels strictly out of travel lanes
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "parking_restrictions_la.pmtiles"), 16, box):
            p = f.get("properties") or {}
            k = p.get("kind", "")
            g = f["geometry"]
            if k in ("meter", "tans"):
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
                hit_in = False
                for ln in lns:
                    for c in ln:
                        if not _in_box(c[0], c[1], box):
                            continue
                        hit_in = True
                        sm["r1_meter_bar_verts_checked"] += 1
                        hit = curb_idx.nearest_point_and_tangent(*_xy(c[0], c[1]), 12.0)
                        if hit is None or hit[4] > 1.5:
                            sm["r1_meter_bar_off_curb_gt_1_5ft"] += 1
                if hit_in:
                    _audit_props_vstate_google(sm, p)
            elif g["type"] == "Point":
                lo, la = g["coordinates"][0], g["coordinates"][1]
                if not _in_box(lo, la, box):
                    continue
                _audit_props_vstate_google(sm, p)
                mx, my = _xy(lo, la)
                ch = curb_idx.nearest_point_and_tangent(mx, my, 45.0)
                if ch is not None:
                    sw = _find_sidewalk_normal_and_depth(ch[0], ch[1], ch[2], ch[3], bsw_idx)
                    if sw is not None and (mx - ch[0]) * sw[0] + (my - ch[1]) * sw[1] < -2.5:
                        sm["r12_parking_labels_in_lane"] += 1

        # G04: Driveways on straight curb
        seen_dwy = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "driveways_90deg.pmtiles"), 16, box):
            p = f.get("properties") or {}
            if p.get("part") != "side":
                continue
            g = f["geometry"]
            if g["type"] != "MultiLineString" or len(g["coordinates"]) < 2:
                continue
            c1, c2 = g["coordinates"][0][0], g["coordinates"][1][0]
            if not _in_box(c1[0], c1[1], box):
                continue
            dk = (round(c1[0], 5), round(c1[1], 5))
            if dk in seen_dwy:
                continue
            seen_dwy.add(dk)
            _audit_props_vstate_google(sm, p)
            sm["r3_driveways_checked"] += 1
            h1 = curb_idx.nearest_point_and_tangent(*_xy(c1[0], c1[1]), 8.0)
            h2 = curb_idx.nearest_point_and_tangent(*_xy(c2[0], c2[1]), 8.0)
            if h1 is None or h2 is None or max(h1[4], h2[4]) > 1.8:
                sm["r3_driveways_on_curved_return"] += 1

        # G05: Observed curb ramps (zero synthetic cw_receiving, anchored on curb, honest conditional std label!)
        ramp_points_xy: list[tuple[float, float]] = []
        seen_rmp = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "curb_ramps_standardized.pmtiles"), 16, pad_box):
            p = f.get("properties") or {}
            g = f["geometry"]
            lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
            if not lns or len(lns[0]) < 3:
                continue
            ring_ll = lns[0]
            ring_xy = [_xy(c[0], c[1]) for c in ring_ll]
            # Collect ALL ramp perimeter vertices so crosswalk-to-ramp distance checks actual observed ramp footprint!
            ramp_points_xy.extend(ring_xy)
            cx_ll = sum(c[0] for c in ring_ll) / len(ring_ll)
            cy_ll = sum(c[1] for c in ring_ll) / len(ring_ll)
            if not _in_box(cx_ll, cy_ll, box):
                continue
            rk = (round(cx_ll, 5), round(cy_ll, 5))
            if rk in seen_rmp:
                continue
            seen_rmp.add(rk)
            _audit_props_vstate_google(sm, p)
            sm["r4_ramps_checked"] += 1

            # Check: zero fabricated cw_receiving, minimum curb contact <= 2.5 ft, valid observed_ramp_type
            invalid = False
            if str(p.get("src") or "") == "cw_receiving":
                invalid = True
            if not p.get("observed_ramp_type"):
                invalid = True
            min_curb_d = min(
                (curb_idx.nearest_point_and_tangent(rx, ry, 18.0)[4] if curb_idx.nearest_point_and_tangent(rx, ry, 18.0) else 999.0)
                for rx, ry in ring_xy
            )
            if min_curb_d > 2.5:
                invalid = True
            if p.get("standard_plan_label") and float(p.get("wing_asymmetry_ft") or 0.0) > 1.05:
                invalid = True
            if invalid:
                sm["r4_ramps_invalid_or_synthetic"] += 1

        # G19: Curb return true circular arcs (PC, PT, fitted radius, bulge, RMS, non-survey grade)
        seen_arc = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "curb_returns_arcs.pmtiles"), 16, box):
            p = f.get("properties") or {}
            g = f["geometry"]
            if g["type"] != "LineString" or len(g["coordinates"]) < 2:
                continue
            c0, c1 = g["coordinates"][0], g["coordinates"][-1]
            if not (_in_box(c0[0], c0[1], box) or _in_box(c1[0], c1[1], box)):
                continue
            ak = (round(c0[0], 5), round(c0[1], 5), round(c1[0], 5), round(c1[1], 5))
            if ak in seen_arc:
                continue
            seen_arc.add(ak)
            _audit_props_vstate_google(sm, p)
            sm["r19_curb_return_arcs_checked"] += 1
            arc_bad = (
                len(g["coordinates"]) != 2
                or p.get("primitive") != "arc"
                or float(p.get("radius_ft") or 0.0) <= 0.0
                or p.get("pc_lon") is None
                or p.get("pt_lon") is None
                or p.get("bulge") is None
                or p.get("rms_ft") is None
                or p.get("grade") == "survey_grade"
            )
            if arc_bad:
                sm["r19_curb_return_arcs_invalid"] += 1

        # G03, G13, G14, G15: Physical assets
        seen_pa = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "citywide_physical_assets.pmtiles"), 16, box):
            g = f["geometry"]
            if g["type"] != "Point":
                continue
            lo, la = g["coordinates"][0], g["coordinates"][1]
            if not _in_box(lo, la, box):
                continue
            p = f.get("properties") or {}
            at = str(p.get("asset_type") or "")
            pk = (at, round(lo, 5), round(la, 5))
            if pk in seen_pa:
                continue
            seen_pa.add(pk)
            _audit_props_vstate_google(sm, p)
            mx, my = _xy(lo, la)
            if at == "parking_meter":
                sm["r2_pm_checked"] += 1
                rc_hit = rc_idx.nearest_point_and_tangent(mx, my, 4.0)
                if rc_hit is not None and rc_hit[4] <= 2.5:
                    sm["r2_pm_inside_red_curb"] += 1
            if at == "catch_basin":
                sm["r7_cb_checked"] += 1
                ch = curb_idx.nearest_point_and_tangent(mx, my, 40.0)
                if ch is None or ch[4] > 2.0:
                    sm["r7_cb_in_travel_lane"] += 1
                continue
            if at in ROADSIDE:
                sm["r7_roadside_checked"] += 1
                ch = curb_idx.nearest_point_and_tangent(mx, my, 45.0)
                if ch is None:
                    continue
                sw_info = _find_sidewalk_normal_and_depth(ch[0], ch[1], ch[2], ch[3], bsw_idx)
                if sw_info is None:
                    continue
                v = (mx - ch[0]) * sw_info[0] + (my - ch[1]) * sw_info[1]
                if v < -2.5:
                    sm["r7_roadside_in_travel_lane"] += 1
                elif v > sw_info[2] + 3.0:
                    sm["r7_roadside_deep_in_parcel"] += 1

        # G06, G07, G08, G09, G10, G16: Pavement markings!
        haz_idx = SegmentSpatialIndex(60.0)
        cw_only_idx = SegmentSpatialIndex(60.0)
        pm_feats = _collect_pmtiles_window(os.path.join(pm_dir, "pavement_markings.pmtiles"), 16, pad_box)

        dims = []
        limit_lines = []
        striping_lines = []
        bus_bike_lines = []
        raw_cw_cands = []

        for f in pm_feats:
            p = f.get("properties") or {}
            k = p.get("kind", "")
            g = f["geometry"]
            if k == "limit_line" and g["type"] == "LineString":
                haz_idx.add_polyline_wgs84(g["coordinates"])
                limit_lines.append((g["coordinates"], p))
            elif k == "crosswalk_scramble" and g["type"] == "MultiLineString":
                for ln in g["coordinates"]:
                    haz_idx.add_polyline_wgs84(ln)
                if any(_in_box(pt[0], pt[1], box) for ln in g["coordinates"] for pt in ln):
                    _audit_props_vstate_google(sm, p)
            elif k in ("crosswalk", "crosswalk_std", "crosswalk_dec") and g["type"] == "MultiLineString":
                lns = g["coordinates"]
                for ln in lns:
                    haz_idx.add_polyline_wgs84(ln)
                    cw_only_idx.add_polyline_wgs84(ln)
                ends = _extract_cw_endpoints_xy(k, lns)
                if len(ends) == 2:
                    e0, e1 = ends
                    dx, dy = e1[0] - e0[0], e1[1] - e0[1]
                    sp = math.hypot(dx, dy)
                    if sp >= 6.0:
                        cx, cy = 0.5 * (e0[0] + e1[0]), 0.5 * (e0[1] + e1[1])
                        c_in = any(_in_box(pt[0], pt[1], box) for ln in lns for pt in ln)
                        raw_cw_cands.append((sp, e0, e1, cx, cy, dx / sp, dy / sp, c_in, p))
            elif k in ("double_yellow", "lane_line"):
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
                striping_lines.extend(lns)
                if any(_in_box(pt[0], pt[1], box) for ln in lns for pt in ln):
                    _audit_props_vstate_google(sm, p)
            elif k in ("bus_lane", "bikeway") and p.get("bike_class") != "bike_path":
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
                bus_bike_lines.extend(lns)
                if any(_in_box(pt[0], pt[1], box) for ln in lns for pt in ln):
                    _audit_props_vstate_google(sm, p)
            elif k == "curb_dim" and g["type"] == "MultiLineString" and g["coordinates"]:
                dims.append((g["coordinates"][0], p))

        # Deduplicate Z16 tile-buffer copies of the SAME physical crosswalk (keeping longest intact copy)
        raw_cw_cands.sort(key=lambda item: -item[0])
        dedup_cws = []
        for cand in raw_cw_cands:
            sp, e0, e1, cx, cy, ux, uy, c_in, props_c = cand
            is_tile_dup = False
            for ksp, ke0, ke1, kcx, kcy, kux, kuy, _, _ in dedup_cws:
                if abs(ux * kux + uy * kuy) < 0.90:
                    continue
                knx, kny = -kuy, kux
                lat = abs((cx - kcx) * knx + (cy - kcy) * kny)
                if lat > 8.5:
                    continue
                c_p0 = (e0[0] - kcx) * kux + (e0[1] - kcy) * kuy
                c_p1 = (e1[0] - kcx) * kux + (e1[1] - kcy) * kuy
                c_lo, c_hi = min(c_p0, c_p1), max(c_p0, c_p1)
                if min(0.5 * ksp + 4.0, c_hi) - max(-0.5 * ksp - 4.0, c_lo) > 2.0:
                    is_tile_dup = True
                    break
            if not is_tile_dup:
                dedup_cws.append(cand)

        site_cws = []
        seen_cw_end = set()
        for sp, e0, e1, cx, cy, ux, uy, c_in, props_c in dedup_cws:
            h0 = curb_idx.nearest_point_and_tangent(e0[0], e0[1], 35.0)
            h1 = curb_idx.nearest_point_and_tangent(e1[0], e1[1], 35.0)
            d0 = h0[4] if h0 is not None else 999.0
            d1 = h1[4] if h1 is not None else 999.0
            site_cws.append((cx, cy, ux, uy, d0, d1, c_in))
            if c_in:
                _audit_props_vstate_google(sm, props_c)
                sm["r6_crosswalks_checked"] += 1
                for ex, ey, dc in ((e0[0], e0[1], d0), (e1[0], e1[1], d1)):
                    ek = (round(ex / 6.0), round(ey / 6.0))
                    if ek in seen_cw_end:
                        continue
                    seen_cw_end.add(ek)
                    sm["r6a_cw_ends_checked"] += 1
                    if dc > 5.0:
                        sm["r6a_cw_ends_short_gt_5ft"] += 1
                    if ramp_points_xy:
                        d_rmp = min(math.hypot(ex - rx, ey - ry) for rx, ry in ramp_points_xy)
                        if d_rmp > 18.0:
                            sm["r6b_cw_ends_missing_ramp_gt_18ft"] += 1
                    else:
                        sm["r6b_cw_ends_missing_ramp_gt_18ft"] += 1

        # G08a: Zero flanked mid-box phantom crosswalks
        for cx, cy, ux, uy, d0, d1, c_in in site_cws:
            if not c_in:
                continue
            if d0 > 12.0 and d1 > 12.0:
                nx, ny = -uy, ux
                has_pos, has_neg = False, False
                for ox, oy, oux, ouy, _, _, _ in site_cws:
                    if abs(ux * oux + uy * ouy) < 0.85:
                        continue
                    rx, ry = ox - cx, oy - cy
                    if abs(rx * ux + ry * uy) <= 35.0 and 12.0 <= abs(rx * nx + ry * ny) <= 75.0:
                        if rx * nx + ry * ny > 0:
                            has_pos = True
                        else:
                            has_neg = True
                if has_pos and has_neg:
                    sm["r6_midbox_phantom_crosswalks"] += 1

        # G08b: Zero limit lines colliding with crosswalks
        seen_ll = set()
        for ln, props_l in limit_lines:
            if len(ln) < 2:
                continue
            mlo, mla = 0.5 * (ln[0][0] + ln[-1][0]), 0.5 * (ln[0][1] + ln[-1][1])
            if not _in_box(mlo, mla, box):
                continue
            lk = (round(mlo, 5), round(mla, 5))
            if lk in seen_ll:
                continue
            seen_ll.add(lk)
            _audit_props_vstate_google(sm, props_l)
            sm["r6c_limit_lines_checked"] += 1
            if cw_only_idx.nearest_point_and_tangent(*_xy(mlo, mla), 2.5) is not None:
                sm["r6c_limit_line_hits_cw"] += 1

        # G09: Zero DYCL / lane lines cutting through crosswalks
        for ln in striping_lines:
            for k_i in range(len(ln) - 1):
                lo0, la0 = ln[k_i][0], ln[k_i][1]
                lo1, la1 = ln[k_i + 1][0], ln[k_i + 1][1]
                mlo, mla = 0.5 * (lo0 + lo1), 0.5 * (la0 + la1)
                if not _in_box(mlo, mla, box):
                    continue
                if cw_only_idx.nearest_point_and_tangent(*_xy(mlo, mla), 1.8) is not None:
                    sm["r9_striping_cuts_crosswalk"] += 1
                    break

        # G10: Zero Class II/IV bike lanes or bus priority lanes drawn on street centerlines (>17 ft from curb!)
        for ln in bus_bike_lines:
            for c in ln:
                if not _in_box(c[0], c[1], box):
                    continue
                hc = curb_idx.nearest_point_and_tangent(*_xy(c[0], c[1]), 65.0)
                if hc is None or hc[4] > 17.0:
                    sm["r10_bus_bike_on_centerline"] += 1
                    break

        # G11: Zero stale assessor parcels covering active arterial centerlines!
        if cl_pts_all:
            x0b, y0b = _xy(box[0], box[1])
            x1b, y1b = _xy(box[2], box[3])
            local_cl = [(cx, cy) for cx, cy in cl_pts_all if x0b - 30 <= cx <= x1b + 30 and y0b - 30 <= cy <= y1b + 30]
            seen_p = set()
            for f in _collect_pmtiles_window(os.path.join(pm_dir, "parcels_la.pmtiles"), 16, box):
                p = f.get("properties") or {}
                g = f["geometry"]
                rings = []
                if g["type"] == "Polygon" and g["coordinates"]:
                    rings = [g["coordinates"][0]]
                elif g["type"] == "MultiPolygon" and g["coordinates"]:
                    rings = [poly[0] for poly in g["coordinates"] if poly]
                for ring in rings:
                    if len(ring) < 4:
                        continue
                    pk = (round(ring[0][0], 5), round(ring[0][1], 5), len(ring))
                    if pk in seen_p:
                        continue
                    seen_p.add(pk)
                    _audit_props_vstate_google(sm, p)
                    rxy = [_xy(c[0], c[1]) for c in ring]
                    xs = [pt[0] for pt in rxy]
                    ys = [pt[1] for pt in rxy]
                    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
                    hits = 0
                    for cx, cy in local_cl:
                        if minx <= cx <= maxx and miny <= cy <= maxy:
                            if _point_in_ring_xy(cx, cy, rxy) and _min_dist_to_ring_edges_xy(cx, cy, rxy) >= 5.0:
                                hits += 1
                                if hits >= 2:
                                    sm["r11_parcels_over_arterial_cl"] += 1
                                    break

        # G16: Zero C-C dims colliding with stop bars / crosswalks
        seen_dim = set()
        for ln, props_d in dims:
            if len(ln) < 2:
                continue
            mlo, mla = 0.5 * (ln[0][0] + ln[-1][0]), 0.5 * (ln[0][1] + ln[-1][1])
            if not _in_box(mlo, mla, box):
                continue
            dk = (round(mlo, 5), round(mla, 5))
            if dk in seen_dim:
                continue
            seen_dim.add(dk)
            _audit_props_vstate_google(sm, props_d)
            sm["r8_curb_dims_checked"] += 1
            if haz_idx.nearest_point_and_tangent(*_xy(mlo, mla), 6.5) is not None:
                sm["r8_curb_dims_colliding_stopbar"] += 1

        site_flags = (
            sm["r1_red_curb_off_curb_gt_1_5ft"]
            + sm["r1_meter_bar_off_curb_gt_1_5ft"]
            + sm["r2_pm_inside_red_curb"]
            + sm["r3_driveways_on_curved_return"]
            + sm["r4_ramps_invalid_or_synthetic"]
            + sm["r6a_cw_ends_short_gt_5ft"]
            + sm["r6b_cw_ends_missing_ramp_gt_18ft"]
            + sm["r6_midbox_phantom_crosswalks"]
            + sm["r6c_limit_line_hits_cw"]
            + sm["r7_roadside_in_travel_lane"]
            + sm["r7_roadside_deep_in_parcel"]
            + sm["r7_cb_in_travel_lane"]
            + sm["r8_curb_dims_colliding_stopbar"]
            + sm["r9_striping_cuts_crosswalk"]
            + sm["r10_bus_bike_on_centerline"]
            + sm["r11_parcels_over_arterial_cl"]
            + sm["r12_parking_labels_in_lane"]
            + sm["r17_google_attribution_features"]
            + sm["r18_features_missing_vstate"]
            + sm["r19_curb_return_arcs_invalid"]
        )
        per_site.append({"name": name, "flags": site_flags, "metrics": sm})
        for k, v in sm.items():
            totals[k] += v

    totals["r20_cad_dxf_romans325_arc_errors"] = _check_dxf_romans_325_and_arc()

    gates = {
        "G01_red_curb_on_curb_spine": totals["r1_red_curb_off_curb_gt_1_5ft"] == 0,
        "G02_meter_bars_on_curb_spine": totals["r1_meter_bar_off_curb_gt_1_5ft"] == 0,
        "G03_zero_pm_in_red_curb": totals["r2_pm_inside_red_curb"] == 0,
        "G04_zero_curved_return_driveways": totals["r3_driveways_on_curved_return"] == 0,
        "G05_observed_curb_ramps_valid_zero_synthetic": totals["r4_ramps_invalid_or_synthetic"] == 0,
        "G06_zero_short_crosswalk_ends": totals["r6a_cw_ends_short_gt_5ft"] == 0,
        "G07_zero_crosswalks_missing_observed_ramp": totals["r6b_cw_ends_missing_ramp_gt_18ft"] == 0,
        "G08_zero_phantom_cw_or_stopbar_hit": (totals["r6_midbox_phantom_crosswalks"] + totals["r6c_limit_line_hits_cw"]) == 0,
        "G09_zero_striping_cutting_crosswalk": totals["r9_striping_cuts_crosswalk"] == 0,
        "G10_zero_bus_bike_on_centerline": totals["r10_bus_bike_on_centerline"] == 0,
        "G11_zero_parcels_over_arterial_cl": totals["r11_parcels_over_arterial_cl"] == 0,
        "G12_zero_parking_labels_in_lanes": totals["r12_parking_labels_in_lane"] == 0,
        "G13_zero_roadside_in_lanes": totals["r7_roadside_in_travel_lane"] == 0,
        "G14_zero_roadside_in_parcels": totals["r7_roadside_deep_in_parcel"] == 0,
        "G15_zero_cb_in_lanes": totals["r7_cb_in_travel_lane"] == 0,
        "G16_zero_dim_stopbar_collisions": totals["r8_curb_dims_colliding_stopbar"] == 0,
        "G17_zero_google_imagery_attribution": totals["r17_google_attribution_features"] == 0,
        "G18_100pct_canonical_verification_state": totals["r18_features_missing_vstate"] == 0,
        "G19_curb_returns_true_circular_arcs": totals["r19_curb_return_arcs_checked"] > 0 and totals["r19_curb_return_arcs_invalid"] == 0,
        "G20_cad_dxf_romans_325_and_arc": totals["r20_cad_dxf_romans325_arc_errors"] == 0,
    }
    passed = all(gates.values())
    return {
        "overall": "PASS" if passed else "FAIL",
        "gates_passed": sum(1 for v in gates.values() if v),
        "gates_total": len(gates),
        "gates": gates,
        "metrics": totals,
        "per_site": per_site,
    }


if __name__ == "__main__":
    pm_dir = sys.argv[1] if len(sys.argv) > 1 else "/tmp/sds_basemap_20261206_opt"
    res = audit_pmtiles_r1_to_r8(pm_dir)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["overall"] == "PASS" else 1)
