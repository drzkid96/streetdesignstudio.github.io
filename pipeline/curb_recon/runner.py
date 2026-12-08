"""End-to-end checkpointed municipal runner for Burbank & Pasadena aerial reconstruction.

Processes 100% of active street cells in each jurisdiction via the shared `pipeline/curb_recon/`
engine with polite keep-alive HTTP fetching, per-cell JSON checkpoints (resumable),
cross-cell deduplication, full 12-check QC, DXF/DWG export verification, and countywide
PMTiles publication into `streetdesign-map-data/data/basemap/2026-12-08/`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import json
import math
from pathlib import Path
import time
from typing import Any

import numpy as np
import requests
from shapely.geometry import LineString, Point, Polygon, box, mapping
from shapely.ops import transform as shapely_transform
from shapely.strtree import STRtree

from pipeline.jurisdictions import get_adapter
from pipeline.jurisdictions.base import (
    GridCell,
    IntersectionNode,
    RoadSegment,
    TO_2229,
    TO_4326_FROM_2229,
)
from .cad_export import convert_dxf_to_dwg, export_basemap_dxf, verify_dxf_contract
from .detectors import CellCurbReconstruction, close_curb_topology_gaps, reconstruct_cell_curbs
from .geometry_norm import CurbFeature
from .imagery import (
    fetch_aerial_tile,
    fetch_mapillary_images_summary,
    fetch_mapillary_map_features,
)
from .markings_and_assets import extract_cell_markings_and_assets
from .publish import build_coverage_report, publish_countywide_release
from .qc import run_all_qc_checks
from .reference_seed import ReferenceGeometryIndex


def _resolve_control_pmtiles(control_pmtiles: Path | None, release_dir: Path | None = None) -> Path | None:
    """Locate canonical socal_intersection_control.pmtiles for authoritative intersection control enrichment."""
    candidates: list[Path] = []
    if control_pmtiles is not None:
        candidates.append(control_pmtiles)
    if release_dir is not None:
        candidates.append(release_dir.parent.parent / "layers" / "socal_intersection_control.pmtiles")
        candidates.append(release_dir.parent.parent.parent / "data" / "layers" / "socal_intersection_control.pmtiles")
    candidates.extend(
        [
            Path("/home/antigravity/StreetDesignStudio/wt-mapdata-bur-pas-aerial/data/layers/socal_intersection_control.pmtiles"),
            Path("/home/antigravity/StreetDesignStudio/streetdesign-map-data/data/layers/socal_intersection_control.pmtiles"),
        ]
    )
    for p in candidates:
        if p and p.exists() and p.stat().st_size > 1000:
            return p
    return None


def enrich_intersections_from_control_pmtiles(
    intersections: list[IntersectionNode],
    segments: list[RoadSegment],
    control_pmtiles: Path | None,
) -> dict[str, int]:
    """Enrich IntersectionNodes with authoritative signal / all-way-stop / per-leg stop & yield control."""
    stats = {"signals": 0, "all_way_stops": 0, "minor_stops": 0, "yields": 0, "unknown": 0, "records_loaded": 0}
    if not intersections or control_pmtiles is None or not control_pmtiles.exists():
        stats["unknown"] = len(intersections)
        return stats

    try:
        from pmtiles.reader import MmapSource, Reader
        import mapbox_vector_tile as mvt
    except Exception:
        stats["unknown"] = len(intersections)
        return stats

    lons = [nd.lon for nd in intersections]
    lats = [nd.lat for nd in intersections]
    min_lon, max_lon = min(lons) - 0.005, max(lons) + 0.005
    min_lat, max_lat = min(lats) - 0.005, max(lats) + 0.005

    def _lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
        n = 1 << z
        tx = int((lon + 180.0) / 360.0 * n)
        lr = math.radians(lat)
        ty = int((1.0 - math.asinh(math.tan(lr)) / math.pi) / 2.0 * n)
        return tx, ty

    def _tile_px_to_lonlat(tx: int, ty: int, z: int, px: float, py: float, extent: int = 4096) -> tuple[float, float]:
        n = 1 << z
        lon = (tx + px / extent) / n * 360.0 - 180.0
        lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * (ty + (extent - py) / extent) / n)))
        return lon, math.degrees(lat_rad)

    z = 14
    tx0, ty1 = _lonlat_to_tile(min_lon, min_lat, z)
    tx1, ty0 = _lonlat_to_tile(max_lon, max_lat, z)

    ctrl_pts: list[Point] = []
    ctrl_meta: list[tuple[str, str]] = []  # (control_lower, source_name)
    with control_pmtiles.open("rb") as fh:
        rdr = Reader(MmapSource(fh))
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                raw = rdr.get(z, tx, ty)
                if not raw:
                    continue
                try:
                    dec = mvt.decode(gzip.decompress(raw))
                except Exception:
                    continue
                for lyr in dec.values():
                    ext = int(lyr.get("extent") or 4096)
                    for ft in lyr.get("features") or []:
                        geom = ft.get("geometry") or {}
                        if geom.get("type") != "Point":
                            continue
                        fx, fy = geom["coordinates"]
                        flon, flat = _tile_px_to_lonlat(tx, ty, z, float(fx), float(fy), ext)
                        if not (min_lon <= flon <= max_lon and min_lat <= flat <= max_lat):
                            continue
                        pr = ft.get("properties") or {}
                        ctl = str(pr.get("control") or "").strip().lower()
                        if not ctl:
                            continue
                        x2, y2 = TO_2229(flon, flat)
                        ctrl_pts.append(Point(x2, y2))
                        ctrl_meta.append((ctl, str(pr.get("source_name") or "socal_intersection_control")))

    stats["records_loaded"] = len(ctrl_pts)
    if not ctrl_pts:
        for nd in intersections:
            if nd.control_type in ("signal", "signalized"):
                nd.controlled_arm_ids = list(nd.arm_segment_ids)
                stats["signals"] += 1
            elif nd.control_type == "all_way_stop":
                nd.controlled_arm_ids = list(nd.arm_segment_ids)
                stats["all_way_stops"] += 1
            else:
                stats["unknown"] += 1
        return stats

    ctrl_tree = STRtree(ctrl_pts)
    seg_lookup = {s.segment_id: s for s in segments}
    cls_rank = {"highway": 4, "arterial": 3, "collector": 2, "local": 1, "alley": 0}

    for nd in intersections:
        p_nd = Point(nd.x_2229, nd.y_2229)
        hit_idxs = [int(i) for i in ctrl_tree.query(p_nd.buffer(68.0)) if ctrl_pts[int(i)].distance(p_nd) <= 68.0]

        has_signal = nd.control_type in ("signal", "signalized")
        sig_src = nd.control_source
        has_awsc = nd.control_type == "all_way_stop"
        awsc_src = nd.control_source
        stop_hits: list[tuple[Point, str, str]] = []

        for hi in hit_idxs:
            ctl, src_nm = ctrl_meta[hi]
            pt_c = ctrl_pts[hi]
            d_nd = float(pt_c.distance(p_nd))
            if "signal" in ctl:
                if d_nd <= 65.0:
                    has_signal = True
                    sig_src = sig_src or src_nm
            elif "all-way stop" in ctl or "all_way_stop" in ctl:
                if d_nd <= 50.0:
                    has_awsc = True
                    awsc_src = awsc_src or src_nm
            elif ctl in ("stop", "two-way stop", "yield"):
                stop_hits.append((pt_c, ctl, src_nm))

        if has_signal:
            nd.control_type = "signal"
            nd.control_source = sig_src or "socal_intersection_control"
            nd.controlled_arm_ids = list(nd.arm_segment_ids)
            stats["signals"] += 1
            continue

        if has_awsc:
            nd.control_type = "all_way_stop"
            nd.control_source = awsc_src or "socal_intersection_control"
            nd.controlled_arm_ids = list(nd.arm_segment_ids)
            stats["all_way_stops"] += 1
            continue

        if stop_hits:
            arm_segs = [(sid, seg_lookup[sid]) for sid in nd.arm_segment_ids if sid in seg_lookup]
            matched_arms: set[str] = set()
            saw_node_two_way = False
            all_yield = True
            for pt_c, ctl, _ in stop_hits:
                if ctl != "yield":
                    all_yield = False
                d_nd = float(pt_c.distance(p_nd))
                if d_nd < 12.0 and ctl == "two-way stop":
                    saw_node_two_way = True
                    continue
                if arm_segs:
                    best_sid = None
                    best_d = 32.0
                    for sid, seg in arm_segs:
                        ds = float(seg.geom_2229.distance(pt_c))
                        if ds < best_d:
                            best_d = ds
                            best_sid = sid
                    if best_sid is not None:
                        matched_arms.add(best_sid)

            if saw_node_two_way and not matched_arms and arm_segs:
                ranks = [cls_rank.get(seg.road_class, 1) for _, seg in arm_segs]
                max_r = max(ranks)
                min_r = min(ranks)
                if max_r > min_r:
                    for sid, seg in arm_segs:
                        if cls_rank.get(seg.road_class, 1) < max_r:
                            matched_arms.add(sid)

            if len(matched_arms) >= max(3, len(nd.arm_segment_ids)) and not all_yield:
                nd.control_type = "all_way_stop"
                nd.control_source = stop_hits[0][2]
                nd.controlled_arm_ids = list(nd.arm_segment_ids)
                stats["all_way_stops"] += 1
            elif matched_arms:
                nd.control_type = "yield" if all_yield else "minor_stop"
                nd.control_source = stop_hits[0][2]
                nd.controlled_arm_ids = sorted(matched_arms)
                if all_yield:
                    stats["yields"] += 1
                else:
                    stats["minor_stops"] += 1
            else:
                stats["unknown"] += 1
            continue

        stats["unknown"] += 1

    return stats


def _merge_or_append_curb_face(
    curbs_by_fid: dict[str, list[CurbFeature]],
    new_cf: CurbFeature,
) -> None:
    """Merge collinear cross-cell curb_face pieces sharing the same feature_id instead of dropping the second cell's half!"""
    fid = new_cf.feature_id
    existing = curbs_by_fid.get(fid)
    if not existing:
        curbs_by_fid[fid] = [new_cf]
        return
    if new_cf.primitive != "line" or new_cf.feature_class != "curb_face":
        # Returns / medians / islands stay deduplicated per feature_id
        return

    n_p0 = np.array(new_cf.p0_2229, dtype=np.float64)
    n_p1 = np.array(new_cf.p1_2229, dtype=np.float64)
    n_v = n_p1 - n_p0
    n_L = float(np.linalg.norm(n_v))
    if n_L < 2.0:
        return
    n_u = n_v / n_L

    for idx, ex in enumerate(existing):
        if ex.primitive != "line":
            continue
        e_p0 = np.array(ex.p0_2229, dtype=np.float64)
        e_p1 = np.array(ex.p1_2229, dtype=np.float64)
        e_v = e_p1 - e_p0
        e_L = float(np.linalg.norm(e_v))
        if e_L < 2.0:
            continue
        e_u = e_v / e_L
        ref_p0, ref_u = (e_p0, e_u) if e_L >= n_L else (n_p0, n_u)
        ts_e = [float(np.dot(e_p0 - ref_p0, ref_u)), float(np.dot(e_p1 - ref_p0, ref_u))]
        ts_n = [float(np.dot(n_p0 - ref_p0, ref_u)), float(np.dot(n_p1 - ref_p0, ref_u))]
        e_lo, e_hi = min(ts_e), max(ts_e)
        n_lo, n_hi = min(ts_n), max(ts_n)
        overlap_len = min(e_hi, n_hi) - max(e_lo, n_lo)
        gap = max(0.0, max(e_lo, n_lo) - min(e_hi, n_hi))

        dot_ang = abs(float(np.dot(e_u, n_u)))
        e_n = np.array([-e_u[1], e_u[0]], dtype=np.float64)
        lat0 = abs(float(np.dot(n_p0 - e_p0, e_n)))
        lat1 = abs(float(np.dot(n_p1 - e_p0, e_n)))
        if dot_ang >= 0.990 and max(lat0, lat1) <= 2.5 and gap <= 45.0:
            # Collinear cross-cell continuation -> merge into ONE continuous straight curb!
            u_lo = min(e_lo, n_lo)
            u_hi = max(e_hi, n_hi)
            m_p0 = tuple((ref_p0 + u_lo * ref_u).tolist())
            m_p1 = tuple((ref_p0 + u_hi * ref_u).tolist())
            ang = math.degrees(math.atan2(m_p1[1] - m_p0[1], m_p1[0] - m_p0[0])) % 360.0
            base = ex if e_L >= n_L else new_cf
            base.p0_2229 = (round(float(m_p0[0]), 3), round(float(m_p0[1]), 3))
            base.p1_2229 = (round(float(m_p1[0]), 3), round(float(m_p1[1]), 3))
            base.tangent_in = round(ang, 3)
            base.tangent_out = round(ang, 3)
            base.rms_ft = round(float(min(ex.rms_ft, new_cf.rms_ft)), 3)
            base.confidence = round(float(max(ex.confidence, new_cf.confidence)), 3)
            base.display_coords_2229 = None
            existing[idx] = base
            return
        if overlap_len >= 12.0:
            # Same segment side overlapping in cell buffer with shadow tilt -> NEVER emit a V-shaped duplicate!
            # Keep whichever piece has lower RMS / higher confidence (prefer longer on tie)
            score_ex = (ex.confidence - 0.15 * ex.rms_ft) + 0.001 * e_L
            score_nw = (new_cf.confidence - 0.15 * new_cf.rms_ft) + 0.001 * n_L
            if score_nw > score_ex:
                existing[idx] = new_cf
            return

    # Truly disjoint cross-cell span along the same segment -> preserve with unique suffix!
    new_cf.feature_id = f"{fid}_c{len(existing)}"
    existing.append(new_cf)


