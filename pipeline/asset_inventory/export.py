"""Exporters for SDS Existing Conditions GeoJSON, BlockLab CAD Workspace Transfer v2, and ASCII DXF."""
from __future__ import annotations

from typing import Any

from ..mutcd_arrows import arrow_points
from .geo import wgs84_to_epsg2229
from .schema import SCHEMA_VERSION


def _mutcd_arrow_cad_contour(
    px: float,
    py: float,
    symbol_type: str,
    heading_deg: float,
) -> tuple[list[tuple[float, float]], dict[str, Any]]:
    """Return a closed CAD-space (Easting-right, Northing-up) MUTCD pavement arrow contour
    using verified Caltrans A24A / CA MUTCD 2026 Figure 3B-21(CA) source geometry only."""
    sym = str(symbol_type or "through").lower().replace("_", "-")
    if "through" in sym and "left" in sym:
        kind, length_ft = "through-left", 12.5
    elif "through" in sym and "right" in sym:
        kind, length_ft = "through-right", 12.5
    elif "left" in sym:
        kind, length_ft = "left", 9.5
    elif "right" in sym:
        kind, length_ft = "right", 9.5
    else:
        kind, length_ft = "through", 9.5
    pts_img, src = arrow_points(0.0, 0.0, kind=kind, length=length_ft, heading=float(heading_deg or 0.0))
    # Source catalog is image-space (X=East, Y=South); convert strictly to CAD (X=East, Y=North)
    cad_pts = [(round(px + dx, 4), round(py - dy, 4)) for dx, dy in pts_img]
    return cad_pts, src


def export_existing_conditions_geojson(
    assets: list[dict[str, Any]],
    *,
    corridor_title: str = "SDS Existing Conditions",
) -> dict[str, Any]:
    """Emit canonical sds.existing-conditions.v1 GeoJSON preserving raw observations & provenance."""
    features = []
    for a in assets:
        norm = a.get("normalized") or {}
        features.append({
            "type": "Feature",
            "id": a["id"],
            "geometry": a["geometry"],
            "properties": {
                "id": a["id"],
                "asset_type": a["asset_type"],
                "confidence": a["confidence"],
                "primary_source": a["primary_source"],
                "capture_date": a["capture_date"],
                "attributes": a["attributes"],
                "relationships": a["relationships"],
                "normalized": norm,
                "raw_observations": a["raw_observations"],
            },
        })
    return {
        "type": "FeatureCollection",
        "schema": SCHEMA_VERSION,
        "title": corridor_title,
        "crs": "EPSG:4326",
        "cad_crs": "EPSG:2229",
        "feature_count": len(features),
        "features": features,
    }


def _collect_lonlat_bounds(assets: list[dict[str, Any]]) -> list[float]:
    lons, lats = [], []

    def walk(coords: Any) -> None:
        if not isinstance(coords, list) or not coords:
            return
        if isinstance(coords[0], (int, float)):
            lons.append(float(coords[0]))
            lats.append(float(coords[1]))
        else:
            for item in coords:
                walk(item)

    for a in assets:
        walk(a["geometry"].get("coordinates"))
    if not lons:
        return [-118.25, 34.05, -118.24, 34.06]
    return [min(lons), min(lats), max(lons), max(lats)]


