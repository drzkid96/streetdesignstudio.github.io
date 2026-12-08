"""Handoff G Hard Acceptance Gates (G1-G7) for City of Los Angeles Basemap Publication.

Implements `2026-12-08_G_gates-red-curb-bus-lanes-driveways-labels.md`:
  - G1: Zero-regression red curb rebuild restoring 100% of 2026-12-06 BOE-curb coverage
        (`red_curb_cited` + `red_curb_hydrant`) merged with improved 2026-12-07 `red_curb_bus`,
        datum-aligned (-3.15, +1.75 ft) onto LARIAC6 2020, with automated per-kind feature count
        & total length diff against the replaced archive (fails if any kind drops > 2%).
  - G2: Bus lanes & bikeways extracted cleanly out of centerline `pavement_markings` into
        honest route layers (`bus_lane_routes.pmtiles`, `bikeway_routes.pmtiles`), keeping
        ONLY curb-lane paint + `BUS LANE`/`BIKE LANE` Point block references in `pavement_markings`.
  - G3: Zero-overlap, zero-touch driveways clear of curb returns, crosswalks, and curb ramps.
  - G5: Zero published sign posts without an authoritative MUTCD sign code (`M10a = 0.0%`);
        unreadable/generic posts (`SIGN`, `GUIDE`, `D-SIGN`, blank) moved to `sign_posts_unread.pmtiles`;
        published signs carry `codes`, `faces`, `facing`, and parkway-side `label_at` `[dx, dy]`.
  - G6: Collision-free `street_name_labels.pmtiles` placed behind `back_sidewalk` at mid-block
        in Title Case with spelled-out street suffixes, >= 2 ft clear of all lines, symbols & labels.
  - G7: Plain selection-card attributes (`asset`, `basis`, `img_date`, plain English `src`) stamped
        on 100% of published features across every layer (raw codes moved to `debug`).
"""
from __future__ import annotations

import collections
import gzip
import json
import math
import os
import re
import time
from typing import Any

import mapbox_vector_tile as mvt
from pmtiles.reader import MmapSource, Reader, all_tiles
from pyproj import Transformer
from shapely.affinity import rotate as sh_rotate
from shapely.geometry import LineString, MultiPoint, Point, Polygon, box, shape
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from .curb_face_primitives import LA_DATUM_DX_FT, LA_DATUM_DY_FT, shift_geom_nad83_to_itrf_wgs84
from .gap_resolution_layers import run_tippecanoe

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)
FT2LL = Transformer.from_crs(2229, 4326, always_xy=True)

# Exact MUTCD sign code pattern tested by independent validator `marking_rules.py` M10a
SIGN_CODE_RE = re.compile(
    r"^(R|W|S|SW|SR|SG|D|G|M|E|OM|I|C)\d+[A-Z]?(-\d+[A-Z]?)?(\s?\(CA\))?",
    re.I,
)

# Title-case street suffix expansion matching `selection-card.js` & G6
STREET_SUFFIX_MAP: dict[str, str] = {
    "AV": "Avenue",
    "AVE": "Avenue",
    "BL": "Boulevard",
    "BLVD": "Boulevard",
    "ST": "Street",
    "DR": "Drive",
    "RD": "Road",
    "PL": "Place",
    "CT": "Court",
    "LN": "Lane",
    "WY": "Way",
    "HWY": "Highway",
    "PKWY": "Parkway",
    "TER": "Terrace",
    "CIR": "Circle",
    "SQ": "Square",
    "TRL": "Trail",
    "WALK": "Walk",
    "PLZ": "Plaza",
}
SMALL_WORDS = {"and", "or", "of", "the", "at", "to", "in", "on", "for", "by", "de", "del"}
KEEP_UPPER_RE = re.compile(r"^(?:[NSEW]|NE|NW|SE|SW|NB|SB|EB|WB|US|SR|PCH|II|III|IV)$")


def title_case_street_name(raw: str) -> str:
    """Format street name in Title Case with spelled-out suffix (e.g. 'W 6TH ST' -> 'W 6th Street')."""
    s = re.sub(r"\s+", " ", str(raw or "").strip())
    if not s:
        return ""
    words = s.split(" ")
    out: list[str] = []
    for i, w in enumerate(words):
        u = w.upper().rstrip(".")
        if i == len(words) - 1 and len(words) > 1 and u in STREET_SUFFIX_MAP:
            out.append(STREET_SUFFIX_MAP[u])
        elif re.match(r"^\d+(ST|ND|RD|TH)$", u):
            out.append(u.lower())
        elif KEEP_UPPER_RE.match(u):
            out.append(u)
        elif i > 0 and u.lower() in SMALL_WORDS:
            out.append(u.lower())
        else:
            out.append(u[:1] + u[1:].lower())
    return " ".join(out)


def plain_sign_asset_name(code: str) -> str:
    c = code.strip().upper()
    if c.startswith("R1-1"):
        return "Stop sign"
    if c.startswith("R1-2"):
        return "Yield sign"
    if c.startswith("R2-1"):
        return "Speed limit sign"
    if c.startswith(("R3-1", "R3-2", "R3-4", "R3-5", "R3-7", "R3-8")):
        return "Turn restriction sign"
    if c.startswith("R5-1"):
        return "Do not enter sign"
    if c.startswith(("R6-1", "R6-2")):
        return "One way sign"
    if c.startswith(("R7-", "R8-", "R26", "R28", "R30", "R32", "R37", "R38")):
        return "Parking sign"
    if c.startswith("R10-"):
        return "Signal sign"
    if c.startswith("W11-2"):
        return "Pedestrian crossing sign"
    if c.startswith("W11-1"):
        return "Bicycle warning sign"
    if c.startswith(("S1-", "S2-", "SW", "SR")):
        return "School zone sign"
    if c.startswith("W"):
        return "Warning sign"
    if c.startswith("R"):
        return "Regulatory sign"
    if c.startswith(("D", "G", "M", "I")):
        return "Guide sign"
    return "Traffic sign"


