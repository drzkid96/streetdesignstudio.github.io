"""Car-suppressed paint top-hat filters and H5 pavement legend / MUTCD arrow block extractor.

Implements Handoff F Step 6 & Handoff H H5:
- Morphological top-hat stripe masks isolate 12-24 in painted markings while rejecting
  6 ft x 15 ft white/silver vehicle roofs, concrete slabs, and broad shadow transitions.
- Completeness pass scans every approach lane within 150 ft of observed stop bars /
  crosswalks (and observed bike lanes) strictly inside the reconstructed roadway curbs.
- Publishes ONLY observed white-paint legends and arrows as Point block references
  (never drawn outlines, never invented from templates):
    * kind = "mutcd_arrow"     (block=CT-A24A-TYPE-IV-L / IV-R / I-10 / VII-L / VII-R / BIKE-LANE-ARROW)
    * kind = "pavement_legend" (block=CT-A24D-STOP / ONLY / XING / RXR / CT-A24C-BIKE-SYMBOL-PERSON / SHARROW)
- Carries exact M1a/M1b/M2f/H5 attributes: block, rot (CCW degrees from east along travel
  direction), scale=1, base, arrow_kind/label, int_id, leg_id, lane_no, jurisdiction,
  src, img_date, verification, basis, pattern.
- Returns per-intersection legends_read boolean so occluded approaches are never misread
  as absent legends (Handoff H H5).
"""
from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from pipeline.jurisdictions.base import IntersectionNode, RoadSegment, TO_4326_FROM_2229
from .detectors import CellCurbReconstruction, _bilinear_sample, _nearest_sample
from .imagery import AerialTile, LC_BUILDING, LC_ROAD, LC_TALL_SHRUB, LC_TREE


def compute_stripe_tophat_masks(rgb: np.ndarray, road_mask: np.ndarray, gsd_ft: float) -> dict[str, np.ndarray]:
    """Compute car-suppressed thin-stripe white & yellow top-hat paint masks on LARIAC6 RGB.

    A painted marking bar/stripe is <= 2.4 ft wide and strongly peaks under a morphological
    white top-hat with kernel diameter ~4.5 ft, whereas 6-7 ft wide white car roofs and
    broad sunlit concrete patches have near-zero top-hat response in their interior.
    """
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    h = hsv[:, :, 0].astype(np.float32)
    s = hsv[:, :, 1].astype(np.float32)
    v = hsv[:, :, 2].astype(np.float32)

    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    b_ch = lab[:, :, 2].astype(np.float32)

    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    bl = rgb[:, :, 2].astype(np.float32)
    yel_idx = r + g - 2.0 * bl

    # Morphological top-hat at ~4.6 ft diameter removes vehicles (>5.5 ft wide) & broad glare
    px_per_ft = 1.0 / max(0.25, float(gsd_ft))
    k_stripe = int(round(4.6 * px_per_ft))
    if k_stripe % 2 == 0:
        k_stripe += 1
    k_stripe = max(5, min(19, k_stripe))
    se_stripe = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_stripe, k_stripe))
    opened_gray = cv2.morphologyEx(gray, cv2.MORPH_OPEN, se_stripe)
    tophat_gray = gray - opened_gray
    rel_tophat = tophat_gray / np.maximum(45.0, opened_gray)

    # Wider local background (~14 ft) for bright_excess & vehicle blob suppression
    k_bg = max(15, min(41, (int(round(14.0 * px_per_ft)) | 1)))
    bg = cv2.GaussianBlur(gray, (k_bg, k_bg), k_bg * 0.28)
    bright_excess = gray - bg

    # Detect solid white/bright vehicle bodies (>= 5.5 ft wide solid bright blobs; no dilation so adjacent crosswalks stay intact)
    bright_road = road_mask & (gray >= 165.0) & (bright_excess >= 28.0)
    k_veh = max(5, min(15, (int(round(4.8 * px_per_ft)) | 1)))
    se_veh = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_veh, k_veh))
    veh_white_mask = cv2.morphologyEx(bright_road.astype(np.uint8), cv2.MORPH_OPEN, se_veh) > 0

    # Illumination-invariant thin white stripe paint (reads on bright PCC, normal AC, AND deep winter building shadow!)
    pcc_white = (
        (opened_gray >= 145.0)
        & (tophat_gray >= 7.5)
        & (bright_excess >= 5.5)
        & (s <= 58.0)
    )
    ac_white = (
        (opened_gray >= 65.0)
        & (opened_gray < 145.0)
        & (tophat_gray >= 9.5)
        & (rel_tophat >= 0.10)
        & (bright_excess >= 7.0)
        & (s <= 58.0)
    )
    shadow_white = (
        (opened_gray < 65.0)
        & (tophat_gray >= 5.0)
        & (rel_tophat >= 0.13)
        & (bright_excess >= 4.0)
        & (v >= 30.0)
        & (s <= 66.0)
    )
    thin_white = (pcc_white | ac_white | shadow_white) & (gray <= 253.0) & (~veh_white_mask)

    # Standard white paint (slightly stronger floor for single-point checks & stop bars, still PCC & shadow-capable)
    white = (
        (
            ((opened_gray >= 145.0) & (tophat_gray >= 9.0) & (bright_excess >= 7.0) & (s <= 56.0))
            | ((opened_gray >= 65.0) & (opened_gray < 145.0) & (tophat_gray >= 11.5) & (rel_tophat >= 0.12) & (bright_excess >= 9.5) & (s <= 56.0))
            | ((opened_gray < 65.0) & (tophat_gray >= 6.0) & (rel_tophat >= 0.15) & (bright_excess >= 5.0) & (v >= 32.0) & (s <= 64.0))
        )
        & (gray <= 253.0)
        & (~veh_white_mask)
    )

    # Illumination-invariant yellow paint (double yellow centerlines, yellow school crosswalks, truncated domes)
    # Catches faded winter-sun double yellows (tophat_yel >= 4.2) and shaded double yellows (opened_gray < 65)!
    opened_yel = cv2.morphologyEx(yel_idx, cv2.MORPH_OPEN, se_stripe)
    tophat_yel = yel_idx - opened_yel
    sun_yellow = (
        (tophat_yel >= 4.8)
        & ((r - bl) >= 8.0)
        & ((g - bl) >= 3.0)
        & (gray >= 52.0)
        & (s >= 15.0)
        & (h >= 8.0)
        & (h <= 44.0)
    )
    shadow_yellow = (
        (opened_gray < 68.0)
        & (tophat_yel >= 5.5)
        & (tophat_gray >= 4.2)
        & ((r - bl) >= 7.0)
        & ((g - bl) >= 2.5)
        & (s >= 16.0)
        & (h >= 8.0)
        & (h <= 44.0)
        & (v >= 30.0)
    )
    yellow = (sun_yellow | shadow_yellow) & (~veh_white_mask)
    thin_yellow = (
        (
            (tophat_yel >= 6.5)
            & ((r - bl) >= 10.0)
            & ((g - bl) >= 4.0)
            & (gray >= 52.0)
            & (s >= 18.0)
            & (h >= 8.0)
            & (h <= 44.0)
        )
        | (
            (opened_gray < 68.0)
            & (tophat_yel >= 7.5)
            & (tophat_gray >= 5.0)
            & ((r - bl) >= 9.0)
            & ((g - bl) >= 3.5)
            & (s >= 18.0)
            & (h >= 8.0)
            & (h <= 44.0)
            & (v >= 30.0)
        )
    ) & (~veh_white_mask)

    # CA MUTCD green bike-lane paint strictly on paved road (not dark trees/grass)
    green_bike = (
        road_mask
        & (g - r >= 14.0)
        & (g - bl >= 10.0)
        & (v >= 82.0)
        & (v <= 200.0)
        & (s >= 46.0)
        & (~veh_white_mask)
    )
    # CA MUTCD red bus-lane paint (strict high-chroma red; prevents shadow/brick false positives like Site 00 W!)
    red_paint = (r - g >= 36.0) & (r - bl >= 36.0) & (v >= 85.0) & (s >= 72.0) & (~veh_white_mask)
    # Red curb paint along curb face (slightly more tolerant of narrow curb shadows)
    red_curb_paint = (r - g >= 24.0) & (r - bl >= 24.0) & (v >= 72.0) & (s >= 52.0) & (~veh_white_mask)

    return {
        "gray": gray,
        "tophat_gray": tophat_gray,
        "bright_excess": bright_excess,
        "thin_white": thin_white,
        "white": white,
        "yellow": yellow,
        "thin_yellow": thin_yellow,
        "yel_idx": yel_idx,
        "tophat_yel": tophat_yel,
        "green_bike": green_bike,
        "red_paint": red_paint,
        "red_curb_paint": red_curb_paint,
        "veh_white_mask": veh_white_mask,
        "sat": s,
        "val": v,
        "b_ch": b_ch,
    }


