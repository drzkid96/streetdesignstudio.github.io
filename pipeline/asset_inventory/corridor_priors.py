"""Weighted Multi-Source Intersection Control & Lane Configuration Topology Engine.

Fuses authoritative municipal GIS sources, street-level 3D CV (Mapillary), and overhead
Road-Frame aerial CV (OpenCV Z20) with explicit, auditable domain weights to determine:
  1. Canonical Intersection Control Type (7 CA MUTCD / LADOT types):
       - signalized
       - pedestrian_signal  (HAWK / PHB / midblock signalized crossing)
       - all_way_stop       (AWSC)
       - two_way_stop       (TWSC — side-street stop, major street free-flow)
       - yield_controlled   (R1-2 yield approaches)
       - roundabout         (mini roundabout / traffic circle)
       - uncontrolled
     Plus per-leg approach control (signal / stop / yield / ped_signal / free_flow) and
     weighted source agreement scores.
  2. Per-Leg Lane Configuration Prior & Fused Cross-Section:
     Combines LA BOE curb-to-curb width, LA County CAMS street class, LADOT parking meters,
     LADOT WalkBike facilities, LADOT ADT / TMC / posted speeds, LA Metro/LADOT transit routes,
     NavigateLA curb ramps, Mapillary 3D arrows & signs, and Road-Frame Z20 aerial striping
     to build what each leg is SUPPOSED to look like (prior), guide aerial detection without
     ever fabricating markings, enforce LADOT geometric lane-width physics, and score
     Prior vs. Image Reading agreement.
"""
from __future__ import annotations

import math
from typing import Any

from .geo import angle_diff_deg, bearing_deg, dist_ft, round_half

# =============================================================================
# 1. EXPLICIT DOMAIN WEIGHTS (Authoritative GIS vs. Street-Level CV vs. Aerial CV)
# =============================================================================

CONTROL_SOURCE_WEIGHTS: dict[str, float] = {
    "ladot_county_signals_gis": 0.95,  # Authoritative LADOT & LA County signal master inventory
    "ladot_stop_yield_gis": 0.88,      # Authoritative LADOT R1-1/R1-2 sign inventory with facing bearing
    "mapillary_3d_signal_cv": 0.72,    # Street-level 3D signal heads + ped signals + controller cabinets
    "osm_control_gis": 0.65,           # OpenStreetMap intersection/crossing control tags
    "mapillary_3d_sign_cv": 0.60,      # Street-level 3D R1-1 Stop / R1-2 Yield sign detections
    "aerial_z20_cv": 0.45,             # Overhead painted stop bars/crosswalks (corroborates stopped legs)
}

LANE_SOURCE_WEIGHTS: dict[str, float] = {
    "aerial_z20_roadframe_cv": 0.90,      # Direct Z20 pixel observation of real painted striping
    "la_boe_curb_width_geometry": 0.88,   # Physical curb-to-curb roadway width envelope (hard constraint)
    "mapillary_3d_arrows_signs_cv": 0.78, # Street-level turn arrows, R3-17 bike, R3-5..8 lane, R6-1 one-way
    "ladot_meters_gis": 0.75,             # Official LADOT metered parking blockfaces (8 ft parking prior)
    "ladot_walkbike_gis": 0.70,           # Official LADOT bikeway facility records
    "ladot_tmc_adt_speeds_gis": 0.65,     # Official LADOT ADT, directional split, TMC turns & posted speed
    "transit_routes_gis": 0.55,           # LA Metro / LADOT bus routes (11–12 ft curb lane prior)
    "county_cl_class_gis": 0.50,          # LA County CAMS functional class (Primary/Secondary/Minor/etc.)
}

# =============================================================================
# 2. CANONICAL INTERSECTION CONTROL TOPOLOGY RULES (CA MUTCD / LADOT)
# =============================================================================