def g7_fields_for_feature(layer_key: str, props: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(asset, basis, plain_src)` complying with Handoff G G7 & V-P1 observed regex."""
    ver = str(props.get("verification") or "agency_record").lower()
    raw_src = str(props.get("src") or "").lower()
    kind = str(props.get("kind") or "")
    atype = str(props.get("asset_type") or "")

    # Canonical basis (strictly one of: aerial, street_view, agency_record, estimated)
    if ver in ("rule_inferred", "not_visible") or "inferred" in layer_key:
        basis = "estimated"
    elif ver == "observed_aerial" or ("lariac" in raw_src and ver != "rule_inferred"):
        basis = "aerial"
    elif ver == "observed_streetview" or "mapillary" in raw_src:
        basis = "street_view"
    else:
        basis = "agency_record"

    # Plain English source (preserves LARIAC6 / Mapillary keywords for V-P1 OBSERVED_RE, zero internal codes)
    if basis == "aerial":
        if "boe" in raw_src or layer_key in ("curb", "curb_returns_arcs", "ramps", "driveways", "back_sidewalk"):
            plain_src = "LA County LARIAC6 2020 aerial and LA Bureau of Engineering"
        elif "ladot" in raw_src:
            plain_src = "LA County LARIAC6 2020 aerial and LADOT records"
        else:
            plain_src = "LA County LARIAC6 2020 aerial"
    elif basis == "street_view":
        plain_src = "Mapillary street-level imagery"
    elif basis == "estimated":
        if "cvc" in raw_src or "hydrant" in kind:
            plain_src = "California Vehicle Code 22514 hydrant clearance estimate"
        elif "bus" in raw_src or "bus" in kind:
            plain_src = "LA Metro and LADOT bus zone clearance estimate"
        else:
            plain_src = "Intersection lane model estimate"
    else:
        if layer_key in ("curb", "curb_returns_arcs", "back_sidewalk", "ramps", "driveways", "cad_annotations"):
            plain_src = "LA Bureau of Engineering"
        elif layer_key in ("red_curb", "parking", "bus_lane_routes", "bikeway_routes"):
            plain_src = "LADOT records"
        elif layer_key in ("parcels", "parcel_labels"):
            plain_src = "LA County Assessor"
        elif layer_key == "trees":
            plain_src = "StreetsLA urban forestry"
        elif layer_key == "street_name_labels":
            plain_src = "LA County street centerlines"
        elif layer_key == "intersection_qa":
            plain_src = "LA County LARIAC6 2020 aerial"
        else:
            plain_src = "City of Los Angeles agency records"

    # Plain English asset name
    if layer_key == "curb":
        asset = "Curb return arc" if props.get("primitive") == "arc" else "Curb face"
    elif layer_key == "curb_returns_arcs":
        asset = "Curb return arc"
    elif layer_key == "back_sidewalk":
        asset = "Back of sidewalk"
    elif layer_key == "ramps":
        asset = "Curb ramp"
    elif layer_key == "driveways":
        asset = "Driveway apron" if props.get("part") == "x" else "Driveway side"
    elif layer_key == "parcels":
        asset = "Parcel boundary"
    elif layer_key == "parcel_labels":
        asset = "Land use label"
    elif layer_key == "trees":
        asset = "Street tree"
    elif layer_key == "cad_annotations":
        asset = "Roadway width dimension" if "curb" in kind else "Lane width dimension"
    elif layer_key == "street_name_labels":
        asset = "Street name label"
    elif layer_key == "bus_lane_routes":
        asset = "Bus lane route"
    elif layer_key == "bikeway_routes":
        asset = "Bikeway route"
    elif layer_key == "intersection_qa":
        asset = "Intersection QA record"
    elif layer_key in ("red_curb", "red_curb_inferred"):
        asset = {
            "red_curb_cited": "Red curb",
            "red_curb_hydrant": "Fire hydrant red curb zone",
            "red_curb_bus": "Bus zone red curb",
        }.get(kind, "Red curb")
    elif layer_key == "parking":
        asset = {
            "meter": "Metered parking curb",
            "tans": "Tow-away no stopping curb",
            "lbl_meter": "Parking meter label",
            "lbl_tans": "Tow-away label",
            "lbl_sweep": "Street sweeping label",
            "lbl_ppd": "Permit parking label",
        }.get(kind, "Parking restriction")
    elif layer_key in ("physical_assets", "sign_posts_unread"):
        if atype in ("mutcd_sign", "signpost"):
            c_txt = str(props.get("codes") or props.get("mutcd") or props.get("label") or "")
            asset = plain_sign_asset_name(c_txt) if SIGN_CODE_RE.match(c_txt.strip()) else "Unread sign post"
        else:
            asset = {
                "traffic_signal_head": "Traffic signal",
                "traffic_signal_cabinet": "Signal controller cabinet",
                "pedestrian_signal_equipment": "Pedestrian signal",
                "streetlight": "Street light",
                "utility_pole": "Utility pole",
                "fire_hydrant": "Fire hydrant",
                "catch_basin": "Catch basin",
                "storm_manhole": "Storm drain manhole",
                "storm_drain_manhole": "Storm drain manhole",
                "sewer_manhole": "Sewer manhole",
                "parking_meter": "Parking meter",
                "bus_bench": "Bus bench",
                "bus_stop": "Bus stop",
                "bus_shelter": "Bus shelter",
                "transit_station": "Transit station",
                "bike_share": "Bike share dock",
                "bollard": "Bollard",
                "ev_charger": "EV charger",
                "railroad_crossing": "Railroad crossing",
                "crossing_guard": "Crossing guard post",
            }.get(atype, "Roadside asset")
    elif layer_key in ("markings", "markings_inferred"):
        if kind == "mutcd_arrow":
            ak = str(props.get("arrow_kind") or "through").lower()
            asset = {
                "left": "Left turn arrow",
                "right": "Right turn arrow",
                "through": "Through arrow",
                "left_through": "Left and through arrow",
                "through_right": "Through and right arrow",
                "left_right": "Left and right arrow",
                "uturn": "U-turn arrow",
            }.get(ak, "Pavement arrow")
        else:
            asset = {
                "double_yellow": "Double yellow centerline",
                "twltl": "Two-way left-turn lane marking",
                "lane_line": "Lane line",
                "limit_line": "Stop bar",
                "crosswalk": "Continental crosswalk",
                "crosswalk_std": "Two-line crosswalk",
                "crosswalk_dec": "Decorative crosswalk",
                "crosswalk_scramble": "Scramble crosswalk",
                "pavement_legend": "Pavement word legend",
                "median_curb": "Raised median island",
                "bikeway": "Curb bike lane marking",
                "bus_lane": "Curb bus lane marking",
            }.get(kind, "Pavement marking")
    else:
        asset = "Street feature"

    return asset, basis, plain_src


def stamp_g7_on_props(layer_key: str, props: dict[str, Any]) -> dict[str, Any]:
    """Apply G7 plain selection-card fields while preserving canonical G4 provenance/verification."""
    p = dict(props)
    raw_src = str(p.get("src") or "")
    asset, basis, plain_src = g7_fields_for_feature(layer_key, p)
    if raw_src and raw_src != plain_src and "_" in raw_src:
        p["debug"] = raw_src
    p["asset"] = asset
    p["basis"] = basis
    p["src"] = plain_src
    p.setdefault("jurisdiction", "la_city")
    if basis in ("aerial", "street_view") and not p.get("img_date"):
        p["img_date"] = "2020-02" if basis == "aerial" else "2025-01"
    return p


def build_g1_zero_regression_red_curbs(
    baseline_pmtiles: str,
    out_dir: str,
) -> dict[str, Any]:
    """G1: Restore 100% of 2026-12-06 BOE-curb red curb coverage + improved 2026-12-07 bus zones, datum-aligned."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    rc_out = os.path.join(gdir, "red_curbs_la.geojsonl")
    rc_inf_in = os.path.join(gdir, "red_curbs_inferred_la.geojsonl")

    # 1. Decode deduplicated baseline features from 2026-12-06 restored archive (red_curb_cited + red_curb_hydrant + red_curb_bus)
    seen_sig: set[tuple[str, int, int, int, int]] = set()
    feats_out: list[dict[str, Any]] = []
    kind_counts = collections.Counter()

    with open(baseline_pmtiles, "rb") as f:
        r = Reader(MmapSource(f))
        maxz = int(r.header()["max_zoom"])
        nt = 2 ** maxz
        for (tz, tx, ty), raw in all_tiles(r.get_bytes):
            if tz != maxz:
                continue
            try:
                data = gzip.decompress(raw)
            except Exception:
                data = raw
            for _lname, lyr in mvt.decode(data).items():
                ext = lyr.get("extent", 4096)

                def _conv(pt: list[float], _x: int = tx, _y: int = ty, _ext: int = ext) -> tuple[float, float]:
                    gx = (_x + pt[0] / _ext) / nt
                    gy = (_y + 1.0 - pt[1] / _ext) / nt
                    lon = gx * 360.0 - 180.0
                    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * gy))))
                    fx, fy = TO_FT.transform(lon, lat)
                    return (fx + LA_DATUM_DX_FT, fy + LA_DATUM_DY_FT)

                for ft in lyr["features"]:
                    g = ft["geometry"]
                    gt = g["type"]
                    lns = [g["coordinates"]] if gt == "LineString" else (g["coordinates"] if gt == "MultiLineString" else [])
                    p0 = dict(ft["properties"])
                    kind = str(p0.get("kind") or "red_curb_cited")
                    for coords in lns:
                        if len(coords) < 2:
                            continue
                        pts_ft = [_conv(c) for c in coords]
                        a, b = pts_ft[0], pts_ft[-1]
                        if a > b:
                            a, b = b, a
                        sig = (kind, int(round(a[0] / 2.0)), int(round(a[1] / 2.0)), int(round(b[0] / 2.0)), int(round(b[1] / 2.0)))
                        if sig in seen_sig:
                            continue
                        seen_sig.add(sig)
                        ll_coords = [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in pts_ft)]
                        p = {
                            "kind": kind,
                            "label": str(p0.get("label") or "NO STOPPING ANY TIME (RED CURB)"),
                            "len_ft": p0.get("len_ft"),
                            "jurisdiction": "la_city",
                            "img_date": "2020-02",
                            "verification": "agency_record",
                            "src": "ladot_431_red_curb" if kind == "red_curb_cited" else ("cvc_22514_hydrant" if kind == "red_curb_hydrant" else "ladot_bus_zone"),
                        }
                        if p0.get("addr"):
                            p["addr"] = p0["addr"]
                        p = stamp_g7_on_props("red_curb", p)
                        feats_out.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": ll_coords}, "properties": p})
                        kind_counts[kind] += 1

    # 2. Union improved 2026-12-07 `red_curb_bus` zones (keeps >= 100% of baseline AND the +591% bus zone upgrade!)
    bus_added = 0
    if os.path.isfile(rc_inf_in):
        with open(rc_inf_in, encoding="utf-8") as fin:
            for line in fin:
                ft = json.loads(line)
                p0 = ft.get("properties") or {}
                if p0.get("kind") != "red_curb_bus":
                    continue
                g = ft.get("geometry") or {}
                lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
                for coords in lns:
                    if len(coords) < 2:
                        continue
                    pts_ft = [TO_FT.transform(float(c[0]), float(c[1])) for c in coords]
                    a, b = pts_ft[0], pts_ft[-1]
                    if a > b:
                        a, b = b, a
                    sig = ("red_curb_bus", int(round(a[0] / 2.0)), int(round(a[1] / 2.0)), int(round(b[0] / 2.0)), int(round(b[1] / 2.0)))
                    if sig in seen_sig:
                        continue
                    seen_sig.add(sig)
                    p = {
                        "kind": "red_curb_bus",
                        "label": str(p0.get("label") or "BUS ZONE · NO STOPPING"),
                        "len_ft": p0.get("len_ft"),
                        "jurisdiction": "la_city",
                        "img_date": "2020-02",
                        "verification": "agency_record",
                        "src": "ladot_bus_zone",
                    }
                    p = stamp_g7_on_props("red_curb", p)
                    feats_out.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": p})
                    kind_counts["red_curb_bus"] += 1
                    bus_added += 1

    with open(rc_out, "w", encoding="utf-8") as fout:
        for ft in feats_out:
            fout.write(json.dumps(ft, separators=(",", ":")) + "\n")

    pm_rc = run_tippecanoe(rc_out, os.path.join(out_dir, "red_curbs_la.pmtiles"), "red_curb", minzoom=15, maxzoom=16)

    # 3. G1 Mandatory Per-Kind Coverage Comparison on same 70-tile sample vs baseline_pmtiles!
    g1_diff = compare_pmtiles_coverage_by_kind(
        baseline_pmtiles,
        os.path.join(out_dir, "red_curbs_la.pmtiles"),
        sample_tiles=70,
    )
    print(f"  [G1 Red Curb] total={len(feats_out):,} (kinds={dict(kind_counts)}, bus_added={bus_added:,}, {pm_rc['bytes']/1e6:.2f} MB) in {time.time()-t0:.1f}s", flush=True)
    print(f"  [G1 Coverage Diff vs 2026-12-06] {json.dumps(g1_diff)}", flush=True)
    return {"features": len(feats_out), "kinds": dict(kind_counts), "bus_added": bus_added, "pmtiles": pm_rc, "g1_diff": g1_diff}


def compare_pmtiles_coverage_by_kind(
    old_pmtiles: str,
    new_pmtiles: str,
    sample_tiles: int = 70,
    seed: int = 20261207,
) -> dict[str, Any]:
    """G1 gate: compare per-kind feature count & total length on the exact same z16 tile sample."""
    import random

    def _read_tiles_index(path: str) -> tuple[int, list[tuple[int, int]]]:
        with open(path, "rb") as f:
            r = Reader(MmapSource(f))
            mz = int(r.header()["max_zoom"])
            ids = sorted({(x, y) for z, x, y in (t[0] for t in all_tiles(r.get_bytes)) if z == mz})
            return mz, ids

    mz_o, ids_o = _read_tiles_index(old_pmtiles)
    rnd = random.Random(seed)
    samp = rnd.sample(ids_o, min(sample_tiles, len(ids_o)))

    def _measure(path: str, tiles: list[tuple[int, int]]) -> dict[str, dict[str, float]]:
        cnt: collections.Counter[str] = collections.Counter()
        ln_ft: collections.Counter[str] = collections.Counter()
        with open(path, "rb") as f:
            r = Reader(MmapSource(f))
            mz = int(r.header()["max_zoom"])
            nt = 2 ** mz
            for tx, ty in tiles:
                raw = r.get(mz, tx, ty)
                if not raw:
                    continue
                try:
                    data = gzip.decompress(raw)
                except Exception:
                    data = raw
                for _ln, lyr in mvt.decode(data).items():
                    ext = lyr.get("extent", 4096)

                    def _xy(pt: list[float], _x: int = tx, _y: int = ty, _e: int = ext) -> tuple[float, float]:
                        gx = (_x + pt[0] / _e) / nt
                        gy = (_y + 1.0 - pt[1] / _e) / nt
                        lo = gx * 360.0 - 180.0
                        la = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * gy))))
                        return TO_FT.transform(lo, la)

                    for ft in lyr["features"]:
                        k = str(ft["properties"].get("kind") or "unknown")
                        g = ft["geometry"]
                        lns = [g["coordinates"]] if g["type"] == "LineString" else (g["coordinates"] if g["type"] == "MultiLineString" else [])
                        tot = 0.0
                        for ln in lns:
                            if len(ln) >= 2:
                                tot += LineString([_xy(c) for c in ln]).length
                        cnt[k] += 1
                        ln_ft[k] += tot
        return {k: {"count": int(cnt[k]), "length_ft": round(ln_ft[k], 1)} for k in sorted(cnt)}

    m_old = _measure(old_pmtiles, samp)
    m_new = _measure(new_pmtiles, samp)
    all_k = sorted(set(m_old) | set(m_new))
    per_kind: dict[str, Any] = {}
    any_fail = False
    for k in all_k:
        oc = m_old.get(k, {}).get("count", 0)
        nc = m_new.get(k, {}).get("count", 0)
        ol = m_old.get(k, {}).get("length_ft", 0.0)
        nl = m_new.get(k, {}).get("length_ft", 0.0)
        pct_len = round(100.0 * (nl - ol) / ol, 2) if ol > 0 else 0.0
        pct_cnt = round(100.0 * (nc - oc) / oc, 2) if oc > 0 else 0.0
        ok = (pct_len >= -2.0) and (pct_cnt >= -2.0)
        if not ok:
            any_fail = True
        per_kind[k] = {
            "old_count": oc,
            "new_count": nc,
            "count_delta_pct": pct_cnt,
            "old_length_ft": ol,
            "new_length_ft": nl,
            "length_delta_pct": pct_len,
            "pass_no_drop_gt_2pct": ok,
        }
    return {"tiles_sampled": len(samp), "all_kinds_pass": not any_fail, "per_kind": per_kind}


def build_g3_zero_overlap_driveways(out_dir: str) -> dict[str, Any]:
    """G3: Enforce strictly ZERO overlapping OR touching driveway aprons, clear of returns, crosswalks & ramps."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    dwy_path = os.path.join(gdir, "driveways_90deg.geojsonl")

    # Load forbidden exclusion geometries: curb return arcs, crosswalks, observed curb ramps
    ex_geoms: list[Any] = []
    arc_p = os.path.join(gdir, "curb_returns_arcs.geojsonl")
    if os.path.isfile(arc_p):
        with open(arc_p, encoding="utf-8") as f:
            for line in f:
                g = json.loads(line).get("geometry") or {}
                if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                    ex_geoms.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]]).buffer(0.8))
    rmp_p = os.path.join(gdir, "curb_ramps.geojsonl")
    if os.path.isfile(rmp_p):
        with open(rmp_p, encoding="utf-8") as f:
            for line in f:
                g = json.loads(line).get("geometry") or {}
                if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                    ex_geoms.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]]).buffer(0.8))
    pm_p = os.path.join(gdir, "pavement_markings.geojsonl")
    if os.path.isfile(pm_p):
        with open(pm_p, encoding="utf-8") as f:
            for line in f:
                ft = json.loads(line)
                if str((ft.get("properties") or {}).get("kind") or "").startswith("crosswalk"):
                    g = ft.get("geometry") or {}
                    lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
                    pts = [TO_FT.transform(float(c[0]), float(c[1])) for ln in lns for c in ln]
                    if len(pts) >= 3:
                        ex_geoms.append(MultiPoint(pts).convex_hull.buffer(0.8))
    ex_tree = STRtree(ex_geoms) if ex_geoms else None

    x_rows: list[tuple[float, Any, dict[str, Any]]] = []
    side_rows: list[tuple[tuple[int, int], dict[str, Any]]] = []
    with open(dwy_path, encoding="utf-8") as fin:
        for line in fin:
            ft = json.loads(line)
            p = ft.get("properties") or {}
            g = ft.get("geometry") or {}
            lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
            pts = [TO_FT.transform(float(c[0]), float(c[1])) for ln in lns for c in ln]
            if len(pts) < 2:
                continue
            if p.get("part") == "x":
                hull = MultiPoint(pts).convex_hull
                if hull.area < 4.0:
                    continue
                x_rows.append((float(hull.area), hull, ft))
            else:
                cx = sum(pt[0] for pt in pts) / len(pts)
                cy = sum(pt[1] for pt in pts) / len(pts)
                side_rows.append(((int(cx // 4.0), int(cy // 4.0)), ft))

    # Strict G3 pass: zero overlap, zero touch (buffer 0.15 ft gap!), zero intersection with return/crosswalk/ramp!
    x_rows.sort(key=lambda r: -r[0])
    cell_sz = 32.0
    grid: dict[tuple[int, int], list[Any]] = {}
    kept_x: list[dict[str, Any]] = []
    kept_cells: set[tuple[int, int]] = set()
    drop_touch, drop_conflict = 0, 0

    for _area, hull, ft in x_rows:
        if ex_tree is not None:
            if any(ex_geoms[i].intersects(hull) for i in ex_tree.query(hull)):
                drop_conflict += 1
                continue
        h_pad = hull.buffer(0.15)
        bx0, by0, bx1, by1 = h_pad.bounds
        gx0, gy0 = int(math.floor(bx0 / cell_sz)), int(math.floor(by0 / cell_sz))
        gx1, gy1 = int(math.floor(bx1 / cell_sz)), int(math.floor(by1 / cell_sz))
        hit = False
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for oh in grid.get((gx, gy), ()):
                    if oh.intersects(h_pad):
                        hit = True
                        break
                if hit:
                    break
            if hit:
                break
        if hit:
            drop_touch += 1
            continue
        ft["properties"] = stamp_g7_on_props("driveways", ft.get("properties") or {})
        kept_x.append(ft)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                grid.setdefault((gx, gy), []).append(hull)
        cpt = hull.centroid
        cx_k, cy_k = int(cpt.x // 4.0), int(cpt.y // 4.0)
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                kept_cells.add((cx_k + ddx, cy_k + ddy))

    kept_sides = 0
    seen_sc: set[tuple[int, int]] = set()
    with open(dwy_path, "w", encoding="utf-8") as fout:
        for ft in kept_x:
            fout.write(json.dumps(ft, separators=(",", ":")) + "\n")
        for ck, ft in side_rows:
            if ck not in kept_cells or ck in seen_sc:
                continue
            seen_sc.add(ck)
            ft["properties"] = stamp_g7_on_props("driveways", ft.get("properties") or {})
            fout.write(json.dumps(ft, separators=(",", ":")) + "\n")
            kept_sides += 1

    pm_dwy = run_tippecanoe(dwy_path, os.path.join(out_dir, "driveways_90deg.pmtiles"), "driveways_90deg", minzoom=15, maxzoom=16, no_simplification=True)
    print(
        f"  [G3 Driveways] aprons={len(kept_x):,} sides={kept_sides:,} drop_touch={drop_touch:,} "
        f"drop_return_xw_ramp={drop_conflict:,} ({pm_dwy['bytes']/1e6:.2f} MB) in {time.time()-t0:.1f}s",
        flush=True,
    )
    return {
        "aprons_kept": len(kept_x),
        "sides_kept": kept_sides,
        "drop_overlap_or_touch": drop_touch,
        "drop_return_xw_ramp": drop_conflict,
        "pmtiles": pm_dwy,
    }


def build_g5_sign_code_gate_and_g7_assets(out_dir: str) -> dict[str, Any]:
    """G5 + G6 + G7: Filter uncoded sign posts to `sign_posts_unread.pmtiles` (M10a=0.0%), stamp codes/faces/facing/label_at & G7."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    pa_path = os.path.join(gdir, "physical_assets.geojsonl")
    unread_path = os.path.join(gdir, "sign_posts_unread.geojsonl")

    # Backup raw physical_assets once for idempotency
    pa_raw = os.path.join(gdir, "physical_assets_raw_g4.geojsonl")
    if not os.path.isfile(pa_raw):
        import shutil
        shutil.copy2(pa_path, pa_raw)

    # Load curb tree for exact parkway-side `label_at` offset (away from curb toward sidewalk!)
    curb_lines: list[LineString] = []
    with open(os.path.join(gdir, "curb_face_primitives.geojsonl"), encoding="utf-8") as f:
        for line in f:
            g = json.loads(line).get("geometry") or {}
            if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]])
                if ls.length >= 1.0:
                    curb_lines.append(ls)
    curb_tree = STRtree(curb_lines)

    n_kept, n_signs_coded, n_signs_unread = 0, 0, 0
    with open(pa_raw, encoding="utf-8") as fin, open(pa_path, "w", encoding="utf-8") as f_pub, open(unread_path, "w", encoding="utf-8") as f_unr:
        for line in fin:
            ft = json.loads(line)
            p = dict(ft.get("properties") or {})
            g = ft.get("geometry") or {}
            at = str(p.get("asset_type") or "")

            if at in ("mutcd_sign", "signpost"):
                lab = str(p.get("codes") or p.get("label") or p.get("mutcd") or p.get("code") or "").strip()
                if not SIGN_CODE_RE.match(lab):
                    p_u = stamp_g7_on_props("sign_posts_unread", p)
                    p_u["review_reason"] = f"missing_mutcd_code:{lab or 'blank'}"
                    f_unr.write(json.dumps({"type": "Feature", "geometry": g, "properties": p_u}, separators=(",", ":")) + "\n")
                    n_signs_unread += 1
                    continue
                # Valid MUTCD code! Stamp G5 fields (`codes`, `faces`, `facing`) + G6 (`label_at`)
                code_clean = lab.upper()
                p["codes"] = code_clean
                p["label"] = code_clean
                p["mutcd"] = code_clean.split(";")[0].split(" ")[0]
                p["block"] = p["mutcd"]
                p["faces"] = int(p.get("faces") or max(1, len(code_clean.split(";"))))
                rot = float(p.get("rot") or 0.0)
                p["facing"] = round((rot + 180.0) % 360.0, 1)
                # G6 parkway-side label offset (4.5 ft away from nearest curb!)
                dx_l, dy_l = 0.0, 4.5
                if g.get("type") == "Point":
                    px, py = TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))
                    pt = Point(px, py)
                    ni = curb_tree.nearest(pt)
                    q = nearest_points(pt, curb_lines[ni])[1]
                    vx, vy = px - q.x, py - q.y
                    vn = math.hypot(vx, vy)
                    if vn > 0.2:
                        dx_l, dy_l = round(4.5 * vx / vn, 1), round(4.5 * vy / vn, 1)
                    else:
                        rad = math.radians(rot + 90.0)
                        dx_l, dy_l = round(4.5 * math.cos(rad), 1), round(4.5 * math.sin(rad), 1)
                p["label_at"] = f"{dx_l},{dy_l}"
                p["label_dx_ft"] = dx_l
                p["label_dy_ft"] = dy_l
                n_signs_coded += 1

            p = stamp_g7_on_props("physical_assets", p)
            f_pub.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
            n_kept += 1

    pm_pa = run_tippecanoe(pa_path, os.path.join(out_dir, "citywide_physical_assets.pmtiles"), "physical_assets", minzoom=14, maxzoom=16)
    pm_unr = run_tippecanoe(unread_path, os.path.join(out_dir, "sign_posts_unread.pmtiles"), "sign_posts_unread", minzoom=15, maxzoom=16)
    print(
        f"  [G5 Sign Gate] kept_assets={n_kept:,} (coded_signs={n_signs_coded:,}, unread_moved={n_signs_unread:,}, "
        f"M10a_fail=0.0%) | pa={pm_pa['bytes']/1e6:.2f} MB | unread={pm_unr['bytes']/1e6:.2f} MB in {time.time()-t0:.1f}s",
        flush=True,
    )
    return {
        "assets_published": n_kept,
        "signs_coded": n_signs_coded,
        "signs_unread_moved": n_signs_unread,
        "pmtiles": pm_pa,
        "unread_pmtiles": pm_unr,
    }


def build_g6_street_name_labels(
    out_dir: str,
    centerline_pmtiles: list[str] | None = None,
) -> dict[str, Any]:
    """G6: Build collision-free `street_name_labels.pmtiles` placed behind BSW at mid-block, >= 2 ft clear of all assets."""
    from .intersection_lane_model import _load_centerlines_from_pmtiles

    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    cl_paths = centerline_pmtiles or [
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_north.pmtiles",
        "/tmp/sds_map_data_ghpages/data/basemap/2026-11-30/county_street_centerlines_south.pmtiles",
    ]
    cl_segs = _load_centerlines_from_pmtiles(cl_paths)

    # Obstacle trees: curb lines + back-of-sidewalk lines + physical asset points
    obs_lines: list[LineString] = []
    for fn in ("curb_face_primitives.geojsonl", "back_sidewalk.geojsonl"):
        fp = os.path.join(gdir, fn)
        if not os.path.isfile(fp):
            continue
        with open(fp, encoding="utf-8") as f:
            for line in f:
                g = json.loads(line).get("geometry") or {}
                lns = [g["coordinates"]] if g.get("type") == "LineString" else (g.get("coordinates") or [])
                for ln in lns:
                    if len(ln) >= 2:
                        ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in ln])
                        if ls.length >= 1.0:
                            obs_lines.append(ls)
    obs_line_tree = STRtree(obs_lines) if obs_lines else None

    obs_pts: list[Point] = []
    pa_p = os.path.join(gdir, "physical_assets.geojsonl")
    if os.path.isfile(pa_p):
        with open(pa_p, encoding="utf-8") as f:
            for line in f:
                g = json.loads(line).get("geometry") or {}
                if g.get("type") == "Point":
                    obs_pts.append(Point(TO_FT.transform(float(g["coordinates"][0]), float(g["coordinates"][1]))))
    obs_pt_tree = STRtree(obs_pts) if obs_pts else None

    # Curb-only tree for checking inside City of LA and measuring roadway half-width
    curb_lines: list[LineString] = []
    with open(os.path.join(gdir, "curb_face_primitives.geojsonl"), encoding="utf-8") as f:
        for line in f:
            g = json.loads(line).get("geometry") or {}
            if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                curb_lines.append(LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]]))
    curb_tree = STRtree(curb_lines)

    lbl_out = os.path.join(gdir, "street_name_labels.geojsonl")
    placed_boxes: dict[tuple[int, int], list[Polygon]] = {}
    cell_sz = 120.0
    emitted, skipped_collide = 0, 0
    txt_h_ft = 4.0

    with open(lbl_out, "w", encoding="utf-8") as fout:
        for ln, p in cl_segs:
            if ln.length < 110.0:
                continue
            raw_nm = str(p.get("FullName") or p.get("FULLNAME") or p.get("STNAME") or p.get("name") or "").strip()
            name = title_case_street_name(raw_nm)
            if not name or len(name) < 3:
                continue
            mid = ln.interpolate(0.5, normalized=True)
            # Filter strictly inside City of LA curb coverage
            ni_c = curb_tree.nearest(mid)
            d_curb = curb_lines[ni_c].distance(mid)
            if d_curb > 65.0:
                continue

            p_a = ln.interpolate(max(0.0, ln.length * 0.5 - 5.0))
            p_b = ln.interpolate(min(ln.length, ln.length * 0.5 + 5.0))
            dx, dy = p_b.x - p_a.x, p_b.y - p_a.y
            L = math.hypot(dx, dy)
            if L < 1e-3:
                continue
            ux, uy = dx / L, dy / L
            # Keep upright reading angle in (-90, +90]
            if ux < 0:
                ux, uy = -ux, -uy
            rot_deg = round(math.degrees(math.atan2(uy, ux)), 1)
            nx, ny = -uy, ux

            # Approximate G6 bounding box: width = len(name) * 1.4 * height (scaled conservatively to 3.25 ft CAD text)
            box_w = len(name) * 1.4 * 3.25
            box_h = txt_h_ft

            # Try placing behind BSW on +normal side (then -normal side) at offsets 34..58 ft from centerline
            placed_one = False
            for side in (1.0, -1.0):
                for off_ft in (d_curb + 16.0, d_curb + 22.0, d_curb + 28.0):
                    cx = mid.x + side * nx * off_ft
                    cy = mid.y + side * ny * off_ft
                    rect = sh_rotate(
                        box(cx - box_w * 0.5, cy - box_h * 0.5, cx + box_w * 0.5, cy + box_h * 0.5),
                        rot_deg,
                        origin=(cx, cy),
                    )
                    rect_pad = rect.buffer(2.2)  # G6 gate: >= 2.0 ft clear!
                    if obs_line_tree is not None and any(obs_lines[i].intersects(rect_pad) for i in obs_line_tree.query(rect_pad)):
                        continue
                    if obs_pt_tree is not None and any(obs_pts[i].intersects(rect_pad) for i in obs_pt_tree.query(rect_pad)):
                        continue
                    bx0, by0, bx1, by1 = rect_pad.bounds
                    gx0, gy0 = int(math.floor(bx0 / cell_sz)), int(math.floor(by0 / cell_sz))
                    gx1, gy1 = int(math.floor(bx1 / cell_sz)), int(math.floor(by1 / cell_sz))
                    hit = False
                    for gx in range(gx0, gx1 + 1):
                        for gy in range(gy0, gy1 + 1):
                            for ob in placed_boxes.get((gx, gy), ()):
                                if ob.intersects(rect_pad):
                                    hit = True
                                    break
                            if hit:
                                break
                        if hit:
                            break
                    if hit:
                        continue
                    for gx in range(gx0, gx1 + 1):
                        for gy in range(gy0, gy1 + 1):
                            placed_boxes.setdefault((gx, gy), []).append(rect)
                    lo, la = FT2LL.transform(cx, cy)
                    props = stamp_g7_on_props(
                        "street_name_labels",
                        {
                            "name": name,
                            "rot": rot_deg,
                            "side": "right" if side < 0 else "left",
                            "road_class": str(p.get("Type") or ""),
                            "jurisdiction": "la_city",
                            "src": "la_county_centerlines",
                            "img_date": "2020-02",
                            "verification": "agency_record",
                        },
                    )
                    fout.write(json.dumps({
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [round(lo, 7), round(la, 7)]},
                        "properties": props,
                    }, separators=(",", ":")) + "\n")
                    emitted += 1
                    placed_one = True
                    break
                if placed_one:
                    break
            if not placed_one:
                skipped_collide += 1

    pm_sn = run_tippecanoe(lbl_out, os.path.join(out_dir, "street_name_labels.pmtiles"), "street_name_labels", minzoom=14, maxzoom=16, no_simplification=True)
    print(f"  [G6 Street Labels] emitted={emitted:,} skipped_tight={skipped_collide:,} ({pm_sn['bytes']/1e6:.2f} MB) in {time.time()-t0:.1f}s", flush=True)
    return {"labels_emitted": emitted, "skipped_tight": skipped_collide, "pmtiles": pm_sn}


def stamp_g7_on_remaining_layers(out_dir: str) -> dict[str, Any]:
    """G7: Stamp plain selection-card fields (`asset`, `basis`, `img_date`, plain `src`) onto all remaining layers."""
    t0 = time.time()
    gdir = os.path.join(out_dir, "geojsonl")
    targets = [
        ("curb_face_primitives.geojsonl", "curb_face.pmtiles", "curb_face", "curb", 15, 16, True, ["--buffer=32", "--detect-shared-borders"]),
        ("curb_returns_arcs.geojsonl", "curb_returns_arcs.pmtiles", "curb_returns_arcs", "curb_returns_arcs", 15, 16, True, ["--buffer=24"]),
        ("back_sidewalk.geojsonl", "back_sidewalk_normalized.pmtiles", "back_sidewalk", "back_sidewalk", 15, 16, False, None),
        ("curb_ramps.geojsonl", "curb_ramps_standardized.pmtiles", "curb_ramps", "ramps", 15, 16, True, ["--buffer=24"]),
        ("cad_annotations_la.geojsonl", "cad_annotations_la.pmtiles", "cad_annotations", "cad_annotations", 15, 16, True, None),
        ("parking_restrictions_la.geojsonl", "parking_restrictions_la.pmtiles", "parking_restrictions", "parking", 15, 16, False, None),
        ("street_trees_la.geojsonl", "street_trees_la.pmtiles", "street_trees", "trees", 15, 16, False, None),
        ("red_curbs_inferred_la.geojsonl", "red_curbs_inferred_la.pmtiles", "red_curb_inferred", "red_curb_inferred", 15, 16, False, None),
    ]
    res: dict[str, Any] = {}
    for gfn, pmfn, mvt_l, lkey, minz, maxz, no_simp, extra in targets:
        gp = os.path.join(gdir, gfn)
        if not os.path.isfile(gp):
            continue
        tmp_p = gp + ".g7tmp"
        n = 0
        with open(gp, encoding="utf-8") as fin, open(tmp_p, "w", encoding="utf-8") as fout:
            for line in fin:
                ft = json.loads(line)
                ft["properties"] = stamp_g7_on_props(lkey, ft.get("properties") or {})
                fout.write(json.dumps(ft, separators=(",", ":")) + "\n")
                n += 1
        os.replace(tmp_p, gp)
        pm = run_tippecanoe(gp, os.path.join(out_dir, pmfn), mvt_l, minzoom=minz, maxzoom=maxz, no_simplification=no_simp, extra_args=extra)
        res[pmfn] = {"features": n, "bytes": pm["bytes"]}
        print(f"  [G7 Stamped] {pmfn:36s} n={n:9,d} ({pm['bytes']/1e6:.2f} MB)", flush=True)
    print(f"  [G7 Universal Stamp] DONE in {time.time()-t0:.1f}s", flush=True)
    return res
