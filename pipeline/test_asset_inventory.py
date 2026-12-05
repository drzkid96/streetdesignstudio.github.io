"""Unit, geometric-accuracy, and Chromium BlockLab visual QA tests for pipeline.asset_inventory."""
from __future__ import annotations

import functools
import http.server
import json
import math
import os
import socketserver
import threading
import unittest
from pathlib import Path

from pipeline.asset_inventory import (
    ASSET_TAXONOMY,
    SCHEMA_VERSION,
    build_overpass_query,
    resolve_mutcd_sign,
)
from pipeline.asset_inventory.cli import run_pipeline
from pipeline.asset_inventory.geo import (
    dist_ft,
    epsg2229_to_wgs84,
    wgs84_to_epsg2229,
)

ROOT = Path(__file__).resolve().parent.parent
CHROME_PATH = "/usr/bin/google-chrome"
SHOT_DIR = Path(os.environ.get("SDS_ASSET_QA_SHOT_DIR", "")) if os.environ.get("SDS_ASSET_QA_SHOT_DIR") else None

# Real Los Angeles anchor (Downtown LA ~ 1st & Spring St) in EPSG:2229 US survey feet
ORIGIN_LON, ORIGIN_LAT = -118.2437, 34.0522
OX, OY = wgs84_to_epsg2229(ORIGIN_LON, ORIGIN_LAT)


def ft_to_ll(dx: float, dy: float) -> list[float]:
    lon, lat = epsg2229_to_wgs84(OX + dx, OY + dy)
    return [round(lon, 7), round(lat, 7)]


