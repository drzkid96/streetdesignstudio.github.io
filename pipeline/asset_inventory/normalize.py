"""Engineering geometry normalization & reconstruction layer for SDS existing-conditions assets.

Converts raw GIS/OSM/Mapillary/CV observations into clean, standardized CAD-ready engineering geometry
following LADOT Drafting Standards for Striping and Signal Plans (Feb 2005, Plates 8–16):
- Back-of-sidewalk lines meet cleanly behind intersection corners with zero gaps.
- Driveways are rebuilt as straight, 90-degree perpendicular wings connecting curb face to back of sidewalk.
- Curb ramps reach the curb line cleanly and use standard LADOT radiating ramp plan geometry.
- Stop bars span cleanly with zero gaps; DYCL and lane lines meet stop bars/crosswalks cleanly without
  gaps and without passing perpendicularly through another line.
- All engineering dimensions, radii, widths, and lengths are rounded globally to 0.5 or 0.0 ft.
"""
from __future__ import annotations

import math
from typing import Any

from .geo import (
    angle_diff_deg,
    arc_bulge,
    bearing_deg,
    dist_ft,
    douglas_peucker,
    epsg2229_to_wgs84,
    fit_circle_least_squares,
    line_intersection_2d,
    offset_polyline,
    oriented_rectangle,
    point_to_segment_projection,
    ray_to_segment_intersection,
    round_half,
    segment_intersection_2d,
    wgs84_to_epsg2229,
)
from .representation_rules import (
    CURB_RAMP_FAMILIES,
    REPRESENTATION_LIBRARY,
    RULE_SCHEMA_VERSION,
    classify_curb_ramp_family,
)
from .schema import ASSET_TAXONOMY, CURB_COLOR_STYLE, resolve_catalog_block, resolve_mutcd_sign


def _to_xy(coords: list[list[float]]) -> list[tuple[float, float]]:
    return [wgs84_to_epsg2229(c[0], c[1]) for c in coords]


def _to_ll(pts: list[tuple[float, float]]) -> list[list[float]]:
    return [[round(lon, 7), round(lat, 7)] for lon, lat in (epsg2229_to_wgs84(x, y) for x, y in pts)]