def _make_point_feature(x_2229: float, y_2229: float, props: dict[str, Any]) -> dict[str, Any]:
    lon, lat = TO_4326_FROM_2229(x_2229, y_2229)
    full_props = {
        **props,
        "x_2229": round(float(x_2229), 3),
        "y_2229": round(float(y_2229), 3),
    }
    return {
        "type": "Feature",
        "id": props["id"],
        "properties": full_props,
        "geometry": {"type": "Point", "coordinates": [round(float(lon), 7), round(float(lat), 7)]},
        "coords_2229": [(round(float(x_2229), 3), round(float(y_2229), 3))],
    }


def _build_mutcd_arrow_templates() -> dict[str, np.ndarray]:
    """Build normalized 16x12 binary templates (row 0=head toward intersection, col 0=left) for CA MUTCD A24A arrows."""
    H, W = 16, 12

    def _norm(m: np.ndarray) -> np.ndarray:
        f = m.astype(np.float32)
        f -= f.mean()
        n = float(np.linalg.norm(f))
        return f / n if n > 1e-6 else f

    # Type I-10: Straight Through Arrow (centered narrow stem + triangular head at top)
    t_thru = np.zeros((H, W), dtype=np.float32)
    t_thru[5:16, 5:7] = 1.0
    t_thru[0:2, 5:7] = 1.0
    t_thru[2:4, 4:8] = 1.0
    t_thru[4:6, 3:9] = 1.0

    # Type IV-L: Left-Turn Arrow (Caltrans A24A curved left arrow: right-of-center vertical stem sweeping smoothly left into broad leftward arrowhead)
    t_left = np.zeros((H, W), dtype=np.float32)
    t_left[8:16, 7:10] = 1.0
    t_left[5:9, 6:9] = 1.0
    t_left[3:6, 3:8] = 1.0
    t_left[1:8, 1:5] = 1.0
    t_left[2:7, 0:3] = 1.0

    # Compact Type IV-L (8 ft x 6 ft CA MUTCD turn pocket arrow with shorter stem and wider curved sweep)
    t_left_c = np.zeros((H, W), dtype=np.float32)
    t_left_c[9:16, 8:11] = 1.0
    t_left_c[5:10, 6:10] = 1.0
    t_left_c[2:6, 2:9] = 1.0
    t_left_c[0:8, 0:4] = 1.0

    # Type IV-R: Right-Turn Arrow (mirrors of IV-L)
    t_right = np.fliplr(t_left).copy()
    t_right_c = np.fliplr(t_left_c).copy()

    # Type VII-L: Combined Through-and-Left Arrow (straight arrow on right + left-turn branch on left)
    t_tl = np.zeros((H, W), dtype=np.float32)
    t_tl[4:16, 7:9] = 1.0
    t_tl[0:2, 7:9] = 1.0
    t_tl[2:4, 6:10] = 1.0
    t_tl[4:5, 5:11] = 1.0
    t_tl[7:10, 3:8] = 1.0
    t_tl[5:11, 1:4] = 1.0
    t_tl[6:10, 0:3] = 1.0

    # Type VII-R: Combined Through-and-Right Arrow (mirror of VII-L)
    t_tr = np.fliplr(t_tl).copy()

    # Null / word-legend / rectangle distractor templates (must be beaten cleanly by >= +0.08 NCC!)
    t_box = np.ones((H, W), dtype=np.float32)
    t_box[0, :] = 0.0
    t_box[-1, :] = 0.0
    t_words = np.zeros((H, W), dtype=np.float32)
    t_words[1:15, 1:3] = 1.0
    t_words[1:15, 5:7] = 1.0
    t_words[1:15, 9:11] = 1.0

    return {
        "I-10": _norm(t_thru),
        "IV-L": _norm(t_left),
        "IV-L-C": _norm(t_left_c),
        "IV-R": _norm(t_right),
        "IV-R-C": _norm(t_right_c),
        "VII-L": _norm(t_tl),
        "VII-R": _norm(t_tr),
        "NULL_BOX": _norm(t_box),
        "NULL_WORDS": _norm(t_words),
    }


_ARROW_TEMPLATES = _build_mutcd_arrow_templates()