def build_realistic_la_intersection_bundle() -> dict:
    """Build a multi-source LA intersection covering all 16 priority asset types."""
    # Curved NE curb return: R = 20 ft centered at (40, 40), spanning west-to-north with ±0.10 ft jitter
    arc_coords = []
    for k in range(7):
        ang = math.radians(180.0 + k * 15.0)  # 180 deg (20,40) -> 270 deg (40,20)
        jitter = (0.08 if k % 2 == 0 else -0.08) if 0 < k < 6 else 0.0
        px = 40.0 + (20.0 + jitter) * math.cos(ang)
        py = 40.0 + (20.0 + jitter) * math.sin(ang)
        arc_coords.append(ft_to_ll(px, py))

    return {
        "municipal_gis": [
            {
                "asset_type": "curb",
                "source_name": "LA BOE Mapped Curbs",
                "capture_date": "2024-06-01",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [
                        # Straight eastbound south curb from x=-80..20 at y=-20 (with minor noise vertices)
                        {"id": "boe-curb-1", "type": "Feature", "properties": {},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-80, -20), ft_to_ll(-40, -19.95), ft_to_ll(0, -20.04), ft_to_ll(20, -20)]}},
                        # Curved NE curb return (R=20 ft)
                        {"id": "boe-curb-return-ne", "type": "Feature", "properties": {},
                         "geometry": {"type": "LineString", "coordinates": arc_coords}},
                    ],
                },
            },
            {
                "asset_type": "traffic_signal_pole",
                "source_name": "LADOT Signals",
                "capture_date": "2025-01-15",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [
                        {"id": "ladot-sig-1", "type": "Feature", "properties": {"pole_type": "Type 19"},
                         "geometry": {"type": "Point", "coordinates": ft_to_ll(24, 24)}},
                    ],
                },
            },
            {
                "asset_type": "curb_ramp",
                "source_name": "LA BOE Curb Ramp Inventory",
                "capture_date": "2024-09-10",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [
                        {"id": "boe-ramp-1", "type": "Feature", "properties": {"configuration": "perpendicular", "azimuth_deg": 225},
                         "geometry": {"type": "Point", "coordinates": ft_to_ll(22, 22)}},
                    ],
                },
            },
            {
                "asset_type": "sidewalk",
                "source_name": "NavigateLA Sidewalks",
                "capture_date": "2024-07-01",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [
                        {"id": "navla-sw-1", "type": "Feature", "properties": {"presence_state": "present", "width_ft": 10.0},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-80, -28), ft_to_ll(20, -28)]}},
                    ],
                },
            },
        ],
        "overpass_date": "2025-05-01",
        "overpass": {
            "elements": [
                # Duplicate signal near LADOT signal (4 ft away -> must deduplicate to LADOT authority!)
                {"type": "node", "id": 1001, "lon": ft_to_ll(27, 25)[0], "lat": ft_to_ll(27, 25)[1], "tags": {"highway": "traffic_signals"}},
                {"type": "node", "id": 1002, "lon": ft_to_ll(-55, -24)[0], "lat": ft_to_ll(-55, -24)[1], "tags": {"emergency": "fire_hydrant"}},
                {"type": "node", "id": 1003, "lon": ft_to_ll(-35, -23)[0], "lat": ft_to_ll(-35, -23)[1], "tags": {"highway": "street_lamp"}},
                {"type": "node", "id": 1004, "lon": ft_to_ll(-68, -24)[0], "lat": ft_to_ll(-68, -24)[1], "tags": {"power": "pole"}},
                # Confirmed absent sidewalk segment on north industrial alley
                {"type": "way", "id": 2001, "tags": {"highway": "service", "sidewalk": "no"},
                 "geometry": [{"lon": ft_to_ll(-80, 50)[0], "lat": ft_to_ll(-80, 50)[1]}, {"lon": ft_to_ll(-20, 50)[0], "lat": ft_to_ll(-20, 50)[1]}]},
            ],
        },
        "mapillary": {
            "type": "FeatureCollection",
            "features": [
                # Signpost + 2 signs mounted on the same post (R1-1 + R2-1 35 MPH)
                {"id": "mp-post-1", "type": "Feature", "properties": {"object_value": "object--support--traffic-sign-frame", "last_seen_at": "2025-04-01"},
                 "geometry": {"type": "Point", "coordinates": ft_to_ll(-15, -23)}},
                {"id": "mp-sign-1", "type": "Feature", "properties": {"object_value": "regulatory--stop--g1", "aligned_direction": 270, "last_seen_at": "2025-04-01"},
                 "geometry": {"type": "Point", "coordinates": ft_to_ll(-14, -22.5)}},
                {"id": "mp-sign-2", "type": "Feature", "properties": {"object_value": "regulatory--maximum-speed-limit-35--g1", "aligned_direction": 270, "last_seen_at": "2025-04-01"},
                 "geometry": {"type": "Point", "coordinates": ft_to_ll(-14.5, -23.5)}},
                # Ped signal head near LADOT pole
                {"id": "mp-ped-1", "type": "Feature", "properties": {"object_value": "object--traffic-light--pedestrians", "last_seen_at": "2025-04-01"},
                 "geometry": {"type": "Point", "coordinates": ft_to_ll(25, 22)}},
                # Signal cabinet near NE corner
                {"id": "mp-cab-1", "type": "Feature", "properties": {"object_value": "object--junction-box", "last_seen_at": "2025-04-01"},
                 "geometry": {"type": "Point", "coordinates": ft_to_ll(34, 30)}},
            ],
        },
        "cv_detections": [
            {
                "source_system": "aerial_cv",
                "model_name": "rt-detr+sam2",
                "capture_date": "2025-03-20",
                "geojson": {
                    "type": "FeatureCollection",
                    "features": [
                        # Faded solid bike-lane buffer line (2 collinear fragments separated by 8 ft wear gap -> MUST BRIDGE!)
                        {"id": "cv-solid-a", "type": "Feature",
                         "properties": {"asset_type": "pavement_marking", "pattern": "solid", "color": "white", "width_in": 6, "confidence": 0.78},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-80, -14), ft_to_ll(-44, -14.1)]}},
                        {"id": "cv-solid-b", "type": "Feature",
                         "properties": {"asset_type": "pavement_marking", "pattern": "solid", "color": "white", "width_in": 6, "confidence": 0.74},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-36, -14.0), ft_to_ll(5, -14.05)]}},
                        # Broken lane line (MUST REMAIN BROKEN, NEVER MADE SOLID!)
                        {"id": "cv-broken-1", "type": "Feature",
                         "properties": {"asset_type": "pavement_marking", "pattern": "broken", "color": "white", "confidence": 0.81},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-80, -8), ft_to_ll(5, -8)]}},
                        # Double-yellow centerline -> paired parallel lines
                        {"id": "cv-dy-1", "type": "Feature",
                         "properties": {"asset_type": "pavement_marking", "pattern": "double_yellow", "color": "yellow", "confidence": 0.88},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-80, 0), ft_to_ll(5, 0)]}},
                        # Pavement left-turn arrow -> official Caltrans CT-A24A-TYPE-IV-L block
                        {"id": "cv-arr-1", "type": "Feature",
                         "properties": {"asset_type": "pavement_marking", "symbol_type": "left_turn_arrow", "confidence": 0.86},
                         "geometry": {"type": "Point", "coordinates": ft_to_ll(-20, -4)}},
                        # Continental crosswalk across eastbound leg
                        {"id": "cv-xw-1", "type": "Feature",
                         "properties": {"asset_type": "crosswalk", "configuration": "continental", "width_ft": 10.0, "confidence": 0.91},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(12, -19), ft_to_ll(12, 19)]}},
                        # Mast arm near LADOT signal pole (base 2 ft off -> MUST SNAP TO POLE!)
                        {"id": "cv-arm-1", "type": "Feature",
                         "properties": {"asset_type": "mast_arm", "confidence": 0.84},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(25.5, 23.0), ft_to_ll(24.0, -6.0)]}},
                        # Signal head near mast arm -> MUST SNAP TO MAST ARM!
                        {"id": "cv-head-1", "type": "Feature",
                         "properties": {"asset_type": "traffic_signal_head", "configuration": "ryg_arrows", "confidence": 0.85},
                         "geometry": {"type": "Point", "coordinates": ft_to_ll(26.0, 6.0)}},
                        # Ped push-button near signal pole
                        {"id": "cv-pb-1", "type": "Feature",
                         "properties": {"asset_type": "pedestrian_signal_equipment", "equipment_type": "push_button", "confidence": 0.79},
                         "geometry": {"type": "Point", "coordinates": ft_to_ll(23.5, 25.0)}},
                        # Red curb zone slightly offset from south curb -> MUST SNAP TO PARENT CURB!
                        {"id": "cv-redcurb-1", "type": "Feature",
                         "properties": {"asset_type": "curb_color", "curb_color": "red", "confidence": 0.82},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-12, -18.5), ft_to_ll(18, -18.2)]}},
                        # Occluded sidewalk observation (MUST REMAIN occluded_unknown, NOT confirmed_absent!)
                        {"id": "cv-sw-occ", "type": "Feature",
                         "properties": {"asset_type": "sidewalk", "presence_state": "occluded_unknown", "confidence": 0.40},
                         "geometry": {"type": "LineString", "coordinates": [ft_to_ll(30, 50), ft_to_ll(80, 50)]}},
                    ],
                },
            }
        ],
    }


