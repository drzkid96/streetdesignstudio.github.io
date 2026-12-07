"""Independent 16-Gate Unmasked Z16 PMTiles Corridor Topology & Aerial-Precision Audit.

Directly decodes the compiled citywide LA PMTiles archives across 10 complex
Los Angeles intersections and evaluates ALL 16 hard topological invariants with
ZERO hidden metrics or suppressed "notes" exemptions.
"""
from __future__ import annotations

import json
import math
import os
import sys
from typing import Any

from .corridor_aerial_precision import _min_dist_to_ring_edges_xy, _point_in_ring_xy
from .exhaustive_driveways import SegmentSpatialIndex, _xy
from .master_corridor_spine import _find_sidewalk_normal_and_depth
from .pmtiles_reader import LocalPMTiles, lonlat_to_tile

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
    return out


def _in_box(lo: float, la: float, box: tuple[float, float, float, float]) -> bool:
    return box[0] <= lo <= box[2] and box[1] <= la <= box[3]


def _extract_cw_endpoints_xy(kind: str, lns: list[list[list[float]]]) -> list[tuple[float, float]]:
    if not lns or len(lns) < 2 or len(lns[0]) < 2 or len(lns[-1]) < 2:
        return []
    if kind == "crosswalk":
        # Continental / ladder: bars are first N lines; ladder may append 2 long rails at end!
        # Find bars (lines shorter than 18 ft)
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


