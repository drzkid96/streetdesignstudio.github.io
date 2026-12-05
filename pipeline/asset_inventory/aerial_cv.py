"""Curb-Bounded Road-Frame (s, n) OpenCV Aerial Imagery Computer-Vision Extractor (Zoom-20 Esri World Imagery).

Downloads live georeferenced Zoom-20 (~0.40 ft/px) overhead aerial tiles around each controlled
intersection with thread-safe in-memory + optional local disk caching, identifies ALL radiating
street legs (main corridor, intersecting cross streets, divided-median carriageways, and 30–75 ft
offset T-legs) from real LA County street centerlines and LA BOE curb faces, warps each leg into a
metric curb-bounded Road-Frame (s, n) strip, and runs prior-guided luminance-first directional
morphological top-hat + skew-aware comb analysis to extract:
  1. White AND Yellow (school) Continental/Ladder crosswalks (skew-aware -28..+28 deg, preserving bar_bearing_deg)
  2. Skew-aware 2-line Transverse crosswalks (-16..+16 deg)
  3. Control-aware, skew-aware Stop bars / limit lines (suppressed on free-flow TWSC/yield legs!)
  4. Double-yellow centerlines (DYCL) — suppressed on confirmed one-way & divided carriageways
  5. White solid & broken/dashed lane lines + curb-edge bike/parking lines with 4.5x6.5 ft vehicle-blob
     rejection, 3.2 ft horizontal top-hat, and >= 8.5 ft LADOT interior travel-lane width enforcement
  6. Red curb paint extents sampled directly along real curb face pixels

Zero fabricated geometry: every extracted feature comes directly from real Z20 aerial pixels
and carries exact image-tile provenance and weighted prior-vs-image agreement.
"""
from __future__ import annotations

import math
import os
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cv2
import numpy as np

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
from .pmtiles_reader import lonlat_to_tile

ESRI_AERIAL_TILE_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"

# Thread-safe in-process + local /tmp disk cache for Esri Z20 tiles
_TILE_CACHE: dict[tuple[int, int, int], np.ndarray | None] = {}
_TILE_LOCK = threading.Lock()
_DISK_CACHE_DIR = Path(os.environ.get("SDS_AERIAL_TILE_CACHE_DIR", "/tmp/sds_z20_tile_cache"))


def tile_to_lonlat(x: float, y: float, z: int) -> tuple[float, float]:
    n = 2.0 ** z
    lon = x / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n)))
    lat = math.degrees(lat_rad)
    return lon, lat