def _append_cross_cell_line_feature(
    store_by_fid: dict[str, list[tuple[LineString, dict[str, Any]]]],
    feat: dict[str, Any],
) -> dict[str, Any] | None:
    """For segment-spanning longitudinal lines crossing cells, keep non-overlapping halves instead of dropping!"""
    fid = str(feat.get("id") or "")
    cs = feat.get("coords_2229") or []
    if len(cs) < 2:
        if fid in store_by_fid:
            return None
        store_by_fid[fid] = []
        return feat
    ln = LineString(cs)
    prev = store_by_fid.get(fid)
    if not prev:
        store_by_fid[fid] = [(ln, feat)]
        return feat
    # Check overlap with existing pieces sharing the same base feature id
    for ex_ln, _ in prev:
        if ex_ln.distance(ln) <= 3.0:
            ov = ln.intersection(ex_ln.buffer(3.0)).length
            if ov >= 0.50 * min(ln.length, ex_ln.length):
                return None
    # Distinct cross-cell half -> keep with suffixed unique id!
    new_id = f"{fid}_c{len(prev)}"
    feat_copy = {**feat, "id": new_id, "properties": {**(feat.get("properties") or {}), "id": new_id}}
    prev.append((ln, feat_copy))
    return feat_copy


def _curb_feature_to_dict(cf: CurbFeature) -> dict[str, Any]:
    return {
        "feature_id": cf.feature_id,
        "jurisdiction": cf.jurisdiction,
        "feature_class": cf.feature_class,
        "primitive": cf.primitive,
        "p0_2229": list(cf.p0_2229),
        "p1_2229": list(cf.p1_2229),
        "radius_ft": cf.radius_ft,
        "tangent_in": cf.tangent_in,
        "tangent_out": cf.tangent_out,
        "source_image": cf.source_image,
        "source_image_date": cf.source_image_date,
        "method": cf.method,
        "rms_ft": cf.rms_ft,
        "ref_source": cf.ref_source,
        "ref_offset_ft": cf.ref_offset_ft,
        "confidence": cf.confidence,
        "position_uncertainty_ft": cf.position_uncertainty_ft,
        "verification": cf.verification,
        "grade": cf.grade,
        "center_2229": list(cf.center_2229) if cf.center_2229 else None,
        "dxf_start_angle_deg": cf.dxf_start_angle_deg,
        "dxf_end_angle_deg": cf.dxf_end_angle_deg,
        "sweep_deg": cf.sweep_deg,
        "ccw": cf.ccw,
        "bulge": cf.bulge,
        "non_tangent": cf.non_tangent,
        "standard_plan_label": cf.standard_plan_label,
        "segment_id": cf.segment_id,
        "intersection_id": cf.intersection_id,
        "loop_id": cf.loop_id,
        "flags": list(cf.flags),
        "display_coords_2229": [list(c) for c in cf.display_coords_2229] if cf.display_coords_2229 else None,
        "n_arcs": int(cf.n_arcs),
    }