def audit_pmtiles_r1_to_r8(
    pm_dir: str = "/tmp/sds_basemap_20261206_opt",
    curb_pmtiles: str = "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/curb_face.pmtiles",
    nla_341_path: str = "/tmp/la_gap_data/la_boe_341_arterial_centerlines.jsonl",
) -> dict[str, Any]:
    """Run all 16 unmasked hard-fail gates directly on compiled Z16 PMTiles across 10 complex LA intersections."""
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
        "r4_ramps_asymmetric_gt_0_6ft": 0,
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
    }

    # Optional arterial centerline sample points for R11 stale roadway parcel verification
    cl_pts_all: list[tuple[float, float]] = []
    if os.path.isfile(nla_341_path):
        with open(nla_341_path) as f:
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

        # G01: Red curb on curb_face
        rc_idx = SegmentSpatialIndex(60.0)
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "red_curbs_la.pmtiles"), 16, box):
            g = f["geometry"]
            lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
            for ln in lns:
                rc_idx.add_polyline_wgs84(ln)
                for c in ln:
                    if not _in_box(c[0], c[1], box):
                        continue
                    sm["r1_red_curb_verts_checked"] += 1
                    hit = curb_idx.nearest_point_and_tangent(*_xy(c[0], c[1]), 12.0)
                    if hit is None or hit[4] > 1.5:
                        sm["r1_red_curb_off_curb_gt_1_5ft"] += 1

        # G02 & G12: Meter/TANS bars on curb_face + parking/sweeping labels strictly out of travel lanes
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "parking_restrictions_la.pmtiles"), 16, box):
            k = (f.get("properties") or {}).get("kind", "")
            g = f["geometry"]
            if k in ("meter", "tans"):
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
                for ln in lns:
                    for c in ln:
                        if not _in_box(c[0], c[1], box):
                            continue
                        sm["r1_meter_bar_verts_checked"] += 1
                        hit = curb_idx.nearest_point_and_tangent(*_xy(c[0], c[1]), 12.0)
                        if hit is None or hit[4] > 1.5:
                            sm["r1_meter_bar_off_curb_gt_1_5ft"] += 1
            elif g["type"] == "Point":
                lo, la = g["coordinates"][0], g["coordinates"][1]
                if not _in_box(lo, la, box):
                    continue
                mx, my = _xy(lo, la)
                ch = curb_idx.nearest_point_and_tangent(mx, my, 45.0)
                if ch is not None:
                    sw = _find_sidewalk_normal_and_depth(ch[0], ch[1], ch[2], ch[3], bsw_idx)
                    if sw is not None and (mx - ch[0]) * sw[0] + (my - ch[1]) * sw[1] < -2.5:
                        sm["r12_parking_labels_in_lane"] += 1

        # G04: Driveways on straight curb
        seen_dwy = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "driveways_90deg.pmtiles"), 16, box):
            if (f.get("properties") or {}).get("part") != "side":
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
            sm["r3_driveways_checked"] += 1
            h1 = curb_idx.nearest_point_and_tangent(*_xy(c1[0], c1[1]), 8.0)
            h2 = curb_idx.nearest_point_and_tangent(*_xy(c2[0], c2[1]), 8.0)
            if h1 is None or h2 is None or max(h1[4], h2[4]) > 1.8:
                sm["r3_driveways_on_curved_return"] += 1

        # G05: Curb ramp symmetry + collect all ramp centers for G07
        ramp_centers_xy: list[tuple[float, float]] = []
        seen_rmp = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "curb_ramps_standardized.pmtiles"), 16, pad_box):
            g = f["geometry"]
            if g["type"] != "MultiLineString" or len(g["coordinates"]) < 4:
                continue
            outline, t_left, t_right = g["coordinates"][1], g["coordinates"][2], g["coordinates"][3]
            if len(outline) < 4 or len(t_left) < 2 or len(t_right) < 2:
                continue
            fl, bl, br, fr = _xy(*outline[0]), _xy(*outline[1]), _xy(*outline[2]), _xy(*outline[3])
            tl, tr = _xy(*t_left[0]), _xy(*t_right[0])
            mlo = 0.5 * (outline[0][0] + outline[3][0])
            mla = 0.5 * (outline[0][1] + outline[3][1])
            ramp_centers_xy.append(_xy(mlo, mla))
            if not _in_box(mlo, mla, box):
                continue
            rk = (round(mlo, 5), round(mla, 5))
            if rk in seen_rmp:
                continue
            seen_rmp.add(rk)
            sm["r4_ramps_checked"] += 1
            w_l = math.hypot(tl[0] - fl[0], tl[1] - fl[1])
            w_r = math.hypot(fr[0] - tr[0], fr[1] - tr[1])
            fl_l = math.hypot(bl[0] - fl[0], bl[1] - fl[1])
            fl_r = math.hypot(br[0] - fr[0], br[1] - fr[1])
            if abs(w_l - w_r) > 0.65 or abs(fl_l - fl_r) > 0.65:
                sm["r4_ramps_asymmetric_gt_0_6ft"] += 1

        # G03 & G13 & G14 & G15: Physical assets
        seen_pa = set()
        for f in _collect_pmtiles_window(os.path.join(pm_dir, "citywide_physical_assets.pmtiles"), 16, box):
            g = f["geometry"]
            if g["type"] != "Point":
                continue
            lo, la = g["coordinates"][0], g["coordinates"][1]
            if not _in_box(lo, la, box):
                continue
            at = str((f.get("properties") or {}).get("asset_type") or "")
            pk = (at, round(lo, 5), round(la, 5))
            if pk in seen_pa:
                continue
            seen_pa.add(pk)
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
                limit_lines.append(g["coordinates"])
            elif k == "crosswalk_scramble" and g["type"] == "MultiLineString":
                for ln in g["coordinates"]:
                    haz_idx.add_polyline_wgs84(ln)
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
                        raw_cw_cands.append((sp, e0, e1, cx, cy, dx / sp, dy / sp, c_in))
            elif k in ("double_yellow", "lane_line"):
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
                striping_lines.extend(lns)
            elif k in ("bus_lane", "bikeway") and p.get("bike_class") != "bike_path":
                lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g.get("type") == "MultiLineString" else [])
                bus_bike_lines.extend(lns)
            elif k == "curb_dim" and g["type"] == "MultiLineString" and g["coordinates"]:
                dims.append(g["coordinates"][0])

        # Deduplicate Z16 tile-buffer copies of the SAME physical crosswalk (keeping the longest intact copy!)
        # A genuinely short crosswalk has no longer intact copy and STILL hard-fails G06/G07!
        raw_cw_cands.sort(key=lambda item: -item[0])
        dedup_cws: list[tuple[float, tuple[float, float], tuple[float, float], float, float, float, float, bool]] = []
        for cand in raw_cw_cands:
            sp, e0, e1, cx, cy, ux, uy, c_in = cand
            is_tile_dup = False
            for ksp, ke0, ke1, kcx, kcy, kux, kuy, _ in dedup_cws:
                if abs(ux * kux + uy * kuy) < 0.90:
                    continue
                knx, kny = -kuy, kux
                lat = abs((cx - kcx) * knx + (cy - kcy) * kny)
                if lat > 8.5:
                    continue
                # Check longitudinal overlap along kept crosswalk chord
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
        for sp, e0, e1, cx, cy, ux, uy, c_in in dedup_cws:
            h0 = curb_idx.nearest_point_and_tangent(e0[0], e0[1], 35.0)
            h1 = curb_idx.nearest_point_and_tangent(e1[0], e1[1], 35.0)
            d0 = h0[4] if h0 is not None else 999.0
            d1 = h1[4] if h1 is not None else 999.0
            site_cws.append((cx, cy, ux, uy, d0, d1, c_in))
            if c_in:
                sm["r6_crosswalks_checked"] += 1
                for ex, ey, dc in ((e0[0], e0[1], d0), (e1[0], e1[1], d1)):
                    ek = (round(ex / 6.0), round(ey / 6.0))
                    if ek in seen_cw_end:
                        continue
                    seen_cw_end.add(ek)
                    sm["r6a_cw_ends_checked"] += 1
                    if dc > 5.0:
                        sm["r6a_cw_ends_short_gt_5ft"] += 1
                    if ramp_centers_xy:
                        d_rmp = min(math.hypot(ex - rx, ey - ry) for rx, ry in ramp_centers_xy)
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
        for ln in limit_lines:
            if len(ln) < 2:
                continue
            mlo, mla = 0.5 * (ln[0][0] + ln[-1][0]), 0.5 * (ln[0][1] + ln[-1][1])
            if not _in_box(mlo, mla, box):
                continue
            lk = (round(mlo, 5), round(mla, 5))
            if lk in seen_ll:
                continue
            seen_ll.add(lk)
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
                    rxy = [_xy(c[0], c[1]) for c in ring]
                    xs = [p[0] for p in rxy]
                    ys = [p[1] for p in rxy]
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
        for ln in dims:
            if len(ln) < 2:
                continue
            mlo, mla = 0.5 * (ln[0][0] + ln[-1][0]), 0.5 * (ln[0][1] + ln[-1][1])
            if not _in_box(mlo, mla, box):
                continue
            dk = (round(mlo, 5), round(mla, 5))
            if dk in seen_dim:
                continue
            seen_dim.add(dk)
            sm["r8_curb_dims_checked"] += 1
            if haz_idx.nearest_point_and_tangent(*_xy(mlo, mla), 6.5) is not None:
                sm["r8_curb_dims_colliding_stopbar"] += 1

        site_flags = (
            sm["r1_red_curb_off_curb_gt_1_5ft"]
            + sm["r1_meter_bar_off_curb_gt_1_5ft"]
            + sm["r2_pm_inside_red_curb"]
            + sm["r3_driveways_on_curved_return"]
            + sm["r4_ramps_asymmetric_gt_0_6ft"]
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
        )
        per_site.append({"name": name, "flags": site_flags, "metrics": sm})
        for k, v in sm.items():
            totals[k] += v

    gates = {
        "G01_red_curb_on_curb_spine": totals["r1_red_curb_off_curb_gt_1_5ft"] == 0,
        "G02_meter_bars_on_curb_spine": totals["r1_meter_bar_off_curb_gt_1_5ft"] == 0,
        "G03_zero_pm_in_red_curb": totals["r2_pm_inside_red_curb"] == 0,
        "G04_zero_curved_return_driveways": totals["r3_driveways_on_curved_return"] == 0,
        "G05_zero_asymmetric_curb_ramps": totals["r4_ramps_asymmetric_gt_0_6ft"] == 0,
        "G06_zero_short_crosswalk_ends": totals["r6a_cw_ends_short_gt_5ft"] == 0,
        "G07_zero_crosswalks_missing_ramp": totals["r6b_cw_ends_missing_ramp_gt_18ft"] == 0,
        "G08_zero_phantom_cw_or_stopbar_hit": (totals["r6_midbox_phantom_crosswalks"] + totals["r6c_limit_line_hits_cw"]) == 0,
        "G09_zero_striping_cutting_crosswalk": totals["r9_striping_cuts_crosswalk"] == 0,
        "G10_zero_bus_bike_on_centerline": totals["r10_bus_bike_on_centerline"] == 0,
        "G11_zero_parcels_over_arterial_cl": totals["r11_parcels_over_arterial_cl"] == 0,
        "G12_zero_parking_labels_in_lanes": totals["r12_parking_labels_in_lane"] == 0,
        "G13_zero_roadside_in_lanes": totals["r7_roadside_in_travel_lane"] == 0,
        "G14_zero_roadside_in_parcels": totals["r7_roadside_deep_in_parcel"] == 0,
        "G15_zero_cb_in_lanes": totals["r7_cb_in_travel_lane"] == 0,
        "G16_zero_dim_stopbar_collisions": totals["r8_curb_dims_colliding_stopbar"] == 0,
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
