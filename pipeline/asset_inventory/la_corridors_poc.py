"""Full-corridor real Los Angeles Asset Inventory Proof of Concept for:
  1. Sunset Blvd (Pacific Coast Hwy to Figueroa St / Cesar Chavez Ave — ~25.0 mi)
  2. Westwood Blvd (National Blvd to Le Conte Ave / UCLA — ~3.5 mi)
  3. Cesar Chavez Ave (Figueroa St / Sunset Blvd through Chinatown & Boyle Heights to Indiana St — ~5.0 mi)

Extracts real published LA BOE, NavigateLA, LADOT, LA County, and OSM vector tiles from
https://streetdesignstudio.github.io/streetdesign-map-data/ (2026-11-30 snapshot),
and runs the FULL LADOT CAD Standards overhaul (Feb 2005 Plates 8–16) across 100% of every
block and intersection along all three corridors:
  - Back of sidewalk (E-PL, Yellow ACI 2): closes corners behind curb returns with zero gaps.
  - Driveways (E-CURB, White ACI 7): rebuilt straight at 90 degrees between curb and back of sidewalk.
  - Curb ramps (E-CURB, White ACI 7): snapped directly onto the curb line (0.0 ft gap) in LADOT style.
  - All radii, widths, depths, and coordinates rounded globally to 0.5 or 0.0 ft.
"""
from __future__ import annotations

import json
import math
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .cli import run_pipeline
from .export import export_blocklab_transfer, export_dxf
from .geo import (
    angle_diff_deg,
    bearing_deg,
    dist_ft,
    epsg2229_to_wgs84,
    point_to_segment_projection,
    round_half,
    wgs84_to_epsg2229,
)
from .pmtiles_reader import RemotePMTiles, lonlat_to_tile
from .topology_audit import audit_geojson

ROOT = Path(__file__).resolve().parent.parent.parent
MAP_DATA_BASE = "https://streetdesignstudio.github.io/streetdesign-map-data"

CORRIDORS: list[dict[str, Any]] = [
    {
        "slug": "sunset-blvd",
        "name": "Sunset Blvd",
        "limits": "Pacific Coast Hwy to Figueroa St (City of Los Angeles)",
        "sort_axis": "lon",
        "name_tokens": ("sunset blvd",),
        "exclude_tokens": ("sunset plaza", "sunset crest", "sunset vale", "sunset ridge", "sunset heights", "old sunset"),
        "bbox": (-118.556, 34.036, -118.237, 34.104),
        "focus_name": "Sunset Blvd & Silver Lake Blvd (Silver Lake)",
        "focus_center": (-118.2735, 34.0872),
        "ribbon_half_width_ft": 175.0,
    },
    {
        "slug": "westwood-blvd",
        "name": "Westwood Blvd",
        "limits": "National Blvd to Le Conte Ave / UCLA (West Los Angeles)",
        "sort_axis": "lat",
        "name_tokens": ("westwood blvd",),
        "exclude_tokens": ("westwood plz", "westwood park", "westwood ter"),
        "bbox": (-118.450, 34.027, -118.423, 34.066),
        "focus_name": "Westwood Blvd & Santa Monica Blvd (Westwood)",
        "focus_center": (-118.4408, 34.0485),
        "ribbon_half_width_ft": 175.0,
    },
    {
        "slug": "cesar-chavez-ave",
        "name": "Cesar Chavez Ave",
        "limits": "Figueroa St / Sunset Blvd through Chinatown & Boyle Heights to Indiana St",
        "sort_axis": "lon",
        "name_tokens": ("cesar e chavez ave", "cesar chavez ave"),
        "exclude_tokens": ("chavez ravine",),
        "bbox": (-118.248, 34.040, -118.188, 34.064),
        "focus_name": "Cesar Chavez Ave & Soto St (Boyle Heights)",
        "focus_center": (-118.2116, 34.0468),
        "ribbon_half_width_ft": 175.0,
    },
]


def _tiles_in_bbox(bbox: tuple[float, float, float, float], z: int) -> list[tuple[int, int]]:
    min_lon, min_lat, max_lon, max_lat = bbox
    x0, y1 = lonlat_to_tile(min_lon, min_lat, z)
    x1, y0 = lonlat_to_tile(max_lon, max_lat, z)
    return [(x, y) for x in range(min(x0, x1), max(x0, x1) + 1) for y in range(min(y0, y1), max(y0, y1) + 1)]


def _feature_coords_flat(geom: dict[str, Any]) -> list[list[float]]:
    gt = geom.get("type")
    c = geom.get("coordinates")
    if not c:
        return []
    if gt == "Point":
        return [c]
    if gt in ("MultiPoint", "LineString"):
        return list(c)
    if gt in ("MultiLineString", "Polygon"):
        return [pt for part in c for pt in part]
    if gt == "MultiPolygon":
        return [pt for poly in c for ring in poly for pt in ring]
    return []


def _feature_centroid_xy(geom: dict[str, Any]) -> tuple[float, float] | None:
    pts = _feature_coords_flat(geom)
    if not pts:
        return None
    xys = [wgs84_to_epsg2229(p[0], p[1]) for p in pts]
    return (sum(p[0] for p in xys) / len(xys), sum(p[1] for p in xys) / len(xys))


def _min_dist_to_segments_grid(
    pt: tuple[float, float],
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    cell_ft: float = 300.0,
) -> float:
    gx, gy = int(math.floor(pt[0] / cell_ft)), int(math.floor(pt[1] / cell_ft))
    best = 1e9
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for a, b in grid.get((gx + dx, gy + dy), ()):
                _, d, _ = point_to_segment_projection(pt, a, b)
                if d < best:
                    best = d
    return best


def _build_segment_grid(
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
    cell_ft: float = 300.0,
) -> dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]]:
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]] = {}
    for a, b in segments:
        x0 = int(math.floor(min(a[0], b[0]) / cell_ft))
        x1 = int(math.floor(max(a[0], b[0]) / cell_ft))
        y0 = int(math.floor(min(a[1], b[1]) / cell_ft))
        y1 = int(math.floor(max(a[1], b[1]) / cell_ft))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                grid.setdefault((gx, gy), []).append((a, b))
    return grid


def _fetch_tiles_parallel(pm: RemotePMTiles, z: int, tiles: list[tuple[int, int]], layer_name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def worker(xy: tuple[int, int]) -> list[dict[str, Any]]:
        try:
            data = pm.get_tile(z, xy[0], xy[1])
            return data.get(layer_name, [])
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        for batch in pool.map(worker, tiles):
            out.extend(batch)
    return out


def _matches_corridor_name(full_name: str, cfg: dict[str, Any]) -> bool:
    low = full_name.strip().lower()
    if any(ex in low for ex in cfg["exclude_tokens"]):
        return False
    return any(tok in low for tok in cfg["name_tokens"])


def _extract_corridor_centerlines(
    cfg: dict[str, Any],
    cl_north: RemotePMTiles,
    cl_south: RemotePMTiles,
) -> tuple[
    list[dict[str, Any]],
    list[tuple[tuple[float, float], tuple[float, float]]],
    float,
    list[tuple[tuple[float, float], tuple[float, float]]],
]:
    tiles = _tiles_in_bbox(cfg["bbox"], 14)
    raw: list[dict[str, Any]] = []
    if cfg["bbox"][3] >= 34.085:
        raw.extend(_fetch_tiles_parallel(cl_north, 14, tiles, "county_street_centerlines"))
    if cfg["bbox"][1] <= 34.095:
        raw.extend(_fetch_tiles_parallel(cl_south, 14, tiles, "county_street_centerlines"))

    seen: set[str] = set()
    matched: list[dict[str, Any]] = []
    segs_xy: list[tuple[tuple[float, float], tuple[float, float]]] = []
    total_len_ft = 0.0

    for f in raw:
        props = f.get("properties") or {}
        fname = str(props.get("FullName") or "")
        if not _matches_corridor_name(fname, cfg):
            continue
        fid = str(props.get("id") or props.get("OBJECTID") or "")
        if fid and fid in seen:
            continue
        if fid:
            seen.add(fid)
        g = f.get("geometry") or {}
        if g.get("type") == "LineString" and len(g.get("coordinates", [])) >= 2:
            pts_xy = [wgs84_to_epsg2229(c[0], c[1]) for c in g["coordinates"]]
            for i in range(len(pts_xy) - 1):
                d = dist_ft(pts_xy[i], pts_xy[i + 1])
                if d > 0.5:
                    segs_xy.append((pts_xy[i], pts_xy[i + 1]))
                    total_len_ft += d
            matched.append(f)
        elif g.get("type") == "MultiLineString":
            for part in g.get("coordinates", []):
                if len(part) >= 2:
                    pts_xy = [wgs84_to_epsg2229(c[0], c[1]) for c in part]
                    for i in range(len(pts_xy) - 1):
                        d = dist_ft(pts_xy[i], pts_xy[i + 1])
                        if d > 0.5:
                            segs_xy.append((pts_xy[i], pts_xy[i + 1]))
                            total_len_ft += d
            matched.append(f)

    # Also retain EVERY intersecting cross-street centerline segment within 320 ft of the corridor
    # along with its LA County CAMS street name & functional Type so every leg knows its real class!
    corridor_grid = _build_segment_grid(segs_xy, cell_ft=300.0)
    all_local_cl_segs_xy: list[tuple[tuple[float, float], tuple[float, float]]] = []
    all_local_cl_meta: list[tuple[tuple[float, float], tuple[float, float], str, str]] = []
    seen_all_segs: set[tuple[int, int, int, int]] = set()

    for f in raw:
        props = f.get("properties") or {}
        fname = str(props.get("FullName") or "").strip()
        ctype = str(props.get("Type") or "").strip()
        g = f.get("geometry") or {}
        parts = (
            [g["coordinates"]]
            if g.get("type") == "LineString"
            else (g.get("coordinates") or [] if g.get("type") == "MultiLineString" else [])
        )
        for part in parts:
            if len(part) < 2:
                continue
            pts_xy = [wgs84_to_epsg2229(c[0], c[1]) for c in part]
            for i in range(len(pts_xy) - 1):
                a, b = pts_xy[i], pts_xy[i + 1]
                if dist_ft(a, b) < 1.0:
                    continue
                mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
                if (
                    _min_dist_to_segments_grid(mid, corridor_grid) <= 320.0
                    or _min_dist_to_segments_grid(a, corridor_grid) <= 320.0
                    or _min_dist_to_segments_grid(b, corridor_grid) <= 320.0
                ):
                    p0 = (int(round(a[0] * 0.5)), int(round(a[1] * 0.5)))
                    p1 = (int(round(b[0] * 0.5)), int(round(b[1] * 0.5)))
                    skey = (p0[0], p0[1], p1[0], p1[1]) if p0 <= p1 else (p1[0], p1[1], p0[0], p0[1])
                    if skey not in seen_all_segs:
                        seen_all_segs.add(skey)
                        all_local_cl_segs_xy.append((a, b))
                        all_local_cl_meta.append((a, b, fname, ctype))

    return matched, segs_xy, total_len_ft, all_local_cl_segs_xy, all_local_cl_meta


def _build_point_grid(items: list[tuple[tuple[float, float], Any]], cell_ft: float = 250.0) -> dict[tuple[int, int], list[tuple[tuple[float, float], Any]]]:
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], Any]]] = {}
    for xy, obj in items:
        k = (int(math.floor(xy[0] / cell_ft)), int(math.floor(xy[1] / cell_ft)))
        grid.setdefault(k, []).append((xy, obj))
    return grid