def _classify_lane_white_blob(
    patch: np.ndarray,
    raw_patch: np.ndarray,
    along_len_ft: float,
    across_w_ft: float,
    area_sqft: float,
    dist_from_bar_ft: float,
    lane_idx: int,
    n_lanes: int,
    is_stop_controlled: bool,
    is_bike_lane: bool,
    has_left_dy_or_med: bool,
) -> dict[str, Any] | None:
    """Classify an isolated white-paint marking blob inside a rectified approach lane using strict MUTCD template NCC.

    Zero tolerance for inverting pavement words (e.g. NO LEFT TURN) into arrows or firing on concrete noise:
    - Multi-letter word rows are grouped and masked out BEFORE arrow classification in Stage A.
    - Arrows require a single narrow vertical stem in the lower third (`bot_strokes == 1`, width <= 3.5 ft) and
      <= 2 raw un-fused sub-components, plus normalized cross-correlation >= 0.36 (>= 0.44 for combined VII-L/R)
      against rasterized CA MUTCD A24A templates, beating multi-stroke null templates cleanly.
    """
    if patch.size == 0 or area_sqft < 3.8 or area_sqft > 56.0:
        return None
    fill_ratio = float(patch.mean())
    if fill_ratio < 0.11 or fill_ratio > 0.68:
        return None

    # 1. Bike lane symbols (compact 3.5-8.5 ft tall, 1.8-4.5 ft wide strictly inside verified bike lane)
    if is_bike_lane:
        if 3.5 <= along_len_ft <= 8.5 and 1.8 <= across_w_ft <= 4.5 and 4.0 <= area_sqft <= 22.0:
            return {
                "kind": "pavement_legend",
                "block": "CT-A24C-BIKE-SYMBOL-PERSON",
                "label": "BIKE",
                "base": "center",
                "pattern": "bike_symbol",
            }
        return None

    nr, nc = patch.shape
    if nr < 6 or nc < 4:
        return None

    # Count un-fused connected components in raw_patch (multi-letter word legends have >= 3 separate letters!)
    n_raw_cc, _, raw_stats, _ = cv2.connectedComponentsWithStats(raw_patch.astype(np.uint8), connectivity=8)
    sig_raw_cc = sum(1 for k in range(1, n_raw_cc) if int(raw_stats[k, cv2.CC_STAT_AREA]) >= 3)

    # Count horizontal transitions across middle & lower-stem rows
    mid_rows = raw_patch[max(0, nr // 4) : min(nr, (3 * nr) // 4), :]
    col_active_mid = mid_rows.mean(axis=0) >= 0.22 if mid_rows.size else np.zeros(nc, dtype=bool)
    mid_strokes = int(np.sum((~col_active_mid[:-1]) & col_active_mid[1:]) + (1 if len(col_active_mid) and col_active_mid[0] else 0))

    bot_rows = raw_patch[max(0, (2 * nr) // 3) :, :]
    col_active_bot = bot_rows.mean(axis=0) >= 0.22 if bot_rows.size else np.zeros(nc, dtype=bool)
    bot_strokes = int(np.sum((~col_active_bot[:-1]) & col_active_bot[1:]) + (1 if len(col_active_bot) and col_active_bot[0] else 0))
    bot_width_ft = float(col_active_bot.sum()) * 0.5

    # 2. Fused word legend STOP (strictly on stop-controlled approach within 44 ft of stop bar, >= 3 strokes/letters)
    if (
        is_stop_controlled
        and dist_from_bar_ft <= 44.0
        and 4.5 <= along_len_ft <= 10.0
        and 3.8 <= across_w_ft <= 9.8
        and (sig_raw_cc >= 3 or mid_strokes >= 3)
    ):
        return {
            "kind": "pavement_legend",
            "block": "CT-A24D-STOP",
            "label": "STOP",
            "base": "center",
            "pattern": "word_legend",
        }

    # 3. MUTCD Turn / Through Arrows — STRICT single-stem + un-fused component + 2D template NCC!
    if (
        4.2 <= along_len_ft <= 13.5
        and 1.6 <= across_w_ft <= 8.0
        and 3.8 <= area_sqft <= 48.0
        and sig_raw_cc <= 2
        and bot_strokes == 1
        and bot_width_ft <= 3.5
        and mid_strokes <= 2
    ):
        # Resize raw_patch to 16x12 and compute normalized cross-correlation against CA MUTCD templates
        rsz = cv2.resize(raw_patch.astype(np.float32), (12, 16), interpolation=cv2.INTER_AREA)
        rsz_zm = rsz - float(rsz.mean())
        rsz_n = float(np.linalg.norm(rsz_zm))
        if rsz_n < 1e-4:
            return None
        rsz_u = rsz_zm / rsz_n
        raw_sc = {k: float(np.sum(rsz_u * tmpl)) for k, tmpl in _ARROW_TEMPLATES.items()}
        scores = {
            "I-10": raw_sc["I-10"],
            "IV-L": max(raw_sc["IV-L"], raw_sc["IV-L-C"]),
            "IV-R": max(raw_sc["IV-R"], raw_sc["IV-R-C"]),
            "VII-L": raw_sc["VII-L"],
            "VII-R": raw_sc["VII-R"],
        }
        null_best = max(raw_sc["NULL_BOX"], raw_sc["NULL_WORDS"], 0.0)

        # Candidate filtering strictly by legal CA MUTCD lane position (M3a/M3b/M3c)
        allowed: list[str] = []
        if not (lane_idx == 0 and has_left_dy_or_med and n_lanes >= 3):
            allowed.append("I-10")
        if lane_idx == 0 and (has_left_dy_or_med or n_lanes >= 2):
            allowed.append("IV-L")
            if across_w_ft >= 3.8 and along_len_ft >= 6.5:
                allowed.append("VII-L")
        if lane_idx == n_lanes - 1:
            allowed.append("IV-R")
            if across_w_ft >= 3.8 and along_len_ft >= 6.5:
                allowed.append("VII-R")
        if not allowed:
            allowed = ["IV-L"]

        best_k = max(allowed, key=lambda k: scores[k])
        # Disambiguate left-turn arrow (IV-L) vs straight (I-10) in leftmost lane (fixes 20_random E left-turn pocket!)
        if best_k == "I-10" and "IV-L" in allowed and scores["IV-L"] >= 0.34 and scores["IV-L"] >= scores["I-10"] - 0.045:
            top_m = raw_patch[: max(2, nr // 2), :]
            bot_m = raw_patch[max(2, (2 * nr) // 3) :, :]
            if top_m.any() and bot_m.any():
                top_cx = float(np.where(top_m)[1].mean())
                bot_cx = float(np.where(bot_m)[1].mean())
                if top_cx <= bot_cx - 0.6:
                    best_k = "IV-L"
        best_sc = scores[best_k]
        second_sc = max((scores[k] for k in ("I-10", "IV-L", "IV-R", "VII-L", "VII-R") if k != best_k), default=0.0)
        min_ncc = 0.44 if best_k.startswith("VII") else 0.36
        if best_sc >= min_ncc and (best_sc - null_best) >= 0.08 and (best_sc - second_sc) >= 0.020:
            arrow_meta = {
                "I-10": ("CT-A24A-TYPE-I-10", "through", "arrow_through"),
                "IV-L": ("CT-A24A-TYPE-IV-L", "left", "arrow_left"),
                "IV-R": ("CT-A24A-TYPE-IV-R", "right", "arrow_right"),
                "VII-L": ("CT-A24A-TYPE-VII-L", "through_left", "arrow_through_left"),
                "VII-R": ("CT-A24A-TYPE-VII-R", "through_right", "arrow_through_right"),
            }
            blk, ak, pat = arrow_meta[best_k]
            return {
                "kind": "mutcd_arrow",
                "block": blk,
                "arrow_kind": ak,
                "base": "stop_bar_end",
                "pattern": pat,
            }

    return None


def extract_cell_legends_and_arrows(
    jurisdiction: str,
    tile: AerialTile,
    curb_res: CellCurbReconstruction,
    segments: list[RoadSegment],
    intersections: list[IntersectionNode],
    markings: list[dict[str, Any]],
    feats: dict[str, np.ndarray],
    pmasks: dict[str, np.ndarray],
) -> tuple[list[dict[str, Any]], dict[str, bool]]:
    """Run H5 completeness pass on every approach lane within 150 ft of stop bars / crosswalks.

    Returns:
      - list of Point GeoJSON features (`mutcd_arrow` & `pavement_legend`) strictly inside
        observed roadway curbs and lanes, clear of all stripes/crosswalks/stop bars.
      - dict mapping intersection_id -> legends_read (True iff at least half of approach
        lanes had unobstructed LARIAC6 visibility >= 0.55).
    """
    seg_lookup = {s.segment_id: s for s in segments}
    all_curb_geoms = [
        cf.geom_2229()
        for cf in curb_res.curb_features
        if cf.feature_class in ("curb_face", "curb_return")
    ]
    med_geoms = [
        cf.geom_2229()
        for cf in curb_res.curb_features
        if cf.feature_class in ("median", "island")
    ]
    if not all_curb_geoms:
        return [], {n.intersection_id: False for n in intersections}

    curb_tree = STRtree(all_curb_geoms)
    med_tree = STRtree(med_geoms) if med_geoms else None

    # Index observed longitudinal lines, stop bars, and crosswalks in this cell
    long_geoms: list[tuple[LineString, str]] = []
    sb_by_int_arm: dict[tuple[str, str], float] = {}
    xw_by_int_arm: dict[tuple[str, str], float] = {}
    sb_geoms: list[LineString] = []
    xw_geoms: list[Any] = []
    bike_feats: list[dict[str, Any]] = []

    from shapely.geometry import MultiLineString

    for m in markings:
        pr = m.get("properties") or {}
        k = str(pr.get("kind") or "")
        if k in ("double_yellow", "dashed_yellow", "lane_line", "bike_lane", "bus_lane"):
            cs = m.get("coords_2229") or []
            if len(cs) >= 2:
                ln = LineString(cs)
                long_geoms.append((ln, k))
                if k == "bike_lane":
                    bike_feats.append(m)
        elif k == "limit_line":
            cs = m.get("coords_2229") or []
            if len(cs) >= 2:
                ln = LineString(cs)
                sb_geoms.append(ln)
                iid = str(pr.get("intersection_id") or "")
                sid = str(pr.get("segment_id") or "")
                if iid and sid:
                    sb_by_int_arm[(iid, sid)] = float(pr.get("along_ft") or 0.0)
        elif k == "crosswalk":
            mc = m.get("multi_coords_2229")
            if mc:
                g = MultiLineString([c for c in mc if len(c) >= 2])
                if not g.is_empty:
                    xw_geoms.append(g)
                    iid = str(pr.get("intersection_id") or "")
                    sid = str(pr.get("segment_id") or "")
                    if iid and sid:
                        xw_by_int_arm[(iid, sid)] = float(pr.get("along_end_ft") or 0.0)

    long_only = [g for g, _ in long_geoms]
    long_tree = STRtree(long_only) if long_only else None
    sb_tree = STRtree(sb_geoms) if sb_geoms else None
    xw_tree = STRtree(xw_geoms) if xw_geoms else None

    emitted: list[dict[str, Any]] = []
    emitted_pts: list[Point] = []
    emitted_stop_arms: set[tuple[str, str]] = set()
    legends_read_by_int: dict[str, bool] = {}

    thin_wh = pmasks["thin_white"]
    tree_m = feats["tree_mask"]
    sh_m = feats["shadow"]
    veh_m = pmasks["veh_white_mask"]

    for inode in intersections:
        ic, ir = tile.xy2229_to_px(inode.x_2229, inode.y_2229)
        if ic < 25 or ic >= tile.width - 25 or ir < 25 or ir >= tile.height - 25:
            legends_read_by_int[inode.intersection_id] = False
            continue

        arms_checked = 0
        arms_visible = 0
        ctl_low = str(inode.control_type or "").lower()
        ctl_arms = set(getattr(inode, "controlled_arm_ids", []) or [])

        for arm_i, (sid, brg) in enumerate(zip(inode.arm_segment_ids, inode.arm_bearings_deg)):
            seg = seg_lookup.get(sid)
            if seg is None or seg.length_ft < 45.0:
                continue
            wl, wr = curb_res.segment_widths_ft.get(sid, (18.0, 18.0))
            if wl + wr < 22.0:
                continue
            is_stop_ctl = ctl_low in ("all_way_stop", "two_way_stop", "minor_stop", "stop") or (
                sid in ctl_arms and ctl_low not in ("signal", "signalized")
            )

            rad = math.radians(brg)
            ux, uy = math.cos(rad), math.sin(rad)
            nx, ny = -uy, ux  # +n is driver's RIGHT (right curb on approach half)
            rot_travel_deg = round(math.degrees(math.atan2(-uy, -ux)) % 360.0, 1)

            cross_widths = [
                0.5 * sum(curb_res.segment_widths_ft.get(osid, (18.0, 18.0)))
                for osid, obrg in zip(inode.arm_segment_ids, inode.arm_bearings_deg)
                if osid != sid and 40.0 <= abs(((obrg - brg + 180.0) % 360.0) - 180.0) <= 140.0
            ]
            cross_half = max(cross_widths) if cross_widths else 0.5 * (wl + wr)

            # Start scanning strictly behind observed stop bar / crosswalk AND strictly behind crossing zone!
            d_anchor = max(
                sb_by_int_arm.get((inode.intersection_id, sid), 0.0),
                xw_by_int_arm.get((inode.intersection_id, sid), 0.0),
            )
            if d_anchor <= 0.0:
                if ctl_low not in ("signal", "signalized", "all_way_stop", "minor_stop", "two_way_stop", "stop") and seg.road_class not in ("arterial", "collector"):
                    continue
                d_anchor = max(24.0, cross_half + 16.0)

            d_lo = max(d_anchor + 2.0, cross_half + 10.0)
            d_hi = min(d_anchor + 225.0, seg.length_ft * 0.82, seg.length_ft - 8.0)
            if d_hi - d_lo < 12.0:
                continue

            # Slice transverse transect at d_mid_tr to find exact approach boundaries (centerline/median, lane lines, bike lane, right curb!)
            d_tr = min(d_lo + 22.0, 0.5 * (d_lo + d_hi))
            ox = inode.x_2229 + d_tr * ux
            oy = inode.y_2229 + d_tr * uy
            ray = LineString([(ox - (wr + 8.0) * nx, oy - (wr + 8.0) * ny), (ox + (wl + 8.0) * nx, oy + (wl + 8.0) * ny)])

            curb_pos = []
            curb_neg = []
            for ci in curb_tree.query(ray):
                inter = ray.intersection(all_curb_geoms[int(ci)])
                if inter.is_empty:
                    continue
                pts_i = [inter] if inter.geom_type == "Point" else (list(inter.geoms) if hasattr(inter, "geoms") else [])
                for pt in pts_i:
                    if pt.geom_type != "Point":
                        continue
                    t = (pt.x - ox) * nx + (pt.y - oy) * ny
                    if 4.0 <= t <= wl + 7.0:
                        curb_pos.append(t)
                    elif -(wr + 7.0) <= t <= -4.0:
                        curb_neg.append(t)
            if not curb_pos or not curb_neg:
                continue
            t_curb_r = min(curb_pos)   # driver's RIGHT curb
            t_curb_l = max(curb_neg)   # far-side curb (opposite traffic)

            # Find painted double_yellow / median / lane_lines / bike_lane on this transect
            dy_ts: list[float] = []
            med_ts: list[float] = []
            ll_ts: list[float] = []
            bk_ts: list[float] = []
            if med_tree is not None:
                for mi in med_tree.query(ray):
                    inter = ray.intersection(med_geoms[int(mi)])
                    if inter.is_empty:
                        continue
                    pts_i = [inter] if inter.geom_type == "Point" else (list(inter.geoms) if hasattr(inter, "geoms") else [])
                    for pt in pts_i:
                        if pt.geom_type == "Point":
                            t = (pt.x - ox) * nx + (pt.y - oy) * ny
                            if t_curb_l + 3.0 < t < t_curb_r - 3.0:
                                med_ts.append(t)
            if long_tree is not None:
                for li in long_tree.query(ray):
                    lg, lk = long_geoms[int(li)]
                    inter = ray.intersection(lg)
                    if inter.is_empty:
                        continue
                    pts_i = [inter] if inter.geom_type == "Point" else (list(inter.geoms) if hasattr(inter, "geoms") else [])
                    for pt in pts_i:
                        if pt.geom_type != "Point":
                            continue
                        t = (pt.x - ox) * nx + (pt.y - oy) * ny
                        if not (t_curb_l + 2.0 < t < t_curb_r - 2.0):
                            continue
                        if lk in ("double_yellow", "dashed_yellow"):
                            dy_ts.append(t)
                        elif lk == "lane_line":
                            ll_ts.append(t)
                        elif lk == "bike_lane":
                            bk_ts.append(t)

            has_left_dy_or_med = bool(dy_ts or med_ts)
            if med_ts:
                t_center = max(med_ts)  # right edge of raised median
            elif dy_ts:
                t_center = float(np.median(dy_ts))
            else:
                t_mid_r = 0.5 * (t_curb_l + t_curb_r)
                # On wide arterials with a left-turn pocket where DY wasn't yet promoted, align t_center 10.5 ft left of the innermost approach lane line!
                near_app_lls = [lt for lt in sorted(ll_ts) if t_mid_r - 1.0 <= lt <= t_mid_r + 12.0]
                if (t_curb_r - t_curb_l) >= 44.0 and near_app_lls:
                    t_center = max(t_curb_l + 11.0, near_app_lls[0] - 10.5)
                else:
                    t_center = t_mid_r

            # Build ordered approach lane intervals [(t_left_edge, t_right_edge, is_bike)] from centerline to right curb
            app_dividers = [t_center]
            for lt in sorted(ll_ts):
                if t_center + 7.5 <= lt <= t_curb_r - 7.5:
                    if lt - app_dividers[-1] >= 7.5:
                        app_dividers.append(lt)
            app_bike_edge = None
            for bt in sorted(bk_ts):
                if t_curb_r - 9.5 <= bt <= t_curb_r - 3.5 and bt - app_dividers[-1] >= 7.5:
                    app_bike_edge = bt
                    break
            if app_bike_edge is not None:
                app_dividers.append(app_bike_edge)
            app_dividers.append(t_curb_r)

            lanes: list[tuple[float, float, bool]] = []
            for i_d in range(len(app_dividers) - 1):
                ta, tb = app_dividers[i_d], app_dividers[i_d + 1]
                w_l = tb - ta
                is_bk = app_bike_edge is not None and abs(ta - app_bike_edge) < 0.2
                if is_bk and 3.5 <= w_l <= 9.5:
                    lanes.append((ta, tb, True))
                elif not is_bk and 8.0 <= w_l <= 18.5:
                    lanes.append((ta, tb, False))
                elif not is_bk and 18.5 < w_l <= 42.0:
                    # Exclude 6.5-ft parallel curb parking strip on unstriped right edge so parked cars never trigger IV-R (14_random NE!)
                    tb_eff = (tb - 6.5) if (i_d == len(app_dividers) - 2 and app_bike_edge is None and w_l >= 20.0) else tb
                    w_eff = tb_eff - ta
                    if w_eff <= 16.5:
                        lanes.append((ta, tb_eff, False))
                    else:
                        n_sub = 2 if w_eff <= 26.0 else 3
                        step_w = w_eff / n_sub
                        for k_s in range(n_sub):
                            lanes.append((ta + k_s * step_w, ta + (k_s + 1) * step_w, False))

            if not lanes:
                continue

            arms_checked += 1
            veh_lanes = [l for l in lanes if not l[2]]
            n_veh_lanes = len(veh_lanes)
            arm_vis_ok = False
            veh_idx = 0
            th_gray = pmasks["tophat_gray"]
            th_yel = pmasks["tophat_yel"]
            yel_mask_2d = pmasks["yellow"]
            gray_2d = pmasks["gray"]

            def _emit_point_if_clear(
                cls_d: dict[str, Any],
                s_ins_val: float,
                t_ins_val: float,
                lane_no_val: int,
                is_bk_flag: bool,
            ) -> bool:
                if cls_d.get("label") == "STOP" and (inode.intersection_id, sid) in emitted_stop_arms:
                    return False
                px_2229 = inode.x_2229 + s_ins_val * ux + t_ins_val * nx
                py_2229 = inode.y_2229 + s_ins_val * uy + t_ins_val * ny
                pt = Point(px_2229, py_2229)
                if all_curb_geoms[int(curb_tree.nearest(pt))].distance(pt) < 2.2:
                    return False
                if long_tree is not None and any(long_only[int(j)].distance(pt) < 1.6 for j in long_tree.query(pt.buffer(1.8))):
                    return False
                if sb_tree is not None and any(sb_geoms[int(j)].distance(pt) < 3.0 for j in sb_tree.query(pt.buffer(3.4))):
                    return False
                if xw_tree is not None and any(xw_geoms[int(j)].distance(pt) < 3.5 for j in xw_tree.query(pt.buffer(3.9))):
                    return False
                if any(ep.distance(pt) < 7.0 for ep in emitted_pts):
                    return False
                emitted_pts.append(pt)
                if cls_d.get("label") == "STOP":
                    emitted_stop_arms.add((inode.intersection_id, sid))
                props: dict[str, Any] = {
                    "id": f"{inode.intersection_id}_arm{arm_i}_L{lane_no_val if not is_bk_flag else 'B'}_{cls_d['kind']}_{len(emitted)}",
                    "jurisdiction": jurisdiction,
                    "src": "lariac6_2020",
                    "img_date": tile.source_image_date,
                    "verification": "observed_aerial",
                    "basis": "aerial",
                    "kind": cls_d["kind"],
                    "marking_type": cls_d["kind"],
                    "block": cls_d["block"],
                    "rot": rot_travel_deg,
                    "scale": 1.0,
                    "base": cls_d["base"],
                    "pattern": cls_d["pattern"],
                    "int_id": inode.intersection_id,
                    "intersection_id": inode.intersection_id,
                    "leg_id": sid,
                    "segment_id": sid,
                    "lane_no": 0 if is_bk_flag else lane_no_val,
                    "verification_state": "confirmed_present",
                    "source_image": tile.source_image,
                    "source_image_date": tile.source_image_date,
                    "grade": "imagery_derived",
                }
                if "arrow_kind" in cls_d:
                    props["arrow_kind"] = cls_d["arrow_kind"]
                if "label" in cls_d:
                    props["label"] = cls_d["label"]
                emitted.append(_make_point_feature(px_2229, py_2229, props))
                return True

            for l_ta, l_tb, is_bk in lanes:
                cur_veh_idx = veh_idx if not is_bk else -1
                if not is_bk:
                    veh_idx += 1

                # Sample rectified lane strip at 0.5 ft resolution with 0.5 ft margin so wide words (SCHOOL, STOP) aren't clipped
                margin = 0.5
                if (l_tb - l_ta) - 2.0 * margin < 2.0:
                    continue
                s_grid = np.arange(d_lo, d_hi, 0.5, dtype=np.float64)
                t_grid = np.arange(l_ta + margin, l_tb - margin + 0.01, 0.5, dtype=np.float64)
                if len(s_grid) < 12 or len(t_grid) < 4:
                    continue
                ss, tt = np.meshgrid(s_grid, t_grid, indexing="ij")
                xs = inode.x_2229 + ss * ux + tt * nx
                ys = inode.y_2229 + ss * uy + tt * ny
                cs, rs = tile.xy2229_to_px(xs.ravel(), ys.ravel())
                valid = (cs >= 1) & (cs < tile.width - 1) & (rs >= 1) & (rs < tile.height - 1)
                if valid.mean() < 0.78:
                    continue

                lc_p = _nearest_sample(feats["lc7"], cs, rs).reshape(len(s_grid), len(t_grid))
                tr_p = _nearest_sample(tree_m, cs, rs).reshape(len(s_grid), len(t_grid))
                sh_p = _nearest_sample(sh_m, cs, rs).reshape(len(s_grid), len(t_grid))
                vh_p = _nearest_sample(veh_m, cs, rs).reshape(len(s_grid), len(t_grid))
                unocc_mask = (~tr_p) & (~vh_p) & (lc_p != LC_BUILDING) & (lc_p == LC_ROAD)
                if float(unocc_mask.mean()) >= 0.55:
                    arm_vis_ok = True
                if float(unocc_mask.mean()) < 0.35:
                    continue

                wh_p = _nearest_sample(pmasks["white"], cs, rs).reshape(len(s_grid), len(t_grid)) & unocc_mask
                yl_p = _nearest_sample(yel_mask_2d, cs, rs).reshape(len(s_grid), len(t_grid)) & unocc_mask
                th_p = _nearest_sample(th_gray, cs, rs).reshape(len(s_grid), len(t_grid))
                thy_p = _nearest_sample(th_yel, cs, rs).reshape(len(s_grid), len(t_grid))
                bx_p = _nearest_sample(pmasks["bright_excess"], cs, rs).reshape(len(s_grid), len(t_grid))
                gr_p = _nearest_sample(gray_2d, cs, rs).reshape(len(s_grid), len(t_grid))
                t_center_pt = 0.5 * (l_ta + l_tb)
                lane_center_col = 0.5 * (len(t_grid) - 1)

                # --- STAGE A: Horizontal multi-letter WORD LEGENDS (white STOP / ONLY / KEEP CLEAR + yellow SLOW / SCHOOL / XING) ---
                # Group letter-sized components on the same longitudinal row BEFORE running Stage B arrows so multi-letter
                # legends (e.g., NO LEFT TURN, STOP, ONLY) are cleanly classified and masked out from arrow matching!
                word_mask_excl = np.zeros_like(wh_p, dtype=bool)
                if not is_bk:
                    for color_tag, c_mask in (("white", wh_p), ("yellow", yl_p)):
                        if c_mask.sum() < 14:
                            continue
                        n_lc, lc_lbl, lc_st, lc_cent = cv2.connectedComponentsWithStats(c_mask.astype(np.uint8), connectivity=8)
                        letter_boxes: list[tuple[int, int, int, int, float, float]] = []
                        for ci_l in range(1, n_lc):
                            lx0 = int(lc_st[ci_l, cv2.CC_STAT_LEFT])
                            ly0 = int(lc_st[ci_l, cv2.CC_STAT_TOP])
                            lbw = int(lc_st[ci_l, cv2.CC_STAT_WIDTH])
                            lbh = int(lc_st[ci_l, cv2.CC_STAT_HEIGHT])
                            larea = int(lc_st[ci_l, cv2.CC_STAT_AREA])
                            l_along = lbh * 0.5
                            l_across = lbw * 0.5
                            min_al_l = 2.8 if color_tag == "yellow" else 3.5
                            if not (min_al_l <= l_along <= 11.0 and 0.5 <= l_across <= 4.8 and larea >= 4):
                                continue
                            b_pm = lc_lbl[ly0 : ly0 + lbh, lx0 : lx0 + lbw] == ci_l
                            if color_tag == "white":
                                med_g = float(np.median(gr_p[ly0 : ly0 + lbh, lx0 : lx0 + lbw][b_pm]))
                                min_th = 13.0 if med_g >= 75.0 else 8.0
                                min_bx = 9.5 if med_g >= 75.0 else 6.0
                                if float(np.percentile(th_p[ly0 : ly0 + lbh, lx0 : lx0 + lbw][b_pm], 75)) < min_th:
                                    continue
                                if float(np.percentile(bx_p[ly0 : ly0 + lbh, lx0 : lx0 + lbw][b_pm], 75)) < min_bx:
                                    continue
                            else:
                                if float(np.percentile(thy_p[ly0 : ly0 + lbh, lx0 : lx0 + lbw][b_pm], 75)) < 3.5:
                                    continue
                            letter_boxes.append((lx0, ly0, lx0 + lbw, ly0 + lbh, float(lc_cent[ci_l, 0]), float(lc_cent[ci_l, 1])))

                        # Cluster letters into horizontal word rows (same longitudinal band within +/- 3.0 ft = 6 px)
                        letter_boxes.sort(key=lambda b: b[5])
                        word_rows: list[list[tuple[int, int, int, int, float, float]]] = []
                        for lb in letter_boxes:
                            placed = False
                            for wr_g in word_rows:
                                mean_cy = sum(x[5] for x in wr_g) / len(wr_g)
                                if abs(lb[5] - mean_cy) <= 6.0:
                                    wr_g.append(lb)
                                    placed = True
                                    break
                            if not placed:
                                word_rows.append([lb])

                        valid_rows: list[tuple[float, int, int, int, int, int]] = []  # (s_center, rx0, ry0, rx1, ry1, n_letters)
                        for wr_g in word_rows:
                            wr_g.sort(key=lambda b: b[0])
                            rx0 = min(b[0] for b in wr_g)
                            ry0 = min(b[1] for b in wr_g)
                            rx1 = max(b[2] for b in wr_g)
                            ry1 = max(b[3] for b in wr_g)
                            row_h_ft = (ry1 - ry0) * 0.5
                            row_w_ft = (rx1 - rx0) * 0.5
                            min_rw = 3.0 if color_tag == "yellow" else 3.6
                            if not (4.0 <= row_h_ft <= 11.0 and min_rw <= row_w_ft <= 12.5):
                                continue
                            # Count distinct horizontal strokes across row midline
                            sub_c = c_mask[ry0:ry1, rx0:rx1]
                            fill_r = float(sub_c.mean()) if sub_c.size else 0.0
                            if not (0.12 <= fill_r <= 0.68):
                                continue
                            mid_s = sub_c[max(0, sub_c.shape[0] // 4) : min(sub_c.shape[0], (3 * sub_c.shape[0]) // 4), :]
                            act_c = mid_s.mean(axis=0) >= 0.16 if mid_s.size else np.zeros(max(1, rx1 - rx0), dtype=bool)
                            n_strk = int(np.sum((~act_c[:-1]) & act_c[1:]) + (1 if len(act_c) and act_c[0] else 0))
                            if len(wr_g) < 3 and n_strk < 3:
                                continue
                            # Check max inter-letter horizontal gap <= 4.0 ft (8 px)
                            max_gap_px = max((wr_g[k + 1][0] - wr_g[k][2] for k in range(len(wr_g) - 1)), default=0)
                            if max_gap_px > 8:
                                continue
                            # Mask this word row from Stage B arrow matching!
                            word_mask_excl[max(0, ry0 - 3) : min(wh_p.shape[0], ry1 + 3), max(0, rx0 - 3) : min(wh_p.shape[1], rx1 + 3)] = True
                            cy_mid = int(round(0.5 * (ry0 + ry1)))
                            s_row_c = float(s_grid[min(len(s_grid) - 1, max(0, cy_mid))])
                            valid_rows.append((s_row_c, rx0, ry0, rx1, ry1, max(len(wr_g), n_strk)))

                        valid_rows.sort(key=lambda r: r[0])
                        if color_tag == "yellow" and valid_rows:
                            # Group stacked yellow school-crossing words (SLOW / SCHOOL / XING, spaced 10-48 ft apart)
                            if len(valid_rows) >= 3:
                                labels_y = [("CT-A24D-XING", "XING"), ("CT-A24D-SCHOOL", "SCHOOL"), ("CT-A24D-SLOW", "SLOW")]
                                for vr_i, vr in enumerate(valid_rows[:3]):
                                    blk_y, lbl_y = labels_y[vr_i]
                                    _emit_point_if_clear(
                                        {"kind": "pavement_legend", "block": blk_y, "label": lbl_y, "base": "center", "pattern": "school_legend"},
                                        vr[0], t_center_pt, cur_veh_idx + 1, False,
                                    )
                            elif len(valid_rows) == 2:
                                labels_y2 = [("CT-A24D-XING", "XING"), ("CT-A24D-SCHOOL", "SCHOOL")]
                                for vr_i, vr in enumerate(valid_rows):
                                    blk_y, lbl_y = labels_y2[vr_i]
                                    _emit_point_if_clear(
                                        {"kind": "pavement_legend", "block": blk_y, "label": lbl_y, "base": "center", "pattern": "school_legend"},
                                        vr[0], t_center_pt, cur_veh_idx + 1, False,
                                    )
                            else:
                                vr = valid_rows[0]
                                if vr[0] - d_anchor <= 220.0:
                                    _emit_point_if_clear(
                                        {"kind": "pavement_legend", "block": "CT-A24D-SCHOOL", "label": "SCHOOL", "base": "center", "pattern": "school_legend"},
                                        vr[0], t_center_pt, cur_veh_idx + 1, False,
                                    )
                        elif color_tag == "white" and valid_rows:
                            # Emit STOP on stop-controlled approaches within 44 ft (max 1 per arm!), KEEP CLEAR for paired box words, ONLY for turn lanes;
                            # 3-row white stacks (NO / LEFT / TURN) stay masked out from arrow matching without fabricating arrows!
                            if len(valid_rows) >= 3 and (valid_rows[2][0] - valid_rows[0][0]) <= 36.0:
                                pass
                            else:
                                for vr in valid_rows:
                                    dist_bar = vr[0] - d_anchor
                                    if is_stop_ctl and dist_bar <= 44.0:
                                        _emit_point_if_clear(
                                            {"kind": "pavement_legend", "block": "CT-A24D-STOP", "label": "STOP", "base": "center", "pattern": "word_legend"},
                                            vr[0], t_center_pt, cur_veh_idx + 1, False,
                                        )
                                    elif (cur_veh_idx == 0 or cur_veh_idx == n_veh_lanes - 1) and 14.0 <= dist_bar <= 90.0 and len(valid_rows) == 1:
                                        _emit_point_if_clear(
                                            {"kind": "pavement_legend", "block": "CT-A24D-ONLY", "label": "ONLY", "base": "center", "pattern": "word_legend"},
                                            vr[0], t_center_pt, cur_veh_idx + 1, False,
                                        )
                                    elif len(valid_rows) == 2 and (valid_rows[1][0] - valid_rows[0][0]) <= 24.0 and not is_stop_ctl:
                                        _emit_point_if_clear(
                                            {"kind": "pavement_legend", "block": "CT-A24D-KEEP-CLEAR", "label": "KEEP CLEAR", "base": "center", "pattern": "word_legend"},
                                            0.5 * (valid_rows[0][0] + valid_rows[1][0]), t_center_pt, cur_veh_idx + 1, False,
                                        )
                                        break

                # --- STAGE B: MUTCD Turn / Through Arrows & Bike Symbols (on non-word-legend white blobs!) ---
                wh_arrow = wh_p & (~word_mask_excl)
                if wh_arrow.sum() < 12:
                    continue

                # Light 1-px cross bridge only (connects single-pixel breaks in arrow stem/head without fusing separate letters!)
                wh_u8 = cv2.morphologyEx(wh_arrow.astype(np.uint8), cv2.MORPH_CLOSE, np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]], dtype=np.uint8))
                n_cc, cc_lbl, cc_stats, cc_cent = cv2.connectedComponentsWithStats(wh_u8, connectivity=8)

                for ci in range(1, n_cc):
                    x0 = int(cc_stats[ci, cv2.CC_STAT_LEFT])
                    y0 = int(cc_stats[ci, cv2.CC_STAT_TOP])
                    bw = int(cc_stats[ci, cv2.CC_STAT_WIDTH])
                    bh = int(cc_stats[ci, cv2.CC_STAT_HEIGHT])
                    area_px = int(cc_stats[ci, cv2.CC_STAT_AREA])
                    along_ft = bh * 0.5
                    across_ft = bw * 0.5
                    area_sqft = area_px * 0.25

                    # Illumination-adaptive paint contrast (rejects glare/concrete while catching real winter-sun & shaded arrows!)
                    blob_patch = (cc_lbl[y0 : y0 + bh, x0 : x0 + bw] == ci)
                    raw_blob_patch = wh_arrow[y0 : y0 + bh, x0 : x0 + bw]
                    blob_th = th_p[y0 : y0 + bh, x0 : x0 + bw][blob_patch]
                    blob_bx = bx_p[y0 : y0 + bh, x0 : x0 + bw][blob_patch]
                    blob_gr = gr_p[y0 : y0 + bh, x0 : x0 + bw][blob_patch]
                    if blob_th.size == 0:
                        continue
                    med_bg = float(np.median(blob_gr))
                    min_th_a = 13.5 if med_bg >= 75.0 else 8.0
                    min_bx_a = 10.0 if med_bg >= 75.0 else 6.0
                    if float(np.percentile(blob_th, 75)) < min_th_a or float(np.percentile(blob_bx, 75)) < min_bx_a:
                        continue

                    # 1.5 ft (3 px) halo around bounding box must be mostly dark asphalt (excludes masked word legends)
                    hy0, hy1 = max(0, y0 - 3), min(wh_arrow.shape[0], y0 + bh + 3)
                    hx0, hx1 = max(0, x0 - 3), min(wh_arrow.shape[1], x0 + bw + 3)
                    ring_mask = np.ones((hy1 - hy0, hx1 - hx0), dtype=bool)
                    ring_mask[y0 - hy0 : y0 + bh - hy0, x0 - hx0 : x0 + bw - hx0] = False
                    if ring_mask.sum() >= 8:
                        halo_paint = float(wh_arrow[hy0:hy1, hx0:hx1][ring_mask].mean())
                        if halo_paint > 0.16:
                            continue

                    cx_col = float(cc_cent[ci, 0])
                    cy_row = float(cc_cent[ci, 1])
                    lat_err_ft = abs(cx_col - lane_center_col) * 0.5
                    if lat_err_ft > (1.6 if is_bk else 3.4):
                        continue

                    s_center = float(s_grid[min(len(s_grid) - 1, max(0, int(round(cy_row))))])
                    s_head = float(s_grid[y0])
                    if (not is_bk) and (s_head - d_anchor) < 4.0:
                        # Blobs immediately behind a crosswalk/stop bar (<4 ft) on stop approaches are STOP fragments, never arrows!
                        continue

                    cls = _classify_lane_white_blob(
                        patch=blob_patch,
                        raw_patch=raw_blob_patch,
                        along_len_ft=along_ft,
                        across_w_ft=across_ft,
                        area_sqft=area_sqft,
                        dist_from_bar_ft=s_head - d_anchor,
                        lane_idx=cur_veh_idx,
                        n_lanes=max(1, n_veh_lanes),
                        is_stop_controlled=is_stop_ctl,
                        is_bike_lane=is_bk,
                        has_left_dy_or_med=has_left_dy_or_med,
                    )
                    if cls is None:
                        continue

                    s_ins = s_head if cls["base"] == "stop_bar_end" else s_center
                    _emit_point_if_clear(cls, s_ins, t_center_pt, cur_veh_idx + 1, is_bk)

            if arm_vis_ok:
                arms_visible += 1

        legends_read_by_int[inode.intersection_id] = bool(arms_checked > 0 and arms_visible >= max(1, (arms_checked + 1) // 2))

    return emitted, legends_read_by_int
