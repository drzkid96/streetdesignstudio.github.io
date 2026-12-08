"""Automated tests for Citywide LA Arterial Inventory, Centralized Imagery Registry, OGC GeoPackage Exporter & Standalone Zero-AI Guarantee."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pipeline.asset_inventory.gpkg_export import (
    export_network_dxf,
    export_points_csv_dual_crs,
    geojson_to_gpkg_geom,
    init_geopackage,
    register_gpkg_feature_table,
)
from pipeline.asset_inventory.imagery_registry import (
    REGISTRY_PATH,
    build_imagery_registry,
    resolve_tile_url,
    sources_for_point,
)
from pipeline.asset_inventory.la_arterial_network import classify_la_region

ROOT = Path(__file__).resolve().parent.parent


class TestImageryRegistry(unittest.TestCase):
    def test_all_six_socal_counties_covered_by_active_sources(self) -> None:
        reg = build_imagery_registry()
        sample_points = {
            "Los Angeles": (-118.25, 34.05),
            "Orange": (-117.87, 33.75),
            "Ventura": (-119.23, 34.27),
            "Riverside": (-117.39, 33.95),
            "San Bernardino": (-117.29, 34.11),
            "San Diego": (-117.16, 32.72),
        }
        for county, (lon, lat) in sample_points.items():
            hits = sources_for_point(lon, lat, task="striping", browser_only=True, registry=reg)
            self.assertGreaterEqual(len(hits), 2, f"Expected >=2 active browser imagery sources for {county}")
            self.assertTrue(all(s["status"] == "active" for s in hits))

    def test_la_county_includes_4in_lariac6_and_historical_archive(self) -> None:
        reg = build_imagery_registry()
        la_curb_hits = sources_for_point(-118.3387, 34.1016, task="curbs", browser_only=True, registry=reg)
        self.assertEqual(la_curb_hits[0]["id"], "la_lariac6_2020")
        self.assertLessEqual(la_curb_hits[0]["native_gsd_ft"], 0.35)
        hist_hits = [s for s in sources_for_point(-118.3387, 34.1016, task="historical", registry=reg) if s.get("historical")]
        self.assertGreaterEqual(len(hist_hits), 8)

    def test_resolve_tile_url_and_export_image(self) -> None:
        reg = build_imagery_registry()
        by_id = {s["id"]: s for s in reg["sources"]}
        u_tile = resolve_tile_url(by_id["la_lariac6_2020"], 20, 179651, 418625)
        self.assertIn("/tile/20/418625/179651", u_tile or "")
        u_exp = resolve_tile_url(by_id["oc_aerial_3in"], 19, 90500, 210000)
        self.assertIn("exportImage?bbox=", u_exp or "")
        self.assertNotIn("{bbox_epsg_3857}", u_exp or "")

    def test_published_registry_json_matches_schema(self) -> None:
        self.assertTrue(REGISTRY_PATH.is_file(), "public/data/imagery-registry.json must exist")
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        self.assertTrue(data.get("standalone_zero_ai"))
        self.assertGreaterEqual(data["summary"]["active_sources"], 15)


class TestLARegionClassifier(unittest.TestCase):
    def test_all_six_la_regions_classified_accurately(self) -> None:
        self.assertEqual(classify_la_region(-118.45, 34.20), "San Fernando Valley")
        self.assertEqual(classify_la_region(-118.29, 33.74), "Harbor Area")
        self.assertEqual(classify_la_region(-118.44, 34.05), "Westside")
        self.assertEqual(classify_la_region(-118.28, 33.95), "South Los Angeles")
        self.assertEqual(classify_la_region(-118.19, 34.11), "Northeast Los Angeles")
        self.assertEqual(classify_la_region(-118.25, 34.05), "Central Los Angeles")


class TestGpkgAndMultiFormatExports(unittest.TestCase):
    def test_geopackage_csv_and_dxf_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            gpkg = tdir / "test.gpkg"
            conn = init_geopackage(gpkg)
            register_gpkg_feature_table(
                conn, "test_pts", "POINT", [("label", "TEXT")], bbox=(-118.67, 33.70, -118.15, 34.34), replace=True
            )
            blob = geojson_to_gpkg_geom({"type": "Point", "coordinates": [-118.25, 34.05]}, 4326)
            self.assertIsNotNone(blob)
            assert blob is not None
            self.assertEqual(blob[:2], b"GP")
            conn.execute('INSERT INTO "test_pts" (geom, label) VALUES (?, ?)', (blob, "DTLA"))
            conn.commit()
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            self.assertEqual(app_id, 0x47504B47)
            contents = conn.execute("SELECT table_name, data_type FROM gpkg_contents").fetchall()
            self.assertIn(("test_pts", "features"), contents)
            conn.close()

            csv_p = tdir / "pts.csv"
            n_csv = export_points_csv_dual_crs(
                [{"label": "DTLA", "lon": -118.25, "lat": 34.05}], csv_p, ["label"]
            )
            self.assertEqual(n_csv, 1)
            txt = csv_p.read_text(encoding="utf-8")
            self.assertIn("easting_ft_2229,northing_ft_2229", txt)

            dxf_p = tdir / "net.dxf"
            dxf_res = export_network_dxf(
                [{
                    "geometry": {"type": "LineString", "coordinates": [[-118.26, 34.05], [-118.25, 34.05]]},
                    "properties": {"designation": "Boulevard II", "region": "Central Los Angeles", "state_route": False},
                }],
                [{"id": "i1", "label": "FIGUEROA / 7TH", "lon": -118.26, "lat": 34.05, "region": "Central Los Angeles", "control_type": "signalized"}],
                dxf_p,
            )
            self.assertEqual(dxf_res["segments_written"], 1)
            self.assertEqual(dxf_res["intersections_written"], 1)
            self.assertIn("LWPOLYLINE", dxf_p.read_text(encoding="utf-8"))


class TestStandaloneZeroAIDependency(unittest.TestCase):
    def test_no_runtime_ai_sdk_or_llm_endpoints_in_app_code(self) -> None:
        forbidden = (
            "api.openai.com",
            "api.anthropic.com",
            "generativelanguage.googleapis.com",
            "import openai",
            "import anthropic",
            "import google.generativeai",
            "from openai",
            "from anthropic",
        )
        scan_dirs = [
            ROOT / "pipeline" / "asset_inventory",
            ROOT / "public" / "js" / "map",
        ]
        for sdir in scan_dirs:
            for p in sdir.rglob("*"):
                if p.suffix not in (".py", ".js"):
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore").lower()
                for tok in forbidden:
                    self.assertNotIn(tok, content, f"Forbidden runtime AI dependency '{tok}' found in {p}")


class TestRepresentationRulesAndRelationalQA(unittest.TestCase):
    def test_precedence_hierarchy_and_published_rules_json(self) -> None:
        from pipeline.asset_inventory.representation_rules import (
            CURB_RAMP_FAMILIES,
            REPRESENTATION_LIBRARY,
            RULE_PRECEDENCE_HIERARCHY,
            RULES_REGISTRY_PATH,
            build_representation_rules_registry,
        )

        reg = build_representation_rules_registry()
        self.assertEqual(len(RULE_PRECEDENCE_HIERARCHY), 8)
        self.assertEqual(RULE_PRECEDENCE_HIERARCHY[0]["rank"], 1)
        self.assertEqual(RULE_PRECEDENCE_HIERARCHY[-1]["rank"], 8)
        self.assertEqual(len(CURB_RAMP_FAMILIES), 10)
        self.assertGreaterEqual(len(REPRESENTATION_LIBRARY), 25)
        self.assertTrue(reg["summary"]["polyline_only_enforced"])
        self.assertTrue(reg["cad_geometry_policy"]["line_command_removed"])
        self.assertFalse(reg["cad_geometry_policy"]["raw_line_entities_permitted"])
        self.assertTrue(RULES_REGISTRY_PATH.is_file(), "public/data/representation-rules.json must exist")
        disk = json.loads(RULES_REGISTRY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(disk["curb_ramp_typology"]), 10)

    def test_standardized_90_degree_driveway_lwpolyline(self) -> None:
        from pipeline.asset_inventory.representation_rules import standardize_driveway_opening

        res = standardize_driveway_opening(
            {"type": "Point", "coordinates": [-118.4487, 34.1509]},
            curb_bearing_deg=90.0,
            observed_width_ft=24.3,
            sidewalk_depth_ft=10.2,
            side_sign=1.0,
        )
        self.assertEqual(res["rule_id"], "REP-DRIVEWAY-90")
        self.assertEqual(res["cad_entity"], "LWPOLYLINE")
        self.assertEqual(res["vertex_count"], 4)
        self.assertEqual(res["width_ft"], 24.5)
        self.assertEqual(res["depth_ft"], 10.0)
        self.assertEqual(len(res["standardized_geometry"]["coordinates"]), 4)
        self.assertIn("source_geometry", res)
        self.assertIn("interpreted_geometry", res)
        self.assertIn("standardized_geometry", res)

    def test_ten_curb_ramp_families_never_infer_ada_compliance(self) -> None:
        from pipeline.asset_inventory.representation_rules import CURB_RAMP_FAMILIES, classify_curb_ramp_family

        cases = [
            ({"RAMP_TYPE": "Perpendicular"}, 1, False, False, "RMP-PERP-SINGLE"),
            ({"RAMP_TYPE": "Case B Dual"}, 2, False, False, "RMP-PERP-DUAL"),
            ({"RAMP_TYPE": "Diagonal Apex Case A"}, 1, False, False, "RMP-DIAG-CORNER"),
            ({"RAMP_TYPE": "Parallel Case F"}, 1, False, False, "RMP-PARALLEL"),
            ({"RAMP_TYPE": "Combination"}, 1, False, False, "RMP-COMBINATION"),
            ({"RAMP_TYPE": "Depressed Corner Case D"}, 1, False, False, "RMP-DEPRESSED-CORNER"),
            ({"RAMP_TYPE": "Blended Transition"}, 1, False, False, "RMP-BLENDED"),
            ({"RAMP_TYPE": "Directional Midblock"}, 1, False, True, "RMP-DIRECTIONAL"),
            ({"RAMP_TYPE": "Median Refuge Ramp"}, 1, True, False, "RMP-MEDIAN-REFUGE"),
            ({"RAMP_TYPE": "Median Cut-Through"}, 1, True, False, "RMP-MEDIAN-CUTTHROUGH"),
        ]
        seen = set()
        for props, n_corner, is_med, is_mid, expected in cases:
            fam = classify_curb_ramp_family(props, ramps_on_same_corner=n_corner, is_median_location=is_med, is_midblock=is_mid)
            self.assertEqual(fam["family_id"], expected)
            self.assertFalse(fam["infers_ada_compliance"], "Must NEVER infer legal ADA compliance")
            seen.add(fam["family_id"])
        self.assertEqual(seen, set(CURB_RAMP_FAMILIES.keys()))

    def test_tangential_curb_return_arc_bulge(self) -> None:
        from pipeline.asset_inventory.representation_rules import fit_tangential_curb_return_arc

        arc = fit_tangential_curb_return_arc((0.0, 50.0), (0.0, 0.0), (50.0, 0.0), observed_radius_ft=20.2)
        self.assertTrue(arc["valid"])
        self.assertEqual(arc["rule_id"], "REP-CURB-RETURN")
        self.assertEqual(arc["cad_entity"], "LWPOLYLINE")
        self.assertEqual(arc["radius_ft"], 20.0)
        self.assertAlmostEqual(abs(arc["bulge"]), 0.414214, places=4)

    def test_relational_engine_endpoint_crosswalks_and_missing_assets(self) -> None:
        from pipeline.asset_inventory.geo import epsg2229_to_wgs84, wgs84_to_epsg2229
        from pipeline.asset_inventory.relational_engine import build_intersection_relationship_graph

        ix_lon, ix_lat = -118.4487, 34.1509
        cx, cy = wgs84_to_epsg2229(ix_lon, ix_lat)
        # Place paired opposing ramps on North leg (+30N, +-25E) and a lone ramp on East leg
        ramp_pts = [
            (cx - 25.0, cy + 30.0, {"RAMP_TYPE": "Perpendicular"}),
            (cx + 25.0, cy + 30.0, {"RAMP_TYPE": "Perpendicular"}),
        ]
        ramps = []
        for rx, ry, pr in ramp_pts:
            rlon, rlat = epsg2229_to_wgs84(rx, ry)
            ramps.append({"lon": rlon, "lat": rlat, "x": rx, "y": ry, "props": pr})

        g = build_intersection_relationship_graph(
            {"id": "ix-test", "lon": ix_lon, "lat": ix_lat, "control_type": "signalized", "shadow_canopy_frac": 0.1},
            ramps,
            observed_crosswalks=1,
            observed_stop_bars=0,
            leg_bearings=[0.0, 90.0, 180.0, 270.0],
        )
        self.assertEqual(g["crossing_classifications"].get("observed_marked_crosswalk"), 1)
        codes = {m["code"] for m in g["missing_asset_investigations"]}
        self.assertIn("controlled_approach_missing_stop_bar", codes)
        self.assertIn("signal_missing_ped_equipment_verification", codes)

    def test_dxf_polyline_only_and_collector_layer_and_crs_roundtrip(self) -> None:
        from pipeline.asset_inventory.three_pillar_qa import audit_dxf_polyline_only, verify_global_crs_roundtrip

        crs = verify_global_crs_roundtrip()
        self.assertTrue(crs["pass"])
        self.assertLess(crs["max_roundtrip_error_ft"], 0.01)

        with tempfile.TemporaryDirectory() as td:
            dxf_p = Path(td) / "collector_test.dxf"
            export_network_dxf(
                [
                    {
                        "geometry": {"type": "LineString", "coordinates": [[-118.26, 34.05], [-118.25, 34.05]]},
                        "properties": {"functional_class": "Collector", "designation": "Collector", "region": "Central Los Angeles", "state_route": False},
                    }
                ],
                [],
                dxf_p,
            )
            txt = dxf_p.read_text(encoding="utf-8")
            self.assertIn("C-ROAD-CNTR-COLL", txt)
            audit = audit_dxf_polyline_only([dxf_p])
            self.assertTrue(audit["polyline_only_pass"])
            self.assertEqual(audit["raw_line_entities"], 0)
            self.assertEqual(audit["lwpolyline_entities"], 1)


class TestCriticalCourseCorrectionGates(unittest.TestCase):
    def test_reference_qa_actually_fails_on_missing_critical_assets_and_raw_lines(self) -> None:
        from pipeline.asset_inventory.reference_qa import evaluate_against_reference_inventory

        with tempfile.TemporaryDirectory() as td:
            dxf_empty = Path(td) / "empty.dxf"
            dxf_empty.write_text("0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", encoding="utf-8")
            fc = {"type": "FeatureCollection", "features": []}
            res = evaluate_against_reference_inventory(
                fc,
                dxf_empty,
                center_lonlat=(-118.309032, 34.043574),
                core_radius_ft=320.0,
                reference_inventory={
                    "driveways": {"label": "Driveways", "reference_count": 13, "critical": True},
                    "signal_poles": {"label": "Signal Poles", "reference_count": 4, "critical": True},
                },
                street_level_available=False,
            )
            self.assertTrue(res["can_fail"])
            self.assertEqual(res["overall_status"], "FAIL")
            self.assertEqual(res["error_ledger"][0]["missing"], 13)
            self.assertEqual(res["error_ledger"][0]["status"], "FAIL")

    def test_mutcd_arrow_contour_dxf_and_blocklab_zero_raw_lines(self) -> None:
        from pipeline.asset_inventory.export import export_blocklab_transfer, export_dxf

        arrow_asset = {
            "id": "sds:pavement_marking:test:arr",
            "asset_type": "pavement_marking",
            "geometry": {"type": "Point", "coordinates": [-118.3095, 34.0435]},
            "confidence": 0.9,
            "primary_source": "LARIAC6",
            "capture_date": "2026-12",
            "attributes": {"symbol_type": "left_turn_arrow", "bearing_deg": 90.0},
            "relationships": {},
            "normalized": {"cad_layer": "E-STRP", "aci": 6, "color": "#FF00FF", "linetype": "CONTINUOUS"},
            "raw_observations": [],
        }
        dxf = export_dxf([arrow_asset])
        self.assertIn("LWPOLYLINE", dxf)
        self.assertNotIn("\n0\nLINE\n", dxf)
        bl = export_blocklab_transfer([arrow_asset])
        self.assertEqual(len(bl["items"]), 1)
        self.assertEqual(bl["items"][0]["kind"], "polygon")
        self.assertTrue(bl["items"][0]["closed"])
        self.assertGreaterEqual(len(bl["items"][0]["pts"]), 50)
        self.assertIn("mutcdArrowSha256", bl["items"][0]["assetMeta"])

    def test_four_distinct_corner_signal_poles_and_directed_angle_diff(self) -> None:
        from pipeline.asset_inventory.la_municipal_collectors import _directed_angle_diff, build_corner_signal_equipment
        from pipeline.asset_inventory.geo import wgs84_to_epsg2229

        self.assertAlmostEqual(_directed_angle_diff(45.0, 225.0), 180.0, places=3)
        ex, ny = wgs84_to_epsg2229(-118.309032, 34.043574)
        res = build_corner_signal_equipment(
            [{"id": "ix1", "name": "TEST", "control_type": "signalized", "e_ft": ex, "n_ft": ny, "lane_configurations": [{"leg_hdg_deg": 0.0, "curb_to_curb_ft": 60.0}]}],
            [],
        )
        self.assertEqual(len(res["poles"]), 4)
        self.assertEqual(len(res["mast_arms"]), 4)
        self.assertEqual(len(res["ped_equipment"]), 4)
        coords = {tuple(p["geometry"]["coordinates"]) for p in res["poles"]}
        self.assertEqual(len(coords), 4, "All 4 corner signal poles MUST have distinct coordinates")

    def test_blocklab_zero_residual_line_tool_hints(self) -> None:
        html = (ROOT / "public" / "blocklab" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("L=Line", html)
        self.assertNotIn("L Line", html)

    def test_curb_ramp_touches_curved_return_arc_and_2ft_back_of_sw(self) -> None:
        from pipeline.asset_inventory.geo import epsg2229_to_wgs84, wgs84_to_epsg2229
        from pipeline.asset_inventory.normalize import _normalize_curb_ramps, _sample_curb_xy

        cx, cy = wgs84_to_epsg2229(-118.376141, 34.053326)
        # Multi-vertex curb with a 90-degree circular return bulge (bulge = tan(pi/8) ~ 0.41421356)
        pts_xy = [(cx - 40.0, cy), (cx - 12.0, cy), (cx, cy + 12.0), (cx, cy + 40.0)]
        curb_asset = {
            "id": "curb:arc",
            "asset_type": "curb",
            "geometry": {"type": "LineString", "coordinates": [list(epsg2229_to_wgs84(*p)) for p in pts_xy]},
            "attributes": {"subtype": "curb_face"},
            "normalized": {"bulges": [0.0, -0.41421356, 0.0, 0.0]},
        }
        sampled = _sample_curb_xy(curb_asset)
        self.assertGreater(len(sampled), 8, "Multi-vertex code-42 curb return bulges MUST be tessellated")

        # Back-of-sidewalk 14 ft behind curb corner (leaves >= 2 ft top landing behind 4-6 ft ramp run)
        sw_segs = [((cx - 40.0, cy + 14.0), (cx - 14.0, cy + 14.0)), ((cx - 14.0, cy + 14.0), (cx - 14.0, cy + 40.0))]
        ramp_xy = (cx - 4.0, cy + 4.0)
        ramp = {
            "id": "ramp:nw",
            "asset_type": "curb_ramp",
            "geometry": {"type": "Point", "coordinates": list(epsg2229_to_wgs84(*ramp_xy))},
            "centroid_xy_ft": ramp_xy,
            "attributes": {"width_ft": 4.0, "has_ramp": "Yes"},
            "relationships": {},
        }
        _normalize_curb_ramps([curb_asset, ramp], [sampled], sw_segs)
        self.assertLessEqual(float(ramp["attributes"].get("curb_gap_ft", 99.0)), 0.05)
        self.assertTrue(ramp["attributes"].get("meets_2ft_back_of_sw_rule"))
        self.assertGreaterEqual(float(ramp["attributes"].get("back_of_sw_clearance_ft", 0.0)), 2.0)

    def test_lane_model_individual_lane_centering_and_continuous_limit_line(self) -> None:
        from pipeline.asset_inventory.geo import wgs84_to_epsg2229
        from pipeline.asset_inventory.lane_model import build_approach_lane_model, build_continuous_limit_line, snap_arrow_to_individual_lane_center

        cx, cy = wgs84_to_epsg2229(-118.376141, 34.053326)
        # Straight N-S street (60 ft curb-to-curb, +/- 30 ft from cx)
        curb_segs = [
            ((cx - 30.0, cy + 20.0), (cx - 30.0, cy + 250.0)),
            ((cx + 30.0, cy + 20.0), (cx + 30.0, cy + 250.0)),
        ]
        model = build_approach_lane_model((cx, cy), 0.0, curb_segs, has_left_turn_pocket=True, total_lanes_prior=4)
        self.assertAlmostEqual(model["curb_to_curb_ft"], 60.0, delta=1.0)
        self.assertGreaterEqual(len(model["lanes"]), 2)

        lim = build_continuous_limit_line(model, 58.0, curb_inset_ft=1.0)
        self.assertGreaterEqual(lim["length_ft"], 26.0)
        snapped = snap_arrow_to_individual_lane_center((cx - 3.5, cy + 110.0), "left_turn_arrow", model)
        self.assertEqual(snapped["lane_index"], 0)
        self.assertAlmostEqual(snapped["bearing_deg"], 180.0, delta=0.5)

    def test_mapillary_unresolved_sign_preserved_as_sign_obs(self) -> None:
        from pipeline.asset_inventory.mapillary_cv import MAPILLARY_SIGN_TO_MUTCD, map_sign_value

        prefixes = [p for p, _c, _v in MAPILLARY_SIGN_TO_MUTCD]
        self.assertIn("regulatory--no-parking-or-no-stopping", prefixes)
        code, variant = map_sign_value("regulatory--no-parking-or-no-stopping--g1")
        self.assertEqual(code, "R7-1")
        self.assertEqual(variant, "No Parking/Stopping")
        other_code, _ = map_sign_value("regulatory--unlisted-california-sign--g1")
        self.assertEqual(other_code, "R-OTHER")

    def test_local_roadway_dxf_layer_zero_raw_line(self) -> None:
        from pipeline.asset_inventory.gpkg_export import export_network_dxf

        with tempfile.TemporaryDirectory() as td:
            dxf_p = Path(td) / "local_test.dxf"
            segs = [
                {
                    "type": "Feature",
                    "id": "la-loc-1",
                    "geometry": {"type": "LineString", "coordinates": [[-118.376, 34.053], [-118.375, 34.053]]},
                    "properties": {
                        "street": "S SAWYER ST",
                        "functional_class": "Local",
                        "designation": "Local Street - Standard",
                        "region": "Central Los Angeles",
                        "state_route": False,
                    },
                }
            ]
            res = export_network_dxf(segs, [], dxf_p, region_filter="Central Los Angeles")
            self.assertEqual(res["segments_written"], 1)
            txt = dxf_p.read_text(encoding="utf-8")
            self.assertIn("C-ROAD-CNTR-LOCAL", txt)
            self.assertIn("LWPOLYLINE", txt)
            self.assertNotIn("\n0\nLINE\n", txt)

    def test_fire_hydrant_always_between_curb_and_back_of_sidewalk(self) -> None:
        from pipeline.asset_inventory.geo import epsg2229_to_wgs84, wgs84_to_epsg2229
        from pipeline.asset_inventory.normalize import _build_segment_spatial_grid, _enforce_inspector_placement_rules

        # Straight E-W curb at y=y0, back-of-sidewalk 10 ft north at y=y0+10
        x0, y0 = wgs84_to_epsg2229(-118.376, 34.053)
        curb_segs = [((x0 - 100.0, y0), (x0 + 100.0, y0))]
        sw_segs = [((x0 - 100.0, y0 + 10.0), (x0 + 100.0, y0 + 10.0))]
        curb_grid = _build_segment_spatial_grid(curb_segs)
        sw_grid = _build_segment_spatial_grid(sw_segs)

        # Hydrant 1: 18 ft behind curb (8 ft past back-of-sidewalk on private property!)
        # Hydrant 2: 6 ft south of curb (inside the roadway!)
        raw_pts = [(x0 - 10.0, y0 + 18.0), (x0 + 15.0, y0 - 6.0)]
        assets = []
        for idx, xy in enumerate(raw_pts, 1):
            lo, la = epsg2229_to_wgs84(*xy)
            assets.append({
                "id": f"fh-{idx}",
                "asset_type": "fire_hydrant",
                "primary_source": "LADWP",
                "confidence": 0.95,
                "geometry": {"type": "Point", "coordinates": [lo, la]},
                "centroid_xy_ft": xy,
                "attributes": {"agency": "LADWP"},
            })

        fixed = _enforce_inspector_placement_rules(assets, curb_segs, curb_grid, sw_segs, sw_grid, [])
        self.assertEqual(len(fixed), 2)
        for a in fixed:
            _, fy = a["centroid_xy_ft"]
            off = fy - y0
            self.assertGreaterEqual(off, 1.2, f"FH {a['id']} too close to / inside roadway: off={off}")
            self.assertLessEqual(off, 8.8, f"FH {a['id']} behind back-of-sidewalk: off={off}")

    def test_physical_assets_streetview_and_mapillary_provenance(self) -> None:
        import json, sqlite3
        from pipeline.asset_inventory.build_citywide_basemap_pmtiles import _build_physical_assets_geojsonl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpkg = root / "test.gpkg"
            conn = sqlite3.connect(str(gpkg))
            conn.execute(
                """CREATE TABLE citywide_physical_assets (
                    asset_uid TEXT, asset_type TEXT, code_or_subtype TEXT, lon REAL, lat REAL
                )"""
            )
            conn.executemany(
                "INSERT INTO citywide_physical_assets VALUES (?, ?, ?, ?, ?)",
                [
                    ("fh:both", "fire_hydrant", "", -118.3760, 34.0530),
                    ("fh:gsv_only", "fire_hydrant", "", -118.3740, 34.0530),
                    ("fh:veh_occ", "fire_hydrant", "", -118.3720, 34.0530),
                    ("fh:meta_only", "fire_hydrant", "", -118.3700, 34.0530),
                    ("fh:none", "fire_hydrant", "", -118.3680, 34.0530),
                    ("sig:near", "traffic_signal_head", "", -118.37601, 34.05301),
                    ("sign:stop", "mutcd_sign", "R1-1", -118.37401, 34.05301),
                ],
            )
            conn.commit()
            conn.close()

            mly = root / "mly.jsonl"
            mly.write_text(json.dumps({"cx": 0, "cy": 0, "pts": [["m1", -118.3760, 34.0530]]}) + "\n")
            gmeta = root / "gmeta.jsonl"
            gmeta.write_text(
                "\n".join([
                    json.dumps({"uid": "fh:both", "status": "OK"}),
                    json.dumps({"uid": "fh:gsv_only", "status": "OK"}),
                    json.dumps({"uid": "fh:veh_occ", "status": "OK"}),
                    json.dumps({"uid": "fh:meta_only", "status": "OK"}),
                    json.dumps({"uid": "fh:none", "status": "ZERO_RESULTS"}),
                ]) + "\n"
            )
            gcv = root / "gcv.jsonl"
            gcv.write_text(
                "\n".join([
                    json.dumps({"uid": "fh:both", "slo": -118.3760, "sla": 34.0530, "verdict": "gsv_cv_confirmed", "gsv_tlights": 2, "gsv_stops": 0}),
                    json.dumps({"uid": "fh:gsv_only", "slo": -118.3740, "sla": 34.0530, "verdict": "gsv_cv_confirmed", "gsv_tlights": 0, "gsv_stops": 1}),
                    json.dumps({"uid": "fh:veh_occ", "slo": -118.3720, "sla": 34.0530, "verdict": "gsv_occluded_by_vehicle", "gsv_tlights": 0, "gsv_stops": 0}),
                ]) + "\n"
            )

            out_jl = root / "out.geojsonl"
            counts = _build_physical_assets_geojsonl(
                gpkg, out_jl, workers=1, mly_hydrants_ckpt=mly, gsv_meta_ckpt=gmeta, gsv_cv_ckpt=gcv
            )
            # 2026-12-07 rules/data-sources.md: Google Street View checkpoints MUST be ignored (ZERO gsv_* tags!)
            self.assertEqual(counts["verified_fh:mly_3d"], 1)
            self.assertEqual(counts["verified_fh:ladwp_parkway"], 4)
            raw_out = out_jl.read_text(encoding="utf-8")
            self.assertNotIn("gsv_", raw_out)
            self.assertNotIn("google", raw_out.lower())
            feats = [json.loads(ln) for ln in raw_out.splitlines() if ln.strip()]
            vstates = [f["properties"].get("verification_state") for f in feats]
            self.assertEqual(vstates.count("confirmed_present"), 1)
            self.assertEqual(vstates.count("probable"), 6)

    def test_fire_hydrant_evicted_from_driveway_opening(self) -> None:
        import json, sqlite3
        from pipeline.asset_inventory.build_citywide_basemap_pmtiles import _build_physical_assets_geojsonl
        from pipeline.asset_inventory.geo import epsg2229_to_wgs84, wgs84_to_epsg2229

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            x0, y0 = wgs84_to_epsg2229(-118.376, 34.053)
            # Driveway 20 ft wide (x0-10..x0+10), 10 ft deep (y0..y0+10)
            c0 = epsg2229_to_wgs84(x0 - 10.0, y0)
            s0 = epsg2229_to_wgs84(x0 - 10.0, y0 + 10.0)
            c1 = epsg2229_to_wgs84(x0 + 10.0, y0)
            s1 = epsg2229_to_wgs84(x0 + 10.0, y0 + 10.0)
            dwy = root / "driveways_90deg.geojsonl"
            dwy.write_text(json.dumps({
                "type": "Feature",
                "geometry": {"type": "MultiLineString", "coordinates": [[list(c0), list(s0)], [list(c1), list(s1)]]},
                "properties": {"part": "side", "w": 20.0, "d": 10.0},
            }) + "\n")

            # Hydrant placed at x0+2, y0+2 (inside driveway apron!)
            hlo, hla = epsg2229_to_wgs84(x0 + 2.0, y0 + 2.0)
            gpkg = root / "test.gpkg"
            conn = sqlite3.connect(str(gpkg))
            conn.execute("CREATE TABLE citywide_physical_assets (asset_uid TEXT, asset_type TEXT, code_or_subtype TEXT, lon REAL, lat REAL)")
            conn.execute("INSERT INTO citywide_physical_assets VALUES (?, ?, ?, ?, ?)", ("fh:dwy", "fire_hydrant", "", hlo, hla))
            conn.commit()
            conn.close()

            out_jl = root / "out.geojsonl"
            _build_physical_assets_geojsonl(
                gpkg, out_jl, workers=1, driveways_geojsonl=dwy,
                mly_hydrants_ckpt=root / "none1", gsv_meta_ckpt=root / "none2", gsv_cv_ckpt=root / "none3",
            )
            feat = json.loads(out_jl.read_text().strip())
            nx, ny = wgs84_to_epsg2229(*feat["geometry"]["coordinates"])
            self.assertGreaterEqual(abs(nx - x0), 12.0, f"FH still inside/too close to 20ft driveway: dx={nx-x0}")

    def test_marked_lane_dimensions_emits_ticks_and_dxf_text(self) -> None:
        from pipeline.asset_inventory.export import export_dxf
        from pipeline.asset_inventory.geo import wgs84_to_epsg2229
        from pipeline.asset_inventory.lane_model import build_approach_lane_model, build_marked_lane_dimensions

        x0, y0 = wgs84_to_epsg2229(-118.376, 34.053)
        # Straight E-W 64-ft arterial (curbs at y0-32 and y0+32)
        curbs = [
            ((x0, y0 + 32.0), (x0 + 250.0, y0 + 32.0)),
            ((x0, y0 - 32.0), (x0 + 250.0, y0 - 32.0)),
        ]
        model = build_approach_lane_model((x0, y0), 90.0, curbs, total_lanes_prior=4)
        dims = build_marked_lane_dimensions(model, 80.0)
        self.assertGreaterEqual(len(dims["line_coords"]), 4)
        self.assertEqual(len(dims["labels"]), len(model["lanes"]))
        for lb in dims["labels"]:
            self.assertTrue(lb["label"].endswith("'"), f"Bad lane dim label: {lb}")

        # Verify DXF exports C-ANNO-DIMS LWPOLYLINE ticks + clean circle-free TEXT
        assets = [
            {
                "id": "dim-line",
                "asset_type": "lane_dimension",
                "geometry": {"type": "MultiLineString", "coordinates": dims["line_coords"]},
                "normalized": {"cad_layer": "C-ANNO-DIMS", "aci": 2},
                "attributes": {},
            },
            {
                "id": "dim-lbl-0",
                "asset_type": "lane_dimension",
                "geometry": {"type": "Point", "coordinates": dims["labels"][0]["coordinates"]},
                "normalized": {"cad_layer": "C-ANNO-DIMS", "aci": 2},
                "attributes": {"label": dims["labels"][0]["label"]},
            },
        ]
        dxf_txt = export_dxf(assets)
        self.assertIn("C-ANNO-DIMS", dxf_txt)
        self.assertIn(dims["labels"][0]["label"], dxf_txt)
        self.assertNotIn("\n0\nCIRCLE\n", dxf_txt)

    def test_ladot_land_use_all_caps_classification(self) -> None:
        from pipeline.asset_inventory.parcel_topology import LADOT_LAND_USE_LABELS, classify_ladot_land_use

        cases = [
            ([{"UseCode": "0100", "UseType": "Residential", "UseDescription": "Single"}], None, "RESIDENTIAL"),
            ([{"UseCode": "0500", "UseType": "Residential", "UseDescription": "Five or more apartments"}], None, "APARTMENTS"),
            ([{"UseCode": "010C", "UseType": "Residential", "UseDescription": "Single"}] * 4, None, "APARTMENTS"),
            ([{"UseCode": "1100", "UseType": "Commercial", "UseDescription": "Stores"}], None, "COMMERCIAL"),
            ([{"UseCode": "1700", "UseType": "Commercial", "UseDescription": "Office Buildings"}], None, "OFFICE"),
            ([{"UseCode": "3100", "UseType": "Industrial", "UseDescription": "Warehousing, Distribution, Storage"}], None, "INDUSTRIAL"),
            ([{"UseCode": "2700", "UseType": "Commercial", "UseDescription": "Parking Lots (Commercial Use Properties)"}], None, "PARKING"),
            ([{"UseCode": "7200", "UseType": "Institutional", "UseDescription": "Schools (Private)"}], None, "SCHOOL"),
            ([{"UseCode": "7100", "UseType": "Institutional", "UseDescription": "Churches"}], None, "CHURCH"),
            ([{"UseCode": "7400", "UseType": "Institutional", "UseDescription": "Hospitals"}], None, "HOSPITAL"),
            ([{"UseCode": "7500", "UseType": "Institutional", "UseDescription": "Homes For Aged & Others"}], None, "RESIDENTIAL"),
            ([{"UseCode": "8800", "UseType": "Government", "UseDescription": "Government Parcel"}], {"park"}, "PARK"),
            ([{"UseCode": "8800", "UseType": "Government", "UseDescription": "Government Parcel"}], {"school"}, "SCHOOL"),
            ([{"UseCode": "8800", "UseType": "Government", "UseDescription": "Government Parcel"}], None, "PUBLIC"),
            ([{"UseCode": "010V", "UseType": "Residential", "UseDescription": "Single"}], None, "VACANT"),
        ]
        for recs, tags, expected in cases:
            lu, _, _ = classify_ladot_land_use(recs, tags)
            self.assertEqual(lu, expected)
            self.assertEqual(lu, lu.upper())
            self.assertIn(lu, LADOT_LAND_USE_LABELS)

    def test_strict_parcel_topology_snaps_to_bsw_clips_overshoot_and_separates_labels(self) -> None:
        from shapely.geometry import LineString, Polygon
        from pipeline.asset_inventory.parcel_topology import reconstruct_cell_parcels

        # Street curb at y=0, back of sidewalk at y=10, rear alley at y=110..125
        curb = [LineString([(-20.0, 0.0), (140.0, 0.0)])]
        bsw = [LineString([(-20.0, 10.0), (140.0, 10.0)])]
        alley = [Polygon([(-20.0, 110.0), (140.0, 110.0), (140.0, 125.0), (-20.0, 125.0)])]

        # Parcel 1: stops 4 ft short of BSW (y=14..108) -> must extend flush to y=10 and rear alley y=110
        p1 = Polygon([(0.0, 14.0), (50.0, 14.0), (50.0, 108.0), (0.0, 108.0)])
        # Parcel 2: overshoots 3 ft PAST BSW into sidewalk (y=7..113) -> must clip flush at y=10 and y=110
        p2 = Polygon([(50.0, 7.0), (100.0, 7.0), (100.0, 113.0), (50.0, 113.0)])
        # Street ROW remnant straddling curb -> must be dropped
        row_remnant = Polygon([(-10.0, -25.0), (110.0, -25.0), (110.0, 5.0), (-10.0, 5.0)])

        owned = [
            {"poly": p1, "pin": "P1", "lu": "COMMERCIAL", "ain": "1001", "use_desc": "Stores"},
            {"poly": p2, "pin": "P2", "lu": "RESIDENTIAL", "ain": "1002", "use_desc": "Single"},
            {"poly": row_remnant, "pin": "ROW", "lu": "", "ain": "", "use_desc": ""},
        ]
        rects, labels, stats = reconstruct_cell_parcels(owned, [], bsw, curb, alley)

        self.assertEqual(len(rects), 2, f"Expected 2 clean parcels (ROW dropped), got {len(rects)}")
        self.assertEqual(len(labels), 2, "Expected 2 separated label points")
        self.assertEqual(stats["cross_bsw_after"], 0)
        self.assertEqual(stats["cross_curb_after"], 0)
        self.assertEqual(stats["overlaps_after"], 0)
        self.assertEqual(stats["touching_bsw"], 2)

        # Verify both parcels touch y=10.0 (BSW) and y=110.0 (alley) flush with 0 overlap
        r1, r2 = rects[0]["poly"], rects[1]["poly"]
        self.assertAlmostEqual(r1.bounds[1], 10.0, delta=0.1)
        self.assertAlmostEqual(r2.bounds[1], 10.0, delta=0.1)
        self.assertAlmostEqual(r1.bounds[3], 110.0, delta=0.1)
        self.assertAlmostEqual(r2.bounds[3], 110.0, delta=0.1)
        self.assertLess(r1.intersection(r2).area, 0.05)

        # Verify labels are strictly separated Point geometries inside their parcels and ALL CAPS
        for r, lb in zip(rects, labels):
            self.assertTrue(r["poly"].contains(lb["pt"]))
            self.assertEqual(lb["label"], r["lu"])
            self.assertEqual(lb["label"], lb["label"].upper())

    def test_parcel_dxf_separates_rectangles_and_labels(self) -> None:
        from pipeline.asset_inventory.export import export_dxf

        assets = [
            {
                "id": "parcel-1",
                "asset_type": "parcel",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[-118.376, 34.053], [-118.3758, 34.053], [-118.3758, 34.0532], [-118.376, 34.0532], [-118.376, 34.053]]],
                },
                "normalized": {"cad_layer": "E-PARC", "aci": 8},
                "attributes": {"lu": "COMMERCIAL"},
            },
            {
                "id": "parcel-lbl-1",
                "asset_type": "parcel_label",
                "geometry": {"type": "Point", "coordinates": [-118.3759, 34.0531]},
                "normalized": {"cad_layer": "E-PARC-TEXT", "aci": 7},
                "attributes": {"label": "COMMERCIAL"},
            },
        ]
        dxf_txt = export_dxf(assets)
        self.assertIn("E-PARC", dxf_txt)
        self.assertIn("E-PARC-TEXT", dxf_txt)
        self.assertIn("COMMERCIAL", dxf_txt)
        self.assertNotIn("\n0\nCIRCLE\n", dxf_txt)

    def test_parking_restriction_time_labels_and_red_curb_centerline(self) -> None:
        from pipeline.asset_inventory.export import export_dxf
        from pipeline.asset_inventory.parking_and_red_curb import (
            curb_polygon_to_centerline,
            format_meter_policy_label,
            format_reg_timed_sign_label,
            format_sweeping_and_ppd_label,
        )

        # Peak-hour Tow-Away No Stopping + Metered Time Limit + Street Cleaning
        k1, l1 = format_meter_policy_label("2HR", "TANS 7A-9A, 4P-7P Mon-Fri | PKG 9A-4P Mon-Fri, 8A-8P Sat", "8A-10A Tue")
        self.assertEqual(k1, "tans")
        self.assertIn("TANS 7AM-9AM 4PM-7PM M-F", l1)
        self.assertIn("2HR 9AM-4PM M-F", l1)
        self.assertIn("SWEEP 8AM-10AM TUE", l1)
        self.assertEqual(l1, l1.upper())

        # Standard metered policy with hours
        k2, l2 = format_meter_policy_label("1HR", "8A-6P Mon-Sat", None)
        self.assertEqual(k2, "meter")
        self.assertEqual(l2, "1HR PKG 8AM-6PM M-SAT")

        # StreetsLA biweekly sweeping + PPD
        k3, l3 = format_sweeping_and_ppd_label([("8 am - 10 am", "Wed"), ("8 am - 10 am", "Thu")], "38")
        self.assertEqual(k3, "ppd")
        self.assertEqual(l3, "PPD 38 · NO PKG 8AM-10AM WED/THU")

        # Sweeping without PPD
        k4, l4 = format_sweeping_and_ppd_label([("1 am - 4 am", "Monday to Friday")], None)
        self.assertEqual(k4, "sweep")
        self.assertEqual(l4, "NO PKG 1AM-4AM M-F (SWEEP)")

        # Timed LADOT regulatory sign
        l5 = format_reg_timed_sign_label("No Left Turn, Symbol, 7-9 AM, 4-6 PM Except Saturday/Sunday, Transit Buses Exempted")
        self.assertEqual(l5, "NO LT 7AM-9AM 4PM-6PM M-F")

        # Narrow 0.5-ft x 30-ft BOE curb polygon -> ~30 ft curb centerline
        ring = [
            [-118.376000, 34.051000],
            [-118.375900, 34.051000],
            [-118.375900, 34.051002],
            [-118.376000, 34.051002],
            [-118.376000, 34.051000],
        ]
        cl, len_ft = curb_polygon_to_centerline(ring)
        self.assertIsNotNone(cl)
        self.assertGreater(len_ft, 25.0)
        self.assertLess(len_ft, 35.0)

        # CAD DXF exports red curb on E-CURB-RED and timed label on E-CURB-PKG-TEXT without circles
        dxf_txt = export_dxf([
            {
                "id": "rc-1",
                "asset_type": "red_curb",
                "geometry": {"type": "LineString", "coordinates": [[-118.376, 34.051], [-118.3759, 34.051]]},
                "normalized": {"cad_layer": "E-CURB-RED", "aci": 1},
                "attributes": {},
            },
            {
                "id": "pkg-lbl-1",
                "asset_type": "parking_restriction_label",
                "geometry": {"type": "Point", "coordinates": [-118.37595, 34.05101]},
                "normalized": {"cad_layer": "E-CURB-PKG-TEXT", "aci": 5},
                "attributes": {"label": l2},
            },
        ])
        self.assertIn("E-CURB-RED", dxf_txt)
        self.assertIn("E-CURB-PKG-TEXT", dxf_txt)
        self.assertIn("1HR PKG 8AM-6PM M-SAT", dxf_txt)
        self.assertNotIn("\n0\nCIRCLE\n", dxf_txt)

    def test_gap_resolution_layers_and_mutcd_arrow_contours(self) -> None:
        from pipeline.asset_inventory.gap_resolution_layers import (
            SpatialDedupeGrid,
            classify_bikeway,
            map_mly_sign_to_mutcd,
            mutcd_arrow_wgs84_polygon,
            parse_bikeway_feature,
            parse_bus_lane_feature,
            parse_metro_bus_stop,
            parse_tree_tooltip,
        )
        from pipeline.asset_inventory.export import export_dxf

        # SpatialDedupeGrid collapses duplicates inside radius_ft and keeps distinct sites
        g = SpatialDedupeGrid(15.0)
        self.assertTrue(g.add(-118.376000, 34.051000))
        self.assertFalse(g.add(-118.376010, 34.051005))  # ~3.5 ft away -> deduplicated
        self.assertTrue(g.add(-118.376100, 34.051000))   # ~30 ft away -> distinct

        # StreetsLA tree tooltip parser filters "Not Specified" and preserves real species
        sp1, bot1 = parse_tree_tooltip("Tree ID: 1\\nSpecies: Not Specified\\nBotanical Name: Not Specified")
        self.assertEqual((sp1, bot1), ("", ""))
        sp2, bot2 = parse_tree_tooltip("Tree ID: 2\\nSpecies: Jacaranda\\nBotanical Name: Jacaranda mimosifolia")
        self.assertEqual((sp2, bot2), ("Jacaranda", "Jacaranda mimosifolia"))

        # LA Metro bus stop normalizer
        bs = parse_metro_bus_stop({
            "attributes": {"STOPNUM": 1149, "STOPNAME": "1ST / MISSION", "LINE_DIR_1": " 30-E", "LINE_DIR_2": "720-W"},
            "geometry": {"x": -118.22761, "y": 34.047592},
        })
        self.assertIsNotNone(bs)
        self.assertEqual(bs["properties"]["agency"], "LA Metro")
        self.assertIn("30-E", bs["properties"]["label"])

        # Bikeway & Bus Priority Lane normalizers
        self.assertEqual(classify_bikeway("Protected Bike Lane"), "protected_bike_lane")
        self.assertEqual(classify_bikeway("Sharrowed Route"), "sharrow_route")
        bw = parse_bikeway_feature({
            "attributes": {"Bikeway_Type": "Protected Bike Lane", "Street": "MAIN ST"},
            "geometry": {"paths": [[[-118.245, 34.051], [-118.246, 34.052]]]},
        })
        self.assertEqual(bw["properties"]["kind"], "bikeway")
        self.assertEqual(bw["properties"]["bike_class"], "protected_bike_lane")
        bl = parse_bus_lane_feature({
            "attributes": {"Proj_Name": "Alvarado St", "Operation_Time": "7AM-10AM M-F"},
            "geometry": {"paths": [[[-118.275, 34.060], [-118.275, 34.065]]]},
        })
        self.assertEqual(bl["properties"]["kind"], "bus_lane")
        self.assertEqual(bl["properties"]["label"], "BUS ONLY")

        # Mapillary sign -> CA MUTCD mapping
        code, lbl = map_mly_sign_to_mutcd("regulatory--no-left-turn--g1")
        self.assertEqual(code, "R3-2")
        code2, lbl2 = map_mly_sign_to_mutcd("object--traffic-sign--front")
        self.assertEqual(code2, "SIGN")

        # Verified CA MUTCD Fig 3B-21(CA) / Caltrans A24A arrow polygon contour (closed ring, non-zero area)
        ring, akind, src = mutcd_arrow_wgs84_polygon(-118.376, 34.051, "marking--discrete--arrow--left", 90.0)
        self.assertIsNotNone(ring)
        self.assertEqual(akind, "left")
        self.assertEqual(ring[0], ring[-1])
        self.assertGreaterEqual(len(ring), 8)
        self.assertIn("MUTCD", src["standard"])

        # DXF exports street_tree on E-TREE and bus_stop on E-TRANSIT
        dxf_txt = export_dxf([
            {
                "id": "tree-1",
                "asset_type": "street_tree",
                "geometry": {"type": "Point", "coordinates": [-118.376, 34.051]},
                "normalized": {"cad_layer": "E-TREE", "aci": 3},
                "attributes": {},
            },
            {
                "id": "bus-1",
                "asset_type": "bus_stop",
                "geometry": {"type": "Point", "coordinates": [-118.375, 34.051]},
                "normalized": {"cad_layer": "E-TRANSIT", "aci": 30},
                "attributes": {"label": "BUS 720-W"},
            },
        ])
        self.assertIn("E-TREE", dxf_txt)
        self.assertIn("TREE", dxf_txt)
        self.assertIn("BUS 720-W", dxf_txt)

    def test_wave3_parity_closure_striping_tangent_snap_and_mobility_assets(self) -> None:
        from pipeline.asset_inventory.wave3_parity_closure import (
            map_wave3_sign,
            offset_double_yellow_wgs84,
            parse_bike_share,
            parse_crossing_guard,
            parse_insite_bench,
            parse_railroad_crossing,
            parse_slow_street,
            snap_heading_to_road_tangent,
        )

        # True 2-line parallel double yellow centerline (+/- 0.5 ft offset)
        pair = offset_double_yellow_wgs84([[-118.376, 34.051], [-118.375, 34.051]], half_gap_ft=0.5)
        self.assertIsNotNone(pair)
        self.assertEqual(len(pair), 2)
        self.assertNotEqual(pair[0][0][1], pair[1][0][1])

        # Tangent heading snapping preserves travel hemisphere while aligning exactly to roadway bearing
        self.assertAlmostEqual(snap_heading_to_road_tangent(82.0, 90.0), 90.0)
        self.assertAlmostEqual(snap_heading_to_road_tangent(258.0, 90.0), 270.0)
        self.assertAlmostEqual(snap_heading_to_road_tangent(355.0, 2.0), 2.0)

        # Wave 3 extra MUTCD sign codes
        self.assertEqual(map_wave3_sign("regulatory--parking-restrictions--g2")[0], "R7-1")
        self.assertEqual(map_wave3_sign("regulatory--end-of-school-zone--g1")[0], "S4-5")
        self.assertEqual(map_wave3_sign("warning--railroad-crossing--g1")[0], "W10-1")

        # Municipal mobility & safety parsers
        b_ok = parse_insite_bench({"attributes": {"STATUS": "Active: In service", "REF": "LA-1"}, "geometry": {"x": -118.4, "y": 34.1}})
        b_rem = parse_insite_bench({"attributes": {"STATUS": "Removed"}, "geometry": {"x": -118.4, "y": 34.1}})
        self.assertIsNotNone(b_ok)
        self.assertIsNone(b_rem)
        rr = parse_railroad_crossing({"attributes": {"System": "BNSF", "ROUTE_STRE": "FRENCH AV", "CROSS_STRE": "MARMION WY"}, "geometry": {"x": -118.2, "y": 34.1}})
        self.assertEqual(rr["properties"]["asset_type"], "railroad_crossing")
        cg = parse_crossing_guard({"attributes": {"SCHOOL": "92nd St ES"}, "geometry": {"x": -118.25, "y": 33.95}})
        self.assertEqual(cg["properties"]["asset_type"], "crossing_guard")
        bs = parse_bike_share({"attributes": {"Station": "7th & Flower"}, "geometry": {"x": -118.258, "y": 34.048}})
        self.assertEqual(bs["properties"]["asset_type"], "bike_share")
        ss = parse_slow_street({"attributes": {"Name": "S Westgate Ave"}, "geometry": {"paths": [[[-118.46, 34.04], [-118.45, 34.05]]]}})
        self.assertEqual(ss["properties"]["kind"], "slow_street")

    def test_exhaustive_driveways_alley_and_mapillary_3d_snap(self) -> None:
        from pipeline.asset_inventory.exhaustive_driveways import (
            SegmentSpatialIndex,
            _xy,
            cluster_3d_driveways,
            make_90deg_driveway_pair,
        )

        # Build a synthetic E-W curb at lat=34.050000 and BSW 10 ft north (~34.0500275)
        curb_idx = SegmentSpatialIndex(60.0)
        curb_idx.add_polyline_wgs84([[-118.3770, 34.050000], [-118.3750, 34.050000]])
        bsw_idx = SegmentSpatialIndex(60.0)
        bsw_idx.add_polyline_wgs84([[-118.3770, 34.0500275], [-118.3750, 34.0500275]])

        # Cluster two nearby 3D sightings (~6 ft apart) and one distinct driveway (~50 ft away)
        clusters = cluster_3d_driveways(
            [
                (-118.37600, 34.050012),
                (-118.37598, 34.050014),
                (-118.37580, 34.050012),
            ],
            cluster_radius_ft=16.0,
        )
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0][2], 2)

        # Snap cluster 0 to curb and raycast north to BSW (~10.0 ft)
        mx, my = _xy(clusters[0][0], clusters[0][1])
        hit = curb_idx.nearest_point_and_tangent(mx, my, 38.0)
        self.assertIsNotNone(hit)
        px, py, tx, ty, dist_ft = hit
        self.assertLess(dist_ft, 8.0)
        nx, ny = -ty, tx
        d_pos = bsw_idx.raycast_depth(px, py, nx, ny, 3.5, 22.0)
        d_neg = bsw_idx.raycast_depth(px, py, -nx, -ny, 3.5, 22.0)
        self.assertIsNotNone(d_pos)
        self.assertAlmostEqual(d_pos, 10.0, delta=0.5)
        self.assertIsNone(d_neg)

        # Emit exact LADOT part="side" + part="x" 90-degree driveway pair
        sf, xf = make_90deg_driveway_pair(px, py, tx, ty, nx, ny, 16.0, d_pos, "mly_3d_driveway")
        self.assertEqual(sf["properties"]["part"], "side")
        self.assertEqual(xf["properties"]["part"], "x")
        self.assertEqual(sf["properties"]["src"], "mly_3d_driveway")
        self.assertEqual(sf["geometry"]["type"], "MultiLineString")
        self.assertEqual(len(sf["geometry"]["coordinates"]), 2)
        self.assertEqual(len(xf["geometry"]["coordinates"]), 2)

    def test_standardized_curb_ramps_symmetric_templates_zero_irregular_wings(self) -> None:
        import math
        from pipeline.asset_inventory.standardized_curb_ramps import (
            PolylineCurbIndex,
            build_standardized_curb_ramp_xy,
        )

        def _d(a: tuple[float, float], b: tuple[float, float]) -> float:
            return math.hypot(b[0] - a[0], b[1] - a[1])

        # 1. Straight curb perpendicular ramp (10 ft sidewalk) -> RMP-PERP-SINGLE, 100% symmetric
        lns_p, fam_p, meta_p = build_standardized_curb_ramp_xy(0.0, 0.0, 1.0, 0.0, 0.0, 1.0, sw_width_ft=10.0, kappa_inv_ft=0.0)
        self.assertEqual(fam_p, "RMP-PERP-SINGLE")
        self.assertEqual(meta_p["w"], 4.0)
        self.assertEqual(meta_p["fw"], 8.0)
        self.assertEqual(meta_p["d"], 4.0)
        fl, tl, c0, tr, fr = lns_p[0]
        bl, br = lns_p[1][1], lns_p[1][2]
        self.assertAlmostEqual(_d(fl, tl), _d(tr, fr), places=6)
        self.assertAlmostEqual(_d(fl, bl), _d(fr, br), places=6)
        self.assertAlmostEqual(_d(tl, tr), _d(bl, br), places=6)

        # 2. Curved corner return (R=20 ft, kappa=0.05) -> RMP-DIAG-CORNER, symmetric arc lip, zero secant overhang
        lns_d, fam_d, meta_d = build_standardized_curb_ramp_xy(0.0, 0.0, 1.0, 0.0, 0.0, 1.0, sw_width_ft=10.0, kappa_inv_ft=0.05)
        self.assertEqual(fam_d, "RMP-DIAG-CORNER")
        fl, tl, c0, tr, fr = lns_d[0]
        bl, br = lns_d[1][1], lns_d[1][2]
        self.assertGreater(fl[1], 0.0)  # Arc bends strictly into sidewalk (never into street gutter!)
        self.assertAlmostEqual(fl[1], fr[1], places=6)
        self.assertAlmostEqual(_d(fl, bl), _d(fr, br), places=6)
        self.assertAlmostEqual(bl[1], br[1], places=6)  # Rear edge dead-straight parallel to tangent

        # 3. Narrow sidewalk (4.8 ft) -> RMP-PARALLEL (clean 3-bay 10 ft x 4.5 ft rectangle)
        lns_f, fam_f, meta_f = build_standardized_curb_ramp_xy(0.0, 0.0, 1.0, 0.0, 0.0, 1.0, sw_width_ft=4.8, kappa_inv_ft=0.0)
        self.assertEqual(fam_f, "RMP-PARALLEL")
        self.assertEqual(meta_f["fw"], 10.0)
        self.assertLess(meta_f["d"], 4.8)
        fl, tl, c0, tr, fr = lns_f[0]
        bl, br = lns_f[1][1], lns_f[1][2]
        self.assertAlmostEqual(_d(fl, tl), _d(tr, fr), places=6)
        self.assertAlmostEqual(_d(fl, bl), _d(fr, br), places=6)

        # 4. Smooth circular curb frame recovery via PolylineCurbIndex
        pidx = PolylineCurbIndex(60.0)
        arc = [(20.0 * math.cos(math.radians(a)), 20.0 * math.sin(math.radians(a))) for a in range(0, 91, 3)]
        pidx.add_polyline_xy(arc)
        mid_pt = (20.0 * math.cos(math.radians(45)), 20.0 * math.sin(math.radians(45)))
        sframe = pidx.smooth_curb_frame(mid_pt[0], mid_pt[1], max_dist_ft=10.0, half_window_ft=3.5)
        self.assertIsNotNone(sframe)
        self.assertLess(sframe[7], 0.05)

    def test_corridor_topology_closure_bsw_crosswalks_and_curb_snapping(self) -> None:
        from pipeline.asset_inventory.corridor_topology_closure import (
            build_curb_to_curb_crosswalk_geom,
            heal_back_sidewalk_segments,
            raycast_crosswalk_to_curbs,
        )
        from pipeline.asset_inventory.exhaustive_driveways import SegmentSpatialIndex

        # 1. Synthetic BSW with an L-corner gap (like top-right corner of T-intersection) + 24 ft driveway gap
        curb_idx = SegmentSpatialIndex(60.0)
        # Roadway curbs at y=0 (south) and x=0 (west) curving cleanly away from BSW at x=10, y=10
        curb_idx.segs = [(-80.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 80.0)]
        for si, (ax, ay, bx, by) in enumerate(curb_idx.segs):
            for gx in range(-2, 3):
                for gy in range(-2, 3):
                    curb_idx.grid[(gx, gy)].append(si)

        # Open L-corner gap between (10, 18) going south to (10, 10) and (18, 10) going west to (10, 10)
        # PLUS collinear 24-ft driveway gap between (40, 10) and (64, 10)
        bsw_segs = [
            (10.0, 60.0, 10.0, 18.0),
            (18.0, 10.0, 40.0, 10.0),
            (64.0, 10.0, 100.0, 10.0),
        ]
        bridges, stats = heal_back_sidewalk_segments(bsw_segs, curb_idx)
        self.assertEqual(stats["closed_l_corners"], 1)
        self.assertEqual(stats["closed_collinear_driveway_gaps"], 1)
        self.assertEqual(len(bridges), 3)  # 2 legs for L-corner + 1 bridge for driveway gap

        # 2. Crosswalk raycast spans full curb-to-curb width (e.g., curbs at -28 ft and +34 ft)
        cw_curb = SegmentSpatialIndex(60.0)
        cw_curb.segs = [(-28.0, -40.0, -28.0, 40.0), (34.0, -40.0, 34.0, 40.0)]
        for si in range(2):
            for gx in range(-2, 3):
                for gy in range(-2, 3):
                    cw_curb.grid[(gx, gy)].append(si)
        d_neg, d_pos, snapped = raycast_crosswalk_to_curbs(0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 22.0, cw_curb)
        self.assertTrue(snapped)
        self.assertAlmostEqual(d_neg, 28.0, delta=0.1)
        self.assertAlmostEqual(d_pos, 34.0, delta=0.1)

        bars = build_curb_to_curb_crosswalk_geom(0.0, 0.0, 1.0, 0.0, 0.0, 1.0, d_neg, d_pos, 5.0, "crosswalk")
        self.assertGreaterEqual(len(bars), 12)  # ~58 ft span / 4.2 ft pitch

    def test_master_corridor_spine_1d_curb_algebra_and_curvature_ban(self) -> None:
        import math
        from pipeline.asset_inventory.master_corridor_spine import (
            MasterCurbSpine,
            _shift_station_clear_of_intervals,
            interval_subtract,
            interval_union,
            menger_radius_ft,
        )

        # 1. Exact 1D curb interval union & subtraction (Rule R2: Red Curb minus Driveways & Metered Bays)
        red_raw = [(0.0, 200.0)]
        driveways = [(40.0, 60.0), (140.0, 158.0)]
        meters = [(70.0, 130.0)]
        excl = interval_union(driveways + meters)
        red_final = interval_subtract(red_raw, excl, min_len=5.0)
        self.assertEqual(red_final, [(0.0, 40.0), (60.0, 70.0), (130.0, 140.0), (158.0, 200.0)])

        # 2. Menger radius distinguishes R=20 ft curved corner return from straight curb (Rule R3)
        arc = [(20.0 * math.cos(math.radians(a)), 20.0 * math.sin(math.radians(a))) for a in range(0, 91, 5)]
        self.assertAlmostEqual(menger_radius_ft(arc[0], arc[9], arc[18]), 20.0, delta=0.05)
        self.assertGreater(menger_radius_ft((0.0, 0.0), (10.0, 0.0), (20.0, 0.0)), 1e6)

        # 3. MasterCurbSpine sub-slicing preserves exact curb vertices with 0.000 ft drift (Rule R1)
        spine = MasterCurbSpine(60.0)
        p_idx = spine.add_polyline_xy([(0.0, 0.0), (50.0, 0.0), (100.0, 0.0)])
        self.assertIsNotNone(p_idx)
        sub = spine.extract_subpolyline_xy(p_idx, 10.0, 80.0)
        self.assertEqual(sub, [(10.0, 0.0), (50.0, 0.0), (80.0, 0.0)])

        # 4. Station shifting clears driveway intervals cleanly (Rule R7)
        s_clr = _shift_station_clear_of_intervals(50.0, 200.0, [(40.0, 60.0)], pad=2.0)
        self.assertIsNotNone(s_clr)
        self.assertTrue(s_clr <= 38.0 or s_clr >= 62.0)

    def test_corridor_aerial_precision_engines(self) -> None:
        from pipeline.asset_inventory.corridor_aerial_precision import (
            build_raised_median_polygon_lines,
            build_scramble_x_coords,
            build_skewed_crosswalk_coords,
            parse_bus_lane_active_dirs,
            parse_ladot_161_marking,
        )

        # 1. Authoritative LADOT [161] Marking Type + Color + Control parser
        self.assertEqual(
            parse_ladot_161_marking({"TOOLTIP": "Crosswalk Color: White\\nControl Type: Signal\\nMarking Type: Standard", "Color": 0, "Control": 1}),
            ("crosswalk_std", "standard", "white", True),
        )
        self.assertEqual(
            parse_ladot_161_marking({"TOOLTIP": "Marking Type: Scramble", "Color": 0, "Control": 1}),
            ("crosswalk_scramble", "scramble", "white", True),
        )
        self.assertEqual(
            parse_ladot_161_marking({"TOOLTIP": "Marking Type: Continental", "Color": 1, "Control": 1, "CrossType": "Yellow Controlled Crosswalk"}),
            ("crosswalk", "continental", "yellow", True),
        )
        self.assertEqual(
            parse_ladot_161_marking({"TOOLTIP": "Marking Type: Decorative", "Color": 0, "Control": 1}),
            ("crosswalk_dec", "decorative", "white", True),
        )

        # 2. Directional curb-side bus priority lane parser
        self.assertEqual(parse_bus_lane_active_dirs(1, "NB At All Times"), {"NB"})
        self.assertEqual(parse_bus_lane_active_dirs(2, "EB/WB 7:00 AM - 9:00 AM"), {"EB", "WB"})

        # 3. Skewed curb-to-curb crosswalk geometry (Standard = 2 parallel lines; Continental = bars along out_dir)
        std_lns, e0, e1 = build_skewed_crosswalk_coords((0.0, 0.0), (50.0, 20.0), (0.0, 1.0), "crosswalk_std", "standard")
        self.assertEqual(len(std_lns), 2)
        cont_lns, _, _ = build_skewed_crosswalk_coords((0.0, 0.0), (50.0, 20.0), (0.0, 1.0), "crosswalk", "continental")
        self.assertGreaterEqual(len(cont_lns), 10)
        dec_lns, _, _ = build_skewed_crosswalk_coords((0.0, 0.0), (50.0, 0.0), (0.0, 1.0), "crosswalk_dec", "decorative")
        self.assertEqual(len(dec_lns), 4)

        # 4. Diagonal Pedestrian Scramble "X" reconstruction from 4 perimeter crosswalks
        perim = [
            {"e0": (-35.0, 35.0), "e1": (35.0, 35.0)},
            {"e0": (35.0, 35.0), "e1": (35.0, -35.0)},
            {"e0": (35.0, -35.0), "e1": (-35.0, -35.0)},
            {"e0": (-35.0, -35.0), "e1": (-35.0, 35.0)},
        ]
        x_lines = build_scramble_x_coords(perim, 0.0, 0.0)
        self.assertEqual(len(x_lines), 4)  # 2 diagonal pairs = 4 lines

        # 5. Rounded-nose raised median curb loop
        med_loop = build_raised_median_polygon_lines([(0.0, 0.0), (120.0, 0.0)], half_width_ft=3.75)
        self.assertIsNotNone(med_loop)
        self.assertGreaterEqual(len(med_loop), 12)

    def test_charter_20261207_observed_ramps_arcs_romans_and_verification(self) -> None:
        import math
        from pipeline.asset_inventory.curb_return_arcs import (
            extract_curb_returns_from_polyline_xy,
            fit_circular_arc_primitive,
        )
        from pipeline.asset_inventory.exhaustive_driveways import SegmentSpatialIndex, _ll
        from pipeline.asset_inventory.export import CAD_TEXT_HEIGHT, CAD_TEXT_STYLE, export_blocklab_transfer, export_dxf
        from pipeline.asset_inventory.observed_curb_ramps import classify_observed_ramp_polygon_xy
        from pipeline.asset_inventory.standardized_curb_ramps import PolylineCurbIndex

        # 1. Observed curb ramp preserves REAL asymmetric wings & skips standard_plan_label when unmatched!
        curb_idx = SegmentSpatialIndex(60.0)
        curb_idx.add_polyline_wgs84([_ll(-40.0, 0.0), _ll(40.0, 0.0)])
        pidx = PolylineCurbIndex(60.0)
        pidx.add_polyline_xy([(-40.0, 0.0), (40.0, 0.0)])
        bsw_idx = SegmentSpatialIndex(60.0)
        bsw_idx.add_polyline_wgs84([_ll(-40.0, 12.0), _ll(40.0, 12.0)])

        # Asymmetric ramp: left flare 4.5 ft, right flare 1.0 ft -> wing_asymmetry = 3.5 ft (> 1.0 ft) -> NO S-442-5 label!
        asym_ring = [(-6.5, 0.0), (3.0, 0.0), (2.0, 5.0), (-2.0, 5.0), (-6.5, 0.0)]
        rec_asym = classify_observed_ramp_polygon_xy(asym_ring, curb_idx, pidx, bsw_idx)
        self.assertIsNotNone(rec_asym)
        self.assertGreater(rec_asym["wing_asymmetry_ft"], 2.0)
        self.assertIsNone(rec_asym["standard_plan_label"])
        self.assertAlmostEqual(rec_asym["observed_width_ft"], 9.5, delta=0.2)

        # Standard-matching symmetric ramp: throat 4.0 ft, depth 5.0 ft, left=2.0 ft, right=2.0 ft -> S-442-5 matched!
        sym_ring = [(-4.0, 0.0), (4.0, 0.0), (2.0, 5.0), (-2.0, 5.0), (-4.0, 0.0)]
        rec_sym = classify_observed_ramp_polygon_xy(sym_ring, curb_idx, pidx, bsw_idx)
        self.assertIsNotNone(rec_sym)
        self.assertLessEqual(rec_sym["wing_asymmetry_ft"], 0.5)
        self.assertIn("S-442-5", rec_sym["standard_plan_label"] or "")

        # 2. True circular-arc curb return fitter (R = 23.4 ft non-standard -> exact radius preserved, no forced std label!)
        r_true = 23.4
        arc_pts = [(r_true * math.cos(math.radians(a)), r_true * math.sin(math.radians(a))) for a in range(0, 91, 10)]
        prim = fit_circular_arc_primitive(arc_pts, tan_in_vec=(0.0, 1.0), tan_out_vec=(-1.0, 0.0))
        self.assertIsNotNone(prim)
        self.assertAlmostEqual(prim["radius_ft"], r_true, delta=0.15)
        self.assertLessEqual(prim["rms_ft"], 0.05)
        self.assertFalse(prim["non_tangent"])
        self.assertEqual(prim["standard_plan_label"], "")  # 23.4 ft is > 1.0 ft from 20 and 25 ft!
        self.assertAlmostEqual(abs(prim["bulge"]), math.tan(math.pi / 8.0), delta=0.02)

        # Polyline with straight approaches + curved corner extracts true arc
        full_poly = [(r_true, -40.0), (r_true, -10.0)] + arc_pts + [(-10.0, r_true), (-40.0, r_true)]
        extracted = extract_curb_returns_from_polyline_xy(full_poly)
        self.assertEqual(len(extracted), 1)
        self.assertAlmostEqual(extracted[0]["radius_ft"], r_true, delta=0.25)

        # 3. CAD DXF export enforces ROMANS (romans.shx) at height 3.25 + true DXF ARC entity!
        assets = [
            {
                "id": "s1", "asset_type": "mutcd_sign", "confidence": 0.9,
                "geometry": {"type": "Point", "coordinates": [-118.437, 34.0498]},
                "attributes": {"mutcd_code": "R2-1"},
                "normalized": {"cad_layer": "E-SIGN", "aci": 7, "linetype": "CONTINUOUS"},
            },
            {
                "id": "a1", "asset_type": "curb_return", "confidence": 0.95,
                "geometry": {"type": "LineString", "coordinates": [[-118.437, 34.0498], [-118.4369, 34.0499]]},
                "attributes": {
                    "primitive": "arc", "center_lon": -118.437, "center_lat": 34.0499,
                    "radius_ft": 23.4, "start_angle_deg": 270.0, "end_angle_deg": 0.0,
                },
                "normalized": {"cad_layer": "E-CURB", "aci": 4, "linetype": "CONTINUOUS", "primitive": "arc"},
            },
        ]
        dxf = export_dxf(assets, local_origin=True)
        self.assertIn("romans.shx", dxf)
        self.assertIn("$TEXTSTYLE\n7\nROMANS", dxf)
        self.assertIn("$TEXTSIZE\n40\n3.2500", dxf)
        self.assertIn("\n7\nROMANS\n", dxf)
        self.assertIn("\n40\n3.2500\n", dxf)
        self.assertIn("\n0\nARC\n", dxf)
        tr = export_blocklab_transfer(assets)
        self.assertEqual(tr["textStyle"], CAD_TEXT_STYLE)
        self.assertEqual(tr["textHeight"], CAD_TEXT_HEIGHT)

    def test_handoff_d_primitives_aerial_dxf_and_gsv_budget(self) -> None:
        import math
        from pipeline.asset_inventory.aerial_markings_la import _trim_polyline_ends_ft
        from pipeline.asset_inventory.curb_face_primitives import (
            LA_DATUM_DX_FT,
            LA_DATUM_DY_FT,
            close_curb_endpoint_gaps_xy,
            decompose_curb_polyline_to_primitives_xy,
            prune_straight_run_xy,
            shift_geom_nad83_to_itrf_wgs84,
        )
        from pipeline.asset_inventory.dxf_10_sites_export import LAYER_SPEC, TEST_SITES_10
        from pipeline.asset_inventory.gsv_targeted_verify import (
            HARD_CAP_USD,
            STOP_CAP_USD,
            plan_targeted_sv_pass,
            read_running_total_usd,
            reserve_batch_budget,
        )
        from pipeline.asset_inventory.handoff_d_layers import G4_VERIFICATION_VALUES

        # 1. Datum shift matches NGS NAD83(2011) -> ITRF2014(2020.1) in LA County (~3.6 ft WNW)
        self.assertAlmostEqual(LA_DATUM_DX_FT, -3.15, places=2)
        self.assertAlmostEqual(LA_DATUM_DY_FT, 1.75, places=2)
        sh = shift_geom_nad83_to_itrf_wgs84({"type": "Point", "coordinates": [-118.3090, 34.0617]})
        self.assertLess(sh["coordinates"][0], -118.3090)
        self.assertGreater(sh["coordinates"][1], 34.0617)

        # 2. Straight-run pruning eliminates redundant collinear vertices & <2ft micro-segments
        collinear = [(0.0, 0.0), (1.0, 0.01), (10.0, 0.0), (25.0, 0.02), (50.0, 0.0)]
        pruned = prune_straight_run_xy(collinear)
        self.assertEqual(len(pruned), 2)
        self.assertEqual(pruned[0], (0.0, 0.0))
        self.assertEqual(pruned[-1], (50.0, 0.0))

        # 3. Closed curb island with 4 returns decomposes into lines + 4 circular arcs without splitting a return
        r = 20.0
        ring = []
        corners = [
            (80.0 - r, 40.0 - r, 0, 90),
            (r, 40.0 - r, 90, 180),
            (r, r, 180, 270),
            (80.0 - r, r, 270, 360),
        ]
        for cx, cy, a0, a1 in corners:
            for a in range(a0, a1 + 1, 15):
                ring.append((cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a))))
        ring.append(ring[0])
        prims = decompose_curb_polyline_to_primitives_xy(ring)
        arcs = [p for p in prims if p["primitive"] == "arc"]
        self.assertEqual(len(arcs), 4)
        for a in arcs:
            self.assertAlmostEqual(a["arc"]["radius_ft"], r, delta=0.2)
            self.assertLessEqual(a["arc"]["rms_ft"], 0.05)

        # 4. Endpoint gap closure closes 1.5 ft gaps cleanly
        closed_polys, gstats = close_curb_endpoint_gaps_xy([
            [(0.0, 0.0), (40.0, 0.0)],
            [(41.5, 0.0), (80.0, 0.0)],
        ])
        self.assertEqual(len(closed_polys), 1)
        self.assertGreaterEqual(gstats.get("endpoint_pairs_closed", 0), 1)

        # 5. Intersection-box lane-line trim trims 6 ft off both ends cleanly
        trimmed = _trim_polyline_ends_ft([(0.0, 0.0), (100.0, 0.0)], trim_ft=6.0)
        self.assertAlmostEqual(trimmed[0][0], 6.0, places=3)
        self.assertAlmostEqual(trimmed[-1][0], 94.0, places=3)
        self.assertEqual(_trim_polyline_ends_ft([(0.0, 0.0), (20.0, 0.0)], trim_ft=6.0), [])

        # 6. G4 canonical verification enum + 10 DXF sites + clean E-CURB layer naming
        self.assertEqual(
            G4_VERIFICATION_VALUES,
            {"observed_aerial", "observed_streetview", "agency_record_confirmed", "agency_record", "rule_inferred", "not_visible", "conflict"},
        )
        self.assertEqual(len(TEST_SITES_10), 10)
        curb_layers = [nm for nm, _ in LAYER_SPEC if "CURB" in nm.upper()]
        self.assertEqual(curb_layers, ["E-CURB"])

        # 7. Google Street View spend cap ($130 hard / $117 90% stop) + ledger pre-write
        self.assertEqual(HARD_CAP_USD, 130.0)
        self.assertAlmostEqual(STOP_CAP_USD, 117.0, places=2)
        with tempfile.TemporaryDirectory() as td:
            led = str(Path(td) / "google_usage_ledger.csv")
            ok1, c1, tot1 = reserve_batch_budget(led, "static_street_view", 1000, "test_batch_1")
            self.assertTrue(ok1)
            self.assertAlmostEqual(c1, 7.0, places=4)
            self.assertAlmostEqual(tot1, 7.0, places=4)
            self.assertAlmostEqual(read_running_total_usd(led), 7.0, places=4)
            # Exceeding 90% stop threshold ($117) must be blocked cleanly BEFORE spending!
            ok2, _c2, tot2 = reserve_batch_budget(led, "static_street_view", 16000, "would_exceed_cap")
            self.assertFalse(ok2)
            self.assertAlmostEqual(tot2, 7.0, places=4)
            plan = plan_targeted_sv_pass([{"lon": -118.3, "lat": 34.05}], led)
            self.assertIn(plan["status"], ("blocked_missing_env_key", "ready"))

    def test_handoff_f_open_ramps_blocks_and_crosswalk_snap(self) -> None:
        from pyproj import Transformer
        from shapely.geometry import LineString, Point
        from shapely.strtree import STRtree

        from pipeline.asset_inventory.handoff_d_layers import (
            ASSET_BLOCK_MAP,
            _open_ramp_without_curb_edge_ft,
        )
        from pipeline.asset_inventory.intersection_lane_model import (
            ARROW_BLOCK_MAP,
            _convert_arrows_and_legends_to_blocks,
            _snap_line_ends_to_curb,
        )

        to_ft = Transformer.from_crs(4326, 2229, always_xy=True)
        to_ll = Transformer.from_crs(2229, 4326, always_xy=True)
        ox, oy = to_ft.transform(-118.3090, 34.0617)

        def ll(dx: float, dy: float) -> list[float]:
            lo, la = to_ll.transform(ox + dx, oy + dy)
            return [lo, la]

        # 1. M7 open-bottom curb ramp: bottom edge on curb is removed, open U touches curb within <= 0.1 ft!
        curb = LineString([(ox - 40.0, oy), (ox + 160.0, oy)])
        curb_tree = STRtree([curb])
        closed_ramp = {"type": "LineString", "coordinates": [ll(-5, 0), ll(5, 0), ll(3, 5), ll(-3, 5), ll(-5, 0)]}
        open_ll = _open_ramp_without_curb_edge_ft(closed_ramp, curb_tree, [curb])
        self.assertIsNotNone(open_ll)
        assert open_ll is not None
        open_ls = LineString([to_ft.transform(c[0], c[1]) for c in open_ll])
        self.assertFalse(open_ls.is_ring, "M7c: ramp must be open linework, never a closed ring")
        self.assertLess(open_ls.intersection(curb.buffer(0.4)).length, 1.8, "M7a: zero bottom edge on curb")
        self.assertLessEqual(open_ls.distance(curb), 0.2, "M7b: ramp must touch curb within 1 ft")

        # 2. M4c two-line crosswalk ends snap cleanly onto curb face (<= 0.1 ft)
        curb_n = LineString([(ox - 40.0, oy + 40.0), (ox + 160.0, oy + 40.0)])
        ct2 = STRtree([curb, curb_n])
        short_xw = LineString([(ox, oy + 2.5), (ox, oy + 37.5)])
        snapped_xw = _snap_line_ends_to_curb(short_xw, ct2, [curb, curb_n])
        self.assertLessEqual(Point(snapped_xw.coords[0]).distance(curb), 0.1)
        self.assertLessEqual(Point(snapped_xw.coords[-1]).distance(curb_n), 0.1)

        # 3. M1a/M2/M3 arrow block reference conversion: left arrow in Lane 1 emits Point+block+rot; wrong-side dropped!
        dy_line = LineString([(ox, oy + 19.0), (ox + 160.0, oy + 19.0)])
        lane_line = LineString([(ox, oy + 30.0), (ox + 160.0, oy + 30.0)])
        stop_bar = LineString([(ox, oy + 19.0), (ox, oy + 40.0)])
        long_items = [(dy_line, "double_yellow"), (lane_line, "lane_line")]
        long_tree = STRtree([l[0] for l in long_items])
        stop_tree = STRtree([stop_bar])

        # Valid left arrow in WB Lane 1 (north of DYCL at y=+24.5, heading west toward stop bar at x=0)
        good_arrow = {"geometry": {"type": "Point", "coordinates": ll(45.0, 24.5)}, "properties": {"kind": "mutcd_arrow", "arrow_kind": "left"}}
        # Bad left arrow on wrong (south) side of DYCL at y=+13.0 (lane width = 19.0 ft -> exercises M3b!)
        bad_arrow = {"geometry": {"type": "Point", "coordinates": ll(45.0, 13.0)}, "properties": {"kind": "mutcd_arrow", "arrow_kind": "left"}}
        out_a, _out_l, st = _convert_arrows_and_legends_to_blocks(
            [good_arrow, bad_arrow], [], ct2, [curb, curb_n], long_tree, long_items,
            stop_tree, [stop_bar], None, [], None, [],
        )
        self.assertEqual(len(out_a), 1)
        self.assertEqual(out_a[0]["geometry"]["type"], "Point")
        self.assertEqual(out_a[0]["properties"]["block"], ARROW_BLOCK_MAP["left"])
        self.assertAlmostEqual(out_a[0]["properties"]["rot"], 180.0, delta=2.0)
        self.assertGreaterEqual(st.get("arrow_dropped_m3_left_violation", 0), 1)

        # 4. M1c roadside block catalog covers all standard street assets
        for req_at in ("mutcd_sign", "traffic_signal_head", "fire_hydrant", "utility_pole", "streetlight", "street_tree"):
            self.assertIn(req_at, ASSET_BLOCK_MAP)

    def test_handoff_g_sign_codes_street_labels_and_g7_plain_cards(self) -> None:
        from pipeline.asset_inventory.handoff_g_gates import (
            SIGN_CODE_RE,
            plain_sign_asset_name,
            stamp_g7_on_props,
            title_case_street_name,
        )

        # G5 / M10a: authentic MUTCD codes pass; generic SIGN / GUIDE / D-SIGN fail
        for good in ("R1-1", "R2-1 (35)", "W11-2", "R30A(CA)", "S1-1", "OM3-R"):
            self.assertIsNotNone(SIGN_CODE_RE.match(good), f"Expected valid code: {good}")
        for bad in ("", "SIGN", "GUIDE", "D-SIGN", "POST", "UNKNOWN"):
            self.assertIsNone(SIGN_CODE_RE.match(bad), f"Expected rejection for non-code: {bad}")

        # G6: Title Case street names with spelled-out suffixes
        self.assertEqual(title_case_street_name("W WILSHIRE BLVD"), "W Wilshire Boulevard")
        self.assertEqual(title_case_street_name("W 6TH ST"), "W 6th Street")
        self.assertEqual(title_case_street_name("S LA CIENEGA BLVD"), "S La Cienega Boulevard")
        self.assertEqual(title_case_street_name("N VERMONT AVE"), "N Vermont Avenue")

        # G7: Plain selection-card fields (`asset`, `basis`, `img_date`, plain `src`) + raw code moved to `debug`
        p_stop = stamp_g7_on_props("markings", {"kind": "limit_line", "src": "lariac6_2020", "verification": "observed_aerial"})
        self.assertEqual(p_stop["asset"], "Stop bar")
        self.assertEqual(p_stop["basis"], "aerial")
        self.assertIn("LARIAC6", p_stop["src"])
        self.assertEqual(p_stop["debug"], "lariac6_2020")
        self.assertEqual(p_stop["img_date"], "2020-02")

        p_sign = stamp_g7_on_props("physical_assets", {"asset_type": "mutcd_sign", "codes": "R1-1", "src": "mapillary_v4_3d", "verification": "observed_streetview"})
        self.assertEqual(p_sign["asset"], "Stop sign")
        self.assertEqual(p_sign["basis"], "street_view")
        self.assertEqual(plain_sign_asset_name("R2-1 (35)"), "Speed limit sign")

    def test_handoff_i_compass_sign_facing_all_cardinals(self) -> None:
        from shapely.geometry import LineString
        from pipeline.asset_inventory.handoff_i_facing_dedup import compute_sign_compass_facing

        ns_street = LineString([(0.0, 0.0), (0.0, 200.0)])
        ew_street = LineString([(0.0, 0.0), (200.0, 0.0)])

        # I1 canonical example: stop sign for NORTHBOUND traffic stands on EAST side (x=+25) -> facing = 180 (South), rot = 90!
        f_nb, r_nb, s_nb = compute_sign_compass_facing(25.0, 100.0, ns_street)
        self.assertAlmostEqual(f_nb, 180.0, delta=0.5)
        self.assertAlmostEqual(r_nb, 90.0, delta=0.5)
        self.assertEqual(s_nb, "right")
        self.assertAlmostEqual((270.0 - f_nb) % 360.0, r_nb, delta=0.5)

        # Southbound traffic stands on WEST side (x=-25) -> facing = 0 (North), rot = 270
        f_sb, r_sb, s_sb = compute_sign_compass_facing(-25.0, 100.0, ns_street)
        self.assertAlmostEqual(f_sb, 0.0, delta=0.5)
        self.assertAlmostEqual(r_sb, 270.0, delta=0.5)
        self.assertEqual(s_sb, "right")

        # Eastbound traffic stands on SOUTH side (y=-25) -> facing = 270 (West), rot = 0
        f_eb, r_eb, s_eb = compute_sign_compass_facing(100.0, -25.0, ew_street)
        self.assertAlmostEqual(f_eb, 270.0, delta=0.5)
        self.assertAlmostEqual(r_eb, 0.0, delta=0.5)
        self.assertEqual(s_eb, "right")

        # Westbound traffic stands on NORTH side (y=+25) -> facing = 90 (East), rot = 180
        f_wb, r_wb, s_wb = compute_sign_compass_facing(100.0, 25.0, ew_street)
        self.assertAlmostEqual(f_wb, 90.0, delta=0.5)
        self.assertAlmostEqual(r_wb, 180.0, delta=0.5)
        self.assertEqual(s_wb, "right")

        # Median sign within 6 ft of centerline carries side='median'
        _, _, s_med = compute_sign_compass_facing(2.0, 100.0, ns_street)
        self.assertEqual(s_med, "median")


if __name__ == "__main__":
    unittest.main()