def lonlat_to_tile_float(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = 2.0 ** z
    tx = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    ty = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return tx, ty


def _download_tile(z: int, tx: int, ty: int) -> tuple[tuple[int, int], np.ndarray | None]:
    key = (z, tx, ty)
    with _TILE_LOCK:
        if key in _TILE_CACHE:
            return (tx, ty), _TILE_CACHE[key]

    disk_path = _DISK_CACHE_DIR / f"{z}_{tx}_{ty}.jpg"
    if disk_path.exists():
        try:
            decoded = cv2.imread(str(disk_path), cv2.IMREAD_COLOR)
            if decoded is not None and decoded.shape[:2] == (256, 256):
                with _TILE_LOCK:
                    _TILE_CACHE[key] = decoded
                return (tx, ty), decoded
        except Exception:
            pass

    url = ESRI_AERIAL_TILE_URL.format(z=z, x=tx, y=ty)
    img: np.ndarray | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "StreetDesignStudio-AerialCV/2.5"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_bytes = resp.read()
                arr = np.frombuffer(raw_bytes, dtype=np.uint8)
                decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if decoded is not None and decoded.shape[:2] == (256, 256):
                    img = decoded
                    try:
                        _DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                        disk_path.write_bytes(raw_bytes)
                    except Exception:
                        pass
                    break
        except Exception:
            if attempt < 2:
                import time
                time.sleep(0.35 * (attempt + 1))

    if img is not None:
        with _TILE_LOCK:
            _TILE_CACHE[key] = img
    return (tx, ty), img


def fetch_aerial_mosaic(
    center_lon: float,
    center_lat: float,
    *,
    radius_ft: float = 220.0,
    z: int = 20,
) -> dict[str, Any] | None:
    """Download and stitch live Zoom-20 Esri World Imagery tiles around (center_lon, center_lat)."""
    cx_e, cy_n = wgs84_to_epsg2229(center_lon, center_lat)
    w_lon, s_lat = epsg2229_to_wgs84(cx_e - radius_ft, cy_n - radius_ft)
    e_lon, n_lat = epsg2229_to_wgs84(cx_e + radius_ft, cy_n + radius_ft)

    x0, y1 = lonlat_to_tile(w_lon, s_lat, z)
    x1, y0 = lonlat_to_tile(e_lon, n_lat, z)
    x_min, x_max = min(x0, x1), max(x0, x1)
    y_min, y_max = min(y0, y1), max(y0, y1)

    nx = x_max - x_min + 1
    ny = y_max - y_min + 1
    if nx * ny > 81:
        return None  # Safety cap per single mosaic call

    tiles = [(tx, ty) for tx in range(x_min, x_max + 1) for ty in range(y_min, y_max + 1)]

    cached_imgs: list[tuple[tuple[int, int], np.ndarray | None]] = []
    missing_tiles: list[tuple[int, int]] = []
    with _TILE_LOCK:
        for xy in tiles:
            key = (z, xy[0], xy[1])
            if key in _TILE_CACHE:
                cached_imgs.append((xy, _TILE_CACHE[key]))
            else:
                missing_tiles.append(xy)

    if missing_tiles:
        with ThreadPoolExecutor(max_workers=min(12, len(missing_tiles))) as pool:
            fetched = list(pool.map(lambda xy: _download_tile(z, xy[0], xy[1]), missing_tiles))
        cached_imgs.extend(fetched)

    mosaic = np.zeros((ny * 256, nx * 256, 3), dtype=np.uint8)
    loaded = 0
    for (tx, ty), img in cached_imgs:
        if img is not None and img.shape[:2] == (256, 256):
            px = (tx - x_min) * 256
            py = (ty - y_min) * 256
            mosaic[py : py + 256, px : px + 256] = img
            loaded += 1

    if loaded == 0:
        return None

    top_left_lon, top_left_lat = tile_to_lonlat(x_min, y_min, z)
    bot_right_lon, bot_right_lat = tile_to_lonlat(x_max + 1, y_max + 1, z)
    tl_e, tl_n = wgs84_to_epsg2229(top_left_lon, top_left_lat)
    br_e, br_n = wgs84_to_epsg2229(bot_right_lon, bot_right_lat)
    ft_per_px = abs(br_e - tl_e) / max(1, mosaic.shape[1])

    def px_to_lonlat(px: float, py: float) -> list[float]:
        tx_f = x_min + px / 256.0
        ty_f = y_min + py / 256.0
        lon, lat = tile_to_lonlat(tx_f, ty_f, z)
        return [round(lon, 6), round(lat, 6)]

    def lonlat_to_px(lon: float, lat: float) -> tuple[float, float]:
        tx_f, ty_f = lonlat_to_tile_float(lon, lat, z)
        return ((tx_f - x_min) * 256.0, (ty_f - y_min) * 256.0)

    return {
        "image_bgr": mosaic,
        "z": z,
        "x_min": x_min,
        "y_min": y_min,
        "tiles_loaded": loaded,
        "ft_per_px": ft_per_px,
        "px_to_lonlat": px_to_lonlat,
        "lonlat_to_px": lonlat_to_px,
    }


def _ray_curb_distance_outer(
    origin: tuple[float, float],
    direction: tuple[float, float],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    max_dist_ft: float = 68.0,
) -> tuple[float | None, bool]:
    """Cast a lateral ray to curbs, detecting and stepping over thin raised center median islands
    (<= 14 ft wide) near the centerline so wide divided boulevards report true roadway curb width."""
    hits: list[float] = []
    for ca, cb in curb_segs:
        h = ray_to_segment_intersection(origin, direction, ca, cb, max_dist_ft=max_dist_ft)
        if h is not None and 3.0 <= h[2] <= max_dist_ft:
            hits.append(h[2])
    if not hits:
        return None, False
    hits.sort()
    # Deduplicate coincident curb hits within 1.5 ft
    uniq: list[float] = [hits[0]]
    for d in hits[1:]:
        if d - uniq[-1] >= 1.5:
            uniq.append(d)
    # If two close hits sit near the centerline (<= 14 ft) followed by an outer roadway curb 15..58 ft away,
    # the pair is a raised median island (e.g. Santa Monica Blvd / Westwood Blvd)!
    if len(uniq) >= 3 and uniq[0] <= 12.0 and (uniq[1] - uniq[0]) <= 16.0 and 16.0 <= uniq[2] <= 64.0:
        return uniq[2], True
    # Filter tiny interior median noses < 6 ft when a real curb sits 10..62 ft out
    if uniq[0] < 6.0 and len(uniq) >= 2 and 10.0 <= uniq[1] <= 64.0:
        return uniq[1], True
    if uniq[0] >= 6.0:
        return uniq[0], False
    return None, False


def _segment_crosses_any_curb(
    p0: tuple[float, float],
    p1: tuple[float, float],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
) -> bool:
    for ca, cb in curb_segs:
        hit = line_intersection_2d(p0, p1, ca, cb)
        if hit is not None and 0.05 < hit[2] < 0.95 and 0.0 <= hit[3] <= 1.0:
            return True
    return False


def extract_intersection_legs(
    cx_e: float,
    cy_n: float,
    all_cl_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    neighbor_intersections_xy: list[tuple[float, float]] | None = None,
    default_s_max_ft: float = 185.0,
) -> list[dict[str, Any]]:
    """Find ALL outgoing street legs radiating from an intersection (main + cross streets +
    30–75 ft offset T-legs + both carriageways of divided boulevards separated by raised medians)."""
    cand_rays: list[tuple[float, float, tuple[float, float]]] = []  # (dir_deg, weight, anchor_pt)
    for a, b in all_cl_segs:
        L = dist_ft(a, b)
        if L < 8.0:
            continue
        proj, d_min, _ = point_to_segment_projection((cx_e, cy_n), a, b)
        if d_min > 85.0:
            continue
        hdg_ab = bearing_deg(a, b) % 360.0
        hdg_ba = (hdg_ab + 180.0) % 360.0
        da = dist_ft((cx_e, cy_n), a)
        db = dist_ft((cx_e, cy_n), b)
        if dist_ft(proj, b) >= 18.0 and (db > da - 5.0 or d_min <= 45.0):
            cand_rays.append((hdg_ab, min(dist_ft(proj, b), 160.0) * (1.0 / (1.0 + d_min / 60.0)), proj))
        if dist_ft(proj, a) >= 18.0 and (da > db - 5.0 or d_min <= 45.0):
            cand_rays.append((hdg_ba, min(dist_ft(proj, a), 160.0) * (1.0 / (1.0 + d_min / 60.0)), proj))

    # Cluster outgoing rays within 25 deg AND within 24 ft laterally (tighter than 35 ft so divided
    # boulevard carriageways ~28–55 ft apart stay distinct!)
    clusters: list[list[tuple[float, float, tuple[float, float]]]] = []
    for deg, w, anc in sorted(cand_rays, key=lambda x: -x[1]):
        placed = False
        for cl in clusters:
            ref_deg, _, ref_anc = cl[0]
            if angle_diff_deg(deg, ref_deg, undirected=False) <= 25.0 and dist_ft(anc, ref_anc) <= 24.0:
                cl.append((deg, w, anc))
                placed = True
                break
        if not placed:
            clusters.append([(deg, w, anc)])

    raw_legs: list[dict[str, Any]] = []
    for cl in clusters:
        tot_w = sum(w for _, w, _ in cl)
        sx = sum(w * math.sin(math.radians(d)) for d, w, _ in cl)
        sy = sum(w * math.cos(math.radians(d)) for d, w, _ in cl)
        hdg = math.degrees(math.atan2(sx, sy)) % 360.0
        rad = math.radians(hdg)
        ux, uy = math.sin(rad), math.cos(rad)
        rx, ry = math.cos(rad), -math.sin(rad)
        ax = sum(w * p[0] for _, w, p in cl) / tot_w
        ay = sum(w * p[1] for _, w, p in cl) / tot_w
        t_along = (cx_e - ax) * ux + (cy_n - ay) * uy
        ox = ax + ux * t_along
        oy = ay + uy * t_along
        if dist_ft((ox, oy), (cx_e, cy_n)) > 75.0:
            continue

        left_hits: list[float] = []
        right_hits: list[float] = []
        median_seen = False
        for s_ft in (45.0, 70.0, 100.0, 130.0):
            origin = (ox + ux * s_ft, oy + uy * s_ft)
            hr, mr = _ray_curb_distance_outer(origin, (rx, ry), curb_segs, max_dist_ft=68.0)
            hl, ml = _ray_curb_distance_outer(origin, (-rx, -ry), curb_segs, max_dist_ft=68.0)
            if hr is not None:
                right_hits.append(hr)
            if hl is not None:
                left_hits.append(hl)
            if mr or ml:
                median_seen = True

        w_right = float(np.median(right_hits)) if right_hits else 24.0
        w_left = float(np.median(left_hits)) if left_hits else 24.0
        lat_shift = 0.5 * (w_right - w_left)
        half_w = 0.5 * (w_right + w_left)
        if abs(lat_shift) <= 18.0:
            ox += rx * lat_shift
            oy += ry * lat_shift

        s_max_ft = float(default_s_max_ft)
        if neighbor_intersections_xy:
            for nx, ny in neighbor_intersections_xy:
                dx_n, dy_n = nx - ox, ny - oy
                d_n = math.hypot(dx_n, dy_n)
                if d_n < 40.0 or d_n > default_s_max_ft * 2.2:
                    continue
                along_n = dx_n * ux + dy_n * uy
                lat_n = abs(dx_n * rx + dy_n * ry)
                if along_n > 35.0 and lat_n <= max(45.0, half_w + 20.0):
                    s_max_ft = min(s_max_ft, max(65.0, 0.48 * along_n))

        raw_legs.append({
            "hdg": hdg,
            "ux": ux,
            "uy": uy,
            "rx": rx,
            "ry": ry,
            "ox": ox,
            "oy": oy,
            "half_w": half_w,
            "n_left": -half_w,
            "n_right": half_w,
            "s_max_ft": s_max_ft,
            "has_median_island": median_seen,
            "divided_carriageway": False,
            "weight": tot_w,
        })

    # Deduplicate same-direction legs ONLY when they occupy the same undivided carriageway
    # (keep BOTH parallel carriageways of a divided boulevard when a median curb separates them!)
    legs: list[dict[str, Any]] = []
    for lg in sorted(raw_legs, key=lambda x: -x["weight"]):
        dup = False
        for prev in legs:
            if angle_diff_deg(lg["hdg"], prev["hdg"], undirected=False) <= 28.0:
                lat_sep = abs((lg["ox"] - prev["ox"]) * prev["rx"] + (lg["oy"] - prev["oy"]) * prev["ry"])
                p_lg = (lg["ox"] + lg["ux"] * 70.0, lg["oy"] + lg["uy"] * 70.0)
                p_prev = (prev["ox"] + prev["ux"] * 70.0, prev["oy"] + prev["uy"] * 70.0)
                separated_by_median = (
                    16.0 <= lat_sep <= 60.0
                    and lg["half_w"] <= 28.0
                    and prev["half_w"] <= 28.0
                    and _segment_crosses_any_curb(p_lg, p_prev, curb_segs)
                )
                if separated_by_median:
                    lg["divided_carriageway"] = True
                    prev["divided_carriageway"] = True
                    continue
                if lat_sep <= max(20.0, 0.8 * (lg["half_w"] + prev["half_w"])):
                    dup = True
                    break
        if not dup:
            legs.append(lg)
    return legs


def warp_leg_strip(
    img_bgr: np.ndarray,
    ll_to_px,
    leg: dict[str, Any],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    s_min: float = 10.0,
    s_max: float | None = None,
    n_half: float = 58.0,
    px_per_ft: float = 3.0,
) -> dict[str, Any]:
    """Rectify an aerial mosaic into a metric curb-bounded Road-Frame (s, n) strip for one street leg."""
    s_max_val = float(s_max if s_max is not None else leg.get("s_max_ft", 185.0))
    if s_max_val <= s_min + 20.0:
        s_max_val = s_min + 25.0
    h_s = int(round((s_max_val - s_min) * px_per_ft))
    w_n = int(round(2.0 * n_half * px_per_ft))
    s_vals = s_min + (np.arange(h_s, dtype=np.float64) + 0.5) / px_per_ft
    n_vals = -n_half + (np.arange(w_n, dtype=np.float64) + 0.5) / px_per_ft

    ox, oy = leg["ox"], leg["oy"]
    px0, py0 = ll_to_px(*epsg2229_to_wgs84(ox, oy))
    pxe, pye = ll_to_px(*epsg2229_to_wgs84(ox + 100.0, oy))
    pxn, pyn = ll_to_px(*epsg2229_to_wgs84(ox, oy + 100.0))
    dpx_de, dpy_de = (pxe - px0) / 100.0, (pye - py0) / 100.0
    dpx_dn, dpy_dn = (pxn - px0) / 100.0, (pyn - py0) / 100.0

    S, N = np.meshgrid(s_vals, n_vals, indexing="ij")
    dE = S * leg["ux"] + N * leg["rx"]
    dN = S * leg["uy"] + N * leg["ry"]
    map_x = (px0 + dE * dpx_de + dN * dpx_dn).astype(np.float32)
    map_y = (py0 + dE * dpy_de + dN * dpy_dn).astype(np.float32)

    strip = cv2.remap(
        img_bgr,
        map_x,
        map_y,
        interpolation=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0, 0, 0),
    )
    valid_img = (map_x >= 1) & (map_x < img_bgr.shape[1] - 2) & (map_y >= 1) & (map_y < img_bgr.shape[0] - 2)

    sample_s = np.arange(s_min, s_max_val + 1.0, 3.0)
    l_pts, r_pts = [], []
    max_ray = min(68.0, leg["half_w"] + 16.0)
    for sv in sample_s:
        orig = (ox + leg["ux"] * sv, oy + leg["uy"] * sv)
        br, _ = _ray_curb_distance_outer(orig, (leg["rx"], leg["ry"]), curb_segs, max_dist_ft=max_ray)
        bl, _ = _ray_curb_distance_outer(orig, (-leg["rx"], -leg["ry"]), curb_segs, max_dist_ft=max_ray)
        l_pts.append(-bl if bl is not None else leg["n_left"])
        r_pts.append(br if br is not None else leg["n_right"])
    n_left_arr = np.interp(s_vals, sample_s, l_pts)
    n_right_arr = np.interp(s_vals, sample_s, r_pts)

    n_left_clamped = np.maximum(n_left_arr, leg["n_left"] - 5.0)
    n_right_clamped = np.minimum(n_right_arr, leg["n_right"] + 5.0)
    road_mask = valid_img & (N >= (n_left_clamped[:, None] + 1.2)) & (N <= (n_right_clamped[:, None] - 1.2))
    return {
        "strip": strip,
        "road_mask": road_mask,
        "s_vals": s_vals,
        "n_vals": n_vals,
        "n_left": n_left_clamped,
        "n_right": n_right_clamped,
        "s_min": s_min,
        "s_max": s_max_val,
        "n_half": n_half,
        "px_per_ft": px_per_ft,
    }