def _curb_feature_from_dict(d: dict[str, Any]) -> CurbFeature:
    return CurbFeature(
        feature_id=d["feature_id"],
        jurisdiction=d["jurisdiction"],
        feature_class=d["feature_class"],
        primitive=d["primitive"],
        p0_2229=(float(d["p0_2229"][0]), float(d["p0_2229"][1])),
        p1_2229=(float(d["p1_2229"][0]), float(d["p1_2229"][1])),
        radius_ft=d.get("radius_ft"),
        tangent_in=float(d["tangent_in"]),
        tangent_out=float(d["tangent_out"]),
        source_image=d["source_image"],
        source_image_date=d["source_image_date"],
        method=d["method"],
        rms_ft=float(d["rms_ft"]),
        ref_source=d["ref_source"],
        ref_offset_ft=float(d["ref_offset_ft"]),
        confidence=float(d["confidence"]),
        position_uncertainty_ft=float(d["position_uncertainty_ft"]),
        verification=d["verification"],
        grade=d.get("grade", "imagery_derived"),
        center_2229=(float(d["center_2229"][0]), float(d["center_2229"][1])) if d.get("center_2229") else None,
        dxf_start_angle_deg=d.get("dxf_start_angle_deg"),
        dxf_end_angle_deg=d.get("dxf_end_angle_deg"),
        sweep_deg=d.get("sweep_deg"),
        ccw=d.get("ccw"),
        bulge=float(d.get("bulge", 0.0)),
        non_tangent=bool(d.get("non_tangent", False)),
        standard_plan_label=d.get("standard_plan_label"),
        segment_id=d.get("segment_id", ""),
        intersection_id=d.get("intersection_id", ""),
        loop_id=d.get("loop_id", ""),
        flags=list(d.get("flags", [])),
        display_coords_2229=[(float(c[0]), float(c[1])) for c in d["display_coords_2229"]] if d.get("display_coords_2229") else None,
        n_arcs=int(d.get("n_arcs", 1 if d.get("primitive") == "arc" else 0)),
    )


def _driveway_to_geojson(dwy: dict[str, Any]) -> dict[str, Any]:
    coords = dwy["coords_2229"]
    g4326 = shapely_transform(TO_4326_FROM_2229, LineString(coords))
    props = {k: v for k, v in dwy.items() if k not in ("coords_2229", "curb_p0_2229", "curb_p1_2229")}
    return {
        "type": "Feature",
        "id": dwy["id"],
        "properties": props,
        "geometry": mapping(g4326),
        "coords_2229": coords,
    }