class AssetInventoryTests(unittest.TestCase):
    def test_epsg2229_projection_matches_proj_and_roundtrips(self):
        # Independent PROJ 9.6.0 check from test_map_cad_geometry.mjs
        e, n = wgs84_to_epsg2229(-118.25, 34.05)
        self.assertAlmostEqual(e, 6485936.669755765, places=4)
        self.assertAlmostEqual(n, 1840672.3178556412, places=4)
        lon, lat = epsg2229_to_wgs84(e, n)
        self.assertAlmostEqual(lon, -118.25, places=8)
        self.assertAlmostEqual(lat, 34.05, places=8)

    def test_taxonomy_has_exact_16_priority_asset_types_and_overpass_builder(self):
        self.assertEqual(len(ASSET_TAXONOMY), 16)
        ql = build_overpass_query((-118.26, 34.04, -118.24, 34.06))
        self.assertIn("traffic_signals", ql)
        self.assertIn("fire_hydrant", ql)
        self.assertIn("sidewalk", ql)
        self.assertEqual(resolve_mutcd_sign("R2-1")["code"], "R2-1")

    def test_full_la_intersection_reconciliation_normalization_and_dxf(self):
        bundle = build_realistic_la_intersection_bundle()
        res = run_pipeline(bundle, title="1st & Spring Existing Conditions")
        assets = res["assets"]
        by_type = {}
        for a in assets:
            by_type.setdefault(a["asset_type"], []).append(a)

        # 1. All 16 priority asset types present!
        self.assertEqual(set(by_type.keys()), set(ASSET_TAXONOMY.keys()))

        # 2. LADOT + OSM duplicate signal poles deduplicated to 1 LADOT-anchored pole with 2 raw observations
        self.assertEqual(len(by_type["traffic_signal_pole"]), 1)
        pole = by_type["traffic_signal_pole"][0]
        self.assertEqual(pole["primary_source"], "LADOT Signals")
        self.assertEqual(len(pole["raw_observations"]), 2)
        self.assertEqual(len(pole["relationships"]["mast_arm_ids"]), 1)

        # 3. Two distinct MUTCD signs (R1-1 and R2-1 35 MPH) attached to same signpost (not collapsed!)
        self.assertEqual(len(by_type["mutcd_sign"]), 2)
        codes = {s["attributes"]["mutcd_code"] for s in by_type["mutcd_sign"]}
        self.assertEqual(codes, {"R1-1", "R2-1"})
        sp = by_type["signpost"][0]
        self.assertEqual(len(sp["relationships"]["panel_ids"]), 2)

        # 4. Mast arm snapped strictly to supporting pole; signal head snapped strictly to mast arm
        arm = by_type["mast_arm"][0]
        self.assertEqual(arm["relationships"]["supporting_pole_id"], pole["id"])
        arm_base = wgs84_to_epsg2229(*arm["geometry"]["coordinates"][0])
        self.assertLess(dist_ft(arm_base, tuple(pole["centroid_xy_ft"])), 0.1)
        head = by_type["traffic_signal_head"][0]
        self.assertEqual(head["relationships"]["mast_arm_id"], arm["id"])
        self.assertEqual(head["normalized"]["catalog_block_id"], "SG-VEHICLE-HEAD-RYG-ARROWS-DYN")

        # 5. Faded solid marking bridged across 8-ft wear gap; broken lane line stays broken!
        markings = by_type["pavement_marking"]
        bridged = [m for m in markings if "faded_solid_bridged" in m["normalized"]["actions"]]
        self.assertEqual(len(bridged), 1)
        self.assertEqual(len(bridged[0]["raw_observations"]), 2)
        broken = [m for m in markings if "broken_pattern_regularized" in m["normalized"]["actions"]]
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0]["geometry"]["type"], "MultiLineString")
        self.assertGreaterEqual(len(broken[0]["geometry"]["coordinates"]), 3)

        # 6. Double-yellow paired 4-in lines spaced ~0.333 ft apart
        dy = [m for m in markings if "double_yellow_paired" in m["normalized"]["actions"]][0]
        self.assertEqual(dy["geometry"]["type"], "MultiLineString")
        self.assertEqual(len(dy["geometry"]["coordinates"]), 2)
        p_left = wgs84_to_epsg2229(*dy["geometry"]["coordinates"][0][0])
        p_right = wgs84_to_epsg2229(*dy["geometry"]["coordinates"][1][0])
        self.assertAlmostEqual(dist_ft(p_left, p_right), 0.334, delta=0.04)

        # 7. Pavement arrow bound to verified Caltrans CT-A24A-TYPE-IV-L block
        arr = [m for m in markings if m["attributes"].get("symbol_type") == "left_turn_arrow"][0]
        self.assertEqual(arr["normalized"]["catalog_block_id"], "CT-A24A-TYPE-IV-L")

        # 8. Continental crosswalk regularized to clean 24-in bars
        xw = by_type["crosswalk"][0]
        self.assertEqual(xw["geometry"]["type"], "MultiPolygon")
        self.assertGreaterEqual(xw["normalized"]["bar_count"], 6)

        # 9. Curved NE curb return fitted to circular arc (R = 20.0 ft rounded to 0.5 ft) with AutoCAD bulge
        arc_curbs = [c for c in by_type["curb"] if c["normalized"].get("curb_return_arc")]
        self.assertEqual(len(arc_curbs), 1)
        arc = arc_curbs[0]["normalized"]["curb_return_arc"]
        self.assertEqual(arc["radius_ft"], 20.0)
        self.assertEqual((arc["radius_ft"] * 2.0) % 1.0, 0.0)
        self.assertGreater(abs(arc["bulge"]), 0.3)

        # 9b. Curb ramp reaches the curb line cleanly in standard LADOT radiating ramp geometry
        ramp = by_type["curb_ramp"][0]
        self.assertEqual(ramp["geometry"]["type"], "MultiLineString")
        self.assertTrue(ramp["attributes"]["reaches_curb_line"])
        self.assertEqual(ramp["attributes"]["curb_gap_ft"], 0.0)
        self.assertEqual(ramp["normalized"]["cad_layer"], "E-CURB")
        self.assertEqual(ramp["normalized"]["aci"], 7)

        # 10. Red curb snapped onto parent south curb on LADOT E-CURB (Red ACI 1)
        rc = by_type["curb_color"][0]
        self.assertIn("parent_curb_id", rc["relationships"])
        self.assertIn("snapped_to_parent_curb", rc["normalized"]["actions"])
        self.assertEqual(rc["normalized"]["cad_layer"], "E-CURB")
        self.assertEqual(rc["normalized"]["aci"], 1)

        # 11. Sidewalk states strictly distinguished on LADOT E-PL / E-PL-ABSENT / E-PL-OCCLUDED
        sw_states = {s["attributes"]["presence_state"] for s in by_type["sidewalk"]}
        self.assertEqual(sw_states, {"present", "confirmed_absent", "occluded_unknown"})
        sw_layers = {s["normalized"]["cad_layer"] for s in by_type["sidewalk"]}
        self.assertEqual(sw_layers, {"E-PL", "E-PL-ABSENT", "E-PL-OCCLUDED"})

        # 12. GeoJSON & DXF & BlockLab outputs valid with LADOT CAD layers
        self.assertEqual(res["geojson"]["schema"], SCHEMA_VERSION)
        self.assertIn("AC1015", res["dxf"])
        self.assertIn("LWPOLYLINE", res["dxf"])
        self.assertIn("\n42\n", res["dxf"])  # circular-arc bulge present in DXF!
        self.assertEqual(res["blocklab"]["crs"], "EPSG:2229")

    def test_ladot_topology_back_of_sidewalk_driveways_and_striping_rules(self):
        from pipeline.asset_inventory.poc_la_corridor import build_la_corridor_source_bundle
        res = run_pipeline(build_la_corridor_source_bundle(), title="1st & Spring LADOT Rules Check")
        assets = res["assets"]
        # Back-of-sidewalk corners closed & stitched continuously behind curb returns (zero curb crossings)
        sw_closed = [a for a in assets if a["asset_type"] == "sidewalk" and "back_of_sidewalk_corner_closed" in a["normalized"]["actions"]]
        self.assertGreaterEqual(len(sw_closed), 2)
        from pipeline.asset_inventory.topology_audit import audit_geojson
        audit_rep = audit_geojson(res["geojson"], label="1st-and-spring-ladot")
        self.assertTrue(audit_rep["passed"], f"Topology violations on 1st & Spring: {audit_rep['violations']}")
        # Driveways rebuilt straight at 90 deg from curb to back of sidewalk with 0.5 ft rounded widths
        dwys = [a for a in assets if a["asset_type"] == "curb" and a["attributes"].get("subtype") == "driveway"]
        self.assertEqual(len(dwys), 3)
        for d in dwys:
            self.assertEqual(d["normalized"]["angle_curb_deg"], 90.0)
            self.assertEqual(d["normalized"]["cad_layer"], "E-CURB")
            self.assertEqual(d["normalized"]["aci"], 7)
            self.assertEqual((d["normalized"]["width_ft"] * 2.0) % 1.0, 0.0)
            self.assertEqual(d["geometry"]["type"], "MultiLineString")
            self.assertEqual(len(d["geometry"]["coordinates"]), 4)
        # Stop bars closed with zero gaps; DYCL terminated cleanly with zero overshoots
        stop_bars = [a for a in assets if a["asset_type"] == "pavement_marking" and a["attributes"].get("pattern") == "stop_bar"]
        self.assertEqual(len(stop_bars), 4)
        for sb in stop_bars:
            self.assertEqual(sb["geometry"]["type"], "LineString")
        dycls = [a for a in assets if a["asset_type"] == "pavement_marking" and a["attributes"].get("pattern") == "double_yellow"]
        self.assertEqual(len(dycls), 4)
        # Verify west DYCL was trimmed at stop bar (x = -47) and did NOT overshoot to -44
        west_dy = min(dycls, key=lambda a: a["centroid_xy_ft"][0])
        xs = [wgs84_to_epsg2229(c[0], c[1])[0] - wgs84_to_epsg2229(-118.2437, 34.0522)[0] for line in west_dy["geometry"]["coordinates"] for c in line]
        self.assertLessEqual(max(xs), -46.7)
        # Verify all fitted curb return radii are rounded to 0.5 or 0.0 ft
        for c in assets:
            arc = c["normalized"].get("curb_return_arc")
            if arc:
                self.assertEqual((arc["radius_ft"] * 2.0) % 1.0, 0.0)

    def test_normalized_intersection_renders_in_blocklab_cad_workspace(self):
        from playwright.sync_api import sync_playwright

        res = run_pipeline(build_realistic_la_intersection_bundle(), title="LA 1ST & SPRING EXISTING CONDITIONS")
        payload_json = json.dumps(res["blocklab"])

        class H(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

        socketserver.TCPServer.allow_reuse_address = True
        httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(H, directory=str(ROOT / "public")))
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        errors: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=CHROME_PATH if Path(CHROME_PATH).is_file() else None,
                    headless=True,
                    args=["--no-sandbox"],
                )
                try:
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/blocklab/", wait_until="domcontentloaded")
                    page.evaluate("(raw) => localStorage.setItem('sds_map_to_cad_transfer_v1', raw)", payload_json)
                    page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/blocklab/#workspace&import=map", wait_until="networkidle")
                    page.wait_for_timeout(500)

                    info = page.evaluate("""() => ({
                      count: ws.items.length,
                      hasArcBulge: ws.items.some(it => it.kind === 'polygon' && Array.isArray(it.bulges) && it.bulges.some(b => Math.abs(b) > 0.2)),
                      hasFilledCrosswalk: ws.items.some(it => it.layer === 'E-STRP' && it.filled === true),
                      layers: ws.layers.map(l => l.name),
                      crs: ws.mapAttribution?.crs
                    })""")
                    self.assertGreaterEqual(info["count"], 20)
                    self.assertTrue(info["hasArcBulge"], f"Curb return arc bulge lost on import: {info}")
                    self.assertTrue(info["hasFilledCrosswalk"], f"Filled crosswalk bars lost on import: {info}")
                    self.assertEqual(info["crs"], "EPSG:2229")
                    for lyr in ("E-CURB", "E-PL", "E-STRP", "E-SIGN", "E-SIGEQ", "E-SIGCIVIL"):
                        self.assertIn(lyr, info["layers"])
                    self.assertEqual(errors, [], f"BlockLab pageerrors: {errors}")

                    if SHOT_DIR:
                        SHOT_DIR.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(SHOT_DIR / "asset_normalized_blocklab.png"))
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_mapillary_sign_and_point_taxonomy_mapping(self):
        from pipeline.asset_inventory.mapillary_cv import MAPILLARY_POINT_MAP, map_sign_value

        self.assertEqual(map_sign_value("regulatory--stop--g1"), ("R1-1", None))
        self.assertEqual(map_sign_value("regulatory--maximum-speed-limit-35--g2"), ("R2-1", "35 MPH"))
        self.assertEqual(map_sign_value("regulatory--bicycles-only--g2"), ("R3-17", None))
        self.assertEqual(map_sign_value("warning--pedestrians-crossing--g4"), ("W11-2", None))
        mapped_types = {v[0] for v in MAPILLARY_POINT_MAP.values()}
        for req in (
            "fire_hydrant",
            "streetlight",
            "utility_pole",
            "traffic_signal_cabinet",
            "traffic_signal_head",
            "pedestrian_signal_equipment",
            "signpost",
            "pavement_marking",
            "crosswalk",
        ):
            self.assertIn(req, mapped_types)

    def test_topology_audit_zero_violations_on_synthetic_and_edge_cases(self):
        from pipeline.asset_inventory.topology_audit import audit_geojson

        bundle = build_realistic_la_intersection_bundle()
        res = run_pipeline(bundle, title="Topology Gate Check")
        rep = audit_geojson(res["geojson"], label="synthetic-la-intersection")
        self.assertTrue(rep["passed"], f"Topology violations found: {rep['violations']}")
        self.assertEqual(rep["invariants_total"], 28)
        for k, v in rep["violations"].items():
            self.assertEqual(v, 0, f"Invariant {k} failed with {v} violations")

    def test_inspector_crosswalk_ramps_parkway_and_signal_rules(self):
        from pipeline.asset_inventory.topology_audit import audit_geojson

        # 64-ft street (-32..32 curbs, sidewalks -42..42) spanning x = -140..140
        bundle = {
            "municipal_gis": [
                {
                    "asset_type": "curb",
                    "source_name": "LA BOE Mapped Curbs",
                    "capture_date": "2025-01-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            {"id": "curb-n", "type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-140, 32), ft_to_ll(140, 32)]}},
                            {"id": "curb-s", "type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-140, -32), ft_to_ll(140, -32)]}},
                            {"id": "dwy-s1", "type": "Feature", "properties": {"subtype": "driveway", "width_ft": 14.0}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-55, -32), ft_to_ll(-41, -32)]}},
                        ],
                    },
                },
                {
                    "asset_type": "sidewalk",
                    "source_name": "LA BOE Sidewalks",
                    "capture_date": "2025-01-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            {"id": "sw-n", "type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-140, 42), ft_to_ll(140, 42)]}},
                            {"id": "sw-s", "type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-140, -42), ft_to_ll(140, -42)]}},
                        ],
                    },
                },
                {
                    "asset_type": "curb_ramp",
                    "source_name": "NavigateLA Curb Ramps",
                    "capture_date": "2025-01-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            {"id": "ramp-x0-n", "type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": ft_to_ll(-2, 32)}},
                            {"id": "ramp-x0-s", "type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": ft_to_ll(1, -32)}},
                            {"id": "ramp-x60-n", "type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": ft_to_ll(60, 32)}},
                            # Overlapping driveway apron at (-48, -32) -> must shift clear of driveway
                            {"id": "ramp-dwy-conflict", "type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": ft_to_ll(-48, -32)}},
                        ],
                    },
                },
                {
                    "asset_type": "traffic_signal_pole",
                    "source_name": "LADOT Signals",
                    "capture_date": "2025-01-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            {"id": "sig-0", "type": "Feature", "properties": {"intersection": "Main & Test"}, "geometry": {"type": "Point", "coordinates": ft_to_ll(0, 0)}},
                        ],
                    },
                },
            ],
            "cv_detections": [
                {
                    "source_system": "aerial_cv",
                    "model_name": "opencv_z20",
                    "capture_date": "2025-05-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            {"id": "cw-2ramps", "type": "Feature", "properties": {"asset_type": "crosswalk", "style": "continental", "confidence": 0.9}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(-1, -30), ft_to_ll(-1, 30)]}},
                            {"id": "cw-1ramp", "type": "Feature", "properties": {"asset_type": "crosswalk", "style": "transverse", "confidence": 0.88}, "geometry": {"type": "LineString", "coordinates": [ft_to_ll(60, -30), ft_to_ll(60, 30)]}},
                        ],
                    },
                },
                {
                    "source_system": "street_level_cv",
                    "model_name": "mapillary_3d_cv",
                    "capture_date": "2025-05-01",
                    "geojson": {
                        "type": "FeatureCollection",
                        "features": [
                            # Unverified 0-ramp phantom crosswalk -> must be dropped
                            {"id": "cw-mly-phantom", "type": "Feature", "properties": {"asset_type": "crosswalk", "confidence": 0.8}, "geometry": {"type": "Point", "coordinates": ft_to_ll(-105, 0)}},
                            {"id": "hyd-lane", "type": "Feature", "properties": {"asset_type": "fire_hydrant", "confidence": 0.85}, "geometry": {"type": "Point", "coordinates": ft_to_ll(20, -22)}},
                            {"id": "hyd-dwy", "type": "Feature", "properties": {"asset_type": "fire_hydrant", "confidence": 0.85}, "geometry": {"type": "Point", "coordinates": ft_to_ll(-48, -24)}},
                            # Deep inside 64-ft street center (dc=32 ft > 26 ft) -> dropped
                            {"id": "up-mid-road", "type": "Feature", "properties": {"asset_type": "utility_pole", "confidence": 0.82}, "geometry": {"type": "Point", "coordinates": ft_to_ll(28, 0)}},
                            # Orphan midblock > 85 ft from signal pole -> dropped
                            {"id": "cab-orphan", "type": "Feature", "properties": {"asset_type": "traffic_signal_cabinet", "confidence": 0.84}, "geometry": {"type": "Point", "coordinates": ft_to_ll(125, -34)}},
                            # Orphan head > 95 ft from signal pole -> dropped
                            {"id": "head-orphan", "type": "Feature", "properties": {"asset_type": "traffic_signal_head", "confidence": 0.86}, "geometry": {"type": "Point", "coordinates": ft_to_ll(125, -10)}},
                            # Off-road on north sidewalk -> dropped
                            {"id": "arr-offroad", "type": "Feature", "properties": {"asset_type": "pavement_marking", "symbol_type": "left_turn_arrow", "confidence": 0.85}, "geometry": {"type": "Point", "coordinates": ft_to_ll(10, 37)}},
                            # Stacked CV arrows within 4 ft -> keep compound through_left_arrow only
                            {"id": "arr-stack-straight", "type": "Feature", "properties": {"asset_type": "pavement_marking", "symbol_type": "through_arrow", "confidence": 0.85}, "geometry": {"type": "Point", "coordinates": ft_to_ll(24, -18)}},
                            {"id": "arr-stack-combo", "type": "Feature", "properties": {"asset_type": "pavement_marking", "symbol_type": "through_left_arrow", "confidence": 0.85}, "geometry": {"type": "Point", "coordinates": ft_to_ll(28, -18)}},
                        ],
                    },
                },
            ],
        }
        res = run_pipeline(bundle, title="Inspector Rules Check")
        rep = audit_geojson(res["geojson"], label="inspector-unit-test")
        self.assertEqual(rep["invariants_total"], 28)
        self.assertTrue(rep["passed"], f"Inspector audit failed: {rep['violations']}")

        by_id = {a["id"]: a for a in res["assets"]}
        # Crosswalks: phantom dropped, 2 remain (1 both_ends, 1 missing_one_end), ramps back-linked
        cws = [a for a in res["assets"] if a["asset_type"] == "crosswalk"]
        self.assertEqual(len(cws), 2)
        cw_flags = {c["attributes"].get("ramp_status"): c for c in cws}
        self.assertIn("both_ends", cw_flags)
        self.assertIn("missing_one_end", cw_flags)
        self.assertEqual(cw_flags["missing_one_end"]["attributes"].get("inspector_flag"), "ADA_MISSING_RAMP_ONE_END")
        linked_ramps = [r for r in res["assets"] if r["asset_type"] == "curb_ramp" and r.get("relationships", {}).get("crosswalk_id")]
        self.assertEqual(len(linked_ramps), 3)

        # Hydrants snapped off lanes and cleared from driveway apron
        hyds = [a for a in res["assets"] if a["asset_type"] == "fire_hydrant"]
        self.assertEqual(len(hyds), 2)
        self.assertTrue(all("snapped_from_roadway_to_parkway" in a["normalized"]["actions"] for a in hyds))
        self.assertEqual(rep["inspector_findings"]["curb_ramps_cleared_from_driveways"], 1)

        # Midblock utility pole, orphan cabinet/head, and off-road/stacked arrows eliminated
        self.assertEqual(len([a for a in res["assets"] if a["asset_type"] == "utility_pole"]), 0)
        self.assertEqual(len([a for a in res["assets"] if a["asset_type"] == "traffic_signal_cabinet"]), 0)
        self.assertEqual(len([a for a in res["assets"] if a["asset_type"] == "traffic_signal_head"]), 0)
        syms = [a for a in res["assets"] if a["asset_type"] == "pavement_marking" and a["attributes"].get("symbol_type")]
        self.assertEqual(len(syms), 1)
        self.assertEqual(syms[0]["attributes"]["symbol_type"], "through_left_arrow")

    def test_roadframe_aerial_cv_and_yellow_school_crosswalk(self) -> None:
        import math
        import numpy as np
        from pipeline.asset_inventory.aerial_cv import analyze_rectified_leg, extract_intersection_legs
        from pipeline.asset_inventory.normalize import _normalize_crosswalk

        # 1. Verify midblock leg capping against neighbor intersection
        cl_segs = [((0.0, 0.0), (0.0, 260.0)), ((-100.0, 0.0), (100.0, 0.0))]
        curb_segs = [((-24.0, 30.0), (-24.0, 200.0)), ((24.0, 30.0), (24.0, 200.0))]
        legs = extract_intersection_legs(0.0, 0.0, cl_segs, curb_segs, neighbor_intersections_xy=[(0.0, 220.0)])
        north_legs = [lg for lg in legs if abs(lg["hdg"] - 0.0) <= 15.0 or abs(lg["hdg"] - 360.0) <= 15.0]
        self.assertEqual(len(north_legs), 1)
        self.assertLessEqual(north_legs[0]["s_max_ft"], 108.0)

        # 2. Build a synthetic rectified metric Road-Frame strip (3 px/ft, s=10..170 ft, n=-36..+36 ft)
        ppf = 3.0
        s_min, s_max, n_half = 10.0, 170.0, 36.0
        h_s = int(round((s_max - s_min) * ppf))
        w_n = int(round(2.0 * n_half * ppf))
        s_vals = s_min + (np.arange(h_s, dtype=np.float64) + 0.5) / ppf
        n_vals = -n_half + (np.arange(w_n, dtype=np.float64) + 0.5) / ppf
        strip = np.full((h_s, w_n, 3), (88, 90, 92), dtype=np.uint8)  # dark asphalt BGR

        def _paint_rect(s0: float, s1: float, n0: float, n1: float, bgr: tuple[int, int, int]) -> None:
            r0 = max(0, int(round((s0 - s_min) * ppf)))
            r1 = min(h_s, int(round((s1 - s_min) * ppf)))
            c0 = max(0, int(round((n0 + n_half) * ppf)))
            c1 = min(w_n, int(round((n1 + n_half) * ppf)))
            if r1 > r0 and c1 > c0:
                strip[r0:r1, c0:c1] = bgr

        # Paint a -14 deg skewed YELLOW school continental crosswalk around s=44 ft (bars every 5 ft)
        slope = math.tan(math.radians(-14.0))
        yellow_bgr = (95, 198, 228)  # realistic slightly-desaturated Esri school yellow
        white_bgr = (225, 228, 230)
        for n_bar in np.arange(-20.0, 21.0, 5.0):
            s_c = 44.0 + n_bar * slope
            _paint_rect(s_c - 5.0, s_c + 5.0, n_bar - 1.0, n_bar + 1.0, white_bgr if False else yellow_bgr)

        # Paint a skewed white stop bar 8 ft behind crosswalk back edge on approaching half (n=-22..-1.5)
        for n_col in np.arange(-21.5, -1.5, 0.4):
            s_sb = 57.0 + n_col * slope
            _paint_rect(s_sb - 0.6, s_sb + 0.6, n_col - 0.25, n_col + 0.25, white_bgr)

        # Paint double-yellow centerline at n=0 (s=75..162 ft)
        _paint_rect(75.0, 162.0, -0.55, -0.15, yellow_bgr)
        _paint_rect(75.0, 162.0, 0.15, 0.55, yellow_bgr)

        # Paint dashed white lane line at n=-11.5 ft (7 ft dash / 17 ft gap) & solid white lane at n=+12 ft
        for s_dash in (78.0, 102.0, 126.0, 150.0):
            _paint_rect(s_dash, s_dash + 7.5, -11.75, -11.25, white_bgr)
        _paint_rect(76.0, 162.0, 11.75, 12.25, white_bgr)

        # Park a large bright white SUV (6 ft x 16 ft) at n=+6 ft, s=110..126 ft (must NOT emit a false lane line!)
        _paint_rect(110.0, 126.0, 3.0, 9.0, (240, 240, 242))

        leg = {"hdg": 0.0, "ux": 0.0, "uy": 1.0, "rx": 1.0, "ry": 0.0, "ox": 0.0, "oy": 0.0, "half_w": 24.0, "n_left": -24.0, "n_right": 24.0}
        road_mask = (np.abs(n_vals)[None, :] <= 22.8) & np.ones((h_s, w_n), dtype=bool)
        wdata = {
            "strip": strip,
            "road_mask": road_mask,
            "s_vals": s_vals,
            "n_vals": n_vals,
            "n_left": np.full(h_s, -24.0),
            "n_right": np.full(h_s, 24.0),
            "s_min": s_min,
            "s_max": s_max,
            "n_half": n_half,
            "px_per_ft": ppf,
        }
        det = analyze_rectified_leg(leg, wdata, cross_half_w=24.0)
        self.assertIsNotNone(det["crosswalk"])
        self.assertEqual(det["crosswalk"]["configuration"], "continental")
        self.assertEqual(det["crosswalk"]["color"], "yellow")
        self.assertLessEqual(abs(det["crosswalk"]["skew_deg"] - (-14.0)), 7.0)
        self.assertIsNotNone(det["stop_bar"], "Skewed stop bar must be detected")
        self.assertIsNotNone(det["dycl"], "Double-yellow centerline must be detected")
        self.assertLess(abs(det["dycl"]["n_ft"]), 2.0)
        pats = {ln["pattern"] for ln in det["lane_lines"]}
        self.assertIn("broken", pats)
        self.assertIn("solid", pats)
        # Ensure the white SUV at n=+6 ft did NOT create a bogus lane line near n=6
        self.assertFalse(any(abs(ln["n_ft"] - 6.0) <= 2.5 for ln in det["lane_lines"]), f"SUV false lane line: {det['lane_lines']}")

        # 3. Verify 2-line transverse crosswalk detection
        strip_t = np.full((h_s, w_n, 3), (88, 90, 92), dtype=np.uint8)
        strip_t[int((38.0 - s_min) * ppf) : int((39.2 - s_min) * ppf), int((-21.0 + n_half) * ppf) : int((21.0 + n_half) * ppf)] = white_bgr
        strip_t[int((48.0 - s_min) * ppf) : int((49.2 - s_min) * ppf), int((-21.0 + n_half) * ppf) : int((21.0 + n_half) * ppf)] = white_bgr
        det_t = analyze_rectified_leg(leg, dict(wdata, strip=strip_t), cross_half_w=24.0)
        self.assertIsNotNone(det_t["crosswalk"])
        self.assertEqual(det_t["crosswalk"]["configuration"], "transverse")
        self.assertEqual(det_t["crosswalk"]["color"], "white")

        # 4. Verify yellow school crosswalk normalization preserves ACI 2 (#FACC15) & bar_bearing_deg
        asset = {
            "id": "cw-school-test",
            "asset_type": "crosswalk",
            "geometry": {"type": "LineString", "coordinates": [[-118.2100, 34.0450], [-118.2098, 34.0450]]},
            "centroid_xy_ft": [6498000.0, 1838900.0],
            "attributes": {"configuration": "continental", "color": "yellow", "width_ft": 10.0, "bar_bearing_deg": 15.0},
            "_norm_notes": ["crosswalk_clipped_between_curbs"],
        }
        _normalize_crosswalk(asset)
        self.assertEqual(asset["normalized"]["color"], "#FACC15")
        self.assertEqual(asset["normalized"]["aci"], 2)
        self.assertEqual(asset["normalized"]["paint_color"], "yellow")
        self.assertIn("crosswalk_clipped_between_curbs", asset["normalized"]["actions"])

    def test_weighted_intersection_control_and_lane_configuration_topology(self) -> None:
        from pipeline.asset_inventory.corridor_priors import (
            CONTROL_SOURCE_WEIGHTS,
            LANE_SOURCE_WEIGHTS,
            build_leg_lane_prior,
            classify_intersection_control,
            fuse_leg_lane_config,
        )
        from pipeline.asset_inventory.topology_audit import audit_geojson

        # Verify explicit transparent weights exist and GIS > CV for control, Aerial > Class for lanes
        self.assertGreater(CONTROL_SOURCE_WEIGHTS["ladot_county_signals_gis"], CONTROL_SOURCE_WEIGHTS["aerial_z20_cv"])
        self.assertGreater(LANE_SOURCE_WEIGHTS["aerial_z20_roadframe_cv"], LANE_SOURCE_WEIGHTS["county_cl_class_gis"])

        legs = [
            {"hdg": 0.0, "half_w": 18.0, "street_class": "Minor", "street_name": "Cross St"},
            {"hdg": 90.0, "half_w": 36.0, "street_class": "Primary", "street_name": "Sunset Blvd"},
            {"hdg": 180.0, "half_w": 18.0, "street_class": "Minor", "street_name": "Cross St"},
            {"hdg": 270.0, "half_w": 36.0, "street_class": "Primary", "street_name": "Sunset Blvd"},
        ]

        # 1. TWSC: LADOT R1-1 signs facing 0 deg & 180 deg ONLY -> minor legs stop, major legs free_flow!
        twsc = classify_intersection_control(
            (0.0, 0.0),
            legs,
            has_agency_signal_gis=False,
            ladot_stop_yield_nearby=[
                {"properties": {"control": "Stop", "facing": 0}, "_xy": (0.0, 30.0)},
                {"properties": {"control": "Stop", "facing": 180}, "_xy": (0.0, -30.0)},
            ],
            corridor_bearing_deg=90.0,
        )
        self.assertEqual(twsc["control_type"], "two_way_stop")
        self.assertEqual(twsc["leg_controls"], ["stop", "free_flow", "stop", "free_flow"])

        # 2. AWSC: R1-1 on orthogonal axes + OSM All-way stop -> all 4 approaches stop
        awsc = classify_intersection_control(
            (0.0, 0.0),
            legs,
            has_agency_signal_gis=False,
            ladot_stop_yield_nearby=[
                {"properties": {"control": "Stop", "facing": 0}, "_xy": (0.0, 30.0)},
                {"properties": {"control": "Stop", "facing": 90}, "_xy": (30.0, 0.0)},
                {"properties": {"control": "Stop", "facing": 180}, "_xy": (0.0, -30.0)},
                {"properties": {"control": "Stop", "facing": 270}, "_xy": (-30.0, 0.0)},
            ],
            osm_controls_nearby=[{"properties": {"control": "All-way stop"}}],
            corridor_bearing_deg=90.0,
        )
        self.assertEqual(awsc["control_type"], "all_way_stop")
        self.assertEqual(awsc["leg_controls"], ["stop", "stop", "stop", "stop"])

        # 3. Pedestrian Signal (HAWK / midblock)
        ped = classify_intersection_control(
            (0.0, 0.0),
            legs,
            has_agency_signal_gis=False,
            osm_controls_nearby=[{"properties": {"control": "Pedestrian signal"}}],
            mapillary_signals_nearby=[
                {"asset_type": "pedestrian_signal_equipment"},
                {"asset_type": "pedestrian_signal_equipment"},
            ],
            corridor_bearing_deg=90.0,
        )
        self.assertEqual(ped["control_type"], "pedestrian_signal")
        self.assertEqual(ped["leg_controls"][1], "ped_signal")

        # 4. Signalized with conflicting LADOT Stop sign -> flags discrepancy
        sig = classify_intersection_control(
            (0.0, 0.0),
            legs,
            has_agency_signal_gis=True,
            agency_signal_source="LADOT",
            ladot_stop_yield_nearby=[{"properties": {"control": "Stop", "facing": 0}, "_xy": (0.0, 30.0)}],
            corridor_bearing_deg=90.0,
        )
        self.assertEqual(sig["control_type"], "signalized")
        self.assertIn("STOP_SIGN_NEAR_SIGNALIZED_INTERSECTION", sig["discrepancies"])

        # 5. Lane Configuration Prior + Fusion obeys physical curb envelope & one-way / TWSC rules
        pr_major = build_leg_lane_prior(
            legs[1],
            approach_control="free_flow",
            intersection_control="two_way_stop",
            street_class="Primary",
            street_name="Sunset Blvd",
            metered_left=True,
            metered_right=True,
            walkbike_facility="Lane",
            tmc_left_vol=220,
            has_transit_route=True,
            mapillary_arrows=["left_turn_arrow"],
        )
        self.assertFalse(pr_major["stop_bar_allowed"])
        self.assertTrue(pr_major["parking_left_prior"])
        self.assertTrue(pr_major["bike_lane_prior"])
        self.assertTrue(pr_major["left_turn_pocket_prior"])

        fused = fuse_leg_lane_config(
            pr_major,
            {
                "crosswalk": None,
                "stop_bar": None,
                "dycl": {"n_ft": 0.0},
                "lane_lines": [
                    {"n_ft": -12.0, "pattern": "broken"},
                    {"n_ft": 12.0, "pattern": "broken"},
                    {"n_ft": -28.5, "pattern": "solid"},
                    {"n_ft": 28.5, "pattern": "solid"},
                ],
            },
        )
        self.assertLessEqual(fused["allocated_width_ft"], fused["curb_to_curb_ft"] + 3.5)

        # 6. Audit invariants #23-#28 catch violations cleanly
        bad_inter = [{"id": "bad-1", "control_type": "invalid_kind", "source_scores": None, "lane_configurations": [{"curb_to_curb_ft": 30.0, "allocated_width_ft": 55.0}]}]
        bad_fc = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "id": "m1", "geometry": {"type": "LineString", "coordinates": [[-118.24, 34.05], [-118.2398, 34.05]]}, "properties": {"asset_type": "pavement_marking", "attributes": {"pattern": "stop_bar", "approach_control": "free_flow"}, "normalized": {}}},
                {"type": "Feature", "id": "m2", "geometry": {"type": "LineString", "coordinates": [[-118.24, 34.05], [-118.2395, 34.05]]}, "properties": {"asset_type": "pavement_marking", "attributes": {"pattern": "double_yellow", "one_way": True}, "normalized": {}}},
            ],
        }
        rep_bad = audit_geojson(bad_fc, label="bad-ctrl-test", intersection_controls=bad_inter)
        self.assertEqual(rep_bad["invariants_total"], 28)
        self.assertFalse(rep_bad["passed"])
        self.assertEqual(rep_bad["violations"]["twsc_major_approach_false_stop_bar"], 1)
        self.assertEqual(rep_bad["violations"]["oneway_dycl_conflict"], 1)
        self.assertEqual(rep_bad["violations"]["lane_count_exceeds_curb_envelope"], 1)
        self.assertEqual(rep_bad["violations"]["control_classification_completeness"], 1)


if __name__ == "__main__":
    unittest.main()