def _query_point_grid(
    center_xy: tuple[float, float],
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], Any]]],
    radius_ft: float,
    cell_ft: float = 250.0,
) -> list[tuple[tuple[float, float], Any]]:
    gx = int(math.floor(center_xy[0] / cell_ft))
    gy = int(math.floor(center_xy[1] / cell_ft))
    span = max(1, int(math.ceil(radius_ft / cell_ft)))
    out: list[tuple[tuple[float, float], Any]] = []
    for dx in range(-span, span + 1):
        for dy in range(-span, span + 1):
            for xy, obj in grid.get((gx + dx, gy + dy), ()):
                if dist_ft(center_xy, xy) <= radius_ft:
                    out.append((xy, obj))
    return out


def _query_seg_grid_radius(
    center_xy: tuple[float, float],
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    radius_ft: float,
    cell_ft: float = 300.0,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    gx = int(math.floor(center_xy[0] / cell_ft))
    gy = int(math.floor(center_xy[1] / cell_ft))
    span = max(1, int(math.ceil(radius_ft / cell_ft)))
    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    seen_ids: set[int] = set()
    for dx in range(-span, span + 1):
        for dy in range(-span, span + 1):
            for seg in grid.get((gx + dx, gy + dy), ()):
                sid = id(seg)
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                if min(dist_ft(center_xy, seg[0]), dist_ft(center_xy, seg[1])) <= radius_ft:
                    out.append(seg)
    return out


def _dedup_aerial_markings(markings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse overlapping aerial striping emitted by closely spaced offset intersections."""
    if len(markings) < 2:
        return markings
    parsed: list[tuple[float, str, tuple[float, float], tuple[float, float], float, dict[str, Any]]] = []
    for f in markings:
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        p0 = wgs84_to_epsg2229(coords[0][0], coords[0][1])
        p1 = wgs84_to_epsg2229(coords[-1][0], coords[-1][1])
        L = dist_ft(p0, p1)
        if L < 4.0:
            continue
        pat = str((f.get("properties") or {}).get("pattern") or "")
        hdg = bearing_deg(p0, p1) % 180.0
        parsed.append((L, pat, p0, p1, hdg, f))

    # Keep longer markings first (and higher-coverage stop bars first)
    parsed.sort(key=lambda x: -(x[0] + 20.0 * float((x[5].get("properties") or {}).get("coverage") or 0.0)))
    kept: list[tuple[str, tuple[float, float], tuple[float, float], float, dict[str, Any]]] = []
    for L, pat, p0, p1, hdg, f in parsed:
        mid = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
        dup = False
        rad = math.radians(hdg)
        ux, uy = math.sin(rad), math.cos(rad)
        nx, ny = math.cos(rad), -math.sin(rad)
        s0 = p0[0] * ux + p0[1] * uy
        s1 = p1[0] * ux + p1[1] * uy
        if s1 < s0:
            s0, s1 = s1, s0
        for kpat, kp0, kp1, khdg, _kf in kept:
            kmid = (0.5 * (kp0[0] + kp1[0]), 0.5 * (kp0[1] + kp1[1]))
            if pat == "stop_bar" and kpat == "stop_bar":
                if dist_ft(mid, kmid) <= 16.0:
                    dup = True
                    break
                continue
            if pat != kpat and not ({pat, kpat} <= {"solid", "broken"}):
                continue
            if angle_diff_deg(hdg, khdg, undirected=True) > 15.0:
                continue
            lat_sep = abs((mid[0] - kmid[0]) * nx + (mid[1] - kmid[1]) * ny)
            if lat_sep > 3.5:
                continue
            ks0 = kp0[0] * ux + kp0[1] * uy
            ks1 = kp1[0] * ux + kp1[1] * uy
            if ks1 < ks0:
                ks0, ks1 = ks1, ks0
            ov = min(s1, ks1) - max(s0, ks0)
            if ov >= 0.45 * min(s1 - s0, ks1 - ks0):
                dup = True
                break
        if not dup:
            kept.append((pat, p0, p1, hdg, f))
    return [x[4] for x in kept]



def _corridor_tiles_from_centerlines(centerline_feats: list[dict[str, Any]], z: int, pad_deg: float = 0.00065) -> list[tuple[int, int]]:
    """Collect every tile touched by the centerline plus a small ~200 ft buffer so
    intersection corners near tile edges are never clipped."""
    tset: set[tuple[int, int]] = set()
    offsets = ((0.0, 0.0), (pad_deg, 0.0), (-pad_deg, 0.0), (0.0, pad_deg), (0.0, -pad_deg))
    for f in centerline_feats:
        for lon, lat in _feature_coords_flat(f["geometry"]):
            for dlon, dlat in offsets:
                tset.add(lonlat_to_tile(lon + dlon, lat + dlat, z))
    return sorted(tset)


def _min_feature_dist_to_grid(
    geom: dict[str, Any],
    seg_grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
) -> tuple[float, tuple[float, float] | None]:
    pts = _feature_coords_flat(geom)
    if not pts:
        return 1e9, None
    step = max(1, len(pts) // 24)
    best_d = 1e9
    best_xy: tuple[float, float] | None = None
    for i in range(0, len(pts), step):
        xy = wgs84_to_epsg2229(pts[i][0], pts[i][1])
        d = _min_dist_to_segments_grid(xy, seg_grid)
        if d < best_d:
            best_d = d
            best_xy = xy
    if len(pts) > 1:
        xy = wgs84_to_epsg2229(pts[-1][0], pts[-1][1])
        d = _min_dist_to_segments_grid(xy, seg_grid)
        if d < best_d:
            best_d = d
            best_xy = xy
    return best_d, best_xy


def _dedup_by_key_and_corridor(
    feats: list[dict[str, Any]],
    seg_grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    *,
    max_dist_ft: float,
    key_fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for f in feats:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        d_min, near_xy = _min_feature_dist_to_grid(geom, seg_grid)
        if near_xy is None or d_min > max_dist_ft:
            continue
        key = ""
        for kf in key_fields:
            if props.get(kf) not in (None, ""):
                key = f"{kf}:{props[kf]}"
                break
        if not key:
            key = f"xy:{int(round(near_xy[0] / 3.0))}_{int(round(near_xy[1] / 3.0))}"
        if key in seen:
            continue
        seen.add(key)
        kept.append(f)
    return kept


def _clip_polyline_to_ribbon(
    coords: list[list[float]],
    seg_grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    max_dist_ft: float,
) -> list[list[tuple[float, float]]]:
    """Keep contiguous XY runs whose vertices/midpoints lie within max_dist_ft of the corridor centerline.
    Preserves all corridor blocks and cross-street corners up to max_dist_ft while discarding unrelated
    side-street blocks far from the corridor."""
    if len(coords) < 2:
        return []
    xys = [wgs84_to_epsg2229(c[0], c[1]) for c in coords]
    runs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for i in range(len(xys) - 1):
        a, b = xys[i], xys[i + 1]
        mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        keep = (
            _min_dist_to_segments_grid(mid, seg_grid) <= max_dist_ft
            or _min_dist_to_segments_grid(a, seg_grid) <= max_dist_ft
            or _min_dist_to_segments_grid(b, seg_grid) <= max_dist_ft
        )
        if keep:
            if not cur:
                cur = [a, b]
            else:
                cur.append(b)
        else:
            if len(cur) >= 2:
                runs.append(cur)
            cur = []
    if len(cur) >= 2:
        runs.append(cur)
    return runs


def _stitch_tile_seams(polylines_xy: list[list[tuple[float, float]]], snap_ft: float = 2.0) -> list[list[tuple[float, float]]]:
    """Rejoin collinear polyline fragments that were split across Z16 MVT tile boundaries."""
    if len(polylines_xy) < 2:
        return polylines_xy
    cell = 8.0
    alive = [True] * len(polylines_xy)
    lines = [list(p) for p in polylines_xy]

    # Build endpoint lookup
    ep_grid: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for idx, pts in enumerate(lines):
        if len(pts) < 2:
            alive[idx] = False
            continue
        for end_flag, pt in ((0, pts[0]), (1, pts[-1])):
            k = (int(math.floor(pt[0] / cell)), int(math.floor(pt[1] / cell)))
            ep_grid.setdefault(k, []).append((idx, end_flag))

    for i in range(len(lines)):
        if not alive[i]:
            continue
        merged_any = True
        while merged_any:
            merged_any = False
            pi = lines[i]
            for ei in (1, 0):
                vi = pi[-1] if ei == 1 else pi[0]
                vi_prev = pi[-2] if ei == 1 else pi[1]
                gx, gy = int(math.floor(vi[0] / cell)), int(math.floor(vi[1] / cell))
                best = None
                best_d = snap_ft
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for j, ej in ep_grid.get((gx + dx, gy + dy), ()):
                            if j == i or not alive[j]:
                                continue
                            pj = lines[j]
                            vj = pj[-1] if ej == 1 else pj[0]
                            d = dist_ft(vi, vj)
                            if d <= best_d:
                                vj_prev = pj[-2] if ej == 1 else pj[1]
                                ang = angle_diff_deg(bearing_deg(vi_prev, vi), bearing_deg(vj, vj_prev), undirected=False)
                                if ang <= 22.0:
                                    best_d = d
                                    best = (j, ej)
                if best is not None:
                    j, ej = best
                    pj = lines[j]
                    if ei == 1 and ej == 0:
                        lines[i] = pi + pj[1:]
                    elif ei == 1 and ej == 1:
                        lines[i] = pi + list(reversed(pj[:-1]))
                    elif ei == 0 and ej == 1:
                        lines[i] = pj + pi[1:]
                    else:
                        lines[i] = list(reversed(pj[1:])) + pi
                    alive[j] = False
                    # Re-index updated endpoints of i
                    for end_flag, pt in ((0, lines[i][0]), (1, lines[i][-1])):
                        k = (int(math.floor(pt[0] / cell)), int(math.floor(pt[1] / cell)))
                        ep_grid.setdefault(k, []).append((i, end_flag))
                    merged_any = True
                    break

    return [lines[i] for i in range(len(lines)) if alive[i] and len(lines[i]) >= 2]


def _ribbon_linestrings(
    feats: list[dict[str, Any]],
    seg_grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    max_dist_ft: float,
    extra_props: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Clip raw MVT curb/sidewalk features from ALL Z16 tiles to the corridor ribbon,
    remove exact MVT tile-buffer duplicate segments, and stitch Z16 tile seams seamlessly."""
    raw_runs: list[list[tuple[float, float]]] = []
    seen_segs: set[tuple[int, int, int, int]] = set()

    def _collect(coords: list[list[float]]) -> None:
        for run in _clip_polyline_to_ribbon(coords, seg_grid, max_dist_ft):
            deduped: list[tuple[float, float]] = []
            for i in range(len(run) - 1):
                a, b = run[i], run[i + 1]
                if dist_ft(a, b) < 0.25:
                    continue
                # Quantized undirected segment key to drop only exact MVT tile-buffer overlap
                p0 = (int(round(a[0] * 0.5)), int(round(a[1] * 0.5)))
                p1 = (int(round(b[0] * 0.5)), int(round(b[1] * 0.5)))
                skey = (p0[0], p0[1], p1[0], p1[1]) if p0 <= p1 else (p1[0], p1[1], p0[0], p0[1])
                if skey in seen_segs:
                    if len(deduped) >= 2:
                        raw_runs.append(deduped)
                    deduped = []
                    continue
                seen_segs.add(skey)
                if not deduped:
                    deduped = [a, b]
                elif dist_ft(deduped[-1], a) <= 0.3:
                    deduped.append(b)
                else:
                    if len(deduped) >= 2:
                        raw_runs.append(deduped)
                    deduped = [a, b]
            if len(deduped) >= 2:
                raw_runs.append(deduped)

    for f in feats:
        g = f.get("geometry") or {}
        if g.get("type") == "LineString":
            _collect(g["coordinates"])
        elif g.get("type") == "MultiLineString":
            for part in g.get("coordinates", []):
                _collect(part)

    stitched = _stitch_tile_seams(raw_runs, snap_ft=2.5)
    out: list[dict[str, Any]] = []
    for idx, pts_xy in enumerate(stitched):
        ll = [[round(lon, 6), round(lat, 6)] for lon, lat in (epsg2229_to_wgs84(x, y) for x, y in pts_xy)]
        props = dict(extra_props or {})
        out.append({
            "type": "Feature",
            "id": f"seg-{idx}",
            "properties": props,
            "geometry": {"type": "LineString", "coordinates": ll},
        })
    return out


def _dedup_driveways_complete(
    feats: list[dict[str, Any]],
    seg_grid: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float]]]],
    max_dist_ft: float = 115.0,
) -> list[dict[str, Any]]:
    """Deduplicate MVT driveway_sides by feature_id, keeping the most complete tile copy
    (largest vertex count / span) so tile-edge copies are never truncated."""
    best_by_key: dict[str, tuple[int, dict[str, Any]]] = {}
    for f in feats:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        pts = _feature_coords_flat(geom)
        if len(pts) < 2:
            continue
        d_min, near_xy = _min_feature_dist_to_grid(geom, seg_grid)
        if near_xy is None or d_min > max_dist_ft:
            continue
        fid = str(props.get("feature_id") or props.get("id") or "")
        if not fid:
            fid = f"xy:{int(round(near_xy[0] / 4.0))}_{int(round(near_xy[1] / 4.0))}"
        score = len(pts)
        prev = best_by_key.get(fid)
        if prev is None or score > prev[0]:
            best_by_key[fid] = (score, f)
    return [v[1] for v in best_by_key.values()]


