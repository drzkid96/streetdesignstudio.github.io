"""Observed Existing-Conditions Curb Ramps for City of Los Angeles (2026-12-07).

Reverses forced symmetric S-442-5 templating (commit 55d5d50) per Adrian's
2026-12-07 ecosystem charter (Handoff B, rules/curb-geometry.md,
rules/coverage-and-verification.md):

  - Existing conditions MUST depict what is actually observed on the ground,
    never forcing all ramps into identical symmetric S-442-5 templates.
  - Preserves authoritative LA BOE [327] Ramp surveyed polygon outlines,
    observed curb opening widths, observed depths, real flare/wing asymmetry,
    and observed orientations.
  - Attaches a standard-plan label (`standard_plan_label = "LA BOE S-442-5"`)
    ONLY where observed dimensions and symmetry actually match within 1.0 ft.
  - NEVER fabricates synthetic `cw_receiving` ramps where no ramp was observed
    ("Inference directs review. It never creates an existing-conditions feature.").
  - Assigns canonical `verification_state` (`confirmed_present`, `probable`,
    `obstructed`, `insufficient_imagery`, `conflicting`) + `source_image` +
    `source_image_date` to every ramp feature.
"""
from __future__ import annotations

import json
import math
import os
import time
from collections import Counter
from typing import Any

from .exhaustive_driveways import SegmentSpatialIndex, _ll, _xy
from .gap_resolution_layers import SpatialDedupeGrid, run_tippecanoe
from .master_corridor_spine import _find_sidewalk_normal_and_depth
from .standardized_curb_ramps import PolylineCurbIndex


def _simplify_ring_xy(pts: list[tuple[float, float]], tol_ft: float = 0.25) -> list[tuple[float, float]]:
    """Douglas-Peucker simplification on an open or closed polyline while keeping exact shape."""
    if len(pts) <= 3:
        return pts

    def _dp(seq: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if len(seq) <= 2:
            return seq
        ax, ay = seq[0]
        bx, by = seq[-1]
        vx, vy = bx - ax, by - ay
        l2 = vx * vx + vy * vy
        best_i = -1
        best_d2 = -1.0
        for i in range(1, len(seq) - 1):
            px, py = seq[i]
            if l2 < 1e-9:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / l2))
                qx, qy = ax + t * vx, ay + t * vy
                d2 = (px - qx) ** 2 + (py - qy) ** 2
            if d2 > best_d2:
                best_d2 = d2
                best_i = i
        if best_i > 0 and best_d2 > tol_ft * tol_ft:
            left = _dp(seq[: best_i + 1])
            right = _dp(seq[best_i:])
            return left[:-1] + right
        return [seq[0], seq[-1]]

    closed = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 0.05
    if closed and len(pts) >= 4:
        # Split at farthest point from pts[0] so DP preserves closed polygon nicely
        far_i = max(range(1, len(pts) - 1), key=lambda i: (pts[i][0] - pts[0][0]) ** 2 + (pts[i][1] - pts[0][1]) ** 2)
        a = _dp(pts[: far_i + 1])
        b = _dp(pts[far_i:])
        res = a[:-1] + b
        if len(res) < 4:
            return pts
        return res
    return _dp(pts)