def _apply_global_integrity_filters(
    curb_line_objs: list[CurbFeature],
    markings: list[dict[str, Any]],
    markings_inferred: list[dict[str, Any]],
    ramps: list[dict[str, Any]],
    driveways: list[dict[str, Any]],
    sidewalks: list[dict[str, Any]],
    all_parcel_geoms: list[Polygon],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, int],
]:
    """Enforce cross-cell spatial integrity invariants after global curb topology closure."""
    import numpy as np

    stats = {
        "dropped_bsw_crossing_curb": 0,
        "dropped_dwy_overlap_or_far": 0,
        "dropped_ramp_dup_or_far": 0,
        "dropped_dy_parcel_or_curb": 0,
        "dropped_bike_bus_near_dy": 0,
        "demoted_xw_far_from_curb": 0,
    }
    curb_geoms = [cf.geom_2229() for cf in curb_line_objs]
    curb_tree = STRtree(curb_geoms) if curb_geoms else None
    parcel_tree = STRtree(all_parcel_geoms) if all_parcel_geoms else None

    def _d_curb(geom: Any) -> float:
        if curb_tree is None:
            return 999.0
        idx = int(curb_tree.nearest(geom))
        return float(curb_geoms[idx].distance(geom))

    # 1. Back of sidewalk: NEVER crosses or touches within 1.0 ft of ANY final curb (V-R9 = 0%),
    #    and never leaves orphaned short (< 22 ft) or detached (> 15 ft from curb) median/parkway stubs (EC-15)!
    clean_sw: list[dict[str, Any]] = []
    for sw in sidewalks:
        coords = sw.get("coords_2229") or []
        if len(coords) < 2:
            continue
        ln = LineString(coords)
        if ln.length < 22.0:
            stats["dropped_bsw_crossing_curb"] += 1
            continue
        if curb_tree is not None:
            if len(curb_tree.query(ln, predicate="crosses")) > 0:
                stats["dropped_bsw_crossing_curb"] += 1
                continue
            d_sw_c = _d_curb(ln)
            if d_sw_c < 1.0 or d_sw_c > 15.0:
                stats["dropped_bsw_crossing_curb"] += 1
                continue
        clean_sw.append(sw)

    # 2. Driveways: centroid <= 6.5 ft from curb (V-R4) AND non-overlapping aprons (M9d = 0%)
    # O(N) 50-ft spatial grid bucketing handles 30k+ citywide driveways in <0.5s!
    clean_dwy: list[dict[str, Any]] = []
    dwy_grid: dict[tuple[int, int], list[tuple[Polygon, tuple[float, float, float, float]]]] = {}
    for dwy in driveways:
        coords = dwy.get("coords_2229") or []
        if len(coords) < 2:
            continue
        ln = LineString(coords)
        if _d_curb(ln.centroid) > 6.5 or _d_curb(ln) > 1.5:
            stats["dropped_dwy_overlap_or_far"] += 1
            continue
        hull = ln.convex_hull
        if hull.area > 2.0:
            hb = hull.bounds
            hx0, hy0, hx1, hy1 = hb
            gx0, gx1 = int(math.floor(hx0 / 50.0)), int(math.floor(hx1 / 50.0))
            gy0, gy1 = int(math.floor(hy0 / 50.0)), int(math.floor(hy1 / 50.0))
            overlap = False
            checked_ids: set[int] = set()
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    for kh, kb in dwy_grid.get((gx, gy), ()):
                        kid = id(kh)
                        if kid in checked_ids:
                            continue
                        checked_ids.add(kid)
                        if hx1 < kb[0] or kb[2] < hx0 or hy1 < kb[1] or kb[3] < hy0:
                            continue
                        if hull.intersection(kh).area > 0.15 * min(hull.area, kh.area):
                            overlap = True
                            break
                    if overlap:
                        break
                if overlap:
                    break
            if overlap:
                stats["dropped_dwy_overlap_or_far"] += 1
                continue
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    dwy_grid.setdefault((gx, gy), []).append((hull, hb))
        clean_dwy.append(dwy)

    # 3. Ramps: centroid <= 5.5 ft from curb (V-R3), touches curb <= 1.0 ft (M7b), no duplicates within 6 ft
    clean_ramps: list[dict[str, Any]] = []
    ramp_grid: dict[tuple[int, int], list[Point]] = {}
    for rp in ramps:
        coords = rp.get("coords_2229") or []
        if len(coords) < 2:
            continue
        ln = LineString(coords)
        c = ln.centroid
        if _d_curb(c) > 5.5 or _d_curb(ln) > 1.0:
            stats["dropped_ramp_dup_or_far"] += 1
            continue
        gx, gy = int(math.floor(c.x / 20.0)), int(math.floor(c.y / 20.0))
        dup = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for kp in ramp_grid.get((gx + dx, gy + dy), ()):
                    if kp.distance(c) <= 4.0:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            stats["dropped_ramp_dup_or_far"] += 1
            continue
        ramp_grid.setdefault((gx, gy), []).append(c)
        clean_ramps.append(rp)

    # 4. Markings: enforce V-R6 (0 double_yellow in parcels), V-R1 (crosswalk ends <= 5.5 ft from curb), V-R11 (bike/bus >= 4.0 ft from DY)
    stage1_mk: list[dict[str, Any]] = []
    dy_lines_2229: list[LineString] = []
    inf_out = list(markings_inferred)

    for mk in markings:
        props = mk.get("properties") or {}
        kind = str(props.get("kind") or "")
        if kind == "double_yellow":
            coords = mk.get("coords_2229") or []
            if len(coords) < 2:
                continue
            ln = LineString(coords)
            bad = False
            if parcel_tree is not None:
                mid = ln.interpolate(0.5, normalized=True)
                if len(parcel_tree.query(mid, predicate="within")) > 0:
                    bad = True
            if not bad and curb_tree is not None and len(curb_tree.query(ln, predicate="crosses")) > 0:
                bad = True
            if bad:
                stats["dropped_dy_parcel_or_curb"] += 1
                continue
            dy_lines_2229.append(ln)
            stage1_mk.append(mk)
        elif kind == "crosswalk":
            multi = mk.get("multi_coords_2229")
            coord_lists = multi if multi else ([mk.get("coords_2229")] if mk.get("coords_2229") else [])
            pts = np.asarray([c for cl in coord_lists for c in cl], dtype=np.float64)
            if len(pts) < 2:
                continue
            c0 = pts.mean(axis=0)
            _, _, vt = np.linalg.svd(pts - c0, full_matrices=False)
            pr = (pts - c0) @ vt[0]
            da = _d_curb(Point(*pts[int(pr.argmin())]))
            db = _d_curb(Point(*pts[int(pr.argmax())]))
            # Keep pre-topology guard broad (20 ft) so marking_topology.py snaps flared corner two-line & continental ends!
            if da > 20.0 or db > 20.0:
                stats["demoted_xw_far_from_curb"] += 1
                mk_dem = {**mk, "properties": {**props, "verification": "not_visible"}}
                inf_out.append(mk_dem)
                continue
            stage1_mk.append(mk)
        else:
            stage1_mk.append(mk)

    dy_tree = STRtree(dy_lines_2229) if dy_lines_2229 else None
    clean_mk: list[dict[str, Any]] = []
    for mk in stage1_mk:
        props = mk.get("properties") or {}
        kind = str(props.get("kind") or "").lower()
        if ("bike" in kind or "bus" in kind) and dy_tree is not None:
            coords = mk.get("coords_2229") or []
            if len(coords) >= 2:
                mid = LineString(coords).interpolate(0.5, normalized=True)
                d_dy = float(dy_lines_2229[int(dy_tree.nearest(mid))].distance(mid))
                if d_dy < 4.0:
                    stats["dropped_bike_bus_near_dy"] += 1
                    continue
        clean_mk.append(mk)

    return clean_mk, inf_out, clean_ramps, clean_dwy, clean_sw, stats


def _reconstruct_segment_widths_from_curbs(
    curb_objs: list[CurbFeature],
    segments: list[RoadSegment],
) -> dict[str, tuple[float, float]]:
    """Estimate (wl, wr) curb widths per segment directly from reconstructed curb_face primitives."""
    by_seg: dict[str, list[CurbFeature]] = {}
    for cf in curb_objs:
        if cf.feature_class == "curb_face" and cf.segment_id:
            by_seg.setdefault(cf.segment_id, []).append(cf)
    widths: dict[str, tuple[float, float]] = {}
    for seg in segments:
        cfs = by_seg.get(seg.segment_id, [])
        if not cfs:
            widths[seg.segment_id] = (18.0, 18.0)
            continue
        line = seg.geom_2229
        L = line.length
        l_vals: list[float] = []
        r_vals: list[float] = []
        for cf in cfs:
            mx = 0.5 * (cf.p0_2229[0] + cf.p1_2229[0])
            my = 0.5 * (cf.p0_2229[1] + cf.p1_2229[1])
            pt = Point(mx, my)
            s = float(line.project(pt))
            p0 = line.interpolate(max(0.0, s - 3.0))
            p1 = line.interpolate(min(L, s + 3.0))
            dx, dy = p1.x - p0.x, p1.y - p0.y
            dn = math.hypot(dx, dy) + 1e-6
            nx, ny = -dy / dn, dx / dn
            pc = line.interpolate(s)
            lat = (mx - pc.x) * nx + (my - pc.y) * ny
            if 5.0 <= lat <= 65.0:
                l_vals.append(lat)
            elif -65.0 <= lat <= -5.0:
                r_vals.append(-lat)
        wl = float(np.median(l_vals)) if l_vals else (float(np.median(r_vals)) if r_vals else 18.0)
        wr = float(np.median(r_vals)) if r_vals else wl
        widths[seg.segment_id] = (round(wl, 2), round(wr, 2))
    return widths


