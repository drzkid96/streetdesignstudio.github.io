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
            self.assertEqual(counts["verified_fh:gsv_mly_cv"], 1)
            self.assertEqual(counts["verified_fh:gsv_cv"], 1)
            self.assertEqual(counts["verified_fh:gsv_veh_occ"], 1)
            self.assertEqual(counts["verified_fh:gsv_meta_only"], 1)
            self.assertEqual(counts["verified_fh:ladwp_parkway"], 1)
            self.assertEqual(counts["verified_sig_head:gsv_cv"], 1)
            self.assertEqual(counts["verified_stop_sign:gsv_cv"], 1)


if __name__ == "__main__":
    unittest.main()