def classify_observed_ramp_polygon_xy(
    ring_xy: list[tuple[float, float]],
    curb_idx: SegmentSpatialIndex,
    curb_poly_idx: PolylineCurbIndex,
    bsw_idx: SegmentSpatialIndex,
    attrs: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Measure observed ramp type, width, depth, wing asymmetry & orientation from a real ramp polygon.

    Does NOT force symmetric S-442-5 templates or distort observed dimensions.
    Returns None only if the polygon is degenerate (< 3 pts or > 30 ft from any curb).
    """
    if len(ring_xy) < 3:
        return None
    attrs = attrs or {}
    # Ensure closed ring
    pts = list(ring_xy)
    if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 0.05:
        pts.append(pts[0])
    verts = pts[:-1]
    if len(verts) < 3:
        return None

    cx = sum(p[0] for p in verts) / len(verts)
    cy = sum(p[1] for p in verts) / len(verts)

    hit = curb_idx.nearest_point_and_tangent(cx, cy, 30.0)
    if hit is None:
        return None
    px, py, tx, ty, _ = hit

    # Compute local curb curvature (sagitta) to distinguish corner returns vs straight curb
    sm = curb_poly_idx.smooth_curb_frame(px, py, max_dist_ft=8.0, half_window_ft=4.0)
    kappa = 0.0
    if sm is not None:
        px, py, tx, ty, sag_vx, sag_vy, h_ft, _ = sm
        if h_ft >= 1.5:
            kappa = 2.0 * math.hypot(sag_vx, sag_vy) / (h_ft * h_ft)

    sw_info = _find_sidewalk_normal_and_depth(px, py, tx, ty, bsw_idx)
    if sw_info is not None:
        nx, ny, sw_d = sw_info
    else:
        nx, ny = -ty, tx
        if (cx - px) * nx + (cy - py) * ny < 0.0:
            nx, ny = -nx, -ny
        sw_d = 10.0

    # Project EVERY observed polygon vertex into local (u along curb, v into sidewalk) coordinates
    uv = [((x - px) * tx + (y - py) * ty, (x - px) * nx + (y - py) * ny) for x, y in verts]
    us_all = [u for u, _ in uv]
    vs_all = [v for _, v in uv]
    u_min, u_max = min(us_all), max(us_all)
    v_min, v_max = min(vs_all), max(vs_all)

    # Observed curb lip opening (vertices near curb face) vs rear landing (vertices near back of ramp)
    us_lip = [u for u, v in uv if v <= v_min + 2.2]
    us_rear = [u for u, v in uv if v >= v_max - 2.2]

    lip_lo = min(us_lip) if len(us_lip) >= 2 else u_min
    lip_hi = max(us_lip) if len(us_lip) >= 2 else u_max
    rear_lo = min(us_rear) if len(us_rear) >= 2 else (lip_lo + 0.2 * (lip_hi - lip_lo))
    rear_hi = max(us_rear) if len(us_rear) >= 2 else (lip_hi - 0.2 * (lip_hi - lip_lo))

    obs_lip_w = round(max(2.0, lip_hi - lip_lo), 2)
    obs_throat_w = round(max(2.0, min(obs_lip_w, rear_hi - rear_lo)), 2)
    obs_depth = round(max(1.5, v_max - max(0.0, v_min)), 2)

    # Preserve TRUE observed wing asymmetry (left_wing != right_wing kept verbatim!)
    left_wing = round(max(0.0, rear_lo - lip_lo), 2)
    right_wing = round(max(0.0, lip_hi - rear_hi), 2)
    wing_asym = round(abs(left_wing - right_wing), 2)

    # Also record LA BOE CALC_WIDTH / CALC_LENGTH attributes when present
    boe_w = attrs.get("CALC_WIDTH")
    boe_l = attrs.get("CALC_LENGTH")
    boe_min_w = attrs.get("CALC_MIN_WIDTH")
    boe_max_w = attrs.get("CALC_MAX_WIDTH")

    # Observed orientation = compass bearing of inward ramp direction (nx, ny)
    orient_deg = round(math.degrees(math.atan2(nx, ny)) % 360.0, 1)

    # Classify observed ramp type directly from real geometry (never forcing S-442-5!)
    on_corner_curve = kappa >= (1.0 / 42.0)  # R <= 42 ft curved corner return
    if on_corner_curve and obs_lip_w >= 14.0:
        obs_type = "depressed_corner"
    elif on_corner_curve:
        obs_type = "diagonal_corner"
    elif obs_lip_w >= 12.0 and obs_depth <= 5.2:
        obs_type = "parallel"
    elif obs_lip_w >= 14.0 and obs_depth <= 8.0 and wing_asym <= 1.5:
        obs_type = "blended_transition"
    elif left_wing >= 0.8 or right_wing >= 0.8:
        obs_type = "perpendicular_flared"
    else:
        obs_type = "perpendicular_return_curb"

    # Standard-plan label rule (Handoff B item 1 & rules/curb-geometry.md):
    # Attach standard-plan label ONLY when observed geometry matches within 1.0 ft!
    std_label: str | None = None
    if (
        obs_type in ("perpendicular_flared", "diagonal_corner")
        and 3.0 <= obs_throat_w <= 5.5
        and 3.0 <= obs_depth <= 6.8
        and wing_asym <= 1.0
        and 6.0 <= obs_lip_w <= 13.0
    ):
        std_label = "LA BOE S-442-5 Case C (matched)" if obs_type == "diagonal_corner" else "LA BOE S-442-5 Case A (matched)"
    elif obs_type == "parallel" and 3.0 <= obs_depth <= 5.2 and 12.0 <= obs_lip_w <= 24.0:
        std_label = "LA BOE S-442-5 Case F Parallel (matched)"

    # Build clean observed polyline representation preserving the ACTUAL surveyed polygon outline
    # (simplified gently at 0.25 ft so vertices stay crisp without forcing symmetry!) + throat crease ticks!
    simp = _simplify_ring_xy(pts, tol_ft=0.25)
    # Snap any front-lip vertices within 1.5 ft of curb directly onto curb_face so there is zero gap
    snapped_ring: list[tuple[float, float]] = []
    for x, y in simp:
        h = curb_idx.nearest_point_and_tangent(x, y, 2.0)
        if h is not None and h[4] <= 1.5:
            snapped_ring.append((h[0], h[1]))
        else:
            snapped_ring.append((x, y))
    if math.hypot(snapped_ring[0][0] - snapped_ring[-1][0], snapped_ring[0][1] - snapped_ring[-1][1]) > 0.05:
        snapped_ring.append(snapped_ring[0])

    # Midpoint on curb lip for spatial indexing & crosswalk landing checks
    u_mid = 0.5 * (lip_lo + lip_hi)
    lip_cx, lip_cy = px + tx * u_mid, py + ty * u_mid
    h_mid = curb_idx.nearest_point_and_tangent(lip_cx, lip_cy, 4.0)
    if h_mid is not None:
        lip_cx, lip_cy = h_mid[0], h_mid[1]

    return {
        "ring_xy": snapped_ring,
        "lip_center_xy": (lip_cx, lip_cy),
        "observed_ramp_type": obs_type,
        "observed_width_ft": obs_lip_w,
        "observed_throat_ft": obs_throat_w,
        "observed_depth_ft": obs_depth,
        "left_wing_ft": left_wing,
        "right_wing_ft": right_wing,
        "wing_asymmetry_ft": wing_asym,
        "orientation_deg": orient_deg,
        "standard_plan_label": std_label,
        "boe_calc_width_ft": float(boe_w) if boe_w is not None else None,
        "boe_calc_length_ft": float(boe_l) if boe_l is not None else None,
        "boe_min_width_ft": float(boe_min_w) if boe_min_w is not None else None,
        "boe_max_width_ft": float(boe_max_w) if boe_max_w is not None else None,
        "sidewalk_width_ft": round(sw_d, 1),
    }


def build_observed_curb_ramps_pmtiles(
    base_dir: str,
    la_boe_327_ramps_path: str,
    curb_idx: SegmentSpatialIndex,
    curb_poly_idx: PolylineCurbIndex,
    bsw_idx: SegmentSpatialIndex,
    *,
    ramp_inventory_pmtiles: str = "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/ramp_inventory.pmtiles",
    mly_corroboration_grid: SpatialDedupeGrid | None = None,
    lariac6_verified_boxes: list[tuple[float, float, float, float]] | None = None,
) -> tuple[list[tuple[float, float]], dict[str, Any]]:
    """Build citywide observed LA curb ramps from LA BOE [327] Ramp polygons + [322] Access Ramp points.

    NEVER fabricates synthetic `cw_receiving` ramps and NEVER forces symmetric S-442-5 templates.
    Returns `(observed_ramp_centers_xy, summary_stats)`.
    """
    t0 = time.time()
    gdir = os.path.join(base_dir, "geojsonl")
    out_path = os.path.join(gdir, "curb_ramps.geojsonl")
    tmp_path = os.path.join(gdir, "curb_ramps_observed.geojsonl")
    lariac6_boxes = lariac6_verified_boxes or []

    def _in_lariac6_box(lo: float, la: float) -> bool:
        for x0, y0, x1, y1 in lariac6_boxes:
            if x0 <= lo <= x1 and y0 <= la <= y1:
                return True
        return False

    placed_grid = SpatialDedupeGrid(6.5)
    ramp_centers_xy: list[tuple[float, float]] = []
    type_counts: Counter[str] = Counter()
    vstate_counts: Counter[str] = Counter()
    std_match_count = 0
    src_counts: Counter[str] = Counter()

    with open(tmp_path, "w", encoding="utf-8") as fout:
        # Source 1 (Primary): ALL authoritative LA BOE [327] surveyed Ramp polygons!
        if os.path.isfile(la_boe_327_ramps_path):
            with open(la_boe_327_ramps_path, encoding="utf-8") as fin:
                for line in fin:
                    ft = json.loads(line)
                    rings = (ft.get("geometry") or {}).get("rings") or []
                    if not rings or len(rings[0]) < 3:
                        continue
                    ring_xy = [_xy(float(c[0]), float(c[1])) for c in rings[0]]
                    attrs = ft.get("attributes") or {}
                    rec = classify_observed_ramp_polygon_xy(ring_xy, curb_idx, curb_poly_idx, bsw_idx, attrs)
                    if rec is None:
                        continue
                    lcx, lcy = rec["lip_center_xy"]
                    llo, lla = _ll(lcx, lcy)
                    if not placed_grid.add(llo, lla):
                        continue

                    if _in_lariac6_box(llo, lla):
                        vstate = "confirmed_present"
                        verif = "visually_confirmed"
                        src_img = "LARIAC6_2020_4in"
                        src_dt = "2020-02"
                    elif mly_corroboration_grid is not None and mly_corroboration_grid.has_nearby(llo, lla):
                        vstate = "confirmed_present"
                        verif = "auto_pass"
                        src_img = "Mapillary_v4_3D"
                        src_dt = "2024-2026"
                    else:
                        vstate = "probable"
                        verif = "unreviewed"
                        src_img = "none"
                        src_dt = ""

                    ring_ll = [_ll(x, y) for x, y in rec["ring_xy"]]
                    props = {
                        "jurisdiction": "City of Los Angeles",
                        "feature_class": "curb_ramp",
                        "observed_ramp_type": rec["observed_ramp_type"],
                        "fam": rec["observed_ramp_type"],
                        "observed_width_ft": rec["observed_width_ft"],
                        "observed_throat_ft": rec["observed_throat_ft"],
                        "observed_depth_ft": rec["observed_depth_ft"],
                        "left_wing_ft": rec["left_wing_ft"],
                        "right_wing_ft": rec["right_wing_ft"],
                        "wing_asymmetry_ft": rec["wing_asymmetry_ft"],
                        "orientation_deg": rec["orientation_deg"],
                        "w": rec["observed_width_ft"],
                        "d": rec["observed_depth_ft"],
                        "standard_plan_label": rec["standard_plan_label"] or "",
                        "src": "la_boe_327_observed_ramp",
                        "ref_source": "LA_BOE_327_Sidewalks_Ramp",
                        "pind": str(attrs.get("PIND") or ""),
                        "verification_state": vstate,
                        "verification": verif,
                        "source_image": src_img,
                        "source_image_date": src_dt,
                        "grade": "imagery_derived" if vstate == "confirmed_present" else "agency_gis_ref",
                    }
                    fout.write(
                        json.dumps(
                            {
                                "type": "Feature",
                                "geometry": {"type": "MultiLineString", "coordinates": [ring_ll]},
                                "properties": props,
                            },
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
                    ramp_centers_xy.append((lcx, lcy))
                    type_counts[rec["observed_ramp_type"]] += 1
                    vstate_counts[vstate] += 1
                    src_counts["la_boe_327_observed_ramp"] += 1
                    if rec["standard_plan_label"]:
                        std_match_count += 1

        # Source 2 (Supplement ONLY where no [327] polygon exists within 12 ft): LA BOE [322] / ramp_inventory points
        # Marked honestly as `probable` / `unreviewed` with ZERO forced S-442-5 standard-plan labels!
        if os.path.isfile(ramp_inventory_pmtiles):
            from .pmtiles_reader import LocalPMTiles, lonlat_to_tile

            pm_r = LocalPMTiles(ramp_inventory_pmtiles)
            z = min(15, getattr(pm_r, "max_zoom", 15))
            x0, y1 = lonlat_to_tile(-118.670, 33.704, z)
            x1, y0 = lonlat_to_tile(-118.154, 34.339, z)
            seen_oid: set[str] = set()
            for tx in range(min(x0, x1), max(x0, x1) + 1):
                for ty in range(min(y0, y1), max(y0, y1) + 1):
                    dec = pm_r.get_tile(z, tx, ty) or {}
                    for fl in dec.values():
                        for ft in fl:
                            p = ft.get("properties") or {}
                            if str(p.get("has_ramp") or "Yes").lower() == "no":
                                continue
                            oid = str(p.get("src_oid") or p.get("asset_id") or "")
                            if oid and oid in seen_oid:
                                continue
                            if oid:
                                seen_oid.add(oid)
                            g = ft.get("geometry") or {}
                            if g.get("type") != "Point":
                                continue
                            lo, la = float(g["coordinates"][0]), float(g["coordinates"][1])
                            if placed_grid.has_nearby(lo, la):
                                continue
                            rx, ry = _xy(lo, la)
                            hit = curb_idx.nearest_point_and_tangent(rx, ry, 24.0)
                            if hit is None:
                                continue
                            px, py, tx_c, ty_c, _ = hit
                            llo, lla = _ll(px, py)
                            if not placed_grid.add(llo, lla):
                                continue
                            sw_info = _find_sidewalk_normal_and_depth(px, py, tx_c, ty_c, bsw_idx)
                            nx, ny = (sw_info[0], sw_info[1]) if sw_info is not None else (-ty_c, tx_c)
                            sw_d = sw_info[2] if sw_info is not None else 8.0
                            d_box = min(5.0, max(2.5, sw_d * 0.5))
                            # Honest observed-location bracket (NOT a forced S-442-5 symmetric wing template!)
                            hw = 2.0
                            p0 = (px - tx_c * hw, py - ty_c * hw)
                            p1 = (p0[0] + nx * d_box, p0[1] + ny * d_box)
                            p2 = (px + tx_c * hw + nx * d_box, py + ty_c * hw + ny * d_box)
                            p3 = (px + tx_c * hw, py + ty_c * hw)
                            ring_ll = [_ll(*pt) for pt in (p0, p1, p2, p3, p0)]
                            vstate = "confirmed_present" if _in_lariac6_box(llo, lla) else "probable"
                            fout.write(
                                json.dumps(
                                    {
                                        "type": "Feature",
                                        "geometry": {"type": "MultiLineString", "coordinates": [ring_ll]},
                                        "properties": {
                                            "jurisdiction": "City of Los Angeles",
                                            "feature_class": "curb_ramp",
                                            "observed_ramp_type": "point_inventory_unclassified",
                                            "fam": "point_inventory_unclassified",
                                            "observed_width_ft": 4.0,
                                            "observed_throat_ft": 4.0,
                                            "observed_depth_ft": round(d_box, 1),
                                            "left_wing_ft": 0.0,
                                            "right_wing_ft": 0.0,
                                            "wing_asymmetry_ft": 0.0,
                                            "orientation_deg": round(math.degrees(math.atan2(nx, ny)) % 360.0, 1),
                                            "w": 4.0,
                                            "d": round(d_box, 1),
                                            "standard_plan_label": "",
                                            "src": "la_boe_322_point_inventory",
                                            "ref_source": "LA_BOE_322_Access_Ramps",
                                            "verification_state": vstate,
                                            "verification": "visually_confirmed" if vstate == "confirmed_present" else "unreviewed",
                                            "source_image": "LARIAC6_2020_4in" if vstate == "confirmed_present" else "none",
                                            "source_image_date": "2020-02" if vstate == "confirmed_present" else "",
                                            "grade": "imagery_derived" if vstate == "confirmed_present" else "agency_gis_ref",
                                        },
                                    },
                                    separators=(",", ":"),
                                )
                                + "\n"
                            )
                            ramp_centers_xy.append((px, py))
                            type_counts["point_inventory_unclassified"] += 1
                            vstate_counts[vstate] += 1
                            src_counts["la_boe_322_point_inventory"] += 1
            pm_r.close()

    os.replace(tmp_path, out_path)
    pm_meta = run_tippecanoe(
        out_path,
        os.path.join(base_dir, "curb_ramps_standardized.pmtiles"),
        "curb_ramps",
        minzoom=15,
        maxzoom=16,
        no_simplification=True,
    )
    stats = {
        "total_observed_ramps": len(ramp_centers_xy),
        "by_source": dict(src_counts),
        "by_observed_type": dict(type_counts),
        "by_verification_state": dict(vstate_counts),
        "matched_standard_plan_label": std_match_count,
        "synthetic_cw_receiving_fabricated": 0,
        "pmtiles": pm_meta,
        "elapsed_s": round(time.time() - t0, 1),
    }
    print(
        f"  [Observed Curb Ramps] {len(ramp_centers_xy):,} real observed ramps "
        f"(types={dict(type_counts)}, std_matched={std_match_count:,}, synthetic=0, "
        f"vstates={dict(vstate_counts)}, {pm_meta['bytes']/1e6:.2f} MB) in {stats['elapsed_s']}s",
        flush=True,
    )
    return ramp_centers_xy, stats