CONTROL_TOPOLOGY_RULES: dict[str, dict[str, Any]] = {
    "signalized": {
        "label": "Traffic Signal",
        "signal_equipment_allowed": True,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "all_approaches",
        "crosswalk_expected_on": "ramp_or_arterial_legs",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Part 4 / LADOT S-481 & Plate 9–10",
    },
    "pedestrian_signal": {
        "label": "Pedestrian Signal (HAWK / Midblock)",
        "signal_equipment_allowed": True,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "main_corridor_approaches",
        "crosswalk_expected_on": "main_corridor_legs",
        "dycl_stops_at_intersection_box": False,
        "standard_ref": "CA MUTCD Chapter 4F / Fig 4F-3 (Pedestrian Hybrid Beacon / Midblock Signal)",
    },
    "all_way_stop": {
        "label": "All-Way Stop (AWSC)",
        "signal_equipment_allowed": False,
        "stop_signs_allowed_on_main_approaches": True,
        "stop_bar_expected_on": "all_approaches",
        "crosswalk_expected_on": "ramp_legs",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Section 2B.07 / 3B.16 (R1-1 + R1-3P ALL WAY + Stop Lines)",
    },
    "two_way_stop": {
        "label": "Two-Way / Side-Street Stop (TWSC)",
        "signal_equipment_allowed": False,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "minor_stop_approaches_only",
        "crosswalk_expected_on": "marked_ramp_legs",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Section 2B.05 / 3B.16 (Minor Stop Approaches; Major Free-Flow)",
    },
    "yield_controlled": {
        "label": "Yield Controlled",
        "signal_equipment_allowed": False,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "none",
        "crosswalk_expected_on": "marked_ramp_legs",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Section 2B.08 / 3B.16 (R1-2 Yield + Yield Line)",
    },
    "roundabout": {
        "label": "Roundabout / Traffic Circle",
        "signal_equipment_allowed": False,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "none",
        "crosswalk_expected_on": "setback_legs",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Chapter 3C (Roundabout Markings)",
    },
    "uncontrolled": {
        "label": "Uncontrolled",
        "signal_equipment_allowed": False,
        "stop_signs_allowed_on_main_approaches": False,
        "stop_bar_expected_on": "none",
        "crosswalk_expected_on": "marked_only",
        "dycl_stops_at_intersection_box": True,
        "standard_ref": "CA MUTCD Section 2B.04 (Right-of-Way Without Traffic Control Devices)",
    },
}

# LADOT / CA MUTCD physical lane-width bounds (feet)
MIN_TRAVEL_LANE_FT = 9.0
STD_TRAVEL_LANE_FT = 10.5
TRANSIT_CURB_LANE_FT = 11.5
MAX_TRAVEL_LANE_FT = 13.5
LEFT_TURN_POCKET_FT = 10.0
PARKING_LANE_FT = 8.0
BIKE_LANE_FT = 5.5
BUFFERED_BIKE_LANE_FT = 7.5
DYCL_ALLOWANCE_FT = 1.0


def _compass_to_bearing(text: str) -> float | None:
    m = {
        "n": 0.0, "north": 0.0, "nb": 0.0,
        "ne": 45.0, "northeast": 45.0,
        "e": 90.0, "east": 90.0, "eb": 90.0,
        "se": 135.0, "southeast": 135.0,
        "s": 180.0, "south": 180.0, "sb": 180.0,
        "sw": 225.0, "southwest": 225.0,
        "w": 270.0, "west": 270.0, "wb": 270.0,
        "nw": 315.0, "northwest": 315.0,
    }
    return m.get(str(text or "").strip().lower())


def _cardinal_dir(hdg_deg: float) -> str:
    dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    return dirs[int(round((hdg_deg % 360.0) / 45.0)) % 8]


def _street_rank(cl_type: str) -> int:
    t = str(cl_type or "").strip().lower()
    if t in ("highway", "primary"):
        return 3
    if t == "secondary":
        return 2
    if t in ("minor", "collector", "local"):
        return 1
    return 0


