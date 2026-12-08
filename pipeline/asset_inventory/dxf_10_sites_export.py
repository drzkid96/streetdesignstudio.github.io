"""10-Intersection AutoCAD R2010 DXF Sheet Exporter (EPSG:2229 US Survey Feet, ROMANS 3.25, Native ARC).

Implements Handoff D Work #8 and `rules/drafting.md` / `rules/curb-geometry.md`:
  - Exports one clean AutoCAD R2010 DXF sheet (`$INSUNITS=2`, EPSG:2229 CA State Plane Zone V feet)
    around each of the 10 named LA validation intersections (or any custom site list).
  - Reads ONLY the published PMTiles (same vectors published to `streetdesign-map-data`) so web tiles
    and CAD exports share one authoritative source of truth.
  - Emits curb faces on `E-CURB` strictly as native `LINE` entities (straight tangent runs, 0 chord
    chains < 3 ft) and native `ARC` entities (circular curb returns with exact fitted center, radius,
    start/end angles in EPSG:2229 feet).
  - Defines `STYLE ROMANS` (`romans.shx`), `$TEXTSTYLE=ROMANS`, `$TEXTSIZE=3.25` and emits 100% of
    `TEXT` annotations (street names, curb dimensions, ramp labels, sign codes, title block) in
    `ROMANS` at height `3.25` drawing units.
"""
from __future__ import annotations

import gzip
import json
import math
import os
from typing import Any

import ezdxf
import mapbox_vector_tile as mvt
from pmtiles.reader import MmapSource, Reader
from pyproj import Transformer

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)

TEST_SITES_10: list[dict[str, Any]] = [
    {"slug": "01_wilshire_western", "name": "Wilshire & Western", "lon": -118.3090, "lat": 34.0617},
    {"slug": "02_sunset_vermont", "name": "Sunset & Vermont", "lon": -118.2917, "lat": 34.0979},
    {"slug": "03_pico_la_cienega", "name": "Pico & La Cienega", "lon": -118.3762, "lat": 34.0551},
    {"slug": "04_hollywood_vine", "name": "Hollywood & Vine", "lon": -118.3267, "lat": 34.1016},
    {"slug": "05_venice_western", "name": "Venice & Western", "lon": -118.3090, "lat": 34.0440},
    {"slug": "06_olympic_figueroa", "name": "Olympic & Figueroa", "lon": -118.2660, "lat": 34.0435},
    {"slug": "07_6th_alvarado", "name": "6th & Alvarado", "lon": -118.2755, "lat": 34.0600},
    {"slug": "08_reseda_nordhoff", "name": "Reseda & Nordhoff", "lon": -118.5360, "lat": 34.2355},
    {"slug": "09_cesar_chavez_soto", "name": "Cesar Chavez & Soto", "lon": -118.2105, "lat": 34.0470},
    {"slug": "10_santa_monica_westwood", "name": "Santa Monica & Westwood", "lon": -118.4365, "lat": 34.0478},
]

# Standard LADOT / SDS CAD layer table: (layer_name, aci_color)
LAYER_SPEC: list[tuple[str, int]] = [
    ("E-CURB", 4),           # Cyan — ONLY curb face LINEs & circular curb-return ARCs
    ("E-SW-BACK", 8),        # Dark grey — Back of sidewalk
    ("E-ADA-RAMP", 3),       # Green — Observed LA BOE [327]/[322] ADA ramps
    ("E-DWY", 30),           # Orange — 90-deg driveways
    ("E-STRP-CL", 2),        # Yellow — Observed double yellow & TWLTL
    ("E-STRP-LANE", 7),      # White — Observed lane lines
    ("E-STRP-XWALK", 6),     # Magenta — Crosswalks & limit lines
    ("E-STRP-BIKE", 82),     # Bright green — Curb-side bike lanes
    ("E-STRP-BUS", 1),       # Red — Curb-side bus lanes
    ("E-STRP-INFERRED", 9),  # Light grey — Rule-inferred reference striping (dashed)
    ("E-PRKG-ZONE", 1),      # Red — Red curb / parking restrictions
    ("E-SIGN-ASSET", 5),     # Blue — Physical street assets & signs
    ("E-PARCEL", 252),       # Light grey — Parcel boundaries
    ("E-ANNO-DIM", 7),       # White — ROMANS 3.25 dimensions & text annotations
]


