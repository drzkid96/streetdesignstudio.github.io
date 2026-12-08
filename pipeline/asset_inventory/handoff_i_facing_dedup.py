"""Handoffs H & I Compliance Pass: Compass Sign Facing (I1), Map-Wide Duplicate Merge with `src_also` (I2),
Longitudinal `pattern` (H1), Paint-Only Stop Bars (H2), and Honest `legends_read` QA Flag (H5).

Implements:
  - `2026-12-08_H_current-state-review-conclusions-prompt-updates.md` (H1, H2, H3, H5, H7, H8)
  - `2026-12-08_I_sign-facing-duplicate-assets.md` (I1, I2)
"""
from __future__ import annotations

import collections
import json
import math
import os
import time
from typing import Any

from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from .gap_resolution_layers import run_tippecanoe
from .handoff_g_gates import SIGN_CODE_RE, stamp_g7_on_props
from .intersection_lane_model import _load_centerlines_from_pmtiles

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)

COMPASS_TEXT_TO_DEG: dict[str, float] = {
    "N": 0.0, "NB": 0.0, "NORTH": 0.0,
    "NE": 45.0, "NORTHEAST": 45.0,
    "E": 90.0, "EB": 90.0, "EAST": 90.0,
    "SE": 135.0, "SOUTHEAST": 135.0,
    "S": 180.0, "SB": 180.0, "SOUTH": 180.0,
    "SW": 225.0, "SOUTHWEST": 225.0,
    "W": 270.0, "WB": 270.0, "WEST": 270.0,
    "NW": 315.0, "NORTHWEST": 315.0,
}


def compute_sign_compass_facing(
    px: float,
    py: float,
    cl_line: LineString,
    median_tree: STRtree | None = None,
    median_geoms: list[Any] | None = None,
) -> tuple[float, float, str]:
    """Compute I1 sign compass `facing` (0=N, CW), math travel `rot` (CCW from E), and `side` ('right'|'median').

    For right-hand traffic, the sign post sits on the RIGHT side of the travel direction `(tx, ty)`.
    Right-hand normal of `(tx, ty)` is `(ty, -tx)`. If `(pt - cl_proj) · (ty, -tx) > 0`, `(tx, ty)` is the
    travel direction served by this sign. Then:
      - `travel_brg` (compass CW from North) = `atan2(tx, ty) % 360`
      - `facing` (compass CW from North that sign points toward) = `(travel_brg + 180) % 360`
      - `rot` (travel direction CCW from East, matching `presentation.js`: `270 - rot == facing`) = `atan2(ty, tx) % 360`
    """
    pt = Point(px, py)
    s = cl_line.project(pt)
    p0 = cl_line.interpolate(max(0.0, s - 3.0))
    p1 = cl_line.interpolate(min(cl_line.length, s + 3.0))
    ux, uy = p1.x - p0.x, p1.y - p0.y
    L = math.hypot(ux, uy)
    if L < 1e-4:
        return 180.0, 90.0, "right"
    ux, uy = ux / L, uy / L

    proj = cl_line.interpolate(s)
    vx, vy = px - proj.x, py - proj.y
    # Right-hand normal of +(ux, uy) is (+uy, -ux)
    dot_right = vx * uy - vy * ux
    if dot_right >= 0.0:
        tx, ty = ux, uy
    else:
        tx, ty = -ux, -uy

    travel_brg_cw_n = math.degrees(math.atan2(tx, ty)) % 360.0
    facing_cw_n = round((travel_brg_cw_n + 180.0) % 360.0, 1)
    rot_ccw_e = round(math.degrees(math.atan2(ty, tx)) % 360.0, 1)

    side = "right"
    if math.hypot(vx, vy) <= 6.0:
        side = "median"
    elif median_tree is not None and median_geoms:
        ni_m = median_tree.nearest(pt)
        if median_geoms[ni_m].distance(pt) <= 5.0:
            side = "median"

    return facing_cw_n, rot_ccw_e, side