def export_blocklab_transfer(
    assets: list[dict[str, Any]],
    *,
    title: str = "SDS EXISTING CONDITIONS",
) -> dict[str, Any]:
    """Build a BlockLab CAD Workspace Transfer v2 payload in exact EPSG:2229 local US survey feet,
    preserving circular-arc curb return bulges, CAD layers, and catalog block IDs."""
    bounds = _collect_lonlat_bounds(assets)
    cx_ll = 0.5 * (bounds[0] + bounds[2])
    cy_ll = 0.5 * (bounds[1] + bounds[3])
    origin_e, origin_n = wgs84_to_epsg2229(cx_ll, cy_ll)

    def proj(coord: list[float]) -> list[float]:
        e, n = wgs84_to_epsg2229(coord[0], coord[1])
        return [round(e - origin_e, 2), round(n - origin_n, 2)]

    layers_map: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []

    def reg_layer(name: str, color: str, aci: int, linetype: str) -> None:
        if name not in layers_map:
            layers_map[name] = {"name": name, "color": color, "aci": aci, "linetype": linetype}

    for a in assets:
        norm = a.get("normalized") or {}
        layer = norm.get("cad_layer", "E-MAP-REF")
        color = norm.get("color", "#94A3B8")
        aci = int(norm.get("aci", 7))
        linetype = norm.get("linetype", "CONTINUOUS")
        reg_layer(layer, color, aci, linetype)

        meta = {
            "assetId": a["id"],
            "assetType": a["asset_type"],
            "standardRef": norm.get("standard_ref", ""),
            "catalogBlockId": norm.get("catalog_block_id"),
            "confidence": a["confidence"],
        }
        g = a["geometry"]
        gt = g["type"]

        if gt == "Point":
            attrs = a.get("attributes") or {}
            if a["asset_type"] == "pavement_marking" and attrs.get("symbol_type"):
                pt_loc = proj(g["coordinates"])
                contour, src = _mutcd_arrow_cad_contour(
                    pt_loc[0], pt_loc[1], str(attrs["symbol_type"]), float(attrs.get("bearing_deg") or 0.0)
                )
                meta_arr = dict(meta)
                meta_arr["mutcdArrowSource"] = src["id"]
                meta_arr["mutcdArrowSha256"] = src["source_contour_sha256"]
                items.append({
                    "kind": "polygon",
                    "layer": layer,
                    "color": color,
                    "aci": aci,
                    "linetype": "CONTINUOUS",
                    "closed": True,
                    "filled": True,
                    "pts": [[round(x, 2), round(y, 2)] for x, y in contour],
                    "bulges": [0.0] * len(contour),
                    "assetMeta": meta_arr,
                })
                continue
            lbl = attrs.get("mutcd_code") or norm.get("catalog_block_id") or a["asset_type"].upper()
            items.append({
                "kind": "point",
                "layer": layer,
                "color": color,
                "aci": aci,
                "pt": proj(g["coordinates"]),
                "label": str(lbl),
                "size": 2.2,
                "assetMeta": meta,
            })
        elif gt == "LineString" and len(g["coordinates"]) >= 2:
            pts = [proj(c) for c in g["coordinates"]]
            bulges = norm.get("bulges")
            if not isinstance(bulges, list) or len(bulges) != len(pts):
                bulges = [0.0] * len(pts)
            items.append({
                "kind": "polygon",
                "layer": layer,
                "color": color,
                "aci": aci,
                "linetype": linetype,
                "closed": False,
                "pts": pts,
                "bulges": bulges,
                "assetMeta": meta,
            })
        elif gt == "MultiLineString":
            for line in g["coordinates"]:
                if len(line) >= 2:
                    pts = [proj(c) for c in line]
                    items.append({
                        "kind": "polygon",
                        "layer": layer,
                        "color": color,
                        "aci": aci,
                        "linetype": linetype,
                        "closed": False,
                        "pts": pts,
                        "bulges": [0.0] * len(pts),
                        "assetMeta": meta,
                    })
        elif gt == "Polygon" and g["coordinates"] and len(g["coordinates"][0]) >= 4:
            ring = [proj(c) for c in g["coordinates"][0][:-1]]
            items.append({
                "kind": "polygon",
                "layer": layer,
                "color": color,
                "aci": aci,
                "linetype": linetype,
                "closed": True,
                "pts": ring,
                "bulges": [0.0] * len(ring),
                "assetMeta": meta,
            })
        elif gt == "MultiPolygon":
            for poly in g["coordinates"]:
                if poly and len(poly[0]) >= 4:
                    ring = [proj(c) for c in poly[0][:-1]]
                    items.append({
                        "kind": "polygon",
                        "layer": layer,
                        "color": color,
                        "aci": aci,
                        "linetype": linetype,
                        "closed": True,
                        "filled": a["asset_type"] == "crosswalk",
                        "pts": ring,
                        "bulges": [0.0] * len(ring),
                        "assetMeta": meta,
                    })

    return {
        "version": 2,
        "schema": SCHEMA_VERSION,
        "title": title,
        "centerLonLat": [round(cx_ll, 6), round(cy_ll, 6)],
        "boundsGeographic": [round(v, 6) for v in bounds],
        "crs": "EPSG:2229",
        "crsName": "NAD83 / California zone 5 (US survey feet)",
        "units": "us-survey-feet",
        "textStyle": "ROMANS",
        "textHeight": 3.25,
        "originProjected": [round(origin_e, 3), round(origin_n, 3)],
        "clippedToBounds": True,
        "source": "Street Design Studio — LADOT Standard Existing Conditions",
        "accuracyNote": (
            f"LADOT CAD layers (E-CURB, E-PL, E-STRP, E-SIGN, E-SIGEQ, E-SIGCIVIL) in CA State Plane Zone 5 feet "
            f"(origin {round(origin_e * 2) / 2:.1f}, {round(origin_n * 2) / 2:.1f}). Preliminary reference drawing — verify in the field before construction."
        ),
        "layers": list(layers_map.values()),
        "items": items,
    }