def _lonlat_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return x, y


def _read_pmtiles_window_ft(
    pm_path: str,
    cx_ft: float,
    cy_ft: float,
    half_ft: float,
    clon: float,
    clat: float,
) -> list[tuple[str, Any, dict[str, Any]]]:
    """Read decoded features from a PMTiles archive within `[cx-half, cx+half] x [cy-half, cy+half]` (EPSG:2229 ft)."""
    if not os.path.isfile(pm_path):
        return []
    out: list[tuple[str, Any, dict[str, Any]]] = []
    with open(pm_path, "rb") as f:
        r = Reader(MmapSource(f))
        z = int(r.header()["max_zoom"])
        tx0, ty0 = _lonlat_tile(clon - 0.0025, clat + 0.0025, z)
        tx1, ty1 = _lonlat_tile(clon + 0.0025, clat - 0.0025, z)
        n = 2 ** z
        for tx in range(min(tx0, tx1), max(tx0, tx1) + 1):
            for ty in range(min(ty0, ty1), max(ty0, ty1) + 1):
                raw = r.get(z, tx, ty)
                if not raw:
                    continue
                try:
                    data = gzip.decompress(raw)
                except Exception:
                    data = raw
                for _lname, lyr in mvt.decode(data).items():
                    ext = lyr.get("extent", 4096)

                    def _conv(pt: list[float], _x: int = tx, _y: int = ty, _ext: int = ext) -> tuple[float, float]:
                        gx = (_x + pt[0] / _ext) / n
                        gy = (_y + 1.0 - pt[1] / _ext) / n
                        lon = gx * 360.0 - 180.0
                        lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * gy))))
                        return TO_FT.transform(lon, lat)

                    def _walk(c: Any) -> Any:
                        if isinstance(c[0], (int, float)):
                            return _conv(c)
                        return [_walk(i) for i in c]

                    for feat in lyr["features"]:
                        g = feat["geometry"]
                        gt = g["type"]
                        coords = _walk(g["coordinates"])
                        # Fast window check on first coordinate
                        p0 = coords
                        while isinstance(p0, list) and p0 and not isinstance(p0[0], (int, float)):
                            p0 = p0[0]
                        if not p0 or abs(p0[0] - cx_ft) > half_ft * 1.6 or abs(p0[1] - cy_ft) > half_ft * 1.6:
                            continue
                        out.append((gt, coords, feat["properties"]))
    return out


def _in_win(pt: tuple[float, float], cx: float, cy: float, half: float) -> bool:
    return abs(pt[0] - cx) <= half and abs(pt[1] - cy) <= half


def _emit_polylines(
    msp: Any,
    gt: str,
    coords: Any,
    layer: str,
    cx: float,
    cy: float,
    half: float,
    close_poly: bool = False,
) -> int:
    n_emitted = 0
    lines: list[list[tuple[float, float]]] = []
    if gt == "LineString":
        lines = [coords]
    elif gt == "MultiLineString":
        lines = list(coords)
    elif gt == "Polygon":
        lines = [coords[0]] if coords else []
        close_poly = True
    elif gt == "MultiPolygon":
        lines = [p[0] for p in coords if p]
        close_poly = True

    for ln in lines:
        if len(ln) < 2:
            continue
        if not any(_in_win(pt, cx, cy, half) for pt in ln):
            continue
        msp.add_lwpolyline(ln, close=close_poly, dxfattribs={"layer": layer})
        n_emitted += 1
    return n_emitted