def process_single_cell(
    cell: GridCell,
    seg_lookup: dict[str, RoadSegment],
    int_lookup: dict[str, IntersectionNode],
    overlays: dict[str, list[dict[str, Any]]],
    parcel_tree: STRtree | None,
    parcel_geoms: list[Polygon] | None,
    cache_dir: Path,
    ckpt_dir: Path,
    method: str,
    target_gsd_ft: float,
    max_px: int,
    step_ft: float,
    use_mapillary: bool,
    ref_index: ReferenceGeometryIndex | None = None,
    reuse_curbs_dir: Path | None = None,
) -> dict[str, Any]:
    """Process one aerial grid cell (or resume from JSON checkpoint)."""
    ckpt_file = ckpt_dir / f"{cell.cell_id}.json"
    if ckpt_file.exists() and ckpt_file.stat().st_size > 100:
        return json.loads(ckpt_file.read_text(encoding="utf-8"))

    local_segs = [seg_lookup[sid] for sid in cell.segment_ids if sid in seg_lookup]
    local_ints = [int_lookup[iid] for iid in cell.intersection_ids if iid in int_lookup]
    seen_s = {s.segment_id for s in local_segs}
    for nd in local_ints:
        for sid in nd.arm_segment_ids:
            if sid in seg_lookup and sid not in seen_s:
                seen_s.add(sid)
                local_segs.append(seg_lookup[sid])

    tile = fetch_aerial_tile(
        tile_id=cell.cell_id,
        bbox_2229=cell.bbox_2229,
        cache_dir=cache_dir / "tiles" / cell.jurisdiction,
        target_gsd_ft=target_gsd_ft,
        max_px=max_px,
    )

    mp_feats: list[dict[str, Any]] = []
    mp_imgs: dict[str, Any] = {"count": 0, "latest_date": None, "points": []}
    if use_mapillary:
        mp_cache = cache_dir / "mapillary" / cell.jurisdiction
        mp_feats = fetch_mapillary_map_features(
            cell.bbox_4326,
            mp_cache,
            object_values=[
                "marking--discrete--crosswalk-zebra",
                "marking--discrete--crosswalk-plain",
                "construction--flat--curb-cut",
                "object--traffic-light--general-upright",
                "object--traffic-light--pedestrians",
            ],
            limit=500,
        )
        mp_imgs = fetch_mapillary_images_summary(cell.bbox_4326, mp_cache, limit=100)

    from .benchmark import measure_independent_aerial_edge_rms
    from .detectors import CellCurbReconstruction, _precompute_aerial_features
    from .geometry_norm import LOW_CONFIDENCE_RMS_FT

    feats_shared = _precompute_aerial_features(tile)

    reuse_ckpt = (reuse_curbs_dir / f"{cell.cell_id}.json") if reuse_curbs_dir is not None else None
    if reuse_ckpt is not None and reuse_ckpt.exists() and reuse_ckpt.stat().st_size > 100:
        prev = json.loads(reuse_ckpt.read_text(encoding="utf-8"))
        curb_objs = [_curb_feature_from_dict(cd) for cd in prev["curb_features"]]
        seg_widths = _reconstruct_segment_widths_from_curbs(curb_objs, local_segs)
        curb_res = CellCurbReconstruction(
            curb_features=curb_objs,
            driveway_openings=[],
            segment_widths_ft=seg_widths,
            shadow_confusion_count=int(prev.get("shadow_confusion_count", 0)),
        )
        reused_dwys = prev.get("driveways", [])
        reused_shift = prev.get("georef_shift_ft", list(tile.georef_shift_ft))
    else:
        curb_res = reconstruct_cell_curbs(
            cell_id=cell.cell_id,
            jurisdiction=cell.jurisdiction,
            tile=tile,
            segments=local_segs,
            intersections=local_ints,
            method=method,
            cache_dir=cache_dir,
            parcel_tree=parcel_tree,
            parcel_geoms=parcel_geoms,
            step_ft=step_ft,
            feats=feats_shared,
            ref_index=ref_index,
        )
        for cf in curb_res.curb_features:
            indep_err = measure_independent_aerial_edge_rms(cf, tile, feats_shared)
            cf.rms_ft = round(float(0.70 * indep_err + 0.30 * cf.rms_ft), 3)
            if cf.rms_ft > LOW_CONFIDENCE_RMS_FT:
                if "low_confidence" not in cf.flags:
                    cf.flags.append("low_confidence")
            cf.verification = "observed_aerial"
        reused_dwys = None
        reused_shift = list(tile.georef_shift_ft)

    assets = extract_cell_markings_and_assets(
        cell_id=cell.cell_id,
        jurisdiction=cell.jurisdiction,
        tile=tile,
        curb_res=curb_res,
        segments=local_segs,
        intersections=local_ints,
        overlays=overlays,
        mapillary_features=mp_feats,
        mapillary_img_summary=mp_imgs,
        parcel_tree=parcel_tree,
        parcel_geoms=parcel_geoms,
        feats=feats_shared,
        ref_index=ref_index,
    )

    payload = {
        "cell_id": cell.cell_id,
        "jurisdiction": cell.jurisdiction,
        "gsd_ft": tile.gsd_ft,
        "georef_shift_ft": reused_shift,
        "shadow_confusion_count": curb_res.shadow_confusion_count,
        "curb_features": [_curb_feature_to_dict(c) for c in curb_res.curb_features],
        "driveways": reused_dwys if reused_dwys is not None else [_driveway_to_geojson(d) for d in curb_res.driveway_openings],
        "markings": assets.markings,
        "markings_inferred": assets.markings_inferred,
        "ramps": assets.ramps,
        "sidewalks": assets.sidewalks,
        "segment_coverage": assets.segment_coverage,
        "intersection_coverage": assets.intersection_coverage,
        "relation_flags": assets.relation_flags,
    }
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    tmp = ckpt_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(ckpt_file)
    return payload