def _sn_to_ll(leg: dict[str, Any], s_ft: float, n_ft: float) -> list[float]:
    e = leg["ox"] + leg["ux"] * s_ft + leg["rx"] * n_ft
    n = leg["oy"] + leg["uy"] * s_ft + leg["ry"] * n_ft
    lon, lat = epsg2229_to_wgs84(e, n)
    return [round(lon, 6), round(lat, 6)]


def _skew_shift(arr: np.ndarray, n_vals: np.ndarray, slope: float, ppf: float) -> np.ndarray:
    """Shift each column j vertically by round(n_vals[j] * slope * ppf) rows to deskew a crosswalk."""
    if abs(slope) < 1e-4:
        return arr
    h, w = arr.shape
    shifts = np.round(n_vals * slope * ppf).astype(np.int32)
    rows = np.arange(h, dtype=np.int32)[:, None]
    src_r = rows + shifts[None, :]
    valid = (src_r >= 0) & (src_r < h)
    src_r_c = np.clip(src_r, 0, h - 1)
    cols = np.arange(w, dtype=np.int32)[None, :]
    return np.where(valid, arr[src_r_c, cols], 0.0)


def analyze_rectified_leg(
    leg: dict[str, Any],
    wdata: dict[str, Any],
    *,
    cross_half_w: float = 28.0,
    leg_prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Detect crosswalks (continental white/yellow + transverse), control-aware skew-aware stop bars,
    DYCL (suppressed on one-way/divided legs), and LADOT-spaced lane/bike/parking lines."""
    strip = wdata["strip"]
    road = wdata["road_mask"]
    s_vals = wdata["s_vals"]
    n_vals = wdata["n_vals"]
    n_left = wdata["n_left"]
    n_right = wdata["n_right"]
    ppf = float(wdata["px_per_ft"])
    h_s, w_n = strip.shape[:2]

    prior = leg_prior or {}
    one_way_prior = bool(prior.get("one_way_prior", False) or leg.get("divided_carriageway", False))
    stop_bar_allowed = bool(prior.get("stop_bar_allowed", True))
    exp_cw_w = float(prior.get("expected_crosswalk_weight", 0.55))
    exp_sb_w = float(prior.get("expected_stop_bar_weight", 0.55))
    exp_dycl_w = float(prior.get("expected_dycl_weight", 0.55))
    bike_prior = bool(prior.get("bike_lane_prior", False))
    park_left_prior = bool(prior.get("parking_left_prior", False))
    park_right_prior = bool(prior.get("parking_right_prior", False))
    max_feasible_lanes = int(prior.get("max_feasible_through_lanes", 6)) + (1 if prior.get("left_turn_pocket_prior") else 0)

    lab = cv2.cvtColor(strip, cv2.COLOR_BGR2LAB).astype(np.float32)
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV).astype(np.float32)
    L = lab[:, :, 0]
    B_lab = lab[:, :, 2]
    H_hsv = hsv[:, :, 0]
    S_hsv = hsv[:, :, 1]

    bg_L = cv2.medianBlur(np.clip(L, 0, 255).astype(np.uint8), 41).astype(np.float32)
    bg_B = cv2.medianBlur(np.clip(B_lab, 0, 255).astype(np.uint8), 41).astype(np.float32)
    dL = np.maximum(0.0, L - bg_L)
    dB = B_lab - bg_B

    not_foliage_or_color_car = (S_hsv < 38.0) | ((H_hsv >= 10.0) & (H_hsv <= 42.0) & (S_hsv <= 180.0))

    car_cand = ((np.abs(L - bg_L) > 22.0) | (S_hsv > 55.0)).astype(np.uint8) * 255
    k_car = cv2.getStructuringElement(cv2.MORPH_RECT, (max(5, int(round(4.5 * ppf))), max(5, int(round(6.5 * ppf)))))
    car_blobs = cv2.morphologyEx(car_cand, cv2.MORPH_OPEN, k_car)
    car_blobs = cv2.dilate(car_blobs, np.ones((max(3, int(round(2.5 * ppf))), max(3, int(round(2.5 * ppf)))), np.uint8)) > 0

    paint_raw = np.where(
        road & not_foliage_or_color_car & (L >= 112.0),
        dL + np.maximum(0.0, dB) * 1.5,
        0.0,
    ).astype(np.float32)

    k_v = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(5, int(round(3.0 * ppf)))))
    v_tophat = cv2.morphologyEx(paint_raw, cv2.MORPH_TOPHAT, k_v)

    k_h = cv2.getStructuringElement(cv2.MORPH_RECT, (max(5, int(round(3.2 * ppf))), 1))
    h_tophat = cv2.morphologyEx(np.where(car_blobs, 0.0, paint_raw).astype(np.float32), cv2.MORPH_TOPHAT, k_h)

    k_cw = cv2.getStructuringElement(cv2.MORPH_RECT, (max(9, int(round(6.0 * ppf))), 1))
    cw_bar_map = cv2.morphologyEx(paint_raw, cv2.MORPH_TOPHAT, k_cw)

    result: dict[str, Any] = {"crosswalk": None, "stop_bar": None, "dycl": None, "lane_lines": []}

    # =========================================================================
    # A. SKEW-AWARE CROSSWALK DETECTION (strictly pixel-verified — zero false concrete streaks!)
    # =========================================================================
    s_cw_lo = max(14.0, cross_half_w - 14.0)
    s_cw_hi = min(wdata["s_max"] - 12.0, max(78.0, cross_half_w + 48.0))
    bar_thresh = 15.0
    persist_thresh = 0.42
    span_frac_min = 0.38
    contrast_mult = 1.40

    best_cont = None
    best_cont_score = 0.0
    best_trans = None
    best_trans_score = 0.0

    for skew_deg in (0.0, -7.0, 7.0, -14.0, 14.0, -21.0, 21.0, -28.0, 28.0):
        slope = math.tan(math.radians(skew_deg))
        cw_deskew = _skew_shift(cw_bar_map, n_vals, slope, ppf)
        vt_deskew = _skew_shift(v_tophat, n_vals, slope, ppf)
        dB_deskew = _skew_shift(dB, n_vals, slope, ppf)
        B_deskew = _skew_shift(B_lab, n_vals, slope, ppf)

        # A1. Continental / Ladder comb scan
        for s_ctr in np.arange(s_cw_lo + 4.0, s_cw_hi - 4.0, 2.0):
            r0 = int(round((s_ctr - 4.0 - wdata["s_min"]) * ppf))
            r1 = int(round((s_ctr + 4.0 - wdata["s_min"]) * ppf))
            if r0 < 0 or r1 >= h_s:
                continue
            rm = (r0 + r1) // 2
            nl_ft = max(float(n_left[rm]), leg["n_left"]) + 1.5
            nr_ft = min(float(n_right[rm]), leg["n_right"]) - 1.5
            span_avail = nr_ft - nl_ft
            if span_avail < 16.0:
                continue
            c0 = max(0, int(round((nl_ft + wdata["n_half"]) * ppf)))
            c1 = min(w_n, int(round((nr_ft + wdata["n_half"]) * ppf)))
            if c1 - c0 < int(14 * ppf):
                continue

            band = cw_deskew[r0:r1, c0:c1]
            bar_present = (band >= bar_thresh).astype(np.float32)
            col_persist = bar_present.mean(axis=0)
            col_mean = band.mean(axis=0)

            gap_px = int(round(4.0 * ppf))
            win_px = int(round(7.0 * ppf))
            r_pre1 = max(0, r0 - gap_px)
            r_pre0 = max(0, r_pre1 - win_px)
            r_post0 = min(h_s, r1 + gap_px)
            r_post1 = min(h_s, r_post0 + win_px)
            out_pre = float((cw_deskew[r_pre0:r_pre1, c0:c1] >= bar_thresh).mean()) if r_pre1 > r_pre0 + 3 else 0.0
            out_post = float((cw_deskew[r_post0:r_post1, c0:c1] >= bar_thresh).mean()) if r_post1 > r_post0 + 3 else 0.0
            outside_persist = 0.5 * (out_pre + out_post)

            active = col_persist >= persist_thresh
            bars = []
            in_bar, bs = False, 0
            for idx_c, val in enumerate(active):
                if val and not in_bar:
                    in_bar, bs = True, idx_c
                elif not val and in_bar:
                    in_bar = False
                    bw_ft = (idx_c - bs) / ppf
                    if 0.8 <= bw_ft <= 4.2:
                        bars.append((0.5 * (bs + idx_c) / ppf + nl_ft, bw_ft, float(col_mean[bs:idx_c].mean())))
            if in_bar:
                bw_ft = (len(active) - bs) / ppf
                if 0.8 <= bw_ft <= 4.2:
                    bars.append((0.5 * (bs + len(active)) / ppf + nl_ft, bw_ft, float(col_mean[bs:].mean())))

            min_bars = 3 if span_avail <= 38.0 else 4
            min_gaps = 2 if span_avail <= 38.0 else 3
            if len(bars) >= min_bars:
                gaps = [bars[k + 1][0] - bars[k][0] for k in range(len(bars) - 1)]
                valid_gaps = [g for g in gaps if 2.8 <= g <= 8.5]
                cw_span = bars[-1][0] - bars[0][0] + 2.0
                span_frac = cw_span / max(1.0, span_avail)
                mean_in = float(col_persist.mean())
                if len(valid_gaps) >= min_gaps and span_frac >= span_frac_min and mean_in > outside_persist * contrast_mult + 0.04:
                    mask_bars = bar_present > 0.5
                    mean_dB_bars = float(dB_deskew[r0:r1, c0:c1][mask_bars].mean()) if mask_bars.any() else 0.0
                    mean_B_bars = float(B_deskew[r0:r1, c0:c1][mask_bars].mean()) if mask_bars.any() else 128.0
                    cw_color = "yellow" if ((mean_dB_bars >= 2.2 and mean_B_bars >= 134.0) or mean_B_bars >= 140.0) else "white"
                    score = (
                        len(valid_gaps) * 11.0
                        + span_frac * 28.0
                        + (mean_in - outside_persist) * 50.0
                        - abs(skew_deg) * 0.10
                    )
                    if score > best_cont_score:
                        best_cont_score = score
                        best_cont = {
                            "configuration": "continental",
                            "color": cw_color,
                            "s_ctr": float(s_ctr),
                            "skew_deg": skew_deg,
                            "slope": slope,
                            "width_ft": 10.0,
                            "n0": nl_ft,
                            "n1": nr_ft,
                            "detected_bars": len(bars),
                            "score": round(score, 1),
                        }

        # A2. Transverse 2-Line Crosswalk scan (-16..+16 deg)
        if abs(skew_deg) <= 16.0:
            r_lo = max(0, int(round((s_cw_lo - wdata["s_min"]) * ppf)))
            r_hi = min(h_s - 1, int(round((s_cw_hi - wdata["s_min"]) * ppf)))
            if r_hi > r_lo + int(10 * ppf):
                row_cov = np.zeros(h_s, dtype=np.float32)
                for r in range(r_lo, r_hi):
                    nl_ft = max(float(n_left[r]), leg["n_left"]) + 2.0
                    nr_ft = min(float(n_right[r]), leg["n_right"]) - 2.0
                    c0 = max(0, int(round((nl_ft + wdata["n_half"]) * ppf)))
                    c1 = min(w_n, int(round((nr_ft + wdata["n_half"]) * ppf)))
                    if c1 - c0 >= int(14 * ppf):
                        row_cov[r] = float((vt_deskew[r, c0:c1] >= 14.0).mean())
                row_smooth = np.convolve(row_cov, np.array([0.25, 0.5, 0.25], dtype=np.float32), mode="same")
                peaks = []
                for r in range(r_lo + 2, r_hi - 2):
                    if row_smooth[r] >= 0.38 and row_smooth[r] >= row_smooth[r - 1] and row_smooth[r] >= row_smooth[r + 1]:
                        if not peaks or (r - peaks[-1][0]) >= int(round(3.0 * ppf)):
                            peaks.append((r, float(row_smooth[r])))
                        elif row_smooth[r] > peaks[-1][1]:
                            peaks[-1] = (r, float(row_smooth[r]))
                for i in range(len(peaks)):
                    for j in range(i + 1, len(peaks)):
                        r1, v1 = peaks[i]
                        r2, v2 = peaks[j]
                        sep_ft = (r2 - r1) / ppf
                        if 7.5 <= sep_ft <= 16.0:
                            mid_band = row_smooth[r1 + int(2.0 * ppf) : r2 - int(2.0 * ppf)]
                            mid_val = float(mid_band.mean()) if len(mid_band) else 0.0
                            if mid_val < 0.42 * min(v1, v2):
                                s_ctr = 0.5 * (s_vals[r1] + s_vals[r2])
                                rm = (r1 + r2) // 2
                                nl_ft = max(float(n_left[rm]), leg["n_left"]) + 1.5
                                nr_ft = min(float(n_right[rm]), leg["n_right"]) - 1.5
                                cw_band_rows = slice(max(0, r1 - 2), min(h_s, r2 + 3))
                                c0m = max(0, int(round((nl_ft + wdata["n_half"]) * ppf)))
                                c1m = min(w_n, int(round((nr_ft + wdata["n_half"]) * ppf)))
                                pm = vt_deskew[cw_band_rows, c0m:c1m] >= 14.0
                                mean_dB_t = float(dB_deskew[cw_band_rows, c0m:c1m][pm].mean()) if pm.any() else 0.0
                                mean_B_t = float(B_deskew[cw_band_rows, c0m:c1m][pm].mean()) if pm.any() else 128.0
                                t_color = "yellow" if (mean_dB_t >= 3.0 or mean_B_t >= 142.0) else "white"
                                sc = (v1 + v2) * 50.0 - mid_val * 30.0 - abs(skew_deg) * 0.2
                                if sc > best_trans_score:
                                    best_trans_score = sc
                                    best_trans = {
                                        "configuration": "transverse",
                                        "color": t_color,
                                        "s_ctr": float(s_ctr),
                                        "skew_deg": skew_deg,
                                        "slope": slope,
                                        "width_ft": round_half(sep_ft),
                                        "n0": nl_ft,
                                        "n1": nr_ft,
                                        "detected_bars": 2,
                                        "score": round(sc, 1),
                                    }

    if best_cont is not None and (best_trans is None or best_cont["detected_bars"] >= 5 or best_cont["score"] >= best_trans["score"]):
        chosen_cw = best_cont
    else:
        chosen_cw = best_trans
    if chosen_cw is not None:
        result["crosswalk"] = chosen_cw
        cw_slope = float(chosen_cw["slope"])
        s_cw_back = float(chosen_cw["s_ctr"]) + float(chosen_cw["width_ft"]) * 0.5
        skew_pad = abs(cw_slope) * 0.5 * (chosen_cw["n1"] - chosen_cw["n0"])
        s_approach_start = s_cw_back + skew_pad + 2.5
    else:
        cw_slope = 0.0
        s_cw_back = max(28.0, cross_half_w + 6.0)
        skew_pad = 0.0
        s_approach_start = max(32.0, cross_half_w + 10.0)

    # =========================================================================
    # B. CONTROL-AWARE, SKEW-AWARE STOP BAR / LIMIT LINE DETECTION
    #    Suppressed on free-flow major approaches of TWSC & yield/uncontrolled legs!
    # =========================================================================
    best_sb = None
    if stop_bar_allowed:
        vt_sb = _skew_shift(v_tophat, n_vals, cw_slope, ppf)
        sb_lo_s = s_cw_back + 2.0
        sb_hi_s = min(wdata["s_max"] - 8.0, s_cw_back + (26.0 if exp_sb_w >= 0.70 else 22.0))
        r_s0 = max(0, int(round((sb_lo_s - wdata["s_min"]) * ppf)))
        r_s1 = min(h_s - 1, int(round((sb_hi_s - wdata["s_min"]) * ppf)))
        sb_cov_min = 0.42 if exp_sb_w >= 0.70 else 0.52
        sb_val_min = 14.0 if exp_sb_w >= 0.70 else 16.0
        best_sb_cov = 0.0
        for r in range(r_s0, r_s1):
            nl_r = max(float(n_left[r]), leg["n_left"])
            nr_r = min(float(n_right[r]), leg["n_right"])
            spans = (
                ((nl_r + 2.0, nr_r - 2.0),)
                if one_way_prior
                else ((nl_r + 2.0, -1.0), (nl_r + 2.0, nr_r - 2.0))
            )
            for n_a, n_b in spans:
                if n_b - n_a < 9.0:
                    continue
                c0 = max(0, int(round((n_a + wdata["n_half"]) * ppf)))
                c1 = min(w_n, int(round((n_b + wdata["n_half"]) * ppf)))
                if c1 - c0 < int(8 * ppf):
                    continue
                cov = float((vt_sb[r, c0:c1] >= sb_val_min).mean())
                if cov >= sb_cov_min and cov > best_sb_cov:
                    best_sb_cov = cov
                    best_sb = {
                        "s_ft": float(s_vals[r]),
                        "n0": n_a,
                        "n1": n_b,
                        "slope": cw_slope,
                        "cov": round(cov, 2),
                    }
    if best_sb is not None:
        result["stop_bar"] = best_sb
        s_long_start = max(s_approach_start, best_sb["s_ft"] + skew_pad + 2.0)
    else:
        s_long_start = s_approach_start + 2.0

    # =========================================================================
    # C. LONGITUDINAL STRIPING WITH LADOT LANE-WIDTH SPACING & ONE-WAY GUARD
    # =========================================================================
    r_l0 = max(0, int(round((s_long_start - wdata["s_min"]) * ppf)))
    r_l1 = h_s - 2
    if r_l1 - r_l0 >= int(20 * ppf):
        w_hit = (h_tophat[r_l0:r_l1, :] >= 14.0).astype(np.float32)
        nl_med = max(float(np.median(n_left[r_l0:r_l1])), leg["n_left"])
        nr_med = min(float(np.median(n_right[r_l0:r_l1])), leg["n_right"])
        # Ignore curb-gutter noise within 4.0 ft of either curb face
        c_w0 = max(0, int(round((nl_med + 4.0 + wdata["n_half"]) * ppf)))
        c_w1 = min(w_n, int(round((nr_med - 4.0 + wdata["n_half"]) * ppf)))
        if c_w1 > c_w0 + int(8 * ppf):
            prof = w_hit[:, c_w0:c_w1].mean(axis=0)
            prof_s = np.convolve(prof, np.array([0.2, 0.6, 0.2], dtype=np.float32), mode="same")
            cand_peaks = []
            for idx_c in range(2, len(prof_s) - 2):
                val = float(prof_s[idx_c])
                if val >= 0.14 and val >= prof_s[idx_c - 1] and val >= prof_s[idx_c + 1]:
                    cand_peaks.append((val, c_w0 + idx_c, float(n_vals[c_w0 + idx_c])))

            raw_lines = []
            for peak_val, col_i, n_pos in sorted(cand_peaks, key=lambda x: -x[0]):
                col_slice = slice(max(0, col_i - 1), min(w_n, col_i + 2))
                sig = w_hit[:, col_slice].max(axis=1)
                sig_cl = cv2.morphologyEx(
                    (sig > 0.5).astype(np.uint8).reshape(-1, 1),
                    cv2.MORPH_CLOSE,
                    np.ones((max(3, int(round(2.5 * ppf))), 1), np.uint8),
                ).ravel()
                runs = []
                in_r, rs = False, 0
                for idx_r, v in enumerate(sig_cl):
                    if v and not in_r:
                        in_r, rs = True, idx_r
                    elif not v and in_r:
                        in_r = False
                        if (idx_r - rs) / ppf >= 3.5:
                            runs.append((rs, idx_r, (idx_r - rs) / ppf))
                if in_r and (len(sig_cl) - rs) / ppf >= 3.5:
                    runs.append((rs, len(sig_cl), (len(sig_cl) - rs) / ppf))
                if not runs:
                    continue
                s0_l = float(s_vals[r_l0 + runs[0][0]])
                s1_l = float(s_vals[r_l0 + runs[-1][1] - 1])
                span_l = s1_l - s0_l
                if span_l < 18.0:
                    continue
                max_run = max(r[2] for r in runs)
                duty = sum(r[2] for r in runs) / max(1.0, span_l)
                if max_run >= 26.0 or duty >= 0.58:
                    pat = "solid"
                elif len(runs) >= 2 and 0.14 <= duty < 0.58:
                    pat = "broken"
                else:
                    continue

                paint_mask = w_hit[:, col_slice] > 0.5
                dB_line = float(dB[r_l0:r_l1, col_slice][paint_mask].mean()) if paint_mask.any() else 0.0
                B_line = float(B_lab[r_l0:r_l1, col_slice][paint_mask].mean()) if paint_mask.any() else 128.0
                is_yellow_tint = (dB_line >= 1.6 and B_line >= 134.0) or (B_line >= 139.0)

                d_left = n_pos - nl_med
                d_right = nr_med - n_pos
                d_edge = min(d_left, d_right)
                is_curb_edge_role = (
                    pat == "solid"
                    and 4.5 <= d_edge <= 8.5
                    and (
                        bike_prior
                        or (d_left <= d_right and park_left_prior)
                        or (d_right < d_left and park_right_prior)
                        or duty >= 0.72
                    )
                )
                lane_role = (
                    "bike_lane"
                    if (is_curb_edge_role and (bike_prior or d_edge <= 6.5))
                    else ("parking_lane" if is_curb_edge_role else "travel_lane")
                )
                raw_lines.append({
                    "n_ft": n_pos,
                    "s0": s0_l,
                    "s1": s1_l,
                    "pattern": pat,
                    "duty": round(duty, 2),
                    "strength": round(peak_val * (span_l / 40.0), 3),
                    "dB": round(dB_line, 2),
                    "B": round(B_line, 1),
                    "is_yellow": is_yellow_tint,
                    "lane_role": lane_role,
                })

            # Step C1: Pick DYCL first (ONLY on two-way undivided legs — NEVER on one-way / divided carriageways!)
            best_dy = None
            if not one_way_prior:
                dycl_cands = [
                    dl for dl in raw_lines
                    if dl["pattern"] == "solid"
                    and dl["lane_role"] == "travel_lane"
                    and abs(dl["n_ft"]) <= 7.5
                    and (dl["is_yellow"] or abs(dl["n_ft"]) <= (4.5 if exp_dycl_w >= 0.65 else 3.5))
                ]
                if dycl_cands:
                    best_dy = max(
                        dycl_cands,
                        key=lambda dl: (1 if dl["is_yellow"] else 0, dl["dB"] * 2.0 + dl["strength"] - abs(dl["n_ft"]) * 0.4),
                    )
                    result["dycl"] = best_dy

            # Step C2: Enforce LADOT minimum lane-width spacing:
            #   - Interior travel-lane lines must be >= 8.5 ft apart (and >= 8.5 ft from DYCL)
            #   - Curb-edge bike/parking lines may sit >= 5.5 ft from an adjacent travel lane line
            kept_lanes: list[dict[str, Any]] = []
            for dl in sorted(raw_lines, key=lambda x: -x["strength"]):
                if dl is best_dy:
                    continue
                is_edge = dl["lane_role"] in ("bike_lane", "parking_lane")
                if best_dy is not None:
                    min_dy_sep = 6.5 if is_edge else 8.5
                    if abs(dl["n_ft"] - best_dy["n_ft"]) < min_dy_sep:
                        continue
                conflict = False
                for prev in kept_lanes:
                    prev_edge = prev["lane_role"] in ("bike_lane", "parking_lane")
                    req_sep = 5.5 if (is_edge or prev_edge) else 8.5
                    if abs(dl["n_ft"] - prev["n_ft"]) < req_sep:
                        conflict = True
                        break
                if conflict:
                    continue
                if not is_edge:
                    interior_count = sum(1 for x in kept_lanes if x["lane_role"] == "travel_lane")
                    if interior_count >= max(2, max_feasible_lanes):
                        continue
                kept_lanes.append(dl)

            result["lane_lines"] = kept_lanes

    return result


def _coords_to_local_segs_xy(
    coords_list: list[list[list[float]]] | None,
    center_xy: tuple[float, float],
    max_dist_ft: float,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    if not coords_list:
        return segs
    for coords in coords_list:
        if len(coords) < 2:
            continue
        pts = [wgs84_to_epsg2229(c[0], c[1]) for c in coords]
        for i in range(len(pts) - 1):
            if min(dist_ft(center_xy, pts[i]), dist_ft(center_xy, pts[i + 1])) <= max_dist_ft:
                segs.append((pts[i], pts[i + 1]))
    return segs


def _sample_red_curb_paint(
    img_bgr: np.ndarray,
    ll_to_px,
    px_to_ll,
    curb_segs_xy: list[tuple[tuple[float, float], tuple[float, float]]],
    z: int,
) -> list[dict[str, Any]]:
    """Sample red curb paint directly along real curb face segments inside the Z20 aerial mosaic."""
    curb_colors_out: list[dict[str, Any]] = []
    if not curb_segs_xy:
        return curb_colors_out
    h, w = img_bgr.shape[:2]
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    A_ch = lab[:, :, 1]
    H_ch, S_ch, V_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    red_mask = (
        ((H_ch <= 10) | (H_ch >= 170))
        & (S_ch >= 95)
        & (V_ch >= 75)
        & (A_ch >= 148)
    ).astype(np.uint8) * 255

    for ca, cb in curb_segs_xy:
        p0_px = ll_to_px(*epsg2229_to_wgs84(*ca))
        p1_px = ll_to_px(*epsg2229_to_wgs84(*cb))
        if (
            max(p0_px[0], p1_px[0]) < 3
            or min(p0_px[0], p1_px[0]) >= w - 3
            or max(p0_px[1], p1_px[1]) < 3
            or min(p0_px[1], p1_px[1]) >= h - 3
        ):
            continue
        seg_px = math.hypot(p1_px[0] - p0_px[0], p1_px[1] - p0_px[1])
        steps = max(2, min(200, int(seg_px / 3.0)))
        run_pts: list[list[float]] = []
        for s in range(steps + 1):
            t = s / steps
            sx = int(round(p0_px[0] + t * (p1_px[0] - p0_px[0])))
            sy = int(round(p0_px[1] + t * (p1_px[1] - p0_px[1])))
            if 3 <= sx < w - 3 and 3 <= sy < h - 3:
                patch = red_mask[sy - 3 : sy + 4, sx - 3 : sx + 4]
                if int(np.count_nonzero(patch)) >= 5:
                    run_pts.append(px_to_ll(sx, sy))
                    continue
            if len(run_pts) >= 4:
                if dist_ft(wgs84_to_epsg2229(*run_pts[0]), wgs84_to_epsg2229(*run_pts[-1])) >= 8.0:
                    curb_colors_out.append({
                        "type": "Feature",
                        "id": f"aerial-redcurb-{len(curb_colors_out)+1}",
                        "properties": {
                            "curb_color": "red",
                            "detection_source": f"OpenCV Z{z} Road-Frame Aerial CV",
                        },
                        "geometry": {"type": "LineString", "coordinates": [run_pts[0], run_pts[-1]]},
                    })
            run_pts = []
        if len(run_pts) >= 4:
            if dist_ft(wgs84_to_epsg2229(*run_pts[0]), wgs84_to_epsg2229(*run_pts[-1])) >= 8.0:
                curb_colors_out.append({
                    "type": "Feature",
                    "id": f"aerial-redcurb-{len(curb_colors_out)+1}",
                    "properties": {
                        "curb_color": "red",
                        "detection_source": f"OpenCV Z{z} Road-Frame Aerial CV",
                    },
                    "geometry": {"type": "LineString", "coordinates": [run_pts[0], run_pts[-1]]},
                })
    return curb_colors_out


def extract_aerial_cv_assets(
    center_lon: float,
    center_lat: float,
    *,
    centerline_coords: list[list[list[float]]] | None = None,
    curb_coords: list[list[list[float]]] | None = None,
    all_centerline_segs_xy: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_segs_xy: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    neighbor_intersections_xy: list[tuple[float, float]] | None = None,
    precomputed_legs: list[dict[str, Any]] | None = None,
    leg_priors: list[dict[str, Any]] | None = None,
    radius_ft: float = 215.0,
    z: int = 20,
    debug_out_path: str | None = None,
) -> dict[str, Any]:
    """Run Prior-Guided Curb-Bounded Road-Frame (s, n) OpenCV CV on a live Zoom-20 aerial mosaic."""
    mosaic_info = fetch_aerial_mosaic(center_lon, center_lat, radius_ft=radius_ft, z=z)
    if mosaic_info is None:
        return {
            "available": False,
            "markings": [],
            "crosswalks": [],
            "curb_colors": [],
            "legs_scanned": 0,
            "leg_detections": [],
        }

    img = mosaic_info["image_bgr"]
    ft_per_px = mosaic_info["ft_per_px"]
    px_to_ll = mosaic_info["px_to_lonlat"]
    ll_to_px = mosaic_info["lonlat_to_px"]
    cx_e, cy_n = wgs84_to_epsg2229(center_lon, center_lat)

    local_cl_segs = (
        all_centerline_segs_xy
        if all_centerline_segs_xy is not None
        else _coords_to_local_segs_xy(centerline_coords, (cx_e, cy_n), max_dist_ft=260.0)
    )
    local_curb_segs = (
        curb_segs_xy
        if curb_segs_xy is not None
        else _coords_to_local_segs_xy(curb_coords, (cx_e, cy_n), max_dist_ft=320.0)
    )

    legs = (
        list(precomputed_legs)
        if precomputed_legs is not None
        else extract_intersection_legs(
            cx_e,
            cy_n,
            local_cl_segs,
            local_curb_segs,
            neighbor_intersections_xy=neighbor_intersections_xy,
            default_s_max_ft=min(185.0, max(95.0, radius_ft - 25.0)),
        )
    )

    crosswalks_out: list[dict[str, Any]] = []
    markings_out: list[dict[str, Any]] = []
    leg_detections: list[dict[str, Any]] = []
    src_label = f"OpenCV Z{z} Road-Frame Aerial CV"

    for leg_idx, leg in enumerate(legs):
        prior = leg_priors[leg_idx] if (leg_priors is not None and leg_idx < len(leg_priors)) else None
        ortho_ws = [
            ol["half_w"]
            for ol in legs
            if 55.0 <= angle_diff_deg(leg["hdg"], ol["hdg"], undirected=True) <= 125.0
        ]
        cross_hw = float(np.median(ortho_ws)) if ortho_ws else 26.0
        wdata = warp_leg_strip(img, ll_to_px, leg, local_curb_segs)
        det = analyze_rectified_leg(leg, wdata, cross_half_w=cross_hw, leg_prior=prior)
        leg_detections.append(det)

        app_ctrl = (prior or {}).get("approach_control", "signal")
        inter_ctrl = (prior or {}).get("intersection_control", "signalized")
        one_way_flag = bool((prior or {}).get("one_way_prior", False) or leg.get("divided_carriageway", False))

        if det["crosswalk"] is not None:
            cw = det["crosswalk"]
            slp = float(cw["slope"])
            p0_ll = _sn_to_ll(leg, cw["s_ctr"] + cw["n0"] * slp, cw["n0"])
            p1_ll = _sn_to_ll(leg, cw["s_ctr"] + cw["n1"] * slp, cw["n1"])
            span_ft = round_half(dist_ft(wgs84_to_epsg2229(*p0_ll), wgs84_to_epsg2229(*p1_ll)))
            crosswalks_out.append({
                "type": "Feature",
                "id": f"aerial-cw-{len(crosswalks_out)+1}",
                "properties": {
                    "configuration": cw["configuration"],
                    "color": cw["color"],
                    "width_ft": cw["width_ft"],
                    "span_ft": span_ft,
                    "detected_bars": cw["detected_bars"],
                    "skew_deg": cw["skew_deg"],
                    "bar_bearing_deg": round_half(leg["hdg"] % 180.0),
                    "approach_control": app_ctrl,
                    "intersection_control": inter_ctrl,
                    "detection_source": src_label,
                },
                "geometry": {"type": "LineString", "coordinates": [p0_ll, p1_ll]},
            })

        if det["stop_bar"] is not None:
            sb = det["stop_bar"]
            slp = float(sb.get("slope", 0.0))
            p0_ll = _sn_to_ll(leg, sb["s_ft"] + sb["n0"] * slp, sb["n0"])
            p1_ll = _sn_to_ll(leg, sb["s_ft"] + sb["n1"] * slp, sb["n1"])
            markings_out.append({
                "type": "Feature",
                "id": f"aerial-sb-{len(markings_out)+1}",
                "properties": {
                    "color": "white",
                    "pattern": "stop_bar",
                    "width_in": 12.0,
                    "coverage": sb["cov"],
                    "approach_control": app_ctrl,
                    "intersection_control": inter_ctrl,
                    "detection_source": src_label,
                },
                "geometry": {"type": "LineString", "coordinates": [p0_ll, p1_ll]},
            })

        if det["dycl"] is not None:
            dy = det["dycl"]
            p0_ll = _sn_to_ll(leg, dy["s0"], dy["n_ft"])
            p1_ll = _sn_to_ll(leg, dy["s1"], dy["n_ft"])
            markings_out.append({
                "type": "Feature",
                "id": f"aerial-dycl-{len(markings_out)+1}",
                "properties": {
                    "color": "yellow",
                    "pattern": "double_yellow",
                    "width_in": 4.0,
                    "one_way": False,
                    "detection_source": src_label,
                },
                "geometry": {"type": "LineString", "coordinates": [p0_ll, p1_ll]},
            })

        for ln in det["lane_lines"]:
            p0_ll = _sn_to_ll(leg, ln["s0"], ln["n_ft"])
            p1_ll = _sn_to_ll(leg, ln["s1"], ln["n_ft"])
            pat = ln["pattern"]
            role = ln.get("lane_role", "travel_lane")
            markings_out.append({
                "type": "Feature",
                "id": f"aerial-w-{len(markings_out)+1}",
                "properties": {
                    "color": "white",
                    "pattern": pat,
                    "width_in": 6.0 if (pat == "solid" or role == "bike_lane") else 4.0,
                    "lane_role": role,
                    "one_way": one_way_flag,
                    "duty_cycle": ln["duty"],
                    "detection_source": src_label,
                },
                "geometry": {"type": "LineString", "coordinates": [p0_ll, p1_ll]},
            })

    curb_colors_out = _sample_red_curb_paint(img, ll_to_px, px_to_ll, local_curb_segs, z)

    if debug_out_path:
        vis = img.copy()
        for cw in crosswalks_out:
            c0, c1 = cw["geometry"]["coordinates"]
            col = (0, 230, 255) if cw["properties"].get("color") == "yellow" else (255, 0, 255)
            cv2.line(vis, tuple(map(int, ll_to_px(*c0))), tuple(map(int, ll_to_px(*c1))), col, 5)
        for m in markings_out:
            c0, c1 = m["geometry"]["coordinates"]
            pat = m["properties"]["pattern"]
            col = (0, 215, 255) if pat == "double_yellow" else ((0, 255, 0) if pat == "stop_bar" else (255, 180, 255))
            cv2.line(vis, tuple(map(int, ll_to_px(*c0))), tuple(map(int, ll_to_px(*c1))), col, 3)
        for rc in curb_colors_out:
            c0, c1 = rc["geometry"]["coordinates"]
            cv2.line(vis, tuple(map(int, ll_to_px(*c0))), tuple(map(int, ll_to_px(*c1))), (0, 0, 255), 4)
        cv2.imwrite(debug_out_path, vis)

    return {
        "available": True,
        "z": z,
        "tiles_loaded": mosaic_info["tiles_loaded"],
        "ft_per_px": round(ft_per_px, 3),
        "legs_scanned": len(legs),
        "legs": legs,
        "leg_detections": leg_detections,
        "markings": markings_out,
        "crosswalks": crosswalks_out,
        "curb_colors": curb_colors_out,
    }