def classify_intersection_control(
    inter_xy: tuple[float, float],
    legs: list[dict[str, Any]],
    *,
    has_agency_signal_gis: bool = False,
    agency_signal_source: str = "",
    ladot_stop_yield_nearby: list[dict[str, Any]] | None = None,
    osm_controls_nearby: list[dict[str, Any]] | None = None,
    mapillary_signals_nearby: list[dict[str, Any]] | None = None,
    mapillary_signs_nearby: list[dict[str, Any]] | None = None,
    corridor_bearing_deg: float | None = None,
) -> dict[str, Any]:
    """Fuse all control data sources using CONTROL_SOURCE_WEIGHTS to classify intersection control
    and determine exact per-leg approach control (signal / stop / yield / ped_signal / free_flow)."""
    ladot_sy = ladot_stop_yield_nearby or []
    osm_ctrls = osm_controls_nearby or []
    mly_sigs = mapillary_signals_nearby or []
    mly_signs = mapillary_signs_nearby or []

    w = CONTROL_SOURCE_WEIGHTS
    scores: dict[str, float] = {k: 0.0 for k in CONTROL_TOPOLOGY_RULES}
    evidence: dict[str, Any] = {
        "agency_signal_gis": bool(has_agency_signal_gis),
        "agency_signal_source": agency_signal_source,
        "ladot_stop_signs": 0,
        "ladot_yield_signs": 0,
        "osm_controls": [],
        "mapillary_signal_heads": 0,
        "mapillary_ped_signals": 0,
        "mapillary_cabinets": 0,
        "mapillary_r1_1_signs": 0,
        "mapillary_r1_2_signs": 0,
    }
    discrepancies: list[str] = []

    # 1. Authoritative LADOT / County Signal GIS (weight 0.95)
    if has_agency_signal_gis:
        scores["signalized"] += w["ladot_county_signals_gis"]

    # 2. OSM Control Tags (weight 0.65)
    osm_kinds: set[str] = set()
    for oc in osm_ctrls:
        c = str((oc.get("properties") or {}).get("control") or "").strip().lower()
        if not c:
            continue
        osm_kinds.add(c)
    evidence["osm_controls"] = sorted(osm_kinds)
    if "signal" in osm_kinds:
        scores["signalized"] += w["osm_control_gis"]
    if "pedestrian signal" in osm_kinds:
        scores["pedestrian_signal"] += w["osm_control_gis"] * (0.45 if has_agency_signal_gis else 1.10)
    if "all-way stop" in osm_kinds:
        scores["all_way_stop"] += w["osm_control_gis"] * 1.15
    if "stop" in osm_kinds and "all-way stop" not in osm_kinds:
        scores["two_way_stop"] += w["osm_control_gis"] * 0.90
    if "yield" in osm_kinds:
        scores["yield_controlled"] += w["osm_control_gis"]
    if "mini roundabout" in osm_kinds or "roundabout" in osm_kinds:
        scores["roundabout"] += w["osm_control_gis"] * 1.25

    # 3. Mapillary 3D Street-Level Signal CV (weight 0.72) & Sign CV (weight 0.60)
    n_heads = sum(1 for m in mly_sigs if m.get("asset_type") == "traffic_signal_head")
    n_peds = sum(1 for m in mly_sigs if m.get("asset_type") == "pedestrian_signal_equipment")
    n_cabs = sum(1 for m in mly_sigs if m.get("asset_type") == "traffic_signal_cabinet")
    evidence["mapillary_signal_heads"] = n_heads
    evidence["mapillary_ped_signals"] = n_peds
    evidence["mapillary_cabinets"] = n_cabs

    if n_heads >= 2 or (n_heads >= 1 and (n_peds >= 1 or n_cabs >= 1)):
        scores["signalized"] += w["mapillary_3d_signal_cv"]
    elif n_peds >= 2 and n_heads == 0 and not has_agency_signal_gis:
        scores["pedestrian_signal"] += w["mapillary_3d_signal_cv"] * 0.85

    mly_r11_pts: list[tuple[float, float]] = []
    mly_r12_pts: list[tuple[float, float]] = []
    for ms in mly_signs:
        code = str((ms.get("properties") or {}).get("mutcd_code") or "").upper()
        xy = ms.get("_xy")
        if code == "R1-1":
            evidence["mapillary_r1_1_signs"] += 1
            if xy is not None:
                mly_r11_pts.append(xy)
        elif code == "R1-2":
            evidence["mapillary_r1_2_signs"] += 1
            if xy is not None:
                mly_r12_pts.append(xy)

    # 4. Authoritative LADOT Stop/Yield GIS (weight 0.88) — map each sign to the exact controlled leg!
    #    A sign facing direction F faces approaching drivers traveling along (F + 180) deg,
    #    which means it controls the outgoing leg pointing in direction F!
    leg_stop_votes: list[float] = [0.0] * len(legs)
    leg_yield_votes: list[float] = [0.0] * len(legs)

    for sy in ladot_sy:
        pr = sy.get("properties") or {}
        ctrl = str(pr.get("control") or "Stop").strip().lower()
        is_yield = "yield" in ctrl
        if is_yield:
            evidence["ladot_yield_signs"] += 1
        else:
            evidence["ladot_stop_signs"] += 1

        facing = pr.get("facing")
        face_deg: float | None = None
        if isinstance(facing, (int, float)):
            face_deg = float(facing) % 360.0
        else:
            face_deg = _compass_to_bearing(str(pr.get("faces") or ""))

        sy_xy = sy.get("_xy")
        matched_idx = None
        if legs:
            if face_deg is not None:
                # Outgoing leg direction matches sign facing bearing (sign faces traffic approaching FROM that leg)
                best_ang = 52.0
                for idx, lg in enumerate(legs):
                    ang = angle_diff_deg(lg["hdg"], face_deg, undirected=False)
                    if ang < best_ang:
                        best_ang = ang
                        matched_idx = idx
            if matched_idx is None and sy_xy is not None:
                # Fallback: match to leg whose outgoing ray is closest to sign location
                dir_sign = bearing_deg(inter_xy, sy_xy)
                matched_idx = min(
                    range(len(legs)),
                    key=lambda idx: angle_diff_deg(legs[idx]["hdg"], dir_sign, undirected=False),
                )
        if matched_idx is not None:
            if is_yield:
                leg_yield_votes[matched_idx] += w["ladot_stop_yield_gis"]
            else:
                leg_stop_votes[matched_idx] += w["ladot_stop_yield_gis"]

    # Map Mapillary R1-1 / R1-2 points to nearest leg
    for xy in mly_r11_pts:
        if legs:
            dir_sign = bearing_deg(inter_xy, xy)
            idx = min(range(len(legs)), key=lambda i: angle_diff_deg(legs[i]["hdg"], dir_sign, undirected=False))
            if angle_diff_deg(legs[idx]["hdg"], dir_sign, undirected=False) <= 55.0:
                leg_stop_votes[idx] += w["mapillary_3d_sign_cv"] * 0.65
    for xy in mly_r12_pts:
        if legs:
            dir_sign = bearing_deg(inter_xy, xy)
            idx = min(range(len(legs)), key=lambda i: angle_diff_deg(legs[i]["hdg"], dir_sign, undirected=False))
            if angle_diff_deg(legs[idx]["hdg"], dir_sign, undirected=False) <= 55.0:
                leg_yield_votes[idx] += w["mapillary_3d_sign_cv"] * 0.65

    # Determine how many distinct axes & legs have stop / yield votes
    stopped_legs = [i for i, v in enumerate(leg_stop_votes) if v >= 0.50]
    yield_legs = [i for i, v in enumerate(leg_yield_votes) if v >= 0.50]

    # Check if stop votes cover BOTH orthogonal street axes (AWSC) vs only minor axis (TWSC)
    stopped_axes: list[float] = []
    for idx in stopped_legs:
        ax = legs[idx]["hdg"] % 180.0
        if not any(angle_diff_deg(ax, prev, undirected=True) <= 35.0 for prev in stopped_axes):
            stopped_axes.append(ax)

    if len(stopped_legs) >= 3 or len(stopped_axes) >= 2:
        scores["all_way_stop"] += w["ladot_stop_yield_gis"] * (1.0 if evidence["ladot_stop_signs"] >= 2 else 0.75)
    elif len(stopped_legs) >= 1 or evidence["ladot_stop_signs"] >= 1:
        scores["two_way_stop"] += w["ladot_stop_yield_gis"] if evidence["ladot_stop_signs"] >= 1 else w["mapillary_3d_sign_cv"]

    if len(yield_legs) >= 1 or evidence["ladot_yield_signs"] >= 1:
        scores["yield_controlled"] += w["ladot_stop_yield_gis"] if evidence["ladot_yield_signs"] >= 1 else w["mapillary_3d_sign_cv"]

    # Pick winning canonical control type (with explicit priority rules for ties)
    best_type = max(scores.items(), key=lambda kv: kv[1])[0]
    best_score = scores[best_type]
    if best_score < 0.35:
        best_type = "uncontrolled"
        best_score = 0.50

    # Authoritative LADOT/County signal GIS overrides noisy nearby minor-street stop sign bleeding
    if has_agency_signal_gis:
        best_type = "signalized"
        best_score = scores["signalized"]
        if evidence["ladot_stop_signs"] >= 1:
            discrepancies.append("STOP_SIGN_NEAR_SIGNALIZED_INTERSECTION")
    elif best_type == "signalized" and not has_agency_signal_gis:
        # Without an agency GIS signal record, require strong OSM + Mapillary corroboration OR a dense full-signal cluster
        strong_cv_cluster = n_heads >= 3 and (n_peds >= 2 or n_cabs >= 1)
        if ("signal" in osm_kinds and n_heads >= 1) or strong_cv_cluster:
            discrepancies.append("SIGNAL_IN_OSM_AND_CV_NOT_IN_LADOT_GIS")
        else:
            # Demote to next best control type (pedestrian signal / AWSC / TWSC / yield / uncontrolled)
            alt_scores = {k: v for k, v in scores.items() if k != "signalized"}
            best_alt, alt_val = max(alt_scores.items(), key=lambda kv: kv[1])
            best_type = best_alt if alt_val >= 0.35 else "uncontrolled"
            best_score = alt_val if alt_val >= 0.35 else 0.50

    # Identify major vs minor legs (using corridor bearing + street class + curb width)
    is_major_leg: list[bool] = []
    for lg in legs:
        aligns_corr = (
            corridor_bearing_deg is not None
            and angle_diff_deg(lg["hdg"], corridor_bearing_deg, undirected=True) <= 32.0
        )
        rank = _street_rank(lg.get("street_class", ""))
        is_major_leg.append(bool(aligns_corr or rank >= 3))

    # Assign canonical per-leg approach_control
    leg_controls: list[str] = []
    for idx, lg in enumerate(legs):
        if best_type == "signalized":
            leg_controls.append("signal")
        elif best_type == "pedestrian_signal":
            leg_controls.append("ped_signal" if is_major_leg[idx] else ("stop" if leg_stop_votes[idx] >= 0.5 else "free_flow"))
        elif best_type == "all_way_stop":
            leg_controls.append("stop")
        elif best_type == "two_way_stop":
            if leg_stop_votes[idx] >= 0.50 and not is_major_leg[idx]:
                leg_controls.append("stop")
            elif not is_major_leg[idx] and not stopped_legs:
                leg_controls.append("stop")
            elif leg_stop_votes[idx] >= 0.88 and is_major_leg[idx] and len(stopped_axes) == 1:
                leg_controls.append("stop")
            else:
                leg_controls.append("free_flow")
        elif best_type == "yield_controlled":
            leg_controls.append("yield" if (leg_yield_votes[idx] >= 0.5 or not is_major_leg[idx]) else "free_flow")
        elif best_type == "roundabout":
            leg_controls.append("yield")
        else:
            leg_controls.append("free_flow")

    total_w = max(0.01, sum(scores.values()))
    fused_conf = round(min(0.99, best_score / max(0.95, total_w * 0.72)), 3)

    gis_score = round(
        (w["ladot_county_signals_gis"] if has_agency_signal_gis else 0.0)
        + (w["ladot_stop_yield_gis"] if (evidence["ladot_stop_signs"] + evidence["ladot_yield_signs"]) > 0 else 0.0)
        + (w["osm_control_gis"] if osm_kinds else 0.0),
        2,
    )
    street_cv_score = round(
        (w["mapillary_3d_signal_cv"] if (n_heads + n_peds + n_cabs) > 0 else 0.0)
        + (w["mapillary_3d_sign_cv"] if (evidence["mapillary_r1_1_signs"] + evidence["mapillary_r1_2_signs"]) > 0 else 0.0),
        2,
    )

    return {
        "control_type": best_type,
        "control_label": CONTROL_TOPOLOGY_RULES[best_type]["label"],
        "standard_ref": CONTROL_TOPOLOGY_RULES[best_type]["standard_ref"],
        "fused_confidence": fused_conf,
        "leg_controls": leg_controls,
        "source_scores": {
            "gis_weighted_score": gis_score,
            "street_cv_weighted_score": street_cv_score,
            "aerial_cv_weighted_score": 0.0,  # populated after aerial CV corroboration
            "type_scores": {k: round(v, 2) for k, v in scores.items() if v > 0.0},
        },
        "source_weights": dict(CONTROL_SOURCE_WEIGHTS),
        "evidence": evidence,
        "discrepancies": discrepancies,
    }