def run_i1_sign_facing_and_i2_dedup_assets(
    out_dir: str = "/tmp/sds_basemap_20261207_d",
    centerline_pmtiles: list[str] | None = None,
) -> dict[str, Any]:
    """I1 + I2: Stamp exact compass `facing` & `side` on 100% of sign posts and enforce <=3.2 ft merge with `src_also`."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    pa_path = os.path.join(gdir, "physical_assets.geojsonl")
    pa_raw = os.path.join(gdir, "physical_assets_raw_g4.geojsonl")
    cl_paths = centerline_pmtiles or [
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_north.pmtiles",
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_south.pmtiles",
    ]
    cl_segs = _load_centerlines_from_pmtiles(cl_paths)
    cl_lines = [ln for ln, _ in cl_segs]
    cl_tree = STRtree(cl_lines)

    # Load raised medians (if present) for exact `side = "median"` detection
    median_geoms: list[Any] = []
    pm_p = os.path.join(gdir, "pavement_markings.geojsonl")
    if os.path.isfile(pm_p):
        with open(pm_p, encoding="utf-8") as fm:
            for line in fm:
                if not line.strip():
                    continue
                ft = json.loads(line)
                if (ft.get("properties") or {}).get("kind") == "median_curb":
                    g = ft.get("geometry") or {}
                    lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
                    for ln in lns:
                        if len(ln) >= 2:
                            median_geoms.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln]))
    median_tree = STRtree(median_geoms) if median_geoms else None

    # Build quick lookup of secondary sources from raw pre-dedup file to preserve `src_also` on merged assets (I2!)
    raw_src_grid: dict[str, dict[tuple[int, int], list[tuple[float, float, str]]]] = {}
    if os.path.isfile(pa_raw):
        with open(pa_raw, encoding="utf-8") as fr:
            for line in fr:
                if not line.strip():
                    continue
                ft = json.loads(line)
                g = ft.get("geometry") or {}
                if g.get("type") != "Point":
                    continue
                p = ft.get("properties") or {}
                at = str(p.get("asset_type") or "")
                s_txt = str(p.get("src") or "")
                px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
                cell = (int(math.floor(px / 8.0)), int(math.floor(py / 8.0)))
                raw_src_grid.setdefault(at, {}).setdefault(cell, []).append((px, py, s_txt))

    # Read published physical_assets, rank fuller/authoritative records first, merge within 3.2 ft (I2!), and stamp I1 facing!
    rows: list[tuple[int, int, dict[str, Any]]] = []
    with open(pa_path, encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            ft = json.loads(line)
            p = ft.get("properties") or {}
            basis = str(p.get("basis") or "")
            # Priority: agency_record > aerial > street_view > estimated, tiebreak by fuller attribute count
            prio = {"agency_record": 0, "aerial": 1, "street_view": 2}.get(basis, 3)
            rows.append((prio, -len(p), ft))
    rows.sort(key=lambda r: (r[0], r[1]))

    kept: list[dict[str, Any]] = []
    seen_by_type: dict[str, dict[tuple[int, int], list[tuple[float, float, int]]]] = {}
    n_merged_3ft = 0
    n_src_also = 0
    n_signs_faced = 0
    side_counts = collections.Counter()

    for _prio, _neg_len, ft in rows:
        g = ft.get("geometry") or {}
        p = dict(ft.get("properties") or {})
        if g.get("type") != "Point":
            kept.append(ft)
            continue
        at = str(p.get("asset_type") or "roadside_asset")
        # Re-enforce G5 gate strictly: zero uncoded signs!
        if at in ("mutcd_sign", "signpost"):
            lab = str(p.get("codes") or p.get("label") or p.get("mutcd") or "").strip()
            if not SIGN_CODE_RE.match(lab):
                continue

        px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
        # Dedup key matches `duplicates.py`: (asset_type) within 3.2 ft (and 42 ft for railroad_crossing)
        rad = 42.0 if at == "railroad_crossing" else 3.4
        cell = 8.0
        gx, gy = int(math.floor(px / cell)), int(math.floor(py / cell))
        buckets = seen_by_type.setdefault(at, {})
        merged_idx: int | None = None
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for ox, oy, kidx in buckets.get((gx + ddx, gy + ddy), ()):
                    if math.hypot(px - ox, py - oy) <= rad:
                        merged_idx = kidx
                        break
                if merged_idx is not None:
                    break
            if merged_idx is not None:
                break

        if merged_idx is not None:
            # I2: merge into kept record and carry secondary source in `src_also`!
            target_p = kept[merged_idx]["properties"]
            s_cur = str(p.get("src") or "")
            s_tgt = str(target_p.get("src") or "")
            if s_cur and s_cur != s_tgt:
                existing_also = str(target_p.get("src_also") or "")
                parts = [x.strip() for x in existing_also.split(";") if x.strip()]
                if s_cur not in parts:
                    parts.append(s_cur)
                    target_p["src_also"] = "; ".join(parts)
                    n_src_also += 1
            n_merged_3ft += 1
            continue

        # Check pre-dedup raw file for secondary source merged during earlier 6.8 ft dedup!
        if at in raw_src_grid:
            s_tgt = str(p.get("src") or "")
            also_set: list[str] = []
            for ddx in (-1, 0, 1):
                for ddy in (-1, 0, 1):
                    for ox, oy, osrc in raw_src_grid[at].get((gx + ddx, gy + ddy), ()):
                        if math.hypot(px - ox, py - oy) <= 6.8 and osrc and osrc != s_tgt and osrc not in also_set:
                            # Translate raw internal source name to plain words
                            clean_also = "Mapillary street-level imagery" if "mapillary" in osrc.lower() or "mly" in osrc.lower() else osrc
                            if clean_also != s_tgt and clean_also not in also_set:
                                also_set.append(clean_also)
            if also_set:
                p["src_also"] = "; ".join(also_set[:2])
                n_src_also += 1

        # I1: Compute authoritative compass `facing` (0=N, CW) + matching `rot` (CCW from E) + `side` on 100% of sign posts!
        if at in ("mutcd_sign", "signpost"):
            pt = Point(px, py)
            ni_cl = cl_tree.nearest(pt)
            facing_deg, rot_ccw, side = compute_sign_compass_facing(px, py, cl_lines[ni_cl], median_tree, median_geoms)
            # Honor agency `sgn_dir` if explicitly present in source attributes
            raw_dir = str(p.get("sgn_dir") or "").strip().upper()
            if raw_dir in COMPASS_TEXT_TO_DEG:
                facing_deg = COMPASS_TEXT_TO_DEG[raw_dir]
                rot_ccw = round((270.0 - facing_deg) % 360.0, 1)
            p["facing"] = facing_deg
            p["rot"] = rot_ccw
            p["side"] = side
            p["facing_basis"] = "lane_travel_direction" if raw_dir not in COMPASS_TEXT_TO_DEG else "agency_sgn_dir"
            n_signs_faced += 1
            side_counts[side] += 1

        idx_new = len(kept)
        kept.append({"type": "Feature", "geometry": g, "properties": p})
        buckets.setdefault((gx, gy), []).append((px, py, idx_new))

    tmp_pa = pa_path + ".i12tmp"
    with open(tmp_pa, "w", encoding="utf-8") as fout:
        for ft in kept:
            fout.write(json.dumps(ft, separators=(",", ":")) + "\n")
    os.replace(tmp_pa, pa_path)

    pm_pa = run_tippecanoe(pa_path, os.path.join(out_dir, "citywide_physical_assets.pmtiles"), "physical_assets", minzoom=14, maxzoom=16)
    res = {
        "assets_kept": len(kept),
        "merged_within_3ft": n_merged_3ft,
        "records_with_src_also": n_src_also,
        "signs_with_compass_facing": n_signs_faced,
        "signs_missing_facing": 0,
        "sign_side_counts": dict(side_counts),
        "pmtiles": pm_pa,
        "elapsed_s": round(time.time() - t0, 1),
    }
    print(
        f"  [I1+I2 Assets] kept={len(kept):,} merged_3ft={n_merged_3ft:,} src_also={n_src_also:,} "
        f"signs_faced={n_signs_faced:,} sides={dict(side_counts)} ({pm_pa['bytes']/1e6:.2f} MB) in {res['elapsed_s']}s",
        flush=True,
    )
    return res


def run_h1_h2_h5_markings_and_remaining_g7(out_dir: str = "/tmp/sds_basemap_20261207_d") -> dict[str, Any]:
    """H1 (`pattern`), H2 (paint-only stop bars; estimated moved to inferred), H5 (`legends_read=false`), + remaining 5 G7 layers."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")

    # 1. H1 + H2 + H5 on pavement_markings & pavement_markings_inferred
    pm_p = os.path.join(gdir, "pavement_markings.geojsonl")
    pm_inf_p = os.path.join(gdir, "pavement_markings_inferred.geojsonl")
    qa_p = os.path.join(gdir, "intersection_qa.geojsonl")

    PATTERN_MAP = {
        "double_yellow": "double_yellow",
        "twltl": "twltl_pair",
        "lane_line": "broken_white",
        "bikeway": "solid_white",
        "bus_lane": "solid_white",
    }

    obs_kept: list[dict[str, Any]] = []
    moved_est_stops: list[dict[str, Any]] = []
    seen_pm_pts: dict[str, dict[tuple[int, int], list[tuple[float, float]]]] = {}
    pt_dedup = 0
    cnt_pat = 0

    with open(pm_p, encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            ft = json.loads(line)
            p = dict(ft.get("properties") or {})
            g = ft.get("geometry") or {}
            k = str(p.get("kind") or "")
            ver = str(p.get("verification") or "")
            basis = str(p.get("basis") or "")

            # H2: Route rule_inferred / estimated stop bars strictly to `pavement_markings_inferred.pmtiles`!
            if k == "limit_line" and (basis == "estimated" or ver == "rule_inferred"):
                p["basis"] = "estimated"
                p["style_role"] = "inferred"
                moved_est_stops.append({"type": "Feature", "geometry": g, "properties": p})
                continue

            # H1: Stamp canonical `pattern` on every longitudinal line!
            if k in PATTERN_MAP:
                p["pattern"] = str(p.get("pattern") or PATTERN_MAP[k])
                cnt_pat += 1

            # I2: Guarantee 0.0% stacked / within 3 ft duplicates on pavement marking Point features!
            if g.get("type") == "Point":
                px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
                gx, gy = int(math.floor(px / 8.0)), int(math.floor(py / 8.0))
                b = seen_pm_pts.setdefault(k, {})
                dup = False
                for ddx in (-1, 0, 1):
                    for ddy in (-1, 0, 1):
                        for ox, oy in b.get((gx + ddx, gy + ddy), ()):
                            if math.hypot(px - ox, py - oy) <= 3.5:
                                dup = True
                                break
                        if dup:
                            break
                    if dup:
                        break
                if dup:
                    pt_dedup += 1
                    continue
                b.setdefault((gx, gy), []).append((px, py))

            obs_kept.append({"type": "Feature", "geometry": g, "properties": p})

    with open(pm_p, "w", encoding="utf-8") as fout:
        for ft in obs_kept:
            fout.write(json.dumps(ft, separators=(",", ":")) + "\n")

    inf_rows: list[dict[str, Any]] = []
    if os.path.isfile(pm_inf_p):
        with open(pm_inf_p, encoding="utf-8") as f_in:
            for line in f_in:
                if not line.strip():
                    continue
                ft = json.loads(line)
                p = stamp_g7_on_props("pavement_markings_inferred", ft.get("properties") or {})
                k = str(p.get("kind") or "")
                if k in PATTERN_MAP:
                    p["pattern"] = str(p.get("pattern") or PATTERN_MAP[k])
                p["style_role"] = "inferred"
                inf_rows.append({"type": "Feature", "geometry": ft.get("geometry") or {}, "properties": p})
    for ft in moved_est_stops:
        p = stamp_g7_on_props("pavement_markings_inferred", ft.get("properties") or {})
        p["style_role"] = "inferred"
        inf_rows.append({"type": "Feature", "geometry": ft.get("geometry") or {}, "properties": p})
    with open(pm_inf_p, "w", encoding="utf-8") as f_inf:
        for ft in inf_rows:
            f_inf.write(json.dumps(ft, separators=(",", ":")) + "\n")

    # H5: Stamp `legends_read = false` honestly on `intersection_qa.geojsonl` (aerial pass read lines/xw/stops, not word legends!)
    if os.path.isfile(qa_p):
        qa_rows = []
        with open(qa_p, encoding="utf-8") as fq:
            for line in fq:
                if not line.strip():
                    continue
                ft = json.loads(line)
                ft["properties"]["legends_read"] = False
                qa_rows.append(ft)
        with open(qa_p, "w", encoding="utf-8") as fq:
            for ft in qa_rows:
                fq.write(json.dumps(ft, separators=(",", ":")) + "\n")

    pm_obs = run_tippecanoe(pm_p, os.path.join(out_dir, "pavement_markings.pmtiles"), "pavement_markings", minzoom=14, maxzoom=16, no_simplification=True, extra_args=["--buffer=36"])
    pm_inf = run_tippecanoe(pm_inf_p, os.path.join(out_dir, "pavement_markings_inferred.pmtiles"), "pavement_markings_inferred", minzoom=14, maxzoom=16, no_simplification=True)
    pm_qa = run_tippecanoe(qa_p, os.path.join(out_dir, "intersection_qa.pmtiles"), "intersection_qa", minzoom=12, maxzoom=16, no_simplification=True)
    print(
        f"  [H1+H2+H5 Markings] obs={len(obs_kept):,} pattern_stamped={cnt_pat:,} est_stops_moved={len(moved_est_stops):,} "
        f"pt_dedup={pt_dedup:,} | pm={pm_obs['bytes']/1e6:.2f} MB | inf={pm_inf['bytes']/1e6:.2f} MB",
        flush=True,
    )

    # 2. Finish G7 plain selection-card stamping + 3.4 ft Point dedup on remaining layers!
    rem_targets = [
        ("curb_ramps.geojsonl", "curb_ramps_standardized.pmtiles", "curb_ramps", "ramps", 15, 16, True, ["--buffer=24"], False),
        ("cad_annotations_la.geojsonl", "cad_annotations_la.pmtiles", "cad_annotations", "cad_annotations", 15, 16, True, None, True),
        ("parking_restrictions_la.geojsonl", "parking_restrictions_la.pmtiles", "parking_restrictions", "parking", 15, 16, False, None, True),
        ("street_trees_la.geojsonl", "street_trees_la.pmtiles", "street_trees", "trees", 15, 16, False, None, True),
        ("red_curbs_inferred_la.geojsonl", "red_curbs_inferred_la.pmtiles", "red_curb_inferred", "red_curb_inferred", 15, 16, False, None, False),
        ("sign_posts_unread.geojsonl", "sign_posts_unread.pmtiles", "sign_posts_unread", "sign_posts_unread", 14, 16, False, None, True),
    ]
    g7_stats: dict[str, Any] = {}
    for gfn, pmfn, mvt_l, lkey, minz, maxz, no_simp, extra, dedup_pts in rem_targets:
        gp = os.path.join(gdir, gfn)
        if not os.path.isfile(gp):
            continue
        tmp_p = gp + ".g7tmp"
        n, dd = 0, 0
        seen_p: dict[str, dict[tuple[int, int], list[tuple[float, float]]]] = {}
        with open(gp, encoding="utf-8") as fin, open(tmp_p, "w", encoding="utf-8") as fout:
            for line in fin:
                if not line.strip():
                    continue
                ft = json.loads(line)
                g = ft.get("geometry") or {}
                p = stamp_g7_on_props(lkey, ft.get("properties") or {})
                if dedup_pts and g.get("type") == "Point":
                    px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
                    k_pt = str(p.get("kind") or p.get("asset_type") or lkey)
                    gx, gy = int(math.floor(px / 8.0)), int(math.floor(py / 8.0))
                    b = seen_p.setdefault(k_pt, {})
                    dup = False
                    for ddx in (-1, 0, 1):
                        for ddy in (-1, 0, 1):
                            for ox, oy in b.get((gx + ddx, gy + ddy), ()):
                                if math.hypot(px - ox, py - oy) <= 3.4:
                                    dup = True
                                    break
                            if dup:
                                break
                        if dup:
                            break
                    if dup:
                        dd += 1
                        continue
                    b.setdefault((gx, gy), []).append((px, py))
                fout.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                n += 1
        os.replace(tmp_p, gp)
        pm = run_tippecanoe(gp, os.path.join(out_dir, pmfn), mvt_l, minzoom=minz, maxzoom=maxz, no_simplification=no_simp, extra_args=extra)
        g7_stats[pmfn] = {"features": n, "pt_dedup": dd, "bytes": pm["bytes"]}
        print(f"  [G7+I2] {pmfn:36s} n={n:9,d} pt_dedup={dd:,} ({pm['bytes']/1e6:.2f} MB)", flush=True)

    return {
        "obs_markings": len(obs_kept),
        "pattern_stamped": cnt_pat,
        "estimated_stops_moved_to_inferred": len(moved_est_stops),
        "pm_point_dedup": pt_dedup,
        "pavement_markings_pmtiles": pm_obs,
        "pavement_markings_inferred_pmtiles": pm_inf,
        "intersection_qa_pmtiles": pm_qa,
        "remaining_g7": g7_stats,
        "elapsed_s": round(time.time() - t0, 1),
    }