CAD_TEXT_STYLE = "ROMANS"
CAD_TEXT_HEIGHT = 3.25


def export_dxf(assets: list[dict[str, Any]], *, local_origin: bool = False) -> str:
    """Export normalized assets to a standards-compliant ASCII DXF (AC1015 / R2000) in EPSG:2229 US survey feet
    using LADOT CAD Standards layers, ACI colors, linetypes, true ARC / LWPOLYLINE bulge curves,
    and ROMANS (romans.shx) plan text at height 3.25 drawing units (rules/drafting.md)."""
    bounds = _collect_lonlat_bounds(assets)
    ox, oy = wgs84_to_epsg2229(0.5 * (bounds[0] + bounds[2]), 0.5 * (bounds[1] + bounds[3])) if local_origin else (0.0, 0.0)

    def xy(coord: list[float]) -> tuple[float, float]:
        e, n = wgs84_to_epsg2229(coord[0], coord[1])
        return (e - ox, n - oy)

    layer_defs: dict[str, int] = {"0": 7}
    for a in assets:
        norm = a.get("normalized") or {}
        lname = norm.get("cad_layer", "E-CURB")
        if lname not in layer_defs:
            layer_defs[lname] = int(norm.get("aci", 7))

    lines: list[str] = [
        "0", "SECTION", "2", "HEADER",
        "9", "$ACADVER", "1", "AC1015",
        "9", "$INSUNITS", "70", "2",  # 2 = US Survey Feet
        "9", "$TEXTSTYLE", "7", CAD_TEXT_STYLE,
        "9", "$TEXTSIZE", "40", f"{CAD_TEXT_HEIGHT:.4f}",
        "0", "ENDSEC",
        "0", "SECTION", "2", "TABLES",
        "0", "TABLE", "2", "STYLE", "70", "1",
        "0", "STYLE",
        "2", CAD_TEXT_STYLE,
        "70", "0",
        "40", "0.0",
        "41", "1.0",
        "50", "0.0",
        "71", "0",
        "42", f"{CAD_TEXT_HEIGHT:.4f}",
        "3", "romans.shx",
        "4", "",
        "0", "ENDTAB",
        "0", "TABLE", "2", "LAYER", "70", str(len(layer_defs)),
    ]
    for lname, aci in sorted(layer_defs.items()):
        lines.extend([
            "0", "LAYER", "2", lname, "70", "0", "62", str(aci), "6", "CONTINUOUS",
        ])
    lines.extend(["0", "ENDTAB", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"])

    def emit_text(layer: str, aci: int, px: float, py: float, text: str, height: float = CAD_TEXT_HEIGHT) -> None:
        lines.extend([
            "0", "TEXT",
            "8", layer,
            "62", str(aci),
            "7", CAD_TEXT_STYLE,
            "10", f"{px:.4f}",
            "20", f"{py:.4f}",
            "40", f"{height:.4f}",
            "1", text,
        ])

    def emit_arc(layer: str, aci: int, cx: float, cy: float, radius: float, start_deg: float, end_deg: float, linetype: str = "CONTINUOUS") -> None:
        lines.extend([
            "0", "ARC",
            "8", layer,
            "6", linetype,
            "62", str(aci),
            "10", f"{cx:.4f}",
            "20", f"{cy:.4f}",
            "40", f"{radius:.4f}",
            "50", f"{start_deg % 360.0:.4f}",
            "51", f"{end_deg % 360.0:.4f}",
        ])

    def emit_lwpoly(layer: str, aci: int, pts: list[tuple[float, float]], closed: bool, bulges: list[float] | None = None, linetype: str = "CONTINUOUS") -> None:
        lines.extend([
            "0", "LWPOLYLINE", "8", layer, "6", linetype, "62", str(aci),
            "90", str(len(pts)), "70", "1" if closed else "0",
        ])
        for idx, (px, py) in enumerate(pts):
            lines.extend(["10", f"{px:.4f}", "20", f"{py:.4f}"])
            if bulges and idx < len(bulges) and abs(bulges[idx]) > 1e-6:
                lines.extend(["42", f"{bulges[idx]:.6f}"])

    for a in assets:
        norm = a.get("normalized") or {}
        attrs = a.get("attributes") or {}
        layer = norm.get("cad_layer", "E-CURB")
        aci = int(norm.get("aci", 7))
        lt = str(norm.get("linetype") or "CONTINUOUS")
        g = a["geometry"]
        gt = g["type"]

        # True circular ARC entity for curb returns with fitted PC, PT, center, and radius_ft
        if (
            (norm.get("primitive") == "arc" or attrs.get("primitive") == "arc")
            and attrs.get("center_lon") is not None
            and attrs.get("center_lat") is not None
            and attrs.get("radius_ft") is not None
            and attrs.get("start_angle_deg") is not None
            and attrs.get("end_angle_deg") is not None
        ):
            cx_a, cy_a = xy([float(attrs["center_lon"]), float(attrs["center_lat"])])
            emit_arc(
                layer,
                aci,
                cx_a,
                cy_a,
                float(attrs["radius_ft"]),
                float(attrs["start_angle_deg"]),
                float(attrs["end_angle_deg"]),
                lt,
            )
            continue

        if gt == "Point":
            px, py = xy(g["coordinates"])
            at = a["asset_type"]
            if at == "mutcd_sign":
                code = str(attrs.get("mutcd_code") or "SIGN")
                var = str(attrs.get("variant") or "").strip()
                lbl = f"{code} ({var})" if var else code
                r_sym = 1.6
            elif at == "streetlight":
                lbl, r_sym = "SL", 1.4
            elif at == "fire_hydrant":
                lbl, r_sym = "FH", 1.5
            elif at == "traffic_signal_pole":
                c_lbl = str(attrs.get("corner") or "")
                lbl, r_sym = (f"SIG-{c_lbl}" if c_lbl else "SIG"), 2.0
            elif at == "curb_ramp":
                lbl, r_sym = str(attrs.get("observed_ramp_type") or attrs.get("ramp_family") or "RMP"), 1.3
            elif at == "pedestrian_signal_equipment":
                lbl, r_sym = "PED", 1.1
            elif at == "traffic_signal_head":
                lbl, r_sym = "SIG-HD", 1.2
            elif at == "traffic_signal_cabinet":
                lbl, r_sym = "CAB", 1.8
            elif at == "utility_pole":
                lbl, r_sym = "UP", 1.2
            elif at == "signpost":
                lbl, r_sym = "SP", 1.0
            elif at in ("street_tree", "park_tree"):
                lbl, r_sym = "TREE", 4.0
            elif at == "bus_stop":
                lbl, r_sym = str(attrs.get("label") or "BUS"), 1.6
            elif at == "bus_shelter":
                lbl, r_sym = "SHELTER", 2.2
            elif at == "bollard":
                lbl, r_sym = "BLD", 0.8
            elif at == "railroad_crossing":
                lbl, r_sym = str(attrs.get("label") or "RR"), 2.4
            elif at == "crossing_guard":
                lbl, r_sym = "XING GUARD", 1.8
            elif at == "bike_share":
                lbl, r_sym = "BIKE SHARE", 1.8
            elif at == "catch_basin":
                lbl, r_sym = "CB", 1.5
            elif at == "storm_manhole":
                lbl, r_sym = "SD-MH", 1.5
            elif at == "sewer_manhole":
                lbl, r_sym = "MH", 1.5
            elif at == "lane_dimension":
                lbl = str(attrs.get("label") or "")
                if lbl:
                    emit_text(layer, aci, px, py, lbl, CAD_TEXT_HEIGHT)
                continue
            elif at == "parcel_label":
                lbl = str(attrs.get("label") or attrs.get("lu") or "").strip().upper()
                if lbl:
                    emit_text(layer or "E-PARC-TEXT", aci, px, py, lbl, CAD_TEXT_HEIGHT)
                continue
            elif at == "parking_restriction_label":
                lbl = str(attrs.get("label") or "").strip().upper()
                if lbl:
                    emit_text(layer or "E-CURB-PKG-TEXT", aci, px, py, lbl, CAD_TEXT_HEIGHT)
                continue
            elif at == "pavement_marking" and attrs.get("symbol_type"):
                # Standing MUTCD rule: emit authentic verified Caltrans A24A / CA MUTCD Figure 3B-21(CA)
                # closed LWPOLYLINE contour (zero invented arrowheads, zero raw LINE entities).
                contour_xy, _src = _mutcd_arrow_cad_contour(
                    px, py, str(attrs["symbol_type"]), float(attrs.get("bearing_deg") or 0.0)
                )
                emit_lwpoly(layer, aci, contour_xy, True, None, "CONTINUOUS")
                continue
            else:
                lbl = str(attrs.get("mutcd_code") or norm.get("catalog_block_id") or at)
                r_sym = 1.5
            lines.extend([
                "0", "CIRCLE", "8", layer, "62", str(aci), "10", f"{px:.4f}", "20", f"{py:.4f}", "40", f"{r_sym:.4f}",
            ])
            emit_text(layer, aci, px + 2.2, py + 1.2, lbl, CAD_TEXT_HEIGHT)
        elif gt == "LineString" and len(g["coordinates"]) >= 2:
            pts = [xy(c) for c in g["coordinates"]]
            bulges = norm.get("bulges")
            if not bulges and attrs.get("bulge") is not None and len(pts) == 2:
                bulges = [float(attrs["bulge"]), 0.0]
            emit_lwpoly(layer, aci, pts, False, bulges, lt)
        elif gt == "MultiLineString":
            for seg in g["coordinates"]:
                if len(seg) >= 2:
                    emit_lwpoly(layer, aci, [xy(c) for c in seg], False, None, lt)
        elif gt == "Polygon" and g["coordinates"] and len(g["coordinates"][0]) >= 4:
            emit_lwpoly(layer, aci, [xy(c) for c in g["coordinates"][0][:-1]], True, None, lt)
        elif gt == "MultiPolygon":
            for poly in g["coordinates"]:
                if poly and len(poly[0]) >= 4:
                    emit_lwpoly(layer, aci, [xy(c) for c in poly[0][:-1]], True, None, lt)

    lines.extend(["0", "ENDSEC", "0", "EOF", ""])
    return "\n".join(lines)