def build_leg_lane_prior(
    leg: dict[str, Any],
    *,
    approach_control: str = "signal",
    intersection_control: str = "signalized",
    street_class: str = "",
    street_name: str = "",
    has_ramp_left: bool = False,
    has_ramp_right: bool = False,
    metered_left: bool = False,
    metered_right: bool = False,
    walkbike_facility: str = "",
    adt_total: int | None = None,
    adt_one_way_hint: bool = False,
    tmc_left_vol: int | None = None,
    posted_speed_mph: int | None = None,
    has_transit_route: bool = False,
    mapillary_arrows: list[str] | None = None,
    mapillary_sign_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Build a weighted engineering prior of what this street leg's lane configuration is SUPPOSED
    to look like from all non-aerial sources (LA BOE curb width, CAMS class, meters, WalkBike,
    ADT/TMC/speeds, transit, curb ramps, Mapillary 3D CV)."""
    w_curb = round_half(2.0 * float(leg.get("half_w") or 24.0))
    is_divided = bool(leg.get("divided_carriageway", False))
    arrows = [str(a).lower() for a in (mapillary_arrows or [])]
    signs = [str(s).upper() for s in (mapillary_sign_codes or [])]
    w = LANE_SOURCE_WEIGHTS

    # 1. One-way vs. two-way prior
    # NOTE: On wide LA boulevards (>42 ft), R6-1 signs are frequently posted on raised median noses
    # or facing cross-street approaches; never let a stray R6-1 turn a 50-80 ft two-way arterial into "one-way".
    one_way_score = 0.0
    if is_divided and w_curb <= 46.0:
        one_way_score += w["la_boe_curb_width_geometry"]
    has_r6_sign = any(c in ("R6-1", "R6-1L", "R6-1R", "R6-2") for c in signs)
    if has_r6_sign:
        one_way_score += w["mapillary_3d_arrows_signs_cv"] if w_curb <= 42.0 else 0.35
    if adt_one_way_hint:
        one_way_score += w["ladot_tmc_adt_speeds_gis"] * 0.70
    one_way_prior = one_way_score >= 0.72

    # 2. Curbside parking prior (8 ft per side)
    park_left_w = w["ladot_meters_gis"] if metered_left else (0.35 if w_curb >= 40.0 and not is_divided else 0.0)
    park_right_w = w["ladot_meters_gis"] if metered_right else (0.35 if w_curb >= 40.0 and not is_divided else 0.0)
    parking_left_prior = park_left_w >= 0.55
    parking_right_prior = park_right_w >= 0.55

    # 3. Bike facility prior
    wb_low = str(walkbike_facility or "").strip().lower()
    bike_score = 0.0
    if wb_low in ("lane", "buffered", "protected", "class ii", "class iv"):
        bike_score += w["ladot_walkbike_gis"]
    if any(c.startswith("R3-17") or c.startswith("D11-1") for c in signs) or any("bike" in a for a in arrows):
        bike_score += w["mapillary_3d_arrows_signs_cv"]
    bike_lane_prior = bike_score >= 0.65

    # 4. Left-turn pocket / TWLTL prior
    lt_score = 0.0
    if any("left" in a for a in arrows) or any(c in ("R3-5L", "R3-7L", "R3-8", "R3-9B") for c in signs):
        lt_score += w["mapillary_3d_arrows_signs_cv"]
    if tmc_left_vol is not None and tmc_left_vol >= 150:
        lt_score += w["ladot_tmc_adt_speeds_gis"]
    rank = _street_rank(street_class)
    if not one_way_prior and w_curb >= 52.0 and rank >= 2:
        lt_score += w["county_cl_class_gis"] * 0.75
    lt_pocket_prior = (not one_way_prior) and w_curb >= 44.0 and lt_score >= 0.65

    # 5. Compute physically feasible travel-lane envelope inside W_curb_ft
    reserved_ft = 0.0
    if parking_left_prior:
        reserved_ft += PARKING_LANE_FT
    if parking_right_prior:
        reserved_ft += PARKING_LANE_FT
    if bike_lane_prior:
        reserved_ft += (BIKE_LANE_FT if one_way_prior else 2.0 * BIKE_LANE_FT)
    if lt_pocket_prior:
        reserved_ft += LEFT_TURN_POCKET_FT
    if not one_way_prior and w_curb >= 34.0 and rank >= 2:
        reserved_ft += DYCL_ALLOWANCE_FT

    avail_travel_ft = max(18.0, w_curb - reserved_ft)
    nominal_lane_w = TRANSIT_CURB_LANE_FT if has_transit_route else STD_TRAVEL_LANE_FT
    max_lanes = max(1 if one_way_prior else 2, int(math.floor(avail_travel_ft / MIN_TRAVEL_LANE_FT)))
    if not one_way_prior and max_lanes % 2 == 1 and max_lanes > 2:
        max_lanes -= 1
    est_lanes = max(1 if one_way_prior else 2, int(round(avail_travel_ft / nominal_lane_w)))
    if not one_way_prior and est_lanes % 2 == 1:
        est_lanes = max(2, est_lanes - 1 if est_lanes > 2 else 2)
    est_lanes = min(est_lanes, max_lanes, 6 if not one_way_prior else 4)

    # 6. DYCL, Crosswalk & Stop Bar expectations from control + geometry
    expected_dycl_weight = 0.0
    if not one_way_prior and w_curb >= 34.0:
        if rank >= 2:
            expected_dycl_weight += w["county_cl_class_gis"] + 0.30
        elif (adt_total or 0) >= 4000 or has_transit_route:
            expected_dycl_weight += w["ladot_tmc_adt_speeds_gis"]
        elif w_curb >= 42.0:
            expected_dycl_weight += 0.55

    expected_cw_weight = 0.0
    if intersection_control in ("signalized", "pedestrian_signal"):
        expected_cw_weight += 0.55
    elif intersection_control == "all_way_stop":
        expected_cw_weight += 0.40
    if has_ramp_left and has_ramp_right:
        expected_cw_weight += 0.35
    elif has_ramp_left or has_ramp_right:
        expected_cw_weight += 0.15

    stop_bar_allowed = approach_control in ("signal", "stop", "ped_signal")
    expected_sb_weight = 0.85 if approach_control in ("signal", "stop") else (0.70 if approach_control == "ped_signal" else 0.0)

    # Human-readable template code
    if one_way_prior:
        tpl = f"{est_lanes}-lane one-way"
    else:
        half = max(1, est_lanes // 2)
        tpl = f"{half}+LT+{half}" if lt_pocket_prior else f"{half}+{half}"
    extras: list[str] = []
    if bike_lane_prior:
        extras.append("Bike")
    if parking_left_prior or parking_right_prior:
        extras.append("Parking" if (parking_left_prior and parking_right_prior) else "1-Side Parking")
    if is_divided:
        extras.append("Divided")
    if has_transit_route:
        extras.append("Transit")
    if extras:
        tpl = f"{tpl} ({', '.join(extras)})"

    return {
        "leg_dir": _cardinal_dir(float(leg.get("hdg") or 0.0)),
        "leg_hdg_deg": round_half(float(leg.get("hdg") or 0.0)),
        "street_name": street_name,
        "street_class": street_class or "Unknown",
        "curb_to_curb_ft": w_curb,
        "approach_control": approach_control,
        "intersection_control": intersection_control,
        "divided_carriageway": is_divided,
        "one_way_prior": one_way_prior,
        "one_way_weight": round(one_way_score, 2),
        "expected_through_lanes": est_lanes,
        "max_feasible_through_lanes": max_lanes,
        "left_turn_pocket_prior": lt_pocket_prior,
        "bike_lane_prior": bike_lane_prior,
        "parking_left_prior": parking_left_prior,
        "parking_right_prior": parking_right_prior,
        "has_ramp_left": has_ramp_left,
        "has_ramp_right": has_ramp_right,
        "has_transit_route": has_transit_route,
        "posted_speed_mph": posted_speed_mph,
        "adt_total": adt_total,
        "expected_dycl_weight": round(min(1.0, expected_dycl_weight), 2),
        "expected_crosswalk_weight": round(min(1.0, expected_cw_weight), 2),
        "stop_bar_allowed": stop_bar_allowed,
        "expected_stop_bar_weight": round(expected_sb_weight, 2),
        "expected_template": tpl,
        "source_weights": dict(LANE_SOURCE_WEIGHTS),
    }


def fuse_leg_lane_config(
    leg_prior: dict[str, Any],
    aerial_det: dict[str, Any],
) -> dict[str, Any]:
    """Fuse the multi-source lane prior with real Road-Frame Z20 aerial observations using
    LANE_SOURCE_WEIGHTS, validating physical curb-width conservation and computing agreement."""
    w_curb = float(leg_prior["curb_to_curb_ft"])
    one_way = bool(leg_prior["one_way_prior"])
    dycl = aerial_det.get("dycl")
    lane_lines = list(aerial_det.get("lane_lines") or [])
    has_cw = aerial_det.get("crosswalk") is not None
    has_sb = aerial_det.get("stop_bar") is not None

    # Classify aerial longitudinal lines into interior travel dividers vs curb-edge bike/parking lines
    half_w = w_curb * 0.5
    interior_dividers: list[float] = []
    curb_edge_lines: list[dict[str, Any]] = []
    for ln in lane_lines:
        n_pos = float(ln["n_ft"])
        d_left = n_pos - (-half_w)
        d_right = half_w - n_pos
        d_edge = min(d_left, d_right)
        side = "left" if d_left <= d_right else "right"
        if 4.5 <= d_edge <= 8.5 and ln.get("pattern") == "solid":
            role = "bike_lane" if (d_edge <= 7.0 and leg_prior["bike_lane_prior"]) else (
                "parking_lane" if (d_edge >= 7.0 and (leg_prior["parking_left_prior"] or leg_prior["parking_right_prior"])) else
                ("bike_lane" if d_edge <= 6.5 else "parking_lane")
            )
            curb_edge_lines.append({"side": side, "offset_ft": round_half(d_edge), "role": role, "n_ft": n_pos})
        else:
            interior_dividers.append(n_pos)

    if dycl is not None and not one_way:
        dy_n = float(dycl["n_ft"])
        left_interior = [n for n in interior_dividers if n < dy_n - 4.0]
        right_interior = [n for n in interior_dividers if n > dy_n + 4.0]
        obs_left_lanes = len(left_interior) + 1
        obs_right_lanes = len(right_interior) + 1
        obs_total_lanes = obs_left_lanes + obs_right_lanes
    elif one_way:
        obs_total_lanes = len(interior_dividers) + 1
    else:
        # Undivided without detected DYCL -> infer total lanes from dividers + 1 (min 2 on two-way)
        obs_total_lanes = max(2, len(interior_dividers) + 1)

    # Hard geometric envelope cap: travel lanes cannot exceed physical curb width / MIN_TRAVEL_LANE_FT
    park_sides_obs = sum(1 for c in curb_edge_lines if c["role"] == "parking_lane")
    bike_sides_obs = sum(1 for c in curb_edge_lines if c["role"] == "bike_lane")
    edge_ft = park_sides_obs * PARKING_LANE_FT + bike_sides_obs * BIKE_LANE_FT
    max_phys_lanes = max(1 if one_way else 2, int(math.floor(max(12.0, w_curb - edge_ft) / MIN_TRAVEL_LANE_FT)))

    # Weighted fusion: Aerial Z20 (0.90) dominates when striping is actually observed;
    # curb-width + GIS prior (0.88/0.65) anchors unmarked/shadowed streets and enforces envelope!
    w_img = LANE_SOURCE_WEIGHTS["aerial_z20_roadframe_cv"]
    w_prior = 0.65
    has_aerial_striping = (dycl is not None) or (len(lane_lines) >= 1)
    prior_total = int(leg_prior["expected_through_lanes"]) + (1 if leg_prior["left_turn_pocket_prior"] else 0)

    if has_aerial_striping:
        fused_lanes = int(round((w_img * min(obs_total_lanes, max_phys_lanes) + w_prior * min(prior_total, max_phys_lanes)) / (w_img + w_prior)))
        fused_lanes = max(1 if one_way else 2, min(fused_lanes, max_phys_lanes))
    else:
        fused_lanes = max(1 if one_way else 2, min(prior_total, max_phys_lanes))

    est_lane_w_ft = round_half(max(MIN_TRAVEL_LANE_FT, min(MAX_TRAVEL_LANE_FT, (w_curb - edge_ft) / max(1, fused_lanes))))
    total_allocated_ft = round_half(fused_lanes * est_lane_w_ft + edge_ft)
    # Guarantee strict conservation inside curb envelope (<= w_curb + 3.5 ft)
    while total_allocated_ft > w_curb + 3.5 and fused_lanes > (1 if one_way else 2):
        fused_lanes -= 1
        est_lane_w_ft = round_half(max(MIN_TRAVEL_LANE_FT, min(MAX_TRAVEL_LANE_FT, (w_curb - edge_ft) / max(1, fused_lanes))))
        total_allocated_ft = round_half(fused_lanes * est_lane_w_ft + edge_ft)

    # Compute Prior vs. Image Reading agreement (0.0 .. 1.0)
    checks: list[float] = []
    if has_aerial_striping:
        lane_diff = abs(obs_total_lanes - prior_total)
        checks.append(1.0 if lane_diff == 0 else (0.75 if lane_diff == 1 else 0.40))
    if leg_prior["expected_dycl_weight"] >= 0.65:
        checks.append(1.0 if dycl is not None else 0.35)
    if leg_prior["expected_crosswalk_weight"] >= 0.70:
        checks.append(1.0 if has_cw else 0.35)
    if leg_prior["expected_stop_bar_weight"] >= 0.75:
        checks.append(1.0 if has_sb else 0.55)
    agreement = round(sum(checks) / len(checks), 2) if checks else 0.75

    notes: list[str] = []
    if has_aerial_striping and abs(obs_total_lanes - prior_total) <= 1:
        notes.append("aerial_confirms_lane_prior")
    elif not has_aerial_striping:
        notes.append("unmarked_or_occluded_using_curb_prior")
    if leg_prior["expected_crosswalk_weight"] >= 0.75 and not has_cw:
        notes.append("expected_crosswalk_not_visible_in_aerial")
    if leg_prior["expected_dycl_weight"] >= 0.75 and dycl is None and not one_way:
        notes.append("expected_dycl_faded_or_occluded")

    return {
        "leg_dir": leg_prior["leg_dir"],
        "leg_hdg_deg": leg_prior["leg_hdg_deg"],
        "street_name": leg_prior["street_name"],
        "street_class": leg_prior["street_class"],
        "approach_control": leg_prior["approach_control"],
        "curb_to_curb_ft": w_curb,
        "one_way": one_way,
        "divided_carriageway": leg_prior["divided_carriageway"],
        "expected_template": leg_prior["expected_template"],
        "aerial_observed_lanes": obs_total_lanes if has_aerial_striping else 0,
        "fused_lanes": fused_lanes,
        "est_lane_width_ft": est_lane_w_ft,
        "allocated_width_ft": total_allocated_ft,
        "has_dycl_observed": dycl is not None,
        "has_crosswalk_observed": has_cw,
        "has_stop_bar_observed": has_sb,
        "bike_lane_sides": bike_sides_obs or (1 if leg_prior["bike_lane_prior"] and one_way else (2 if leg_prior["bike_lane_prior"] else 0)),
        "parking_lane_sides": park_sides_obs or ((1 if leg_prior["parking_left_prior"] else 0) + (1 if leg_prior["parking_right_prior"] else 0)),
        "prior_vs_image_agreement": agreement,
        "field_notes": notes,
    }