def _driveways_as_center_features(dwy_feats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert raw LA BOE driveway_sides pairs into clean driveway seed records with exact centroid
    and measured opening width so _recreate_driveways() rebuilds every driveway at 90 degrees."""
    out: list[dict[str, Any]] = []
    for idx, f in enumerate(dwy_feats):
        pts = _feature_coords_flat(f["geometry"])
        if len(pts) < 2:
            continue
        xys = [wgs84_to_epsg2229(p[0], p[1]) for p in pts]
        cx = sum(p[0] for p in xys) / len(xys)
        cy = sum(p[1] for p in xys) / len(xys)
        xs = [p[0] for p in xys]
        ys = [p[1] for p in xys]
        # Measure opening width across the 2 wing lines (fallback 16 ft)
        span = max(max(xs) - min(xs), max(ys) - min(ys))
        width_ft = max(10.0, min(32.0, round_half(span if 8.0 <= span <= 40.0 else 16.0)))
        c_lon, c_lat = epsg2229_to_wgs84(cx, cy)
        props = {"subtype": "driveway", "is_driveway": True, "width_ft": width_ft}
        out.append({
            "type": "Feature",
            "id": str((f.get("properties") or {}).get("feature_id") or f"dwy-{idx}"),
            "properties": props,
            "geometry": {"type": "Point", "coordinates": [round(c_lon, 6), round(c_lat, 6)]},
        })
    return out


def _round_geom(geom: dict[str, Any], ndigits: int = 6) -> dict[str, Any]:
    gt = geom["type"]
    c = geom["coordinates"]
    if gt == "Point":
        return {"type": gt, "coordinates": [round(c[0], ndigits), round(c[1], ndigits)]}
    if gt in ("LineString", "MultiPoint"):
        return {"type": gt, "coordinates": [[round(p[0], ndigits), round(p[1], ndigits)] for p in c]}
    if gt in ("MultiLineString", "Polygon"):
        return {"type": gt, "coordinates": [[[round(p[0], ndigits), round(p[1], ndigits)] for p in ring] for ring in c]}
    if gt == "MultiPolygon":
        return {"type": gt, "coordinates": [[[[round(p[0], ndigits), round(p[1], ndigits)] for p in ring] for ring in poly] for poly in c]}
    return geom


def _compact_geojson(geo: dict[str, Any]) -> dict[str, Any]:
    """Round coordinates to 6 decimals (~0.3 ft) and trim duplicate raw geometry blobs inside
    each feature's raw_observations (full raw geometries live in raw-observations.geojson)."""
    feats: list[dict[str, Any]] = []
    for f in geo.get("features", []):
        props = dict(f.get("properties") or {})
        raw_obs = props.get("raw_observations") or []
        props["raw_observations"] = [
            {
                "source_name": o.get("source_name", ""),
                "source_id": o.get("source_id", ""),
                "capture_date": o.get("capture_date", ""),
            }
            for o in raw_obs
        ]
        feats.append({
            "type": "Feature",
            "id": f.get("id"),
            "geometry": _round_geom(f["geometry"], 6),
            "properties": props,
        })
    return {
        "type": "FeatureCollection",
        "title": geo.get("title", ""),
        "schema_version": geo.get("schema_version", "1.0.0"),
        "feature_count": len(feats),
        "features": feats,
    }


def _filter_assets_near_point(assets: list[dict[str, Any]], fx: float, fy: float, radius_ft: float) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for a in assets:
        cx, cy = a["centroid_xy_ft"]
        if abs(cx - fx) <= radius_ft and abs(cy - fy) <= radius_ft:
            kept.append(a)
    return kept


def generate_la_corridors_poc(
    out_root: Path | None = None,
    only_slugs: set[str] | None = None,
) -> dict[str, Any]:
    out_root = out_root or (ROOT / "public/poc")

    # Open published LA PMTiles archives once (HTTP keep-alive Range reader)
    cl_north = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/county_street_centerlines_north.pmtiles")
    cl_south = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/county_street_centerlines_south.pmtiles")
    pm_curb = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/curb_face.pmtiles")
    pm_sw = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/back_sidewalk.pmtiles")
    pm_dwy = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/driveway_sides.pmtiles")
    pm_ramp = RemotePMTiles(f"{MAP_DATA_BASE}/data/basemap/2026-11-30/ramp_inventory.pmtiles")
    pm_sig = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/ladot_signals.pmtiles")
    pm_csig = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/county_signals.pmtiles")
    pm_stop = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/ladot_stop_yield.pmtiles")
    pm_osm = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/osm_control.pmtiles")
    pm_meters = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/ladot_meters.pmtiles")
    pm_walkbike = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/ladot_walkbike.pmtiles")
    pm_adt = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/lacity_adt.pmtiles")
    pm_tmc = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/lacity_tmc.pmtiles")
    pm_speeds = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/lacity_speeds.pmtiles")
    pm_transit = RemotePMTiles(f"{MAP_DATA_BASE}/data/layers/transit_routes.pmtiles")

    index_entries: list[dict[str, Any]] = []

    for cfg in CORRIDORS:
        if only_slugs and cfg["slug"] not in only_slugs:
            existing_qa = out_root / cfg["slug"] / "qa-report.json"
            if existing_qa.exists():
                qa_loaded = json.loads(existing_qa.read_text(encoding="utf-8"))
                index_entries.append({k: v for k, v in qa_loaded.items() if k != "intersections"})
                print(f"Skipping {cfg['name']} (reusing existing {existing_qa.name})")
                continue
        print(f"Extracting & overhauling 100% of {cfg['name']} ...")
        cl_feats, cl_segs_xy, total_len_ft, all_local_cl_segs_xy, all_local_cl_meta = _extract_corridor_centerlines(
            cfg, cl_north, cl_south
        )
        seg_grid = _build_segment_grid(cl_segs_xy, cell_ft=300.0)
        all_cl_grid = _build_segment_grid(all_local_cl_segs_xy, cell_ft=300.0)
        corridor_miles = round_half(total_len_ft / 5280.0)
        ribbon_ft = float(cfg["ribbon_half_width_ft"])

        tiles_z16 = _corridor_tiles_from_centerlines(cl_feats, 16, pad_deg=0.00065)
        tiles_z14 = _corridor_tiles_from_centerlines(cl_feats, 14, pad_deg=0.00065)
        print(
            f"  {cfg['name']}: {len(cl_feats)} centerline segs (~{corridor_miles:.1f} mi), "
            f"{len(all_local_cl_segs_xy)} local main+cross segs, {len(tiles_z16)} Z16 tiles"
        )

        # Pull EVERY real corridor asset + multi-source lane/control prior layer across the full length
        raw_curbs = _fetch_tiles_parallel(pm_curb, 16, tiles_z16, "curb_face")
        raw_sw = _fetch_tiles_parallel(pm_sw, 16, tiles_z16, "back_sidewalk")
        raw_dwy = _fetch_tiles_parallel(pm_dwy, 16, tiles_z16, "driveway_sides")
        raw_ramps = _fetch_tiles_parallel(pm_ramp, 16, tiles_z16, "ramp_inventory")
        raw_sigs = _fetch_tiles_parallel(pm_sig, min(14, pm_sig.max_zoom), tiles_z14, "ladot_signals")
        raw_csigs = _fetch_tiles_parallel(pm_csig, min(14, pm_csig.max_zoom), tiles_z14, "county_signals")
        raw_stops = _fetch_tiles_parallel(pm_stop, min(14, pm_stop.max_zoom), tiles_z14, "ladot_stop_yield")
        raw_osm = _fetch_tiles_parallel(pm_osm, min(14, pm_osm.max_zoom), tiles_z14, "osm_control")
        raw_meters = _fetch_tiles_parallel(pm_meters, min(14, pm_meters.max_zoom), tiles_z14, "ladot_meters")
        raw_walkbike = _fetch_tiles_parallel(pm_walkbike, min(14, pm_walkbike.max_zoom), tiles_z14, "ladot_walkbike")
        raw_adt = _fetch_tiles_parallel(pm_adt, min(14, pm_adt.max_zoom), tiles_z14, "lacity_adt")
        raw_tmc = _fetch_tiles_parallel(pm_tmc, min(14, pm_tmc.max_zoom), tiles_z14, "lacity_tmc")
        raw_speeds = _fetch_tiles_parallel(pm_speeds, min(14, pm_speeds.max_zoom), tiles_z14, "lacity_speeds")
        raw_transit = _fetch_tiles_parallel(pm_transit, min(14, pm_transit.max_zoom), tiles_z14, "transit_routes")

        # Keep ALL tile pieces of curb_face & back_sidewalk within the corridor ribbon and stitch Z16 seams!
        curb_lines_ribbon = _ribbon_linestrings(raw_curbs, seg_grid, ribbon_ft)
        sw_lines_ribbon = _ribbon_linestrings(raw_sw, seg_grid, ribbon_ft, {"presence_state": "present"})
        dwy_raw = _dedup_driveways_complete(raw_dwy, seg_grid, max_dist_ft=115.0)
        dwy_clean_in = _driveways_as_center_features(dwy_raw)

        ramps_all = _dedup_by_key_and_corridor(raw_ramps, seg_grid, max_dist_ft=110.0, key_fields=("asset_id", "src_oid", "id"))
        ramps_present = [r for r in ramps_all if str((r.get("properties") or {}).get("has_ramp", "Yes")).lower() != "no"]
        ramps_missing = [r for r in ramps_all if str((r.get("properties") or {}).get("has_ramp", "Yes")).lower() == "no"]
        signals_ladot = _dedup_by_key_and_corridor(raw_sigs, seg_grid, max_dist_ft=120.0, key_fields=("sid", "src_id", "id"))
        signals_county = _dedup_by_key_and_corridor(raw_csigs, seg_grid, max_dist_ft=120.0, key_fields=("id", "src_id"))
        stops = _dedup_by_key_and_corridor(raw_stops, seg_grid, max_dist_ft=115.0, key_fields=("oid", "src_id", "id"))
        osm_ctrl = _dedup_by_key_and_corridor(raw_osm, seg_grid, max_dist_ft=110.0, key_fields=("id",))
        meters_corr = _dedup_by_key_and_corridor(raw_meters, seg_grid, max_dist_ft=120.0, key_fields=("space", "src_id", "id"))
        walkbike_corr = _dedup_by_key_and_corridor(raw_walkbike, seg_grid, max_dist_ft=160.0, key_fields=("src_id", "id"))
        adt_corr = _dedup_by_key_and_corridor(raw_adt, seg_grid, max_dist_ft=180.0, key_fields=("src_id", "id"))
        tmc_corr = _dedup_by_key_and_corridor(raw_tmc, seg_grid, max_dist_ft=180.0, key_fields=("src_id", "id"))
        speeds_corr = _dedup_by_key_and_corridor(raw_speeds, seg_grid, max_dist_ft=180.0, key_fields=("src_id", "id"))
        transit_corr = _dedup_by_key_and_corridor(raw_transit, seg_grid, max_dist_ft=120.0, key_fields=("src_id", "id"))

        ramp_pts_in = [
            {
                "type": "Feature",
                "id": str((r.get("properties") or {}).get("asset_id") or i),
                "properties": {"has_ramp": "Yes", "width_ft": 4.0},
                "geometry": {"type": "Point", "coordinates": [round(_feature_coords_flat(r["geometry"])[0][0], 6), round(_feature_coords_flat(r["geometry"])[0][1], 6)]},
            }
            for i, r in enumerate(ramps_present)
            if _feature_coords_flat(r["geometry"])
        ]

        # Combine LADOT + County traffic signals (deduplicated within 50 ft in reconcile.py / here)
        sig_pts_in: list[dict[str, Any]] = []
        sig_xy_seen: list[tuple[float, float]] = []
        intersections: list[dict[str, Any]] = []

        def _add_signal(s: dict[str, Any], source_label: str, idx: int) -> None:
            pts = _feature_coords_flat(s["geometry"])
            if not pts:
                return
            lon, lat = round(pts[0][0], 6), round(pts[0][1], 6)
            xy = wgs84_to_epsg2229(lon, lat)
            if any(dist_ft(xy, prev) < 60.0 for prev in sig_xy_seen):
                return
            sig_xy_seen.append(xy)
            pr = s.get("properties") or {}
            name = str(pr.get("name") or pr.get("location") or pr.get("intersection") or f"{cfg['name']} Signal #{len(sig_pts_in)+1}").strip()
            sid = str(pr.get("sid") or pr.get("id") or f"{source_label}-{idx}")
            sig_pts_in.append({
                "type": "Feature",
                "id": sid,
                "properties": {"intersection": name, "agency": source_label},
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
            })
            intersections.append({
                "id": sid,
                "name": name,
                "lon": lon,
                "lat": lat,
                "e_ft": round_half(xy[0]),
                "n_ft": round_half(xy[1]),
                "_has_agency_signal": True,
                "_agency_signal_source": source_label,
            })

        for i, s in enumerate(signals_ladot):
            _add_signal(s, "LADOT", i)
        for i, s in enumerate(signals_county):
            _add_signal(s, "LA County", i)

        # Also discover ALL non-signal controlled intersections along the corridor
        # (All-Way Stop, Two-Way Stop, Pedestrian Signal / HAWK, Yield, Roundabout, OSM-only Signal)
        cl_meta_grid = _build_point_grid(
            [((0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])), (a, b, fn, ct)) for a, b, fn, ct in all_local_cl_meta],
            cell_ft=250.0,
        )
        non_sig_clusters: list[tuple[tuple[float, float], list[dict[str, Any]]]] = []
        for f in stops + osm_ctrl:
            pts = _feature_coords_flat(f["geometry"])
            if not pts:
                continue
            xy = wgs84_to_epsg2229(pts[0][0], pts[0][1])
            if _min_dist_to_segments_grid(xy, seg_grid) > 95.0:
                continue
            # Snap each candidate to the corridor centerline FIRST so opposite corners of the same
            # cross street and secondary carriageways of divided boulevards merge into ONE intersection!
            gx, gy = int(math.floor(xy[0] / 300.0)), int(math.floor(xy[1] / 300.0))
            proj_xy, best_d = xy, 1e9
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for a, b in seg_grid.get((gx + dx, gy + dy), ()):
                        proj, d, _ = point_to_segment_projection(xy, a, b)
                        if d < best_d:
                            best_d, proj_xy = d, proj
            if any(dist_ft(proj_xy, sxy) < 140.0 or dist_ft(xy, sxy) < 135.0 for sxy in sig_xy_seen):
                continue
            placed = False
            for idx_c, (c_xy, items) in enumerate(non_sig_clusters):
                if dist_ft(proj_xy, c_xy) <= 85.0:
                    items.append(f)
                    # Update running snapped centroid along the centerline
                    n_it = len(items)
                    non_sig_clusters[idx_c] = (
                        ((c_xy[0] * (n_it - 1) + proj_xy[0]) / n_it, (c_xy[1] * (n_it - 1) + proj_xy[1]) / n_it),
                        items,
                    )
                    placed = True
                    break
            if not placed:
                non_sig_clusters.append((proj_xy, [f]))

        for idx_ns, (c_xy, items) in enumerate(non_sig_clusters):
            # Re-snap cluster centroid cleanly onto nearest corridor centerline segment
            gx, gy = int(math.floor(c_xy[0] / 300.0)), int(math.floor(c_xy[1] / 300.0))
            best_proj, best_d = c_xy, 1e9
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for a, b in seg_grid.get((gx + dx, gy + dy), ()):
                        proj, d, _ = point_to_segment_projection(c_xy, a, b)
                        if d < best_d:
                            best_d, best_proj = d, proj
            cx_e, cy_n = best_proj
            lon, lat = epsg2229_to_wgs84(cx_e, cy_n)
            # Derive readable intersection name from LADOT stop/yield cross street or CAMS centerlines
            cross_name = ""
            for it_f in items:
                pr = it_f.get("properties") or {}
                st = str(pr.get("street") or "").strip()
                cr = str(pr.get("cross") or "").strip()
                for cand in (st, cr):
                    if cand and not _matches_corridor_name(cand, cfg):
                        cross_name = cand.upper()
                        break
                if cross_name:
                    break
            if not cross_name:
                near_cl = _query_point_grid((cx_e, cy_n), cl_meta_grid, radius_ft=160.0, cell_ft=250.0)
                for _mxy, (_a, _b, fn, _ct) in near_cl:
                    if fn and not _matches_corridor_name(fn, cfg):
                        cross_name = fn.upper()
                        break
            inter_name = f"{cfg['name'].upper()} / {cross_name}" if cross_name else f"{cfg['name'].upper()} Control #{idx_ns + 1}"
            intersections.append({
                "id": f"ctrl-{cfg['slug'][:3]}-{idx_ns + 1}",
                "name": inter_name,
                "lon": round(lon, 6),
                "lat": round(lat, 6),
                "e_ft": round_half(cx_e),
                "n_ft": round_half(cy_n),
                "_has_agency_signal": False,
                "_agency_signal_source": "",
            })

        # Sort intersections cleanly along the corridor (W->E or S->N)
        if cfg["sort_axis"] == "lat":
            intersections.sort(key=lambda x: x["lat"])
        else:
            intersections.sort(key=lambda x: x["lon"])

        sign_pts_in: list[dict[str, Any]] = []
        for i, st in enumerate(stops):
            pts = _feature_coords_flat(st["geometry"])
            if not pts:
                continue
            pr = st.get("properties") or {}
            ctrl = str(pr.get("control") or "Stop")
            sign_pts_in.append({
                "type": "Feature",
                "id": str(pr.get("oid") or f"stop-{i}"),
                "properties": {
                    "mutcd_code": "R1-2" if "yield" in ctrl.lower() else "R1-1",
                    "control": ctrl,
                    "faces": pr.get("faces", ""),
                    "street": pr.get("street", ""),
                },
                "geometry": {"type": "Point", "coordinates": [round(pts[0][0], 6), round(pts[0][1], 6)]},
            })
        for i, oc in enumerate(osm_ctrl):
            pts = _feature_coords_flat(oc["geometry"])
            if not pts:
                continue
            pr = oc.get("properties") or {}
            kind = str(pr.get("control") or pr.get("highway") or "").lower()
            if "stop" in kind or "give_way" in kind or "yield" in kind:
                sign_pts_in.append({
                    "type": "Feature",
                    "id": f"osm-{pr.get('id', i)}",
                    "properties": {"mutcd_code": "R1-2" if ("yield" in kind or "give_way" in kind) else "R1-1", "control": kind},
                    "geometry": {"type": "Point", "coordinates": [round(pts[0][0], 6), round(pts[0][1], 6)]},
                })

        # 1. REAL STREET-LEVEL IMAGERY 3D COMPUTER VISION (Mapillary across 100% of corridor)
        from .aerial_cv import extract_aerial_cv_assets
        from .mapillary_cv import fetch_mapillary_corridor_features

        mly_res = fetch_mapillary_corridor_features(tiles_z14, seg_grid, max_dist_ft=65.0)
        mly_cv_feats: list[dict[str, Any]] = []
        if mly_res.get("available"):
            for src in mly_res.get("sources", []):
                atype = src["asset_type"]
                for f in src["geojson"]["features"]:
                    nf = dict(f)
                    pr = dict(nf.get("properties") or {})
                    pr["asset_type"] = atype
                    # Align Mapillary point crosswalks perpendicular to nearest corridor segment
                    if atype == "crosswalk" and nf["geometry"]["type"] == "Point":
                        lon, lat = nf["geometry"]["coordinates"]
                        xy = wgs84_to_epsg2229(lon, lat)
                        gx, gy = int(math.floor(xy[0] / 300.0)), int(math.floor(xy[1] / 300.0))
                        best_seg = None
                        best_d = 1e9
                        for dx in (-1, 0, 1):
                            for dy in (-1, 0, 1):
                                for a, b in seg_grid.get((gx + dx, gy + dy), ()):
                                    _, d, _ = point_to_segment_projection(xy, a, b)
                                    if d < best_d:
                                        best_d, best_seg = d, (a, b)
                        if best_seg is not None:
                            pr["bearing_deg"] = round_half((bearing_deg(best_seg[0], best_seg[1]) + 90.0) % 180.0)
                            pr.setdefault("length_ft", 48.0)
                    nf["properties"] = pr
                    mly_cv_feats.append(nf)
            print(
                f"  {cfg['name']} Mapillary Street-Level CV: {mly_res['photo_count']:,} real photos indexed, "
                f"{mly_res['total_cv_features']:,} 3D CV assets -> {mly_res['feature_counts']}"
            )
        else:
            print(f"  {cfg['name']} Mapillary Street-Level CV skipped: {mly_res.get('reason')}")

        # 2. MULTI-SOURCE WEIGHTED INTERSECTION CONTROL & LANE CONFIGURATION FUSION + ROAD-FRAME Z20 AERIAL CV
        from .aerial_cv import extract_intersection_legs
        from .corridor_priors import (
            CONTROL_SOURCE_WEIGHTS,
            LANE_SOURCE_WEIGHTS,
            build_leg_lane_prior,
            classify_intersection_control,
            fuse_leg_lane_config,
        )

        curb_segs_xy: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for f in curb_lines_ribbon:
            coords = (f.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2:
                continue
            pts_xy = [wgs84_to_epsg2229(c[0], c[1]) for c in coords]
            for i in range(len(pts_xy) - 1):
                if dist_ft(pts_xy[i], pts_xy[i + 1]) >= 0.5:
                    curb_segs_xy.append((pts_xy[i], pts_xy[i + 1]))
        curb_grid_aerial = _build_segment_grid(curb_segs_xy, cell_ft=300.0)

        def _index_feats(flist: list[dict[str, Any]]) -> dict[tuple[int, int], list[tuple[tuple[float, float], Any]]]:
            pts_out: list[tuple[tuple[float, float], Any]] = []
            for f in flist:
                pts = _feature_coords_flat(f.get("geometry") or {})
                if not pts:
                    continue
                mid_pt = pts[len(pts) // 2]
                xy = wgs84_to_epsg2229(mid_pt[0], mid_pt[1])
                rec = dict(f)
                rec["_xy"] = xy
                pts_out.append((xy, rec))
            return _build_point_grid(pts_out, cell_ft=250.0)

        stops_grid = _index_feats(stops)
        osm_grid = _index_feats(osm_ctrl)
        ramps_grid = _index_feats(ramp_pts_in)
        meters_grid = _index_feats(meters_corr)
        walkbike_grid = _index_feats(walkbike_corr)
        adt_grid = _index_feats(adt_corr)
        tmc_grid = _index_feats(tmc_corr)
        speeds_grid = _index_feats(speeds_corr)
        transit_pts: list[tuple[tuple[float, float], Any]] = []
        for tf in transit_corr:
            for lon_t, lat_t in _feature_coords_flat(tf.get("geometry") or {})[::4]:
                transit_pts.append((wgs84_to_epsg2229(lon_t, lat_t), tf))
        transit_grid = _build_point_grid(transit_pts, cell_ft=250.0)

        mly_sig_items: list[tuple[tuple[float, float], Any]] = []
        mly_sign_items: list[tuple[tuple[float, float], Any]] = []
        mly_arrow_items: list[tuple[tuple[float, float], Any]] = []
        for mf in mly_cv_feats:
            pts = _feature_coords_flat(mf.get("geometry") or {})
            if not pts:
                continue
            xy = wgs84_to_epsg2229(pts[0][0], pts[0][1])
            at = str((mf.get("properties") or {}).get("asset_type") or "")
            rec = {"asset_type": at, "properties": mf.get("properties") or {}, "_xy": xy}
            if at in ("traffic_signal_head", "pedestrian_signal_equipment", "traffic_signal_cabinet"):
                mly_sig_items.append((xy, rec))
            elif at == "mutcd_sign":
                mly_sign_items.append((xy, rec))
            elif at == "pavement_marking" and (mf.get("properties") or {}).get("symbol_type"):
                mly_arrow_items.append((xy, rec))
        mly_sig_grid = _build_point_grid(mly_sig_items, cell_ft=250.0)
        mly_sign_grid = _build_point_grid(mly_sign_items, cell_ft=250.0)
        mly_arrow_grid = _build_point_grid(mly_arrow_items, cell_ft=250.0)

        aerial_targets = list(intersections)
        all_inter_xy = [(float(it["e_ft"]), float(it["n_ft"])) for it in intersections]

        def _parse_int_or_none(v: Any) -> int | None:
            try:
                return int(round(float(v))) if v not in (None, "") else None
            except Exception:
                return None

        def _scan_one_intersection(tgt: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
            c_xy = (float(tgt["e_ft"]), float(tgt["n_ft"]))
            local_cl = _query_seg_grid_radius(c_xy, all_cl_grid, radius_ft=260.0, cell_ft=300.0)
            local_curbs = _query_seg_grid_radius(c_xy, curb_grid_aerial, radius_ft=320.0, cell_ft=300.0)
            neighbors = [xy for xy in all_inter_xy if 40.0 <= dist_ft(c_xy, xy) <= 420.0]

            # Local corridor bearing for major-vs-minor leg discrimination
            near_corr = _query_seg_grid_radius(c_xy, seg_grid, radius_ft=180.0, cell_ft=300.0)
            corr_hdg = None
            if near_corr:
                a0, b0 = min(near_corr, key=lambda s: point_to_segment_projection(c_xy, s[0], s[1])[1])
                corr_hdg = bearing_deg(a0, b0) % 180.0

            legs = extract_intersection_legs(
                c_xy[0],
                c_xy[1],
                local_cl,
                local_curbs,
                neighbor_intersections_xy=neighbors,
                default_s_max_ft=185.0,
            )

            # Attach real LA County CAMS street name & functional Type to each leg
            near_cl_meta = _query_point_grid(c_xy, cl_meta_grid, radius_ft=240.0, cell_ft=250.0)
            for lg in legs:
                probe = (lg["ox"] + lg["ux"] * 65.0, lg["oy"] + lg["uy"] * 65.0)
                best_fn, best_ct, best_score = "", "", 1e9
                for _mxy, (a, b, fn, ct) in near_cl_meta:
                    _, d_p, _ = point_to_segment_projection(probe, a, b)
                    ang_p = angle_diff_deg(lg["hdg"], bearing_deg(a, b), undirected=True)
                    sc = d_p + ang_p * 0.8
                    if d_p <= 38.0 and ang_p <= 28.0 and sc < best_score:
                        best_score, best_fn, best_ct = sc, fn, ct
                lg["street_name"] = best_fn
                lg["street_class"] = best_ct

            # 2A. Weighted Intersection Control Classification (GIS + Mapillary 3D CV)
            near_stops = [obj for _xy, obj in _query_point_grid(c_xy, stops_grid, radius_ft=95.0)]
            near_osm = [obj for _xy, obj in _query_point_grid(c_xy, osm_grid, radius_ft=85.0)]
            near_mly_sigs = [obj for _xy, obj in _query_point_grid(c_xy, mly_sig_grid, radius_ft=75.0)]
            near_mly_signs = [obj for _xy, obj in _query_point_grid(c_xy, mly_sign_grid, radius_ft=95.0)]

            ctrl_info = classify_intersection_control(
                c_xy,
                legs,
                has_agency_signal_gis=bool(tgt.get("_has_agency_signal", False)),
                agency_signal_source=str(tgt.get("_agency_signal_source") or ""),
                ladot_stop_yield_nearby=near_stops,
                osm_controls_nearby=near_osm,
                mapillary_signals_nearby=near_mly_sigs,
                mapillary_signs_nearby=near_mly_signs,
                corridor_bearing_deg=corr_hdg,
            )

            # 2B. Build weighted Per-Leg Lane Configuration Priors from ALL GIS + Street-CV sources
            near_ramps = _query_point_grid(c_xy, ramps_grid, radius_ft=115.0)
            near_meters = _query_point_grid(c_xy, meters_grid, radius_ft=210.0)
            near_wb = _query_point_grid(c_xy, walkbike_grid, radius_ft=260.0)
            near_adt = _query_point_grid(c_xy, adt_grid, radius_ft=320.0)
            near_tmc = _query_point_grid(c_xy, tmc_grid, radius_ft=220.0)
            near_spd = _query_point_grid(c_xy, speeds_grid, radius_ft=320.0)
            near_tr = _query_point_grid(c_xy, transit_grid, radius_ft=190.0)
            near_arrows = _query_point_grid(c_xy, mly_arrow_grid, radius_ft=190.0)
            near_signs_wide = _query_point_grid(c_xy, mly_sign_grid, radius_ft=190.0)

            leg_priors: list[dict[str, Any]] = []
            for idx_l, lg in enumerate(legs):
                ux, uy, rx, ry, ox, oy = lg["ux"], lg["uy"], lg["rx"], lg["ry"], lg["ox"], lg["oy"]
                hw = float(lg["half_w"])
                s_max_l = float(lg.get("s_max_ft", 185.0))
                app_ctrl = ctrl_info["leg_controls"][idx_l] if idx_l < len(ctrl_info["leg_controls"]) else "free_flow"

                # Curb ramps near left & right corners of this leg's crosswalk zone (s=15..85 ft)
                has_rl = has_rr = False
                for rxy, _ in near_ramps:
                    s_r = (rxy[0] - ox) * ux + (rxy[1] - oy) * uy
                    n_r = (rxy[0] - ox) * rx + (rxy[1] - oy) * ry
                    if 12.0 <= s_r <= 88.0:
                        if -(hw + 22.0) <= n_r <= -(hw - 16.0):
                            has_rl = True
                        if (hw - 16.0) <= n_r <= (hw + 22.0):
                            has_rr = True

                # Metered parking on left & right blockfaces along this leg (s=30..s_max)
                m_left = m_right = 0
                for mxy, _ in near_meters:
                    s_m = (mxy[0] - ox) * ux + (mxy[1] - oy) * uy
                    n_m = (mxy[0] - ox) * rx + (mxy[1] - oy) * ry
                    if 25.0 <= s_m <= s_max_l:
                        if -(hw + 18.0) <= n_m <= -(hw - 8.0):
                            m_left += 1
                        elif (hw - 8.0) <= n_m <= (hw + 18.0):
                            m_right += 1

                # Bikeway facility along this street
                wb_fac = ""
                st_low = lg.get("street_name", "").lower()
                for _wxy, wobj in near_wb:
                    pr = wobj.get("properties") or {}
                    fac = str(pr.get("facility") or "")
                    if fac and fac.lower() != "none":
                        if not st_low or st_low.split()[0] in str(pr.get("street") or "").lower():
                            wb_fac = fac
                            break

                # ADT & one-way split hint
                adt_val = None
                one_way_adt = False
                for _axy, aobj in near_adt:
                    pr = aobj.get("properties") or {}
                    if st_low and st_low.split()[0] not in str(pr.get("location") or "").lower():
                        continue
                    adt_val = _parse_int_or_none(pr.get("adt"))
                    v1 = _parse_int_or_none(pr.get("vol_nb_wb")) or 0
                    v2 = _parse_int_or_none(pr.get("vol_sb_eb")) or 0
                    if (v1 > 1000 and v2 == 0) or (v2 > 1000 and v1 == 0):
                        one_way_adt = True
                    break

                # TMC left-turn volume on this approach direction
                tmc_lt = None
                for _txy, tobj in near_tmc:
                    pr = tobj.get("properties") or {}
                    # Approaching traffic travels opposite to outgoing leg hdg
                    app_hdg = (lg["hdg"] + 180.0) % 360.0
                    key_dir = "nb" if (app_hdg >= 315 or app_hdg < 45) else ("eb" if app_hdg < 135 else ("sb" if app_hdg < 225 else "wb"))
                    raw_vol = str(pr.get(key_dir) or "")
                    if "/" in raw_vol:
                        tmc_lt = _parse_int_or_none(raw_vol.split("/")[0])
                        break

                # Posted speed
                spd_val = None
                for _sxy, sobj in near_spd:
                    pr = sobj.get("properties") or {}
                    if st_low and st_low.split()[0] not in str(pr.get("street") or "").lower():
                        continue
                    spd_val = _parse_int_or_none(pr.get("posted"))
                    break

                # Transit route running along this leg
                has_tr = False
                for txy, _ in near_tr:
                    s_t = (txy[0] - ox) * ux + (txy[1] - oy) * uy
                    n_t = abs((txy[0] - ox) * rx + (txy[1] - oy) * ry)
                    if 25.0 <= s_t <= s_max_l and n_t <= hw + 12.0:
                        has_tr = True
                        break

                # Mapillary 3D pavement arrows & signs inside this leg corridor
                leg_arrows: list[str] = []
                for axy, aobj in near_arrows:
                    s_a = (axy[0] - ox) * ux + (axy[1] - oy) * uy
                    n_a = abs((axy[0] - ox) * rx + (axy[1] - oy) * ry)
                    if 20.0 <= s_a <= s_max_l and n_a <= hw + 10.0:
                        leg_arrows.append(str((aobj.get("properties") or {}).get("symbol_type") or ""))

                leg_signs: list[str] = []
                for sxy, sobj in near_signs_wide:
                    s_s = (sxy[0] - ox) * ux + (sxy[1] - oy) * uy
                    n_s = abs((sxy[0] - ox) * rx + (sxy[1] - oy) * ry)
                    if 15.0 <= s_s <= s_max_l and n_s <= hw + 22.0:
                        leg_signs.append(str((sobj.get("properties") or {}).get("mutcd_code") or ""))

                leg_priors.append(
                    build_leg_lane_prior(
                        lg,
                        approach_control=app_ctrl,
                        intersection_control=ctrl_info["control_type"],
                        street_class=lg.get("street_class", ""),
                        street_name=lg.get("street_name", ""),
                        has_ramp_left=has_rl,
                        has_ramp_right=has_rr,
                        metered_left=m_left >= 2,
                        metered_right=m_right >= 2,
                        walkbike_facility=wb_fac,
                        adt_total=adt_val,
                        adt_one_way_hint=one_way_adt,
                        tmc_left_vol=tmc_lt,
                        posted_speed_mph=spd_val,
                        has_transit_route=has_tr,
                        mapillary_arrows=leg_arrows,
                        mapillary_sign_codes=leg_signs,
                    )
                )

            # 2C. Run Prior-Guided Curb-Bounded Road-Frame Z20 Aerial CV
            ares = extract_aerial_cv_assets(
                tgt["lon"],
                tgt["lat"],
                all_centerline_segs_xy=local_cl,
                curb_segs_xy=local_curbs,
                neighbor_intersections_xy=neighbors,
                precomputed_legs=legs,
                leg_priors=leg_priors,
                radius_ft=215.0,
                z=20,
            )

            # 2D. Fuse Prior vs. Aerial Image Reading per leg & update aerial control corroboration
            dets = ares.get("leg_detections") or []
            fused_legs: list[dict[str, Any]] = []
            corrob_hits = 0
            corrob_expected = 0
            for idx_l, pr in enumerate(leg_priors):
                det = dets[idx_l] if idx_l < len(dets) else {"crosswalk": None, "stop_bar": None, "dycl": None, "lane_lines": []}
                fused_legs.append(fuse_leg_lane_config(pr, det))
                if pr["expected_stop_bar_weight"] >= 0.70 or pr["expected_crosswalk_weight"] >= 0.70:
                    corrob_expected += 1
                    if det.get("stop_bar") is not None or det.get("crosswalk") is not None:
                        corrob_hits += 1
            aerial_corrob = round(
                CONTROL_SOURCE_WEIGHTS["aerial_z20_cv"] * (corrob_hits / max(1, corrob_expected)),
                2,
            ) if corrob_expected > 0 else 0.0
            ctrl_info["source_scores"]["aerial_cv_weighted_score"] = aerial_corrob
            return tgt, ares, ctrl_info, fused_legs

        aerial_cw_feats: list[dict[str, Any]] = []
        aerial_mk_feats: list[dict[str, Any]] = []
        aerial_rc_feats: list[dict[str, Any]] = []
        aerial_tiles_total = 0
        aerial_legs_total = 0
        control_type_counter = Counter()
        if aerial_targets:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for tgt, ares, ctrl_info, fused_legs in pool.map(_scan_one_intersection, aerial_targets):
                    tgt["control_type"] = ctrl_info["control_type"]
                    tgt["control_label"] = ctrl_info["control_label"]
                    tgt["standard_ref"] = ctrl_info["standard_ref"]
                    tgt["fused_confidence"] = ctrl_info["fused_confidence"]
                    tgt["source_scores"] = ctrl_info["source_scores"]
                    tgt["discrepancies"] = ctrl_info["discrepancies"]
                    tgt["lane_configurations"] = fused_legs
                    tgt.pop("_has_agency_signal", None)
                    tgt.pop("_agency_signal_source", None)
                    control_type_counter[ctrl_info["control_type"]] += 1

                    if not ares.get("available"):
                        continue
                    aerial_tiles_total += int(ares.get("tiles_loaded", 0))
                    aerial_legs_total += int(ares.get("legs_scanned", 0))
                    for cw in ares.get("crosswalks", []):
                        pr = dict(cw["properties"])
                        pr["asset_type"] = "crosswalk"
                        pr["intersection"] = tgt["name"]
                        aerial_cw_feats.append({"type": "Feature", "id": f"{tgt['id']}-{cw['id']}", "properties": pr, "geometry": cw["geometry"]})
                    for mk in ares.get("markings", []):
                        pr = dict(mk["properties"])
                        pr["asset_type"] = "pavement_marking"
                        pr["intersection"] = tgt["name"]
                        aerial_mk_feats.append({"type": "Feature", "id": f"{tgt['id']}-{mk['id']}", "properties": pr, "geometry": mk["geometry"]})
                    for rc in ares.get("curb_colors", []):
                        pr = dict(rc["properties"])
                        pr["asset_type"] = "curb_color"
                        pr["intersection"] = tgt["name"]
                        aerial_rc_feats.append({"type": "Feature", "id": f"{tgt['id']}-{rc['id']}", "properties": pr, "geometry": rc["geometry"]})

        aerial_mk_feats = _dedup_aerial_markings(aerial_mk_feats)
        aerial_cv_feats = aerial_cw_feats + aerial_mk_feats + aerial_rc_feats
        aerial_counts = Counter({
            "crosswalk": len(aerial_cw_feats),
            "pavement_marking": len(aerial_mk_feats),
            "curb_color": len(aerial_rc_feats),
        })
        print(
            f"  {cfg['name']} Weighted Control + Road-Frame Z20 CV: {len(aerial_targets)}/{len(intersections)} intersections "
            f"({dict(control_type_counter)}, {aerial_legs_total} legs, {aerial_tiles_total} Z20 tiles) -> {dict(aerial_counts)}"
        )

        # RUN THE FULL LADOT CAD OVERHAUL FUSING MUNICIPAL GIS + MAPILLARY STREET-LEVEL CV + OPENCV AERIAL CV!
        cv_bundles: list[dict[str, Any]] = []
        if mly_cv_feats:
            cv_bundles.append({
                "source_system": "street_level_cv",
                "model_name": "Mapillary-OpenSfM-3D-CV",
                "capture_date": "2026-12",
                "geojson": {"type": "FeatureCollection", "features": mly_cv_feats},
            })
        if aerial_cv_feats:
            cv_bundles.append({
                "source_system": "aerial_cv",
                "model_name": "OpenCV-Z20-RoadFrame-Aerial-CV",
                "capture_date": "2026-12",
                "geojson": {"type": "FeatureCollection", "features": aerial_cv_feats},
            })

        bundle = {
            "municipal_gis": [
                {"asset_type": "curb", "source_name": "LA BOE Mapped Curbs & Driveways (2026-11-30)", "capture_date": "2026-11-30",
                 "geojson": {"type": "FeatureCollection", "features": curb_lines_ribbon + dwy_clean_in}},
                {"asset_type": "sidewalk", "source_name": "LA BOE Back of Sidewalk (2026-11-30)", "capture_date": "2026-11-30",
                 "geojson": {"type": "FeatureCollection", "features": sw_lines_ribbon}},
                {"asset_type": "curb_ramp", "source_name": "NavigateLA Access Ramp Inventory (2026-11-30)", "capture_date": "2026-11-30",
                 "geojson": {"type": "FeatureCollection", "features": ramp_pts_in}},
                {"asset_type": "traffic_signal_pole", "source_name": "LADOT & LA County Traffic Signals (2026-11-29)", "capture_date": "2026-11-29",
                 "geojson": {"type": "FeatureCollection", "features": sig_pts_in}},
                {"asset_type": "mutcd_sign", "source_name": "LADOT & OSM Stop/Yield Signs (2026-11-29)", "capture_date": "2026-11-29",
                 "geojson": {"type": "FeatureCollection", "features": sign_pts_in}},
            ],
            "cv_detections": cv_bundles,
        }

        result = run_pipeline(bundle, title=f"{cfg['name']} — Full LA Corridor Imagery CV + LADOT CAD Overhaul")

        # Identify featured default intersection (closest signalized intersection to cfg["focus_center"])
        fx, fy = wgs84_to_epsg2229(cfg["focus_center"][0], cfg["focus_center"][1])
        focus_signal_name = cfg["focus_name"]
        default_inter_id = None
        if intersections:
            sig_only = [it for it in intersections if it.get("control_type") == "signalized"] or intersections
            best_int = min(sig_only, key=lambda s: dist_ft((s["e_ft"], s["n_ft"]), (fx, fy)))
            fx, fy = best_int["e_ft"], best_int["n_ft"]
            focus_signal_name = f"{cfg['name']} — {best_int['name']}"
            default_inter_id = best_int["id"]

        # Compact full-corridor raw observations for Before & After on EVERY block
        raw_overlay_feats: list[dict[str, Any]] = []
        for tag, flist, atype in [
            ("LA BOE Raw Curb Face", curb_lines_ribbon, "curb"),
            ("LA BOE Raw Back of Sidewalk", sw_lines_ribbon, "sidewalk"),
            ("LA BOE Raw Driveway Symbol", dwy_raw, "curb"),
            ("NavigateLA Raw Ramp Point", ramp_pts_in, "curb_ramp"),
            ("LADOT/County Signal Record", sig_pts_in, "traffic_signal_pole"),
            ("LADOT/OSM Stop/Yield Record", sign_pts_in, "mutcd_sign"),
        ]:
            for idx, f in enumerate(flist):
                raw_overlay_feats.append({
                    "type": "Feature",
                    "id": f"raw-{atype}-{idx}",
                    "geometry": _round_geom(f["geometry"], 6),
                    "properties": {"asset_type": atype, "source_name": tag},
                })
        for idx, f in enumerate(aerial_cv_feats):
            raw_overlay_feats.append({
                "type": "Feature",
                "id": f"raw-aerial-{idx}",
                "geometry": _round_geom(f["geometry"], 6),
                "properties": {"asset_type": f["properties"]["asset_type"], "source_name": "OpenCV Z20 Aerial Raw Detection"},
            })

        # Write full-corridor deliverables
        cdir = out_root / cfg["slug"]
        cdir.mkdir(parents=True, exist_ok=True)

        action_counts = Counter()
        type_counts = Counter()
        for a in result["assets"]:
            type_counts[a["asset_type"]] += 1
            for act in (a.get("normalized") or {}).get("actions", []):
                action_counts[act] += 1

        # Featured-intersection default BlockLab transfer (viewer also builds live current-view transfers!)
        focus_assets = _filter_assets_near_point(result["assets"], fx, fy, 360.0)
        focus_bl = export_blocklab_transfer(focus_assets or result["assets"][:250], title=focus_signal_name)

        # Compact full-corridor GeoJSON + 28-invariant Inspector audit (including control & lane topology!)
        compact_geo = _compact_geojson(result["geojson"])
        insp_audit = audit_geojson(compact_geo, label=cfg["slug"], intersection_controls=intersections)

        # Overview GeoJSON (centerlines + signals)
        overview_feats: list[dict[str, Any]] = []
        for f in cl_feats:
            overview_feats.append({
                "type": "Feature",
                "geometry": _round_geom(f["geometry"], 6),
                "properties": {"kind": "centerline", "street": (f.get("properties") or {}).get("FullName", cfg["name"])},
            })
        for s in sig_pts_in:
            overview_feats.append({
                "type": "Feature",
                "geometry": s["geometry"],
                "properties": {"kind": "traffic_signal", "name": s["properties"]["intersection"]},
            })

        qa_summary = {
            "slug": cfg["slug"],
            "corridor": cfg["name"],
            "limits": cfg["limits"],
            "corridor_length_miles": corridor_miles,
            "full_corridor_overhauled": True,
            "focus_intersection": focus_signal_name,
            "default_intersection_id": default_inter_id,
            "default_center_lonlat": [round(epsg2229_to_wgs84(fx, fy)[0], 6), round(epsg2229_to_wgs84(fx, fy)[1], 6)],
            "default_center_epsg2229_ft": [round_half(fx), round_half(fy)],
            "data_source": "Weighted Multi-Source Fusion: LA BOE / NavigateLA / LADOT GIS + Mapillary 3D CV + OpenCV Z20 Road-Frame Aerial CV",
            "cad_standard": "LADOT CAD Standards (Feb 2005 Plates 8–16) · 0.5 ft rounding",
            "source_weights": {
                "intersection_control": dict(CONTROL_SOURCE_WEIGHTS),
                "lane_configuration": dict(LANE_SOURCE_WEIGHTS),
            },
            "intersection_control_summary": {
                "controlled_intersections_total": len(intersections),
                "by_control_type": dict(sorted(control_type_counter.items())),
                "prior_gis_layers_fused": {
                    "ladot_parking_meters": len(meters_corr),
                    "ladot_walkbike_records": len(walkbike_corr),
                    "ladot_adt_counts": len(adt_corr),
                    "ladot_tmc_turning_counts": len(tmc_corr),
                    "ladot_speed_surveys": len(speeds_corr),
                    "transit_routes": len(transit_corr),
                },
            },
            "imagery_cv_summary": {
                "mapillary_streetview_photos_indexed": int(mly_res.get("photo_count", 0)),
                "mapillary_3d_cv_features": int(mly_res.get("total_cv_features", 0)),
                "mapillary_by_type": mly_res.get("feature_counts", {}),
                "aerial_z20_intersections_scanned": len(aerial_targets),
                "aerial_z20_intersections_total": len(intersections),
                "aerial_z20_coverage_pct": round(100.0 * len(aerial_targets) / max(1, len(intersections)), 1) if intersections else 0.0,
                "aerial_z20_legs_scanned": aerial_legs_total,
                "aerial_z20_tiles_processed": aerial_tiles_total,
                "aerial_cv_by_type": dict(aerial_counts),
            },
            "asset_types_covered": len(type_counts),
            "asset_type_counts": dict(sorted(type_counts.items())),
            "full_corridor_counts": {
                "centerline_segments": len(cl_feats),
                "curb_lines": len(curb_lines_ribbon),
                "back_of_sidewalk_lines": len(sw_lines_ribbon),
                "driveways": len(dwy_clean_in),
                "curb_ramps_present": len(ramp_pts_in),
                "curb_ramps_missing_flagged": len(ramps_missing),
                "ladot_traffic_signals": len(sig_pts_in),
                "ladot_stop_yield_signs": len(sign_pts_in),
                "total_real_assets": len(result["assets"]) + len(ramps_missing),
            },
            "full_corridor_overhaul_qa": {
                "normalized_asset_count": len(result["assets"]),
                "back_of_sidewalk_corners_closed": action_counts.get("back_of_sidewalk_corner_closed", 0),
                "driveways_rebuilt_90deg": action_counts.get("driveway_rebuilt_90deg_curb_to_sidewalk", 0),
                "curb_ramps_snapped_to_curb": action_counts.get("curb_ramp_snapped_to_curb_line", 0),
                "curb_returns_fitted": action_counts.get("circular_arc_return_fitted", 0),
                "actions": dict(sorted(action_counts.items())),
            },
            "inspector_audit": {
                "passed": insp_audit["passed"],
                "invariants_total": insp_audit["invariants_total"],
                "violations_total": insp_audit["violations_total"],
                "violations": insp_audit["violations"],
                "inspector_findings": insp_audit["inspector_findings"],
            },
            "intersections": intersections,
            "signalized_intersections_total": len(intersections),
            "tiles_processed_z16": len(tiles_z16),
        }

        (cdir / "raw-observations.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "feature_count": len(raw_overlay_feats), "features": raw_overlay_feats}, separators=(",", ":")),
            encoding="utf-8",
        )
        (cdir / "existing-conditions.geojson").write_text(
            json.dumps(compact_geo, separators=(",", ":")),
            encoding="utf-8",
        )
        (cdir / "existing-conditions.dxf").write_text(result["dxf"], encoding="utf-8")
        (cdir / "blocklab-transfer.json").write_text(
            json.dumps(focus_bl, separators=(",", ":")),
            encoding="utf-8",
        )
        (cdir / "corridor-overview.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "corridor": cfg["name"], "feature_count": len(overview_feats), "features": overview_feats}, separators=(",", ":")),
            encoding="utf-8",
        )
        (cdir / "qa-report.json").write_text(json.dumps(qa_summary, indent=2), encoding="utf-8")

        index_entries.append({k: v for k, v in qa_summary.items() if k != "intersections"})
        fq = qa_summary["full_corridor_overhaul_qa"]
        inf = qa_summary["inspector_audit"]["inspector_findings"]
        insp_tag = "PASS" if insp_audit["passed"] else f"FAIL({insp_audit['violations_total']})"
        print(
            f"  DONE {cfg['name']}: {corridor_miles:.1f} mi | {fq['normalized_asset_count']:,} assets across {len(type_counts)} types "
            f"| {mly_res.get('photo_count', 0):,} Mapillary photos + {aerial_tiles_total} Z20 aerial tiles "
            f"| Inspector {insp_tag} ({insp_audit['invariants_total']} checks): "
            f"CW {inf['crosswalks_total']} (2-ramp={inf['crosswalks_ada_both_ramps']}, 1-ramp={inf['crosswalks_missing_one_ramp']}, 0-ramp={inf['crosswalks_missing_both_ramps']}) "
            f"| parkway snap={inf['roadside_assets_snapped_to_parkway']}"
        )

    manifest = {
        "corridors": index_entries,
        "cad_standard": "LADOT Drafting Standards for Striping and Signal Plans (Feb 2005, Plates 8–16)",
        "global_rounding_ft": 0.5,
        "full_corridor_overhauled": True,
        "imagery_cv_enabled": True,
    }
    (out_root / "corridors-index.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Generate LA corridor CAD basemaps with multi-source control & lane fusion.")
    parser.add_argument(
        "--corridors",
        type=str,
        default="",
        help="Optional comma-separated corridor slugs to regenerate (e.g. cesar-chavez-ave).",
    )
    args = parser.parse_args()
    slugs = {s.strip() for s in args.corridors.split(",") if s.strip()} or None
    generate_la_corridors_poc(only_slugs=slugs)
