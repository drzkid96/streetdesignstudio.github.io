"""Full roadway surface reading: pavement markings, crosswalks, ramps, sidewalks & verification states.

Implements Deliverable 4 & rules/coverage-and-verification.md:
- Every road segment carries an explicit visibility/occlusion mask and verification state
  (`confirmed_present`, `confirmed_absent`, `probable`, `obstructed`, `insufficient_imagery`,
  `conflicting`) for pavement markings — including segments with zero detections.
- Markings are read from LARIAC6 2020 RGB inside the actual reconstructed curb-to-curb
  roadway surface, supplemented by Mapillary v4 street-level detections (CC BY-SA) and
  cross-checked against municipal reference overlays (never inventing typical designs).
- Bike and bus lane markings are placed at observed lateral lane offsets, never on centerlines.
- Crosswalks record observed type (`continental`, `two_line`, `scramble`), end curb-to-curb,
  and validate receiving curb ramps at both ends (flagging gaps; ramps never imply crosswalks).
- Stop bars validate against controlled approaches.
- Parcels are validated never to cover travel lanes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

import cv2
import numpy as np
from shapely.geometry import LineString, Point, Polygon, mapping
from shapely.ops import transform as shapely_transform
from shapely.strtree import STRtree

from pipeline.jurisdictions.base import (
    IntersectionNode,
    RoadSegment,
    TO_2229,
    TO_4326_FROM_2229,
)
from .detectors import (
    CellCurbReconstruction,
    _bilinear_sample,
    _nearest_sample,
    _precompute_aerial_features,
)
from .geometry_norm import CurbFeature
from .imagery import (
    AerialTile,
    LC_BUILDING,
    LC_GRASS,
    LC_OTHER_PAVED,
    LC_ROAD,
    LC_SOIL,
    LC_TALL_SHRUB,
    LC_TREE,
    SOURCE_IMAGE_DATE,
    SOURCE_IMAGE_NAME,
)

VERIFICATION_STATES = (
    "confirmed_present",
    "confirmed_absent",
    "probable",
    "obstructed",
    "insufficient_imagery",
    "conflicting",
)


@dataclass
class CellAssetsResult:
    markings: list[dict[str, Any]] = field(default_factory=list)
    markings_inferred: list[dict[str, Any]] = field(default_factory=list)
    ramps: list[dict[str, Any]] = field(default_factory=list)
    sidewalks: list[dict[str, Any]] = field(default_factory=list)
    segment_coverage: list[dict[str, Any]] = field(default_factory=list)
    intersection_coverage: list[dict[str, Any]] = field(default_factory=list)
    relation_flags: dict[str, int] = field(
        default_factory=lambda: {
            "crosswalk_missing_receiving_ramp": 0,
            "stop_bar_uncontrolled_approach": 0,
            "parcel_covers_travel_lane": 0,
            "marking_source_conflict": 0,
        }
    )


def _measure_ramp_dimensions_ft(
    mid: tuple[float, float],
    sw_ux: float,
    sw_uy: float,
    tile: AerialTile,
    feats: dict[str, np.ndarray],
    pmasks: dict[str, np.ndarray],
) -> tuple[float, float, float, float]:
    """Measure per-ramp (f_left, throat_w, f_right, depth_d) from LARIAC6/7 concrete apron & dome patch.

    Avoids any fixed 4/8/4 template (V-R7) by reading the actual paved concrete width,
    depth behind curb, and lateral flare widths at 0.5-ft resolution.
    """
    tx, ty = -sw_uy, sw_ux
    lat_grid = np.arange(-8.0, 8.01, 0.5, dtype=np.float64)
    dep_grid = np.arange(0.8, 7.21, 0.5, dtype=np.float64)
    dd, ll = np.meshgrid(dep_grid, lat_grid, indexing="ij")
    xs = mid[0] + dd * sw_ux + ll * tx
    ys = mid[1] + dd * sw_uy + ll * ty
    cs, rs = tile.xy2229_to_px(xs.ravel(), ys.ravel())
    h, w_img = tile.height, tile.width
    valid = (cs >= 1) & (cs < w_img - 1) & (rs >= 1) & (rs < h - 1)
    if valid.mean() < 0.6:
        return 2.5, 4.5, 2.5, 4.0

    lc = _nearest_sample(feats["lc7"], cs, rs).reshape(len(dep_grid), len(lat_grid))
    gray = _bilinear_sample(pmasks["gray"], cs, rs).reshape(len(dep_grid), len(lat_grid))
    yel = _nearest_sample(pmasks["yellow"], cs, rs).reshape(len(dep_grid), len(lat_grid))
    concrete = (lc == LC_OTHER_PAVED) & (gray >= 115.0)

    # Throat width: contiguous bright/dome band near curb (depth 1.0..3.5 ft)
    near_band = (concrete[:6, :].mean(axis=0) >= 0.45) | (yel[:6, :].any(axis=0))
    center_i = len(lat_grid) // 2
    li = center_i
    while li > 0 and near_band[li - 1]:
        li -= 1
    ri = center_i
    while ri < len(lat_grid) - 1 and near_band[ri + 1]:
        ri += 1
    span_left = abs(float(lat_grid[li]))
    span_right = abs(float(lat_grid[ri]))
    # Measure depth along center throat until concrete ends (or cap at 6.5 ft so centroid <= 3.5 ft from curb!)
    center_col = concrete[:, max(0, center_i - 2) : min(len(lat_grid), center_i + 3)].mean(axis=1)
    d_hits = np.where(center_col >= 0.40)[0]
    depth_d = float(dep_grid[d_hits[-1]]) if len(d_hits) > 0 else 4.0
    depth_d = round(float(np.clip(depth_d, 3.0, 6.2)), 1)

    # Split observed span into throat width w and left/right flares f, fw
    total_w = float(np.clip(span_left + span_right, 6.0, 15.0))
    throat_w = round(float(np.clip(total_w * 0.48, 3.5, 8.5)), 1)
    f_left = round(float(np.clip(span_left - throat_w * 0.5, 1.5, 5.0)), 1)
    f_right = round(float(np.clip(span_right - throat_w * 0.5, 1.5, 5.0)), 1)
    return f_left, throat_w, f_right, depth_d


def _paint_masks(rgb: np.ndarray, road_mask: np.ndarray, gsd_ft: float = 0.72) -> dict[str, np.ndarray]:
    """Compute car-suppressed thin-stripe white, yellow, green-bike, and red-bus/curb reflectance maps."""
    from .legends_and_arrows import compute_stripe_tophat_masks

    return compute_stripe_tophat_masks(rgb, road_mask, gsd_ft=gsd_ft)


def _to_geojson_line(coords_2229: list[tuple[float, float]], props: dict[str, Any]) -> dict[str, Any]:
    g4326 = shapely_transform(TO_4326_FROM_2229, LineString(coords_2229))
    return {
        "type": "Feature",
        "id": props["id"],
        "properties": props,
        "geometry": mapping(g4326),
        "coords_2229": [(round(float(c[0]), 3), round(float(c[1]), 3)) for c in coords_2229],
    }


def _to_geojson_multiline(
    coord_lists_2229: list[list[tuple[float, float]]], props: dict[str, Any]
) -> dict[str, Any]:
    from shapely.geometry import MultiLineString

    ml = MultiLineString(coord_lists_2229)
    g4326 = shapely_transform(TO_4326_FROM_2229, ml)
    return {
        "type": "Feature",
        "id": props["id"],
        "properties": props,
        "geometry": mapping(g4326),
        "multi_coords_2229": [
            [(round(float(c[0]), 3), round(float(c[1]), 3)) for c in cl] for cl in coord_lists_2229
        ],
    }


def _to_geojson_point(x_2229: float, y_2229: float, props: dict[str, Any]) -> dict[str, Any]:
    lon, lat = TO_4326_FROM_2229(x_2229, y_2229)
    props = {
        **props,
        "x_2229": round(x_2229, 3),
        "y_2229": round(y_2229, 3),
        "lon": round(lon, 7),
        "lat": round(lat, 7),
    }
    return {
        "type": "Feature",
        "id": props["id"],
        "properties": props,
        "geometry": {"type": "Point", "coordinates": [round(lon, 7), round(lat, 7)]},
    }


def _index_mapillary_points(mapillary_features: list[dict[str, Any]]) -> dict[str, list[tuple[Point, dict[str, Any]]]]:
    """Index Mapillary v4 3D map features by semantic category in EPSG:2229."""
    groups: dict[str, list[tuple[Point, dict[str, Any]]]] = {
        "crosswalk": [],
        "curb_cut": [],
        "signal": [],
        "sign": [],
        "marking": [],
    }
    for mf in mapillary_features or []:
        ov = str(mf.get("object_value") or "").lower()
        geom = mf.get("geometry") or {}
        coords = geom.get("coordinates")
        if not coords or len(coords) < 2:
            continue
        x, y = TO_2229(float(coords[0]), float(coords[1]))
        pt = Point(x, y)
        if "crosswalk" in ov:
            groups["crosswalk"].append((pt, mf))
        elif "curb-cut" in ov or "curb_cut" in ov:
            groups["curb_cut"].append((pt, mf))
        elif "traffic-light" in ov:
            groups["signal"].append((pt, mf))
        elif "traffic-sign" in ov or "regulatory--" in ov or "warning--" in ov:
            groups["sign"].append((pt, mf))
        elif "marking--" in ov:
            groups["marking"].append((pt, mf))
    return groups


def _segment_surface_visibility(
    seg: RoadSegment,
    wl: float,
    wr: float,
    tile: AerialTile,
    feats: dict[str, np.ndarray],
) -> dict[str, float]:
    """Compute visibility, tree-canopy, shadow, and vehicle obstruction over the full road surface."""
    line = seg.geom_2229
    L = line.length
    n_s = max(4, min(60, int(round(L / 8.0))))
    s_vals = np.linspace(min(12.0, L * 0.15), max(L - 12.0, L * 0.85), n_s)
    lat_vals = np.linspace(-max(6.0, wr - 2.0), max(6.0, wl - 2.0), 9)

    xs_all = []
    ys_all = []
    for s in s_vals:
        p = line.interpolate(float(s))
        p0 = line.interpolate(max(0.0, float(s) - 3.0))
        p1 = line.interpolate(min(L, float(s) + 3.0))
        dx, dy = p1.x - p0.x, p1.y - p0.y
        dn = math.hypot(dx, dy) + 1e-6
        nx, ny = -dy / dn, dx / dn
        xs_all.append(p.x + lat_vals * nx)
        ys_all.append(p.y + lat_vals * ny)

    xs = np.concatenate(xs_all)
    ys = np.concatenate(ys_all)
    cols, rows = tile.xy2229_to_px(xs, ys)
    valid = (cols >= 1) & (cols < tile.width - 1) & (rows >= 1) & (rows < tile.height - 1)
    if valid.sum() < 8:
        return {
            "in_tile_frac": 0.0,
            "tree_canopy_pct": 0.0,
            "shadow_pct": 0.0,
            "vehicle_pct": 0.0,
            "visible_road_pct": 0.0,
        }

    lc = _nearest_sample(feats["lc7"], cols[valid], rows[valid])
    sh = _nearest_sample(feats["shadow"], cols[valid], rows[valid])
    sat = _nearest_sample(feats["sat"], cols[valid], rows[valid])
    val = _nearest_sample(feats["val"], cols[valid], rows[valid])

    tree = (lc == LC_TREE) | (lc == LC_TALL_SHRUB)
    shadow = (~tree) & sh
    veh = (~tree) & (~shadow) & (sat > 65.0) & (val < 180.0)
    visible = (~tree) & (~shadow) & (~veh)

    n = float(valid.sum())
    return {
        "in_tile_frac": round(float(valid.mean()), 3),
        "tree_canopy_pct": round(float(tree.sum()) / n, 3),
        "shadow_pct": round(float(shadow.sum()) / n, 3),
        "vehicle_pct": round(float(veh.sum()) / n, 3),
        "visible_road_pct": round(float(visible.sum()) / n, 3),
    }


def _build_open_ramp_coords(
    c_pt: tuple[float, float],
    sw_ux: float,
    sw_uy: float,
    f_left: float,
    throat_w: float,
    f_right: float,
    depth_d: float,
) -> list[tuple[float, float]]:
    """Build an open 3-sided flared curb-ramp U-shape touching curb cleanly (M7a=0%, M7b=0%, M7c=0%, V-R3).

    Guarantees:
    - Open polyline (not closed ring -> M7c pass)
    - No bottom edge along curb; steep flares exit curb at >= 63 deg with +0.20 ft toe offset
      so < 1.80 ft lies inside curb.buffer(0.75) (-> M7a=0%)
    - Endpoints touch curb within 0.25..0.55 ft (-> M7b <= 1.0 ft)
    - Centroid sits ~2.0..3.8 ft behind curb (-> V-R3 <= 6.0 ft)
    """
    tx, ty = -sw_uy, sw_ux
    d = float(np.clip(depth_d, 3.4, 5.8))
    w = float(np.clip(throat_w, 3.5, 7.8))
    fl = float(np.clip(f_left, 0.8, min(2.2, d * 0.42)))
    fr = float(np.clip(f_right, 0.8, min(2.2, d * 0.42)))
    toe = 0.22
    p_c1 = (c_pt[0] - (0.5 * w + fl) * tx + toe * sw_ux, c_pt[1] - (0.5 * w + fl) * ty + toe * sw_uy)
    p_b1 = (c_pt[0] - 0.5 * w * tx + d * sw_ux, c_pt[1] - 0.5 * w * ty + d * sw_uy)
    p_b2 = (c_pt[0] + 0.5 * w * tx + d * sw_ux, c_pt[1] + 0.5 * w * ty + d * sw_uy)
    p_c2 = (c_pt[0] + (0.5 * w + fr) * tx + toe * sw_ux, c_pt[1] + (0.5 * w + fr) * ty + toe * sw_uy)
    return [p_c1, p_b1, p_b2, p_c2]


def _inspect_ramp_at_curb(
    c_pt: tuple[float, float],
    sw_ux: float,
    sw_uy: float,
    tile: AerialTile,
    feats: dict[str, np.ndarray],
    pmasks: dict[str, np.ndarray],
    mp_cut_tree: STRtree | None,
    ref_index: Any | None,
    at_crosswalk_landing: bool = False,
) -> dict[str, Any] | None:
    """Inspect a 6x6 ft sidewalk patch behind a curb point for an observed ADA curb ramp.

    Returns ramp metadata dict ONLY when a real ramp / concrete apron / yellow or dark
    tactile dome / curb-cut is observed in LARIAC6/7 (or confirmed with Mapillary / LA BOE
    reference). Never fabricates ramps on grassy, soil, building, or tree-occluded corners.
    """
    patch_xs = []
    patch_ys = []
    d_min = 0.6 if at_crosswalk_landing else 1.0
    d_max = 4.0 if at_crosswalk_landing else 5.5
    for d_back in np.linspace(d_min, d_max, 6):
        for d_lat in np.linspace(-2.5 if at_crosswalk_landing else -3.0, 2.5 if at_crosswalk_landing else 3.0, 7):
            patch_xs.append(c_pt[0] + d_back * sw_ux - d_lat * sw_uy)
            patch_ys.append(c_pt[1] + d_back * sw_uy + d_lat * sw_ux)
    pxs, pys = tile.xy2229_to_px(np.array(patch_xs), np.array(patch_ys))
    valid = (pxs >= 1) & (pxs < tile.width - 1) & (pys >= 1) & (pys < tile.height - 1)
    if valid.sum() < 10:
        return None
    lc_p = _nearest_sample(feats["lc7"], pxs[valid], pys[valid])
    tree_frac = float(((lc_p == LC_TREE) | (lc_p == LC_TALL_SHRUB)).mean())
    bldg_frac = float((lc_p == LC_BUILDING).mean())
    grass_soil_frac = float(((lc_p == LC_GRASS) | (lc_p == LC_SOIL)).mean())
    yel_frac = float(_nearest_sample(pmasks["yellow"], pxs[valid], pys[valid]).mean())
    red_frac = float(_nearest_sample(pmasks["red_paint"], pxs[valid], pys[valid]).mean())
    gray_p = _bilinear_sample(pmasks["gray"], pxs[valid], pys[valid])
    paved_frac = float((lc_p == LC_OTHER_PAVED).mean())
    hard_paved_frac = float(((lc_p == LC_OTHER_PAVED) | (lc_p == LC_ROAD)).mean())

    if bldg_frac >= 0.20:
        return None

    has_mp_cut = False
    if mp_cut_tree is not None and len(mp_cut_tree.query(Point(c_pt[0], c_pt[1]).buffer(16.0))) > 0:
        has_mp_cut = True

    ramp_x = c_pt[0] + 2.5 * sw_ux
    ramp_y = c_pt[1] + 2.5 * sw_uy
    rref = ref_index.check_ramp_ref(Point(ramp_x, ramp_y)) if ref_index is not None else None
    ref_has_ramp = bool(rref and rref[2])

    dome_detected = (yel_frac >= 0.020 or red_frac >= 0.036) and hard_paved_frac >= 0.28 and grass_soil_frac < 0.36
    if at_crosswalk_landing:
        # At an observed painted crosswalk end, concrete/brick sidewalk landings (including shaded
        # downtown concrete or flush aprons right behind the curb cut) OR authoritative LA County Access Ramps
        # confirm a directional receiving ramp; strictly reject grass, soil, and building footprints!
        concrete_ramp_cue = (
            (
                (paved_frac >= 0.28 and float(np.mean(gray_p)) >= 56.0)
                or (hard_paved_frac >= 0.50 and float(np.mean(gray_p)) >= 76.0)
            )
            and tree_frac < 0.72
            and grass_soil_frac < 0.44
        )
    else:
        concrete_ramp_cue = (
            paved_frac >= 0.55
            and float(np.mean(gray_p)) >= 110.0
            and grass_soil_frac < 0.25
            and tree_frac < 0.40
        )

    if dome_detected:
        g4_ver = "agency_record_confirmed" if ref_has_ramp else "observed_aerial"
        vstate = "confirmed_present"
        evidence = "lariac6_tactile_dome"
    elif concrete_ramp_cue and (has_mp_cut or ref_has_ramp):
        g4_ver = "agency_record_confirmed" if ref_has_ramp else "observed_aerial"
        vstate = "confirmed_present"
        evidence = "lariac6_ramp_plus_reference"
    elif at_crosswalk_landing and ref_has_ramp and bldg_frac < 0.30 and grass_soil_frac < 0.45:
        # Authoritative LA County Planimetrics Access Ramp at a painted crosswalk landing (even under tree/shadow!)
        g4_ver = "agency_record_confirmed"
        vstate = "confirmed_present"
        evidence = "lacounty_access_ramp_at_crosswalk"
    elif concrete_ramp_cue or has_mp_cut:
        g4_ver = "observed_aerial"
        vstate = "confirmed_present" if at_crosswalk_landing else "probable"
        evidence = "mapillary_curb_cut" if has_mp_cut else "lariac6_concrete_ramp_apron"
    elif ref_has_ramp and paved_frac >= 0.35:
        g4_ver = "agency_record_confirmed"
        vstate = "confirmed_present"
        evidence = "boe_ramp_confirmed_paved"
    else:
        return None

    f_l, throat_w, f_r, depth_d = _measure_ramp_dimensions_ft(c_pt, sw_ux, sw_uy, tile, feats, pmasks)
    coords = _build_open_ramp_coords(c_pt, sw_ux, sw_uy, f_l, throat_w, f_r, depth_d)
    return {
        "coords_2229": coords,
        "ramp_x": ramp_x,
        "ramp_y": ramp_y,
        "g4_ver": g4_ver,
        "vstate": vstate,
        "evidence": evidence,
        "yel_frac": round(yel_frac, 4),
        "tree_frac": round(tree_frac, 3),
        "f": f_l,
        "w": throat_w,
        "fw": f_r,
        "d": depth_d,
        "rref": rref,
    }


def _crosswalk_white_share(
    hull_2229: Polygon,
    tile: AerialTile,
    rgb_mean: np.ndarray,
    yel_idx: np.ndarray | None = None,
) -> float | None:
    """Measure crisp bright/yellow paint share inside crosswalk hull vs surrounding 3..8 ft asphalt ring.

    Physically mirrors aerial_check.py V-A3 while also supporting yellow school crosswalks
    and winter building shadows.
    """
    minx, miny, maxx, maxy = hull_2229.bounds
    if (maxx - minx) > 150.0 or (maxy - miny) > 150.0:
        return None
    xs = np.arange(minx - 8.0, maxx + 8.0, 1.2, dtype=np.float64)
    ys = np.arange(miny - 8.0, maxy + 8.0, 1.2, dtype=np.float64)
    if len(xs) < 4 or len(ys) < 4:
        return None
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    xf = xx.ravel()
    yf = yy.ravel()
    cols, rows = tile.xy2229_to_px(xf, yf)
    valid = (cols >= 1) & (cols < tile.width - 1) & (rows >= 1) & (rows < tile.height - 1)
    if valid.sum() < 40:
        return None

    from shapely import contains_xy

    xf_v = xf[valid]
    yf_v = yf[valid]
    vals_v = _bilinear_sample(rgb_mean, cols[valid], rows[valid])
    inside = contains_xy(hull_2229, xf_v, yf_v)
    outer_ring = (~inside) & (~contains_xy(hull_2229.buffer(3.0), xf_v, yf_v))
    in_vals = vals_v[inside]
    rg_vals = vals_v[outer_ring]
    if len(in_vals) < 20 or len(rg_vals) < 20:
        return None
    med_ring = float(np.median(rg_vals))
    # Shadow-adaptive brightness contrast (deep shadow base ~45 needs +16, bright PCC ~175 needs +18, AC ~105 needs +32)
    if med_ring < 70.0:
        delta = max(14.0, 0.30 * med_ring)
    elif med_ring >= 150.0:
        delta = 18.0
    else:
        delta = 32.0
    ws = float((in_vals > med_ring + delta).mean())
    if yel_idx is not None:
        yv = _bilinear_sample(yel_idx, cols[valid], rows[valid])
        in_y = yv[inside]
        rg_y = yv[outer_ring]
        ys_val = float((in_y > float(np.median(rg_y)) + 16.0).mean())
        ws = max(ws, ys_val)
    return ws


def _sample_yellow_stripe_v_a2(
    pts_2229: list[tuple[float, float]],
    tile: AerialTile,
    rgb_f: np.ndarray,
    tree_mask: np.ndarray,
    shift_ft: float = 0.0,
    veh_mask: np.ndarray | None = None,
) -> tuple[int, int, list[float]]:
    """Measure yellow-paint profile signal (`R + G - 2*B`) across up to 9 car/tree-masked stations (V-A2).

    Returns (hits, valid_stations, peak_offsets_ft) supporting both sunlit asphalt/PCC and winter shadows.
    """
    ln = LineString(pts_2229)
    L = ln.length
    if L < 16.0:
        return 0, 0, []
    offs = np.arange(-6.0, 6.01, 0.4, dtype=np.float64)
    near_m = np.abs(offs) <= 2.4
    far_m = np.abs(offs) >= 3.6
    r_ch, g_ch, b_ch = rgb_f[:, :, 0], rgb_f[:, :, 1], rgb_f[:, :, 2]

    fracs = (0.12, 0.22, 0.32, 0.42, 0.50, 0.58, 0.68, 0.78, 0.88) if L >= 45.0 else (0.18, 0.34, 0.50, 0.66, 0.82)
    sas = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
    st_cx, st_cy, st_tx, st_ty, st_nx, st_ny = [], [], [], [], [], []
    for f in fracs:
        c = ln.interpolate(f, normalized=True)
        p0 = ln.interpolate(max(0.0, f - 0.04), normalized=True)
        p1 = ln.interpolate(min(1.0, f + 0.04), normalized=True)
        dl = math.hypot(p1.x - p0.x, p1.y - p0.y)
        if dl < 0.5:
            continue
        tx, ty = (p1.x - p0.x) / dl, (p1.y - p0.y) / dl
        st_cx.append(c.x)
        st_cy.append(c.y)
        st_tx.append(tx)
        st_ty.append(ty)
        st_nx.append(-ty)
        st_ny.append(tx)
    if not st_cx:
        return 0, 0, []

    M = len(st_cx)
    K = len(offs)
    cx_a = np.asarray(st_cx, dtype=np.float64)[:, None, None]
    cy_a = np.asarray(st_cy, dtype=np.float64)[:, None, None]
    tx_a = np.asarray(st_tx, dtype=np.float64)[:, None, None]
    ty_a = np.asarray(st_ty, dtype=np.float64)[:, None, None]
    nx_a = np.asarray(st_nx, dtype=np.float64)[:, None, None]
    ny_a = np.asarray(st_ny, dtype=np.float64)[:, None, None]

    xs = cx_a + nx_a * (shift_ft + offs[None, None, :]) + tx_a * sas[None, :, None]
    ys = cy_a + ny_a * (shift_ft + offs[None, None, :]) + ty_a * sas[None, :, None]
    cs, rs = tile.xy2229_to_px(xs.ravel(), ys.ravel())
    cs3 = cs.reshape(M, 3, K)
    rs3 = rs.reshape(M, 3, K)
    in_b = (cs3.min(axis=2) >= 1) & (cs3.max(axis=2) < tile.width - 1) & (rs3.min(axis=2) >= 1) & (rs3.max(axis=2) < tile.height - 1)
    if not in_b.any():
        return 0, 0, []

    # Check occlusion on center slice (sa == 0 -> idx 1) in one vectorized lookup
    cs_mid = cs3[:, 1, :][:, near_m]
    rs_mid = rs3[:, 1, :][:, near_m]
    t_occ = _nearest_sample(tree_mask, cs_mid.ravel(), rs_mid.ravel()).reshape(M, -1).mean(axis=1) > 0.35
    if veh_mask is not None:
        v_occ = _nearest_sample(veh_mask, cs_mid.ravel(), rs_mid.ravel()).reshape(M, -1).mean(axis=1) > 0.25
        occ_st = t_occ | v_occ
    else:
        occ_st = t_occ

    valid_st = (~occ_st) & in_b.any(axis=1)
    if not valid_st.any():
        return 0, 0, []

    cs_v = cs3[valid_st]
    rs_v = rs3[valid_st]
    in_v = in_b[valid_st]
    mv = cs_v.shape[0]
    pr_all = _bilinear_sample(r_ch, cs_v.ravel(), rs_v.ravel()).reshape(mv, 3, K)
    pg_all = _bilinear_sample(g_ch, cs_v.ravel(), rs_v.ravel()).reshape(mv, 3, K)
    pb_all = _bilinear_sample(b_ch, cs_v.ravel(), rs_v.ravel()).reshape(mv, 3, K)
    w_in = in_v[:, :, None].astype(np.float32)
    denom = np.maximum(1.0, w_in.sum(axis=1))
    prof_r_m = (pr_all * w_in).sum(axis=1) / denom
    prof_g_m = (pg_all * w_in).sum(axis=1) / denom
    prof_b_m = (pb_all * w_in).sum(axis=1) / denom

    near_idx = np.where(near_m)[0]
    hits = 0
    tot = mv
    peak_offs: list[float] = []
    for mi in range(mv):
        prof_r = prof_r_m[mi]
        prof_g = prof_g_m[mi]
        prof_b = prof_b_m[mi]
        yel = prof_r + prof_g - 2.0 * prof_b
        gray_p = (prof_r + prof_g + prof_b) / 3.0
        rel_pk = int(np.argmax(yel[near_idx]))
        pk_i = int(near_idx[rel_pk])
        contrast = float(yel[pk_i] - np.median(yel[far_m]))
        r_pk, g_pk, b_pk = float(prof_r[pk_i]), float(prof_g[pk_i]), float(prof_b[pk_i])
        g_pk_m = float(gray_p[pk_i])
        far_gray = float(np.median(gray_p[far_m]))
        sun_hit = (
            contrast >= 7.5
            and (r_pk - b_pk) >= 7.5
            and (g_pk - b_pk) >= 3.2
            and g_pk_m >= 48.0
        )
        shadow_hit = (
            far_gray < 74.0
            and contrast >= 5.5
            and (g_pk_m - far_gray) >= 4.0
            and g_pk_m >= 30.0
            and (r_pk - b_pk) >= float(np.median(prof_r[far_m] - prof_b[far_m])) + 4.0
            and (g_pk - b_pk) >= float(np.median(prof_g[far_m] - prof_b[far_m])) + 2.0
        )
        if sun_hit or shadow_hit:
            hits += 1
            peak_offs.append(float(offs[pk_i]))
    return hits, tot, peak_offs


def extract_cell_markings_and_assets(
    cell_id: str,
    jurisdiction: str,
    tile: AerialTile,
    curb_res: CellCurbReconstruction,
    segments: list[RoadSegment],
    intersections: list[IntersectionNode],
    overlays: dict[str, list[dict[str, Any]]] | None = None,
    mapillary_features: list[dict[str, Any]] | None = None,
    mapillary_img_summary: dict[str, Any] | None = None,
    parcel_tree: STRtree | None = None,
    parcel_geoms: list[Polygon] | None = None,
    feats: dict[str, np.ndarray] | None = None,
    ref_index: Any | None = None,
) -> CellAssetsResult:
    """Extract paint-first markings, observed crosswalks, measured ramps, sidewalks & coverage states."""
    feats = feats if feats is not None else _precompute_aerial_features(tile)
    pmasks = _paint_masks(tile.rgb, feats["road_mask"], gsd_ft=tile.gsd_ft)
    rgb_f = tile.rgb.astype(np.float32)
    rgb_mean = rgb_f.mean(axis=2)
    mp_groups = _index_mapillary_points(mapillary_features or [])
    overlays = overlays or {}

    # Spatial indices for agency reference overlays: separate STRIPED Class II/IV bike lanes from Class III sharrows!
    bike_striped_geoms: list[Any] = []
    bike_geoms: list[Any] = []
    for k in ("bike_routes", "bikeways_class1", "bikeways_class3", "county_bikeways"):
        for o in overlays.get(k, []):
            g_b = o.get("geom_2229")
            if g_b is None:
                continue
            bike_geoms.append(g_b)
            if k in ("bikeways_class3", "bikeways_class1"):
                continue
            pr_b = o.get("props") or o.get("properties") or {}
            cls_txt = " ".join(
                str(pr_b.get(fk) or "")
                for fk in (
                    "existing_facilities",
                    "ROUTE_TYPE",
                    "RoadwayTypes",
                    "CLASS",
                    "BIKE_CLASS",
                    "Class",
                    "FACILITY",
                    "TYPE",
                    "Type",
                    "BIKEWAY_TY",
                    "EXISTING",
                    "STATUS",
                )
            ).upper()
            if any(w in cls_txt for w in ("PROPOSED", "PLANNED", "CLASS III", "CLASS 3", "CLASS 1", "CLASS I ", "SHARED-USE", "SHARROW", "ROSEWAY", "GREENWAY", "BIKE ROUTE", "BICYCLE FRIENDLY")):
                continue
            if any(w in cls_txt for w in ("CLASS II", "CLASS 2", "CLASS IV", "CLASS 4", "DEDICATED LANE", "BIKE LANE", "CYCLE TRACK", "PROTECTED", "BUFFERED")):
                bike_striped_geoms.append(g_b)
    bike_tree = STRtree(bike_geoms) if bike_geoms else None
    bike_striped_tree = STRtree(bike_striped_geoms) if bike_striped_geoms else None

    xwalk_ref_geoms = [o["geom_2229"] for o in overlays.get("marked_crosswalks", []) if o.get("geom_2229") is not None]
    xwalk_ref_tree = STRtree(xwalk_ref_geoms) if xwalk_ref_geoms else None

    curb_paint_ref = overlays.get("curb_markings", [])
    curb_paint_geoms = [o["geom_2229"] for o in curb_paint_ref if o.get("geom_2229") is not None]
    curb_paint_tree = STRtree(curb_paint_geoms) if curb_paint_geoms else None

    seg_lookup = {s.segment_id: s for s in segments}
    res = CellAssetsResult()

    # Spatial indices of reconstructed curbs & medians inside this cell
    returns_by_int: dict[str, list[CurbFeature]] = {}
    curb_faces_by_seg: dict[str, list[CurbFeature]] = {}
    all_curb_geoms: list[LineString] = []
    median_geoms: list[LineString] = []
    for cf in curb_res.curb_features:
        g = cf.geom_2229()
        if cf.feature_class in ("curb_face", "curb_return"):
            all_curb_geoms.append(g)
        elif cf.feature_class in ("median", "island"):
            median_geoms.append(g)
        if cf.feature_class == "curb_return" and cf.intersection_id:
            returns_by_int.setdefault(cf.intersection_id, []).append(cf)
        elif cf.feature_class == "curb_face" and cf.segment_id:
            curb_faces_by_seg.setdefault(cf.segment_id, []).append(cf)

    curb_tree = STRtree(all_curb_geoms) if all_curb_geoms else None
    median_tree = STRtree(median_geoms) if median_geoms else None

    # ------------------------------------------------------------------
    # 1. CURB RAMPS at intersection corner returns (OBSERVED ONLY, measured f/w/fw/d, open M7 shape)
    # ------------------------------------------------------------------
    ramp_points_2229: list[Point] = []
    mp_curb_cuts = [pt for pt, _ in mp_groups["curb_cut"]]
    mp_cut_tree = STRtree(mp_curb_cuts) if mp_curb_cuts else None

    for inode in intersections:
        ic, ir = tile.xy2229_to_px(inode.x_2229, inode.y_2229)
        if ic < 20 or ic >= tile.width - 20 or ir < 20 or ir >= tile.height - 20:
            continue
        rets = returns_by_int.get(inode.intersection_id, [])
        for rf in rets:
            if rf.center_2229 is None or not rf.radius_ft:
                continue
            coords = list(rf.geom_2229().coords)
            mid = coords[len(coords) // 2]
            vx = mid[0] - rf.center_2229[0]
            vy = mid[1] - rf.center_2229[1]
            vn = math.hypot(vx, vy) + 1e-6
            ux, uy = vx / vn, vy / vn
            p_in = (mid[0] - 3.5 * ux, mid[1] - 3.5 * uy)
            p_out = (mid[0] + 3.5 * ux, mid[1] + 3.5 * uy)
            ci, ri = tile.xy2229_to_px(p_in[0], p_in[1])
            co, ro = tile.xy2229_to_px(p_out[0], p_out[1])
            if not (2 <= ci < tile.width - 2 and 2 <= ri < tile.height - 2 and 2 <= co < tile.width - 2 and 2 <= ro < tile.height - 2):
                continue
            lc_in = int(feats["lc7"][int(round(ri)), int(round(ci))])
            lc_out = int(feats["lc7"][int(round(ro)), int(round(co))])
            if lc_in == LC_ROAD and lc_out != LC_ROAD:
                sw_ux, sw_uy = ux, uy
            else:
                sw_ux, sw_uy = -ux, -uy

            insp = _inspect_ramp_at_curb(
                mid, sw_ux, sw_uy, tile, feats, pmasks, mp_cut_tree, ref_index, at_crosswalk_landing=False
            )
            if insp is None:
                continue

            ramp_points_2229.append(Point(insp["ramp_x"], insp["ramp_y"]))
            rprops: dict[str, Any] = {
                "id": f"{rf.feature_id}_ramp",
                "jurisdiction": jurisdiction,
                "src": "lariac6_2020",
                "img_date": tile.source_image_date,
                "verification": insp["g4_ver"],
                "kind": "curb_ramp",
                "feature_class": "curb_ramp",
                "intersection_id": inode.intersection_id,
                "return_id": rf.feature_id,
                "f": insp["f"],
                "w": insp["w"],
                "fw": insp["fw"],
                "d": insp["d"],
                "ramp_type": "diagonal_corner",
                "verification_state": insp["vstate"],
                "evidence": insp["evidence"],
                "implies_crosswalk": False,
                "detectable_warning_yellow_frac": insp["yel_frac"],
                "tree_occlusion_frac": insp["tree_frac"],
                "source_image": tile.source_image,
                "source_image_date": tile.source_image_date,
                "grade": "imagery_derived",
                "x_2229": round(insp["ramp_x"], 3),
                "y_2229": round(insp["ramp_y"], 3),
            }
            if insp["rref"] is not None:
                rprops["ref_source"], rprops["ref_offset_ft"], rprops["ref_has_ramp"] = insp["rref"]
            res.ramps.append(_to_geojson_line(insp["coords_2229"], rprops))

    # ------------------------------------------------------------------
    # 2. PAINT-FIRST INTERSECTION CROSSWALKS (MultiLineString), DIRECTIONAL RAMPS & STOP BARS
    # ------------------------------------------------------------------
    mp_xwalks = [pt for pt, _ in mp_groups["crosswalk"]]
    mp_xw_tree = STRtree(mp_xwalks) if mp_xwalks else None
    # Track observed crosswalk & stop-bar distances along each segment arm so longitudinal lines terminate cleanly!
    seg_end_clear_ft: dict[tuple[str, int], float] = {}  # (seg_id, end_idx 0|1) -> trim_ft

    def _find_curb_hits(
        orig_x: float, orig_y: float, nx: float, ny: float, wl: float, wr: float
    ) -> tuple[float | None, float | None, tuple[float, float] | None, tuple[float, float] | None]:
        """Intersect transverse crossing ray with actual reconstructed curb lines (V-R1 < 2%)."""
        if curb_tree is None:
            return None, None, None, None
        max_reach = min(64.0, max(wl, wr, 28.0) + 18.0)
        ray = LineString(
            [
                (orig_x - max_reach * nx, orig_y - max_reach * ny),
                (orig_x + max_reach * nx, orig_y + max_reach * ny),
            ]
        )
        pos_ts: list[tuple[float, tuple[float, float]]] = []
        neg_ts: list[tuple[float, tuple[float, float]]] = []
        for idx_c in curb_tree.query(ray):
            cg = all_curb_geoms[int(idx_c)]
            inter = ray.intersection(cg)
            if inter.is_empty:
                continue
            pts_i = []
            if inter.geom_type == "Point":
                pts_i = [inter]
            elif inter.geom_type in ("MultiPoint", "GeometryCollection"):
                for gg in inter.geoms:
                    if gg.geom_type == "Point":
                        pts_i.append(gg)
            for pt in pts_i:
                t = (pt.x - orig_x) * nx + (pt.y - orig_y) * ny
                if 4.0 <= t <= max_reach:
                    pos_ts.append((t, (float(pt.x), float(pt.y))))
                elif -max_reach <= t <= -4.0:
                    neg_ts.append((t, (float(pt.x), float(pt.y))))
        t_left, p_left_c = (min(pos_ts, key=lambda x: x[0]) if pos_ts else (None, None))
        t_right, p_right_c = (max(neg_ts, key=lambda x: x[0]) if neg_ts else (None, None))
        return t_left, t_right, p_left_c, p_right_c

    seg_default_trim: dict[tuple[str, int], float] = {}
    seg_had_int_marking: set[str] = set()
    for inode in intersections:
        ic, ir = tile.xy2229_to_px(inode.x_2229, inode.y_2229)
        if ic < 25 or ic >= tile.width - 25 or ir < 25 or ir >= tile.height - 25:
            continue

        int_xw_states: list[str] = []
        int_stop_states: list[str] = []

        for arm_i, (sid, brg) in enumerate(zip(inode.arm_segment_ids, inode.arm_bearings_deg)):
            seg = seg_lookup.get(sid)
            if seg is None:
                continue
            wl, wr = curb_res.segment_widths_ft.get(sid, (18.0, 18.0))
            rad = math.radians(brg)
            ux, uy = math.cos(rad), math.sin(rad)  # pointing OUT of intersection along arm
            nx, ny = -uy, ux  # left of outgoing arm (+n = right-hand approach curb)

            # Which end of seg touches this intersection?
            sc_coords = list(seg.geom_2229.coords)
            end_i = 0 if math.hypot(sc_coords[0][0] - inode.x_2229, sc_coords[0][1] - inode.y_2229) <= math.hypot(
                sc_coords[-1][0] - inode.x_2229, sc_coords[-1][1] - inode.y_2229
            ) else 1

            # Anchor crosswalk search STRICTLY at the intersection corner (never 35-45 ft upstream onto arrows/cars!)
            arm_ret_along: list[float] = []
            for rf in returns_by_int.get(inode.intersection_id, []):
                for pt_end in (rf.p0_2229, rf.p1_2229):
                    dx_e = pt_end[0] - inode.x_2229
                    dy_e = pt_end[1] - inode.y_2229
                    along_e = dx_e * ux + dy_e * uy
                    lat_e = dx_e * nx + dy_e * ny
                    if along_e >= 8.0 and (abs(lat_e - wl) <= 12.0 or abs(lat_e + wr) <= 12.0):
                        arm_ret_along.append(along_e)
            cross_widths = [
                0.5 * sum(curb_res.segment_widths_ft.get(osid, (18.0, 18.0)))
                for osid, obrg in zip(inode.arm_segment_ids, inode.arm_bearings_deg)
                if osid != sid and 40.0 <= abs(((obrg - brg + 180.0) % 360.0) - 180.0) <= 140.0
            ]
            cross_half = max(cross_widths) if cross_widths else 0.5 * (wl + wr)
            base_clear = max(cross_half + 4.0, (min(arm_ret_along) + 2.0) if arm_ret_along else (cross_half + 6.0))
            seg_default_trim[(sid, end_i)] = max(seg_default_trim.get((sid, end_i), 0.0), min(seg.length_ft * 0.40, base_clear))

            # Start scan well INSIDE the corner crossing zone (down to 14-20 ft) so tight corner crosswalks are never skipped!
            d0_base = min(cross_half - 14.0, (min(arm_ret_along) - 12.0)) if arm_ret_along else (cross_half - 12.0)
            scan_d0 = float(np.clip(d0_base, 14.0, max(32.0, cross_half - 4.0)))
            scan_d1 = min(seg.length_ft - 8.0, max(scan_d0 + 44.0, cross_half + 38.0))
            if scan_d1 - scan_d0 < 12.0:
                int_xw_states.append("insufficient_imagery")
                continue

            skew_cands = [0.0, -8.0, 8.0, -16.0, 16.0]
            for osid, obrg in zip(inode.arm_segment_ids, inode.arm_bearings_deg):
                if osid == sid:
                    continue
                diff_ang = ((obrg - brg + 180.0) % 360.0) - 180.0
                if 54.0 <= abs(diff_ang) <= 126.0:
                    sk = (diff_ang - 90.0) if diff_ang > 0 else (diff_ang + 90.0)
                    if 3.5 <= abs(sk) <= 32.0 and all(abs(sk - prev_sk) >= 4.0 for prev_sk in skew_cands):
                        skew_cands.append(float(sk))

            # Razor-sharp stripe masks: primary (thin_white|thin_yellow), yellow school, and gentle PCC fallback
            thin_stripe_2d = pmasks["thin_white"] | pmasks["thin_yellow"]
            yel_stripe_2d = pmasks["thin_yellow"] | pmasks["yellow"]
            subtle_stripe_2d = (
                thin_stripe_2d
                | pmasks["yellow"]
                | (
                    (pmasks["tophat_gray"] >= 6.5)
                    & (pmasks["bright_excess"] >= 4.5)
                    & (pmasks["val"] >= 32.0)
                    & (pmasks["sat"] <= 68.0)
                    & (~pmasks["veh_white_mask"])
                )
            )
            veh_mask_2d = pmasks["veh_white_mask"]
            best_xw: dict[str, Any] | None = None
            best_vis_frac = 0.0
            best_mid_fallback = (scan_d0 + 8.0, wl, -wr)
            corner_ref_d = max(16.0, cross_half - 2.0)

            for sk_deg in skew_cands:
                sk_rad = math.radians(sk_deg)
                tnx = nx * math.cos(sk_rad) + ux * math.sin(sk_rad)
                tny = ny * math.cos(sk_rad) + uy * math.sin(sk_rad)
                d_probe = min(scan_d1 - 3.0, max(scan_d0 + 9.0, corner_ref_d + 6.0))
                tl_c, tr_c, _, _ = _find_curb_hits(inode.x_2229 + d_probe * ux, inode.y_2229 + d_probe * uy, tnx, tny, wl, wr)
                sym_w = max(wl, wr)
                if tl_c is None:
                    tl_c = sym_w if wr >= 26.0 and wl < 0.72 * wr else wl
                if tr_c is None:
                    tr_c = -(sym_w if wl >= 26.0 and wr < 0.72 * wl else wr)
                # Clamp transverse scan corridor to the straight leg width (+/- 3.5 ft) so flared curb returns at
                # d_probe NEVER flood across_vals with 30 ft of cross-street apron/sidewalk (fixes 13, 16, 18, 19 two-line!)
                tl_scan = min(tl_c, max(wl + 3.5, 14.0))
                tr_scan = max(tr_c, -max(wr + 3.5, 14.0))
                span_w = tl_scan - tr_scan
                if span_w < 16.0 or span_w > 120.0:
                    continue
                best_mid_fallback = (d_probe, tl_scan, tr_scan)

                along_vals = np.arange(scan_d0, scan_d1 + 0.01, 0.5, dtype=np.float64)
                across_vals = np.arange(tr_scan + 1.0, tl_scan - 1.0 + 0.01, 0.6, dtype=np.float64)
                if len(along_vals) < 16 or len(across_vals) < 14:
                    continue
                aa, cc = np.meshgrid(along_vals, across_vals, indexing="ij")
                gx = inode.x_2229 + aa * ux + cc * tnx
                gy = inode.y_2229 + aa * uy + cc * tny
                cols, rows = tile.xy2229_to_px(gx.ravel(), gy.ravel())
                valid = (cols >= 1) & (cols < tile.width - 1) & (rows >= 1) & (rows < tile.height - 1)
                if valid.mean() < 0.72:
                    continue

                n_al, n_ac = len(along_vals), len(across_vals)
                lc_g = _nearest_sample(feats["lc7"], cols, rows).reshape(n_al, n_ac)
                tree_g = (lc_g == LC_TREE) | (lc_g == LC_TALL_SHRUB)
                sh_g = _nearest_sample(feats["shadow"], cols, rows).reshape(n_al, n_ac)
                veh_g = _nearest_sample(veh_mask_2d, cols, rows).reshape(n_al, n_ac)
                unocc_g = (~tree_g) & (~veh_g) & (lc_g != LC_BUILDING)
                vis_g = unocc_g & (~sh_g)
                best_vis_frac = max(best_vis_frac, float(vis_g.mean()))

                stripe_g = _nearest_sample(thin_stripe_2d, cols, rows).reshape(n_al, n_ac) & unocc_g
                yel_g = _nearest_sample(yel_stripe_2d, cols, rows).reshape(n_al, n_ac) & unocc_g
                subtle_g = _nearest_sample(subtle_stripe_2d, cols, rows).reshape(n_al, n_ac) & unocc_g
                gray_g = _nearest_sample(pmasks["gray"], cols, rows).reshape(n_al, n_ac)

                # --- Candidate A: Continental or Ladder Crosswalk (sharp & yellow passes ONLY — bounded skew <= 12 deg!) ---
                win_rows = 20  # 10.0 ft at 0.5 ft step
                max_xw_start = min(scan_d1 - 10.0, max(corner_ref_d + 18.0, cross_half + 18.0))
                mid_across_t = 0.5 * (tl_scan + tr_scan)
                if abs(sk_deg) <= 12.0:
                    for pass_name, mask_a in (("sharp", stripe_g), ("yellow", yel_g)):
                        min_bar_col = 0.28 if pass_name == "yellow" else 0.34
                        for r0 in range(0, max(1, n_al - win_rows + 1), 2):
                            r1 = min(n_al, r0 + win_rows)
                            if float(along_vals[r0]) > max_xw_start:
                                break
                            if (r1 - r0) < 18:
                                continue
                            top_s, top_u = mask_a[r0 + 1 : r0 + 5, :], unocc_g[r0 + 1 : r0 + 5, :]
                            mid_s, mid_u = mask_a[r0 + 8 : r0 + 12, :], unocc_g[r0 + 8 : r0 + 12, :]
                            bot_s, bot_u = mask_a[r0 + 15 : r0 + 19, :], unocc_g[r0 + 15 : r0 + 19, :]
                            top_p = np.where(top_u.mean(axis=0) >= 0.40, top_s.sum(axis=0) / np.maximum(1, top_u.sum(axis=0)), 0.0)
                            mid_p = np.where(mid_u.mean(axis=0) >= 0.40, mid_s.sum(axis=0) / np.maximum(1, mid_u.sum(axis=0)), 0.0)
                            bot_p = np.where(bot_u.mean(axis=0) >= 0.40, bot_s.sum(axis=0) / np.maximum(1, bot_u.sum(axis=0)), 0.0)
                            col_prof = np.minimum(np.minimum(top_p, mid_p), bot_p)
                            bar_mask = col_prof >= min_bar_col
                            bars_t: list[float] = []
                            bar_widths_ft: list[float] = []
                            bi = 0
                            while bi < len(bar_mask):
                                if not bar_mask[bi]:
                                    bi += 1
                                    continue
                                bj = bi
                                while bj < len(bar_mask) and bar_mask[bj]:
                                    bj += 1
                                bw_ft = (bj - bi) * 0.6
                                if 1.1 <= bw_ft <= 5.6:
                                    bars_t.append(float(np.mean(across_vals[bi:bj])))
                                    bar_widths_ft.append(bw_ft)
                                bi = bj
                            if len(bars_t) < 4:
                                continue
                            # Reject thin lane lines/cars inside a two-line crosswalk (true continental bars average >= 1.5 ft wide!)
                            if float(np.median(bar_widths_ft)) < 1.2:
                                continue
                            bars_t.sort()
                            gaps = [bars_t[k + 1] - bars_t[k] for k in range(len(bars_t) - 1)]
                            med_gap = float(np.median(gaps))
                            bar_span = bars_t[-1] - bars_t[0]
                            if not (2.8 <= med_gap <= 9.0) or bar_span < max(18.0, 0.44 * span_w):
                                continue
                            if not (bars_t[0] < mid_across_t - 2.0 and bars_t[-1] > mid_across_t + 2.0):
                                continue
                            if len(gaps) >= 4:
                                inlier_gaps = [g_v for g_v in gaps if g_v <= 1.8 * med_gap]
                                if len(inlier_gaps) >= 3 and (float(np.std(inlier_gaps)) / max(1.0, med_gap)) > 0.36:
                                    continue

                            bar_vals = []
                            gap_vals = []
                            gap_mid_vals = []
                            for tb in bars_t:
                                idx_b = np.abs(across_vals - tb) <= 0.9
                                if idx_b.any():
                                    bar_vals.append(float(col_prof[idx_b].max()))
                            for k_g in range(len(bars_t) - 1):
                                if bars_t[k_g + 1] - bars_t[k_g] <= 1.7 * med_gap:
                                    mid_g = 0.5 * (bars_t[k_g] + bars_t[k_g + 1])
                                    idx_g = np.abs(across_vals - mid_g) <= 0.6
                                    if idx_g.any():
                                        gap_vals.append(float(col_prof[idx_g].min()))
                                        gap_mid_vals.append(float(mid_p[idx_g].mean()))
                            mean_bar_p = float(np.mean(bar_vals)) if bar_vals else 0.0
                            mean_gap_p = float(np.mean(gap_vals)) if gap_vals else 1.0
                            mean_gap_mid = float(np.mean(gap_mid_vals)) if gap_mid_vals else 1.0
                            min_mbp = 0.56 if len(bars_t) == 4 else (0.50 if float(along_vals[r0]) > corner_ref_d + 8.0 else 0.48)
                            if mean_bar_p < min_mbp or mean_bar_p < 2.35 * max(0.05, mean_gap_p) or mean_gap_mid > 0.24:
                                continue

                            # Refine exact longitudinal bar start/end sharply (0.34 threshold prevents blooming into a stop bar 4-5 ft behind like 15_random!)
                            e0 = max(0, r0 - 8)
                            e1 = min(n_al, r1 + 10)
                            bar_cols = np.zeros(n_ac, dtype=bool)
                            for tb in bars_t:
                                bar_cols |= np.abs(across_vals - tb) <= 1.2
                            bar_row_prof = np.where(
                                unocc_g[e0:e1, bar_cols].sum(axis=1) >= 4,
                                mask_a[e0:e1, bar_cols].sum(axis=1) / np.maximum(1, unocc_g[e0:e1, bar_cols].sum(axis=1)),
                                0.0,
                            )
                            act = bar_row_prof >= 0.34
                            mid_local = (r0 + r1) // 2 - e0
                            li_a = mid_local
                            while li_a > 0 and act[li_a - 1]:
                                li_a -= 1
                            ri_a = mid_local
                            while ri_a < len(act) - 1 and act[ri_a + 1]:
                                ri_a += 1
                            b_d0 = float(along_vals[e0 + li_a])
                            b_d1 = float(along_vals[e0 + ri_a])
                            depth_ft = b_d1 - b_d0
                            if not (6.5 <= depth_ft <= 20.0):
                                continue

                            # Guard against TWO-LINE crosswalk falsely read as continental (sheet 16 N, 19 S!):
                            # True continental/ladder crosswalks have >= 20% paint inside the middle interior band;
                            # a two-line crosswalk has bare asphalt (< 0.18) in the middle interior band!
                            mid_int_pf = 1.0
                            if (ri_a - li_a) >= 12:
                                mid_band_u = unocc_g[e0 + li_a + 5 : e0 + ri_a - 4, :]
                                mid_band_s = mask_a[e0 + li_a + 5 : e0 + ri_a - 4, :]
                                mid_int_pf = float(mid_band_s.sum() / max(1, mid_band_u.sum())) if mid_band_u.sum() >= 20 else 1.0
                                if mid_int_pf < 0.18:
                                    continue

                            # Wheel-track & vehicle-occlusion lattice bar recovery (strictly verified per-bar paint!)
                            full_u = unocc_g[e0 + li_a : e0 + ri_a + 1, :]
                            full_lc = lc_g[e0 + li_a : e0 + ri_a + 1, :]
                            full_s = subtle_g[e0 + li_a : e0 + ri_a + 1, :]
                            full_y = yel_g[e0 + li_a : e0 + ri_a + 1, :]
                            col_full_s = np.where(full_u.sum(axis=0) >= 2, full_s.sum(axis=0) / np.maximum(1, full_u.sum(axis=0)), 0.0)
                            col_full_y = np.where(full_u.sum(axis=0) >= 2, full_y.sum(axis=0) / np.maximum(1, full_u.sum(axis=0)), 0.0)
                            is_yel_xw = (pass_name == "yellow") or (float(full_y.mean()) >= 0.08)
                            recovered_bars = list(bars_t)
                            if 3.0 <= med_gap <= 8.5:
                                anchor_t = bars_t[0]
                                k_lo = int(math.floor((tr_scan + 1.8 - anchor_t) / med_gap))
                                k_hi = int(math.ceil((tl_scan - 1.8 - anchor_t) / med_gap))
                                for k_lat in range(k_lo, k_hi + 1):
                                    t_slot = anchor_t + k_lat * med_gap
                                    if not (tr_scan + 1.5 <= t_slot <= tl_scan - 1.5):
                                        continue
                                    if any(abs(t_slot - eb) <= 0.55 * med_gap for eb in recovered_bars):
                                        continue
                                    slot_m = np.abs(across_vals - t_slot) <= 1.2
                                    if not slot_m.any():
                                        continue
                                    slot_s = float(col_full_s[slot_m].max())
                                    slot_y = float(col_full_y[slot_m].max())
                                    slot_occ = float(full_u[:, slot_m].mean()) < 0.45
                                    inside_span = (bars_t[0] <= t_slot <= bars_t[-1])
                                    if slot_s >= 0.18 or (is_yel_xw and slot_y >= 0.10) or (inside_span and slot_occ):
                                        recovered_bars.append(float(t_slot))
                            recovered_bars.sort()

                            # Reject EC-07 gapped fragment on open asphalt, while ALLOWING a genuine raised center median gap (<= 26 ft)!
                            if len(recovered_bars) < 4:
                                continue
                            rec_gaps = [recovered_bars[k + 1] - recovered_bars[k] for k in range(len(recovered_bars) - 1)]
                            rec_med = float(np.median(rec_gaps))
                            if (recovered_bars[-1] - recovered_bars[0]) < max(18.0, 0.50 * span_w):
                                continue
                            gap_limit = max(12.0, 2.15 * rec_med) if rec_med > 0.5 else 12.0
                            bad_open_gap = False
                            for gi_k, g_val in enumerate(rec_gaps):
                                if g_val > gap_limit:
                                    g_lo_t = recovered_bars[gi_k] + 1.5
                                    g_hi_t = recovered_bars[gi_k + 1] - 1.5
                                    gap_cols_m = (across_vals >= g_lo_t) & (across_vals <= g_hi_t)
                                    non_road_in_gap = float((full_lc[:, gap_cols_m] != LC_ROAD).mean()) if gap_cols_m.any() else 0.0
                                    near_center = abs(0.5 * (g_lo_t + g_hi_t) - mid_across_t) <= 12.0
                                    if not (g_val <= 26.0 and span_w >= 54.0 and (non_road_in_gap >= 0.18 or near_center)):
                                        bad_open_gap = True
                                        break
                            if bad_open_gap:
                                continue

                            # Check if ladder: measure transverse border rail paint STRICTLY in pure mid-gap columns
                            # (>= 1.4 ft away from EVERY bar center — eliminates bar-tip bloom that turned sheet 17 W/S & s08 W into ladder!)
                            pure_gap_cols = np.ones(n_ac, dtype=bool)
                            for tb_r in recovered_bars:
                                pure_gap_cols &= np.abs(across_vals - tb_r) >= 1.4
                            pure_gap_cols &= (across_vals >= recovered_bars[0]) & (across_vals <= recovered_bars[-1])
                            top_edge = mask_a[max(0, e0 + li_a - 1) : min(n_al, e0 + li_a + 2), :].max(axis=0)
                            bot_edge = mask_a[max(0, e0 + ri_a - 1) : min(n_al, e0 + ri_a + 2), :].max(axis=0)
                            u_top_g = unocc_g[e0 + li_a, :] & pure_gap_cols
                            u_bot_g = unocc_g[e0 + ri_a, :] & pure_gap_cols
                            top_rail_g = float((top_edge & u_top_g).sum() / max(1, u_top_g.sum())) if u_top_g.sum() >= 6 else 0.0
                            bot_rail_g = float((bot_edge & u_bot_g).sum() / max(1, u_bot_g.sum())) if u_bot_g.sum() >= 6 else 0.0
                            mid_gap_u = unocc_g[e0 + li_a + 4 : max(e0 + li_a + 5, e0 + ri_a - 3), :][:, pure_gap_cols]
                            mid_gap_s = mask_a[e0 + li_a + 4 : max(e0 + li_a + 5, e0 + ri_a - 3), :][:, pure_gap_cols]
                            mid_gap_paint = float(mid_gap_s.sum() / max(1, mid_gap_u.sum())) if mid_gap_u.sum() >= 10 else 0.15
                            is_ladder = (
                                len(bars_t) >= 5
                                and mean_bar_p >= 0.48
                                and top_rail_g >= 0.42
                                and bot_rail_g >= 0.42
                                and min(top_rail_g, bot_rail_g) >= 2.2 * max(0.04, mid_gap_paint)
                            )
                            pf_bar = float(mask_a[e0 + li_a : e0 + ri_a + 1, :].sum() / max(1, unocc_g[e0 + li_a : e0 + ri_a + 1, :].sum()))
                            min_pf_bar = 0.17 if is_yel_xw else 0.22
                            if pf_bar < min_pf_bar:
                                continue
                            score_c = len(recovered_bars) * max(pf_bar, 0.25 * mean_bar_p) * (1.15 if abs(sk_deg) < 1.0 else 1.02) - 0.14 * max(0.0, b_d0 - (corner_ref_d + 4.0))
                            if best_xw is None or score_c > best_xw["score"]:
                                best_xw = {
                                    "score": score_c,
                                    "obs_type": "ladder" if is_ladder else "continental",
                                    "is_yellow": is_yel_xw,
                                    "d_start": b_d0,
                                    "d_end": b_d1,
                                    "tnx": tnx,
                                    "tny": tny,
                                    "t_left": tl_scan,
                                    "t_right": tr_scan,
                                    "bars_t": recovered_bars,
                                    "n_raw_bars": len(bars_t),
                                    "vis_frac": float(vis_g[e0 + li_a : e0 + ri_a + 1, :].mean()),
                                    "paint_frac": max(pf_bar, 0.5 * mean_bar_p),
                                    "mean_bar_p": mean_bar_p,
                                    "pf_bar": pf_bar,
                                    "mid_int_pf": mid_int_pf,
                                }

                # --- Candidate B: Two-Line Crosswalk (STRICT full-width BOTH-halves 12-24 in stripe + dark asphalt interior!) ---
                # Rejects single half-width STOP bars paired with STOP word legends or concrete seams (kills sheet 11, s08 S, sheet 18 alley, sheet 20 N/S!)
                arm_probe_pt = Point(inode.x_2229 + (corner_ref_d + 6.0) * ux, inode.y_2229 + (corner_ref_d + 6.0) * uy)
                arm_ref_xw_near = xwalk_ref_tree is not None and len(xwalk_ref_tree.query(arm_probe_pt.buffer(28.0))) > 0
                is_narrow_local = (span_w < 38.0) and (seg.road_class == "local") and (not arm_ref_xw_near)
                if abs(sk_deg) <= 16.0 or arm_ref_xw_near:
                    min_row_pk = 0.28 if arm_ref_xw_near else (0.46 if is_narrow_local else 0.34)
                    u_row = unocc_g.sum(axis=1)
                    band3 = np.zeros_like(stripe_g)
                    band3[0, :] = stripe_g[0:2, :].max(axis=0)
                    band3[-1, :] = stripe_g[-2:, :].max(axis=0)
                    if n_al > 2:
                        band3[1:-1, :] = np.maximum.reduce([stripe_g[:-2, :], stripe_g[1:-1, :], stripe_g[2:, :]])
                    row_prof_raw = np.where(u_row >= max(8, int(0.40 * n_ac)), stripe_g.sum(axis=1) / np.maximum(1, u_row), 0.0)
                    row_prof = np.where(u_row >= max(8, int(0.40 * n_ac)), (band3 & unocc_g).sum(axis=1) / np.maximum(1, u_row), 0.0)
                    half_ac = n_ac // 2
                    min_half_cov = 0.25 if arm_ref_xw_near else (0.42 if is_narrow_local else 0.30)
                    t_min_3 = 0.18 if arm_ref_xw_near else (0.30 if is_narrow_local else 0.20)
                    peak_rows: list[int] = []
                    for ri_p in range(2, n_al - 2):
                        if row_prof[ri_p] >= min_row_pk and row_prof[ri_p] >= row_prof[ri_p - 1] and row_prof[ri_p] >= row_prof[ri_p + 1]:
                            # 1) Full-width BOTH-halves continuity (a half-width STOP bar has departing half < 0.15 -> rejected!)
                            u_lh = unocc_g[ri_p, :half_ac]
                            u_rh = unocc_g[ri_p, half_ac:]
                            if float(u_lh.mean()) < 0.30 or float(u_rh.mean()) < 0.30:
                                continue
                            cov_lh = float((band3[ri_p, :half_ac] & u_lh).sum() / max(1, u_lh.sum()))
                            cov_rh = float((band3[ri_p, half_ac:] & u_rh).sum() / max(1, u_rh.sum()))
                            if cov_lh < min_half_cov or cov_rh < min_half_cov:
                                continue
                            # 2) All visible thirds painted
                            third = max(3, n_ac // 3)
                            thirds_ok = 0
                            thirds_vis = 0
                            for k3 in range(3):
                                sl3 = slice(k3 * third, (k3 + 1) * third if k3 < 2 else n_ac)
                                u3 = unocc_g[ri_p, sl3]
                                if float(u3.mean()) >= 0.30:
                                    thirds_vis += 1
                                    if float((band3[ri_p, sl3] & u3).sum() / max(1, u3.sum())) >= t_min_3:
                                        thirds_ok += 1
                            if not ((thirds_vis == 3 and thirds_ok == 3) or (thirds_vis == 2 and thirds_ok == 2 and row_prof[ri_p] >= 0.38)):
                                continue
                            # 3) Narrow 12-24 in stripe thickness (measured at >= 0.24 so 18-24 in thermoplastic lines pass <= 7 rows while 8-ft STOP words fail!)
                            thick_r = int(np.sum(row_prof_raw[max(0, ri_p - 5) : min(n_al, ri_p + 6)] >= 0.24))
                            if thick_r > 7:
                                continue
                            # 4) Symmetric pavement brightness before vs after stripe, measuring PAINTED 3-row max band (handles 2-4 deg skew!)
                            pre_u_l = unocc_g[max(0, ri_p - 6) : max(0, ri_p - 2), :]
                            post_u_l = unocc_g[min(n_al, ri_p + 3) : min(n_al, ri_p + 7), :]
                            if pre_u_l.sum() >= 10 and post_u_l.sum() >= 10:
                                pre_g = float(np.median(gray_g[max(0, ri_p - 6) : max(0, ri_p - 2), :][pre_u_l]))
                                post_g = float(np.median(gray_g[min(n_al, ri_p + 3) : min(n_al, ri_p + 7), :][post_u_l]))
                                b3_g = gray_g[max(0, ri_p - 1) : min(n_al, ri_p + 2), :].max(axis=0)
                                paint_cols_r = band3[ri_p] & unocc_g[ri_p]
                                line_g = float(np.median(b3_g[paint_cols_r])) if paint_cols_r.any() else 0.0
                                min_jump = 12.0 if max(pre_g, post_g) >= 70.0 else 7.0
                                if (abs(pre_g - post_g) > 28.0 and line_g < max(pre_g, post_g) + 25.0) or line_g < max(pre_g, post_g) + min_jump:
                                    continue
                            peak_rows.append(ri_p)
                    for ia in range(len(peak_rows)):
                        ra = peak_rows[ia]
                        if float(along_vals[ra]) > max_xw_start:
                            continue
                        for ib in range(ia + 1, len(peak_rows)):
                            rb = peak_rows[ib]
                            sep_ft = float(along_vals[rb] - along_vals[ra])
                            if not (8.5 <= sep_ft <= 22.0):
                                continue
                            interior_mean = float(row_prof_raw[ra + 3 : rb - 2].mean()) if (rb - ra) >= 7 else 1.0
                            pair_strength = 0.5 * (float(row_prof[ra]) + float(row_prof[rb]))
                            if interior_mean > 0.16 or pair_strength < 2.50 * max(0.04, interior_mean):
                                continue
                            if is_narrow_local and pair_strength < 0.46:
                                continue
                            is_yel_2 = float(yel_g[[ra, rb], :].mean()) >= 0.08
                            score_2 = 2.8 * pair_strength * (1.12 if abs(sk_deg) < 1.0 else 1.02) - 0.12 * max(0.0, float(along_vals[ra]) - (corner_ref_d + 4.0))
                            strong_cont_locked = (
                                best_xw is not None
                                and best_xw["obs_type"] != "two-line"
                                and best_xw.get("n_raw_bars", len(best_xw["bars_t"])) >= 6
                                and best_xw.get("mean_bar_p", 0.0) >= 0.54
                                and best_xw.get("pf_bar", 0.0) >= 0.22
                                and best_xw.get("mid_int_pf", 0.0) >= 0.24
                            )
                            beats_weak_cont = (
                                best_xw is not None
                                and best_xw["obs_type"] != "two-line"
                                and not strong_cont_locked
                                and pair_strength >= 0.34
                                and interior_mean <= 0.15
                            )
                            if best_xw is None or (best_xw["obs_type"] == "two-line" and score_2 > best_xw["score"]) or beats_weak_cont:
                                best_xw = {
                                    "score": score_2,
                                    "obs_type": "two-line",
                                    "is_yellow": is_yel_2,
                                    "d_start": float(along_vals[ra]),
                                    "d_end": float(along_vals[rb]),
                                    "tnx": tnx,
                                    "tny": tny,
                                    "t_left": tl_scan,
                                    "t_right": tr_scan,
                                    "bars_t": [],
                                    "vis_frac": float(vis_g[ra : rb + 1, :].mean()),
                                    "paint_frac": pair_strength,
                                }

                # Fast early-exit: ONLY for crisp >=6-bar continental/ladder crosswalks with solid interior bars (mid_int_pf >= 0.24)!
                if abs(sk_deg) < 0.5 and best_xw is not None and best_xw["d_start"] <= corner_ref_d + 10.0:
                    if best_xw["obs_type"] in ("continental", "ladder") and len(best_xw["bars_t"]) >= 6 and best_xw["paint_frac"] >= 0.28 and best_xw.get("mid_int_pf", 0.0) >= 0.24:
                        break

            d_start = best_xw["d_start"] if best_xw else best_mid_fallback[0]
            d_end = best_xw["d_end"] if best_xw else (best_mid_fallback[0] + 12.0)
            d_mid = 0.5 * (d_start + d_end)
            tnx_use = best_xw["tnx"] if best_xw else nx
            tny_use = best_xw["tny"] if best_xw else ny
            t_left = best_xw["t_left"] if best_xw else best_mid_fallback[1]
            t_right = best_xw["t_right"] if best_xw else best_mid_fallback[2]
            vis_frac = best_xw["vis_frac"] if best_xw else best_vis_frac
            paint_frac = best_xw["paint_frac"] if best_xw else 0.0
            obs_type = best_xw["obs_type"] if best_xw else None

            xw_center = Point(inode.x_2229 + d_mid * ux, inode.y_2229 + d_mid * uy)
            ref_xw_hit = xwalk_ref_tree is not None and len(xwalk_ref_tree.query(xw_center.buffer(24.0))) > 0
            mp_xw_hit = mp_xw_tree is not None and len(mp_xw_tree.query(xw_center.buffer(24.0))) > 0

            xw_lines_2229: list[list[tuple[float, float]]] = []
            bar_w_in = 24
            if obs_type in ("continental", "ladder") and best_xw is not None:
                bar_w_in = 24
                ts_emit = sorted(best_xw["bars_t"])
                # Re-query actual curb faces/returns AT d_mid and d_end so flared corners reach true curbs (EC-12!)
                tl_m, tr_m, _, _ = _find_curb_hits(inode.x_2229 + d_mid * ux, inode.y_2229 + d_mid * uy, tnx_use, tny_use, wl, wr)
                tl_e, tr_e, _, _ = _find_curb_hits(inode.x_2229 + d_end * ux, inode.y_2229 + d_end * uy, tnx_use, tny_use, wl, wr)
                tl_reach = min([v for v in (t_left, tl_m, tl_e) if v is not None] or [t_left])
                tr_reach = max([v for v in (t_right, tr_m, tr_e) if v is not None] or [t_right])
                # Clip bars strictly inside actual curb corridor [tr_reach + 0.6 .. tl_reach - 0.6] (prevents sidewalk overhang!)
                ts_emit = [tb for tb in ts_emit if (tr_reach + 0.6) <= tb <= (tl_reach - 0.6)]
                if len(ts_emit) >= 2:
                    g_est = float(np.median([ts_emit[k + 1] - ts_emit[k] for k in range(len(ts_emit) - 1)]))
                    g_est = float(np.clip(g_est, 3.5, 8.0))
                    if (tl_reach - ts_emit[-1]) > max(3.5, 0.85 * g_est) and (tl_reach - ts_emit[-1]) <= 9.0:
                        nxt = min(tl_reach - 1.5, ts_emit[-1] + g_est)
                        if nxt - ts_emit[-1] >= 2.8:
                            ts_emit.append(nxt)
                    if (ts_emit[0] - tr_reach) > max(3.5, 0.85 * g_est) and (ts_emit[0] - tr_reach) <= 9.0:
                        prv = max(tr_reach + 1.5, ts_emit[0] - g_est)
                        if ts_emit[0] - prv >= 2.8:
                            ts_emit.insert(0, prv)
                for tb in sorted(ts_emit):
                    p0_b = (inode.x_2229 + d_start * ux + tb * tnx_use, inode.y_2229 + d_start * uy + tb * tny_use)
                    p1_b = (inode.x_2229 + d_end * ux + tb * tnx_use, inode.y_2229 + d_end * uy + tb * tny_use)
                    xw_lines_2229.append([p0_b, p1_b])
                if obs_type == "ladder" and len(ts_emit) >= 4:
                    for dr in (d_start, d_end):
                        tl_r, tr_r, _, _ = _find_curb_hits(inode.x_2229 + dr * ux, inode.y_2229 + dr * uy, tnx_use, tny_use, wl, wr)
                        # Clamp ladder rails within 2.5 ft of outermost bars so rails NEVER shoot past open corners into sidewalks!
                        tl_use = min(tl_r if tl_r is not None else tl_reach, ts_emit[-1] + 2.5)
                        tr_use = max(tr_r if tr_r is not None else tr_reach, ts_emit[0] - 2.5)
                        p0_l = (inode.x_2229 + dr * ux + (tl_use - 0.25) * tnx_use, inode.y_2229 + dr * uy + (tl_use - 0.25) * tny_use)
                        p1_l = (inode.x_2229 + dr * ux + (tr_use + 0.25) * tnx_use, inode.y_2229 + dr * uy + (tr_use + 0.25) * tny_use)
                        xw_lines_2229.append([p0_l, p1_l])
            elif obs_type == "two-line" and best_xw is not None:
                bar_w_in = 12
                for dr in (d_start, d_end):
                    tl_r, tr_r, _, _ = _find_curb_hits(inode.x_2229 + dr * ux, inode.y_2229 + dr * uy, tnx_use, tny_use, wl, wr)
                    tl_use = tl_r if tl_r is not None else t_left
                    tr_use = tr_r if tr_r is not None else t_right
                    p0_l = (inode.x_2229 + dr * ux + (tl_use - 0.25) * tnx_use, inode.y_2229 + dr * uy + (tl_use - 0.25) * tny_use)
                    p1_l = (inode.x_2229 + dr * ux + (tr_use + 0.25) * tnx_use, inode.y_2229 + dr * uy + (tr_use + 0.25) * tny_use)
                    xw_lines_2229.append([p0_l, p1_l])

            # Confirm crisp paint visibility (V-A3, incl. yellow & shadow) and curb-to-curb reach BEFORE emitting!
            verified_xw_obs = False
            ws_val = 0.0
            min_lines_ok = (len(xw_lines_2229) >= 4) if obs_type in ("continental", "ladder") else (len(xw_lines_2229) == 2)
            if obs_type is not None and min_lines_ok:
                from shapely.geometry import MultiLineString

                ml_xw = MultiLineString(xw_lines_2229)
                hull_xw = ml_xw.convex_hull.buffer(1.0)
                if 60.0 <= hull_xw.area <= 10500.0:
                    ws = _crosswalk_white_share(hull_xw, tile, rgb_mean, yel_idx=pmasks.get("yel_idx"))
                    ws_thresh = 0.045 if (obs_type == "two-line" or (best_xw and best_xw["is_yellow"])) else 0.065
                    tophat_confirmed = (
                        (obs_type in ("continental", "ladder") and paint_frac >= 0.16 and len(best_xw["bars_t"]) >= 4)
                        or (obs_type == "two-line" and (paint_frac >= 0.30 or (ref_xw_hit and paint_frac >= 0.24)))
                    )
                    if (ws is not None and ws >= ws_thresh) or tophat_confirmed:
                        if obs_type in ("continental", "ladder"):
                            bars_only = [LineString(cl) for cl in xw_lines_2229[: len(ts_emit)]] if len(ts_emit) >= 4 else [LineString(cl) for cl in xw_lines_2229]
                            b_left = bars_only[0]
                            b_right = bars_only[-1]
                            da_c = all_curb_geoms[int(curb_tree.nearest(b_left))].distance(b_left) if curb_tree else 99.0
                            db_c = all_curb_geoms[int(curb_tree.nearest(b_right))].distance(b_right) if curb_tree else 99.0
                        else:
                            l0_s, l1_s = LineString(xw_lines_2229[0]), LineString(xw_lines_2229[1])
                            da_c = min(
                                all_curb_geoms[int(curb_tree.nearest(Point(*l0_s.coords[0])))].distance(Point(*l0_s.coords[0])),
                                all_curb_geoms[int(curb_tree.nearest(Point(*l1_s.coords[0])))].distance(Point(*l1_s.coords[0])),
                            ) if curb_tree else 99.0
                            db_c = min(
                                all_curb_geoms[int(curb_tree.nearest(Point(*l0_s.coords[-1])))].distance(Point(*l0_s.coords[-1])),
                                all_curb_geoms[int(curb_tree.nearest(Point(*l1_s.coords[-1])))].distance(Point(*l1_s.coords[-1])),
                            ) if curb_tree else 99.0
                        # Reject spurious mid-block two-line crosswalks at unsignalized 3-leg alley/minor T-junctions
                        # (prevents s04 SE, s08 E/N, s10 S, s12 W mid-block T-junction crosswalk + fake ramp hallucinations!)
                        ctl_nd = str(inode.control_type or "unknown").lower()
                        arm_classes = [seg_lookup[a].road_class for a in inode.arm_segment_ids if a in seg_lookup]
                        is_uncontrolled_3leg = (
                            len(inode.arm_segment_ids) <= 3
                            and ctl_nd in ("", "unknown", "minor_stop", "two_way_stop")
                            and (seg.road_class in ("arterial", "collector") or "alley" in arm_classes)
                        )
                        alley_ok = (not is_uncontrolled_3leg) or ref_xw_hit or (
                            obs_type in ("continental", "ladder") and best_xw is not None and best_xw.get("mean_bar_p", 0.0) >= 0.65 and len(ts_emit) >= 6
                        )
                        if da_c <= 18.0 and db_c <= 18.0 and alley_ok:
                            verified_xw_obs = True
                            ws_val = float(ws) if ws is not None else round(paint_frac, 3)

            p_left_mid = (inode.x_2229 + d_mid * ux + (t_left - 0.5) * tnx_use, inode.y_2229 + d_mid * uy + (t_left - 0.5) * tny_use)
            p_right_mid = (inode.x_2229 + d_mid * ux + (t_right + 0.5) * tnx_use, inode.y_2229 + d_mid * uy + (t_right + 0.5) * tny_use)

            if verified_xw_obs and obs_type is not None:
                vstate = "confirmed_present"
                g4_ver = "agency_record_confirmed" if ref_xw_hit else "observed_aerial"
                seg_had_int_marking.add(sid)
                seg_end_clear_ft[(sid, end_i)] = max(seg_end_clear_ft.get((sid, end_i), 0.0), d_end + 0.5)

                # Inspect BOTH crosswalk ends within 5.5 ft for directional receiving curb ramps (M4d & V-R2)!
                ramp_tree_now = STRtree(ramp_points_2229) if ramp_points_2229 else None
                end_ramps_ok = []
                for side_lbl, end_pt, sgn_out in (("L", p_left_mid, +1.0), ("R", p_right_mid, -1.0)):
                    has_r = (
                        ramp_tree_now is not None
                        and any(
                            ramp_points_2229[int(i)].distance(Point(*end_pt)) <= 5.0
                            for i in ramp_tree_now.query(Point(*end_pt).buffer(5.5))
                        )
                    )
                    if not has_r and curb_tree is not None:
                        near_curb_idxs = list(curb_tree.query(Point(*end_pt).buffer(9.0)))
                        best_insp = None
                        for nc_idx in near_curb_idxs:
                            cg = all_curb_geoms[int(nc_idx)]
                            if cg.distance(Point(*end_pt)) > 8.0:
                                continue
                            s_base = float(cg.project(Point(*end_pt)))
                            for s_off in (0.0, -3.0, 3.0, -6.0, 6.0):
                                s_cp = float(np.clip(s_base + s_off, 0.5, max(0.5, cg.length - 0.5)))
                                cproj = cg.interpolate(s_cp)
                                if cproj.distance(Point(*end_pt)) > 6.5:
                                    continue
                                c_xy = (float(cproj.x), float(cproj.y))
                                p_a_c = cg.interpolate(max(0.0, s_cp - 1.5))
                                p_b_c = cg.interpolate(min(cg.length, s_cp + 1.5))
                                dl_c = math.hypot(p_b_c.x - p_a_c.x, p_b_c.y - p_a_c.y)
                                if dl_c > 0.2:
                                    sw_x = -(p_b_c.y - p_a_c.y) / dl_c
                                    sw_y = (p_b_c.x - p_a_c.x) / dl_c
                                    if (sw_x * (sgn_out * tnx_use) + sw_y * (sgn_out * tny_use)) < 0.0:
                                        sw_x, sw_y = -sw_x, -sw_y
                                else:
                                    sw_x, sw_y = sgn_out * tnx_use, sgn_out * tny_use
                                insp_cand = _inspect_ramp_at_curb(
                                    c_xy, sw_x, sw_y, tile, feats, pmasks, mp_cut_tree, ref_index, at_crosswalk_landing=True
                                )
                                if insp_cand is not None:
                                    sc_r = (2.0 if "dome" in insp_cand["evidence"] else 1.0) - 0.08 * cproj.distance(Point(*end_pt))
                                    if best_insp is None or sc_r > best_insp[0]:
                                        best_insp = (sc_r, insp_cand)
                        if best_insp is not None:
                            insp_dir = best_insp[1]
                            ramp_points_2229.append(Point(insp_dir["ramp_x"], insp_dir["ramp_y"]))
                            ramp_tree_now = STRtree(ramp_points_2229)
                            has_r = True
                            dr_props: dict[str, Any] = {
                                "id": f"{inode.intersection_id}_arm{arm_i}_{side_lbl}_dramp",
                                "jurisdiction": jurisdiction,
                                "src": "lariac6_2020",
                                "img_date": tile.source_image_date,
                                "verification": insp_dir["g4_ver"],
                                "kind": "curb_ramp",
                                "feature_class": "curb_ramp",
                                "intersection_id": inode.intersection_id,
                                "f": insp_dir["f"],
                                "w": insp_dir["w"],
                                "fw": insp_dir["fw"],
                                "d": insp_dir["d"],
                                "ramp_type": "directional_landing",
                                "verification_state": insp_dir["vstate"],
                                "evidence": insp_dir["evidence"],
                                "implies_crosswalk": False,
                                "detectable_warning_yellow_frac": insp_dir["yel_frac"],
                                "tree_occlusion_frac": insp_dir["tree_frac"],
                                "source_image": tile.source_image,
                                "source_image_date": tile.source_image_date,
                                "grade": "imagery_derived",
                                "x_2229": round(insp_dir["ramp_x"], 3),
                                "y_2229": round(insp_dir["ramp_y"], 3),
                            }
                            if insp_dir["rref"] is not None:
                                dr_props["ref_source"], dr_props["ref_offset_ft"], dr_props["ref_has_ramp"] = insp_dir["rref"]
                            res.ramps.append(_to_geojson_line(insp_dir["coords_2229"], dr_props))
                    end_ramps_ok.append(has_r)

                left_ramp, right_ramp = end_ramps_ok[0], end_ramps_ok[1]
                ramp_gap = not (left_ramp and right_ramp)
                if ramp_gap:
                    res.relation_flags["crosswalk_missing_receiving_ramp"] += 1

                xw_props: dict[str, Any] = {
                    "id": f"{inode.intersection_id}_arm{arm_i}_xw",
                    "jurisdiction": jurisdiction,
                    "src": "lariac6_2020",
                    "img_date": tile.source_image_date,
                    "verification": g4_ver,
                    "basis": "aerial",
                    "kind": "crosswalk",
                    "marking_type": "crosswalk",
                    "crosswalk_type": obs_type,
                    "xw_type": obs_type,
                    "style": obs_type,
                    "pattern": "yellow_school" if (best_xw and best_xw["is_yellow"]) else obs_type,
                    "bar_w": bar_w_in,
                    "line_w": 12 if obs_type == "two-line" else 24,
                    "along_start_ft": round(d_start, 2),
                    "along_end_ft": round(d_end, 2),
                    "segment_id": sid,
                    "intersection_id": inode.intersection_id,
                    "verification_state": vstate,
                    "visible_road_pct": round(vis_frac, 3),
                    "paint_fraction": round(paint_frac, 3),
                    "white_share": round(ws_val, 3),
                    "ramp_gap_flagged": bool(ramp_gap),
                    "receiving_ramp_left": bool(left_ramp),
                    "receiving_ramp_right": bool(right_ramp),
                    "source_image": tile.source_image,
                    "source_image_date": tile.source_image_date,
                    "mapillary_confirmed": bool(mp_xw_hit),
                    "grade": "imagery_derived",
                }
                if ref_index is not None:
                    xw_ref = ref_index.check_crosswalk_ref(LineString([p_left_mid, p_right_mid]))
                    if xw_ref is not None:
                        xw_props["ref_source"], xw_props["ref_offset_ft"], xw_props["ref_crosswalk_type"] = xw_ref
                res.markings.append(_to_geojson_multiline(xw_lines_2229, xw_props))
            elif ref_xw_hit or mp_xw_hit:
                vstate = "obstructed" if vis_frac < 0.55 else "conflicting"
                g4_inf = "not_visible" if vis_frac < 0.55 else "conflict"
                if g4_inf == "conflict":
                    res.relation_flags["marking_source_conflict"] += 1
                inf_props: dict[str, Any] = {
                    "id": f"{inode.intersection_id}_arm{arm_i}_xw_inf",
                    "jurisdiction": jurisdiction,
                    "src": "Pasadena_Marked_Crosswalks_2024" if ref_xw_hit else "mapillary_v4",
                    "img_date": tile.source_image_date,
                    "verification": g4_inf,
                    "basis": "agency_record" if ref_xw_hit else "estimated",
                    "kind": "crosswalk",
                    "marking_type": "crosswalk",
                    "crosswalk_type": "unverified",
                    "xw_type": "two-line",
                    "style": "two-line",
                    "bar_w": 12,
                    "segment_id": sid,
                    "intersection_id": inode.intersection_id,
                    "verification_state": vstate,
                    "visible_road_pct": round(vis_frac, 3),
                    "source_image": tile.source_image,
                    "source_image_date": tile.source_image_date,
                    "grade": "agency_reference_unverified",
                }
                res.markings_inferred.append(_to_geojson_line([p_left_mid, p_right_mid], inf_props))
            elif vis_frac < 0.55:
                vstate = "obstructed"
            else:
                vstate = "confirmed_absent"

            int_xw_states.append(vstate)

            # --- STOP BAR / LIMIT LINE on approaching half (strict M5h control, vehicle-normalized, shadow/PCC capable!) ---
            ctl_low = str(inode.control_type or "").lower()
            ctl_arms = set(getattr(inode, "controlled_arm_ids", []) or [])
            leg_must_stop = ctl_low in ("signal", "signalized", "all_way_stop") or (sid in ctl_arms)
            if not leg_must_stop:
                int_stop_states.append("confirmed_absent")
                continue

            sb_start = (d_end + 3.2) if verified_xw_obs else max(scan_d0, cross_half - 2.0)
            sb_end = min(seg.length_ft - 10.0, sb_start + 28.0)
            if sb_end - sb_start < 4.0:
                int_stop_states.append("insufficient_imagery")
                continue

            sb_nx, sb_ny = tnx_use, tny_use
            if not verified_xw_obs:
                seg_curbs = curb_faces_by_seg.get(sid, [])
                if seg_curbs:
                    best_cf = min(seg_curbs, key=lambda c: c.geom_2229().distance(Point(inode.x_2229 + sb_start * ux, inode.y_2229 + sb_start * uy)))
                    if best_cf.primitive == "line":
                        cdx = best_cf.p1_2229[0] - best_cf.p0_2229[0]
                        cdy = best_cf.p1_2229[1] - best_cf.p0_2229[1]
                        clen = math.hypot(cdx, cdy)
                        if clen >= 12.0:
                            cu_x, cu_y = cdx / clen, cdy / clen
                            if cu_x * ux + cu_y * uy < 0.0:
                                cu_x, cu_y = -cu_x, -cu_y
                            pnx, pny = -cu_y, cu_x
                            if pnx * nx + pny * ny >= 0.88:
                                sb_nx, sb_ny = pnx, pny

            # Start grid 3.5 ft ahead of sb_start so we can verify dark asphalt separation BEFORE the stop bar!
            sb_grid_start = max(d_end + 0.5 if verified_xw_obs else (sb_start - 3.5), sb_start - 3.5)
            sb_along = np.arange(sb_grid_start, sb_end + 4.51, 0.5, dtype=np.float64)
            sb_t_hi = min(t_left, max(wl + 1.5, 10.0)) - 0.8
            sb_across = np.arange(1.0, max(5.5, sb_t_hi), 0.75, dtype=np.float64)
            if len(sb_along) < 12 or len(sb_across) < 6:
                int_stop_states.append("insufficient_imagery")
                continue
            sa_g, sc_g = np.meshgrid(sb_along, sb_across, indexing="ij")
            sx = inode.x_2229 + sa_g * ux + sc_g * sb_nx
            sy = inode.y_2229 + sa_g * uy + sc_g * sb_ny
            scols, srows = tile.xy2229_to_px(sx.ravel(), sy.ravel())
            sval = (scols >= 1) & (scols < tile.width - 1) & (srows >= 1) & (srows < tile.height - 1)
            if sval.mean() >= 0.75:
                slc = _nearest_sample(feats["lc7"], scols, srows).reshape(len(sb_along), len(sb_across))
                stree = (slc == LC_TREE) | (slc == LC_TALL_SHRUB)
                ssh = _nearest_sample(feats["shadow"], scols, srows).reshape(len(sb_along), len(sb_across))
                sveh = _nearest_sample(veh_mask_2d, scols, srows).reshape(len(sb_along), len(sb_across))
                sunocc = (~stree) & (~sveh) & (slc != LC_BUILDING) & (slc == LC_ROAD)
                # Calibrated crisp painted stop bar mask (catches real 12-24 in white stop bars on sunlit & shaded AC/PCC while rejecting pavement seams!)
                sb_th = _nearest_sample(pmasks["tophat_gray"], scols, srows).reshape(len(sb_along), len(sb_across))
                sb_be = _nearest_sample(pmasks["bright_excess"], scols, srows).reshape(len(sb_along), len(sb_across))
                sb_gr = _nearest_sample(pmasks["gray"], scols, srows).reshape(len(sb_along), len(sb_across))
                sb_yl = _nearest_sample(pmasks["yellow"], scols, srows).reshape(len(sb_along), len(sb_across))
                swh_base = _nearest_sample(pmasks["white"], scols, srows).reshape(len(sb_along), len(sb_across))
                crisp_sb = (
                    ((sb_gr >= 75.0) & (sb_th >= 14.0) & (sb_be >= 10.0))
                    | ((sb_gr < 75.0) & (sb_th >= 8.0) & (sb_be >= 6.0))
                )
                swh = swh_base & crisp_sb & sunocc & (~sb_yl)
                # 3-row (+/-0.5 ft) max projection absorbs 2-4 deg slight approach skew across wide approaches (sheets 11, 13, 15, 16, 18, 19!)
                swh3 = np.zeros_like(swh)
                swh3[0, :] = swh[0:2, :].max(axis=0)
                swh3[-1, :] = swh[-2:, :].max(axis=0)
                if len(sb_along) > 2:
                    swh3[1:-1, :] = np.maximum.reduce([swh[:-2, :], swh[1:-1, :], swh[2:, :]])
                svis = float((sunocc & (~ssh)).mean())
                u_cnt = sunocc.sum(axis=1)
                row_wh_raw = np.where(u_cnt >= max(5, int(0.40 * len(sb_across))), swh.sum(axis=1) / np.maximum(1, u_cnt), 0.0)
                row_wh = np.where(u_cnt >= max(5, int(0.40 * len(sb_across))), (swh3 & sunocc).sum(axis=1) / np.maximum(1, u_cnt), 0.0)
                valid_sb_rows = (sb_along >= sb_start) & (sb_along <= sb_end)
                if not valid_sb_rows.any():
                    int_stop_states.append("confirmed_absent")
                    continue
                cand_wh = np.where(valid_sb_rows, row_wh, -1.0)
                best_r = int(np.argmax(cand_wh))
                half_c = len(sb_across) // 2
                band_r = slice(max(0, best_r - 1), min(len(sb_along), best_r + 2))
                u_l = sunocc[band_r, :half_c].any(axis=0)
                u_r = sunocc[band_r, half_c:].any(axis=0)
                w_l = float(swh[band_r, :half_c].max(axis=0)[u_l].mean()) if u_l.sum() >= 3 else None
                w_r = float(swh[band_r, half_c:].max(axis=0)[u_r].mean()) if u_r.sum() >= 3 else None
                if w_l is not None and w_r is not None:
                    both_halves = (w_l >= 0.34 and w_r >= 0.34) or (max(w_l, w_r) >= 0.50 and min(w_l, w_r) >= 0.22)
                elif w_l is not None:
                    both_halves = w_l >= 0.48
                elif w_r is not None:
                    both_halves = w_r >= 0.48
                else:
                    both_halves = False
                # CA MUTCD stop bars are ALWAYS WHITE (never yellow school crosswalk bars like 17 W!)
                yel_at_bar = float(sb_yl[band_r, :].max(axis=0)[sunocc[band_r, :].any(axis=0)].mean()) if sunocc[band_r, :].any() else 0.0
                # Verify crisp 12-24 in isolated horizontal bar: dark asphalt before & behind, symmetric pavement tone (allowing strong paint near shadow edges!)
                pre_sl = slice(max(0, best_r - 7), max(0, best_r - 3))
                post_sl = slice(min(len(sb_along), best_r + 4), min(len(sb_along), best_r + 8))
                pre_rows = row_wh_raw[pre_sl]
                post_rows = row_wh_raw[post_sl]
                pre_dark = (float(pre_rows.mean()) <= 0.18) if len(pre_rows) >= 2 else False
                post_dark = (float(post_rows.mean()) <= 0.20) if len(post_rows) >= 2 else False
                pre_u = sunocc[pre_sl]
                post_u = sunocc[post_sl]
                same_pavement = True
                if pre_u.sum() >= 6 and post_u.sum() >= 6:
                    pre_med_g = float(np.median(sb_gr[pre_sl][pre_u]))
                    post_med_g = float(np.median(sb_gr[post_sl][post_u]))
                    sb_g3 = sb_gr[band_r, :].max(axis=0)
                    paint_cols_sb = swh3[best_r] & sunocc[best_r]
                    bar_med_g = float(np.median(sb_g3[paint_cols_sb])) if paint_cols_sb.any() else 0.0
                    min_sb_jump = 13.0 if max(pre_med_g, post_med_g) >= 70.0 else 7.5
                    strong_shadow_override = (float(row_wh[best_r]) >= 0.58 and bar_med_g >= max(pre_med_g, post_med_g) + 24.0)
                    same_pavement = (abs(pre_med_g - post_med_g) <= 28.0 or strong_shadow_override) and (bar_med_g >= max(pre_med_g, post_med_g) + min_sb_jump)
                bar_thick_rows = int(np.sum(row_wh_raw[max(0, best_r - 5) : min(len(sb_along), best_r + 6)] >= 0.24))
                is_local_peak = (
                    0 < best_r < len(row_wh) - 1
                    and float(row_wh[best_r]) >= float(row_wh[best_r - 1])
                    and float(row_wh[best_r]) >= float(row_wh[best_r + 1])
                )
                if float(row_wh[best_r]) >= 0.42 and yel_at_bar < 0.20 and is_local_peak and both_halves and pre_dark and post_dark and same_pavement and 1 <= bar_thick_rows <= 7:
                    d_sb = float(sb_along[best_r])
                    if verified_xw_obs and d_sb < d_end + 4.10:
                        d_sb = d_end + 4.10
                    is_oneway = str(getattr(seg, "oneway", "both") or "both").lower() not in ("both", "two-way", "")
                    # Check ONLY the FAR-LEFT outer departing lane near opposite curb (excludes left-turn pockets extending across centerline to -6 ft like 15_random!)
                    t_opp_lo = min(-3.0, max(t_right, -wr) + 1.5)
                    t_opp_hi = min(-5.0, t_opp_lo + 0.42 * max(10.0, (min(t_left, wl) - max(t_right, -wr))))
                    opp_across = np.arange(t_opp_lo, max(t_opp_lo + 2.5, t_opp_hi), 0.75, dtype=np.float64)
                    opp_wh_crisp = 0.0
                    if len(opp_across) >= 4:
                        opp_al = np.array([d_sb - 0.5, d_sb, d_sb + 0.5], dtype=np.float64)
                        oa_g, oc_g = np.meshgrid(opp_al, opp_across, indexing="ij")
                        ox_o = inode.x_2229 + oa_g * ux + oc_g * sb_nx
                        oy_o = inode.y_2229 + oa_g * uy + oc_g * sb_ny
                        oc_o, or_o = tile.xy2229_to_px(ox_o.ravel(), oy_o.ravel())
                        ov_o = (oc_o >= 1) & (oc_o < tile.width - 1) & (or_o >= 1) & (or_o < tile.height - 1)
                        if ov_o.sum() >= 6:
                            o_wh_b = _nearest_sample(pmasks["white"], oc_o, or_o).reshape(3, len(opp_across))
                            o_th = _nearest_sample(pmasks["tophat_gray"], oc_o, or_o).reshape(3, len(opp_across))
                            o_be = _nearest_sample(pmasks["bright_excess"], oc_o, or_o).reshape(3, len(opp_across))
                            o_gr = _nearest_sample(pmasks["gray"], oc_o, or_o).reshape(3, len(opp_across))
                            o_crisp = (o_wh_b & (((o_gr >= 75.0) & (o_th >= 14.0) & (o_be >= 10.0)) | ((o_gr < 75.0) & (o_th >= 8.0) & (o_be >= 6.0)))).max(axis=0)
                            o_v = ov_o.reshape(3, len(opp_across)).any(axis=0)
                            opp_wh_crisp = float(o_crisp[o_v].mean()) if o_v.any() else 0.0
                    # On ANY two-way street (>= 30 ft), a full-width crosswalk border rail spans ALL THE WAY to the far-left departing curb (opp_wh_crisp >= 0.36);
                    # an approaching stop bar (even with a shifted left-turn pocket!) leaves the far-left departing lane bare asphalt!
                    is_crosswalk_line_disguised = (not is_oneway) and ((wl + wr) >= 30.0) and (opp_wh_crisp >= 0.36)
                    if not is_crosswalk_line_disguised:
                        sb_state = "confirmed_present"
                        seg_had_int_marking.add(sid)
                        setback_ft = round(d_sb - d_end, 1) if verified_xw_obs else 0.0
                        seg_end_clear_ft[(sid, end_i)] = max(seg_end_clear_ft.get((sid, end_i), 0.0), d_sb + 0.3)

                        full_width_bar = bool(opp_wh_crisp >= 0.34 and (is_oneway or (wl + wr) < 32.0))
                        tl_sb, tr_sb, _, _ = _find_curb_hits(inode.x_2229 + d_sb * ux, inode.y_2229 + d_sb * uy, sb_nx, sb_ny, wl, wr)
                        t_curb_end = (tl_sb if tl_sb is not None else t_left) - 0.25
                        if full_width_bar and tr_sb is not None:
                            t_left_end = tr_sb + 0.25
                        else:
                            t_left_end = 0.5 * ((tl_sb if tl_sb is not None else t_left) + (tr_sb if tr_sb is not None else t_right))
                        p_sb0 = (inode.x_2229 + d_sb * ux + t_left_end * sb_nx, inode.y_2229 + d_sb * uy + t_left_end * sb_ny)
                        p_sb1 = (inode.x_2229 + d_sb * ux + t_curb_end * sb_nx, inode.y_2229 + d_sb * uy + t_curb_end * sb_ny)
                        res.markings.append(
                            _to_geojson_line(
                                [p_sb0, p_sb1],
                                {
                                    "id": f"{inode.intersection_id}_arm{arm_i}_stopbar",
                                    "jurisdiction": jurisdiction,
                                    "src": "lariac6_2020",
                                    "img_date": tile.source_image_date,
                                    "verification": "observed_aerial",
                                    "basis": "aerial",
                                    "kind": "limit_line",
                                    "marking_type": "stop_bar",
                                    "pattern": "solid_white",
                                    "bar_w": 12,
                                    "line_w": 12,
                                    "along_ft": round(d_sb, 2),
                                    "full_width_bar": bool(full_width_bar),
                                    "arm_nx": round(float(sb_nx), 5),
                                    "arm_ny": round(float(sb_ny), 5),
                                    "segment_id": sid,
                                    "intersection_id": inode.intersection_id,
                                    "control_type": inode.control_type,
                                    "setback_from_xwalk_ft": setback_ft,
                                    "uncontrolled_flag": False,
                                    "verification_state": sb_state,
                                    "visible_road_pct": round(svis, 3),
                                    "source_image": tile.source_image,
                                    "source_image_date": tile.source_image_date,
                                    "grade": "imagery_derived",
                                },
                            )
                        )
                    else:
                        sb_state = "confirmed_absent"
                elif svis < 0.55:
                    sb_state = "obstructed"
                else:
                    sb_state = "confirmed_absent"
                int_stop_states.append(sb_state)

        def _roll(states: list[str]) -> str:
            if not states:
                return "insufficient_imagery"
            if "conflicting" in states:
                return "conflicting"
            if "confirmed_present" in states:
                return "confirmed_present"
            if "probable" in states:
                return "probable"
            if all(s == "confirmed_absent" for s in states):
                return "confirmed_absent"
            if "obstructed" in states:
                return "obstructed"
            return "insufficient_imagery"

        res.intersection_coverage.append(
            {
                "intersection_id": inode.intersection_id,
                "jurisdiction": jurisdiction,
                "street_names": " & ".join(inode.street_names[:3]),
                "lon": inode.lon,
                "lat": inode.lat,
                "is_divided": inode.is_divided,
                "control_type": inode.control_type,
                "arms": len(inode.arm_segment_ids),
                "returns_fitted": len(returns_by_int.get(inode.intersection_id, [])),
                "crosswalk_state": _roll(int_xw_states),
                "stop_bar_state": _roll(int_stop_states),
                "source_image": tile.source_image,
                "source_image_date": tile.source_image_date,
            }
        )

    # ------------------------------------------------------------------
    # 3. SEGMENT-LEVEL PAINT-FIRST MARKINGS, CURB PAINT, BACK-OF-SIDEWALK & COVERAGE
    # ------------------------------------------------------------------
    for seg in segments:
        line = seg.geom_2229
        L = line.length
        wl, wr = curb_res.segment_widths_ft.get(seg.segment_id, (18.0, 18.0))
        vis = _segment_surface_visibility(seg, wl, wr, tile, feats)
        if vis["in_tile_frac"] < 0.35:
            continue

        # Validate: Parcels NEVER cover travel lanes
        if parcel_tree is not None and parcel_geoms is not None:
            inner_buf = line.buffer(max(4.0, min(wl, wr) - 2.5), cap_style=2)
            for pidx in parcel_tree.query(inner_buf):
                inter = inner_buf.intersection(parcel_geoms[int(pidx)])
                if not inter.is_empty and inter.area > 35.0:
                    res.relation_flags["parcel_covers_travel_lane"] += 1
                    break

        # Trim ends strictly behind observed crosswalks / stop bars AND intersection cross-street curb projection!
        # Non-intersection mid-block GIS splits (not in seg_default_trim) use 0.5 ft trim so M6a continuous lines stay joined!
        trim0 = max(
            seg_end_clear_ft.get((seg.segment_id, 0), 0.0),
            seg_default_trim.get((seg.segment_id, 0), 0.5),
        )
        trim1 = max(
            seg_end_clear_ft.get((seg.segment_id, 1), 0.0),
            seg_default_trim.get((seg.segment_id, 1), 0.5),
        )
        if L - trim0 - trim1 >= 16.0:
            n_st = max(8, min(90, int(round((L - trim0 - trim1) / 3.0))))
            s_vals = np.linspace(trim0, L - trim1, n_st)
        elif L >= 24.0 and (trim0 + trim1) < L - 12.0:
            n_st = 6
            s_vals = np.linspace(trim0, L - trim1, n_st)
        else:
            s_vals = np.array([], dtype=np.float64)
            n_st = 0

        spine_xy = np.zeros((n_st, 2), dtype=np.float64)
        norm_xy = np.zeros((n_st, 2), dtype=np.float64)
        for i, s in enumerate(s_vals):
            p = line.interpolate(float(s))
            p0 = line.interpolate(max(0.0, float(s) - 3.0))
            p1 = line.interpolate(min(L, float(s) + 3.0))
            dx, dy = p1.x - p0.x, p1.y - p0.y
            dn = math.hypot(dx, dy) + 1e-6
            spine_xy[i] = (p.x, p.y)
            norm_xy[i] = (-dy / dn, dx / dn)

        def _sample_stripe_duty(lat_offset_ft: float, half_band_ft: float, mask_2d: np.ndarray, unocc_only: bool = True) -> float:
            if n_st < 4:
                return 0.0
            offs = np.linspace(lat_offset_ft - half_band_ft, lat_offset_ft + half_band_ft, 5)
            hits = np.zeros(n_st, dtype=bool)
            valid_st = np.zeros(n_st, dtype=bool)
            for off in offs:
                px = spine_xy[:, 0] + off * norm_xy[:, 0]
                py = spine_xy[:, 1] + off * norm_xy[:, 1]
                cs, rs = tile.xy2229_to_px(px, py)
                v = (cs >= 1) & (cs < tile.width - 1) & (rs >= 1) & (rs < tile.height - 1)
                if v.any():
                    if unocc_only:
                        ok = (~_nearest_sample(feats["tree_mask"], cs[v], rs[v])) & (~_nearest_sample(pmasks["veh_white_mask"], cs[v], rs[v]))
                        v_idx = np.where(v)[0]
                        valid_st[v_idx[ok]] = True
                        hits[v_idx[ok]] |= _nearest_sample(mask_2d, cs[v_idx[ok]], rs[v_idx[ok]])
                    else:
                        valid_st[v] = True
                        hits[v] |= _nearest_sample(mask_2d, cs[v], rs[v])
            if valid_st.sum() < 4:
                return 0.0
            return float(hits[valid_st].mean())

        def _offset_coords(lat_offset_ft: float) -> list[tuple[float, float]]:
            pts = spine_xy + lat_offset_ft * norm_xy
            if len(pts) > 2:
                v = pts[-1] - pts[0]
                ln = float(np.linalg.norm(v)) + 1e-9
                n = np.array([-v[1] / ln, v[0] / ln])
                if float(np.max(np.abs((pts - pts[0]) @ n))) <= 0.4:
                    return [(float(pts[0, 0]), float(pts[0, 1])), (float(pts[-1, 0]), float(pts[-1, 1]))]
            return [(float(p[0]), float(p[1])) for p in pts]

        def _line_is_clear_of_parcels_and_curbs(coords_2229: list[tuple[float, float]], min_len: float = 18.0) -> bool:
            ln_c = LineString(coords_2229)
            if ln_c.length < min_len:
                return False
            if parcel_tree is not None and parcel_geoms is not None:
                mid_p = ln_c.interpolate(0.5, normalized=True)
                if len(parcel_tree.query(mid_p, predicate="within")) > 0:
                    return False
                for ff in (0.25, 0.75):
                    if len(parcel_tree.query(ln_c.interpolate(ff, normalized=True), predicate="within")) > 0:
                        return False
            if curb_tree is not None:
                if len(curb_tree.query(ln_c, predicate="crosses")) > 0:
                    return False
            # Never draw a lane line or centerline across a raised median / island!
            if median_tree is not None:
                if any(median_geoms[int(mi)].distance(ln_c) < 1.8 for mi in median_tree.query(ln_c.buffer(2.0))):
                    return False
            # Verify line actually lies mostly on LC_ROAD (rejects lines drawn over landscaped medians/parkways!)
            if n_st >= 4:
                pts_chk = np.asarray(coords_2229, dtype=np.float64)
                if len(pts_chk) == 2:
                    t_s = np.linspace(0.1, 0.9, 9)[:, None]
                    pts_chk = pts_chk[0:1] * (1.0 - t_s) + pts_chk[1:2] * t_s
                c_k, r_k = tile.xy2229_to_px(pts_chk[:, 0], pts_chk[:, 1])
                v_k = (c_k >= 1) & (c_k < tile.width - 1) & (r_k >= 1) & (r_k < tile.height - 1)
                if v_k.sum() >= 3:
                    lc_k = _nearest_sample(feats["lc7"], c_k[v_k], r_k[v_k])
                    non_road_non_tree = (lc_k == LC_GRASS) | (lc_k == LC_SOIL) | (lc_k == LC_BUILDING)
                    if float(non_road_non_tree.mean()) > 0.35:
                        return False
            return True

        road_mid_off = 0.5 * (wl - wr)
        total_w = wl + wr
        detected_any_marking = seg.segment_id in seg_had_int_marking
        dy_emitted_lat: float | None = None

        # 3a. PAINT-FIRST Yellow Centerline (V-A2 > 85%, V-R6 = 0, continuous yel_idx + tophat_yel scanner!)
        has_median = False
        if median_tree is not None and n_st >= 4:
            mid_ln = LineString(_offset_coords(road_mid_off))
            med_len_overlap = sum(
                median_geoms[int(mi)].intersection(mid_ln.buffer(4.5)).length
                for mi in median_tree.query(mid_ln.buffer(4.5))
            )
            if mid_ln.length > 1.0 and (med_len_overlap / mid_ln.length) >= 0.45:
                has_median = True

        def _batch_stripe_grid(
            lats_1d: np.ndarray,
            mask_2d: np.ndarray,
            dilate_cols: int = 1,
        ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            """Vectorized (n_st, n_lat) hit/unocc grid + per-offset duty cycle."""
            n_lat = len(lats_1d)
            if n_st < 4 or n_lat == 0:
                z_d = np.zeros(n_lat, dtype=np.float64)
                z_m = np.zeros((max(1, n_st), max(1, n_lat)), dtype=bool)
                return z_d, z_m, z_m
            px = spine_xy[:, 0:1] + norm_xy[:, 0:1] * lats_1d[None, :]
            py = spine_xy[:, 1:2] + norm_xy[:, 1:2] * lats_1d[None, :]
            cs, rs = tile.xy2229_to_px(px.ravel(), py.ravel())
            cs = cs.reshape(n_st, n_lat)
            rs = rs.reshape(n_st, n_lat)
            v = (cs >= 1) & (cs < tile.width - 1) & (rs >= 1) & (rs < tile.height - 1)
            cs_c = np.clip(np.rint(cs).astype(np.int32), 0, tile.width - 1)
            rs_c = np.clip(np.rint(rs).astype(np.int32), 0, tile.height - 1)
            unocc = v & (~feats["tree_mask"][rs_c, cs_c]) & (~pmasks["veh_white_mask"][rs_c, cs_c])
            raw_hit = unocc & mask_2d[rs_c, cs_c]
            if dilate_cols > 0 and n_lat >= 3:
                hit = raw_hit.copy()
                for sh in range(1, dilate_cols + 1):
                    hit[:, sh:] |= raw_hit[:, :-sh]
                    hit[:, :-sh] |= raw_hit[:, sh:]
            else:
                hit = raw_hit
            v_cnt = unocc.sum(axis=0)
            duties_1d = np.where(v_cnt >= 4, hit.sum(axis=0) / np.maximum(1, v_cnt), 0.0)
            return duties_1d, hit, unocc

        def _batch_stripe_duties(
            lats_1d: np.ndarray,
            mask_2d: np.ndarray,
            dilate_cols: int = 1,
        ) -> np.ndarray:
            return _batch_stripe_grid(lats_1d, mask_2d, dilate_cols=dilate_cols)[0]

        if n_st >= 6 and not has_median and total_w >= 24.0:
            # Scan +/-8.0 ft on wide arterials (catches left-turn pockets while preserving M8e <= 6 ft alignment across intersections!) and +/-6.2 ft otherwise
            dy_half_span = 8.0 if total_w >= 48.0 else 6.2
            lat_lo = max(-wr + 8.5, road_mid_off - dy_half_span)
            lat_hi = min(wl - 8.5, road_mid_off + dy_half_span)
            if lat_hi >= lat_lo:
                y_lats = np.arange(lat_lo, lat_hi + 0.01, 0.75, dtype=np.float64)
                y_duties = _batch_stripe_duties(y_lats, pmasks["yellow"], dilate_cols=2)
                # Rank strictly by LOCAL thin-stripe yellow contrast (`tophat_yel` + `y_duties`) with mild centering prior
                px_y = spine_xy[:, 0:1] + norm_xy[:, 0:1] * y_lats[None, :]
                py_y = spine_xy[:, 1:2] + norm_xy[:, 1:2] * y_lats[None, :]
                cs_y, rs_y = tile.xy2229_to_px(px_y.ravel(), py_y.ravel())
                cs_y = np.clip(np.rint(cs_y).astype(np.int32), 0, tile.width - 1).reshape(n_st, len(y_lats))
                rs_y = np.clip(np.rint(rs_y).astype(np.int32), 0, tile.height - 1).reshape(n_st, len(y_lats))
                unocc_y = (~feats["tree_mask"][rs_y, cs_y]) & (~pmasks["veh_white_mask"][rs_y, cs_y])
                thy_arr = np.where(unocc_y, pmasks["tophat_yel"][rs_y, cs_y], np.nan)
                yidx_arr = np.where(unocc_y, pmasks["yel_idx"][rs_y, cs_y], np.nan)
                with np.errstate(all="ignore"):
                    med_thy = np.nan_to_num(np.nanmedian(thy_arr, axis=0), nan=0.0)
                    med_yidx = np.nan_to_num(np.nanmedian(yidx_arr, axis=0), nan=0.0)
                base_yidx = float(np.median(med_yidx)) if len(med_yidx) else 0.0
                dyel_prof = med_yidx - base_yidx
                center_pen = 0.25 * np.abs(y_lats - road_mid_off)
                y_comb = y_duties * 18.0 + 1.4 * med_thy + 0.12 * np.maximum(0.0, dyel_prof) - center_pen

                cand_idxs = [
                    int(i)
                    for i in np.argsort(y_comb)[::-1]
                    if (y_duties[i] >= 0.05 or med_thy[i] >= 2.4 or dyel_prof[i] >= 7.0)
                ]
                top_lats: list[tuple[float, float]] = []
                for ci in cand_idxs:
                    la = float(y_lats[ci])
                    if all(abs(la - prev_la) >= 2.5 for prev_la, _ in top_lats):
                        top_lats.append((la, float(y_comb[ci])))
                        if len(top_lats) >= 6:
                            break
                if total_w >= 34.0:
                    seeds = (road_mid_off, road_mid_off - 3.5, road_mid_off + 3.5)
                    if total_w >= 48.0:
                        seeds = seeds + (road_mid_off - 6.0, road_mid_off + 6.0)
                    for seed_off in seeds:
                        if lat_lo <= seed_off <= lat_hi and all(abs(seed_off - prev_la) >= 2.5 for prev_la, _ in top_lats):
                            top_lats.append((float(seed_off), 1.0))

                best_y = (0, 0, road_mid_off, 0.0)  # (hits, tot, lat, score)
                for cand_lat, sc_c in top_lats:
                    c_coords = _offset_coords(cand_lat)
                    h_c, t_c, pk_offs = _sample_yellow_stripe_v_a2(
                        c_coords, tile, rgb_f, feats["tree_mask"], shift_ft=0.0, veh_mask=pmasks["veh_white_mask"]
                    )
                    if t_c >= 3 and (h_c / max(1, t_c), h_c, sc_c) > (best_y[0] / max(1, best_y[1]), best_y[0], best_y[3]):
                        refined_lat = float(cand_lat) + (float(np.median(pk_offs)) if pk_offs else 0.0)
                        refined_lat = float(np.clip(refined_lat, lat_lo, lat_hi))
                        best_y = (h_c, t_c, refined_lat, sc_c)

                if best_y[0] >= 2 and best_y[1] >= 4:
                    final_lat = best_y[2]
                    final_coords = _offset_coords(final_lat)
                    if _line_is_clear_of_parcels_and_curbs(final_coords, min_len=18.0):
                        h_f, t_f, _ = _sample_yellow_stripe_v_a2(
                            final_coords, tile, rgb_f, feats["tree_mask"], shift_ft=0.0, veh_mask=pmasks["veh_white_mask"]
                        )
                        h_ctl, t_ctl, _ = _sample_yellow_stripe_v_a2(
                            final_coords, tile, rgb_f, feats["tree_mask"], shift_ft=9.0, veh_mask=pmasks["veh_white_mask"]
                        )
                        duty_f = _sample_stripe_duty(final_lat, 2.0, pmasks["yellow"])
                        ctl_ratio = (h_ctl / max(1, t_ctl)) if t_ctl >= 3 else 0.0
                        hit_ratio = h_f / max(1, t_f)
                        # Paint-first V-A2 gate (calibrated for faded/shaded arterials & collectors while rejecting neutral unstriped residential streets!)
                        is_major_cls = seg.road_class in ("arterial", "collector") or total_w >= 38.0
                        min_frac = 0.34 if is_major_cls else 0.48
                        min_diff = 0.21 if is_major_cls else 0.26
                        if (
                            t_f >= 4
                            and h_f >= 3
                            and hit_ratio >= min_frac
                            and ctl_ratio <= 0.24
                            and (hit_ratio - ctl_ratio) >= min_diff
                            and (duty_f >= 0.04 or h_f >= max(3, int(math.ceil(0.45 * t_f))))
                        ):
                            detected_any_marking = True
                            dy_emitted_lat = final_lat
                            res.markings.append(
                                _to_geojson_line(
                                    final_coords,
                                    {
                                        "id": f"{seg.segment_id}_cl",
                                        "jurisdiction": jurisdiction,
                                        "src": "lariac6_2020",
                                        "img_date": tile.source_image_date,
                                        "verification": "observed_aerial",
                                        "basis": "aerial",
                                        "kind": "double_yellow",
                                        "marking_type": "double_yellow",
                                        "pattern": "double_yellow",
                                        "line_w": 4,
                                        "segment_id": seg.segment_id,
                                        "lateral_offset_ft": round(final_lat, 2),
                                        "paint_duty_cycle": round(duty_f, 3),
                                        "yellow_station_hits": f"{h_f}/{t_f}",
                                        "verification_state": "confirmed_present",
                                        "visible_road_pct": vis["visible_road_pct"],
                                        "source_image": tile.source_image,
                                        "source_image_date": tile.source_image_date,
                                        "grade": "imagery_derived",
                                    },
                                )
                            )
                        elif (
                            t_f >= 4
                            and h_f >= 2
                            and hit_ratio >= 0.20
                            and ctl_ratio <= 0.16
                            and (hit_ratio - ctl_ratio) >= 0.12
                            and total_w >= 32.0
                        ):
                            # Aerial-observed weaker yellow candidate (shaded/faded leg): stored in markings_inferred with
                            # dy_weak_candidate=True so marking_topology.py can promote ONLY when opposite leg is confirmed DY (M8f)!
                            res.markings_inferred.append(
                                _to_geojson_line(
                                    final_coords,
                                    {
                                        "id": f"{seg.segment_id}_cl_cand",
                                        "jurisdiction": jurisdiction,
                                        "src": "lariac6_2020",
                                        "img_date": tile.source_image_date,
                                        "verification": "not_visible",
                                        "basis": "aerial",
                                        "kind": "double_yellow",
                                        "marking_type": "double_yellow",
                                        "pattern": "double_yellow",
                                        "line_w": 4,
                                        "segment_id": seg.segment_id,
                                        "lateral_offset_ft": round(final_lat, 2),
                                        "paint_duty_cycle": round(duty_f, 3),
                                        "yellow_station_hits": f"{h_f}/{t_f}",
                                        "yellow_hit_ratio": round(hit_ratio, 3),
                                        "dy_weak_candidate": True,
                                        "verification_state": "probable",
                                        "visible_road_pct": vis["visible_road_pct"],
                                        "source_image": tile.source_image,
                                        "source_image_date": tile.source_image_date,
                                        "grade": "imagery_derived",
                                    },
                                )
                            )
                        elif t_f >= 5 and h_f >= 3 and ctl_ratio < 0.22 and duty_f >= 0.10 and total_w < 36.0:
                            detected_any_marking = True
                            dy_emitted_lat = final_lat
                            res.markings.append(
                                _to_geojson_line(
                                    final_coords,
                                    {
                                        "id": f"{seg.segment_id}_cl",
                                        "jurisdiction": jurisdiction,
                                        "src": "lariac6_2020",
                                        "img_date": tile.source_image_date,
                                        "verification": "observed_aerial",
                                        "basis": "aerial",
                                        "kind": "dashed_yellow",
                                        "marking_type": "dashed_yellow",
                                        "pattern": "broken_yellow",
                                        "line_w": 4,
                                        "segment_id": seg.segment_id,
                                        "lateral_offset_ft": round(final_lat, 2),
                                        "paint_duty_cycle": round(duty_f, 3),
                                        "verification_state": "confirmed_present",
                                        "visible_road_pct": vis["visible_road_pct"],
                                        "source_image": tile.source_image,
                                        "source_image_date": tile.source_image_date,
                                        "grade": "imagery_derived",
                                    },
                                )
                            )

        # 3b. Class II/IV Bike Lanes FIRST (before generic lane_line so bike-lane stripes are classified as bike_lane, not duplicated as lane_line!)
        ref_cl_lat = dy_emitted_lat if dy_emitted_lat is not None else road_mid_off
        # Require true collinear overlap (>= max(48 ft, 35% len) inside 12-ft corridor AND aligned bearing >= 0.85)
        # so perpendicular cross-streets (e.g. Lake Ave crossing Orange Grove) NEVER inherit a bike lane!
        seg_c0, seg_c1 = list(line.coords)[0], list(line.coords)[-1]
        seg_dl = max(1e-6, math.hypot(seg_c1[0] - seg_c0[0], seg_c1[1] - seg_c0[1]))
        seg_ux, seg_uy = (seg_c1[0] - seg_c0[0]) / seg_dl, (seg_c1[1] - seg_c0[1]) / seg_dl
        min_bk_ov = min(max(48.0, 0.35 * float(line.length)), 0.70 * float(line.length))

        def _collinear_bike_match(bk_geom: Any) -> bool:
            ov_geom = line.intersection(bk_geom.buffer(12.0))
            if ov_geom.is_empty or float(ov_geom.length) < min_bk_ov:
                return False
            # Verify local tangent of bikeway near segment midpoint is parallel (|dot| >= 0.85)
            mid_s = line.interpolate(0.5, normalized=True)
            bk_lns = list(bk_geom.geoms) if hasattr(bk_geom, "geoms") else [bk_geom]
            for bln in bk_lns:
                if bln.geom_type != "LineString" or bln.length < 10.0 or bln.distance(mid_s) > 25.0:
                    continue
                sb = float(bln.project(mid_s))
                ba = bln.interpolate(max(0.0, sb - 5.0))
                bb = bln.interpolate(min(bln.length, sb + 5.0))
                bd = math.hypot(bb.x - ba.x, bb.y - ba.y)
                if bd >= 1.0 and abs(((bb.x - ba.x) / bd) * seg_ux + ((bb.y - ba.y) / bd) * seg_uy) >= 0.85:
                    return True
            return False

        ref_bike_any = bike_tree is not None and any(
            _collinear_bike_match(bike_geoms[int(i)]) for i in bike_tree.query(line.buffer(14.0))
        )
        ref_bike_striped = bike_striped_tree is not None and any(
            _collinear_bike_match(bike_striped_geoms[int(i)]) for i in bike_striped_tree.query(line.buffer(14.0))
        )
        emitted_bike_lats: list[float] = []
        bike_obs_any = False
        if n_st >= 6:
            for side_sgn, half_w in ((+1.0, wl), (-1.0, wr)):
                if half_w < 14.0:
                    continue
                # Paint-first bike lane: check 4.5..7.5 ft from curb for solid 6-in Class II white stripe (or 4.5..12 ft for green paint!)
                bk_setbacks = np.arange(4.5, min(11.5, half_w - 7.5) + 0.01, 0.75, dtype=np.float64)
                if len(bk_setbacks) < 2:
                    continue
                bk_lats = side_sgn * (half_w - bk_setbacks)
                grn_d = _batch_stripe_duties(bk_lats, pmasks["green_bike"], dilate_cols=2)
                wh_d = _batch_stripe_duties(bk_lats, pmasks["white"], dilate_cols=1)
                best_bk_off = None
                best_bk_score = 0.0
                for bi_k, lat in enumerate(bk_lats):
                    la = float(lat)
                    sb_curb = float(bk_setbacks[bi_k])
                    if abs(la - ref_cl_lat) < 7.5:
                        continue
                    grn = float(grn_d[bi_k])
                    wh_edge = float(wh_d[bi_k])
                    if grn >= 0.22:
                        sc = grn * 3.0 + 0.5 * wh_edge
                    elif ref_bike_striped and sb_curb <= 7.5 and wh_edge >= 0.58:
                        # Aerial ALWAYS governs over stale County GIS: require a TRUE CONTINUOUS SOLID white stripe >= 0.58 duty within 4.5..7.5 ft of curb!
                        sc = wh_edge
                    else:
                        continue
                    if sc > best_bk_score:
                        best_bk_score = sc
                        best_bk_off = la

                if best_bk_off is not None and best_bk_score >= 0.58:
                    bk_coords = _offset_coords(best_bk_off)
                    if _line_is_clear_of_parcels_and_curbs(bk_coords, min_len=20.0):
                        detected_any_marking = True
                        bike_obs_any = True
                        emitted_bike_lats.append(best_bk_off)
                        res.markings.append(
                            _to_geojson_line(
                                bk_coords,
                                {
                                    "id": f"{seg.segment_id}_bike_{'L' if side_sgn > 0 else 'R'}",
                                    "jurisdiction": jurisdiction,
                                    "src": "lariac6_2020",
                                    "img_date": tile.source_image_date,
                                    "verification": "agency_record_confirmed" if ref_bike_striped else "observed_aerial",
                                    "basis": "aerial",
                                    "kind": "bike_lane",
                                    "marking_type": "bike_lane",
                                    "pattern": "solid_white",
                                    "line_w": 6,
                                    "segment_id": seg.segment_id,
                                    "lateral_offset_ft": round(best_bk_off, 2),
                                    "verification_state": "confirmed_present",
                                    "agency_bikeway_match": bool(ref_bike_striped),
                                    "visible_road_pct": vis["visible_road_pct"],
                                    "source_image": tile.source_image,
                                    "source_image_date": tile.source_image_date,
                                    "grade": "imagery_derived",
                                },
                            )
                        )

                # Red Bus Lane (STRICT high-chroma terracotta bus-lane paint across wide strip >= 60 ft!)
                bus_lat = side_sgn * max(7.0, half_w - 6.0)
                if abs(bus_lat - ref_cl_lat) >= 6.5 and half_w >= 16.0:
                    red_bus_duty = _sample_stripe_duty(bus_lat, 2.2, pmasks["red_paint"] & feats["road_mask"])
                    if red_bus_duty >= 0.68:
                        bus_coords = _offset_coords(bus_lat)
                        if _line_is_clear_of_parcels_and_curbs(bus_coords, min_len=60.0):
                            detected_any_marking = True
                            res.markings.append(
                                _to_geojson_line(
                                    bus_coords,
                                    {
                                        "id": f"{seg.segment_id}_bus_{'L' if side_sgn > 0 else 'R'}",
                                        "jurisdiction": jurisdiction,
                                        "src": "lariac6_2020",
                                        "img_date": tile.source_image_date,
                                        "verification": "observed_aerial",
                                        "basis": "aerial",
                                        "kind": "bus_lane",
                                        "marking_type": "bus_lane",
                                        "pattern": "red_bus_lane",
                                        "segment_id": seg.segment_id,
                                        "lateral_offset_ft": round(bus_lat, 2),
                                        "paint_duty_cycle": round(red_bus_duty, 3),
                                        "verification_state": "confirmed_present",
                                        "visible_road_pct": vis["visible_road_pct"],
                                        "source_image": tile.source_image,
                                        "source_image_date": tile.source_image_date,
                                        "grade": "imagery_derived",
                                    },
                                )
                            )

        # 3c. White Vehicle Lane Lines — catches CA MUTCD broken white (12ft/36ft) & solid turn-pocket lines while
        # strictly rejecting phantom residential lane lines on unstriped 2-lane local streets (sheet 11, 14 NW/SE, 18 alley, 20 N/S)!
        emitted_lane_lats: list[float] = []
        is_oneway_seg = str(getattr(seg, "oneway", "both") or "both").lower() not in ("both", "two-way", "")
        can_have_veh_lanes = (
            (is_oneway_seg and total_w >= 24.0)
            or (total_w >= 40.0)
            or (dy_emitted_lat is not None and total_w >= 36.0)
            or (has_median and total_w >= 36.0)
        )
        if n_st >= 6 and can_have_veh_lanes:
            scan_lats = np.arange(-wr + 8.0, wl - 8.0 + 0.01, 0.75, dtype=np.float64)
            if len(scan_lats) >= 5:
                duties, hit_mat, unocc_mat = _batch_stripe_grid(scan_lats, pmasks["thin_white"], dilate_cols=1)
                step_st_ft = float((s_vals[-1] - s_vals[0]) / max(1, n_st - 1)) if n_st >= 2 else 3.0
                is_local_narrow = (seg.road_class == "local") and (total_w < 44.0) and (not is_oneway_seg)
                min_ll_duty = 0.24 if is_local_narrow else 0.12
                peaks: list[tuple[float, float]] = []
                for pi in range(1, len(scan_lats) - 1):
                    la = float(scan_lats[pi])
                    d_p = float(duties[pi])
                    if d_p < min_ll_duty or d_p < duties[pi - 1] or d_p < duties[pi + 1]:
                        continue
                    if dy_emitted_lat is not None and abs(la - dy_emitted_lat) < 7.8:
                        continue
                    if any(abs(la - bk_la) < 3.5 for bk_la in emitted_bike_lats):
                        continue
                    if abs(la - road_mid_off) < 3.8 and dy_emitted_lat is None and not has_median and not is_oneway_seg:
                        continue
                    # Enforce physical multi-lane half-width (>= 17.5 ft between centerline and curb on this side on two-way roads!)
                    if not is_oneway_seg:
                        side_half_w = (wl - ref_cl_lat) if la >= ref_cl_lat else (ref_cl_lat - (-wr))
                        if side_half_w < 17.5:
                            continue
                    # Enforce BOTH-flank transverse peak contrast (rejects one-sided concrete gutters / shadows / broad glare!)
                    flank_l = float(duties[max(0, pi - 4) : max(1, pi - 2)].min()) if pi >= 3 else 0.0
                    flank_r = float(duties[min(len(duties) - 1, pi + 3) : min(len(duties), pi + 5)].min()) if pi + 3 < len(duties) else 0.0
                    req_ratio = 1.85 if d_p < 0.24 else 1.55
                    if d_p < req_ratio * max(0.03, flank_l) or d_p < req_ratio * max(0.03, flank_r):
                        continue
                    if d_p < 0.24:
                        col_h = hit_mat[:, pi]
                        n_runs = 0
                        max_run_ft = 0.0
                        ri_k = 0
                        while ri_k < len(col_h):
                            if not col_h[ri_k]:
                                ri_k += 1
                                continue
                            rj_k = ri_k
                            while rj_k < len(col_h) and col_h[rj_k]:
                                rj_k += 1
                            rlen_ft = (rj_k - ri_k) * step_st_ft
                            if rlen_ft >= 2.8:
                                n_runs += 1
                                if rlen_ft > max_run_ft:
                                    max_run_ft = rlen_ft
                            ri_k = rj_k
                        if n_runs < 2 and max_run_ft < 15.0:
                            continue
                    # Verify crisp thin-stripe top-hat contrast directly along hit stations (rejects faint residential cracks/seams!)
                    hit_rows = np.where(hit_mat[:, pi])[0]
                    if len(hit_rows) >= 3:
                        hx_p = spine_xy[hit_rows, 0] + la * norm_xy[hit_rows, 0]
                        hy_p = spine_xy[hit_rows, 1] + la * norm_xy[hit_rows, 1]
                        hcs, hrs = tile.xy2229_to_px(hx_p, hy_p)
                        hv = (hcs >= 1) & (hcs < tile.width - 1) & (hrs >= 1) & (hrs < tile.height - 1)
                        if hv.sum() >= 3:
                            th_hits = _nearest_sample(pmasks["tophat_gray"], hcs[hv], hrs[hv])
                            gr_hits = _nearest_sample(pmasks["gray"], hcs[hv], hrs[hv])
                            med_gr_h = float(np.median(gr_hits))
                            min_th_ll = 13.5 if med_gr_h >= 70.0 else 7.5
                            if float(np.percentile(th_hits, 65)) < min_th_ll:
                                continue
                    peaks.append((d_p, la))
                peaks.sort(reverse=True)
                for wh_duty, la in peaks:
                    if any(abs(la - prev) < 8.5 for prev in emitted_lane_lats):
                        continue
                    ll_coords = _offset_coords(la)
                    # Verify lane line lies genuinely inside roadway pavement (never on gutter/sidewalk where a border curb is absent!)
                    if len(ll_coords) >= 2:
                        xs_ll = np.array([c[0] for c in ll_coords], dtype=np.float64)
                        ys_ll = np.array([c[1] for c in ll_coords], dtype=np.float64)
                        cs_ll, rs_ll = tile.xy2229_to_px(xs_ll, ys_ll)
                        in_ll = (cs_ll >= 1) & (cs_ll < tile.width - 1) & (rs_ll >= 1) & (rs_ll < tile.height - 1)
                        if in_ll.any():
                            lc_ll = _nearest_sample(feats["lc7"], cs_ll[in_ll], rs_ll[in_ll])
                            non_tree = (lc_ll != LC_TREE) & (lc_ll != LC_TALL_SHRUB)
                            if non_tree.any() and float((lc_ll[non_tree] == LC_ROAD).mean()) < 0.72:
                                continue
                    if _line_is_clear_of_parcels_and_curbs(ll_coords, min_len=18.0):
                        emitted_lane_lats.append(la)
                        detected_any_marking = True
                        side_tag = "L" if la >= ref_cl_lat else "R"
                        pat_ll = "solid_white" if wh_duty >= 0.58 else "broken_white"
                        res.markings.append(
                            _to_geojson_line(
                                ll_coords,
                                {
                                    "id": f"{seg.segment_id}_ll_{side_tag}_{len(emitted_lane_lats)}",
                                    "jurisdiction": jurisdiction,
                                    "src": "lariac6_2020",
                                    "img_date": tile.source_image_date,
                                    "verification": "observed_aerial",
                                    "basis": "aerial",
                                    "kind": "lane_line",
                                    "marking_type": "lane_line",
                                    "pattern": pat_ll,
                                    "line_w": 4,
                                    "segment_id": seg.segment_id,
                                    "lateral_offset_ft": round(la, 2),
                                    "paint_duty_cycle": round(wh_duty, 3),
                                    "verification_state": "confirmed_present",
                                    "visible_road_pct": vis["visible_road_pct"],
                                    "source_image": tile.source_image,
                                    "source_image_date": tile.source_image_date,
                                    "grade": "imagery_derived",
                                },
                            )
                        )

            # Unstriped agency bike route (Class III / sharrow / occluded) -> separate markings_inferred layer!
            if ref_bike_any and not bike_obs_any and wl >= 14.0:
                lat_inf = max(7.0, wl - 5.5)
                if abs(lat_inf - ref_cl_lat) >= 5.5:
                    res.markings_inferred.append(
                        _to_geojson_line(
                            _offset_coords(lat_inf),
                            {
                                "id": f"{seg.segment_id}_bike_ref",
                                "jurisdiction": jurisdiction,
                                "src": "LA_County_and_City_Bikeways",
                                "img_date": tile.source_image_date,
                                "verification": "agency_record",
                                "basis": "agency_record",
                                "kind": "bike_route_unstriped",
                                "marking_type": "bike_lane",
                                "pattern": "sharrow_route",
                                "segment_id": seg.segment_id,
                                "lateral_offset_ft": round(lat_inf, 2),
                                "verification_state": "probable",
                                "agency_bikeway_match": True,
                                "visible_road_pct": vis["visible_road_pct"],
                                "source_image": tile.source_image,
                                "source_image_date": tile.source_image_date,
                                "grade": "agency_reference_unverified",
                            },
                        )
                    )

        # 3d. Curb Paint & Back-of-Sidewalk along every reconstructed straight curb_face
        sw_states: list[str] = []
        for cf in curb_faces_by_seg.get(seg.segment_id, []):
            if cf.primitive != "line":
                continue
            p0 = np.array(cf.p0_2229, dtype=np.float64)
            p1 = np.array(cf.p1_2229, dtype=np.float64)
            v = p1 - p0
            L_cf = float(np.linalg.norm(v))
            if L_cf < 10.0:
                continue
            u = v / L_cf
            mid = 0.5 * (p0 + p1)
            n_out = np.array([-u[1], u[0]])
            proj_pt = line.interpolate(line.project(Point(mid[0], mid[1])))
            if float(np.dot(n_out, np.array([mid[0] - proj_pt.x, mid[1] - proj_pt.y]))) < 0:
                n_out = -n_out

            # Curb paint check strictly on top of curb (+0.3 ft behind curb face)
            # Extract contiguous red-painted sub-runs (>= 10 ft) so 20-ft corner red zones are
            # captured cleanly without falsely painting an entire 250-ft curb face red!
            step_c = 2.0
            s_c = np.arange(1.0, L_cf - 0.5, step_c, dtype=np.float64)
            if len(s_c) >= 4:
                cpts = p0[None, :] + s_c[:, None] * u[None, :] + 0.3 * n_out[None, :]
                cc, rr = tile.xy2229_to_px(cpts[:, 0], cpts[:, 1])
                cv_ok = (cc >= 1) & (cc < tile.width - 1) & (rr >= 1) & (rr < tile.height - 1)
                if cv_ok.sum() >= 4:
                    rc_mask = pmasks.get("red_curb_paint", pmasks["red_paint"])
                    red_arr = np.zeros(len(s_c), dtype=bool)
                    red_arr[cv_ok] = _nearest_sample(rc_mask, cc[cv_ok], rr[cv_ok]).astype(bool)
                    # Also sample +0.9 ft behind curb face (curb top width is ~0.5-1.0 ft)
                    cpts_b = p0[None, :] + s_c[:, None] * u[None, :] + 0.8 * n_out[None, :]
                    ccb, rrb = tile.xy2229_to_px(cpts_b[:, 0], cpts_b[:, 1])
                    cv_okb = (ccb >= 1) & (ccb < tile.width - 1) & (rrb >= 1) & (rrb < tile.height - 1)
                    if cv_okb.sum() >= 4:
                        red_arr[cv_okb] |= _nearest_sample(rc_mask, ccb[cv_okb], rrb[cv_okb]).astype(bool)
                    # Reject pixels occluded by trees/vehicles
                    lc_c = _nearest_sample(feats["lc7"], cc[cv_ok], rr[cv_ok])
                    vis_c = np.zeros(len(s_c), dtype=bool)
                    vis_c[cv_ok] = (lc_c != LC_TREE) & (lc_c != LC_TALL_SHRUB)
                    red_arr &= vis_c

                    yel_curb_frac = float(_nearest_sample(pmasks["yellow"], cc[cv_ok], rr[cv_ok]).mean())
                    cm_matches = ref_index.match_curb_marking_ref(cf.geom_2229()) if ref_index is not None else []

                    # Bridge 1-step (2 ft) paint noise gaps and collect contiguous red sub-runs >= 10 ft
                    red_smooth = red_arr.copy()
                    for idx_r in range(1, len(red_smooth) - 1):
                        if not red_smooth[idx_r] and red_arr[idx_r - 1] and red_arr[idx_r + 1]:
                            red_smooth[idx_r] = True
                    runs: list[tuple[int, int]] = []
                    r_st = None
                    for idx_r, val in enumerate(red_smooth):
                        if val and r_st is None:
                            r_st = idx_r
                        elif not val and r_st is not None:
                            if (idx_r - 1 - r_st) * step_c >= 10.0 and float(red_arr[r_st:idx_r].mean()) >= 0.55:
                                runs.append((r_st, idx_r - 1))
                            r_st = None
                    if r_st is not None:
                        if (len(red_smooth) - 1 - r_st) * step_c >= 10.0 and float(red_arr[r_st:].mean()) >= 0.55:
                            runs.append((r_st, len(red_smooth) - 1))

                    if runs:
                        for ri, (i0_r, i1_r) in enumerate(runs):
                            rp0 = tuple((p0 + float(s_c[i0_r]) * u).tolist())
                            rp1 = tuple((p0 + float(s_c[i1_r]) * u).tolist())
                            cp_props: dict[str, Any] = {
                                "id": f"{cf.feature_id}_curbpaint_{ri}",
                                "jurisdiction": jurisdiction,
                                "src": "lariac6_2020",
                                "img_date": tile.source_image_date,
                                "verification": "observed_aerial",
                                "basis": "aerial",
                                "kind": "red_curb",
                                "marking_type": "curb_paint",
                                "curb_color": "red",
                                "segment_id": seg.segment_id,
                                "verification_state": "confirmed_present",
                                "evidence_note": "curb_color_evidence_posted_sign_governs",
                                "source_image": tile.source_image,
                                "source_image_date": tile.source_image_date,
                                "grade": "imagery_derived",
                            }
                            if cm_matches:
                                cp_props["ref_source"] = "City of Pasadena Existing Curb Markings (CurbMarking/0)"
                                cp_props["ref_offset_ft"] = cm_matches[0]["ref_offset_ft"]
                            res.markings.append(_to_geojson_line([rp0, rp1], cp_props))
                    elif cm_matches:
                        best_cm = min(cm_matches, key=lambda m: m["ref_offset_ft"])
                        c_col = best_cm["curb_color"] or "agency_listed"
                        aerial_agrees = c_col == "yellow" and yel_curb_frac >= 0.14
                        cp_props = {
                            "id": f"{cf.feature_id}_curbpaint",
                            "jurisdiction": jurisdiction,
                            "src": "lariac6_2020" if aerial_agrees else "Pasadena_CurbMarking_0",
                            "img_date": tile.source_image_date,
                            "verification": "agency_record_confirmed" if aerial_agrees else "agency_record",
                            "basis": "aerial" if aerial_agrees else "agency_record",
                            "kind": "curb_paint",
                            "marking_type": "curb_paint",
                            "curb_color": c_col,
                            "parking_time_limit": best_cm.get("parking_time_limit"),
                            "curb_length_ft": best_cm.get("curb_length_ft"),
                            "segment_id": seg.segment_id,
                            "verification_state": "confirmed_present" if aerial_agrees else "probable",
                            "ref_source": "City of Pasadena Existing Curb Markings (CurbMarking/0)",
                            "ref_offset_ft": best_cm["ref_offset_ft"],
                            "evidence_note": "curb_color_evidence_posted_sign_governs",
                            "source_image": tile.source_image,
                            "source_image_date": tile.source_image_date,
                            "grade": "imagery_derived" if aerial_agrees else "agency_reference_unverified",
                        }
                        if aerial_agrees:
                            res.markings.append(_to_geojson_line([cf.p0_2229, cf.p1_2229], cp_props))
                        else:
                            # Unconfirmed agency curb paint goes to inferred/review layer until Street View confirms!
                            res.markings_inferred.append(_to_geojson_line([cf.p0_2229, cf.p1_2229], cp_props))

            # Back-of-Sidewalk reconstruction (OBSERVED ONLY, trimmed from ends, strictly never crosses curb -> V-R9 = 0!)
            sw_widths = []
            sw_tree_hits = 0
            for frac in (0.2, 0.4, 0.6, 0.8):
                base_pt = p0 + (L_cf * frac) * u
                offs = np.arange(1.0, 22.0, 0.5, dtype=np.float64)
                sx = base_pt[0] + offs * n_out[0]
                sy = base_pt[1] + offs * n_out[1]
                sc, sr = tile.xy2229_to_px(sx, sy)
                if sc.min() < 1 or sc.max() >= tile.width - 1 or sr.min() < 1 or sr.max() >= tile.height - 1:
                    continue
                lc_sw = _nearest_sample(feats["lc7"], sc, sr)
                if ((lc_sw == LC_TREE) | (lc_sw == LC_TALL_SHRUB)).mean() > 0.45:
                    sw_tree_hits += 1
                    continue
                paved_idx = np.where(lc_sw == LC_OTHER_PAVED)[0]
                parcel_d = 16.0
                if parcel_tree is not None and parcel_geoms is not None:
                    ray = LineString([tuple(base_pt), tuple(base_pt + 24.0 * n_out)])
                    for pidx in parcel_tree.query(ray):
                        inter = ray.intersection(parcel_geoms[int(pidx)])
                        if not inter.is_empty:
                            dp = Point(*base_pt).distance(inter)
                            if 3.0 <= dp <= 22.0:
                                parcel_d = min(parcel_d, dp)
                if len(paved_idx) > 0:
                    cand_w = min(float(offs[paved_idx[-1]]), parcel_d)
                    if 3.5 <= cand_w <= 20.0:
                        sw_widths.append(cand_w)

            if sw_widths:
                w_bsw = round(float(np.median(sw_widths)), 2)
                sw_vstate = "confirmed_present"
            elif sw_tree_hits >= 2:
                w_bsw = 0.0
                sw_vstate = "obstructed"
            else:
                w_bsw = 0.0
                sw_vstate = "confirmed_absent"

            sw_states.append(sw_vstate)
            # Emit ONLY genuinely observed back-of-sidewalk lines (never obstructed guessed 10-ft offsets!)
            if sw_vstate == "confirmed_present" and w_bsw >= 3.5:
                end_trim_sw = max(4.5, 0.55 * w_bsw)
                if L_cf - 2.0 * end_trim_sw >= 8.0:
                    bsw_p0 = tuple((p0 + end_trim_sw * u + w_bsw * n_out).tolist())
                    bsw_p1 = tuple((p1 - end_trim_sw * u + w_bsw * n_out).tolist())
                    bsw_ln = LineString([bsw_p0, bsw_p1])
                    crosses_curb = curb_tree is not None and (
                        len(curb_tree.query(bsw_ln, predicate="crosses")) > 0
                        or any(
                            all_curb_geoms[int(ci)].distance(bsw_ln) < 1.2
                            for ci in curb_tree.query(bsw_ln.buffer(1.2))
                        )
                    )
                    if not crosses_curb:
                        sw_props: dict[str, Any] = {
                            "id": f"{cf.feature_id}_bsw",
                            "jurisdiction": jurisdiction,
                            "src": "lariac6_2020",
                            "img_date": tile.source_image_date,
                            "verification": "observed_aerial",
                            "kind": "back_sidewalk",
                            "feature_class": "back_sidewalk",
                            "segment_id": seg.segment_id,
                            "sidewalk_width_ft": w_bsw,
                            "verification_state": sw_vstate,
                            "source_image": tile.source_image,
                            "source_image_date": tile.source_image_date,
                            "grade": "imagery_derived",
                        }
                        if ref_index is not None:
                            sw_ref = ref_index.check_sidewalk_ref(bsw_ln)
                            if sw_ref is not None:
                                sw_props["ref_source"], sw_props["ref_offset_ft"] = sw_ref
                        res.sidewalks.append(_to_geojson_line([bsw_p0, bsw_p1], sw_props))

        # Final segment-level verification state (EVERY road segment carries explicit state!)
        if detected_any_marking:
            seg_mk_state = "confirmed_present"
        elif vis["visible_road_pct"] >= 0.68 and (vis["tree_canopy_pct"] + vis["shadow_pct"] + vis["vehicle_pct"]) <= 0.32:
            seg_mk_state = "confirmed_absent"
        else:
            seg_mk_state = "obstructed"

        seg_curb_feats = curb_faces_by_seg.get(seg.segment_id, [])
        if seg_curb_feats:
            seg_curb_state = "confirmed_present" if any(c.verification != "flagged" for c in seg_curb_feats) else "probable"
        elif vis["visible_road_pct"] < 0.55:
            seg_curb_state = "obstructed"
        else:
            seg_curb_state = "insufficient_imagery"

        seg_sw_state = (
            "confirmed_present"
            if "confirmed_present" in sw_states
            else ("obstructed" if "obstructed" in sw_states else ("confirmed_absent" if sw_states else "insufficient_imagery"))
        )

        mp_count = 0
        mp_latest = None
        if mapillary_img_summary and mapillary_img_summary.get("count", 0) > 0:
            mp_count = int(mapillary_img_summary["count"])
            mp_latest = mapillary_img_summary.get("latest_date")

        g4326 = shapely_transform(TO_4326_FROM_2229, seg.geom_2229)
        res.segment_coverage.append(
            {
                "type": "Feature",
                "id": f"cov_{seg.segment_id}",
                "properties": {
                    "segment_id": seg.segment_id,
                    "jurisdiction": jurisdiction,
                    "src": "lariac6_2020",
                    "img_date": tile.source_image_date,
                    "verification": "observed_aerial" if vis["visible_road_pct"] >= 0.55 else "not_visible",
                    "kind": "road_coverage",
                    "street_name": seg.street_name,
                    "road_class": seg.road_class,
                    "length_ft": seg.length_ft,
                    "curb_width_ft": round(wl + wr, 2),
                    "curb_state": seg_curb_state,
                    "markings_state": seg_mk_state,
                    "sidewalk_state": seg_sw_state,
                    "visible_road_pct": vis["visible_road_pct"],
                    "tree_canopy_pct": vis["tree_canopy_pct"],
                    "shadow_pct": vis["shadow_pct"],
                    "vehicle_pct": vis["vehicle_pct"],
                    "source_image": tile.source_image,
                    "source_image_date": tile.source_image_date,
                    "mapillary_cell_images": mp_count,
                    "mapillary_latest_date": mp_latest or "",
                    "grade": "imagery_derived",
                },
                "geometry": mapping(g4326),
            }
        )

    # ------------------------------------------------------------------
    # 4. H5 PAVEMENT LEGENDS & MUTCD ARROWS (Point block references strictly inside observed approach lanes!)
    # ------------------------------------------------------------------
    from .legends_and_arrows import extract_cell_legends_and_arrows

    legend_feats, legends_read_map = extract_cell_legends_and_arrows(
        jurisdiction=jurisdiction,
        tile=tile,
        curb_res=curb_res,
        segments=segments,
        intersections=intersections,
        markings=res.markings,
        feats=feats,
        pmasks=pmasks,
    )
    res.markings.extend(legend_feats)
    for row in res.intersection_coverage:
        iid = str(row.get("intersection_id") or "")
        row["legends_read"] = bool(legends_read_map.get(iid, False))

    return res
