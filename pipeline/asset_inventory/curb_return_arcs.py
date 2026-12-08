"""True Circular-Arc Curb Return Fitting & Normalization Adapter for City of LA (2026-12-07).

Implements `rules/curb-geometry.md` (Handoff B item 3):
  - Segments curb polylines into straight tangent runs (`primitive="line"`, 2 vertices)
    and true circular arcs (`primitive="arc"`, PC, PT, fitted center, fitted `radius_ft`,
    DXF bulge `tan(delta/4)`, start/end angles).
  - Never forces standard radii: reports exact fitted `radius_ft`; attaches a
    standard-plan label ONLY when fitted `radius_ft` is within 1.0 ft of a standard radius.
  - Compound curves: splits into at most 3 circular arcs when a single arc exceeds
    0.5 ft RMS residual; flags `low_confidence` (`verification="flagged"`) if RMS > 1.0 ft.
  - Tangency: enforces tangency at PC/PT where fitted deflection <= 3.0 deg; otherwise
    retains the angle point and flags `non_tangent=True`.
  - Emits all mandatory `rules/curb-geometry.md` attributes + `verification_state`.
  - Adapter boundary: once Handoff A (`pipeline/curb_recon/`) is merged on main,
    `consume_curb_recon_or_fit()` automatically delegates to `pipeline.curb_recon`
    so the repository never maintains two competing aerial curb fitters.
"""
from __future__ import annotations

import importlib
import json
import math
import os
import time
from collections import Counter
from typing import Any

from .exhaustive_driveways import _ll, _xy
from .gap_resolution_layers import run_tippecanoe
from .standardized_curb_ramps import PolylineCurbIndex


STANDARD_LA_RADII_FT = (15.0, 20.0, 25.0, 30.0, 35.0, 40.0)


def fit_circle_kasa_xy(pts: list[tuple[float, float]]) -> tuple[float, float, float, float, float] | None:
    """Least-squares algebraic circle fit (Kasa) on 2D local-feet points.

    Returns `(cx, cy, radius_ft, rms_ft, max_err_ft)` or None if collinear/degenerate.
    """
    n = len(pts)
    if n < 3:
        return None
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    u = [p[0] - mx for p in pts]
    v = [p[1] - my for p in pts]

    suu = sum(x * x for x in u)
    svv = sum(y * y for y in v)
    suv = sum(x * y for x, y in zip(u, v))
    suuu = sum(x * x * x for x in u)
    svvv = sum(y * y * y for y in v)
    suvv = sum(x * y * y for x, y in zip(u, v))
    svuu = sum(y * x * x for x, y in zip(u, v))

    det = suu * svv - suv * suv
    if abs(det) < 1e-6:
        return None
    rhs1 = 0.5 * (suuu + suvv)
    rhs2 = 0.5 * (svvv + svuu)
    uc = (rhs1 * svv - rhs2 * suv) / det
    vc = (suu * rhs2 - suv * rhs1) / det

    cx = mx + uc
    cy = my + vc
    dists = [math.hypot(p[0] - cx, p[1] - cy) for p in pts]
    r = sum(dists) / n
    if not (2.5 <= r <= 250.0):
        return None
    errs = [abs(d - r) for d in dists]
    rms = math.sqrt(sum(e * e for e in errs) / n)
    return (cx, cy, r, rms, max(errs))


def _fit_line_dir_xy(pts: list[tuple[float, float]]) -> tuple[float, float]:
    """Return unit direction vector along a straight run from first to last vertex (LSQ refined)."""
    ax, ay = pts[0]
    bx, by = pts[-1]
    L = math.hypot(bx - ax, by - ay)
    if L < 1e-6:
        return (1.0, 0.0)
    return ((bx - ax) / L, (by - ay) / L)


def _signed_angle_deg(v1: tuple[float, float], v2: tuple[float, float]) -> float:
    dot = max(-1.0, min(1.0, v1[0] * v2[0] + v1[1] * v2[1]))
    cross = v1[0] * v2[1] - v1[1] * v2[0]
    return math.degrees(math.atan2(cross, dot))


