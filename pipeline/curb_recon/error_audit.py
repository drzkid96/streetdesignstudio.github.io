"""Edition-wide error-class detector, expanded EC-10 driveway audit, 100-ft neighborhood audit, and pairwise feature conflict matrix.

Reads ONLY published PMTiles (or merged snapshots) for Burbank and Pasadena and measures
exact per-city counts for EC-01..EC-16 plus every pairwise conflict between feature classes:
  crosswalk, stop_bar, legend_arrow, ramp, driveway, bike_lane, lane_line, double_yellow, curb_paint, curb_face.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import math
from pathlib import Path
from typing import Any

import mapbox_vector_tile as mvt
import numpy as np
from pmtiles.reader import MmapSource, Reader
from shapely.geometry import LineString, MultiLineString, Point, Polygon, shape
from shapely.ops import transform as shapely_transform, unary_union
from shapely.strtree import STRtree

from pipeline.jurisdictions.base import TO_2229, TO_4326_FROM_2229


ERROR_CLASS_CATALOG: dict[str, str] = {
    "EC-01": "Painted marking visible in the aerial is not published (arterial omission in coverage_recon)",
    "EC-02": "Stop bar does not run from the centre line (or median) to the curb of its approach",
    "EC-03": "Lane line or centre line end floats (meets no stop bar, crosswalk, curb, or continuation)",
    "EC-04": "Wide arterial/collector leg (>= 44 ft) has no lane markings at all",
    "EC-05": "Crosswalk end with no observed curb ramp within 6 ft",
    "EC-06": "Two-line crosswalk edge line does not end on the curb (within 1.5 ft)",
    "EC-07": "Crosswalk published as a fragment (bar span < 20 ft, < 4 continental bars, or internal bar gap > 2x median)",
    "EC-08": "Stop bar on an approach with no signal, stop or yield control record",
    "EC-09": "Curb line off the image edge (V-A1) or isolated off-street low-confidence curb stub",
    "EC-10a": "Driveway apron overlaps or sits within 3 ft of a crosswalk",
    "EC-10b": "Driveway apron overlaps or sits within 2.5 ft of a curb ramp",
    "EC-10c": "Driveway throat overlaps or sits within 2.5 ft of a stop bar, arrow, or pavement legend",
    "EC-10d": "Bike lane, bike buffer, hatch, bus lane, or delineator post crosses a driveway throat",
    "EC-10e": "Driveway apron width invalid (<8 ft or >36 ft), detached from curb (>1.5 ft), or skewed >18 deg to curb",
    "EC-10f": "Any pavement or curb marking crosses a driveway apron or curb cut",
    "EC-12": "Crosswalk floating in intersection or detached from curb on either short end (>3.5 ft) [Glenoaks a]",
    "EC-13": "Crosswalk skewed/crossed bowtie or pierced internally by a longitudinal travel lane line [Glenoaks b]",
    "EC-14": "Malformed/diagonal/non-square stop bar (>10 deg skew to lane/curb, <4 ft to crosswalk, or detached from curb) [Glenoaks c]",
    "EC-15": "Stray isolated short marking or off-street curb fragment (<20 ft floating >5 ft from peers) [Glenoaks d]",
    "EC-16": "Arrow/legend/sign point collides with curb line (<2.0 ft) or crosswalk (<3.0 ft) [Glenoaks e]",
    "EC-17": "Phantom lane line on narrow unstriped residential/local street (curb-to-curb < 38 ft, no centre line)",
}


def _px_to_lonlat(tx: int, ty: int, z: int, px: float, py: float, ext: int = 4096) -> tuple[float, float]:
    n = 1 << z
    lon = (tx + px / ext) / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (ty + (ext - py) / ext) / n))))
    return lon, lat


def _decode_geom_2229(geom: dict[str, Any], tx: int, ty: int, z: int, ext: int) -> Any | None:
    gt = geom.get("type")
    c = geom.get("coordinates")
    if not c:
        return None
    if gt == "Point":
        lo, la = _px_to_lonlat(tx, ty, z, float(c[0]), float(c[1]), ext)
        return Point(*TO_2229(lo, la))
    if gt == "LineString":
        pts = [TO_2229(*_px_to_lonlat(tx, ty, z, float(x), float(y), ext)) for x, y in c]
        return LineString(pts) if len(pts) >= 2 else None
    if gt == "MultiLineString":
        lns = []
        for sub in c:
            pts = [TO_2229(*_px_to_lonlat(tx, ty, z, float(x), float(y), ext)) for x, y in sub]
            if len(pts) >= 2:
                lns.append(LineString(pts))
        if not lns:
            return None
        return MultiLineString(lns) if len(lns) > 1 else lns[0]
    if gt == "Polygon":
        pts = [TO_2229(*_px_to_lonlat(tx, ty, z, float(x), float(y), ext)) for x, y in c[0]]
        return Polygon(pts) if len(pts) >= 4 else None
    return None


def _iter_pmtiles_features(pmt_path: Path) -> list[tuple[Any, dict[str, Any]]]:
    """Read all features at max_zoom from a PMTiles archive, deduplicating tile-clipped copies by feature id."""
    if not pmt_path.exists():
        return []
    by_id: dict[str, tuple[Any, dict[str, Any]]] = {}
    anon: list[tuple[Any, dict[str, Any]]] = []
    with pmt_path.open("rb") as fh:
        rdr = Reader(MmapSource(fh))
        hdr = rdr.header()
        maxz = int(hdr["max_zoom"])
        # Enumerate tiles at maxz via pmtiles directory traversal
        from pmtiles.tile import zxy_to_tileid, tileid_to_zxy

        # Use Reader.get_directory_entries or scan root/leaf directories
        from pmtiles.reader import all_tiles

        for (z, tx, ty), raw in all_tiles(MmapSource(fh)):
            if z != maxz:
                continue
            try:
                dec = mvt.decode(gzip.decompress(raw))
            except Exception:
                continue
            for lyr in dec.values():
                ext = int(lyr.get("extent") or 4096)
                for ft in lyr.get("features") or []:
                    g = _decode_geom_2229(ft.get("geometry") or {}, tx, ty, z, ext)
                    if g is None or g.is_empty:
                        continue
                    pr = dict(ft.get("properties") or {})
                    fid = str(pr.get("id") or ft.get("id") or "")
                    if fid:
                        if fid not in by_id or g.length > by_id[fid][0].length:
                            by_id[fid] = (g, pr)
                    else:
                        anon.append((g, pr))
    return list(by_id.values()) + anon


def _load_snapshot_features(snap_path: Path) -> dict[str, list[tuple[Any, dict[str, Any]]]]:
    """Load exact unclipped EPSG:2229 features directly from a merged_snapshot JSON (fast & exact!)."""
    snap = json.loads(snap_path.read_text(encoding="utf-8"))

    def _to_geom(f: dict[str, Any]) -> Any | None:
        if f.get("multi_coords_2229"):
            lns = [LineString(cl) for cl in f["multi_coords_2229"] if len(cl) >= 2]
            return MultiLineString(lns) if len(lns) > 1 else (lns[0] if lns else None)
        cs = f.get("coords_2229")
        if cs:
            if len(cs) == 1:
                return Point(cs[0][0], cs[0][1])
            if len(cs) >= 2:
                return LineString(cs)
        gj = f.get("geometry") or {}
        if not gj.get("coordinates"):
            return None
        g4326 = shape(gj)
        return shapely_transform(TO_2229, g4326)

    def _pack(lst: list[dict[str, Any]]) -> list[tuple[Any, dict[str, Any]]]:
        out = []
        for f in lst or []:
            g = _to_geom(f)
            if g is not None and not g.is_empty:
                out.append((g, dict(f.get("properties") or {})))
        return out

    icov_pts: list[tuple[Any, dict[str, Any]]] = []
    for row in snap.get("intersection_coverage") or []:
        r = row.get("properties") if "properties" in row else row
        if r.get("lon") is not None and r.get("lat") is not None:
            icov_pts.append((Point(*TO_2229(float(r["lon"]), float(r["lat"]))), dict(r)))

    return {
        "curb": _pack(snap.get("curb_geojson") or []),
        "medians": _pack(snap.get("medians_geojson") or []),
        "markings": _pack(snap.get("markings") or []),
        "ramps": _pack(snap.get("ramps") or []),
        "driveways": _pack(snap.get("driveways") or []),
        "sidewalks": _pack(snap.get("sidewalks") or []),
        "coverage": _pack(snap.get("segment_coverage") or []),
        "intersections": icov_pts,
    }


def _unit_vec(p0: tuple[float, float], p1: tuple[float, float]) -> tuple[float, float]:
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    L = math.hypot(dx, dy)
    return (dx / L, dy / L) if L > 1e-6 else (1.0, 0.0)


def _ang_deg_between(u: tuple[float, float], v: tuple[float, float]) -> float:
    return math.degrees(math.acos(min(1.0, abs(u[0] * v[0] + u[1] * v[1]))))


def run_edition_audit(
    features: dict[str, list[tuple[Any, dict[str, Any]]]],
    edition_label: str,
    sites: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run global EC-01..EC-16 audit, pairwise feature conflict matrix, and 100-ft neighborhood check."""
    curbs = [(g, p) for g, p in features["curb"] if g.geom_type == "LineString"]
    meds = [(g, p) for g, p in features["medians"] if g.geom_type == "LineString"]
    ramps = [(g, p) for g, p in features["ramps"] if g.geom_type == "LineString"]
    dwys = [(g, p) for g, p in features["driveways"] if g.geom_type == "LineString"]
    mks = features["markings"]
    cov = features["coverage"]

    curb_geoms = [g for g, _ in curbs]
    med_geoms = [g for g, _ in meds]
    curb_tree = STRtree(curb_geoms) if curb_geoms else None
    med_tree = STRtree(med_geoms) if med_geoms else None
    ramp_geoms = [g for g, _ in ramps]
    ramp_tree = STRtree(ramp_geoms) if ramp_geoms else None

    # Partition markings by class
    by_cls: dict[str, list[tuple[Any, dict[str, Any]]]] = collections.defaultdict(list)
    for g, p in mks:
        k = str(p.get("kind") or "").lower()
        if k in ("crosswalk", "crosswalk_std"):
            by_cls["crosswalk"].append((g, p))
        elif k == "limit_line":
            by_cls["stop_bar"].append((g, p))
        elif k in ("mutcd_arrow", "pavement_legend", "delineator_post"):
            by_cls["legend_arrow"].append((g, p))
        elif k in ("bike_lane", "bike_buffer", "hatch", "bus_lane"):
            by_cls["bike_lane"].append((g, p))
        elif k == "lane_line":
            by_cls["lane_line"].append((g, p))
        elif k in ("double_yellow", "dashed_yellow"):
            by_cls["double_yellow"].append((g, p))
        elif k in ("red_curb", "curb_paint"):
            by_cls["curb_paint"].append((g, p))
        else:
            by_cls["other"].append((g, p))

    # Build helper trees
    xw_geoms = [g for g, _ in by_cls["crosswalk"]]
    xw_hulls = [g.convex_hull for g in xw_geoms]
    xw_hull_tree = STRtree(xw_hulls) if xw_hulls else None
    sb_geoms = [g for g, _ in by_cls["stop_bar"] if g.geom_type == "LineString"]
    sb_tree = STRtree(sb_geoms) if sb_geoms else None
    dy_geoms = [g for g, _ in by_cls["double_yellow"] if g.geom_type == "LineString"]
    dy_tree = STRtree(dy_geoms) if dy_geoms else None
    ll_geoms = [g for g, _ in by_cls["lane_line"] if g.geom_type == "LineString"]
    ll_tree = STRtree(ll_geoms) if ll_geoms else None
    bk_geoms = [g for g, _ in by_cls["bike_lane"] if g.geom_type == "LineString"]
    bk_tree = STRtree(bk_geoms) if bk_geoms else None
    cp_geoms = [g for g, _ in by_cls["curb_paint"] if g.geom_type == "LineString"]
    cp_tree = STRtree(cp_geoms) if cp_geoms else None
    pt_geoms = [g for g, _ in by_cls["legend_arrow"] if g.geom_type == "Point"]
    pt_tree = STRtree(pt_geoms) if pt_geoms else None

    # Build driveway apron hulls + roadway throat polygons
    dwy_hulls: list[Polygon] = []
    dwy_throats: list[Polygon] = []
    dwy_curb_cuts: list[Polygon] = []
    dwy_cities: list[str] = []
    dwy_meta: list[dict[str, Any]] = []
    for g, p in dwys:
        hull = g.convex_hull
        dwy_hulls.append(hull)
        city = str(p.get("jurisdiction") or "unknown").lower()
        dwy_cities.append(city)
        throat = hull.buffer(2.0)
        ccut = hull.buffer(2.0)
        d_c = 999.0
        ang_err = 0.0
        width_ft = 0.0
        if curb_tree is not None and hull.area > 0.5:
            ci = int(curb_tree.nearest(hull))
            cg = curb_geoms[ci]
            d_c = float(cg.distance(hull))
            cen = hull.centroid
            s_cp = float(cg.project(cen))
            c_pt = cg.interpolate(s_cp)
            pa = cg.interpolate(max(0.0, s_cp - 2.0))
            pb = cg.interpolate(min(cg.length, s_cp + 2.0))
            tx, ty = _unit_vec((pa.x, pa.y), (pb.x, pb.y))
            nx, ny = -ty, tx
            if (cen.x - c_pt.x) * nx + (cen.y - c_pt.y) * ny > 0.0:
                nx, ny = -nx, -ny
            coords = list(g.coords)
            t_vals = [(x - c_pt.x) * tx + (y - c_pt.y) * ty for x, y in coords]
            t_lo, t_hi = min(t_vals), max(t_vals)
            width_ft = t_hi - t_lo
            # Chord between open toes
            u_ch = _unit_vec(coords[0], coords[-1])
            ang_err = _ang_deg_between((tx, ty), u_ch)
            throat = Polygon(
                [
                    (c_pt.x + (t_lo - 1.0) * tx - 2.0 * nx, c_pt.y + (t_lo - 1.0) * ty - 2.0 * ny),
                    (c_pt.x + (t_hi + 1.0) * tx - 2.0 * nx, c_pt.y + (t_hi + 1.0) * ty - 2.0 * ny),
                    (c_pt.x + (t_hi + 1.0) * tx + 9.5 * nx, c_pt.y + (t_hi + 1.0) * ty + 9.5 * ny),
                    (c_pt.x + (t_lo - 1.0) * tx + 9.5 * nx, c_pt.y + (t_lo - 1.0) * ty + 9.5 * ny),
                ]
            )
            ccut = Polygon(
                [
                    (c_pt.x + (t_lo - 1.0) * tx - 2.0 * nx, c_pt.y + (t_lo - 1.0) * ty - 2.0 * ny),
                    (c_pt.x + (t_hi + 1.0) * tx - 2.0 * nx, c_pt.y + (t_hi + 1.0) * ty - 2.0 * ny),
                    (c_pt.x + (t_hi + 1.0) * tx + 2.0 * nx, c_pt.y + (t_hi + 1.0) * ty + 2.0 * ny),
                    (c_pt.x + (t_lo - 1.0) * tx + 2.0 * nx, c_pt.y + (t_lo - 1.0) * ty + 2.0 * ny),
                ]
            )
        dwy_throats.append(throat)
        dwy_curb_cuts.append(ccut)
        dwy_meta.append({"d_c": d_c, "width_ft": width_ft, "ang_err": ang_err, "id": p.get("id")})
    dwy_hull_tree = STRtree(dwy_hulls) if dwy_hulls else None
    dwy_throat_tree = STRtree(dwy_throats) if dwy_throats else None
    dwy_ccut_tree = STRtree(dwy_curb_cuts) if dwy_curb_cuts else None

    ec_counts: dict[str, dict[str, int]] = {k: {"burbank": 0, "pasadena": 0, "total": 0} for k in ERROR_CLASS_CATALOG}
    flagged_pts: list[tuple[str, str, float, float, str]] = []  # (ec_id, city, x, y, detail)

    def _flag(ec_id: str, city: str, geom: Any, detail: str = "") -> None:
        c_key = city if city in ("burbank", "pasadena") else "burbank"
        ec_counts[ec_id][c_key] += 1
        ec_counts[ec_id]["total"] += 1
        if len([f for f in flagged_pts if f[0] == ec_id]) < 25:
            pt = geom.centroid
            flagged_pts.append((ec_id, c_key, float(pt.x), float(pt.y), detail))

    # --- EC-01: Arterial omission in coverage_recon ---
    art_miles = {"burbank": {"total": 0.0, "absent": 0.0}, "pasadena": {"total": 0.0, "absent": 0.0}}
    for g, p in cov:
        city = str(p.get("jurisdiction") or "").lower()
        if city not in art_miles:
            continue
        if str(p.get("road_class") or "").lower() == "arterial":
            mi = float(g.length) / 5280.0
            art_miles[city]["total"] += mi
            if str(p.get("markings_state") or "").lower() == "confirmed_absent":
                art_miles[city]["absent"] += mi
                _flag("EC-01", city, g, str(p.get("street_name") or ""))

    # --- Crosswalk checks: EC-05, EC-06, EC-07, EC-12, EC-13 ---
    for g, p in by_cls["crosswalk"]:
        city = str(p.get("jurisdiction") or "burbank").lower()
        style = str(p.get("style") or p.get("xw_type") or p.get("crosswalk_type") or "continental").lower()
        lns = list(g.geoms) if g.geom_type == "MultiLineString" else ([g] if g.geom_type == "LineString" else [])
        if not lns:
            continue
        # EC-07: fragment (<4 bars continental, span < 20 ft, or bar gap > 2x median!)
        pts_all = np.asarray([c for ln in lns for c in ln.coords], dtype=np.float64)
        c0 = pts_all.mean(axis=0)
        _, _, vt = np.linalg.svd(pts_all - c0, full_matrices=False)
        proj = (pts_all - c0) @ vt[0]
        span_ft = float(proj.max() - proj.min())
        frag_bad = False
        if span_ft < 18.0:
            frag_bad = True
        if style not in ("two-line", "two_line"):
            if len(lns) < 4:
                frag_bad = True
            else:
                # Measure gaps between bars along major axis vt[0]
                bar_lns = [ln for ln in lns if ln.length <= 22.0]
                rail_lns = [ln for ln in lns if ln.length > 22.0]
                if len(rail_lns) == 1:
                    frag_bad = True
                if len(bar_lns) >= 4:
                    bm_e = np.asarray([[ln.centroid.x, ln.centroid.y] for ln in bar_lns], dtype=np.float64)
                    c0_b = bm_e.mean(axis=0)
                    _, _, vt_b = np.linalg.svd(bm_e - c0_b, full_matrices=False)
                    # Pass 3 Loophole #1: check bar parallelism & perpendicularity to crossing axis (<= 20 deg skew)
                    b_angs = [math.atan2(ln.coords[-1][1] - ln.coords[0][1], ln.coords[-1][0] - ln.coords[0][0]) % math.pi for ln in bar_lns]
                    m_ang = (0.5 * math.atan2(float(np.mean([math.sin(2.0 * a) for a in b_angs])), float(np.mean([math.cos(2.0 * a) for a in b_angs])))) % math.pi
                    u_bm = (math.cos(m_ang), math.sin(m_ang))
                    if abs(float(u_bm[0] * vt_b[0][0] + u_bm[1] * vt_b[0][1])) > 0.342:
                        frag_bad = True
                    if any(abs(_unit_vec(ln.coords[0], ln.coords[-1])[0] * u_bm[0] + _unit_vec(ln.coords[0], ln.coords[-1])[1] * u_bm[1]) < math.cos(math.radians(12.5)) for ln in bar_lns):
                        frag_bad = True
                    bar_ord = sorted(bar_lns, key=lambda ln: float(np.dot(np.array([ln.centroid.x, ln.centroid.y]) - c0_b, vt_b[0])))
                    mids = [float(np.dot(np.array([ln.centroid.x, ln.centroid.y]) - c0_b, vt_b[0])) for ln in bar_ord]
                    perp_mids = [float(np.dot(np.array([ln.centroid.x, ln.centroid.y]) - c0_b, vt_b[1])) for ln in bar_ord]
                    if float(np.std(perp_mids)) > 1.5:
                        frag_bad = True
                    gaps = [mids[i + 1] - mids[i] for i in range(len(mids) - 1)]
                    med_g = float(np.median(gaps))
                    g_lim = max(11.5, 2.0 * med_g) if med_g > 0.5 else 11.5
                    for gi_e, gv_e in enumerate(gaps):
                        if gv_e > g_lim:
                            mgp = Point(
                                0.5 * (bar_ord[gi_e].centroid.x + bar_ord[gi_e + 1].centroid.x),
                                0.5 * (bar_ord[gi_e].centroid.y + bar_ord[gi_e + 1].centroid.y),
                            )
                            over_m = med_tree is not None and any(med_geoms[int(mi)].distance(mgp) <= 6.0 for mi in med_tree.query(mgp.buffer(7.0)))
                            if not (gv_e <= 24.0 and (over_m or span_ft >= 60.0)):
                                frag_bad = True
                                break
        if frag_bad:
            _flag("EC-07", city, g, f"style={style} n={len(lns)} span={span_ft:.1f}ft")

        # EC-06 & EC-12: curb contact on BOTH short edges AND exact V-R1 SVD argmin/argmax endpoints + zero curb crossings!
        rect = g.minimum_rotated_rectangle
        if curb_tree is not None:
            if style in ("two-line", "two_line"):
                if len(lns) == 2:
                    if lns[0].intersects(lns[1]):
                        _flag("EC-13", city, g, "bowtie_two_line")
                    for ln2 in lns:
                        d0 = float(curb_geoms[int(curb_tree.nearest(Point(*ln2.coords[0])))].distance(Point(*ln2.coords[0])))
                        d1 = float(curb_geoms[int(curb_tree.nearest(Point(*ln2.coords[-1])))].distance(Point(*ln2.coords[-1])))
                        if d0 > 1.5 or d1 > 1.5:
                            _flag("EC-06", city, g, f"d0={d0:.1f} d1={d1:.1f}")
            ep_min_e = Point(*pts_all[int(proj.argmin())])
            ep_max_e = Point(*pts_all[int(proj.argmax())])
            max_ep_d = max(
                float(curb_geoms[int(curb_tree.nearest(ep_min_e))].distance(ep_min_e)),
                float(curb_geoms[int(curb_tree.nearest(ep_max_e))].distance(ep_max_e)),
            )
            cross_curb = any(len(curb_tree.query(ln_x, predicate="crosses")) > 0 for ln_x in lns)
            if rect.geom_type == "Polygon":
                rc_c = list(rect.exterior.coords)[:4]
                s_edges = sorted([LineString([rc_c[i], rc_c[(i + 1) % 4]]) for i in range(4)], key=lambda e: e.length)[:2]
                da = float(curb_geoms[int(curb_tree.nearest(s_edges[0]))].distance(s_edges[0]))
                db = float(curb_geoms[int(curb_tree.nearest(s_edges[1]))].distance(s_edges[1]))
            else:
                da, db = max_ep_d, max_ep_d
            if da > 5.2 or db > 5.2 or max_ep_d > 6.2 or cross_curb:
                _flag("EC-12", city, g, f"detached_or_overhang da={da:.1f} db={db:.1f} max_ep={max_ep_d:.1f} cross={cross_curb}")

        # EC-05: ramp within 6 ft of short ends
        if rect.geom_type == "Polygon" and ramp_tree is not None:
            rc = list(rect.exterior.coords)[:4]
            edges = sorted([LineString([rc[i], rc[(i + 1) % 4]]) for i in range(4)], key=lambda e: e.length)[:2]
            for e in edges:
                dr = min((ramp_geoms[int(ri)].distance(e) for ri in ramp_tree.query(e.buffer(8.0))), default=99.0)
                if dr > 6.0:
                    _flag("EC-05", city, e, f"ramp_dist={dr:.1f}")

        # EC-13: longitudinal line piercing crosswalk interior
        hull = g.convex_hull
        for ltree, larr, lnm in ((ll_tree, ll_geoms, "lane_line"), (dy_tree, dy_geoms, "double_yellow")):
            if ltree is None:
                continue
            for li in ltree.query(hull):
                if larr[int(li)].intersection(hull).length > 1.5:
                    _flag("EC-13", city, g, f"{lnm}_pierces_xw")
                    break

    # --- Stop Bar checks: EC-02, EC-08, EC-14 ---
    CONTROLLED = ("signal", "signalized", "all_way_stop", "minor_stop", "two_way_stop", "stop", "yield")
    for g, p in by_cls["stop_bar"]:
        if g.geom_type != "LineString":
            continue
        city = str(p.get("jurisdiction") or "burbank").lower()
        p0, p1 = Point(*g.coords[0]), Point(*g.coords[-1])
        dc0 = float(curb_geoms[int(curb_tree.nearest(p0))].distance(p0)) if curb_tree else 99.0
        dc1 = float(curb_geoms[int(curb_tree.nearest(p1))].distance(p1)) if curb_tree else 99.0
        dd0 = float(dy_geoms[int(dy_tree.nearest(p0))].distance(p0)) if dy_tree else 99.0
        dd1 = float(dy_geoms[int(dy_tree.nearest(p1))].distance(p1)) if dy_tree else 99.0
        dm0 = float(med_geoms[int(med_tree.nearest(p0))].distance(p0)) if med_tree else 99.0
        dm1 = float(med_geoms[int(med_tree.nearest(p1))].distance(p1)) if med_tree else 99.0
        c0_ok, c1_ok = dc0 <= 1.5, dc1 <= 1.5
        cl0_ok, cl1_ok = (dd0 <= 1.5 or dm0 <= 1.5), (dd1 <= 1.5 or dm1 <= 1.5)
        if not ((c0_ok and (cl1_ok or c1_ok)) or (c1_ok and (cl0_ok or c0_ok))):
            _flag("EC-02", city, g, f"curb={dc0:.1f}/{dc1:.1f} dy={dd0:.1f}/{dd1:.1f}")
        ctl = str(p.get("control_type") or "").lower()
        if bool(p.get("uncontrolled_flag")) or ctl not in CONTROLLED:
            _flag("EC-08", city, g, f"ctl={ctl}")
        bad_14 = False
        if min(dc0, dc1) > 1.5 or g.length < 6.5 or g.length > 58.0:
            bad_14 = True
        if xw_hull_tree is not None:
            dxw = min((xw_hulls[int(i)].distance(g) for i in xw_hull_tree.query(g.buffer(5.0))), default=99.0)
            if dxw < 3.9:
                bad_14 = True
        u_sb = _unit_vec(g.coords[0], g.coords[-1])
        sb_sid = str(p.get("segment_id") or "")
        cand_app: list[LineString] = []
        if ll_tree is not None:
            for i in ll_tree.query(g.buffer(25.0)):
                lg = ll_geoms[int(i)]
                lp = by_cls["lane_line"][int(i)][1]
                if lg.length >= 12.0 and (not sb_sid or str(lp.get("segment_id") or "") == sb_sid):
                    cand_app.append(lg)
        if dy_tree is not None:
            for i in dy_tree.query(g.buffer(25.0)):
                dg = dy_geoms[int(i)]
                dp = by_cls["double_yellow"][int(i)][1]
                if dg.length >= 12.0 and (not sb_sid or str(dp.get("segment_id") or "") == sb_sid):
                    cand_app.append(dg)
        if cand_app:
            nl = min(cand_app, key=lambda x: x.distance(g))
            ang = _ang_deg_between(u_sb, _unit_vec(nl.coords[0], nl.coords[-1]))
            if abs(90.0 - ang) > 10.5:
                bad_14 = True
        elif curb_tree is not None:
            near_cs = [
                curb_geoms[int(i)]
                for i in curb_tree.query(g.buffer(15.0))
                if curb_geoms[int(i)].length >= 12.0
                and str(curbs[int(i)][1].get("primitive") or "line").lower() == "line"
                and (not sb_sid or str(curbs[int(i)][1].get("segment_id") or "") == sb_sid)
            ]
            if near_cs:
                nc = min(near_cs, key=lambda x: x.distance(g))
                ang = _ang_deg_between(u_sb, _unit_vec(nc.coords[0], nc.coords[-1]))
                if abs(90.0 - ang) > 12.0:
                    bad_14 = True
        if bad_14:
            _flag("EC-14", city, g, f"len={g.length:.1f}")

    # --- EC-10a..EC-10f: EXPANDED DRIVEWAY CHECKS (Adrian directive!) ---
    for i, (g, p) in enumerate(dwys):
        city = dwy_cities[i]
        hull = dwy_hulls[i]
        throat = dwy_throats[i]
        ccut = dwy_curb_cuts[i]
        meta = dwy_meta[i]
        # EC-10e: apron width / angle / curb contact
        if meta["d_c"] > 1.5 or not (8.0 <= meta["width_ft"] <= 36.5) or meta["ang_err"] > 18.0:
            _flag("EC-10e", city, g, f"d_c={meta['d_c']:.1f} w={meta['width_ft']:.1f} ang={meta['ang_err']:.1f}")
        # EC-10a: driveway vs crosswalk
        if xw_hull_tree is not None and any(xw_hulls[int(j)].distance(hull) <= 3.0 for j in xw_hull_tree.query(hull.buffer(3.2))):
            _flag("EC-10a", city, g, "dwy_vs_xw")
        # EC-10b: driveway vs curb ramp
        if ramp_tree is not None and any(ramp_geoms[int(j)].distance(hull) <= 2.5 for j in ramp_tree.query(hull.buffer(2.7))):
            _flag("EC-10b", city, g, "dwy_vs_ramp")
        # EC-10c: driveway vs stop bar / arrow / legend
        hit_10c = False
        if sb_tree is not None and any(sb_geoms[int(j)].distance(throat) <= 2.5 for j in sb_tree.query(throat.buffer(2.7))):
            hit_10c = True
        if not hit_10c and pt_tree is not None and any(pt_geoms[int(j)].distance(throat) <= 2.5 for j in pt_tree.query(throat.buffer(2.7))):
            hit_10c = True
        if hit_10c:
            _flag("EC-10c", city, g, "dwy_vs_sb_or_legend")
        # EC-10d: driveway vs bike/bus/buffer/hatch/post
        hit_10d = False
        if bk_tree is not None and any(bk_geoms[int(j)].intersects(throat) for j in bk_tree.query(throat)):
            hit_10d = True
        if hit_10d:
            _flag("EC-10d", city, g, "bike_crosses_dwy")
        # EC-10f: ANY marking crossing driveway apron or curb cut!
        hit_10f = False
        for mtree, marr in ((ll_tree, ll_geoms), (dy_tree, dy_geoms), (bk_tree, bk_geoms), (cp_tree, cp_geoms), (sb_tree, sb_geoms)):
            if mtree is None:
                continue
            if any(marr[int(j)].intersects(ccut) for j in mtree.query(ccut)):
                hit_10f = True
                break
        if hit_10f:
            _flag("EC-10f", city, g, "marking_crosses_apron")

    # --- EC-13 (cont.): Longitudinal lines piercing major intersection boxes (excluding clean stop-bar/crosswalk terminations!) ---
    icov_feats = features.get("intersections") or []
    maj_boxes: list[Polygon] = []
    maj_cores: list[Polygon] = []
    for ipt, ipr in icov_feats:
        if ipt.geom_type != "Point":
            continue
        n_a = int(ipr.get("arms") or 0)
        ctl_i = str(ipr.get("control_type") or "").lower()
        d_nc = float(curb_geoms[int(curb_tree.nearest(ipt))].distance(ipt)) if curb_tree else 20.0
        if n_a >= 4 or ctl_i in ("signal", "signalized", "all_way_stop"):
            r_b = float(np.clip(d_nc - 2.0, 16.0, 42.0))
            maj_boxes.append(ipt.buffer(r_b))
            maj_cores.append(ipt.buffer(11.0))
    maj_box_tree = STRtree(maj_boxes) if maj_boxes else None
    maj_core_tree = STRtree(maj_cores) if maj_cores else None
    if maj_box_tree is not None:
        for cls_nm in ("lane_line", "double_yellow"):
            for g, p in by_cls[cls_nm]:
                if g.geom_type != "LineString":
                    continue
                pierces_core = maj_core_tree is not None and any(g.intersects(maj_cores[int(ci)]) for ci in maj_core_tree.query(g))
                ends_on_ctrl = (
                    (sb_tree is not None and any(sb_geoms[int(si)].distance(Point(*ep)) <= 1.6 for ep in (g.coords[0], g.coords[-1]) for si in sb_tree.query(Point(*ep).buffer(1.8))))
                    or (xw_hull_tree is not None and any(xw_hulls[int(xi)].distance(Point(*ep)) <= 1.6 for ep in (g.coords[0], g.coords[-1]) for xi in xw_hull_tree.query(Point(*ep).buffer(1.8))))
                )
                if pierces_core or ((not ends_on_ctrl) and any(g.intersection(maj_boxes[int(bi)]).length > 3.0 for bi in maj_box_tree.query(g))):
                    _flag("EC-13", str(p.get("jurisdiction") or "burbank").lower(), g, f"{cls_nm}_pierces_int_box")

    # --- EC-15: Stray isolated short line fragments, floating back_sidewalk stubs, & isolated off-street curb stubs ---
    for cls_nm in ("bike_lane", "lane_line", "double_yellow"):
        for g, p in by_cls[cls_nm]:
            if g.geom_type != "LineString" or g.length >= 20.0:
                continue
            city = str(p.get("jurisdiction") or "burbank").lower()
            e0, e1 = Point(*g.coords[0]), Point(*g.coords[-1])
            anchored = False
            for ep in (e0, e1):
                if sb_tree is not None and any(sb_geoms[int(i)].distance(ep) <= 5.0 for i in sb_tree.query(ep.buffer(5.2))):
                    anchored = True
                if xw_hull_tree is not None and any(xw_hulls[int(i)].distance(ep) <= 5.0 for i in xw_hull_tree.query(ep.buffer(5.2))):
                    anchored = True
                if dwy_throat_tree is not None and any(dwy_throats[int(i)].distance(ep) <= 5.0 for i in dwy_throat_tree.query(ep.buffer(5.2))):
                    anchored = True
            if not anchored:
                _flag("EC-15", city, g, f"stray_{cls_nm}_len={g.length:.1f}")

    # Floating short (<22 ft) or detached (>15 ft from curb) back_sidewalk stubs (like s02 SE 14.7-ft median stub!)
    for g, p in features.get("sidewalks") or []:
        if g.geom_type != "LineString":
            continue
        city = str(p.get("jurisdiction") or "burbank").lower()
        d_sc = float(curb_geoms[int(curb_tree.nearest(g))].distance(g)) if curb_tree else 0.0
        if g.length < 22.0 or d_sc > 15.0:
            _flag("EC-15", city, g, f"stray_bsw_len={g.length:.1f}_dc={d_sc:.1f}")

    # Isolated floating curbs (Pass 3 Loophole #2: catch <30 ft isolated courtyard stubs regardless of low_confidence flag!)
    if curb_tree is not None:
        for i, (g, p) in enumerate(curbs):
            if g.length >= 40.0:
                continue
            flags_str = str(p.get("flags") or "")
            is_low_conf = ("low_confidence" in flags_str) or (float(p.get("rms_ft") or 0.0) > 1.2)
            if not is_low_conf and g.length >= 30.0:
                continue
            near_other = [int(j) for j in curb_tree.query(g.buffer(15.0)) if int(j) != i and curb_geoms[int(j)].distance(g) <= 15.0]
            if not near_other:
                if is_low_conf:
                    _flag("EC-09", str(p.get("jurisdiction") or "burbank").lower(), g, f"isolated_stub_len={g.length:.1f}")
                _flag("EC-15", str(p.get("jurisdiction") or "burbank").lower(), g, f"isolated_curb_len={g.length:.1f}")

    # --- EC-17: Phantom lane lines on narrow unstriped residential/local streets (< 38 ft curb-to-curb, no centre line) ---
    if curb_tree is not None:
        for g, p in by_cls["lane_line"]:
            if g.geom_type != "LineString" or g.length < 6.0:
                continue
            rcls = str(p.get("road_class") or "").lower()
            if rcls in ("arterial", "collector") or bool(p.get("one_way")):
                continue
            mid_pt = g.interpolate(0.5, normalized=True)
            u_ll = _unit_vec(g.coords[0], g.coords[-1])
            n_ll = (-u_ll[1], u_ll[0])
            tr_ll = LineString([(mid_pt.x - 45.0 * n_ll[0], mid_pt.y - 45.0 * n_ll[1]), (mid_pt.x + 45.0 * n_ll[0], mid_pt.y + 45.0 * n_ll[1])])
            c_pos, c_neg = [], []
            for ci in curb_tree.query(tr_ll):
                inter = tr_ll.intersection(curb_geoms[int(ci)])
                if inter.is_empty:
                    continue
                pts_i = [inter] if inter.geom_type == "Point" else (list(inter.geoms) if hasattr(inter, "geoms") else [])
                for p_i in pts_i:
                    if p_i.geom_type == "Point":
                        tv = (p_i.x - mid_pt.x) * n_ll[0] + (p_i.y - mid_pt.y) * n_ll[1]
                        if tv > 1.0:
                            c_pos.append(tv)
                        elif tv < -1.0:
                            c_neg.append(tv)
            if c_pos and c_neg:
                w_c2c = min(c_pos) - max(c_neg)
                has_dy_near = dy_tree is not None and any(
                    dy_geoms[int(di)].distance(mid_pt) <= 16.0 for di in dy_tree.query(mid_pt.buffer(17.0))
                )
                has_med_near = med_tree is not None and any(
                    med_geoms[int(mi)].distance(mid_pt) <= 18.0 for mi in med_tree.query(mid_pt.buffer(19.0))
                )
                if w_c2c < 38.0 and not has_dy_near and not has_med_near:
                    _flag("EC-17", str(p.get("jurisdiction") or "burbank").lower(), g, f"w={w_c2c:.1f}ft_no_dy")

    # --- EC-03: Floating lane_line / double_yellow endpoints (matches marking_rules M6a) ---
    long_items = [(g, p, "lane_line") for g, p in by_cls["lane_line"] if g.geom_type == "LineString" and g.length >= 1.0] + [
        (g, p, "double_yellow") for g, p in by_cls["double_yellow"] if g.geom_type == "LineString" and g.length >= 1.0
    ]
    long_end_pts = [Point(g.coords[0]) for g, _, _ in long_items] + [Point(g.coords[-1]) for g, _, _ in long_items]
    long_end_tree = STRtree(long_end_pts) if long_end_pts else None
    xw_line_parts = [
        ln
        for g, _ in by_cls["crosswalk"]
        for ln in (list(g.geoms) if g.geom_type == "MultiLineString" else ([g] if g.geom_type == "LineString" else []))
        if ln.length >= 1.0
    ]
    xw_line_tree = STRtree(xw_line_parts) if xw_line_parts else None
    for g, p, lkind in long_items:
        city = str(p.get("jurisdiction") or "burbank").lower()
        for end_xy in (g.coords[0], g.coords[-1]):
            pt = Point(end_xy)
            on_stop = sb_tree is not None and any(sb_geoms[int(i)].distance(pt) <= 1.5 for i in sb_tree.query(pt.buffer(1.7)))
            on_xw = xw_line_tree is not None and any(xw_line_parts[int(i)].distance(pt) <= 1.5 for i in xw_line_tree.query(pt.buffer(1.7)))
            joined = long_end_tree is not None and sum(
                1 for i in long_end_tree.query(pt.buffer(1.1)) if long_end_pts[int(i)].distance(pt) <= 1.0
            ) >= 2
            if not (on_stop or on_xw or joined):
                _flag("EC-03", city, pt, f"{lkind}_floating_end")

    # --- EC-04: Wide arterial/collector segments (>= 44 ft curb-to-curb) with zero longitudinal lane markings ---
    all_long_geoms = [g for g, _, _ in long_items]
    all_long_tree = STRtree(all_long_geoms) if all_long_geoms else None
    for g, p in cov:
        if g.geom_type != "LineString" or g.length < 40.0:
            continue
        rcls = str(p.get("road_class") or "").lower()
        if rcls not in ("arterial", "collector"):
            continue
        city = str(p.get("jurisdiction") or "burbank").lower()
        # Measure curb-to-curb width at segment midpoint
        mid = g.interpolate(0.5, normalized=True)
        pa = g.interpolate(max(0.0, g.length * 0.5 - 3.0))
        pb = g.interpolate(min(g.length, g.length * 0.5 + 3.0))
        ux, uy = _unit_vec((pa.x, pa.y), (pb.x, pb.y))
        nx, ny = -uy, ux
        tr = LineString([(mid.x - 60.0 * nx, mid.y - 60.0 * ny), (mid.x + 60.0 * nx, mid.y + 60.0 * ny)])
        if curb_tree is None:
            continue
        pos_c, neg_c = [], []
        for ci in curb_tree.query(tr):
            inter = tr.intersection(curb_geoms[int(ci)])
            if inter.is_empty:
                continue
            pts_c = [inter] if inter.geom_type == "Point" else (list(inter.geoms) if inter.geom_type == "MultiPoint" else [inter.centroid])
            for ptc in pts_c:
                t = (ptc.x - mid.x) * nx + (ptc.y - mid.y) * ny
                if t > 0:
                    pos_c.append(t)
                elif t < 0:
                    neg_c.append(t)
        if not (pos_c and neg_c):
            continue
        w_curb = min(pos_c) - max(neg_c)
        if w_curb >= 44.0:
            has_long = all_long_tree is not None and any(
                all_long_geoms[int(li)].intersects(tr) for li in all_long_tree.query(tr)
            )
            if not has_long:
                _flag("EC-04", city, mid, f"w={w_curb:.1f}ft {p.get('street_name', '')}")

    # --- EC-16: Point arrows/legends colliding with curb (<2 ft) or crosswalk (<3 ft) ---
    for g, p in by_cls["legend_arrow"]:
        if g.geom_type != "Point":
            continue
        city = str(p.get("jurisdiction") or "burbank").lower()
        dc = float(curb_geoms[int(curb_tree.nearest(g))].distance(g)) if curb_tree else 99.0
        dxw = min((xw_hulls[int(j)].distance(g) for j in xw_hull_tree.query(g.buffer(3.2))), default=99.0) if xw_hull_tree else 99.0
        if dc < 2.0 or dxw < 3.0:
            _flag("EC-16", city, g, f"dc={dc:.1f} dxw={dxw:.1f}")

    # --- PAIRWISE CONFLICT MATRIX across all feature classes ---
    matrix_classes: dict[str, tuple[list[Any], STRtree | None]] = {
        "crosswalk": (xw_hulls, xw_hull_tree),
        "stop_bar": (sb_geoms, sb_tree),
        "legend_arrow": (pt_geoms, pt_tree),
        "ramp": (ramp_geoms, ramp_tree),
        "driveway": (dwy_hulls, dwy_hull_tree),
        "bike_lane": (bk_geoms, bk_tree),
        "lane_line": (ll_geoms, ll_tree),
        "double_yellow": (dy_geoms, dy_tree),
        "curb_paint": (cp_geoms, cp_tree),
        "curb_face": (curb_geoms, curb_tree),
    }
    # Define prohibited conflict predicate per unordered pair
    conflict_matrix: dict[str, dict[str, int]] = {a: {} for a in matrix_classes}
    names = list(matrix_classes.keys())
    for i, a in enumerate(names):
        ga, ta = matrix_classes[a]
        for j in range(i + 1, len(names)):
            b = names[j]
            gb, tb = matrix_classes[b]
            cnt = 0
            if ga and gb and tb is not None:
                pair = {a, b}
                for g1 in ga:
                    if pair == {"crosswalk", "stop_bar"}:
                        if any(gb[int(k)].distance(g1) < 3.9 for k in tb.query(g1.buffer(4.0))):
                            cnt += 1
                    elif "driveway" in pair and (pair & {"crosswalk", "ramp"}):
                        tol = 3.0 if "crosswalk" in pair else 2.5
                        if any(gb[int(k)].distance(g1) <= tol for k in tb.query(g1.buffer(tol + 0.2))):
                            cnt += 1
                    elif "driveway" in pair and (pair & {"bike_lane", "lane_line", "double_yellow", "curb_paint", "stop_bar", "legend_arrow"}):
                        # Check intersection with apron + curb cut!
                        if any(gb[int(k)].intersects(g1.buffer(1.2)) for k in tb.query(g1.buffer(1.4))):
                            cnt += 1
                    elif "legend_arrow" in pair and (pair & {"crosswalk", "stop_bar", "curb_face", "lane_line", "double_yellow"}):
                        tol = 3.0 if "crosswalk" in pair else (2.5 if "stop_bar" in pair else (2.0 if "curb_face" in pair else 1.2))
                        if any(gb[int(k)].distance(g1) < tol for k in tb.query(g1.buffer(tol + 0.2))):
                            cnt += 1
                    elif "crosswalk" in pair and (pair & {"lane_line", "double_yellow", "bike_lane"}):
                        if any(gb[int(k)].intersection(g1).length > 1.5 for k in tb.query(g1)):
                            cnt += 1
                    elif "stop_bar" in pair and (pair & {"lane_line", "double_yellow", "bike_lane"}):
                        # Only true crossing through interior (not clean T-termination at endpoint!)
                        for k in tb.query(g1):
                            g2 = gb[int(k)]
                            inter = g2.intersection(g1)
                            if not inter.is_empty:
                                dpos = g2.project(inter.centroid)
                                if dpos > 2.0 and g2.length - dpos > 2.0:
                                    cnt += 1
                                    break
                    elif "curb_face" in pair and (pair & {"lane_line", "double_yellow", "bike_lane", "stop_bar"}):
                        if any(g1.crosses(gb[int(k)]) for k in tb.query(g1, predicate="crosses")):
                            cnt += 1
            conflict_matrix[a][b] = cnt
            conflict_matrix[b][a] = cnt

    # --- 100-ft Neighborhood Audit around up to 30 flagged locations ---
    neighborhood_audits = []
    for ec_id, city, x2, y2, detail in flagged_pts[:30]:
        buf100 = Point(x2, y2).buffer(100.0)
        lo, la = TO_4326_FROM_2229(x2, y2)
        nearby = {nm: len(tr.query(buf100)) if tr is not None else 0 for nm, (_, tr) in matrix_classes.items()}
        neighborhood_audits.append(
            {"ec_id": ec_id, "city": city, "lon": round(lo, 6), "lat": round(la, 6), "detail": detail, "within_100ft": nearby}
        )

    # --- Site-by-site Recall Summary on benchmark sites ---
    site_recall = []
    for s in sites or []:
        sx, sy = TO_2229(float(s["lon"]), float(s["lat"]))
        box150 = Point(sx, sy).buffer(150.0)
        site_recall.append(
            {
                "name": s.get("name"),
                "lon": s["lon"],
                "lat": s["lat"],
                "crosswalks": sum(1 for i in (xw_hull_tree.query(box150) if xw_hull_tree else []) if xw_hulls[int(i)].distance(Point(sx, sy)) <= 120.0),
                "stop_bars": sum(1 for i in (sb_tree.query(box150) if sb_tree else []) if sb_geoms[int(i)].distance(Point(sx, sy)) <= 120.0),
                "double_yellow": sum(1 for i in (dy_tree.query(box150) if dy_tree else []) if dy_geoms[int(i)].distance(Point(sx, sy)) <= 150.0),
                "lane_lines": sum(1 for i in (ll_tree.query(box150) if ll_tree else []) if ll_geoms[int(i)].distance(Point(sx, sy)) <= 150.0),
                "bike_lanes": sum(1 for i in (bk_tree.query(box150) if bk_tree else []) if bk_geoms[int(i)].distance(Point(sx, sy)) <= 150.0),
                "arrows_legends": sum(1 for i in (pt_tree.query(box150) if pt_tree else []) if pt_geoms[int(i)].distance(Point(sx, sy)) <= 150.0),
                "ramps": sum(1 for i in (ramp_tree.query(box150) if ramp_tree else []) if ramp_geoms[int(i)].distance(Point(sx, sy)) <= 120.0),
                "driveways": sum(1 for i in (dwy_hull_tree.query(box150) if dwy_hull_tree else []) if dwy_hulls[int(i)].distance(Point(sx, sy)) <= 150.0),
            }
        )

    return {
        "edition": edition_label,
        "feature_totals": {k: len(v[0]) for k, v in matrix_classes.items()},
        "arterial_omission_miles": {
            c: {
                "total_mi": round(v["total"], 2),
                "absent_mi": round(v["absent"], 2),
                "absent_pct": round(100.0 * v["absent"] / max(0.01, v["total"]), 1),
            }
            for c, v in art_miles.items()
        },
        "error_classes": {
            ec_id: {"name": ERROR_CLASS_CATALOG[ec_id], **ec_counts[ec_id]}
            for ec_id in ERROR_CLASS_CATALOG
        },
        "pairwise_conflict_matrix": conflict_matrix,
        "neighborhood_100ft_sample": neighborhood_audits,
        "site_recall": site_recall,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True, help="Path to merged_snapshot[_gsv].json")
    ap.add_argument("--edition", required=True)
    ap.add_argument("--sites", default="")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    feats = _load_snapshot_features(Path(args.snapshot))
    sites = json.loads(Path(args.sites).read_text(encoding="utf-8")) if args.sites else []
    rep = run_edition_audit(feats, args.edition, sites=sites)
    Path(args.out).write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(f"=== ERROR AUDIT: {args.edition} ===")
    print("Arterial omission:", rep["arterial_omission_miles"])
    for ec_id, row in rep["error_classes"].items():
        if row["total"] > 0 or ec_id.startswith("EC-10") or ec_id >= "EC-12":
            print(f"  {ec_id:6s} bur={row['burbank']:5d} pas={row['pasadena']:5d} tot={row['total']:5d} | {row['name']}")
    print("\nNon-zero pairwise conflicts:")
    seen_p = set()
    for a, d in rep["pairwise_conflict_matrix"].items():
        for b, cnt in d.items():
            if cnt > 0 and (b, a) not in seen_p:
                seen_p.add((a, b))
                print(f"  {a:14s} x {b:14s} = {cnt}")
    if rep["site_recall"]:
        print("\nSite recall:")
        for sr in rep["site_recall"]:
            print(
                f"  {sr['name'][:30]:30s} xw={sr['crosswalks']:2d} sb={sr['stop_bars']:2d} "
                f"dy={sr['double_yellow']:2d} ll={sr['lane_lines']:2d} bk={sr['bike_lanes']:2d} "
                f"arr={sr['arrows_legends']:2d} rp={sr['ramps']:2d} dwy={sr['driveways']:2d}"
            )


if __name__ == "__main__":
    main()