def _polyline_segments_xy(asset: dict[str, Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    g = asset.get("geometry") or {}
    gt = g.get("type")
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    if gt == "LineString" and len(g.get("coordinates", [])) >= 2:
        pts = _to_xy(g["coordinates"])
        for i in range(len(pts) - 1):
            if dist_ft(pts[i], pts[i + 1]) > 0.05:
                segs.append((pts[i], pts[i + 1]))
    elif gt == "MultiLineString":
        for line in g.get("coordinates", []):
            if len(line) >= 2:
                pts = _to_xy(line)
                for i in range(len(pts) - 1):
                    if dist_ft(pts[i], pts[i + 1]) > 0.05:
                        segs.append((pts[i], pts[i + 1]))
    return segs


def _tessellate_dxf_bulge(
    p0: tuple[float, float],
    p1: tuple[float, float],
    bulge: float,
    steps: int = 16,
) -> list[tuple[float, float]]:
    """Expand an exact AutoCAD DXF LWPOLYLINE arc bulge (code 42 = tan(theta/4)) into arc points."""
    if abs(bulge) < 1e-5:
        return [p0, p1]
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    chord = math.hypot(dx, dy)
    if chord < 1e-6:
        return [p0, p1]
    theta = 4.0 * math.atan(bulge)
    sin_half = math.sin(theta / 2.0)
    if abs(sin_half) < 1e-6:
        return [p0, p1]
    radius = chord / (2.0 * abs(sin_half))
    sag_offset = (chord / 2.0) / math.tan(theta / 2.0)
    mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
    nx, ny = -dy / chord, dx / chord
    cx = mx + nx * sag_offset
    cy = my + ny * sag_offset
    a0 = math.atan2(p0[1] - cy, p0[0] - cx)
    out = [p0]
    for k in range(1, steps):
        ak = a0 + theta * (k / steps)
        out.append((cx + radius * math.cos(ak), cy + radius * math.sin(ak)))
    out.append(p1)
    return out


def _sample_curb_xy(asset: dict[str, Any]) -> list[tuple[float, float]]:
    """Return dense XY polyline along a curb, expanding EVERY circular-arc bulge (2-vertex OR multi-vertex)."""
    g = asset.get("geometry") or {}
    if g.get("type") != "LineString" or len(g.get("coordinates", [])) < 2:
        return []
    pts = _to_xy(g["coordinates"])
    norm = asset.get("normalized") or {}
    bulges = norm.get("bulges") or []
    if not bulges or not any(abs(float(b or 0.0)) > 1e-5 for b in bulges):
        return pts
    out: list[tuple[float, float]] = []
    for i in range(len(pts) - 1):
        b = float(bulges[i]) if i < len(bulges) and bulges[i] is not None else 0.0
        seg_pts = _tessellate_dxf_bulge(pts[i], pts[i + 1], b, steps=16)
        if out:
            out.extend(seg_pts[1:])
        else:
            out.extend(seg_pts)
    return out


def _bridge_faded_solid_markings(markings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bridge collinear faded solid line fragments across small wear gaps (<=12 ft) and merge
    gapped stop bars (<=15 ft). Never converts observed broken/dashed markings into solid lines."""
    solids: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    for m in markings:
        attrs = m["attributes"]
        pat = str(attrs.get("pattern") or "").lower()
        if m["geometry"]["type"] == "LineString" and pat in ("solid", "faded_solid", "double_yellow", "stop_bar", "limit_line"):
            solids.append(m)
        else:
            others.append(m)

    used = [False] * len(solids)
    merged: list[dict[str, Any]] = []
    for i, base in enumerate(solids):
        if used[i]:
            continue
        used[i] = True
        b_attrs = base["attributes"]
        b_color = str(b_attrs.get("color") or "white").lower()
        b_pat = str(b_attrs.get("pattern") or "solid").lower()
        max_gap = 15.0 if b_pat in ("stop_bar", "limit_line") else 12.0
        pts = douglas_peucker(_to_xy(base["geometry"]["coordinates"]), 0.12)
        if len(pts) < 2:
            merged.append(base)
            continue
        b_hdg = bearing_deg(pts[0], pts[-1])
        combined_obs = list(base["raw_observations"])
        bridged = False

        changed = True
        while changed:
            changed = False
            for j, cand in enumerate(solids):
                if used[j]:
                    continue
                c_attrs = cand["attributes"]
                if str(c_attrs.get("color") or "white").lower() != b_color:
                    continue
                if str(c_attrs.get("pattern") or "solid").lower() != b_pat:
                    continue
                c_pts = douglas_peucker(_to_xy(cand["geometry"]["coordinates"]), 0.12)
                if len(c_pts) < 2:
                    continue
                c_hdg = bearing_deg(c_pts[0], c_pts[-1])
                if angle_diff_deg(b_hdg, c_hdg, undirected=True) > 6.0:
                    continue
                pairs = [
                    (pts[-1], c_pts[0], lambda: pts + c_pts),
                    (pts[-1], c_pts[-1], lambda: pts + list(reversed(c_pts))),
                    (pts[0], c_pts[-1], lambda: c_pts + pts),
                    (pts[0], c_pts[0], lambda: list(reversed(c_pts)) + pts),
                ]
                for ea, eb, join_fn in pairs:
                    gap = dist_ft(ea, eb)
                    if gap <= max_gap:
                        rad = math.radians(b_hdg)
                        ux, uy = math.sin(rad), math.cos(rad)
                        lat_err = abs((eb[0] - ea[0]) * uy - (eb[1] - ea[1]) * ux)
                        if lat_err <= 0.75:
                            pts = douglas_peucker(join_fn(), 0.15)
                            b_hdg = bearing_deg(pts[0], pts[-1])
                            combined_obs.extend(cand["raw_observations"])
                            used[j] = True
                            bridged = True
                            changed = True
                            break
                if changed:
                    break

        rec = dict(base)
        rec["raw_observations"] = combined_obs
        rec["geometry"] = {"type": "LineString", "coordinates": _to_ll(pts)}
        rec.setdefault("_norm_notes", [])
        if bridged:
            rec["_norm_notes"].append("stop_bar_gap_closed" if b_pat in ("stop_bar", "limit_line") else "faded_solid_bridged")
        merged.append(rec)

    return merged + others


def _crosswalk_barrier_edges(crosswalks: list[dict[str, Any]]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Return both outer boundary lines of every crosswalk so striping never passes through crosswalks."""
    barriers: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for cw in crosswalks:
        attrs = cw["attributes"]
        width_ft = round_half(float(attrs.get("width_ft") or 10.0))
        g = cw["geometry"]
        if g["type"] == "LineString" and len(g["coordinates"]) >= 2:
            pts = _to_xy(g["coordinates"])
            a, b = pts[0], pts[-1]
        else:
            cx, cy = cw["centroid_xy_ft"]
            hdg = float(attrs.get("bearing_deg") or 90.0)
            span = round_half(float(attrs.get("length_ft") or 36.0))
            rad = math.radians(hdg)
            a = (cx - math.sin(rad) * span / 2.0, cy - math.cos(rad) * span / 2.0)
            b = (cx + math.sin(rad) * span / 2.0, cy + math.cos(rad) * span / 2.0)
        hdg = bearing_deg(a, b)
        rad = math.radians(hdg)
        vx, vy = math.cos(rad), -math.sin(rad)
        for sign in (-1.0, 1.0):
            off = sign * (width_ft / 2.0)
            barriers.append(((a[0] + vx * off, a[1] + vy * off), (b[0] + vx * off, b[1] + vy * off)))
    return barriers


def _enforce_striping_topology(
    markings: list[dict[str, Any]],
    crosswalks: list[dict[str, Any]],
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
) -> None:
    """Enforce strict LADOT / CA MUTCD striping topology rules:
    1. Stop bars have zero gaps and connect cleanly to adjacent DYCL centerlines without crossing.
    2. DYCL never stops short in a floating gap and never passes perpendicularly through a stop bar or crosswalk.
    3. Longitudinal lane/bike/solid markings never extend perpendicularly through stop bars or crosswalks."""
    stop_bars = [
        m for m in markings
        if m["geometry"]["type"] == "LineString"
        and str(m["attributes"].get("pattern") or "").lower() in ("stop_bar", "limit_line")
        and len(m["geometry"]["coordinates"]) >= 2
    ]
    dycls = [
        m for m in markings
        if m["geometry"]["type"] == "LineString"
        and str(m["attributes"].get("pattern") or "").lower() == "double_yellow"
        and len(m["geometry"]["coordinates"]) >= 2
    ]

    # Step 1: Snap stop bar ends cleanly to any nearby DYCL axis (close small gaps, trim overshoots)
    dycl_lines_xy = [douglas_peucker(_to_xy(d["geometry"]["coordinates"]), 0.15) for d in dycls]
    for sb in stop_bars:
        pts = douglas_peucker(_to_xy(sb["geometry"]["coordinates"]), 0.12)
        if len(pts) < 2:
            continue
        a, b = pts[0], pts[-1]
        sb_hdg = bearing_deg(a, b)
        changed = False
        for d_pts in dycl_lines_xy:
            if len(d_pts) < 2:
                continue
            d_hdg = bearing_deg(d_pts[0], d_pts[-1])
            if angle_diff_deg(sb_hdg, d_hdg, undirected=True) < 45.0:
                continue
            hit = line_intersection_2d(a, b, d_pts[0], d_pts[-1])
            if hit is None:
                continue
            hx, hy, t, _ = hit
            # Verify intersection is near the approach (within 18 ft of DYCL endpoint)
            if min(dist_ft((hx, hy), d_pts[0]), dist_ft((hx, hy), d_pts[-1])) > 24.0:
                continue
            L = dist_ft(a, b)
            if L < 2.0:
                continue
            # Extend stop bar to touch DYCL cleanly if gap <= 6 ft
            if -6.0 / L <= t < 0.0:
                a = (hx, hy)
                changed = True
            elif 1.0 < t <= 1.0 + 6.0 / L:
                b = (hx, hy)
                changed = True
            # Trim stop bar if it barely overshoots past DYCL into opposing lanes (<= 6 ft overshoot)
            elif 0.0 < t <= min(0.25, 6.0 / L):
                a = (hx, hy)
                changed = True
            elif max(0.75, 1.0 - 6.0 / L) <= t < 1.0:
                b = (hx, hy)
                changed = True
        if changed:
            sb["geometry"] = {"type": "LineString", "coordinates": _to_ll([a, b])}
            sb.setdefault("_norm_notes", []).append("stop_bar_closed_no_gap")

    # Step 1B: CA MUTCD Section 3B.16 / 5-ft stop-bar setback behind crosswalk —
    # never allow a limit line to sit inside or within 4.5 ft of a parallel crosswalk band.
    cw_axes: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    for cw in crosswalks:
        cg = cw["geometry"]
        if cg["type"] == "LineString" and len(cg["coordinates"]) >= 2:
            cpts = _to_xy(cg["coordinates"])
            cw_axes.append((cpts[0], cpts[-1], float(cw["attributes"].get("width_ft") or 10.0) * 0.5))
    for sb in stop_bars:
        pts = douglas_peucker(_to_xy(sb["geometry"]["coordinates"]), 0.12)
        if len(pts) < 2:
            continue
        a, b = pts[0], pts[-1]
        sb_mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        sb_hdg = bearing_deg(a, b)
        for ca, cb, cw_half_w in cw_axes:
            cw_hdg = bearing_deg(ca, cb)
            if angle_diff_deg(sb_hdg, cw_hdg, undirected=True) > 25.0:
                continue
            proj, d_axis, t_proj = point_to_segment_projection(sb_mid, ca, cb)
            if not (-0.15 <= t_proj <= 1.15):
                continue
            min_clear = cw_half_w + 5.0  # 5.0 ft behind crosswalk outer edge
            if d_axis < min_clear:
                # Determine which side of the crosswalk has the approaching DYCL / lane lines
                cw_len = dist_ft(ca, cb)
                if cw_len < 1.0:
                    continue
                tx, ty = (cb[0] - ca[0]) / cw_len, (cb[1] - ca[1]) / cw_len
                nx, ny = -ty, tx
                # Test +n vs -n: pick side closer to a nearby DYCL endpoint (the approaching leg side!)
                side_scores = []
                for sign in (1.0, -1.0):
                    probe = (proj[0] + sign * (cw_half_w + 18.0) * nx, proj[1] + sign * (cw_half_w + 18.0) * ny)
                    best_d = 999.0
                    for d_pts in dycl_lines_xy:
                        if len(d_pts) >= 2:
                            _, dd, _ = point_to_segment_projection(probe, d_pts[0], d_pts[-1])
                            best_d = min(best_d, dd)
                    side_scores.append((best_d, sign))
                side_scores.sort(key=lambda x: x[0])
                chosen_sign = side_scores[0][1]
                # Shift stop bar along chosen_sign * (nx, ny) to sit exactly min_clear from crosswalk axis
                cur_signed = (sb_mid[0] - proj[0]) * (chosen_sign * nx) + (sb_mid[1] - proj[1]) * (chosen_sign * ny)
                shift = min_clear - cur_signed
                if abs(shift) > 0.25:
                    dx_s = chosen_sign * nx * shift
                    dy_s = chosen_sign * ny * shift
                    a = (a[0] + dx_s, a[1] + dy_s)
                    b = (b[0] + dx_s, b[1] + dy_s)
                    sb["geometry"] = {"type": "LineString", "coordinates": _to_ll([a, b])}
                    sb["centroid_xy_ft"] = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
                    sb.setdefault("_norm_notes", []).append("stop_bar_setback_5ft_behind_crosswalk")
                break

    # Step 2: Build transverse barriers (all stop bars + crosswalk outer boundaries)
    transverse_barriers: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    for sb in stop_bars:
        pts = _to_xy(sb["geometry"]["coordinates"])
        if len(pts) >= 2:
            transverse_barriers.append((pts[0], pts[-1], "stop_bar"))
    for ba, bb in _crosswalk_barrier_edges(crosswalks):
        transverse_barriers.append((ba, bb, "crosswalk"))

    if not transverse_barriers:
        return

    # Step 3: Trim & terminate every longitudinal striping line cleanly at transverse barriers
    for m in markings:
        attrs = m["attributes"]
        pat = str(attrs.get("pattern") or "").lower()
        if m["geometry"]["type"] != "LineString" or pat in ("stop_bar", "limit_line") or attrs.get("symbol_type"):
            continue
        pts = douglas_peucker(_to_xy(m["geometry"]["coordinates"]), 0.12)
        if len(pts) < 2:
            continue
        p0, p1 = pts[0], pts[-1]
        m_len = dist_ft(p0, p1)
        if m_len < 1.0:
            continue
        m_hdg = bearing_deg(p0, p1)
        is_dycl = pat == "double_yellow"
        is_solid = pat in ("solid", "faded_solid", "double_yellow")
        max_extend = 24.0 if is_dycl else (12.0 if is_solid else 0.0)
        notes = m.setdefault("_norm_notes", [])

        # Check each barrier for (a) perpendicular crossing to trim or (b) nearby gap to close
        best_trim_start: float | None = None  # t in (0, 0.45] to move p0 forward
        best_trim_end: float | None = None    # t in [0.55, 1.0) to move p1 backward
        best_ext_start: tuple[float, float, float] | None = None  # (dist, hx, hy)
        best_ext_end: tuple[float, float, float] | None = None    # (dist, hx, hy)

        for ba, bb, b_kind in transverse_barriers:
            b_hdg = bearing_deg(ba, bb)
            # Only interact with approximately perpendicular lines (>= 45 deg angle difference)
            if angle_diff_deg(m_hdg, b_hdg, undirected=True) < 45.0:
                continue
            hit = line_intersection_2d(p0, p1, ba, bb)
            if hit is None:
                continue
            hx, hy, t, u = hit
            b_len = max(1e-6, dist_ft(ba, bb))
            # Allow a small margin (3 ft) on barrier ends so DYCL on road centerline meets half-width stop bars
            u_margin = (3.5 if is_dycl else 1.5) / b_len
            if not (-u_margin <= u <= 1.0 + u_margin):
                continue

            if 0.001 < t < 0.999:
                # Line passes perpendicularly THROUGH the stop bar / crosswalk -> trim cleanly!
                if t <= 0.45:
                    if best_trim_start is None or t > best_trim_start:
                        best_trim_start = t
                elif t >= 0.55:
                    if best_trim_end is None or t < best_trim_end:
                        best_trim_end = t
            elif max_extend > 0.0:
                if t <= 0.001:
                    gap = abs(t) * m_len
                    if 0.05 < gap <= max_extend:
                        if best_ext_start is None or gap < best_ext_start[0]:
                            best_ext_start = (gap, hx, hy)
                elif t >= 0.999:
                    gap = (t - 1.0) * m_len
                    if 0.05 < gap <= max_extend:
                        if best_ext_end is None or gap < best_ext_end[0]:
                            best_ext_end = (gap, hx, hy)

        new_p0, new_p1 = p0, p1
        trimmed = False
        extended = False
        if best_trim_start is not None:
            new_p0 = (p0[0] + best_trim_start * (p1[0] - p0[0]), p0[1] + best_trim_start * (p1[1] - p0[1]))
            trimmed = True
        elif best_ext_start is not None:
            new_p0 = (best_ext_start[1], best_ext_start[2])
            extended = True

        if best_trim_end is not None:
            new_p1 = (p0[0] + best_trim_end * (p1[0] - p0[0]), p0[1] + best_trim_end * (p1[1] - p0[1]))
            trimmed = True
        elif best_ext_end is not None:
            new_p1 = (best_ext_end[1], best_ext_end[2])
            extended = True

        if (trimmed or extended) and dist_ft(new_p0, new_p1) >= 2.0:
            m["geometry"] = {"type": "LineString", "coordinates": _to_ll([new_p0, new_p1])}
            if trimmed:
                notes.append("trimmed_at_perpendicular_line")
            if extended:
                notes.append("dycl_terminated_cleanly_no_gap" if is_dycl else "terminated_at_stop_bar")

    # Step 4: Trim any remaining linear striping that crosses a curb line (zero striping x curb crossings)
    if curb_segs and curb_grid:
        for m in markings:
            if m["geometry"]["type"] != "LineString" or m["attributes"].get("symbol_type"):
                continue
            pts = _to_xy(m["geometry"]["coordinates"])
            if len(pts) < 2:
                continue
            p0, p1 = pts[0], pts[-1]
            m_len = dist_ft(p0, p1)
            if m_len < 1.5:
                continue
            mid = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
            cand_ids = _query_segment_grid(curb_grid, mid, m_len * 0.6 + 10.0, cell_ft=60.0)
            cross_hits: list[tuple[float, float]] = []
            hdg_m = bearing_deg(p0, p1)
            for cid in cand_ids:
                ca, cb = curb_segs[cid]
                hit = line_intersection_2d(p0, p1, ca, cb)
                if hit is not None and 0.0 <= hit[3] <= 1.0 and 0.001 < hit[2] < 0.999:
                    theta = angle_diff_deg(hdg_m, bearing_deg(ca, cb), undirected=True)
                    inset_ft = min(15.0, max(1.0, 0.65 / max(0.04, math.sin(math.radians(theta)))))
                    cross_hits.append((hit[2], inset_ft))
            if cross_hits:
                # Keep the longest non-crossing sub-interval strictly inside the roadway
                cross_hits.sort(key=lambda x: x[0])
                cuts = [(0.0, 0.0)] + cross_hits + [(1.0, 0.0)]
                best_k = max(range(len(cuts) - 1), key=lambda k: cuts[k + 1][0] - cuts[k][0])
                t_lo, ins_lo = cuts[best_k]
                t_hi, ins_hi = cuts[best_k + 1]
                t0 = t_lo + (min(ins_lo / max(1.0, m_len), 0.25) if t_lo > 0.0 else 0.0)
                t1 = t_hi - (min(ins_hi / max(1.0, m_len), 0.25) if t_hi < 1.0 else 0.0)
                if t1 <= t0:
                    m["_drop_invalid"] = True
                    continue
                np0 = (p0[0] + t0 * (p1[0] - p0[0]), p0[1] + t0 * (p1[1] - p0[1]))
                np1 = (p0[0] + t1 * (p1[0] - p0[0]), p0[1] + t1 * (p1[1] - p0[1]))
                if dist_ft(np0, np1) >= 2.0:
                    m["geometry"] = {"type": "LineString", "coordinates": _to_ll([np0, np1])}
                    m.setdefault("_norm_notes", []).append("trimmed_at_curb_line")
                else:
                    m["_drop_invalid"] = True

    # Step 5: Guarantee ZERO perpendicular crossings between ANY two linear striping lines
    # Priority order: stop_bar > double_yellow > solid > broken/dashed
    def _stripe_prio(m: dict[str, Any]) -> int:
        pat = str(m["attributes"].get("pattern") or "").lower()
        if pat in ("stop_bar", "limit_line"):
            return 0
        if pat == "double_yellow":
            return 1
        if pat in ("solid", "faded_solid"):
            return 2
        return 3

    linear_markings = [
        m for m in markings
        if not m.get("_drop_invalid")
        and m["geometry"]["type"] == "LineString"
        and not m["attributes"].get("symbol_type")
        and len(m["geometry"]["coordinates"]) >= 2
    ]
    linear_markings.sort(key=_stripe_prio)
    accepted_segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    acc_grid: dict[tuple[int, int], list[int]] = {}
    for m in linear_markings:
        pts = _to_xy(m["geometry"]["coordinates"])
        p0, p1 = pts[0], pts[-1]
        m_len = dist_ft(p0, p1)
        if m_len < 1.5:
            m["_drop_invalid"] = True
            continue
        hdg = bearing_deg(p0, p1)
        mid = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
        cands = _query_segment_grid(acc_grid, mid, m_len * 0.6 + 15.0, cell_ft=60.0)
        cross_ts = []
        for idx in cands:
            qa, qb, qhdg = accepted_segs[idx]
            if angle_diff_deg(hdg, qhdg, undirected=True) < 38.0:
                continue
            hit = line_intersection_2d(p0, p1, qa, qb)
            if hit is not None and -0.04 <= hit[2] <= 1.04 and -0.04 <= hit[3] <= 1.04:
                cross_ts.append(max(0.0, min(1.0, hit[2])))
        if cross_ts:
            cuts = sorted([0.0] + cross_ts + [1.0])
            best_iv = max(((cuts[k], cuts[k + 1]) for k in range(len(cuts) - 1)), key=lambda iv: iv[1] - iv[0])
            inset = min(1.5 / max(1.0, m_len), 0.12)
            t0 = best_iv[0] + (inset if best_iv[0] > 0.0 or any(c <= 0.02 for c in cross_ts) else 0.0)
            t1 = best_iv[1] - (inset if best_iv[1] < 1.0 or any(c >= 0.98 for c in cross_ts) else 0.0)
            np0 = (p0[0] + t0 * (p1[0] - p0[0]), p0[1] + t0 * (p1[1] - p0[1]))
            np1 = (p0[0] + t1 * (p1[0] - p0[0]), p0[1] + t1 * (p1[1] - p0[1]))
            if dist_ft(np0, np1) < 2.0:
                m["_drop_invalid"] = True
                continue
            p0, p1 = np0, np1
            m["geometry"] = {"type": "LineString", "coordinates": _to_ll([p0, p1])}
            m.setdefault("_norm_notes", []).append("trimmed_at_perpendicular_line")
        elif len(pts) > 2:
            # Keep clean straight 2-point segment so DYCL +/-0.167 ft offset cannot self-cross at kinks
            m["geometry"] = {"type": "LineString", "coordinates": _to_ll([p0, p1])}
        idx_new = len(accepted_segs)
        accepted_segs.append((p0, p1, hdg))
        x0, x1 = int(math.floor(min(p0[0], p1[0]) / 60.0)), int(math.floor(max(p0[0], p1[0]) / 60.0))
        y0, y1 = int(math.floor(min(p0[1], p1[1]) / 60.0)), int(math.floor(max(p0[1], p1[1]) / 60.0))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                acc_grid.setdefault((gx, gy), []).append(idx_new)


def _build_segment_spatial_grid(
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
    cell_ft: float = 60.0,
) -> dict[tuple[int, int], list[int]]:
    grid: dict[tuple[int, int], list[int]] = {}
    for idx, (a, b) in enumerate(segments):
        x0 = int(math.floor(min(a[0], b[0]) / cell_ft))
        x1 = int(math.floor(max(a[0], b[0]) / cell_ft))
        y0 = int(math.floor(min(a[1], b[1]) / cell_ft))
        y1 = int(math.floor(max(a[1], b[1]) / cell_ft))
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                grid.setdefault((gx, gy), []).append(idx)
    return grid


def _query_segment_grid(
    grid: dict[tuple[int, int], list[int]],
    pt: tuple[float, float],
    radius_ft: float,
    cell_ft: float = 60.0,
) -> set[int]:
    x0 = int(math.floor((pt[0] - radius_ft) / cell_ft))
    x1 = int(math.floor((pt[0] + radius_ft) / cell_ft))
    y0 = int(math.floor((pt[1] - radius_ft) / cell_ft))
    y1 = int(math.floor((pt[1] + radius_ft) / cell_ft))
    hits: set[int] = set()
    for gx in range(x0, x1 + 1):
        for gy in range(y0, y1 + 1):
            bucket = grid.get((gx, gy))
            if bucket:
                hits.update(bucket)
    return hits


def classify_point_zone(
    pt: tuple[float, float],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    curb_grid: dict[tuple[int, int], list[int]],
    sw_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    sw_grid: dict[tuple[int, int], list[int]],
) -> tuple[str, dict[str, Any] | None]:
    """Shared roadway / sidewalk-parkway / private-property zone classifier used by both
    normalize.py and topology_audit.py so inspector placement and audits always agree 100%."""
    if not curb_segs or not curb_grid or not sw_segs or not sw_grid:
        return ("unknown", None)

    best_c = None
    best_dc = 55.1
    for cid in _query_segment_grid(curb_grid, pt, 55.0, cell_ft=60.0):
        ca, cb = curb_segs[cid]
        c_proj, d, _ = point_to_segment_projection(pt, ca, cb)
        if d < best_dc:
            best_dc = d
            best_c = (c_proj, ca, cb, d)

    if best_c is None:
        return ("unknown", None)

    c_proj, ca, cb, dc = best_c

    best_s = None
    best_dcs = 28.01
    for sid in _query_segment_grid(sw_grid, c_proj, 30.0, cell_ft=60.0):
        sa, sb = sw_segs[sid]
        s_proj, d_cs, _ = point_to_segment_projection(c_proj, sa, sb)
        if 1.5 <= d_cs < best_dcs:
            if _segment_crosses_any(c_proj, s_proj, curb_segs, curb_grid, eps=0.05):
                continue
            best_dcs = d_cs
            best_s = (s_proj, sa, sb, d_cs)

    if best_s is None:
        return ("unknown", None)

    s_proj, sa, sb, d_cs = best_s
    vx, vy = s_proj[0] - c_proj[0], s_proj[1] - c_proj[1]
    sw_w = d_cs
    v2 = sw_w * sw_w
    if v2 < 1.5:
        return ("unknown", None)
    px, py = pt[0] - c_proj[0], pt[1] - c_proj[1]
    proj_t = (px * vx + py * vy) / v2
    ds = dist_ft(pt, s_proj)
    meta = {
        "c_proj": c_proj,
        "ca": ca,
        "cb": cb,
        "dc": dc,
        "s_proj": s_proj,
        "sw_dir": (vx / sw_w, vy / sw_w),
        "sw_w": sw_w,
        "proj_t": proj_t,
    }
    if proj_t < -0.15 and dc > 2.5:
        return ("roadway", meta)
    if proj_t > 1.30 and ds > 4.0 and ds < dc:
        return ("private_property", meta)
    if dc <= sw_w + 5.0 and ds <= sw_w + 5.0:
        return ("sidewalk_parkway", meta)
    return ("unknown", meta)


def _validate_and_align_crosswalks(
    assets: list[dict[str, Any]],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    curb_grid: dict[tuple[int, int], list[int]],
    sw_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    sw_grid: dict[tuple[int, int], list[int]],
) -> list[dict[str, Any]]:
    """Inspector-grade crosswalk verification & alignment:
      - Ensures crosswalks sit in the roadway (nudges off sidewalks or rejects ungrounded noise)
      - Tests both crossing axis orientations to match real cross-street legs & curb ramps
      - Links crosswalks to NavigateLA / LA BOE curb ramps at both ends (aligns longitudinally)
      - Explicitly flags ADA missing ramps (one end or both ends) on aerial/official crosswalks,
        and drops unverified Mapillary-only phantom detections with zero connected ramps
      - Deduplicates to 1 clean curb-clipped crosswalk per crossing leg (inset 1.0 ft)."""
    cws = [a for a in assets if a["asset_type"] == "crosswalk"]
    others = [a for a in assets if a["asset_type"] != "crosswalk"]
    if not cws:
        return assets

    ramps = [a for a in assets if a["asset_type"] == "curb_ramp"]
    ramp_pts: list[tuple[dict[str, Any], tuple[float, float]]] = [
        (r, tuple(r.get("_curb_lip_xy") or r["centroid_xy_ft"])) for r in ramps
    ]
    # Intersection-center signal poles have attributes["intersection"] (LA corridor signals)
    sig_centers: list[tuple[float, float]] = [
        tuple(a["centroid_xy_ft"])
        for a in assets
        if a["asset_type"] == "traffic_signal_pole" and a["attributes"].get("intersection")
    ]

    def _cw_source_flags(a: dict[str, Any]) -> tuple[bool, bool]:
        src = (str(a.get("primary_source") or "") + " " + str(a["attributes"].get("detection_source") or "")).lower()
        is_mly = "mapillary" in src
        is_aerial = ("opencv" in src) or ("aerial_cv" in src)
        is_official = (not is_mly) and ("ladot" in src or "boe" in src or "rt-detr" in src or "manual" in src or is_aerial)
        return is_aerial, is_official

    def _clip_and_match_ramps(
        m_pt: tuple[float, float],
        hdg: float,
        half_orig: float,
    ) -> dict[str, Any] | None:
        rad = math.radians(hdg)
        ux, uy = math.sin(rad), math.cos(rad)
        pos_hit = None
        neg_hit = None
        if curb_segs and curb_grid:
            cand_ids = _query_segment_grid(curb_grid, m_pt, 56.0, cell_ft=60.0)
            for cid in cand_ids:
                ca, cb = curb_segs[cid]
                h_pos = ray_to_segment_intersection(m_pt, (ux, uy), ca, cb, max_dist_ft=54.0)
                if h_pos is not None and 5.0 <= h_pos[2] <= 54.0:
                    if pos_hit is None or h_pos[2] < pos_hit:
                        pos_hit = h_pos[2]
                h_neg = ray_to_segment_intersection(m_pt, (-ux, -uy), ca, cb, max_dist_ft=54.0)
                if h_neg is not None and 5.0 <= h_neg[2] <= 54.0:
                    if neg_hit is None or h_neg[2] < neg_hit:
                        neg_hit = h_neg[2]
        if pos_hit is not None and neg_hit is not None and 14.0 <= (pos_hit + neg_hit) <= 92.0:
            d_pos = max(5.0, pos_hit - 1.0)
            d_neg = max(5.0, neg_hit - 1.0)
            valid_curbs = True
        else:
            d_pos = min(half_orig, 22.0)
            d_neg = min(half_orig, 22.0)
            valid_curbs = False
        p0 = (m_pt[0] - ux * d_neg, m_pt[1] - uy * d_neg)
        p1 = (m_pt[0] + ux * d_pos, m_pt[1] + uy * d_pos)
        new_mid = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))

        # Match distinct closest curb ramps within 28.0 ft of p0 and p1
        best_r0 = None
        d_r0 = 28.1
        for r, rxy in ramp_pts:
            d = dist_ft(p0, rxy)
            if d < d_r0:
                d_r0 = d
                best_r0 = (r, rxy, d)
        best_r1 = None
        d_r1 = 28.1
        for r, rxy in ramp_pts:
            if best_r0 is not None and r["id"] == best_r0[0]["id"]:
                continue
            d = dist_ft(p1, rxy)
            if d < d_r1:
                d_r1 = d
                best_r1 = (r, rxy, d)
        # Also allow finding best_r1 first in case p0/p1 share competition
        if best_r0 is None or best_r1 is None:
            alt_r1 = None
            da1 = 28.1
            for r, rxy in ramp_pts:
                d = dist_ft(p1, rxy)
                if d < da1:
                    da1 = d
                    alt_r1 = (r, rxy, d)
            if alt_r1 is not None:
                alt_r0 = None
                da0 = 28.1
                for r, rxy in ramp_pts:
                    if r["id"] == alt_r1[0]["id"]:
                        continue
                    d = dist_ft(p0, rxy)
                    if d < da0:
                        da0 = d
                        alt_r0 = (r, rxy, d)
                n_first = (1 if best_r0 else 0) + (1 if best_r1 else 0)
                n_alt = (1 if alt_r0 else 0) + (1 if alt_r1 else 0)
                if n_alt > n_first:
                    best_r0, best_r1 = alt_r0, alt_r1

        n_ramps = (1 if best_r0 else 0) + (1 if best_r1 else 0)
        return {
            "hdg": hdg % 180.0,
            "p0": p0,
            "p1": p1,
            "mid": new_mid,
            "valid_curbs": valid_curbs,
            "symmetry_err": abs((pos_hit or 25.0) - (neg_hit or 25.0)),
            "n_ramps": n_ramps,
            "r0": best_r0,
            "r1": best_r1,
        }

    validated: list[tuple[tuple[int, int, float], float, dict[str, Any]]] = []
    for cw in cws:
        attrs = cw["attributes"]
        rels = cw.setdefault("relationships", {})
        is_aerial, is_official = _cw_source_flags(cw)
        src_str = f"{cw.get('primary_source', '')} {attrs.get('detection_source', '')}".lower()
        is_roadframe = ("road-frame" in src_str) or ("roadframe" in src_str)
        g = cw["geometry"]
        if g["type"] == "LineString" and len(g["coordinates"]) >= 2:
            pts = _to_xy(g["coordinates"])
            a, b = pts[0], pts[-1]
            mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
            hdg_a = bearing_deg(a, b) % 180.0
            half_orig = max(8.0, min(46.0 if is_roadframe else 32.0, dist_ft(a, b) / 2.0))
        else:
            mid = tuple(cw["centroid_xy_ft"])
            hdg_a = float(attrs.get("bearing_deg") or 90.0) % 180.0
            half_orig = max(8.0, min(28.0, float(attrs.get("length_ft") or 30.0) / 2.0))

        # Step 1: Ensure crosswalk center sits on the street roadway, not on sidewalk or private property
        zone, zmeta = classify_point_zone(mid, curb_segs, curb_grid, sw_segs, sw_grid)
        if zone in ("sidewalk_parkway", "private_property"):
            if zmeta is not None:
                c_proj = zmeta["c_proj"]
                sdx, sdy = zmeta["sw_dir"]
                nudged = (c_proj[0] - sdx * 16.0, c_proj[1] - sdy * 16.0)
                nz, _ = classify_point_zone(nudged, curb_segs, curb_grid, sw_segs, sw_grid)
                if nz in ("roadway", "unknown"):
                    mid = nudged
                    cw.setdefault("_norm_notes", []).append("crosswalk_nudged_from_sidewalk_into_roadway")
                elif not is_official:
                    continue
            elif not is_official:
                continue

        # Step 2: Try primary heading & cross-street perpendicular heading to hit opposite curbs + ramps
        res_a = _clip_and_match_ramps(mid, hdg_a, half_orig)
        res_b = _clip_and_match_ramps(mid, (hdg_a + 90.0) % 180.0, half_orig)

        if is_roadframe:
            # Road-Frame aerial crosswalks already know exact painted bar geometry and approach curb span.
            # Never flip 90 deg or chop wide boulevards to 22 ft; clamp flare overshoot to half_orig + 3 ft.
            rad_a = math.radians(hdg_a)
            ux_a, uy_a = math.sin(rad_a), math.cos(rad_a)
            if res_a["valid_curbs"]:
                cur_span = dist_ft(res_a["p0"], res_a["p1"])
                if cur_span > half_orig * 2.0 + 6.0:
                    p0_c = (mid[0] - ux_a * half_orig, mid[1] - uy_a * half_orig)
                    p1_c = (mid[0] + ux_a * half_orig, mid[1] + uy_a * half_orig)
                    res_a = dict(res_a, p0=p0_c, p1=p1_c, mid=mid)
            else:
                # Preserve the full Road-Frame curb-bounded span when sitting inside a wide intersection flare
                p0_c = (mid[0] - ux_a * half_orig, mid[1] - uy_a * half_orig)
                p1_c = (mid[0] + ux_a * half_orig, mid[1] + uy_a * half_orig)
                res_a = dict(res_a, p0=p0_c, p1=p1_c, mid=mid)
            chosen = res_a
        elif is_aerial or is_official:
            # Aerial CV and authoritative crossings already know painted bar orientation; only flip if primary fails curbs and cross hits curbs
            if res_a["valid_curbs"]:
                chosen = res_a
            elif res_b["valid_curbs"]:
                chosen = res_b
            else:
                chosen = res_a
        else:
            # For point-derived Mapillary crosswalks, pick the curb-hitting orientation with most ramps
            candidates = [r for r in (res_a, res_b) if r["valid_curbs"]]
            if not candidates:
                continue  # Mapillary point not bounded between valid curbs -> drop
            chosen = max(candidates, key=lambda r: (r["n_ramps"], -r["symmetry_err"]))

        mid = chosen["mid"]
        hdg = chosen["hdg"]

        # Step 3: Align crosswalk longitudinally to matched curb ramps
        # (<= 2.5 ft for pixel-verified Road-Frame aerial crosswalks; up to 18 ft for point estimates)
        max_shift_2 = 2.5 if is_roadframe else 18.0
        max_shift_1 = 2.5 if is_roadframe else 14.0
        rad = math.radians(hdg)
        lx, ly = math.cos(rad), -math.sin(rad)
        if chosen["r0"] is not None and chosen["r1"] is not None:
            r0_xy, r1_xy = chosen["r0"][1], chosen["r1"][1]
            rmid = (0.5 * (r0_xy[0] + r1_xy[0]), 0.5 * (r0_xy[1] + r1_xy[1]))
            dl = max(-max_shift_2, min(max_shift_2, (rmid[0] - mid[0]) * lx + (rmid[1] - mid[1]) * ly))
            if abs(dl) >= 0.25:
                shifted = (mid[0] + dl * lx, mid[1] + dl * ly)
                sz, _ = classify_point_zone(shifted, curb_segs, curb_grid, sw_segs, sw_grid)
                if sz in ("roadway", "unknown"):
                    re_clip = _clip_and_match_ramps(shifted, hdg, half_orig)
                    if re_clip["valid_curbs"] and re_clip["n_ramps"] >= 1:
                        if is_roadframe and dist_ft(re_clip["p0"], re_clip["p1"]) > half_orig * 2.0 + 6.0:
                            ux_s, uy_s = math.sin(rad), math.cos(rad)
                            re_clip = dict(
                                re_clip,
                                p0=(shifted[0] - ux_s * half_orig, shifted[1] - uy_s * half_orig),
                                p1=(shifted[0] + ux_s * half_orig, shifted[1] + uy_s * half_orig),
                                mid=shifted,
                            )
                        chosen = re_clip
                        mid = chosen["mid"]
        elif chosen["r0"] is not None or chosen["r1"] is not None:
            r_only_xy = (chosen["r0"] or chosen["r1"])[1]
            dl = max(-max_shift_1, min(max_shift_1, (r_only_xy[0] - mid[0]) * lx + (r_only_xy[1] - mid[1]) * ly))
            if abs(dl) >= 0.25:
                shifted = (mid[0] + dl * lx, mid[1] + dl * ly)
                sz, _ = classify_point_zone(shifted, curb_segs, curb_grid, sw_segs, sw_grid)
                if sz in ("roadway", "unknown"):
                    re_clip = _clip_and_match_ramps(shifted, hdg, half_orig)
                    if re_clip["valid_curbs"] and re_clip["n_ramps"] >= 1:
                        if is_roadframe and dist_ft(re_clip["p0"], re_clip["p1"]) > half_orig * 2.0 + 6.0:
                            ux_s, uy_s = math.sin(rad), math.cos(rad)
                            re_clip = dict(
                                re_clip,
                                p0=(shifted[0] - ux_s * half_orig, shifted[1] - uy_s * half_orig),
                                p1=(shifted[0] + ux_s * half_orig, shifted[1] + uy_s * half_orig),
                                mid=shifted,
                            )
                        chosen = re_clip
                        mid = chosen["mid"]

        # Step 4: Reject Mapillary phantom crosswalks sitting dead center in intersection box (< 18 ft of signal pole)
        if not is_official and not is_aerial and sig_centers:
            if min(dist_ft(mid, sc) for sc in sig_centers) < 18.0:
                continue

        # Final roadway containment guard after longitudinal alignment
        final_z, _ = classify_point_zone(mid, curb_segs, curb_grid, sw_segs, sw_grid)
        if final_z in ("sidewalk_parkway", "private_property") and not is_official:
            continue
        if final_z in ("sidewalk_parkway", "private_property") and is_aerial:
            continue

        # Step 5: Link curb ramps & stamp ADA inspection flags
        matched_ids: list[str] = []
        if chosen["r0"] is not None:
            matched_ids.append(chosen["r0"][0]["id"])
        if chosen["r1"] is not None:
            matched_ids.append(chosen["r1"][0]["id"])

        n_ramps = len(matched_ids)
        if n_ramps == 0 and not (is_aerial or is_official):
            # Drop unverified Mapillary-only crosswalks with zero connected ramps
            continue

        notes = cw.setdefault("_norm_notes", [])
        if chosen["valid_curbs"]:
            notes.append("crosswalk_clipped_between_curbs")
        if n_ramps >= 2:
            attrs["ramp_status"] = "both_ends"
            attrs["ramps_connected"] = 2
            attrs.pop("inspector_flag", None)
            rels["curb_ramp_ids"] = matched_ids
            notes.append("crosswalk_aligned_to_curb_ramps")
        elif n_ramps == 1:
            attrs["ramp_status"] = "missing_one_end"
            attrs["ramps_connected"] = 1
            attrs["inspector_flag"] = "ADA_MISSING_RAMP_ONE_END"
            rels["curb_ramp_ids"] = matched_ids
            notes.append("inspector_flag_missing_ramp_one_end")
        else:
            attrs["ramp_status"] = "missing_both_ends"
            attrs["ramps_connected"] = 0
            attrs["inspector_flag"] = "ADA_MISSING_RAMPS_BOTH_ENDS"
            rels["curb_ramp_ids"] = []
            notes.append("inspector_flag_missing_ramps_both_ends")

        cw["geometry"] = {"type": "LineString", "coordinates": _to_ll([chosen["p0"], chosen["p1"]])}
        cw["centroid_xy_ft"] = mid
        attrs["bearing_deg"] = round_half(hdg)
        src_tier = 0 if (is_official and not is_aerial) else (1 if is_roadframe else (2 if is_aerial else 3))
        prio = (src_tier, -n_ramps, -float(cw.get("confidence") or 0.0))
        validated.append((prio, hdg, cw))

    # Step 6: Deduplicate to at most 1 clean crosswalk per crossing leg
    kept_cws: list[dict[str, Any]] = []
    kept_meta: list[tuple[tuple[float, float], float]] = []
    for _prio, hdg, cw in sorted(validated, key=lambda item: item[0]):
        mid = tuple(cw["centroid_xy_ft"])
        dup = False
        for kmid, khdg in kept_meta:
            d = dist_ft(mid, kmid)
            if d < 25.0:
                dup = True
                break
            if d < 43.0 and angle_diff_deg(hdg, khdg, undirected=True) <= 29.0:
                dup = True
                break
        if dup:
            continue
        kept_cws.append(cw)
        kept_meta.append((mid, hdg))

    # Back-link each connected curb_ramp to its validated crosswalk
    ramp_by_id = {r["id"]: r for r in ramps}
    for cw in kept_cws:
        for rid in cw.get("relationships", {}).get("curb_ramp_ids", []):
            r = ramp_by_id.get(rid)
            if r is not None:
                r.setdefault("relationships", {})["crosswalk_id"] = cw["id"]

    return others + kept_cws


def _enforce_inspector_placement_rules(
    assets: list[dict[str, Any]],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    curb_grid: dict[tuple[int, int], list[int]],
    sw_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    sw_grid: dict[tuple[int, int], list[int]],
    driveway_zones: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Inspector placement enforcement across all corridor assets:
      1. Signal equipment proximity gate (no midblock orphan cabinets / ped signals / signal heads).
      2. Roadside furniture (hydrants, streetlights, poles, signs, signposts, ped signals, cabinets)
         snapped cleanly out of roadway travel lanes into parkways (<=26 ft) and cleared out of driveway aprons;
         deep midblock roadway CV scatter (>26 ft) rejected.
      3. Post-snap same-code MUTCD sign & signal cabinet re-deduplication.
      4. Stop bars validated against crosswalks/signals/R1-1 signs; off-road pavement symbols rejected;
         redundant stacked pavement arrows within 16 ft collapsed cleanly."""
    sig_poles = [a for a in assets if a["asset_type"] == "traffic_signal_pole"]
    sig_pts = [tuple(s["centroid_xy_ft"]) for s in sig_poles]
    cws = [a for a in assets if a["asset_type"] == "crosswalk"]
    cw_pts = [tuple(c["centroid_xy_ft"]) for c in cws]
    r11_pts = [
        tuple(a["centroid_xy_ft"])
        for a in assets
        if a["asset_type"] == "mutcd_sign" and str(a["attributes"].get("mutcd_code") or "").upper() == "R1-1"
    ]

    ROADSIDE_TYPES = {
        "fire_hydrant",
        "streetlight",
        "utility_pole",
        "traffic_signal_cabinet",
        "pedestrian_signal_equipment",
        "signpost",
        "mutcd_sign",
    }

    def _is_live_mly_cv(a: dict[str, Any]) -> bool:
        src = (str(a.get("primary_source") or "") + " " + str(a["attributes"].get("detection_source") or "")).lower()
        return "mapillary street-level" in src or "street_level_cv" in src

    def _is_live_aerial_cv(a: dict[str, Any]) -> bool:
        src = (str(a.get("primary_source") or "") + " " + str(a["attributes"].get("detection_source") or "")).lower()
        return "opencv z" in src or "aerial imagery cv" in src

    def _in_any_driveway(pt: tuple[float, float], pad_w: float = 1.0, pad_d: float = 1.5) -> dict[str, Any] | None:
        for dz in driveway_zones:
            px, py = pt[0] - dz["proj"][0], pt[1] - dz["proj"][1]
            along = px * dz["tx"] + py * dz["ty"]
            perp = px * dz["nx"] + py * dz["ny"]
            if abs(along) <= dz["half_w"] + pad_w and (-pad_d <= perp <= dz["depth_ft"] + pad_d):
                return dz
        return None

    def _clear_from_driveways(
        pt: tuple[float, float],
        parkway_off: float,
    ) -> tuple[tuple[float, float], bool, bool]:
        if not driveway_zones:
            return pt, False, False
        hit_d = _in_any_driveway(pt, pad_w=2.0, pad_d=2.5)
        if hit_d is None:
            return pt, False, False
        along = (pt[0] - hit_d["proj"][0]) * hit_d["tx"] + (pt[1] - hit_d["proj"][1]) * hit_d["ty"]
        s0 = 1.0 if along >= 0.0 else -1.0
        for sgn in (s0, -s0):
            for off_w in (hit_d["half_w"] + 3.5, hit_d["half_w"] + 6.0, hit_d["half_w"] + 10.0):
                cand_curb = (hit_d["proj"][0] + sgn * hit_d["tx"] * off_w, hit_d["proj"][1] + sgn * hit_d["ty"] * off_w)
                _, new_m = classify_point_zone(cand_curb, curb_segs, curb_grid, sw_segs, sw_grid)
                if new_m is not None:
                    cp = new_m["c_proj"]
                    sdx, sdy = new_m["sw_dir"]
                    poff = min(parkway_off, max(0.8, new_m["sw_w"] * 0.35))
                    cand_pt = (cp[0] + sdx * poff, cp[1] + sdy * poff)
                else:
                    cand_pt = (cand_curb[0] + hit_d["nx"] * parkway_off, cand_curb[1] + hit_d["ny"] * parkway_off)
                if _in_any_driveway(cand_pt, pad_w=1.5, pad_d=2.0) is None:
                    return cand_pt, True, False
        return pt, False, True

    out_assets: list[dict[str, Any]] = []
    kept_cabs_xy: list[tuple[float, float]] = []

    # Process cabinets in priority order (non-CV / higher sightings first) so intersection cabinet dedup is deterministic
    ordered_assets = sorted(
        assets,
        key=lambda x: (
            0 if x["asset_type"] != "traffic_signal_cabinet" else 1,
            -int(x["attributes"].get("cv_sightings") or 1),
            -float(x.get("confidence") or 0.0),
        ),
    )

    sym_candidates: list[dict[str, Any]] = []
    sign_candidates: list[dict[str, Any]] = []

    for a in ordered_assets:
        atype = a["asset_type"]
        attrs = a["attributes"]
        is_mly = _is_live_mly_cv(a)
        is_aer = _is_live_aerial_cv(a)

        # 1a. Mast-arm signal heads do not snap to parkways; enforce proximity immediately
        if atype == "traffic_signal_head" and sig_pts:
            pt = tuple(a["centroid_xy_ft"])
            if min(dist_ft(pt, sp) for sp in sig_pts) > 95.0:
                continue

        # 2. Roadside furniture parkway placement & driveway clearance (2-pass convergence), then post-snap signal proximity
        if atype in ROADSIDE_TYPES and a["geometry"].get("type") == "Point":
            orig_pt = tuple(a["centroid_xy_ft"])
            cur_pt = orig_pt
            parkway_off = 1.5 if atype == "traffic_signal_cabinet" else 2.0
            drop_me = False
            snapped_to_parkway = False
            cleared_any_dwy = False
            last_meta = None

            for _pass in range(2):
                zone, meta = classify_point_zone(cur_pt, curb_segs, curb_grid, sw_segs, sw_grid)
                if meta is None:
                    break
                last_meta = meta
                sdx, sdy = meta["sw_dir"]
                sw_w = float(meta["sw_w"])
                perp_off = (cur_pt[0] - meta["c_proj"][0]) * sdx + (cur_pt[1] - meta["c_proj"][1]) * sdy
                fh_outside_sw = (
                    atype == "fire_hydrant"
                    and (zone != "sidewalk" or perp_off < 1.2 or perp_off > max(2.2, sw_w - 1.2))
                )
                if zone == "roadway" or fh_outside_sw:
                    if _pass == 0 and zone == "roadway" and meta["dc"] > 26.0 and is_mly:
                        drop_me = True
                        break
                    if atype == "fire_hydrant":
                        poff = min(2.2, max(1.2, sw_w * 0.25))
                        poff = min(poff, max(0.8, sw_w - 1.2))
                    else:
                        poff = min(parkway_off, max(0.8, sw_w * 0.35))
                    cand = (meta["c_proj"][0] + sdx * poff, meta["c_proj"][1] + sdy * poff)
                    cand, cleared_dwy, still_blocked = _clear_from_driveways(cand, poff)
                    if still_blocked and is_mly:
                        drop_me = True
                        break
                    cur_pt = cand
                    snapped_to_parkway = True
                    if cleared_dwy:
                        cleared_any_dwy = True
                    if atype == "traffic_signal_cabinet":
                        attrs["bearing_deg"] = round_half(bearing_deg(meta["ca"], meta["cb"]))
                else:
                    poff = min(parkway_off, max(0.8, sw_w * 0.35))
                    cleared_pt, cleared_dwy, still_blocked = _clear_from_driveways(cur_pt, poff)
                    if still_blocked and is_mly:
                        drop_me = True
                        break
                    if cleared_dwy:
                        cur_pt = cleared_pt
                        cleared_any_dwy = True
                    else:
                        break

            if drop_me:
                continue
            final_z, _ = classify_point_zone(cur_pt, curb_segs, curb_grid, sw_segs, sw_grid)
            if final_z == "roadway" and is_mly:
                continue
            final_pt = cur_pt
            if final_pt != orig_pt:
                lon, lat = epsg2229_to_wgs84(final_pt[0], final_pt[1])
                a["geometry"] = {"type": "Point", "coordinates": [round(lon, 7), round(lat, 7)]}
                a["centroid_xy_ft"] = final_pt
            if snapped_to_parkway:
                attrs["parkway_snap_ft"] = round_half(dist_ft(orig_pt, final_pt))
                a.setdefault("_norm_notes", []).append("snapped_from_roadway_to_parkway")
                if atype == "fire_hydrant":
                    a["_norm_notes"].append("snapped_fh_between_curb_and_back_of_sidewalk")
            if cleared_any_dwy:
                a.setdefault("_norm_notes", []).append("cleared_from_driveway_apron")
            if atype == "traffic_signal_cabinet" and last_meta is not None:
                attrs["_sw_max_w"] = max(1.5, last_meta["sw_w"] - 0.5)

            if sig_pts:
                min_sig_after = min(dist_ft(final_pt, sp) for sp in sig_pts)
                if atype == "traffic_signal_cabinet":
                    if min_sig_after > 85.0:
                        continue
                    if any(dist_ft(final_pt, kp) <= 65.0 for kp in kept_cabs_xy):
                        continue
                elif atype == "pedestrian_signal_equipment":
                    min_cw_after = min((dist_ft(final_pt, cp) for cp in cw_pts), default=999.0)
                    if min_sig_after > 85.0 and min_cw_after > 25.0:
                        continue

            if atype == "traffic_signal_cabinet":
                kept_cabs_xy.append(final_pt)
            if atype == "mutcd_sign":
                code_u = str(attrs.get("mutcd_code") or "").upper()
                if code_u == "R1-1" and sig_pts:
                    min_sig_r11 = min(dist_ft(final_pt, sp) for sp in sig_pts)
                    if min_sig_r11 <= 55.0:
                        if is_mly:
                            continue  # noisy CV R1-1 stop sign bleeding into a signalized intersection
                        attrs["inspector_flag"] = "CONTROL_CONFLICT_STOP_AT_SIGNAL"
                        a.setdefault("_norm_notes", []).append("flagged_stop_sign_at_signal")
                sign_candidates.append(a)
                continue
            out_assets.append(a)
            continue

        # 3. Stop bars & aerial striping roadway-containment + control/lane topology checks
        if atype == "pavement_marking":
            pat = str(attrs.get("pattern") or "").lower()
            sym = attrs.get("symbol_type")
            if sym:
                pt = tuple(a["centroid_xy_ft"])
                zone, _ = classify_point_zone(pt, curb_segs, curb_grid, sw_segs, sw_grid)
                if zone in ("sidewalk_parkway", "private_property") and (is_mly or is_aer):
                    continue
                sym_candidates.append(a)
                continue
            if a["geometry"].get("type") == "LineString" and len(a["geometry"]["coordinates"]) >= 2:
                pts = _to_xy(a["geometry"]["coordinates"])
                mid = (0.5 * (pts[0][0] + pts[-1][0]), 0.5 * (pts[0][1] + pts[-1][1]))
                if pat in ("stop_bar", "limit_line"):
                    app_ctrl = str(attrs.get("approach_control") or "").lower()
                    if app_ctrl in ("free_flow", "yield"):
                        continue  # CA MUTCD: never emit stop bar on free-flow TWSC major or yield leg
                    if is_aer or is_mly:
                        d_cw = min((dist_ft(mid, cp) for cp in cw_pts), default=999.0)
                        d_sig = min((dist_ft(mid, sp) for sp in sig_pts), default=999.0)
                        d_r11 = min((dist_ft(mid, rp) for rp in r11_pts), default=999.0)
                        if d_cw < 3.5:
                            continue  # stop bar directly inside crosswalk bars
                        if d_cw > 35.0 and d_sig > 85.0 and d_r11 > 45.0:
                            continue  # floating midblock false stop bar
                elif pat == "double_yellow" and bool(attrs.get("one_way", False)):
                    continue  # CA MUTCD: zero DYCL on confirmed one-way or divided carriageways
                elif is_aer:
                    z_st, zm_st = classify_point_zone(mid, curb_segs, curb_grid, sw_segs, sw_grid)
                    if z_st == "private_property" or (z_st == "sidewalk_parkway" and zm_st and zm_st["proj_t"] >= 0.25 and zm_st["dc"] > 2.5):
                        continue

        out_assets.append(a)

    # 3B. Enforce >= 7.5 ft minimum spacing between parallel interior travel_lane markings
    #     (prevents duplicate / impossible <7.5 ft travel lanes where closely spaced intersections meet)
    travel_marks: list[tuple[float, tuple[float, float], tuple[float, float], float, dict[str, Any]]] = []
    non_travel_out: list[dict[str, Any]] = []
    for a in out_assets:
        attrs = a.get("attributes") or {}
        if (
            a.get("asset_type") == "pavement_marking"
            and not attrs.get("symbol_type")
            and str(attrs.get("lane_role") or "") == "travel_lane"
            and str(attrs.get("pattern") or "").lower() in ("solid", "broken", "dashed", "lane_line")
            and a.get("geometry", {}).get("type") == "LineString"
            and len(a["geometry"]["coordinates"]) >= 2
        ):
            pts = _to_xy(a["geometry"]["coordinates"])
            p0, p1 = pts[0], pts[-1]
            L = dist_ft(p0, p1)
            travel_marks.append((L, p0, p1, bearing_deg(p0, p1) % 180.0, a))
        else:
            non_travel_out.append(a)
    travel_marks.sort(key=lambda x: -x[0])
    kept_travel: list[tuple[tuple[float, float], tuple[float, float], float, dict[str, Any]]] = []
    for L, p0, p1, hdg, a in travel_marks:
        mid = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
        rad = math.radians(hdg)
        ux, uy = math.sin(rad), math.cos(rad)
        nx, ny = math.cos(rad), -math.sin(rad)
        s0, s1 = sorted((p0[0] * ux + p0[1] * uy, p1[0] * ux + p1[1] * uy))
        too_close = False
        for kp0, kp1, khdg, _ka in kept_travel:
            if angle_diff_deg(hdg, khdg, undirected=True) > 12.0:
                continue
            kmid = (0.5 * (kp0[0] + kp1[0]), 0.5 * (kp0[1] + kp1[1]))
            if abs((mid[0] - kmid[0]) * nx + (mid[1] - kmid[1]) * ny) >= 7.6:
                continue
            ks0, ks1 = sorted((kp0[0] * ux + kp0[1] * uy, kp1[0] * ux + kp1[1] * uy))
            ov = min(s1, ks1) - max(s0, ks0)
            if ov >= 0.45 * min(max(1.0, s1 - s0), max(1.0, ks1 - ks0)):
                too_close = True
                break
        if not too_close:
            kept_travel.append((p0, p1, hdg, a))
    out_assets = non_travel_out + [x[3] for x in kept_travel]

    # 4. Post-snap same-code MUTCD sign re-deduplication (<= 19 ft after snapping onto parkway)
    def _sign_prio(s: dict[str, Any]) -> tuple[int, float]:
        src = str(s.get("primary_source") or "").lower()
        is_official = 0 if ("ladot" in src or "osm" in src or not _is_live_mly_cv(s)) else 1
        return (is_official, -float(s.get("confidence") or 0.0))

    kept_signs: list[dict[str, Any]] = []
    sign_grid: dict[tuple[int, int], list[int]] = {}
    for s in sorted(sign_candidates, key=_sign_prio):
        cx, cy = s["centroid_xy_ft"]
        code = str(s["attributes"].get("mutcd_code") or "").upper()
        gx, gy = int(math.floor(cx / 25.0)), int(math.floor(cy / 25.0))
        merged = None
        if code:
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for ki in sign_grid.get((gx + dx, gy + dy), ()):
                        ks = kept_signs[ki]
                        if str(ks["attributes"].get("mutcd_code") or "").upper() == code and dist_ft((cx, cy), ks["centroid_xy_ft"]) <= 19.0:
                            merged = ks
                            break
                    if merged is not None:
                        break
                if merged is not None:
                    break
        if merged is not None:
            if "streetview_url" in s["attributes"] and "streetview_url" not in merged["attributes"]:
                merged["attributes"]["streetview_url"] = s["attributes"]["streetview_url"]
                merged["attributes"]["mapillary_photo_id"] = s["attributes"].get("mapillary_photo_id")
            continue
        ki = len(kept_signs)
        kept_signs.append(s)
        sign_grid.setdefault((gx, gy), []).append(ki)

    # 5. Pavement symbol deduplication (prefer compound arrows; collapse stacked CV symbols <= 16 ft)
    def _sym_prio(m: dict[str, Any]) -> tuple[int, int, int, float]:
        sym_name = str(m["attributes"].get("symbol_type") or "")
        is_compound = 0 if ("through_" in sym_name and ("left" in sym_name or "right" in sym_name)) else 1
        is_official = 0 if not _is_live_mly_cv(m) else 1
        sightings = int(m["attributes"].get("cv_sightings") or 1)
        return (is_official, is_compound, -sightings, -float(m.get("confidence") or 0.0))

    kept_syms: list[dict[str, Any]] = []
    for m in sorted(sym_candidates, key=_sym_prio):
        pt = tuple(m["centroid_xy_ft"])
        m_is_cv = _is_live_mly_cv(m)
        dup = False
        for km in kept_syms:
            d = dist_ft(pt, km["centroid_xy_ft"])
            if d < 7.5:
                dup = True
                break
            if (m_is_cv or _is_live_mly_cv(km)) and d <= 16.0:
                dup = True
                break
        if dup:
            continue
        kept_syms.append(m)

    return out_assets + kept_signs + kept_syms


def _segment_crosses_any(
    a: tuple[float, float],
    b: tuple[float, float],
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
    grid: dict[tuple[int, int], list[int]],
    *,
    cell_ft: float = 60.0,
    eps: float = 0.005,
) -> bool:
    if not segs or not grid:
        return False
    mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
    rad = dist_ft(a, b) * 0.55 + 4.0
    for cid in _query_segment_grid(grid, mid, rad, cell_ft=cell_ft):
        ca, cb = segs[cid]
        hit = line_intersection_2d(a, b, ca, cb)
        if hit is not None and eps < hit[2] < (1.0 - eps) and eps < hit[3] < (1.0 - eps):
            return True
    return False


def _clean_polyline_against_curbs(
    pts: list[tuple[float, float]],
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    curb_grid: dict[tuple[int, int], list[int]],
) -> list[list[tuple[float, float]]]:
    """Guarantee ZERO segments of a back-of-sidewalk polyline cross ANY curb segment.
    Splits any crossing segment 1.5 ft clear of the curb face and discards tiny stubs."""
    if not curb_segs or not curb_grid or len(pts) < 2:
        return [pts] if len(pts) >= 2 else []

    out_chains: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = [pts[0]]
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        L = dist_ft(a, b)
        if L < 0.2:
            continue
        mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        cross_ts: list[float] = []
        for cid in _query_segment_grid(curb_grid, mid, L * 0.55 + 4.0, cell_ft=60.0):
            ca, cb = curb_segs[cid]
            hit = line_intersection_2d(a, b, ca, cb)
            if hit is not None and 0.005 < hit[2] < 0.995 and 0.005 < hit[3] < 0.995:
                cross_ts.append(hit[2])
        if not cross_ts:
            cur.append(b)
        else:
            # Trim back 1.5 ft before first crossing and start a new chain 1.5 ft after last crossing
            cross_ts.sort()
            inset = min(1.5 / max(1.0, L), 0.45)
            t_before = cross_ts[0] - inset
            if t_before > 0.05:
                cur.append((a[0] + t_before * (b[0] - a[0]), a[1] + t_before * (b[1] - a[1])))
            if len(cur) >= 2:
                out_chains.append(cur)
            t_after = cross_ts[-1] + inset
            if t_after < 0.95:
                p_after = (a[0] + t_after * (b[0] - a[0]), a[1] + t_after * (b[1] - a[1]))
                cur = [p_after, b]
            else:
                cur = []
    if len(cur) >= 2:
        out_chains.append(cur)

    # Keep only valid non-stub chains (>= 2.5 ft total length)
    valid: list[list[tuple[float, float]]] = []
    for ch in out_chains:
        tot = sum(dist_ft(ch[k], ch[k + 1]) for k in range(len(ch) - 1))
        if tot >= 2.5:
            valid.append(ch)
    return valid


def _dedupe_and_stitch_polylines(
    assets: list[dict[str, Any]],
    asset_type: str,
    *,
    max_gap_ft: float = 8.5,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
) -> list[dict[str, Any]]:
    """Remove duplicate overlapping polyline segments (Z16 tile overlaps / double-digitized GIS)
    and stitch open endpoints within max_gap_ft into continuous polylines.
    For sidewalks, every stitched bridge is strictly checked never to cross a curb line."""
    def _is_target(a: dict[str, Any]) -> bool:
        if a["asset_type"] != asset_type:
            return False
        if asset_type == "curb":
            if str(a["attributes"].get("subtype") or "").lower() == "driveway" or a["attributes"].get("is_driveway"):
                return False
        elif asset_type == "sidewalk":
            if a["attributes"].get("presence_state", "present") != "present":
                return False
        return a["geometry"]["type"] == "LineString" and len(a["geometry"]["coordinates"]) >= 2

    targets = [a for a in assets if _is_target(a)]
    others = [a for a in assets if not _is_target(a)]
    if not targets:
        return assets

    # Step 1: Simplify and drop duplicate overlapping segments within each polyline and across polylines
    # Sort longest polylines first so authoritative continuous runs keep priority over short tile fragments
    polys: list[tuple[dict[str, Any], list[tuple[float, float]]]] = []
    dp_tol = 0.03 if asset_type == "curb" else 0.15
    for a in targets:
        pts = douglas_peucker(_to_xy(a["geometry"]["coordinates"]), dp_tol)
        if len(pts) >= 2:
            # For back-of-sidewalk, immediately clean any raw GIS segment crossing a curb
            if asset_type == "sidewalk" and curb_segs and curb_grid:
                chains = _clean_polyline_against_curbs(pts, curb_segs, curb_grid)
                for idx_c, ch in enumerate(chains):
                    rec = a if idx_c == 0 else {
                        **a,
                        "id": f"{a['id']}_s{idx_c}",
                        "attributes": dict(a["attributes"]),
                        "relationships": dict(a.get("relationships", {})),
                        "_norm_notes": list(a.get("_norm_notes", [])) + ["trimmed_before_curb_no_crossing"],
                    }
                    polys.append((rec, ch))
            else:
                polys.append((a, pts))

    polys.sort(key=lambda pair: -sum(dist_ft(pair[1][k], pair[1][k + 1]) for k in range(len(pair[1]) - 1)))

    # Segment-level spatial deduplication (removes Z16 tile overlaps & double-digitized runs)
    kept_segs: list[tuple[tuple[float, float], tuple[float, float], float, float]] = []
    seg_grid: dict[tuple[int, int], list[int]] = {}
    deduped_polys: list[tuple[dict[str, Any], list[tuple[float, float]]]] = []

    def _is_dup_seg(p0: tuple[float, float], p1: tuple[float, float]) -> bool:
        L = dist_ft(p0, p1)
        if L < 0.25:
            return True
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        hdg = bearing_deg(p0, p1)
        gx, gy = int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for si in seg_grid.get((gx + dx, gy + dy), ()):
                    qa, qb, qhdg, qL = kept_segs[si]
                    if angle_diff_deg(hdg, qhdg, undirected=True) > 10.5:
                        continue
                    # True duplicate/overlapping segment must have BOTH endpoints on top of (qa, qb)
                    # (never falsely drops consecutive short chords along a circular curb return arc!)
                    _, d0, _ = point_to_segment_projection(p0, qa, qb)
                    _, d1, _ = point_to_segment_projection(p1, qa, qb)
                    if d0 <= 1.2 and d1 <= 1.2:
                        if L <= qL + 2.0:
                            return True
                        qmx, qmy = 0.5 * (qa[0] + qb[0]), 0.5 * (qa[1] + qb[1])
                        if abs(L - qL) <= 2.5 and dist_ft((mx, my), (qmx, qmy)) <= 1.5:
                            return True
        return False

    def _register_chain(chain: list[tuple[float, float]]) -> None:
        for k in range(len(chain) - 1):
            p0, p1 = chain[k], chain[k + 1]
            L = dist_ft(p0, p1)
            if L < 0.25:
                continue
            si = len(kept_segs)
            kept_segs.append((p0, p1, bearing_deg(p0, p1), L))
            mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
            seg_grid.setdefault((int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))), []).append(si)

    for rec, pts in polys:
        sub_chains: list[list[tuple[float, float]]] = []
        cur_ch: list[tuple[float, float]] = []
        for k in range(len(pts) - 1):
            p0, p1 = pts[k], pts[k + 1]
            if _is_dup_seg(p0, p1):
                if len(cur_ch) >= 2:
                    sub_chains.append(cur_ch)
                cur_ch = []
            else:
                if not cur_ch:
                    cur_ch = [p0, p1]
                else:
                    cur_ch.append(p1)
        if len(cur_ch) >= 2:
            sub_chains.append(cur_ch)
        for idx_s, ch in enumerate(sub_chains):
            if sum(dist_ft(ch[k], ch[k + 1]) for k in range(len(ch) - 1)) < 1.5:
                continue
            _register_chain(ch)
            out_rec = rec if idx_s == 0 else {
                **rec,
                "id": f"{rec['id']}_d{idx_s}",
                "attributes": dict(rec["attributes"]),
                "relationships": dict(rec.get("relationships", {})),
                "_norm_notes": list(rec.get("_norm_notes", [])),
            }
            deduped_polys.append((out_rec, ch))

    # Step 2: Stitch consecutive endpoints within max_gap_ft into continuous polylines
    # Iterative greedy merge of closest valid endpoint pairs (fast via 20-ft spatial grid)
    active = [True] * len(deduped_polys)
    chains = [list(pts) for _, pts in deduped_polys]
    recs = [rec for rec, _ in deduped_polys]
    merged_flags = [False] * len(deduped_polys)

    for _pass in range(4):
        ep_grid: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for i, ch in enumerate(chains):
            if not active[i] or len(ch) < 2:
                continue
            for end_idx in (0, -1):
                ep = ch[end_idx]
                ep_grid.setdefault((int(math.floor(ep[0] / 20.0)), int(math.floor(ep[1] / 20.0))), []).append((i, end_idx))

        any_merged = False
        for i in range(len(chains)):
            if not active[i] or len(chains[i]) < 2:
                continue
            for ei in (0, -1):
                if not active[i]:
                    break
                pi = chains[i][ei]
                gx, gy = int(math.floor(pi[0] / 20.0)), int(math.floor(pi[1] / 20.0))
                best = None
                best_d = max_gap_ft + 1.0
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for j, ej in ep_grid.get((gx + dx, gy + dy), ()):
                            if j == i or not active[j] or len(chains[j]) < 2:
                                continue
                            pj = chains[j][ej]
                            d = dist_ft(pi, pj)
                            if d > max_gap_ft or d >= best_d:
                                continue
                            # For back-of-sidewalk, NEVER bridge across a curb line!
                            if asset_type == "sidewalk" and curb_segs and curb_grid and d >= 0.25:
                                if _segment_crosses_any(pi, pj, curb_segs, curb_grid):
                                    continue
                            best_d = d
                            best = (j, ej)
                if best is not None:
                    j, ej = best
                    ci_pts = chains[i]
                    cj_pts = chains[j]
                    # Orient ci_pts so ei is at the tail, and cj_pts so ej is at the head
                    if ei == 0:
                        ci_pts = list(reversed(ci_pts))
                    if ej == -1:
                        cj_pts = list(reversed(cj_pts))
                    if dist_ft(ci_pts[-1], cj_pts[0]) <= 0.35:
                        merged = ci_pts + cj_pts[1:]
                    else:
                        merged = ci_pts + cj_pts
                    chains[i] = merged
                    active[j] = False
                    merged_flags[i] = True
                    any_merged = True
        if not any_merged:
            break

    # Step 3: Post-stitch duplicate & fold-back segment sweep (guarantees 0 duplicate segments)
    final_kept: list[tuple[tuple[float, float], tuple[float, float], float, float]] = []
    final_grid: dict[tuple[int, int], list[int]] = {}

    def _is_final_dup(p0: tuple[float, float], p1: tuple[float, float]) -> bool:
        L = dist_ft(p0, p1)
        if L < 0.25:
            return True
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        hdg = bearing_deg(p0, p1)
        gx, gy = int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for si in final_grid.get((gx + dx, gy + dy), ()):
                    qa, qb, qhdg, qL = final_kept[si]
                    if angle_diff_deg(hdg, qhdg, undirected=True) > 10.5:
                        continue
                    _, d0, _ = point_to_segment_projection(p0, qa, qb)
                    _, d1, _ = point_to_segment_projection(p1, qa, qb)
                    if d0 <= 1.2 and d1 <= 1.2 and abs(L - qL) <= 2.5:
                        return True
                    qmx, qmy = 0.5 * (qa[0] + qb[0]), 0.5 * (qa[1] + qb[1])
                    if abs(L - qL) <= 2.2 and dist_ft((mx, my), (qmx, qmy)) <= 1.65:
                        return True
        return False

    result_targets: list[dict[str, Any]] = []
    for i, rec in enumerate(recs):
        if not active[i] or len(chains[i]) < 2:
            continue
        pts = douglas_peucker(chains[i], dp_tol)
        if len(pts) < 2:
            continue
        # Remove any fold-back or duplicate segments created during stitching
        clean_subs: list[list[tuple[float, float]]] = []
        cur_sub: list[tuple[float, float]] = []
        for k in range(len(pts) - 1):
            p0, p1 = pts[k], pts[k + 1]
            if _is_final_dup(p0, p1):
                if len(cur_sub) >= 2:
                    clean_subs.append(cur_sub)
                cur_sub = []
            else:
                si = len(final_kept)
                L = dist_ft(p0, p1)
                final_kept.append((p0, p1, bearing_deg(p0, p1), L))
                mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
                final_grid.setdefault((int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))), []).append(si)
                if not cur_sub:
                    cur_sub = [p0, p1]
                else:
                    cur_sub.append(p1)
        if len(cur_sub) >= 2:
            clean_subs.append(cur_sub)
        for s_idx, sub in enumerate(clean_subs):
            if sum(dist_ft(sub[k], sub[k + 1]) for k in range(len(sub) - 1)) < 1.5:
                continue
            out_rec = rec if s_idx == 0 else {
                **rec,
                "id": f"{rec['id']}_f{s_idx}",
                "attributes": dict(rec["attributes"]),
                "relationships": dict(rec.get("relationships", {})),
                "_norm_notes": list(rec.get("_norm_notes", [])),
            }
            out_rec["geometry"] = {"type": "LineString", "coordinates": _to_ll(sub)}
            out_rec["centroid_xy_ft"] = (sum(p[0] for p in sub) / len(sub), sum(p[1] for p in sub) / len(sub))
            if merged_flags[i]:
                out_rec.setdefault("_norm_notes", []).append(f"{asset_type}_continuity_stitched")
            result_targets.append(out_rec)

    # Step 4: Final continuity stitch on result_targets so removing a fold-back stub never leaves a 0.3-8.5 ft gap
    r_chains = [_to_xy(r["geometry"]["coordinates"]) for r in result_targets]
    r_active = [True] * len(result_targets)
    for _p in range(3):
        ep_g: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for i, ch in enumerate(r_chains):
            if not r_active[i] or len(ch) < 2:
                continue
            for ei in (0, -1):
                ep = ch[ei]
                ep_g.setdefault((int(math.floor(ep[0] / 20.0)), int(math.floor(ep[1] / 20.0))), []).append((i, ei))
        changed = False
        for i in range(len(r_chains)):
            if not r_active[i] or len(r_chains[i]) < 2:
                continue
            for ei in (0, -1):
                if not r_active[i]:
                    break
                pi = r_chains[i][ei]
                gx, gy = int(math.floor(pi[0] / 20.0)), int(math.floor(pi[1] / 20.0))
                best = None
                best_d = max_gap_ft + 1.0
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for j, ej in ep_g.get((gx + dx, gy + dy), ()):
                            if j == i or not r_active[j] or len(r_chains[j]) < 2:
                                continue
                            pj = r_chains[j][ej]
                            d = dist_ft(pi, pj)
                            if d > max_gap_ft or d >= best_d:
                                continue
                            if asset_type == "sidewalk" and curb_segs and curb_grid and d >= 0.25:
                                if _segment_crosses_any(pi, pj, curb_segs, curb_grid):
                                    continue
                            best_d = d
                            best = (j, ej)
                if best is not None:
                    j, ej = best
                    ci_p = list(reversed(r_chains[i])) if ei == 0 else r_chains[i]
                    cj_p = list(reversed(r_chains[j])) if ej == -1 else r_chains[j]
                    bridge_d = dist_ft(ci_p[-1], cj_p[0])
                    if (
                        len(ci_p) >= 2
                        and len(cj_p) >= 2
                        and bridge_d <= 2.5
                        and angle_diff_deg(bearing_deg(ci_p[-2], ci_p[-1]), bearing_deg(cj_p[0], cj_p[1]), undirected=False) >= 160.0
                    ):
                        continue
                    if bridge_d <= 0.35:
                        r_chains[i] = ci_p + cj_p[1:]
                    else:
                        b_hdg = bearing_deg(ci_p[-1], cj_p[0])
                        fold_tail = len(ci_p) >= 2 and angle_diff_deg(b_hdg, bearing_deg(ci_p[-1], ci_p[-2]), undirected=False) < 35.0
                        fold_head = len(cj_p) >= 2 and angle_diff_deg(bearing_deg(cj_p[0], ci_p[-1]), bearing_deg(cj_p[0], cj_p[1]), undirected=False) < 35.0
                        dup_bridge = _is_final_dup(ci_p[-1], cj_p[0])
                        if (fold_tail or dup_bridge) and len(ci_p) >= 2 and (asset_type != "sidewalk" or not (curb_segs and curb_grid and _segment_crosses_any(ci_p[-2], cj_p[0], curb_segs, curb_grid))):
                            r_chains[i] = ci_p[:-1] + cj_p
                        elif (fold_head or dup_bridge) and len(cj_p) >= 2 and (asset_type != "sidewalk" or not (curb_segs and curb_grid and _segment_crosses_any(ci_p[-1], cj_p[1], curb_segs, curb_grid))):
                            r_chains[i] = ci_p + cj_p[1:]
                        elif dup_bridge:
                            # Midpoint snap when both polylines have only 2 points
                            mid_p = (0.5 * (ci_p[-1][0] + cj_p[0][0]), 0.5 * (ci_p[-1][1] + cj_p[0][1]))
                            r_chains[i] = ci_p[:-1] + [mid_p] + cj_p[1:]
                        else:
                            r_chains[i] = ci_p + cj_p
                            si = len(final_kept)
                            bL = dist_ft(ci_p[-1], cj_p[0])
                            final_kept.append((ci_p[-1], cj_p[0], b_hdg, bL))
                            bmx, bmy = 0.5 * (ci_p[-1][0] + cj_p[0][0]), 0.5 * (ci_p[-1][1] + cj_p[0][1])
                            final_grid.setdefault((int(math.floor(bmx / 25.0)), int(math.floor(bmy / 25.0))), []).append(si)
                    r_active[j] = False
                    changed = True
        if not changed:
            break

    final_targets: list[dict[str, Any]] = []
    for i, rec in enumerate(result_targets):
        if not r_active[i] or len(r_chains[i]) < 2:
            continue
        pts = list(r_chains[i])
        # Collapse tiny intra-polyline hairpin spikes (<4.5 ft fold-back within 1.5 ft)
        cleaned_pts: list[tuple[float, float]] = [pts[0]]
        for pt in pts[1:]:
            if len(cleaned_pts) >= 2:
                a, b, c = cleaned_pts[-2], cleaned_pts[-1], pt
                if (
                    dist_ft(a, b) <= 5.0
                    and dist_ft(b, c) <= 5.0
                    and angle_diff_deg(bearing_deg(a, b), bearing_deg(b, c), undirected=True) <= 15.0
                    and angle_diff_deg(bearing_deg(a, b), bearing_deg(b, c), undirected=False) >= 150.0
                ):
                    cleaned_pts[-1] = c
                    continue
            cleaned_pts.append(pt)
        if len(cleaned_pts) < 2:
            continue
        if asset_type == "sidewalk" and curb_segs and curb_grid:
            safe_chains = _clean_polyline_against_curbs(cleaned_pts, curb_segs, curb_grid)
            if not safe_chains:
                continue
            cleaned_pts = max(safe_chains, key=lambda ch: sum(dist_ft(ch[k], ch[k + 1]) for k in range(len(ch) - 1)))
        rec["geometry"] = {"type": "LineString", "coordinates": _to_ll(cleaned_pts)}
        rec["centroid_xy_ft"] = (sum(p[0] for p in cleaned_pts) / len(cleaned_pts), sum(p[1] for p in cleaned_pts) / len(cleaned_pts))
        final_targets.append(rec)

    return others + final_targets


def _sweep_duplicate_polyline_segments(
    assets: list[dict[str, Any]],
    asset_type: str,
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
) -> list[dict[str, Any]]:
    """Deterministic post-normalization sweep removing any remaining duplicate or self-fold-back
    segments (matching topology_audit._count_duplicate_segments with rounding headroom),
    followed by curb-safe closure of any small continuity gaps created by splitting duplicates."""
    def _is_target(a: dict[str, Any]) -> bool:
        if a["asset_type"] != asset_type:
            return False
        if asset_type == "curb":
            if str(a["attributes"].get("subtype") or "").lower() == "driveway" or a["attributes"].get("is_driveway"):
                return False
        elif asset_type == "sidewalk":
            if a["attributes"].get("presence_state", "present") != "present":
                return False
        g = a.get("geometry") or {}
        return g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2

    targets = [a for a in assets if _is_target(a)]
    others = [a for a in assets if not _is_target(a)]
    if not targets:
        return assets

    prepared: list[tuple[float, str, dict[str, Any], list[tuple[float, float]], list[float]]] = []
    for a in targets:
        pts = _to_xy(a["geometry"]["coordinates"])
        if len(pts) < 2:
            continue
        tot_len = sum(dist_ft(pts[k], pts[k + 1]) for k in range(len(pts) - 1))
        norm = a.get("normalized") or {}
        raw_b = norm.get("bulges")
        bulges = list(raw_b) if isinstance(raw_b, list) and len(raw_b) == len(pts) else [0.0] * len(pts)
        prepared.append((tot_len, str(a.get("id") or ""), a, pts, bulges))

    prepared.sort(key=lambda item: (-item[0], item[1]))

    kept_segs: list[tuple[float, float, float, float]] = []
    seg_grid: dict[tuple[int, int], list[int]] = {}

    def _is_dup_edge(p0: tuple[float, float], p1: tuple[float, float]) -> bool:
        L = dist_ft(p0, p1)
        if L < 0.2:
            return True
        if L < 0.5:
            return False
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        hdg = bearing_deg(p0, p1)
        gx, gy = int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for si in seg_grid.get((gx + dx, gy + dy), ()):
                    qmx, qmy, qhdg, qL = kept_segs[si]
                    if (
                        angle_diff_deg(hdg, qhdg, undirected=True) <= 10.5
                        and abs(L - qL) <= 2.5
                        and dist_ft((mx, my), (qmx, qmy)) <= 1.85
                    ):
                        return True
        return False

    def _reg_edge(p0: tuple[float, float], p1: tuple[float, float]) -> None:
        L = dist_ft(p0, p1)
        if L < 0.2:
            return
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        si = len(kept_segs)
        kept_segs.append((mx, my, bearing_deg(p0, p1), L))
        seg_grid.setdefault((int(math.floor(mx / 25.0)), int(math.floor(my / 25.0))), []).append(si)

    out_targets: list[dict[str, Any]] = []
    chain_pts: list[list[tuple[float, float]]] = []
    chain_bulges: list[list[float]] = []

    for _tot, _aid, rec, pts, bulges in prepared:
        sub_chains: list[tuple[list[tuple[float, float]], list[float]]] = []
        cur_pts: list[tuple[float, float]] = []
        cur_bulges: list[float] = []

        for k in range(len(pts) - 1):
            p0, p1 = pts[k], pts[k + 1]
            L = dist_ft(p0, p1)
            bval = float(bulges[k])
            if L >= 0.5 and _is_dup_edge(p0, p1):
                if len(cur_pts) >= 2:
                    sub_chains.append((cur_pts, cur_bulges))
                cur_pts = []
                cur_bulges = []
            else:
                _reg_edge(p0, p1)
                if not cur_pts:
                    cur_pts = [p0, p1]
                    cur_bulges = [bval, 0.0]
                else:
                    cur_pts.append(p1)
                    cur_bulges[-1] = bval
                    cur_bulges.append(0.0)

        if len(cur_pts) >= 2:
            sub_chains.append((cur_pts, cur_bulges))

        for s_idx, (c_pts, c_bulges) in enumerate(sub_chains):
            if sum(dist_ft(c_pts[m], c_pts[m + 1]) for m in range(len(c_pts) - 1)) < 1.5:
                continue
            if s_idx == 0:
                out_rec = rec
            else:
                out_rec = {
                    **rec,
                    "id": f"{rec['id']}_w{s_idx}",
                    "attributes": dict(rec["attributes"]),
                    "relationships": dict(rec.get("relationships", {})),
                    "normalized": dict(rec.get("normalized") or {}),
                    "_norm_notes": list(rec.get("_norm_notes", [])),
                }
            if isinstance(out_rec.get("normalized"), dict) and "curb_return_arc" in out_rec["normalized"]:
                if not any(abs(b) > 1e-4 for b in c_bulges):
                    out_rec["normalized"]["curb_return_arc"] = None
            out_targets.append(out_rec)
            chain_pts.append(c_pts)
            chain_bulges.append(c_bulges)

    # 2-pass post-sweep continuity gap closer on remaining open endpoints (0.3..8.5 ft)
    active = [True] * len(out_targets)

    def _rev_chain(pts_in: list[tuple[float, float]], b_in: list[float]) -> tuple[list[tuple[float, float]], list[float]]:
        return list(reversed(pts_in)), [-float(b) for b in reversed(b_in[:-1])] + [0.0]

    for _pass in range(2):
        ep_grid: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for i, pts_i in enumerate(chain_pts):
            if not active[i] or len(pts_i) < 2 or dist_ft(pts_i[0], pts_i[-1]) < 0.5:
                continue
            for ei in (0, -1):
                ep = pts_i[ei]
                ep_grid.setdefault((int(math.floor(ep[0] / 20.0)), int(math.floor(ep[1] / 20.0))), []).append((i, ei))
        changed = False
        for i in range(len(chain_pts)):
            if not active[i] or len(chain_pts[i]) < 2 or dist_ft(chain_pts[i][0], chain_pts[i][-1]) < 0.5:
                continue
            for ei in (0, -1):
                if not active[i]:
                    break
                pi = chain_pts[i][ei]
                gx, gy = int(math.floor(pi[0] / 20.0)), int(math.floor(pi[1] / 20.0))
                best = None
                best_d = 8.51
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for j, ej in ep_grid.get((gx + dx, gy + dy), ()):
                            if j == i or not active[j] or len(chain_pts[j]) < 2:
                                continue
                            pj = chain_pts[j][ej]
                            d = dist_ft(pi, pj)
                            if d < 0.3 or d >= best_d:
                                continue
                            if asset_type == "sidewalk" and curb_segs and curb_grid:
                                if _segment_crosses_any(pi, pj, curb_segs, curb_grid):
                                    continue
                            best_d = d
                            best = (j, ej)
                if best is None:
                    continue
                j, ej = best
                ci, bi = _rev_chain(chain_pts[i], chain_bulges[i]) if ei == 0 else (list(chain_pts[i]), list(chain_bulges[i]))
                cj, bj = _rev_chain(chain_pts[j], chain_bulges[j]) if ej == -1 else (list(chain_pts[j]), list(chain_bulges[j]))

                def _curb_ok(pa: tuple[float, float], pb: tuple[float, float]) -> bool:
                    return not (asset_type == "sidewalk" and curb_segs and curb_grid and _segment_crosses_any(pa, pb, curb_segs, curb_grid))

                is_fold = (
                    (len(ci) >= 2 and angle_diff_deg(bearing_deg(ci[-2], ci[-1]), bearing_deg(ci[-1], cj[0]), undirected=False) >= 155.0)
                    or (len(cj) >= 2 and angle_diff_deg(bearing_deg(ci[-1], cj[0]), bearing_deg(cj[0], cj[1]), undirected=False) >= 155.0)
                )
                if (not is_fold) and (not _is_dup_edge(ci[-1], cj[0])):
                    _reg_edge(ci[-1], cj[0])
                    chain_pts[i] = ci + cj
                    chain_bulges[i] = bi[:-1] + [0.0] + bj
                elif len(ci) >= 2 and abs(bi[-2]) <= 1e-4 and _curb_ok(ci[-2], cj[0]) and not _is_dup_edge(ci[-2], cj[0]):
                    _reg_edge(ci[-2], cj[0])
                    chain_pts[i] = ci[:-1] + cj
                    chain_bulges[i] = bi[:-2] + [0.0] + bj
                elif len(cj) >= 2 and abs(bj[0]) <= 1e-4 and _curb_ok(ci[-1], cj[1]) and not _is_dup_edge(ci[-1], cj[1]):
                    _reg_edge(ci[-1], cj[1])
                    chain_pts[i] = ci + cj[1:]
                    chain_bulges[i] = bi[:-1] + [0.0] + bj[1:]
                elif len(ci) >= 2 and len(cj) >= 2 and abs(bi[-2]) <= 1e-4 and abs(bj[0]) <= 1e-4:
                    mid_p = (0.5 * (ci[-1][0] + cj[0][0]), 0.5 * (ci[-1][1] + cj[0][1]))
                    if _curb_ok(ci[-2], mid_p) and _curb_ok(mid_p, cj[1]):
                        chain_pts[i] = ci[:-1] + [mid_p] + cj[1:]
                        chain_bulges[i] = bi[:-1] + [0.0] + bj[1:]
                    else:
                        continue
                else:
                    continue
                active[j] = False
                changed = True
        if not changed:
            break

    final_out: list[dict[str, Any]] = []
    for i, rec in enumerate(out_targets):
        if not active[i] or len(chain_pts[i]) < 2:
            continue
        c_pts = chain_pts[i]
        c_bulges = chain_bulges[i]
        rec["geometry"] = {"type": "LineString", "coordinates": _to_ll(c_pts)}
        rec["centroid_xy_ft"] = (sum(p[0] for p in c_pts) / len(c_pts), sum(p[1] for p in c_pts) / len(c_pts))
        if isinstance(rec.get("normalized"), dict):
            if "bulges" in rec["normalized"]:
                rec["normalized"]["bulges"] = c_bulges
            if "curb_return_arc" in rec["normalized"] and not any(abs(b) > 1e-4 for b in c_bulges):
                rec["normalized"]["curb_return_arc"] = None
        final_out.append(rec)

    return others + final_out


def _overhaul_back_of_sidewalk(
    assets: list[dict[str, Any]],
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
) -> list[dict[str, Any]]:
    """Overhaul back-of-sidewalk lines so:
    1. Duplicate overlapping segments are removed and small gaps (<=8.5 ft) are stitched continuously.
    2. Perpendicular segments meet cleanly at exact corner points behind curb returns.
    3. STRICT ZERO-CROSSING GUARANTEE: NO back-of-sidewalk line or corner extension may EVER
       cross a curb line (E-CURB)."""
    assets = _dedupe_and_stitch_polylines(
        assets, "sidewalk", max_gap_ft=8.5, curb_segs=curb_segs, curb_grid=curb_grid
    )
    sw_list = [
        a for a in assets
        if a["asset_type"] == "sidewalk"
        and a["attributes"].get("presence_state", "present") == "present"
        and a["geometry"]["type"] == "LineString"
        and len(a["geometry"]["coordinates"]) >= 2
    ]
    if not sw_list:
        return assets

    xy_list = [douglas_peucker(_to_xy(a["geometry"]["coordinates"]), 0.15) for a in sw_list]
    closed_flags = [False] * len(sw_list)

    # Index all endpoints in a 75-ft spatial grid so we only compare nearby pairs
    cell_ft = 75.0
    ep_grid: dict[tuple[int, int], list[int]] = {}
    for idx, pts in enumerate(xy_list):
        if len(pts) < 2:
            continue
        for ep in (pts[0], pts[-1]):
            cell = (int(math.floor(ep[0] / cell_ft)), int(math.floor(ep[1] / cell_ft)))
            ep_grid.setdefault(cell, []).append(idx)

    n = len(sw_list)
    for i in range(n):
        pi = xy_list[i]
        if len(pi) < 2:
            continue
        candidates: set[int] = set()
        for ep in (pi[0], pi[-1]):
            gx = int(math.floor(ep[0] / cell_ft))
            gy = int(math.floor(ep[1] / cell_ft))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in ep_grid.get((gx + dx, gy + dy), ()):
                        if j > i:
                            candidates.add(j)

        for j in sorted(candidates):
            pj = xy_list[j]
            if len(pj) < 2:
                continue
            best_pair = None
            best_score = 1e9
            for ei in (0, -1):
                vi = pi[ei]
                vi_prev = pi[1] if ei == 0 else pi[-2]
                li = math.hypot(vi[0] - vi_prev[0], vi[1] - vi_prev[1])
                if li < 1.0:
                    continue
                for ej in (0, -1):
                    vj = pj[ej]
                    vj_prev = pj[1] if ej == 0 else pj[-2]
                    lj = math.hypot(vj[0] - vj_prev[0], vj[1] - vj_prev[1])
                    if lj < 1.0:
                        continue
                    end_gap = dist_ft(vi, vj)
                    if end_gap > 55.0 or end_gap < 0.05:
                        continue
                    ang = angle_diff_deg(bearing_deg(vi_prev, vi), bearing_deg(vj_prev, vj), undirected=True)
                    if 45.0 <= ang <= 135.0:
                        hit = line_intersection_2d(vi_prev, vi, vj_prev, vj)
                        if hit is None:
                            continue
                        cx, cy, t, u = hit
                        ext_i = (t - 1.0) * li
                        ext_j = (u - 1.0) * lj
                        if -2.0 <= ext_i <= 35.0 and -2.0 <= ext_j <= 35.0:
                            corner = (cx, cy)
                            # HARD GUARD: never close a corner if either extension crosses a curb line!
                            if curb_segs and curb_grid:
                                if _segment_crosses_any(vi_prev, corner, curb_segs, curb_grid):
                                    continue
                                if _segment_crosses_any(vj_prev, corner, curb_segs, curb_grid):
                                    continue
                                if _segment_crosses_any(vi, corner, curb_segs, curb_grid):
                                    continue
                                if _segment_crosses_any(vj, corner, curb_segs, curb_grid):
                                    continue
                            score = abs(ext_i) + abs(ext_j)
                            if score < best_score:
                                best_score = score
                                best_pair = (ei, ej, corner)
                    elif ang <= 20.0 and end_gap <= 12.0:
                        mid = (0.5 * (vi[0] + vj[0]), 0.5 * (vi[1] + vj[1]))
                        rad = math.radians(bearing_deg(vi_prev, vi))
                        ux, uy = math.sin(rad), math.cos(rad)
                        lat_err = abs((vj[0] - vi[0]) * uy - (vj[1] - vi[1]) * ux)
                        if lat_err <= 2.5 and end_gap < best_score:
                            if curb_segs and curb_grid and _segment_crosses_any(vi, vj, curb_segs, curb_grid):
                                continue
                            best_score = end_gap
                            best_pair = (ei, ej, mid)
            if best_pair is not None:
                ei, ej, corner = best_pair
                if ei == 0:
                    pi[0] = corner
                else:
                    pi[-1] = corner
                if ej == 0:
                    pj[0] = corner
                else:
                    pj[-1] = corner
                closed_flags[i] = True
                closed_flags[j] = True

    # Final verification pass: ensure ZERO back-of-sidewalk segments cross any curb line
    dropped_ids: set[int] = set()
    for idx, a in enumerate(sw_list):
        pts = xy_list[idx]
        if curb_segs and curb_grid:
            cleaned = _clean_polyline_against_curbs(pts, curb_segs, curb_grid)
            if not cleaned:
                dropped_ids.add(id(a))
                continue
            pts = max(cleaned, key=lambda ch: sum(dist_ft(ch[k], ch[k + 1]) for k in range(len(ch) - 1)))
        a["geometry"] = {"type": "LineString", "coordinates": _to_ll(pts)}
        if closed_flags[idx]:
            a.setdefault("_norm_notes", []).append("back_of_sidewalk_corner_closed")
    if dropped_ids:
        assets = [a for a in assets if id(a) not in dropped_ids]
    # Run one final curb-guarded stitch & dedup pass to close any 0.3-8.5 ft gaps created by corner cleaning
    assets = _dedupe_and_stitch_polylines(
        assets, "sidewalk", max_gap_ft=8.5, curb_segs=curb_segs, curb_grid=curb_grid
    )
    return assets


def _dedupe_point_and_derived_assets(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve remaining duplicates across multi-source assets:
    - Same-code MUTCD signs within 19 ft (keeps LADOT/official record & merges Mapillary streetview_url)
    - Duplicate curb ramps within 8.5 ft
    - Duplicate driveways within 10.5 ft"""
    signs = [a for a in assets if a["asset_type"] == "mutcd_sign"]
    ramps = [a for a in assets if a["asset_type"] == "curb_ramp"]
    dwys = [
        a for a in assets
        if a["asset_type"] == "curb"
        and (str(a["attributes"].get("subtype") or "").lower() == "driveway" or a["attributes"].get("is_driveway"))
    ]
    dwy_ids = {id(a) for a in dwys}
    others = [a for a in assets if a["asset_type"] not in ("mutcd_sign", "curb_ramp") and id(a) not in dwy_ids]

    # 1. Deduplicate same-code MUTCD signs within 19 ft (official LADOT/OSM prioritized, photo URL merged)
    def _sign_prio(a: dict[str, Any]) -> tuple[int, float]:
        src = str(a.get("primary_source") or "").lower()
        is_official = 0 if ("ladot" in src or "osm" in src) else 1
        return (is_official, -float(a.get("confidence") or 0.0))

    kept_signs: list[dict[str, Any]] = []
    sign_grid: dict[tuple[int, int], list[int]] = {}
    for s in sorted(signs, key=_sign_prio):
        cx, cy = s["centroid_xy_ft"]
        code = str(s["attributes"].get("mutcd_code") or "").upper()
        gx, gy = int(math.floor(cx / 25.0)), int(math.floor(cy / 25.0))
        merged_into = None
        if code:
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for ki in sign_grid.get((gx + dx, gy + dy), ()):
                        ks = kept_signs[ki]
                        if str(ks["attributes"].get("mutcd_code") or "").upper() != code:
                            continue
                        if dist_ft((cx, cy), ks["centroid_xy_ft"]) <= 19.0:
                            merged_into = ks
                            break
                    if merged_into is not None:
                        break
                if merged_into is not None:
                    break
        if merged_into is not None:
            # Preserve real Mapillary street-level photo link on the kept official sign!
            if "streetview_url" in s["attributes"] and "streetview_url" not in merged_into["attributes"]:
                merged_into["attributes"]["streetview_url"] = s["attributes"]["streetview_url"]
                merged_into["attributes"]["mapillary_photo_id"] = s["attributes"].get("mapillary_photo_id")
            continue
        ki = len(kept_signs)
        kept_signs.append(s)
        sign_grid.setdefault((gx, gy), []).append(ki)

    # 2. Deduplicate curb ramps within 8.5 ft
    kept_ramps: list[dict[str, Any]] = []
    for r in sorted(ramps, key=lambda x: -float(x.get("confidence") or 0.0)):
        if any(dist_ft(r["centroid_xy_ft"], kr["centroid_xy_ft"]) < 8.5 for kr in kept_ramps):
            continue
        kept_ramps.append(r)

    # 3. Deduplicate driveways within 10.5 ft
    kept_dwys: list[dict[str, Any]] = []
    for d in sorted(dwys, key=lambda x: -float(x.get("confidence") or 0.0)):
        if any(dist_ft(d["centroid_xy_ft"], kd["centroid_xy_ft"]) < 10.5 for kd in kept_dwys):
            continue
        kept_dwys.append(d)

    return others + kept_signs + kept_ramps + kept_dwys


def _flatten_curb_segments(
    curb_polylines: list[list[tuple[float, float]]],
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for pts in curb_polylines:
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if dist_ft(a, b) >= 0.2:
                segs.append((a, b))
    return segs


def _nearest_curb_projection(
    pt: tuple[float, float],
    curb_polylines: list[list[tuple[float, float]]],
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
    search_radius_ft: float = 55.0,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], float] | None:
    """Return (proj_pt, unit_tangent, unit_normal, dist_ft) for the closest curb segment."""
    best = None
    best_d = 1e9
    if curb_segs is not None and curb_grid is not None:
        cand_ids = _query_segment_grid(curb_grid, pt, search_radius_ft, cell_ft=60.0)
        for idx in cand_ids:
            a, b = curb_segs[idx]
            L = dist_ft(a, b)
            proj, d, _ = point_to_segment_projection(pt, a, b)
            if d < best_d:
                best_d = d
                tx, ty = (b[0] - a[0]) / L, (b[1] - a[1]) / L
                best = (proj, (tx, ty), (-ty, tx), d)
        return best

    for pts in curb_polylines:
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            L = dist_ft(a, b)
            if L < 0.2:
                continue
            proj, d, _ = point_to_segment_projection(pt, a, b)
            if d < best_d:
                best_d = d
                tx, ty = (b[0] - a[0]) / L, (b[1] - a[1]) / L
                nx, ny = -ty, tx
                best = (proj, (tx, ty), (nx, ny), d)
    return best


def _recreate_driveways(
    assets: list[dict[str, Any]],
    curb_polylines: list[list[tuple[float, float]]],
    sidewalk_segments: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
    sw_grid: dict[tuple[int, int], list[int]] | None = None,
) -> list[dict[str, Any]]:
    """Overhaul and recreate every driveway as straight 90-degree perpendicular lines between
    the curb face and the back-of-sidewalk line, with LADOT Plate 13 bowtie diagonals.
    Returns driveway zone metadata for downstream ramp/furniture conflict checks."""
    if curb_segs is None:
        curb_segs = _flatten_curb_segments(curb_polylines)
    if curb_grid is None:
        curb_grid = _build_segment_spatial_grid(curb_segs, cell_ft=60.0)
    if sw_grid is None:
        sw_grid = _build_segment_spatial_grid(sidewalk_segments, cell_ft=60.0)

    driveway_zones: list[dict[str, Any]] = []

    # Pre-collect signal pole coordinates so false aerial driveways on signalized corner returns are rejected
    # (straight-curb driveways adjacent to midblock ramps stay intact; curved returns are rejected by h1/h2 > 2.5 ft below)
    corner_anchors: list[tuple[float, float]] = [
        tuple(a["centroid_xy_ft"])
        for a in assets
        if a["asset_type"] == "traffic_signal_pole"
    ]

    for a in assets:
        if a["asset_type"] != "curb":
            continue
        attrs = a["attributes"]
        if str(attrs.get("subtype") or "").lower() != "driveway" and not attrs.get("is_driveway"):
            continue

        g = a["geometry"]
        raw_width = float(attrs.get("width_ft") or 16.0)
        if g["type"] == "LineString" and len(g["coordinates"]) >= 2:
            pts = _to_xy(g["coordinates"])
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            if "width_ft" not in attrs:
                raw_width = max(10.0, min(36.0, dist_ft(pts[0], pts[-1])))
        elif g["type"] == "MultiLineString" and g["coordinates"]:
            all_pts = [p for seg in g["coordinates"] for p in _to_xy(seg)]
            cx = sum(p[0] for p in all_pts) / len(all_pts)
            cy = sum(p[1] for p in all_pts) / len(all_pts)
        else:
            cx, cy = a["centroid_xy_ft"]

        width_ft = max(10.0, min(36.0, round_half(raw_width)))
        curb_hit = _nearest_curb_projection((cx, cy), curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=45.0)
        if curb_hit is None or curb_hit[3] > 35.0:
            a["_drop_invalid"] = True
            continue
        proj, (tx, ty), (nx, ny), _ = curb_hit

        # LAMC 62.105.1 / LADOT standard: driveways are prohibited inside curved intersection curb returns.
        # Reject candidates within 14 ft of an intersection curb ramp / signal pole OR whose curb opening
        # endpoints deviate > 2.5 ft off the physical curb line (diagnostic of a 45-deg curved return tangent).
        if any(dist_ft(proj, anchor) < 14.0 for anchor in corner_anchors):
            a["_drop_invalid"] = True
            continue

        half_w = width_ft / 2.0
        c1_chk = (proj[0] - tx * half_w, proj[1] - ty * half_w)
        c2_chk = (proj[0] + tx * half_w, proj[1] + ty * half_w)
        h1 = _nearest_curb_projection(c1_chk, curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=12.0)
        h2 = _nearest_curb_projection(c2_chk, curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=12.0)
        if h1 is None or h2 is None or h1[3] > 2.5 or h2[3] > 2.5:
            a["_drop_invalid"] = True
            continue

        nearby_sw_ids = _query_segment_grid(sw_grid, proj, 45.0, cell_ft=60.0)
        nearby_sw = [sidewalk_segments[idx] for idx in nearby_sw_ids]

        # Pick which normal direction (+n or -n) faces the back-of-sidewalk line
        best_dir = (nx, ny)
        best_sw_hit = None
        best_sw_dist = 1e9
        for sign in (1.0, -1.0):
            dn = (nx * sign, ny * sign)
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(proj, dn, sa, sb, max_dist_ft=25.0)
                if hit is not None and 2.5 <= hit[2] < best_sw_dist:
                    best_sw_dist = hit[2]
                    best_dir = dn
                    best_sw_hit = (sa, sb, hit[2])
        if best_sw_hit is None:
            # Fallback: point from curb toward original driveway centroid (into sidewalk)
            vx, vy = cx - proj[0], cy - proj[1]
            if vx * nx + vy * ny < 0:
                best_dir = (-nx, -ny)

        nx, ny = best_dir
        c1 = c1_chk
        c2 = c2_chk

        fallback_depth = max(6.0, min(20.0, round_half(best_sw_dist))) if best_sw_hit is not None else 10.0

        def cast_to_sidewalk(origin: tuple[float, float]) -> tuple[tuple[float, float], float, float]:
            best_pt = None
            best_d = 1e9
            best_ang = 90.0
            for sa, sb in nearby_sw:
                hit = ray_to_segment_intersection(origin, (nx, ny), sa, sb, max_dist_ft=25.0)
                if hit is not None and 2.5 <= hit[2] < best_d:
                    best_d = hit[2]
                    best_pt = (hit[0], hit[1])
                    sw_hdg = bearing_deg(sa, sb)
                    wing_hdg = bearing_deg(origin, best_pt)
                    best_ang = round_half(angle_diff_deg(wing_hdg, sw_hdg, undirected=True))
            if best_pt is not None and abs(best_d - fallback_depth) <= 2.5 and best_ang >= 70.0:
                return best_pt, best_ang, best_d
            return (origin[0] + nx * fallback_depth, origin[1] + ny * fallback_depth), 90.0, fallback_depth

        s1, ang1, d1 = cast_to_sidewalk(c1)
        s2, ang2, d2 = cast_to_sidewalk(c2)
        # Keep true 90-deg rectangular opening: if wings disagree by > 1.5 ft, snap both to uniform perpendicular depth
        if abs(d1 - d2) > 1.5:
            uni_d = fallback_depth
            s1 = (c1[0] + nx * uni_d, c1[1] + ny * uni_d)
            s2 = (c2[0] + nx * uni_d, c2[1] + ny * uni_d)
            ang1 = ang2 = 90.0
        depth_ft = round_half(0.5 * (dist_ft(c1, s1) + dist_ft(c2, s2)))

        lines_xy = [
            [c1, s1],
            [c2, s2],
            [c1, s2],
            [c2, s1],
        ]
        a["geometry"] = {"type": "MultiLineString", "coordinates": [_to_ll(seg) for seg in lines_xy]}
        a["centroid_xy_ft"] = (proj[0] + nx * (depth_ft * 0.5), proj[1] + ny * (depth_ft * 0.5))
        attrs["width_ft"] = width_ft
        attrs["depth_ft"] = depth_ft
        attrs["angle_curb_deg"] = 90.0
        attrs["angle_sidewalk_deg"] = round_half(0.5 * (ang1 + ang2))
        a["normalized"] = {
            "actions": ["driveway_rebuilt_90deg_curb_to_sidewalk", "ladot_driveway_symbol"],
            "standard_ref": "LADOT CAD Standards Plate 8 & 13 (Driveway — E-CURB, White ACI 7, 90° curb to back of sidewalk)",
            "catalog_block_id": None,
            "cad_layer": "E-CURB",
            "linetype": "CONTINUOUS",
            "width_ft": width_ft,
            "depth_ft": depth_ft,
            "angle_curb_deg": 90.0,
            "angle_sidewalk_deg": round_half(0.5 * (ang1 + ang2)),
            "color": "#FFFFFF",
            "aci": 7,
        }
        driveway_zones.append({
            "id": a["id"],
            "proj": proj,
            "tx": tx,
            "ty": ty,
            "nx": nx,
            "ny": ny,
            "half_w": half_w,
            "depth_ft": depth_ft,
        })

    return driveway_zones


def _normalize_curb_ramps(
    assets: list[dict[str, Any]],
    curb_polylines: list[list[tuple[float, float]]],
    sidewalk_segments: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    curb_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    curb_grid: dict[tuple[int, int], list[int]] | None = None,
    sw_grid: dict[tuple[int, int], list[int]] | None = None,
    driveway_zones: list[dict[str, Any]] | None = None,
) -> None:
    """Snap every curb ramp to reach the curb face line cleanly (0.0 ft gap), clear any overlap
    with 90-deg driveways, and draw proportional LA BOE S-442-4 / LADOT Plate 13 / ADA Ch. 4 plan geometry:
      - 4.0 ft minimum clear ramp throat (ADA 48 in)
      - Ramp run depth scaled to actual local sidewalk width (6.0 ft standard 1:12 run on wide
        sidewalks >= 10 ft leaving >= 4.0 ft top landing; proportionally scaled down to 2.5-5.5 ft
        on narrower sidewalks so ZERO ramp lines ever cross back-of-sidewalk)
      - Flared side wings proportional to depth (6.0-9.0 ft at curb, matching 1:10 max flare)
      - Front vertices projected directly onto the curb face so curved curb returns hug cleanly."""
    if curb_segs is None:
        curb_segs = _flatten_curb_segments(curb_polylines)
    if curb_grid is None:
        curb_grid = _build_segment_spatial_grid(curb_segs, cell_ft=60.0)
    if sw_grid is None:
        sw_grid = _build_segment_spatial_grid(sidewalk_segments, cell_ft=60.0)

    def _snap_to_curb(pt: tuple[float, float]) -> tuple[float, float]:
        hit = _nearest_curb_projection(pt, curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=14.0)
        if hit is not None and hit[3] <= 7.5:
            return hit[0]
        return pt

    def _dist_to_curb(pt: tuple[float, float]) -> float:
        hit = _nearest_curb_projection(pt, curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=18.0)
        return float(hit[3]) if hit is not None else 999.0

    from .standardized_curb_ramps import PolylineCurbIndex, build_standardized_curb_ramp_xy
    pidx = PolylineCurbIndex(60.0)
    for cpoly in curb_polylines:
        pidx.add_polyline_xy(cpoly)

    placed_ramp_pts: list[tuple[float, float]] = []

    for a in assets:
        if a["asset_type"] != "curb_ramp":
            continue
        attrs = a["attributes"]
        cx, cy = a["centroid_xy_ft"]
        curb_hit = _nearest_curb_projection((cx, cy), curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=45.0)

        lip_w = round_half(float(attrs.get("width_ft") or 4.0))
        lip_w = max(4.0, min(5.0, lip_w))
        cleared_dwy = False

        if curb_hit is not None and curb_hit[3] <= 40.0:
            p_curb, (tx, ty), (nx, ny), snap_dist = curb_hit

            # Clear any curb ramp that overlaps an active 90-degree driveway apron
            if driveway_zones:
                def _hits_any_dwy(pt: tuple[float, float]) -> dict[str, Any] | None:
                    for dz in driveway_zones:
                        ddx, ddy = pt[0] - dz["proj"][0], pt[1] - dz["proj"][1]
                        da = ddx * dz["tx"] + ddy * dz["ty"]
                        dp = ddx * dz["nx"] + ddy * dz["ny"]
                        if abs(da) <= dz["half_w"] + 3.0 and -3.0 <= dp <= dz["depth_ft"] + 3.0:
                            return dz
                    return None

                hit_d = _hits_any_dwy(p_curb)
                if hit_d is not None:
                    along = (p_curb[0] - hit_d["proj"][0]) * hit_d["tx"] + (p_curb[1] - hit_d["proj"][1]) * hit_d["ty"]
                    s0 = 1.0 if along >= 0.0 else -1.0
                    found_clear = None
                    for sgn in (s0, -s0):
                        for off_d in (hit_d["half_w"] + 5.5, hit_d["half_w"] + 8.0):
                            cand = (hit_d["proj"][0] + sgn * hit_d["tx"] * off_d, hit_d["proj"][1] + sgn * hit_d["ty"] * off_d)
                            new_hit = _nearest_curb_projection(cand, curb_polylines, curb_segs=curb_segs, curb_grid=curb_grid, search_radius_ft=18.0)
                            if (
                                new_hit is not None
                                and _hits_any_dwy(new_hit[0]) is None
                                and not any(dist_ft(new_hit[0], rp) < 8.5 for rp in placed_ramp_pts)
                            ):
                                found_clear = new_hit
                                break
                        if found_clear is not None:
                            break
                    if found_clear is not None:
                        p_curb, (tx, ty), (nx, ny), _ = found_clear
                        snap_dist = dist_ft((cx, cy), p_curb)
                        cleared_dwy = True

            nearby_sw = [sidewalk_segments[idx] for idx in _query_segment_grid(sw_grid, p_curb, 35.0, cell_ft=60.0)]
            best_dir = (nx, ny)
            sw_depth = 10.0
            found_sw = False
            for sign in (1.0, -1.0):
                dn = (nx * sign, ny * sign)
                for sa, sb in nearby_sw:
                    hit = ray_to_segment_intersection(p_curb, dn, sa, sb, max_dist_ft=24.0)
                    if hit is not None and 2.5 <= hit[2] < 24.0:
                        if not found_sw or hit[2] < sw_depth:
                            sw_depth = hit[2]
                            best_dir = dn
                            found_sw = True
            if not found_sw:
                vx, vy = cx - p_curb[0], cy - p_curb[1]
                if vx * nx + vy * ny < 0:
                    best_dir = (-nx, -ny)
            nx, ny = best_dir

            # Mandatory Section 11 Drafting Rule: minimum 2.0 ft represented clearance between rear edge of ramp
            # and back-of-sidewalk line (not a claim of legal ADA compliance; observed width preserved separately).
            if sw_depth >= 8.0:
                target_depth = 6.0  # Standard 6" curb @ 1:12 slope (leaves >= 2.0 ft clearance behind ramp)
            elif sw_depth >= 4.5:
                target_depth = max(2.5, min(6.0, round_half(sw_depth - 2.0)))
            else:
                target_depth = 2.5

            def _ramp_crosses_sw(lines: list[list[tuple[float, float]]]) -> bool:
                if not nearby_sw:
                    return False
                for seg in lines:
                    # Check round-tripped 6-decimal coordinates so WGS84 export rounding never creates a crossing
                    seg_rt = _to_xy(_to_ll(seg))
                    for k in range(len(seg_rt) - 1):
                        for sa, sb in nearby_sw:
                            hit = line_intersection_2d(seg_rt[k], seg_rt[k + 1], sa, sb)
                            if hit is not None and -0.05 < hit[2] < 1.05 and -0.05 < hit[3] < 1.05:
                                return True
                return False

            def _min_rear_sw_clearance(b_pts: list[tuple[float, float]]) -> float:
                if not nearby_sw:
                    return 99.0
                best_cl = 99.0
                for bp in b_pts:
                    for sa, sb in nearby_sw:
                        hit = ray_to_segment_intersection(bp, (nx, ny), sa, sb, max_dist_ft=25.0)
                        if hit is not None and hit[2] < best_cl:
                            best_cl = hit[2]
                        else:
                            _, d_seg, _ = point_to_segment_projection(bp, sa, sb)
                            if d_seg < best_cl:
                                best_cl = d_seg
                return best_cl

            # Preserve OBSERVED ramp geometry, width, depth, and orientation (Handoff B item 1: undo 55d5d50 forced symmetry!)
            obs_w = round_half(float(attrs.get("observed_width_ft") or attrs.get("width_ft") or 4.0))
            obs_w = max(3.0, min(28.0, obs_w))
            obs_d = round_half(float(attrs.get("observed_depth_ft") or attrs.get("depth_ft") or target_depth))
            obs_d = max(2.5, min(max(2.5, sw_depth - 1.5), obs_d))
            left_w = float(attrs.get("left_wing_ft")) if attrs.get("left_wing_ft") is not None else round_half(min(3.0, obs_d * 0.45))
            right_w = float(attrs.get("right_wing_ft")) if attrs.get("right_wing_ft") is not None else round_half(min(3.0, obs_d * 0.45))
            obs_type = str(attrs.get("observed_ramp_type") or attrs.get("ramp_family") or "perpendicular_flared")

            # Compute local curb frame without forcing standard-plan symmetry
            sframe = pidx.smooth_curb_frame(p_curb[0], p_curb[1], max_dist_ft=12.0, half_window_ft=3.5)
            if sframe is not None:
                p_curb = (sframe[0], sframe[1])
                tx, ty = sframe[2], sframe[3]
                n_cand = (-ty, tx)
                nx, ny = (-n_cand[0], -n_cand[1]) if (n_cand[0] * nx + n_cand[1] * ny < 0.0) else n_cand

            # Preserve actual polygon outline if present in source geometry; otherwise construct observed-width footprint
            raw_g = a.get("geometry") or {}
            if raw_g.get("type") == "Polygon" and raw_g.get("coordinates") and len(raw_g["coordinates"][0]) >= 4:
                obs_ring = _to_xy(raw_g["coordinates"][0])
                ramp_lines = [obs_ring]
                depth_ft = obs_d
                lip_w = obs_w
                flare_w = round_half(obs_w + left_w + right_w)
                b_pts = obs_ring
            else:
                depth_ft = min(obs_d, max(2.5, round_half(sw_depth - 2.0))) if attrs.get("observed_depth_ft") is None else obs_d
                lip_w = obs_w
                flare_w = round_half(lip_w + left_w + right_w)
                for _attempt in range(8):
                    c_left = _snap_to_curb((p_curb[0] - tx * (lip_w / 2.0), p_curb[1] - ty * (lip_w / 2.0)))
                    c_right = _snap_to_curb((p_curb[0] + tx * (lip_w / 2.0), p_curb[1] + ty * (lip_w / 2.0)))
                    c_fl_l = _snap_to_curb((p_curb[0] - tx * (lip_w / 2.0 + left_w), p_curb[1] - ty * (lip_w / 2.0 + left_w)))
                    c_fl_r = _snap_to_curb((p_curb[0] + tx * (lip_w / 2.0 + right_w), p_curb[1] + ty * (lip_w / 2.0 + right_w)))
                    b_left = (p_curb[0] - tx * (lip_w / 2.0) + nx * depth_ft, p_curb[1] - ty * (lip_w / 2.0) + ny * depth_ft)
                    b_right = (p_curb[0] + tx * (lip_w / 2.0) + nx * depth_ft, p_curb[1] + ty * (lip_w / 2.0) + ny * depth_ft)
                    ramp_lines = [
                        [c_fl_l, c_left, p_curb, c_right, c_fl_r],
                        [c_fl_l, b_left, b_right, c_fl_r],
                        [c_left, b_left],
                        [c_right, b_right],
                    ]
                    b_pts = [b_left, (0.5 * (b_left[0] + b_right[0]), 0.5 * (b_left[1] + b_right[1])), b_right]
                    if (not _ramp_crosses_sw(ramp_lines) and _min_rear_sw_clearance(b_pts) >= 2.0) or depth_ft <= 2.0 or attrs.get("observed_depth_ft") is not None:
                        break
                    depth_ft = max(2.0, round_half(depth_ft - 0.5))

            rear_clearance_ft = _min_rear_sw_clearance(b_pts)
            wing_asym = abs(left_w - right_w)
            std_match = (
                3.0 <= lip_w <= 5.5
                and 3.0 <= depth_ft <= 6.8
                and wing_asym <= 1.0
            )
            std_label = "LA BOE S-442-5 (matched)" if std_match else ""

            front_lip = ramp_lines[0] if ramp_lines else [p_curb]
            max_lip_gap = max(_dist_to_curb(pt) for pt in front_lip)

            a["geometry"] = {"type": "MultiLineString", "coordinates": [_to_ll(seg) for seg in ramp_lines]}
            a["centroid_xy_ft"] = (p_curb[0] + nx * (depth_ft * 0.45), p_curb[1] + ny * (depth_ft * 0.45))
            a["_curb_lip_xy"] = p_curb
            placed_ramp_pts.append(p_curb)
            attrs["observed_ramp_type"] = obs_type
            attrs["observed_width_ft"] = lip_w
            attrs["observed_depth_ft"] = depth_ft
            attrs["left_wing_ft"] = round(left_w, 2)
            attrs["right_wing_ft"] = round(right_w, 2)
            attrs["orientation_deg"] = round(math.degrees(math.atan2(nx, ny)) % 360.0, 1)
            attrs["standard_plan_label"] = std_label
            attrs["width_ft"] = lip_w
            attrs["depth_ft"] = depth_ft
            attrs["flare_width_ft"] = flare_w
            attrs["ramp_family"] = obs_type
            attrs["sidewalk_width_ft"] = round_half(sw_depth)
            attrs["back_of_sw_clearance_ft"] = round(rear_clearance_ft, 2) if rear_clearance_ft < 90.0 else None
            attrs["meets_2ft_back_of_sw_rule"] = (rear_clearance_ft >= 2.0) or (obs_type == "parallel")
            attrs["reaches_curb_line"] = max_lip_gap <= 1.5
            attrs["curb_gap_ft"] = round(max_lip_gap, 3)
            attrs["snap_adjustment_ft"] = round_half(snap_dist)
            if not attrs.get("verification_state"):
                attrs["verification_state"] = "probable"
            actions = ["curb_ramp_observed_geometry_preserved"]
            if std_label:
                actions.append("standard_plan_label_matched_within_1ft")
            if cleared_dwy:
                actions.append("curb_ramp_cleared_from_driveway")
            if rear_clearance_ft >= 2.0:
                actions.append("back_of_sw_min_2ft_clearance_met")
            if max_lip_gap > 1.5 and curb_polylines:
                a["_drop_invalid"] = True
        else:
            attrs["reaches_curb_line"] = False
            attrs["curb_gap_ft"] = 999.0
            actions = ["curb_ramp_no_nearby_curb"]
            if curb_polylines:
                a["_drop_invalid"] = True

        a["normalized"] = {
            "actions": actions,
            "standard_ref": attrs.get("standard_plan_label") or "Observed Existing Curb Ramp (unmatched to standard plan)",
            "catalog_block_id": None,
            "cad_layer": "E-CURB",
            "linetype": "CONTINUOUS",
            "width_ft": lip_w,
            "depth_ft": attrs.get("depth_ft"),
            "reaches_curb_line": bool(attrs.get("reaches_curb_line")),
            "color": "#FFFFFF",
            "aci": 7,
        }


def _normalize_pavement_marking(asset: dict[str, Any]) -> None:
    attrs = asset["attributes"]
    notes: list[str] = list(asset.pop("_norm_notes", []))
    pat = str(attrs.get("pattern") or "").lower()
    sym = attrs.get("symbol_type")

    # 1. Pavement arrows & legends -> bind official SDS Caltrans A24A-E catalog block on LADOT E-STRP
    if sym:
        block = resolve_catalog_block("pavement_marking", attrs)
        asset["normalized"] = {
            "actions": notes + ["snapped_to_official_marking_block"],
            "standard_ref": "LADOT CAD Standards Plate 9 & 12 / Caltrans A24A-E (E-STRP, Magenta ACI 6)",
            "catalog_block_id": block,
            "cad_layer": "E-STRP",
            "linetype": "CONTINUOUS",
            "color": "#FF00FF",
            "aci": 6,
        }
        return

    if asset["geometry"]["type"] != "LineString" or len(asset["geometry"]["coordinates"]) < 2:
        asset["normalized"] = {
            "actions": notes,
            "standard_ref": "LADOT CAD Standards Plate 9 (E-STRP, Magenta ACI 6)",
            "catalog_block_id": None,
            "cad_layer": "E-STRP",
            "linetype": "CONTINUOUS",
            "color": "#FF00FF",
            "aci": 6,
        }
        return

    pts = douglas_peucker(_to_xy(asset["geometry"]["coordinates"]), 0.15)
    length_ft = round_half(sum(dist_ft(pts[i], pts[i + 1]) for i in range(len(pts) - 1)))
    attrs["length_ft"] = length_ft

    # 2. Double-yellow centerline (DYCL) -> paired parallel lines spaced 4 in (0.333 ft) on LADOT E-STRP
    if pat == "double_yellow":
        left_line = offset_polyline(pts, -0.167)
        right_line = offset_polyline(pts, 0.167)
        asset["geometry"] = {"type": "MultiLineString", "coordinates": [_to_ll(left_line), _to_ll(right_line)]}
        asset["normalized"] = {
            "actions": notes + ["double_yellow_paired"],
            "standard_ref": "LADOT CAD Standards Plate 9 / CA MUTCD Detail 21/22 (DYCL — E-STRP, Magenta ACI 6)",
            "catalog_block_id": None,
            "cad_layer": "E-STRP",
            "linetype": "CONTINUOUS",
            "width_in": 4.0,
            "pair_gap_in": 4.0,
            "length_ft": length_ft,
            "color": "#FF00FF",
            "aci": 6,
        }
        return

    # 3. Stop bar / limit line -> solid continuous line on LADOT E-STRP, zero gaps
    if pat in ("stop_bar", "limit_line"):
        asset["geometry"] = {"type": "LineString", "coordinates": _to_ll(pts)}
        asset["normalized"] = {
            "actions": notes + ["stop_bar_continuous"],
            "standard_ref": "LADOT S-481.0 / CAD Standards Plate 9 (Limit Line — E-STRP, Magenta ACI 6)",
            "catalog_block_id": None,
            "cad_layer": "E-STRP",
            "linetype": "CONTINUOUS",
            "width_in": float(attrs.get("width_in") or 12.0),
            "length_ft": length_ft,
            "color": "#FF00FF",
            "aci": 6,
        }
        return

    # 4. Broken / dashed lane lines -> clean uniform dash/gap pattern (NEVER made solid)
    if pat in ("broken", "dashed", "bike_dashed", "lane_line"):
        dash_ft = round_half(float(attrs.get("dash_ft") or (4.0 if pat == "bike_dashed" else 7.0)))
        gap_ft = round_half(float(attrs.get("gap_ft") or (8.0 if pat == "bike_dashed" else 17.0)))
        a, b = pts[0], pts[-1]
        total_len = dist_ft(a, b)
        ux = (b[0] - a[0]) / max(1e-6, total_len)
        uy = (b[1] - a[1]) / max(1e-6, total_len)
        segments: list[list[list[float]]] = []
        s = 0.0
        while s < total_len - 0.5:
            e = min(total_len, s + dash_ft)
            p0 = (a[0] + ux * s, a[1] + uy * s)
            p1 = (a[0] + ux * e, a[1] + uy * e)
            segments.append(_to_ll([p0, p1]))
            s += dash_ft + gap_ft
        if segments:
            asset["geometry"] = {"type": "MultiLineString", "coordinates": segments}
        lt = "BIKELN" if pat == "bike_dashed" else "LANELN"
        asset["normalized"] = {
            "actions": notes + ["broken_pattern_regularized"],
            "standard_ref": "LADOT CAD Standards Plate 9 / CA MUTCD Detail 9 (7'/17') / Detail 39A (4'/8')",
            "catalog_block_id": None,
            "cad_layer": "E-STRP",
            "linetype": lt,
            "dash_ft": dash_ft,
            "gap_ft": gap_ft,
            "length_ft": length_ft,
            "color": "#FF00FF",
            "aci": 6,
        }
        return

    # 5. Solid line
    lt = "BIKELN" if "bike" in str(attrs.get("lane_role") or "").lower() else "CONTINUOUS"
    asset["geometry"] = {"type": "LineString", "coordinates": _to_ll(pts)}
    asset["normalized"] = {
        "actions": notes + ["polyline_simplified"],
        "standard_ref": "LADOT CAD Standards Plate 9 / MPP 531 (E-STRP, Magenta ACI 6)",
        "catalog_block_id": None,
        "cad_layer": "E-STRP",
        "linetype": lt,
        "width_in": float(attrs.get("width_in") or 6.0),
        "length_ft": length_ft,
        "color": "#FF00FF",
        "aci": 6,
    }


def _normalize_crosswalk(asset: dict[str, Any]) -> None:
    """Regularize crosswalk into clean transverse or continental bars on LADOT E-STRP with 0.5 ft rounding."""
    attrs = asset["attributes"]
    notes = list(asset.pop("_norm_notes", []))
    cfg = str(attrs.get("configuration") or "continental").lower()
    cw_paint = str(attrs.get("color") or "white").lower()
    is_yellow = cw_paint == "yellow"
    width_ft = round_half(float(attrs.get("width_ft") or 10.0))
    g = asset["geometry"]
    if g["type"] == "LineString" and len(g["coordinates"]) >= 2:
        pts = _to_xy(g["coordinates"])
        a, b = pts[0], pts[-1]
    else:
        cx, cy = asset["centroid_xy_ft"]
        hdg = float(attrs.get("bearing_deg") or 90.0)
        span = round_half(float(attrs.get("length_ft") or 36.0))
        rad = math.radians(hdg)
        a = (cx - math.sin(rad) * span / 2.0, cy - math.cos(rad) * span / 2.0)
        b = (cx + math.sin(rad) * span / 2.0, cy + math.cos(rad) * span / 2.0)

    span_ft = max(6.0, round_half(dist_ft(a, b)))
    hdg = bearing_deg(a, b)
    rad = math.radians(hdg)
    ux, uy = math.sin(rad), math.cos(rad)
    vx, vy = math.cos(rad), -math.sin(rad)

    bars_ll: list[list[list[list[float]]]] = []
    if cfg in ("continental", "high_visibility", "ladder"):
        bar_w = round_half(float(attrs.get("bar_width_ft") or 2.0))
        pitch = round_half(float(attrs.get("bar_pitch_ft") or 5.0))
        count = max(2, int(round(span_ft / pitch)))
        actual_pitch = span_ft / count
        # Preserve travel-lane bar bearing on skewed intersections when measured by Road-Frame aerial CV
        bar_hdg = (
            float(attrs["bar_bearing_deg"]) % 360.0
            if attrs.get("bar_bearing_deg") is not None
            else (hdg + 90.0) % 360.0
        )
        for i in range(count):
            dist_along = (i + 0.5) * actual_pitch
            ctr = (a[0] + ux * dist_along, a[1] + uy * dist_along)
            rect = oriented_rectangle(ctr, width_ft, bar_w, bar_hdg)
            bars_ll.append([_to_ll(rect)])
        std_ref = (
            "CA MUTCD Fig 7C-1 / LADOT S-481.1 (School Yellow Continental 24-in bars — E-STRP)"
            if is_yellow
            else "LADOT S-481.1 / CAD Standards Plate 9 (Continental 24-in bars — E-STRP)"
        )
        action = "continental_bars_regularized"
    else:
        line_w = 1.0
        mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
        for sign in (-1.0, 1.0):
            off = sign * (width_ft / 2.0)
            ctr = (mid[0] + vx * off, mid[1] + vy * off)
            rect = oriented_rectangle(ctr, span_ft, line_w, hdg)
            bars_ll.append([_to_ll(rect)])
        std_ref = (
            "CA MUTCD Fig 7C-1 / LADOT S-481.0 (School Yellow Transverse 12-in lines — E-STRP)"
            if is_yellow
            else "LADOT S-481.0 / CAD Standards Plate 9 (Transverse 12-in lines — E-STRP)"
        )
        action = "transverse_bars_regularized"

    asset["geometry"] = {"type": "MultiPolygon", "coordinates": bars_ll}
    asset["normalized"] = {
        "actions": notes + [action],
        "standard_ref": std_ref,
        "catalog_block_id": None,
        "cad_layer": "E-STRP",
        "linetype": "CONTINUOUS",
        "configuration": cfg,
        "paint_color": "yellow" if is_yellow else "white",
        "bar_count": len(bars_ll),
        "width_ft": width_ft,
        "span_ft": span_ft,
        "color": "#FACC15" if is_yellow else "#FF00FF",
        "aci": 2 if is_yellow else 6,
    }


def _normalize_curb(asset: dict[str, Any]) -> None:
    """Simplify curb polyline and fit circular-arc curb return with global 0.5 ft radius rounding
    on LADOT E-CURB (Cyan ACI 4)."""
    if str(asset["attributes"].get("subtype") or "").lower() == "driveway" or asset["attributes"].get("is_driveway"):
        return  # handled by _recreate_driveways after curb & back-of-sidewalk overhaul
    if asset["geometry"]["type"] != "LineString" or len(asset["geometry"]["coordinates"]) < 2:
        asset["normalized"] = {
            "actions": [],
            "standard_ref": "LADOT CAD Standards Plate 8 (Concrete Curb — E-CURB, Cyan ACI 4)",
            "cad_layer": "E-CURB",
            "linetype": "CONTINUOUS",
            "color": "#00FFFF",
            "aci": 4,
        }
        return
    raw_pts = _to_xy(asset["geometry"]["coordinates"])
    clean_pts = douglas_peucker(raw_pts, 0.15)
    actions = ["polyline_simplified"]
    bulges = [0.0] * len(clean_pts)
    arc_meta: dict[str, Any] | None = None

    if len(raw_pts) >= 4:
        fit = fit_circle_least_squares(raw_pts)
        if fit is not None:
            center, radius, rmse = fit
            total_turn = angle_diff_deg(bearing_deg(raw_pts[0], raw_pts[1]), bearing_deg(raw_pts[-2], raw_pts[-1]), undirected=False)
            if 4.0 <= radius <= 65.0 and rmse <= 0.35 and total_turn >= 30.0:
                b = arc_bulge(raw_pts[0], raw_pts[-1], center, raw_pts[len(raw_pts) // 2])
                clean_pts = [raw_pts[0], raw_pts[-1]]
                bulges = [round(b, 6), 0.0]
                actions.append("circular_arc_return_fitted")
                arc_meta = {
                    "radius_ft": round_half(radius),
                    "raw_radius_ft": round(radius, 2),
                    "fit_rmse_ft": round_half(rmse) if rmse >= 0.25 else 0.0,
                    "center_epsg2229_ft": [round_half(center[0]), round_half(center[1])],
                    "bulge": round(b, 6),
                }

        # If continuous stitched curb contains an embedded circular return (tangent -> arc -> tangent),
        # fit the interior curved run directly with an AutoCAD bulge while keeping the polyline continuous!
        if arc_meta is None and len(raw_pts) >= 6:
            # Find runs of consecutive short segments (<= 10 ft) with smooth turning
            best_run: tuple[int, int, tuple[float, float], float, float, float] | None = None
            n_pts = len(raw_pts)
            i = 0
            while i < n_pts - 3:
                if dist_ft(raw_pts[i], raw_pts[i + 1]) <= 12.0:
                    j = i + 1
                    while j < n_pts - 1 and dist_ft(raw_pts[j], raw_pts[j + 1]) <= 12.0:
                        j += 1
                    if j - i >= 3:
                        sub = raw_pts[i : j + 1]
                        sub_fit = fit_circle_least_squares(sub)
                        if sub_fit is not None:
                            sc, sr, srmse = sub_fit
                            sturn = angle_diff_deg(bearing_deg(sub[0], sub[1]), bearing_deg(sub[-2], sub[-1]), undirected=False)
                            if 4.0 <= sr <= 65.0 and srmse <= 0.35 and sturn >= 30.0:
                                sb = arc_bulge(sub[0], sub[-1], sc, sub[len(sub) // 2])
                                if best_run is None or (j - i) > (best_run[1] - best_run[0]):
                                    best_run = (i, j, sc, sr, srmse, sb)
                    i = j + 1
                else:
                    i += 1
            if best_run is not None:
                bi, bj, sc, sr, srmse, sb = best_run
                pre = douglas_peucker(raw_pts[: bi + 1], 0.15) if bi >= 1 else [raw_pts[0]]
                post = douglas_peucker(raw_pts[bj:], 0.15) if bj < n_pts - 1 else [raw_pts[-1]]
                # Ensure exact arc start/end vertices are preserved
                pre[-1] = raw_pts[bi]
                post[0] = raw_pts[bj]
                clean_pts = pre + post
                bulges = [0.0] * len(clean_pts)
                bulges[len(pre) - 1] = round(sb, 6)
                actions.append("circular_arc_return_fitted")
                arc_meta = {
                    "radius_ft": round_half(sr),
                    "raw_radius_ft": round(sr, 2),
                    "fit_rmse_ft": round_half(srmse) if srmse >= 0.25 else 0.0,
                    "center_epsg2229_ft": [round_half(sc[0]), round_half(sc[1])],
                    "bulge": round(sb, 6),
                }

    asset["geometry"] = {"type": "LineString", "coordinates": _to_ll(clean_pts)}
    asset["normalized"] = {
        "actions": actions,
        "standard_ref": "LADOT CAD Standards Plate 8 / LA BOE S-410 (Concrete Curb — E-CURB, Cyan ACI 4)",
        "catalog_block_id": None,
        "cad_layer": "E-CURB",
        "linetype": "CONTINUOUS",
        "bulges": bulges,
        "curb_return_arc": arc_meta,
        "color": "#00FFFF",
        "aci": 4,
    }


def _normalize_generic(asset: dict[str, Any]) -> None:
    atype = asset["asset_type"]
    spec = ASSET_TAXONOMY[atype]
    attrs = asset["attributes"]
    actions: list[str] = list(asset.pop("_norm_notes", []))
    block_id = resolve_catalog_block(atype, attrs)
    color, aci = spec["color"], spec["aci"]
    cad_layer = spec["cad_layer"]
    linetype = spec["linetype"]
    std_ref = "LADOT CAD Standards (Feb 2005)"

    if atype == "mutcd_sign":
        sign = resolve_mutcd_sign(attrs.get("mutcd_code"))
        if sign:
            attrs["mutcd_code"] = sign["code"]
            attrs["sign_descriptor"] = sign.get("descriptor")
            attrs["sign_svg"] = sign.get("svg")
            attrs["sign_url"] = sign.get("url")
            actions.append("validated_mutcd_catalog_sign")
            std_ref = f"LADOT Plate 8 (E-SIGN) / CA MUTCD ({sign['code']})"
    elif atype == "signpost":
        std_ref = "LADOT CAD Standards Plate 8 & 12 (Sign Post — E-SIGN, White ACI 7)"
    elif atype == "curb_color":
        c_name = str(attrs.get("curb_color") or attrs.get("color") or "red").lower()
        color, aci = CURB_COLOR_STYLE.get(c_name, ("#FF0000", 1))
        if c_name == "red":
            color, aci = "#FF0000", 1
        if asset["geometry"]["type"] == "LineString" and len(asset["geometry"]["coordinates"]) >= 2:
            pts = _to_xy(asset["geometry"]["coordinates"])
            attrs["length_ft"] = round_half(sum(dist_ft(pts[i], pts[i + 1]) for i in range(len(pts) - 1)))
        if "parent_curb_id" in asset.get("relationships", {}):
            actions.append("snapped_to_parent_curb")
        std_ref = "LADOT CAD Standards Plate 8 (Red Curb — E-CURB, Red ACI 1) / CVC §21458"
    elif atype == "mast_arm":
        if "supporting_pole_id" in asset.get("relationships", {}):
            actions.append("anchored_to_supporting_pole")
        if asset["geometry"]["type"] == "LineString" and len(asset["geometry"]["coordinates"]) >= 2:
            pts = _to_xy(asset["geometry"]["coordinates"])
            attrs["length_ft"] = round_half(dist_ft(pts[0], pts[-1]))
            attrs["bearing_deg"] = round_half(bearing_deg(pts[0], pts[-1]))
        std_ref = "LADOT CAD Standards Plate 10 & 15 (Signal Mast Arm — E-SIGEQ, ACI 140)"
    elif atype in ("traffic_signal_pole", "traffic_signal_head", "pedestrian_signal_equipment"):
        std_ref = "LADOT CAD Standards Plate 10 & 15 (Signal Equipment — E-SIGEQ, ACI 140)"
    elif atype == "traffic_signal_cabinet":
        if asset["geometry"]["type"] == "Point":
            cx, cy = asset["centroid_xy_ft"]
            hdg = float(attrs.get("bearing_deg") or 0.0)
            max_w = float(attrs.pop("_sw_max_w", 99.0))
            w = round_half(max(1.5, min(float(attrs.get("width_ft") or 2.5), max_w)))
            l = round_half(float(attrs.get("length_ft") or 3.5))
            rect = oriented_rectangle((cx, cy), l, w, hdg)
            asset["geometry"] = {"type": "Polygon", "coordinates": [_to_ll(rect)]}
            actions.append("oriented_cabinet_footprint_fitted")
        else:
            attrs.pop("_sw_max_w", None)
        std_ref = "LADOT CAD Standards Plate 10 & 15 (Controller Cabinet — E-SIGEQ, ACI 140)"
    elif atype == "sidewalk":
        state = attrs.get("presence_state", "present")
        actions.append(f"sidewalk_state_{state}")
        if state == "confirmed_absent":
            color, aci, cad_layer, linetype = "#F97316", 30, "E-PL-ABSENT", "DASHED"
        elif state == "occluded_unknown":
            color, aci, cad_layer, linetype = "#94A3B8", 8, "E-PL-OCCLUDED", "DASHED"
        else:
            color, aci, cad_layer, linetype = "#FFFF00", 2, "E-PL", "CONTINUOUS"
        std_ref = "LADOT CAD Standards Plate 8 (Back of Sidewalk / Property Line — E-PL, Yellow ACI 2)"
    elif atype in ("streetlight", "utility_pole", "fire_hydrant"):
        std_ref = "LADOT CAD Standards Plate 10 & 16 (Civil Element — E-SIGCIVIL, White ACI 7)"

    asset["normalized"] = {
        "actions": actions or ["standardized_representation"],
        "standard_ref": std_ref,
        "catalog_block_id": block_id,
        "cad_layer": cad_layer,
        "linetype": linetype,
        "color": color,
        "aci": aci,
    }


def normalize_assets(reconciled_assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run full LADOT-standard engineering & plan-check inspector normalization across all 16 asset types
    in strict topological dependency order:
      1. Bridge faded solid striping & pre-deduplicate multi-source signs/ramps/driveways.
      2. Deduplicate & stitch curbs into continuous polylines -> fit 0.5-ft return arcs.
      3. Deduplicate, stitch & close back-of-sidewalk corners with HARD ZERO-CROSSING curb guard.
      4. Rebuild 90-degree driveways curb-to-sidewalk; snap & scale S-442 curb ramps clear of driveways.
      5. Validate, orient, align & link crosswalks to curb ramps (ADA flags + phantom drop, 1.0 ft curb inset).
      6. Enforce inspector placement rules (signal proximity, parkway snapping, driveway clearance, arrow dedup).
      7. Enforce strict non-crossing striping topology (zero curb crossings, zero perpendicular stripe crossings).
      8. Normalize markings, crosswalks, and generic civil/signal assets."""
    markings = [a for a in reconciled_assets if a["asset_type"] == "pavement_marking"]
    rest = [a for a in reconciled_assets if a["asset_type"] != "pavement_marking"]

    # 1. Bridge faded solid lines & resolve multi-source duplicate signs, ramps, and driveways
    bridged_markings = _bridge_faded_solid_markings(markings)
    all_assets = _dedupe_point_and_derived_assets(bridged_markings + rest)

    # 2. Deduplicate & stitch curbs into continuous polylines, fit 0.5-ft arcs, and sweep any post-fit duplicates
    all_assets = _dedupe_and_stitch_polylines(all_assets, "curb", max_gap_ft=8.5)
    for asset in all_assets:
        if asset["asset_type"] == "curb":
            _normalize_curb(asset)
    all_assets = _sweep_duplicate_polyline_segments(all_assets, "curb")

    curb_assets = [
        a for a in all_assets
        if a["asset_type"] == "curb"
        and str(a["attributes"].get("subtype") or "").lower() != "driveway"
        and not a["attributes"].get("is_driveway")
    ]
    curb_polylines = [p for p in (_sample_curb_xy(a) for a in curb_assets) if len(p) >= 2]
    curb_segs = _flatten_curb_segments(curb_polylines)
    curb_grid = _build_segment_spatial_grid(curb_segs, cell_ft=60.0)
    raw_curb_segs = [s for a in curb_assets for s in _polyline_segments_xy(a)]
    raw_curb_grid = _build_segment_spatial_grid(raw_curb_segs, cell_ft=60.0)
    # Guard back-of-sidewalk against BOTH curved return arcs AND raw GeoJSON vertex chords
    curb_guard_segs = list(curb_segs) + raw_curb_segs
    curb_guard_grid = _build_segment_spatial_grid(curb_guard_segs, cell_ft=60.0)

    # 3. Overhaul back-of-sidewalk: dedupe, stitch continuously, close corners — NEVER crossing a curb!
    all_assets = _overhaul_back_of_sidewalk(all_assets, curb_segs=curb_guard_segs, curb_grid=curb_guard_grid)
    all_assets = _sweep_duplicate_polyline_segments(
        all_assets, "sidewalk", curb_segs=curb_guard_segs, curb_grid=curb_guard_grid
    )
    sidewalk_segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for a in all_assets:
        if a["asset_type"] == "sidewalk" and a["attributes"].get("presence_state", "present") == "present":
            sidewalk_segments.extend(_polyline_segments_xy(a))
    sw_grid = _build_segment_spatial_grid(sidewalk_segments, cell_ft=60.0)

    # 4. Recreate driveways at 90 deg curb-to-sidewalk; snap & scale S-442 curb ramps clear of driveways
    driveway_zones = _recreate_driveways(
        all_assets, curb_polylines, sidewalk_segments, curb_segs=curb_segs, curb_grid=curb_grid, sw_grid=sw_grid
    )
    all_assets = [a for a in all_assets if not a.pop("_drop_invalid", False)]
    _normalize_curb_ramps(
        all_assets, curb_polylines, sidewalk_segments,
        curb_segs=curb_segs, curb_grid=curb_grid, sw_grid=sw_grid, driveway_zones=driveway_zones
    )

    # 5. Validate, orient, align & link crosswalks to curb ramps (ADA missing-ramp flags, 1 per leg)
    all_assets = _validate_and_align_crosswalks(all_assets, raw_curb_segs, raw_curb_grid, sidewalk_segments, sw_grid)

    # 6. Enforce inspector placement rules (signal proximity, parkway snapping, driveway clearance, arrow dedup)
    all_assets = _enforce_inspector_placement_rules(
        all_assets, raw_curb_segs, raw_curb_grid, sidewalk_segments, sw_grid, driveway_zones
    )

    # 7. Enforce strict striping topology BEFORE offsetting DYCL pairs or dashing broken lines:
    #    zero stop-bar gaps, zero DYCL floating gaps, zero striping x curb or striping x striping crossings
    bridged_markings = [a for a in all_assets if a["asset_type"] == "pavement_marking"]
    crosswalks = [a for a in all_assets if a["asset_type"] == "crosswalk"]
    _enforce_striping_topology(bridged_markings, crosswalks, curb_segs=curb_guard_segs, curb_grid=curb_guard_grid)
    all_assets = [a for a in all_assets if not a.pop("_drop_invalid", False)]

    # 8. Normalize markings, crosswalks, and generic assets
    for asset in all_assets:
        asset.pop("_curb_lip_xy", None)
        atype = asset["asset_type"]
        if atype == "pavement_marking":
            _normalize_pavement_marking(asset)
        elif atype == "crosswalk":
            _normalize_crosswalk(asset)
        elif atype not in ("curb", "curb_ramp"):
            _normalize_generic(asset)

    # 9. Final post-normalization curb-clearance guard (protects offset DYCL pairs & broken dashes under 6-dec rounding)
    if curb_guard_segs and curb_guard_grid:
        def _seg_hits_curb_6dec(c0: list[float], c1: list[float]) -> bool:
            a = wgs84_to_epsg2229(round(c0[0], 6), round(c0[1], 6))
            b = wgs84_to_epsg2229(round(c1[0], 6), round(c1[1], 6))
            mid = (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]))
            r = dist_ft(a, b) * 0.6 + 8.0
            for cid in _query_segment_grid(curb_guard_grid, mid, r, cell_ft=60.0):
                ca, cb = curb_guard_segs[cid]
                hit = line_intersection_2d(a, b, ca, cb)
                if hit is not None and 0.015 < hit[2] < 0.985 and 0.015 < hit[3] < 0.985:
                    return True
            return False

        cleaned_assets: list[dict[str, Any]] = []
        for asset in all_assets:
            if asset["asset_type"] == "pavement_marking" and not asset["attributes"].get("symbol_type"):
                g = asset["geometry"]
                if g.get("type") == "MultiLineString":
                    kept_parts = [
                        part for part in g["coordinates"]
                        if len(part) >= 2 and not any(_seg_hits_curb_6dec(part[i], part[i + 1]) for i in range(len(part) - 1))
                    ]
                    if not kept_parts:
                        continue
                    g["coordinates"] = kept_parts
                elif g.get("type") == "LineString" and len(g["coordinates"]) >= 2:
                    pts_c = g["coordinates"]
                    if any(_seg_hits_curb_6dec(pts_c[i], pts_c[i + 1]) for i in range(len(pts_c) - 1)):
                        continue
            cleaned_assets.append(asset)
        all_assets = cleaned_assets

    # 10. Stamp centralized Representation Rules v2.0 + Three-Tier Geometry Contract + 10-family ADA curb ramp typology
    rep_lib_by_type = {
        str(entry.get("asset_type") or entry.get("id") or ""): entry
        for entry in REPRESENTATION_LIBRARY
        if isinstance(entry, dict)
    }
    for asset in all_assets:
        atype = asset.get("asset_type") or ""
        attrs = asset.setdefault("attributes", {})
        norm = asset.setdefault("normalized", {})
        lib_key = atype
        if atype == "curb" and (str(attrs.get("subtype") or "").lower() == "driveway" or attrs.get("is_driveway")):
            lib_key = "driveway"
        elif atype == "curb" and norm.get("curb_return_arc"):
            lib_key = "curb_return"
        lib_entry = rep_lib_by_type.get(lib_key) or rep_lib_by_type.get(atype) or {}
        rule_id = lib_entry.get("rule_id") or "REP-CAD-POLYLINE-ONLY"

        if atype == "curb_ramp":
            fam = classify_curb_ramp_family(
                attrs,
                ramps_on_same_corner=int(attrs.get("corner_ramp_count") or 1),
                is_median_location=bool(attrs.get("is_median")),
                is_midblock=bool(attrs.get("is_midblock")),
            )
            attrs["ramp_family"] = fam["family_id"]
            attrs["ramp_family_label"] = fam["name"]
            attrs["ramp_standard_ref"] = fam["standard_ref"]
            attrs["infers_ada_compliance"] = False
            norm["ramp_family"] = fam["family_id"]
            norm["infers_ada_compliance"] = False
        elif lib_key == "driveway":
            attrs["driveway_representation"] = "90_degree_opening_lwpolyline"
            norm["rule_id"] = "REP-DRIVEWAY-90"

        raw_geom = None
        raw_obs = asset.get("raw_observations") or []
        if raw_obs and isinstance(raw_obs[0], dict):
            raw_geom = raw_obs[0].get("geometry")
        norm["representation_rules_version"] = RULE_SCHEMA_VERSION
        norm["rule_id"] = rule_id
        norm["cad_entity_enforced"] = lib_entry.get("cad_entity") or "LWPOLYLINE"
        norm["polyline_only_enforced"] = True
        norm["geometry_tiers"] = {
            "source_geometry": raw_geom or asset.get("geometry"),
            "interpreted_geometry": asset.get("geometry"),
            "standardized_geometry": asset.get("geometry"),
            "default_output_tier": "standardized_geometry",
            "rule_id": rule_id,
        }

    return all_assets