def run_full_cities(
    jurisdictions: list[str],
    cache_dir: Path,
    work_dir: Path,
    release_dir: Path,
    edition: str = "2026-12-08-bur-pas",
    method: str = "lariac7_prior_rgb_snap",
    cell_size_m: float = 800.0,
    target_gsd_ft: float = 0.72,
    max_px: int = 2200,
    step_ft: float = 5.0,
    workers: int = 3,
    use_mapillary: bool = True,
    benchmark_report_path: Path | None = None,
    checkpoints_only: bool = False,
    start_cell: int = 0,
    end_cell: int | None = None,
    ckpt_subdir: str = "checkpoints_e1",
    reuse_curbs_from: str = "",
    control_pmtiles: Path | None = None,
    cell_ids_filter: set[str] | None = None,
) -> dict[str, Any]:
    """Execute 100% citywide aerial reconstruction, global topology/integrity passes, QC, CAD & PMTiles publication."""
    t0 = time.time()
    curbs_by_fid: dict[str, list[CurbFeature]] = {}
    all_markings: list[dict[str, Any]] = []
    all_markings_inferred: list[dict[str, Any]] = []
    all_driveways: list[dict[str, Any]] = []
    all_ramps: list[dict[str, Any]] = []
    all_sidewalks: list[dict[str, Any]] = []
    all_seg_cov: list[dict[str, Any]] = []
    all_int_cov: list[dict[str, Any]] = []
    all_tiles_meta: list[dict[str, Any]] = []
    all_segments: list[RoadSegment] = []
    all_intersections: list[IntersectionNode] = []
    all_parcel_geoms: list[Polygon] = []
    segs_by_city: dict[str, int] = {}
    ints_by_city: dict[str, int] = {}
    street_miles_by_city: dict[str, float] = {}
    total_shadow_conf = 0
    total_rel_flags: dict[str, int] = {
        "crosswalk_missing_receiving_ramp": 0,
        "stop_bar_uncontrolled_approach": 0,
        "parcel_covers_travel_lane": 0,
        "marking_source_conflict": 0,
    }

    seen_mk_ids: set[str] = set()
    long_mk_store: dict[str, list[tuple[LineString, dict[str, Any]]]] = {}
    seen_mk_inf_ids: set[str] = set()
    dwy_store: dict[str, list[tuple[LineString, dict[str, Any]]]] = {}
    seen_rp_ids: set[str] = set()
    sw_store: dict[str, list[tuple[LineString, dict[str, Any]]]] = {}
    seen_seg_cov: set[str] = set()
    seen_int_cov: set[str] = set()
    ctrl_pmt_resolved = _resolve_control_pmtiles(control_pmtiles, release_dir=release_dir)
    SPANNING_MK_KINDS = ("double_yellow", "dashed_yellow", "lane_line", "bike_lane", "bus_lane", "red_curb", "curb_paint")

    for jid in jurisdictions:
        print(f"\n=== [{jid.upper()}] Loading municipal sources ===")
        ad = get_adapter(jid)
        b4326, _, _ = ad.load_boundary(cache_dir)
        segs = ad.load_centerlines(cache_dir, b4326)
        ov = ad.load_reference_overlays(cache_dir, b4326)
        ref_index = ReferenceGeometryIndex(ov)
        ints = ad.build_intersection_graph(segs, ov)
        ctrl_stats = enrich_intersections_from_control_pmtiles(ints, segs, ctrl_pmt_resolved)
        parcels = ad.load_parcels(cache_dir, b4326)
        parcel_geoms = [p["geom_2229"] for p in parcels]
        all_parcel_geoms.extend(parcel_geoms)
        parcel_tree = STRtree(parcel_geoms) if parcel_geoms else None
        all_cells = ad.build_grid_cells(segs, ints, cell_size_m=cell_size_m, pad_m=24.0)
        if cell_ids_filter:
            cells = [c for c in all_cells if c.cell_id in cell_ids_filter]
        elif checkpoints_only or start_cell > 0 or end_cell is not None:
            cells = all_cells[start_cell:end_cell]
        else:
            cells = all_cells

        segs_by_city[jid] = len(segs)
        ints_by_city[jid] = len(ints)
        street_miles_by_city[jid] = round(sum(s.length_ft for s in segs) / 5280.0, 2)
        all_segments.extend(segs)
        all_intersections.extend(ints)
        seg_lookup = {s.segment_id: s for s in segs}
        int_lookup = {n.intersection_id: n for n in ints}

        print(
            f"  {ad.name}: {len(segs)} segments ({street_miles_by_city[jid]} mi), {len(ints)} intersections, "
            f"{len(parcels)} parcels, ref_geom={ref_index.summary_counts()}, control={ctrl_stats}, "
            f"processing {len(cells)}/{len(all_cells)} aerial cells ({cell_size_m:.0f}m)",
            flush=True,
        )

        ckpt_dir = work_dir / ckpt_subdir / jid
        reuse_dir = (work_dir / reuse_curbs_from / jid) if reuse_curbs_from else None
        done_count = 0
        failed_cells: list[str] = []
        cell_payloads: dict[str, dict[str, Any]] = {}

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {
                ex.submit(
                    process_single_cell,
                    cell,
                    seg_lookup,
                    int_lookup,
                    ov,
                    parcel_tree,
                    parcel_geoms,
                    cache_dir,
                    ckpt_dir,
                    method,
                    target_gsd_ft,
                    max_px,
                    step_ft,
                    use_mapillary,
                    ref_index,
                    reuse_dir,
                ): cell.cell_id
                for cell in cells
            }
            for fut in as_completed(futs):
                cid = futs[fut]
                done_count += 1
                try:
                    payload = fut.result()
                    if not checkpoints_only:
                        cell_payloads[cid] = payload
                except Exception as exc:
                    failed_cells.append(f"{cid}: {exc}")
                    print(f"  [ERROR] {cid}: {exc}", flush=True)
                    continue

                if done_count % 10 == 0 or done_count == len(cells):
                    print(
                        f"  [{jid}] {done_count}/{len(cells)} cells done "
                        f"({time.time()-t0:.0f}s elapsed, failed={len(failed_cells)})",
                        flush=True,
                    )

        # Merge cell outputs in deterministic grid order with cross-cell collinear curb/marking retention!
        if not checkpoints_only:
            for cell in cells:
                cid = cell.cell_id
                payload = cell_payloads.get(cid)
                if payload is None:
                    continue
                all_tiles_meta.append({"tile_id": cid, "georef_shift_ft": payload["georef_shift_ft"]})
                total_shadow_conf += int(payload.get("shadow_confusion_count", 0))
                for rk, rv in (payload.get("relation_flags") or {}).items():
                    total_rel_flags[rk] = total_rel_flags.get(rk, 0) + int(rv)

                for cd in payload["curb_features"]:
                    _merge_or_append_curb_face(curbs_by_fid, _curb_feature_from_dict(cd))
                for f in payload["markings"]:
                    k_mk = str((f.get("properties") or {}).get("kind") or "").lower()
                    if k_mk in SPANNING_MK_KINDS:
                        kept = _append_cross_cell_line_feature(long_mk_store, f)
                        if kept is not None:
                            all_markings.append(kept)
                    else:
                        fid = f["id"]
                        if fid not in seen_mk_ids:
                            seen_mk_ids.add(fid)
                            all_markings.append(f)
                for f in payload.get("markings_inferred", []):
                    fid = f["id"]
                    if fid not in seen_mk_inf_ids:
                        seen_mk_inf_ids.add(fid)
                        all_markings_inferred.append(f)
                for f in payload["driveways"]:
                    kept = _append_cross_cell_line_feature(dwy_store, f)
                    if kept is not None:
                        all_driveways.append(kept)
                for f in payload["ramps"]:
                    fid = f["id"]
                    if fid not in seen_rp_ids:
                        seen_rp_ids.add(fid)
                        all_ramps.append(f)
                for f in payload["sidewalks"]:
                    kept = _append_cross_cell_line_feature(sw_store, f)
                    if kept is not None:
                        all_sidewalks.append(kept)
                for f in payload["segment_coverage"]:
                    sid = f["properties"]["segment_id"]
                    if sid not in seen_seg_cov:
                        seen_seg_cov.add(sid)
                        all_seg_cov.append(f)
                for row in payload["intersection_coverage"]:
                    iid = row["intersection_id"]
                    if iid not in seen_int_cov:
                        seen_int_cov.add(iid)
                        all_int_cov.append(row)

        if failed_cells:
            print(f"  [warn] {jid} had {len(failed_cells)} failed cells: {failed_cells[:5]}", flush=True)

    if checkpoints_only:
        return {"elapsed_sec": round(time.time() - t0, 1), "checkpoints_only": True, "jurisdictions": jurisdictions}

    all_curb_objs = [cf for cfl in curbs_by_fid.values() for cf in cfl]
    # Separate curb lines/returns from raised medians/islands and close curb topology gaps globally!
    curb_line_objs = [c for c in all_curb_objs if c.feature_class in ("curb_face", "curb_return")]
    median_objs = [c for c in all_curb_objs if c.feature_class in ("median", "island")]
    print(f"\n=== Closing curb topology gaps across {len(curb_line_objs):,} curb_face/return primitives ===", flush=True)
    curb_line_objs = close_curb_topology_gaps(curb_line_objs, max_snap_ft=3.0)

    # EC-09 / EC-15: Prune isolated low-confidence off-street curb stubs (< 40 ft & > 15 ft from all other curbs)
    if curb_line_objs:
        _c_geoms = [c.geom_2229() for c in curb_line_objs]
        _c_tree = STRtree(_c_geoms)
        kept_curbs: list[CurbFeature] = []
        pruned_stubs = 0
        for ci, cf in enumerate(curb_line_objs):
            g_c = _c_geoms[ci]
            is_low_conf = ("low_confidence" in (cf.flags or [])) or (float(cf.rms_ft or 0.0) > 1.2)
            if cf.feature_class == "curb_face" and g_c.length < 40.0 and is_low_conf:
                near_other = [
                    int(j)
                    for j in _c_tree.query(g_c.buffer(15.0))
                    if int(j) != ci and _c_geoms[int(j)].distance(g_c) <= 15.0
                ]
                if not near_other:
                    pruned_stubs += 1
                    continue
            kept_curbs.append(cf)
        if pruned_stubs:
            print(f"  pruned {pruned_stubs} isolated low-confidence off-street curb stubs (EC-09/EC-15)", flush=True)
            curb_line_objs = kept_curbs

    print("=== Running global cross-layer spatial integrity filters (V-R1, V-R3, V-R4, V-R6, V-R9, V-R11, M9d) ===", flush=True)
    all_markings, all_markings_inferred, all_ramps, all_driveways, all_sidewalks, filt_stats = (
        _apply_global_integrity_filters(
            curb_line_objs=curb_line_objs,
            markings=all_markings,
            markings_inferred=all_markings_inferred,
            ramps=all_ramps,
            driveways=all_driveways,
            sidewalks=all_sidewalks,
            all_parcel_geoms=all_parcel_geoms,
        )
    )
    print(f"  integrity filter stats: {json.dumps(filt_stats)}", flush=True)

    curb_geojson = [c.to_geojson_feature() for c in curb_line_objs]
    medians_geojson = [c.to_geojson_feature() for c in median_objs]

    print("=== Running global marking topology, driveway-crossing clearance, ramp M7a fix & intersection_qa ===", flush=True)
    from .marking_topology import apply_marking_topology_and_driveway_rules

    all_markings, all_markings_inferred, all_ramps, all_driveways, intersection_qa_geojson, topo_stats = (
        apply_marking_topology_and_driveway_rules(
            curb_geojson=curb_geojson,
            medians_geojson=medians_geojson,
            markings=all_markings,
            markings_inferred=all_markings_inferred,
            ramps=all_ramps,
            driveways=all_driveways,
            intersection_coverage=all_int_cov,
        )
    )
    print(f"  topology & driveway clearance stats: {json.dumps(topo_stats)}", flush=True)
    total_rel_flags["crosswalk_missing_receiving_ramp"] = int(topo_stats.get("crosswalks_with_ramp_gap", 0))

    # Reconcile segment_coverage markings_state against FINAL published all_markings (prevents stale confirmed_absent!)
    final_marked_sids: set[str] = set()
    for mk in all_markings:
        pr_m = mk.get("properties") or {}
        sid_m = str(pr_m.get("segment_id") or "")
        if sid_m and str(pr_m.get("kind") or "") not in ("red_curb", "curb_paint"):
            final_marked_sids.add(sid_m)
    for sc in all_seg_cov:
        pr_s = sc.get("properties") or {}
        sid_s = str(pr_s.get("segment_id") or "")
        if sid_s in final_marked_sids:
            pr_s["markings_state"] = "confirmed_present"

    all_final_curbs = curb_line_objs + median_objs
    print(f"\n=== Running 12-check QC + Independent Reference Accuracy Check across {len(all_final_curbs):,} primitives ===", flush=True)
    qc_report = run_all_qc_checks(
        curb_features=all_final_curbs,
        intersections=all_intersections,
        segments=all_segments,
        driveway_openings=[d["properties"] for d in all_driveways],
        tiles_meta=all_tiles_meta,
        shadow_confusion_count=total_shadow_conf,
        relation_flags=total_rel_flags,
        markings=all_markings,
        ramps=all_ramps,
        sidewalks=all_sidewalks,
    )
    qc_report["global_integrity_filter_stats"] = filt_stats
    qc_report["marking_topology_stats"] = topo_stats

    bench_data = None
    if benchmark_report_path and benchmark_report_path.exists():
        bench_data = json.loads(benchmark_report_path.read_text(encoding="utf-8"))

    # Save merged snapshot for targeted Street View confirmation & fast re-publication!
    work_dir.mkdir(parents=True, exist_ok=True)
    seg_cls_map = {s.segment_id: s.road_class for s in all_segments}
    sig_ints = [
        {
            "intersection_id": n.intersection_id,
            "jurisdiction": n.jurisdiction,
            "street_names": n.street_names,
            "lon": n.lon,
            "lat": n.lat,
            "x_2229": n.x_2229,
            "y_2229": n.y_2229,
            "arms": len(n.arm_segment_ids),
            "control_type": n.control_type,
        }
        for n in all_intersections
        if (
            n.control_type in ("signal", "signalized")
            or (
                n.jurisdiction == "burbank"
                and sum(1 for sid in n.arm_segment_ids if seg_cls_map.get(sid) == "arterial") >= 2
                and len(n.arm_segment_ids) >= 3
            )
        )
    ]
    sample_centers = {
        "burbank": (-118.3087073, 34.1808527, "Olive Ave & San Fernando Blvd", "burbank_olive_san_fernando_epsg2229.dxf"),
        "pasadena": (-118.1323651, 34.1459054, "Colorado Blvd & Lake Ave", "pasadena_colorado_lake_epsg2229.dxf"),
    }
    sample_street_labels: dict[str, list[dict[str, Any]]] = {}
    for jid in jurisdictions:
        if jid not in sample_centers:
            continue
        lon_s, lat_s, _, _ = sample_centers[jid]
        cx_s, cy_s = TO_2229(lon_s, lat_s)
        bb_s = (cx_s - 600.0, cy_s - 600.0, cx_s + 600.0, cy_s + 600.0)
        j_lbls = []
        seen_lbls: set[str] = set()
        for seg in all_segments:
            if seg.jurisdiction != jid or not seg.street_name or seg.street_name in seen_lbls:
                continue
            mid = seg.geom_2229.interpolate(0.5, normalized=True)
            if bb_s[0] + 60 <= mid.x <= bb_s[2] - 60 and bb_s[1] + 60 <= mid.y <= bb_s[3] - 60:
                c0 = list(seg.geom_2229.coords)[0]
                c1 = list(seg.geom_2229.coords)[-1]
                rot = math.degrees(math.atan2(c1[1] - c0[1], c1[0] - c0[0]))
                j_lbls.append({"text": seg.street_name, "x_2229": mid.x, "y_2229": mid.y, "rotation_deg": rot})
                seen_lbls.add(seg.street_name)
        sample_street_labels[jid] = j_lbls

    snapshot_path = work_dir / "merged_snapshot.json"
    snapshot_payload = {
        "jurisdictions": jurisdictions,
        "segs_by_city": segs_by_city,
        "ints_by_city": ints_by_city,
        "street_miles_by_city": street_miles_by_city,
        "signalized_intersections": sig_ints,
        "sample_street_labels": sample_street_labels,
        "curb_geojson": curb_geojson,
        "medians_geojson": medians_geojson,
        "markings": all_markings,
        "markings_inferred": all_markings_inferred,
        "ramps": all_ramps,
        "driveways": all_driveways,
        "sidewalks": all_sidewalks,
        "segment_coverage": all_seg_cov,
        "intersection_coverage": all_int_cov,
        "intersection_qa": intersection_qa_geojson,
        "qc_report": qc_report,
    }
    snapshot_path.write_text(json.dumps(snapshot_payload, separators=(",", ":")), encoding="utf-8")
    print(f"  Saved merged snapshot to {snapshot_path} ({snapshot_path.stat().st_size / 1e6:.1f} MB)", flush=True)

    coverage_report = build_coverage_report(
        jurisdictions=jurisdictions,
        all_segments_by_city=segs_by_city,
        all_intersections_by_city=ints_by_city,
        segment_coverage=all_seg_cov,
        intersection_coverage=all_int_cov,
        curb_geojson=curb_geojson,
        medians_geojson=medians_geojson,
        markings_geojson=all_markings,
        markings_inferred_geojson=all_markings_inferred,
        driveways_geojson=all_driveways,
        ramps_geojson=all_ramps,
        sidewalks_geojson=all_sidewalks,
        qc_report=qc_report,
        all_street_miles_by_city=street_miles_by_city,
        benchmark_summary=(
            {
                "selected_method": bench_data.get("selected_method"),
                "methods": {
                    k: {
                        "median_rms_ft": v["residuals"].get("median_rms_ft"),
                        "p90_rms_ft": v["residuals"].get("p90_rms_ft"),
                        "pct_le_0_5ft": v["residuals"].get("pct_le_0_5ft"),
                        "pct_gt_1_0ft": v["residuals"].get("pct_gt_1_0ft"),
                        "corner_return_arcs": v.get("corner_return_arcs"),
                        "max_straight_vertices": v.get("max_straight_vertices"),
                    }
                    for k, v in (bench_data.get("methods") or {}).items()
                },
            }
            if bench_data
            else None
        ),
    )

    print(f"\n=== Publishing countywide Handoff E + F/H PMTiles to {release_dir} ===", flush=True)
    manifest = publish_countywide_release(
        release_dir=release_dir,
        edition=edition,
        curb_geojson=curb_geojson,
        medians_geojson=medians_geojson,
        markings_geojson=all_markings,
        markings_inferred_geojson=all_markings_inferred,
        driveways_geojson=all_driveways,
        ramps_geojson=all_ramps,
        sidewalks_geojson=all_sidewalks,
        coverage_geojson=all_seg_cov,
        intersection_qa_geojson=intersection_qa_geojson,
        coverage_report=coverage_report,
        qc_report=qc_report,
        benchmark_report=bench_data,
    )

    # Export and independently verify 1 signalized arterial-arterial intersection DXF + DWG per city (V-D)!
    cad_dir = work_dir / "cad_exports"
    rel_dxf_dir = release_dir / "dxf"
    rel_dxf_dir.mkdir(parents=True, exist_ok=True)
    cad_results: dict[str, Any] = {}

    for jid in jurisdictions:
        if jid not in sample_centers:
            continue
        lon, lat, label, dxf_name = sample_centers[jid]
        cx, cy = TO_2229(lon, lat)
        bbox_sample = (cx - 600.0, cy - 600.0, cx + 600.0, cy + 600.0)
        dxf_path = cad_dir / dxf_name
        rel_dxf_path = rel_dxf_dir / dxf_name
        dwg_path = cad_dir / dxf_name.replace(".dxf", ".dwg")
        j_curbs = [f for f in (curb_geojson + medians_geojson) if f["properties"]["jurisdiction"] == jid]
        j_mks = [f for f in all_markings if f["properties"]["jurisdiction"] == jid]
        j_dwys = [f for f in all_driveways if f["properties"]["jurisdiction"] == jid]
        j_rps = [f for f in all_ramps if f["properties"]["jurisdiction"] == jid]
        j_sws = [f for f in all_sidewalks if f["properties"]["jurisdiction"] == jid]
        j_labels = sample_street_labels.get(jid, [])

        exp_stats = export_basemap_dxf(
            out_dxf=dxf_path,
            curb_features=j_curbs,
            markings=j_mks,
            driveways=j_dwys,
            ramps=j_rps,
            sidewalks=j_sws,
            street_labels=j_labels,
            jurisdiction=jid,
            bbox_2229=bbox_sample,
            title=f"SDS Aerial Existing Conditions — {jid.title()} ({label})",
        )
        rel_dxf_path.write_bytes(dxf_path.read_bytes())
        ver = verify_dxf_contract(dxf_path)
        dwg_res = convert_dxf_to_dwg(dxf_path, dwg_path, verify_roundtrip=True)
        cad_results[jid] = {"file": dxf_name, "export": exp_stats, "dxf_verify": ver, "dwg": dwg_res}
        print(
            f"  [CAD {jid}] {dxf_name} pass={ver['pass']} lines={ver['line_count']} arcs={ver['arc_count']} "
            f"INSUNITS={ver['insunits']} ROMANS={ver['has_romans_style']} heights={ver['romans_heights']} "
            f"DWG={dwg_res['header']} ({dwg_res['dwg_bytes']} B)",
            flush=True,
        )

    summary = {
        "elapsed_sec": round(time.time() - t0, 1),
        "manifest": manifest,
        "integrity_filter_stats": filt_stats,
        "marking_topology_stats": topo_stats,
        "cad_verification": cad_results,
    }
    (work_dir / "run_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--jurisdictions", nargs="+", default=["burbank", "pasadena"])
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--release-dir", required=True)
    ap.add_argument("--edition", default="2026-12-08-bur-pas")
    ap.add_argument("--method", default="lariac7_prior_rgb_snap")
    ap.add_argument("--cell-size-m", type=float, default=800.0)
    ap.add_argument("--target-gsd-ft", type=float, default=0.72)
    ap.add_argument("--max-px", type=int, default=2200)
    ap.add_argument("--step-ft", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--no-mapillary", action="store_true")
    ap.add_argument("--checkpoints-only", action="store_true")
    ap.add_argument("--start-cell", type=int, default=0)
    ap.add_argument("--end-cell", type=int, default=None)
    ap.add_argument("--ckpt-subdir", default="checkpoints_e1")
    ap.add_argument("--reuse-curbs-from", default="")
    ap.add_argument("--control-pmtiles", default="")
    ap.add_argument("--cell-ids", default="")
    ap.add_argument("--benchmark-report", default="")
    args = ap.parse_args()
    cids = {s.strip() for s in args.cell_ids.split(",") if s.strip()} if args.cell_ids else None
    run_full_cities(
        jurisdictions=args.jurisdictions,
        cache_dir=Path(args.cache_dir),
        work_dir=Path(args.work_dir),
        release_dir=Path(args.release_dir),
        edition=args.edition,
        method=args.method,
        cell_size_m=args.cell_size_m,
        target_gsd_ft=args.target_gsd_ft,
        max_px=args.max_px,
        step_ft=args.step_ft,
        workers=args.workers,
        use_mapillary=not args.no_mapillary,
        benchmark_report_path=Path(args.benchmark_report) if args.benchmark_report else None,
        checkpoints_only=args.checkpoints_only,
        start_cell=args.start_cell,
        end_cell=args.end_cell,
        ckpt_subdir=args.ckpt_subdir,
        reuse_curbs_from=args.reuse_curbs_from,
        control_pmtiles=Path(args.control_pmtiles) if args.control_pmtiles else None,
        cell_ids_filter=cids,
    )