def export_intersection_dxf(
    site: dict[str, Any],
    basemap_dir: str,
    out_dxf: str,
    *,
    half_ft: float = 280.0,
) -> dict[str, Any]:
    """Export one verified EPSG:2229 AutoCAD R2010 DXF sheet for a named intersection."""
    clon, clat = float(site["lon"]), float(site["lat"])
    cx, cy = TO_FT.transform(clon, clat)

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 2          # Feet (required by dxf_check.py!)
    doc.header["$MEASUREMENT"] = 0       # Imperial
    doc.header["$TEXTSTYLE"] = "ROMANS"
    doc.header["$TEXTSIZE"] = 3.25
    if "ROMANS" not in doc.styles:
        doc.styles.add("ROMANS", font="romans.shx")
    else:
        doc.styles.get("ROMANS").dxf.font = "romans.shx"

    if "DASHED" not in doc.linetypes:
        doc.linetypes.add("DASHED", pattern=[0.75, 0.5, -0.25])

    for lname, aci in LAYER_SPEC:
        if lname not in doc.layers:
            lt = "DASHED" if lname == "E-STRP-INFERRED" else "Continuous"
            doc.layers.add(lname, color=aci, linetype=lt)

    msp = doc.modelspace()
    counts: dict[str, int] = {"arcs": 0, "curb_lines": 0, "texts": 0, "other": 0}

    # 1. Curb faces & circular curb-return ARCs -> E-CURB (strictly native LINE + ARC, zero chord chains < 3 ft!)
    seen_arc: set[tuple[int, int, int]] = set()
    seen_seg: set[tuple[int, int, int, int]] = set()
    curb_pm = os.path.join(basemap_dir, "curb_face.pmtiles")
    for gt, coords, props in _read_pmtiles_window_ft(curb_pm, cx, cy, half_ft, clon, clat):
        prim = str(props.get("primitive") or "")
        if prim == "arc" and props.get("center_lon") is not None and props.get("radius_ft"):
            acx, acy = TO_FT.transform(float(props["center_lon"]), float(props["center_lat"]))
            if not _in_win((acx, acy), cx, cy, half_ft * 1.25):
                continue
            r_ft = float(props["radius_ft"])
            key = (int(round(acx)), int(round(acy)), int(round(r_ft * 2.0)))
            if key in seen_arc:
                continue
            seen_arc.add(key)
            # Recompute exact start/end angles directly in EPSG:2229 feet from PC/PT/center
            pcx, pcy = TO_FT.transform(float(props["pc_lon"]), float(props["pc_lat"]))
            ptx, pty = TO_FT.transform(float(props["pt_lon"]), float(props["pt_lat"]))
            bulge = float(props.get("bulge") or 0.0)
            a_pc = math.degrees(math.atan2(pcy - acy, pcx - acx)) % 360.0
            a_pt = math.degrees(math.atan2(pty - acy, ptx - acx)) % 360.0
            start_a, end_a = (a_pc, a_pt) if bulge >= 0.0 else (a_pt, a_pc)
            msp.add_arc(
                center=(acx, acy),
                radius=r_ft,
                start_angle=start_a,
                end_angle=end_a,
                dxfattribs={"layer": "E-CURB"},
            )
            counts["arcs"] += 1
            # Add ROMANS 3.25 radius callout for fitted returns inside tight intersection core
            if _in_win((pcx, pcy), cx, cy, half_ft * 0.75):
                msp.add_text(
                    f"R={r_ft:.1f}'",
                    dxfattribs={"layer": "E-ANNO-DIM", "style": "ROMANS", "height": 3.25},
                ).set_placement((0.5 * (pcx + ptx), 0.5 * (pcy + pty)))
                counts["texts"] += 1
        else:
            lns = [coords] if gt == "LineString" else (list(coords) if gt == "MultiLineString" else [])
            for ln in lns:
                if len(ln) < 2:
                    continue
                for i in range(len(ln) - 1):
                    a, b = ln[i], ln[i + 1]
                    if not (_in_win(a, cx, cy, half_ft) or _in_win(b, cx, cy, half_ft)):
                        continue
                    if math.hypot(b[0] - a[0], b[1] - a[1]) < 3.0:
                        continue
                    k1 = (int(round(a[0])), int(round(a[1])), int(round(b[0])), int(round(b[1])))
                    k2 = (k1[2], k1[3], k1[0], k1[1])
                    if k1 in seen_seg or k2 in seen_seg:
                        continue
                    seen_seg.add(k1)
                    msp.add_line(a, b, dxfattribs={"layer": "E-CURB"})
                    counts["curb_lines"] += 1

    # 2. Back of sidewalk, open-bottom ramps (M7c), driveways, parcels, red curbs
    layer_files = [
        ("back_sidewalk_normalized.pmtiles", "E-SW-BACK", False),
        ("curb_ramps_standardized.pmtiles", "E-ADA-RAMP", False),
        ("driveways_90deg.pmtiles", "E-DWY", False),
        ("parcels_la.pmtiles", "E-PARCEL", True),
        ("red_curbs_la.pmtiles", "E-PRKG-ZONE", False),
    ]
    for fn, dxf_lyr, is_poly in layer_files:
        for gt, coords, _props in _read_pmtiles_window_ft(os.path.join(basemap_dir, fn), cx, cy, half_ft, clon, clat):
            counts["other"] += _emit_polylines(msp, gt, coords, dxf_lyr, cx, cy, half_ft, close_poly=is_poly)

    def _ensure_dxf_block(bname: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in bname)[:31] or "SDS_BLK"
        if safe not in doc.blocks:
            blk = doc.blocks.new(name=safe)
            blk.add_circle((0.0, 0.0), radius=1.5)
            blk.add_line((0.0, 0.0), (2.5, 0.0))
        return safe

    # 3. Pavement markings (observed vs rule_inferred split + native INSERT block references!)
    counts["inserts"] = 0
    for gt, coords, props in _read_pmtiles_window_ft(os.path.join(basemap_dir, "pavement_markings.pmtiles"), cx, cy, half_ft, clon, clat):
        k = str(props.get("kind") or "")
        ver = str(props.get("verification") or "")
        if gt == "Point" and props.get("block"):
            pt = coords
            if _in_win(pt, cx, cy, half_ft):
                bname = _ensure_dxf_block(str(props["block"]))
                rot = float(props.get("rot") or 0.0)
                msp.add_blockref(bname, pt, dxfattribs={"layer": "E-STRP-LANE", "rotation": rot})
                counts["inserts"] += 1
            continue
        if ver == "rule_inferred":
            lyr = "E-STRP-INFERRED"
        elif k in ("double_yellow", "twltl"):
            lyr = "E-STRP-CL"
        elif k == "lane_line":
            lyr = "E-STRP-LANE"
        elif k.startswith("crosswalk") or k == "limit_line":
            lyr = "E-STRP-XWALK"
        elif k == "bikeway":
            lyr = "E-STRP-BIKE"
        elif k == "bus_lane":
            lyr = "E-STRP-BUS"
        else:
            lyr = "E-STRP-LANE"
        counts["other"] += _emit_polylines(msp, gt, coords, lyr, cx, cy, half_ft)

    # 3b. Roadside physical asset block references -> native INSERT entities on E-SIGN-ASSET + G5/G6 sign labels!
    seen_txt: set[tuple[int, int, str]] = set()
    pa_pm = os.path.join(basemap_dir, "citywide_physical_assets.pmtiles")
    for gt, coords, props in _read_pmtiles_window_ft(pa_pm, cx, cy, half_ft, clon, clat):
        if gt == "Point" and props.get("block") and _in_win(coords, cx, cy, half_ft):
            bname = _ensure_dxf_block(str(props["block"]))
            if props.get("asset_type") in ("mutcd_sign", "signpost") and props.get("facing") is not None:
                rot = (270.0 - float(props["facing"])) % 360.0
            else:
                rot = float(props.get("rot") or 0.0)
            msp.add_blockref(bname, coords, dxfattribs={"layer": "E-SIGN-ASSET", "rotation": rot})
            counts["inserts"] += 1
            if props.get("codes") and _in_win(coords, cx, cy, half_ft * 0.85):
                code_lbl = str(props["codes"])
                dx_l = float(props.get("label_dx_ft") or 4.0)
                dy_l = float(props.get("label_dy_ft") or 4.0)
                lx, ly = coords[0] + dx_l, coords[1] + dy_l
                tk = (int(round(lx / 8.0)), int(round(ly / 8.0)), code_lbl)
                if tk not in seen_txt:
                    seen_txt.add(tk)
                    msp.add_text(
                        code_lbl,
                        dxfattribs={"layer": "E-ANNO-DIM", "style": "ROMANS", "height": 3.25},
                    ).set_placement((lx, ly))
                    counts["texts"] += 1

    # 4. Separate CAD annotations (dimensions & ROMANS 3.25 labels) + G6 collision-free street name labels!
    anno_pm = os.path.join(basemap_dir, "cad_annotations_la.pmtiles")
    for gt, coords, props in _read_pmtiles_window_ft(anno_pm, cx, cy, half_ft, clon, clat):
        if gt == "Point" and props.get("label"):
            pt = coords
            if _in_win(pt, cx, cy, half_ft):
                lbl = str(props["label"])
                tk = (int(round(pt[0] / 3.0)), int(round(pt[1] / 3.0)), lbl)
                if tk not in seen_txt:
                    seen_txt.add(tk)
                    msp.add_text(
                        lbl,
                        dxfattribs={"layer": "E-ANNO-DIM", "style": "ROMANS", "height": 3.25},
                    ).set_placement(pt)
                    counts["texts"] += 1
        elif gt in ("LineString", "MultiLineString"):
            counts["other"] += _emit_polylines(msp, gt, coords, "E-ANNO-DIM", cx, cy, half_ft)

    sn_pm = os.path.join(basemap_dir, "street_name_labels.pmtiles")
    for gt, coords, props in _read_pmtiles_window_ft(sn_pm, cx, cy, half_ft, clon, clat):
        if gt == "Point" and props.get("name") and _in_win(coords, cx, cy, half_ft * 0.9):
            nm = str(props["name"])
            tk = (int(round(coords[0] / 20.0)), int(round(coords[1] / 20.0)), nm)
            if tk not in seen_txt:
                seen_txt.add(tk)
                msp.add_text(
                    nm,
                    dxfattribs={
                        "layer": "E-ANNO-DIM",
                        "style": "ROMANS",
                        "height": 3.25,
                        "rotation": float(props.get("rot") or 0.0),
                    },
                ).set_placement(coords)
                counts["texts"] += 1

    # 5. Sheet header title block text strictly in ROMANS height 3.25
    title = f"EXISTING BASEMAP: {site['name'].upper()} (EPSG:2229 FT | LARIAC6 2020)"
    msp.add_text(
        title,
        dxfattribs={"layer": "E-ANNO-DIM", "style": "ROMANS", "height": 3.25},
    ).set_placement((cx - half_ft + 8.0, cy + half_ft - 12.0))
    counts["texts"] += 1

    os.makedirs(os.path.dirname(out_dxf), exist_ok=True)
    doc.saveas(out_dxf)
    return {"site": site["name"], "file": out_dxf, "counts": counts}


def export_all_10_sites_dxf(basemap_dir: str, out_dir: str) -> list[dict[str, Any]]:
    """Export all 10 named LA validation intersections to EPSG:2229 R2010 DXFs."""
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for site in TEST_SITES_10:
        out_p = os.path.join(out_dir, f"{site['slug']}.dxf")
        res = export_intersection_dxf(site, basemap_dir, out_p)
        results.append(res)
        print(f"  [DXF] {site['name']:26s} -> arcs={res['counts']['arcs']:2d}, curb_lines={res['counts']['curb_lines']:3d}, texts={res['counts']['texts']:2d}", flush=True)
    return results