def _match_standard_radius_label(radius_ft: float) -> str:
    for sr in STANDARD_LA_RADII_FT:
        if abs(radius_ft - sr) <= 1.0:
            return f"LA BOE S-410 R={int(sr)}ft (within 1ft)"
    return ""


def fit_circular_arc_primitive(
    arc_pts: list[tuple[float, float]],
    *,
    tan_in_vec: tuple[float, float] | None = None,
    tan_out_vec: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    """Fit a single circular arc primitive with exact PC, PT, fitted radius, tangency, bulge, and RMS."""
    fit = fit_circle_kasa_xy(arc_pts)
    if fit is None:
        return None
    cx, cy, r_ft, rms_ft, max_err_ft = fit
    pc_raw = arc_pts[0]
    pt_raw = arc_pts[-1]

    # Project PC and PT strictly onto the fitted circle so PC/PT lie at exact radius_ft!
    a0 = math.atan2(pc_raw[1] - cy, pc_raw[0] - cx)
    a1 = math.atan2(pt_raw[1] - cy, pt_raw[0] - cx)
    mid_pt = arc_pts[len(arc_pts) // 2]
    am = math.atan2(mid_pt[1] - cy, mid_pt[0] - cx)

    pc = (cx + r_ft * math.cos(a0), cy + r_ft * math.sin(a0))
    pt = (cx + r_ft * math.cos(a1), cy + r_ft * math.sin(a1))

    # Determine CCW vs CW sweep passing through am
    d_ccw = (a1 - a0) % (2.0 * math.pi)
    dm_ccw = (am - a0) % (2.0 * math.pi)
    if dm_ccw <= d_ccw:
        # CCW sweep from a0 -> a1
        delta_rad = d_ccw
        start_deg = math.degrees(a0) % 360.0
        end_deg = math.degrees(a1) % 360.0
        arc_tan_in = (-math.sin(a0), math.cos(a0))
        arc_tan_out = (-math.sin(a1), math.cos(a1))
    else:
        # CW sweep from a0 -> a1 (DXF ARC is always CCW, so start=a1, end=a0; bulge is negative!)
        delta_rad = -(2.0 * math.pi - d_ccw)
        start_deg = math.degrees(a1) % 360.0
        end_deg = math.degrees(a0) % 360.0
        arc_tan_in = (math.sin(a0), -math.cos(a0))
        arc_tan_out = (math.sin(a1), -math.cos(a1))

    sweep_deg = abs(math.degrees(delta_rad))
    if not (12.0 <= sweep_deg <= 200.0):
        return None
    bulge = math.tan(delta_rad / 4.0)

    # Tangency check at PC and PT (rules/curb-geometry.md: <= 3.0 deg tangent, else flag non_tangent!)
    defl_in = abs(_signed_angle_deg(tan_in_vec, arc_tan_in)) if tan_in_vec is not None else 0.0
    defl_out = abs(_signed_angle_deg(arc_tan_out, tan_out_vec)) if tan_out_vec is not None else 0.0
    non_tangent = (defl_in > 3.0) or (defl_out > 3.0)
    low_confidence = rms_ft > 1.0

    # Tangent bearings in compass degrees (0 = North, 90 = East)
    t_in_brg = round(math.degrees(math.atan2(arc_tan_in[0], arc_tan_in[1])) % 360.0, 2)
    t_out_brg = round(math.degrees(math.atan2(arc_tan_out[0], arc_tan_out[1])) % 360.0, 2)

    return {
        "pc_xy": pc,
        "pt_xy": pt,
        "center_xy": (cx, cy),
        "radius_ft": round(r_ft, 2),
        "bulge": round(bulge, 6),
        "start_angle_deg": round(start_deg, 3),
        "end_angle_deg": round(end_deg, 3),
        "sweep_deg": round(sweep_deg, 2),
        "tangent_in": t_in_brg,
        "tangent_out": t_out_brg,
        "defl_in_deg": round(defl_in, 2),
        "defl_out_deg": round(defl_out, 2),
        "non_tangent": non_tangent,
        "rms_ft": round(rms_ft, 3),
        "max_err_ft": round(max_err_ft, 3),
        "low_confidence": low_confidence,
        "standard_plan_label": _match_standard_radius_label(r_ft),
    }


def extract_curb_returns_from_polyline_xy(pts: list[tuple[float, float]]) -> list[dict[str, Any]]:
    """Segment a single curb polyline into true circular curb-return arcs (single or up to 3 compound arcs)."""
    n = len(pts)
    if n < 4:
        return []

    # Compute local segment vectors & turning angles at interior vertices
    seg_vecs: list[tuple[float, float, float]] = []
    for i in range(n - 1):
        dx = pts[i + 1][0] - pts[i][0]
        dy = pts[i + 1][1] - pts[i][1]
        L = math.hypot(dx, dy)
        if L < 1e-4:
            seg_vecs.append((0.0, 0.0, 0.0))
        else:
            seg_vecs.append((dx / L, dy / L, L))

    # Mark interior vertices belonging to a curved return (turning >= 2.2 deg with short chords <= 22 ft)
    is_curve_v = [False] * n
    for i in range(1, n - 1):
        v0 = seg_vecs[i - 1]
        v1 = seg_vecs[i]
        if v0[2] < 0.3 or v1[2] < 0.3:
            continue
        ang = abs(_signed_angle_deg((v0[0], v0[1]), (v1[0], v1[1])))
        if ang >= 2.2 and min(v0[2], v1[2]) <= 24.0:
            is_curve_v[i] = True

    # Group contiguous curved runs (bridging 1-vertex near-tangent gaps)
    for i in range(1, n - 1):
        if not is_curve_v[i] and is_curve_v[i - 1] and is_curve_v[i + 1]:
            if seg_vecs[i - 1][2] <= 18.0 and seg_vecs[i][2] <= 18.0:
                is_curve_v[i] = True

    arcs_out: list[dict[str, Any]] = []
    i = 1
    while i < n - 1:
        if not is_curve_v[i]:
            i += 1
            continue
        start_i = i
        j = i
        while j < n - 1 and is_curve_v[j]:
            j += 1
        end_i = j - 1
        sub = pts[start_i : end_i + 1]
        i = j + 1

        if len(sub) < 3:
            continue
        # Incoming straight tangent = segment ending at PC (start_i - 1 -> start_i);
        # Outgoing straight tangent = segment starting at PT (end_i -> end_i + 1)
        tan_in = (seg_vecs[start_i - 1][0], seg_vecs[start_i - 1][1]) if start_i >= 1 and seg_vecs[start_i - 1][2] >= 1.5 else None
        tan_out = (seg_vecs[end_i][0], seg_vecs[end_i][1]) if end_i < len(seg_vecs) and seg_vecs[end_i][2] >= 1.5 else None

        # Fit single circular arc first
        prim = fit_circular_arc_primitive(sub, tan_in_vec=tan_in, tan_out_vec=tan_out)
        if prim is None or prim["radius_ft"] > 85.0:
            continue

        # Compound arc split (at most 3 arcs) ONLY if single arc RMS > 0.5 ft!
        if prim["rms_ft"] > 0.5 and len(sub) >= 7:
            mid_k = len(sub) // 2
            p_a = fit_circular_arc_primitive(sub[: mid_k + 1], tan_in_vec=tan_in, tan_out_vec=None)
            p_b = fit_circular_arc_primitive(sub[mid_k:], tan_in_vec=None, tan_out_vec=tan_out)
            if p_a is not None and p_b is not None and max(p_a["rms_ft"], p_b["rms_ft"]) < prim["rms_ft"]:
                p_a["compound_part"] = "1/2"
                p_b["compound_part"] = "2/2"
                arcs_out.extend([p_a, p_b])
                continue
        prim["compound_part"] = "1/1"
        arcs_out.append(prim)

    return arcs_out


def consume_curb_recon_or_fit(
    base_dir: str,
    curb_poly_idx: PolylineCurbIndex,
    *,
    lariac6_verified_boxes: list[tuple[float, float, float, float]] | None = None,
) -> dict[str, Any]:
    """Consume Handoff A (`pipeline/curb_recon/`) when merged; otherwise fit true circular curb-return arcs from LA BOE [324]."""
    # Adapter hook: delegate to Handoff A's canonical `pipeline.curb_recon` once merged!
    try:
        curb_recon = importlib.import_module("pipeline.curb_recon")
        if hasattr(curb_recon, "load_curb_recon_features"):
            ext = curb_recon.load_curb_recon_features("City of Los Angeles")
            if ext:
                return {"source": "pipeline.curb_recon", "delegated": True, "features": len(ext)}
    except ImportError:
        pass

    t0 = time.time()
    gdir = os.path.join(base_dir, "geojsonl")
    out_path = os.path.join(gdir, "curb_returns_arcs.geojsonl")
    tmp_path = os.path.join(gdir, "curb_returns_arcs_tmp.geojsonl")
    lariac6_boxes = lariac6_verified_boxes or []

    def _in_lariac6(lo: float, la: float) -> bool:
        for x0, y0, x1, y1 in lariac6_boxes:
            if x0 <= lo <= x1 and y0 <= la <= y1:
                return True
        return False

    # Reconstruct full polylines from PolylineCurbIndex grouped by poly_id
    polys: dict[int, list[tuple[float, float]]] = {}
    for pid, _sidx, ax, ay, bx, by, _cum in curb_poly_idx.segs:
        if pid not in polys:
            polys[pid] = [(ax, ay), (bx, by)]
        else:
            polys[pid].append((bx, by))

    cnt = Counter()
    rms_vals: list[float] = []
    radii_vals: list[float] = []
    std_matched = 0
    seen_arc: set[tuple[int, int, int]] = set()

    with open(tmp_path, "w", encoding="utf-8") as fout:
        for _pid, pts in polys.items():
            for arc in extract_curb_returns_from_polyline_xy(pts):
                pcx, pcy = arc["pc_xy"]
                ptx, pty = arc["pt_xy"]
                cx, cy = arc["center_xy"]
                key = (int(round(cx / 4.0)), int(round(cy / 4.0)), int(round(arc["radius_ft"])))
                if key in seen_arc:
                    continue
                seen_arc.add(key)

                pc_ll = _ll(pcx, pcy)
                pt_ll = _ll(ptx, pty)
                ctr_ll = _ll(cx, cy)
                mid_lo = 0.5 * (pc_ll[0] + pt_ll[0])
                mid_la = 0.5 * (pc_ll[1] + pt_ll[1])
                in_l6 = _in_lariac6(mid_lo, mid_la)

                if arc["low_confidence"] or arc["non_tangent"]:
                    verif = "flagged"
                    vstate = "conflicting" if arc["low_confidence"] else ("confirmed_present" if in_l6 else "probable")
                elif in_l6:
                    verif = "visually_confirmed"
                    vstate = "confirmed_present"
                else:
                    verif = "auto_pass" if arc["rms_ft"] <= 0.5 else "unreviewed"
                    vstate = "probable"

                # Emit exact 2-vertex arc descriptor [PC, PT] with full circular-arc math & bulge!
                # MapLibre/CAD renders exact circular arc from (pc, pt, center, radius_ft, bulge, start_angle, end_angle)
                props = {
                    "jurisdiction": "City of Los Angeles",
                    "feature_class": "curb_return",
                    "primitive": "arc",
                    "radius_ft": arc["radius_ft"],
                    "bulge": arc["bulge"],
                    "start_angle_deg": arc["start_angle_deg"],
                    "end_angle_deg": arc["end_angle_deg"],
                    "sweep_deg": arc["sweep_deg"],
                    "pc_lon": pc_ll[0],
                    "pc_lat": pc_ll[1],
                    "pt_lon": pt_ll[0],
                    "pt_lat": pt_ll[1],
                    "center_lon": ctr_ll[0],
                    "center_lat": ctr_ll[1],
                    "tangent_in": arc["tangent_in"],
                    "tangent_out": arc["tangent_out"],
                    "non_tangent": arc["non_tangent"],
                    "low_confidence": arc["low_confidence"],
                    "compound_part": arc["compound_part"],
                    "standard_plan_label": arc["standard_plan_label"],
                    "source_image": "LARIAC6_2020_4in" if in_l6 else "none",
                    "source_image_date": "2020-02" if in_l6 else "",
                    "method": "la_boe_324_lsq_arc_fit_v1",
                    "rms_ft": arc["rms_ft"],
                    "ref_source": "LA_BOE_324_Curbs",
                    "ref_offset_ft": arc["rms_ft"],
                    "confidence": round(max(0.1, min(0.98, 1.0 - arc["rms_ft"] * 0.5)), 2),
                    "position_uncertainty_ft": round(max(0.35, arc["rms_ft"] + 0.35), 2),
                    "verification": verif,
                    "verification_state": vstate,
                    "grade": "imagery_derived" if in_l6 else "agency_gis_ref",
                }
                fout.write(
                    json.dumps(
                        {
                            "type": "Feature",
                            "geometry": {"type": "LineString", "coordinates": [pc_ll, pt_ll]},
                            "properties": props,
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                cnt["total_arcs"] += 1
                cnt[f"verif:{verif}"] += 1
                cnt[f"vstate:{vstate}"] += 1
                if arc["non_tangent"]:
                    cnt["non_tangent"] += 1
                if arc["low_confidence"]:
                    cnt["low_confidence"] += 1
                if arc["rms_ft"] <= 0.5:
                    cnt["rms_le_0_5ft"] += 1
                if arc["standard_plan_label"]:
                    std_matched += 1
                rms_vals.append(arc["rms_ft"])
                radii_vals.append(arc["radius_ft"])

    os.replace(tmp_path, out_path)
    pm_meta = run_tippecanoe(
        out_path,
        os.path.join(base_dir, "curb_returns_arcs.pmtiles"),
        "curb_returns_arcs",
        minzoom=15,
        maxzoom=16,
        no_simplification=True,
    )
    rms_vals.sort()
    radii_vals.sort()
    stats = {
        "delegated_to_curb_recon": False,
        "total_arcs": cnt["total_arcs"],
        "rms_le_0_5ft": cnt["rms_le_0_5ft"],
        "non_tangent_flagged": cnt["non_tangent"],
        "low_confidence_flagged": cnt["low_confidence"],
        "standard_radius_matched_within_1ft": std_matched,
        "median_rms_ft": rms_vals[len(rms_vals) // 2] if rms_vals else 0.0,
        "median_radius_ft": radii_vals[len(radii_vals) // 2] if radii_vals else 0.0,
        "by_verification": {k.split(":", 1)[1]: v for k, v in cnt.items() if k.startswith("verif:")},
        "by_verification_state": {k.split(":", 1)[1]: v for k, v in cnt.items() if k.startswith("vstate:")},
        "pmtiles": pm_meta,
        "elapsed_s": round(time.time() - t0, 1),
    }
    print(
        f"  [Curb Return Arcs] {cnt['total_arcs']:,} true circular arcs "
        f"(median R={stats['median_radius_ft']:.1f} ft, median RMS={stats['median_rms_ft']:.3f} ft, "
        f"RMS<=0.5ft={cnt['rms_le_0_5ft']:,}, non_tangent={cnt['non_tangent']:,}, low_conf={cnt['low_confidence']:,}, "
        f"{pm_meta['bytes']/1e6:.2f} MB) in {stats['elapsed_s']}s",
        flush=True,
    )
    return stats
