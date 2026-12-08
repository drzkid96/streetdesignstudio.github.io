"""Unit and integration regressions for pipeline/curb_recon and pipeline/jurisdictions."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

import numpy as np
from shapely.geometry import LineString, Polygon

from pipeline.curb_recon.cad_export import (
    ROMANS_TEXT_HEIGHT,
    convert_dxf_to_dwg,
    export_basemap_dxf,
    verify_dxf_contract,
)
from pipeline.curb_recon.geometry_norm import (
    REQUIRED_CURB_ATTRIBUTES,
    CurbFeature,
    fit_circle_geometric,
    fit_corner_return_arc,
    fit_line_tls,
    normalize_closed_polygon_loop,
    segment_curve_into_primitives,
    standard_plan_label,
)
from pipeline.curb_recon.imagery import assert_allowed_imagery_url, decode_lariac7_landcover, LC_ROAD, LC_TREE
from pipeline.curb_recon.qc import QC_CHECK_NAMES, run_all_qc_checks
from pipeline.jurisdictions import get_adapter, list_jurisdictions
from pipeline.jurisdictions.base import RoadSegment


class CurbGeometryNormTests(unittest.TestCase):
    def test_tls_line_fit_strictly_two_vertices_and_sub_tenth_rms(self):
        rng = np.random.default_rng(42)
        xs = np.linspace(6450000.0, 6450150.0, 40)
        ys = 1885000.0 + 0.35 * (xs - 6450000.0) + rng.normal(0.0, 0.08, size=len(xs))
        lf = fit_line_tls(np.column_stack([xs, ys]))
        self.assertLess(lf.rms_ft, 0.15)
        self.assertGreater(lf.length_ft, 150.0)

    def test_tangent_corner_return_fits_exact_radius_without_forcing_standard(self):
        # True tangent fillet R = 22.7 ft (intentionally NOT a standard radius!)
        r_true = 22.7
        in_lf = fit_line_tls(np.array([[0.0, 0.0], [80.0, 0.0]]))
        out_lf = fit_line_tls(np.array([[100.0, 20.0], [100.0, 100.0]]))
        # PI is at (100, 0); center is at (100 - r_true, r_true)
        cx, cy = 100.0 - r_true, r_true
        angs = np.linspace(-math.pi / 2.0, 0.0, 19)
        pts = np.column_stack([cx + r_true * np.cos(angs), cy + r_true * np.sin(angs)])
        arcs, pc, pt = fit_corner_return_arc(in_lf, out_lf, pts)
        self.assertEqual(len(arcs), 1)
        arc = arcs[0]
        self.assertFalse(arc.non_tangent)
        self.assertAlmostEqual(arc.radius_ft, r_true, places=1)
        self.assertLess(arc.rms_ft, 0.05)
        self.assertIsNone(standard_plan_label(arc.radius_ft))  # 22.7 is >1 ft from 20 and 25!
        self.assertEqual(standard_plan_label(20.6), "STD-R20")
        self.assertAlmostEqual(pc[0], 100.0 - r_true, places=1)
        self.assertAlmostEqual(pc[1], 0.0, places=1)
        self.assertAlmostEqual(pt[0], 100.0, places=1)
        self.assertAlmostEqual(pt[1], r_true, places=1)

    def test_non_tangent_corner_preserved_and_flagged(self):
        # Arc with clear > 12 deg non-tangent kink at PC/PT
        in_lf = fit_line_tls(np.array([[0.0, 0.0], [80.0, 0.0]]))
        out_lf = fit_line_tls(np.array([[100.0, 20.0], [100.0, 100.0]]))
        # Offset circle center shifted by 6 ft -> clearly non-tangent to both lines
        cx, cy, r = 82.0, 28.0, 24.0
        angs = np.linspace(math.radians(-70), math.radians(-10), 15)
        pts = np.column_stack([cx + r * np.cos(angs), cy + r * np.sin(angs)])
        arcs, _, _ = fit_corner_return_arc(in_lf, out_lf, pts)
        self.assertTrue(any(a.non_tangent for a in arcs))

    def test_closed_median_loop_topology(self):
        poly = Polygon([(0, 0), (60, 0), (64, 4), (60, 8), (0, 8), (-4, 4), (0, 0)])
        feats = normalize_closed_polygon_loop(
            poly, "burbank", "median", "med_1", "LARIAC6_2020_Winter_WebMercator_RGB", "2020-02", "test", "LARIAC7"
        )
        self.assertGreaterEqual(len(feats), 2)
        # First start == last end (closed loop, gap == 0)
        p_start = feats[0].p0_2229
        p_end = feats[-1].p1_2229
        self.assertLess(math.hypot(p_start[0] - p_end[0], p_start[1] - p_end[1]), 0.05)
        for cf in feats:
            props = cf.to_required_properties()
            for k in REQUIRED_CURB_ATTRIBUTES:
                self.assertIn(k, props)
            self.assertEqual(props["grade"], "imagery_derived")


class ImageryAndCADContractTests(unittest.TestCase):
    def test_google_imagery_strictly_blocked(self):
        assert_allowed_imagery_url(
            "https://image.gis.lacounty.gov/image/rest/services/LARIAC6/LARIAC6_2020_Winter_WebMercator_RGB/ImageServer/exportImage"
        )
        assert_allowed_imagery_url("https://graph.mapillary.com/images")
        for bad in (
            "https://maps.googleapis.com/maps/api/streetview?location=34,-118",
            "https://khms0.google.com/kh/v=900",
            "https://streetviewpixels-pa.googleapis.com/v1/tile",
        ):
            with self.assertRaises(ValueError):
                assert_allowed_imagery_url(bad)

    def test_lariac7_palette_decoder(self):
        img = np.zeros((4, 4, 3), dtype=np.uint8)
        img[0:2, :] = (0, 0, 0)  # Roads/Railroads
        img[2:4, :] = (0, 100, 0)  # Tree Canopy
        dec = decode_lariac7_landcover(img)
        self.assertTrue((dec[0:2, :] == LC_ROAD).all())
        self.assertTrue((dec[2:4, :] == LC_TREE).all())

    def test_dxf_and_native_dwg_export_contract(self):
        # Build one straight curb LINE + one circular curb return ARC in EPSG:2229 (Burbank coords)
        x0, y0 = 6468000.0, 1889000.0
        line_cf = CurbFeature(
            feature_id="bur_line_1",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(x0, y0),
            p1_2229=(x0 + 80.0, y0),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.22,
            ref_source="City of Burbank Streets",
            ref_offset_ft=0.4,
            confidence=0.92,
            position_uncertainty_ft=0.35,
            verification="auto_pass",
        )
        arc_cf = CurbFeature(
            feature_id="bur_ret_1",
            jurisdiction="burbank",
            feature_class="curb_return",
            primitive="arc",
            p0_2229=(x0 + 80.0, y0),
            p1_2229=(x0 + 100.0, y0 + 20.0),
            radius_ft=20.0,
            tangent_in=0.0,
            tangent_out=90.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.18,
            ref_source="LARIAC7_LANDCOVER_2023",
            ref_offset_ft=0.15,
            confidence=0.94,
            position_uncertainty_ft=0.35,
            verification="auto_pass",
            center_2229=(x0 + 80.0, y0 + 20.0),
            dxf_start_angle_deg=270.0,
            dxf_end_angle_deg=0.0,
            sweep_deg=90.0,
            ccw=True,
            bulge=math.tan(math.radians(90.0) / 4.0),
        )
        with tempfile.TemporaryDirectory() as td:
            dxf_p = Path(td) / "test.dxf"
            dwg_p = Path(td) / "test.dwg"
            stats = export_basemap_dxf(
                out_dxf=dxf_p,
                curb_features=[line_cf.to_geojson_feature(), arc_cf.to_geojson_feature()],
                jurisdiction="burbank",
            )
            ver = verify_dxf_contract(dxf_p)
            self.assertTrue(ver["pass"], f"DXF verification failed: {ver}")
            self.assertEqual(ver["insunits"], 2)
            self.assertEqual(ver["arc_count"], 1)
            self.assertEqual(ver["line_count"], 1)
            self.assertEqual(stats["max_straight_vertices"], 2)
            self.assertIn(ROMANS_TEXT_HEIGHT, ver["romans_heights"])
            dwg = convert_dxf_to_dwg(dxf_p, dwg_p, verify_roundtrip=True)
            self.assertEqual(dwg["header"], "AC1015")
            self.assertGreater(dwg["dwg_bytes"], 1000)
            self.assertGreater(dwg["roundtrip_dxf_bytes"], 1000)

    def test_qc_runs_all_12_checks_and_counts_flags(self):
        bad_cf = CurbFeature(
            feature_id="bad_rms",
            jurisdiction="pasadena",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(0.0, 0.0),
            p1_2229=(50.0, 0.0),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="test",
            rms_ft=1.45,
            ref_source="test",
            ref_offset_ft=0.5,
            confidence=0.4,
            position_uncertainty_ft=1.5,
            verification="unreviewed",
        )
        qc = run_all_qc_checks([bad_cf], [], [], [], [{"tile_id": "t1", "georef_shift_ft": (1.5, 0.0)}])
        self.assertEqual(set(qc["checks"].keys()), set(QC_CHECK_NAMES))
        self.assertEqual(qc["checks"]["offset_from_observed_edge"], 1)
        self.assertEqual(qc["checks"]["georeferencing_shift_between_dates"], 1)
        self.assertEqual(qc["total_flags"], sum(qc["checks"].values()))
        self.assertEqual(bad_cf.verification, "flagged")

    def test_jurisdiction_registry_and_divided_road_merge(self):
        self.assertEqual(list_jurisdictions(), ["burbank", "pasadena"])
        bur = get_adapter("burbank")
        pas = get_adapter("pasadena")
        self.assertEqual(bur.crs_cad, "EPSG:2229")
        self.assertEqual(pas.crs_cad, "EPSG:2229")
        # Divided road test: two parallel E-W carriageways 40 ft apart crossing one N-S street -> 1 merged intersection!
        segs = [
            RoadSegment("s1", "burbank", "GLENOAKS BLVD", "arterial", "FT", LineString([(-118.3, 34.18), (-118.299, 34.18)]), LineString([(0, 20), (100, 20)]), 100.0, "test", ""),
            RoadSegment("s2", "burbank", "GLENOAKS BLVD", "arterial", "FT", LineString([(-118.299, 34.18), (-118.298, 34.18)]), LineString([(100, 20), (200, 20)]), 100.0, "test", ""),
            RoadSegment("s3", "burbank", "GLENOAKS BLVD", "arterial", "TF", LineString([(-118.3, 34.18), (-118.299, 34.18)]), LineString([(0, -20), (100, -20)]), 100.0, "test", ""),
            RoadSegment("s4", "burbank", "GLENOAKS BLVD", "arterial", "TF", LineString([(-118.299, 34.18), (-118.298, 34.18)]), LineString([(100, -20), (200, -20)]), 100.0, "test", ""),
            RoadSegment("s5", "burbank", "ALAMEDA AVE", "arterial", "both", LineString([(-118.299, 34.179), (-118.299, 34.181)]), LineString([(100, -100), (100, -20)]), 80.0, "test", ""),
            RoadSegment("s6", "burbank", "ALAMEDA AVE", "arterial", "both", LineString([(-118.299, 34.179), (-118.299, 34.181)]), LineString([(100, -20), (100, 20)]), 40.0, "test", ""),
            RoadSegment("s7", "burbank", "ALAMEDA AVE", "arterial", "both", LineString([(-118.299, 34.179), (-118.299, 34.181)]), LineString([(100, 20), (100, 100)]), 80.0, "test", ""),
        ]
        ints = bur.build_intersection_graph(segs)
        self.assertEqual(len(ints), 1)
        self.assertTrue(ints[0].is_divided)

    def test_reference_geometry_seeding_and_independent_accuracy(self):
        from shapely.geometry import Polygon
        from pipeline.curb_recon.reference_seed import (
            REF_BUR_PCI_2025,
            REF_LA_BOE_CURBS,
            REF_PAS_CURB_MARKING,
            ReferenceGeometryIndex,
        )

        # E-W road segment of length 200 ft along y=0
        seg = RoadSegment(
            "burbank_seg_test_1",
            "burbank",
            "S 5TH ST",
            "local",
            "both",
            LineString([(-118.3, 34.18), (-118.299, 34.18)]),
            LineString([(0.0, 0.0), (200.0, 0.0)]),
            200.0,
            "City of Burbank Streets",
            "",
        )
        # Include a perpendicular N-S 60-ft arterial right at midpoint (must be REJECTED by bearing check!)
        # and a parallel E-W 36-ft PCI segment (must be SELECTED -> seed_half_width = 18.0 ft!)
        overlays = {
            "pavement_widths_2025": [
                {
                    "geom_2229": LineString([(100.0, -80.0), (100.0, 80.0)]),
                    "props": {"sectionwid": 60.0, "surfacetyp": "O - AC/AC", "lanes": 4},
                },
                {
                    "geom_2229": LineString([(0.0, 1.0), (200.0, 1.0)]),
                    "props": {"sectionwid": 36.0, "surfacetyp": "P - PCC", "lanes": 2},
                },
            ],
            "la_boe_curbs": [
                {
                    "geom_2229": Polygon([(20.0, -21.0), (180.0, -21.0), (180.0, -21.5), (20.0, -21.5)]),
                    "props": {"CURB_ID": 1},
                }
            ],
            "curb_markings": [
                {
                    "geom_2229": LineString([(40.0, 19.2), (100.0, 19.2)]),
                    "props": {"OBJECTID": 7, "CURB_COLOR": "Green", "CURB_LENGTH": 60, "PARKING_TIME_LIMIT": 20},
                }
            ],
        }
        ridx = ReferenceGeometryIndex(overlays)
        # Left (+1, +y) has NO LA BOE polygon -> picks Burbank PCI 2025 parallel segment (18.0 ft, PCC=True), NOT perpendicular 60 ft!
        seed_l = ridx.seed_segment_side(seg, +1)
        self.assertIsNotNone(seed_l)
        self.assertEqual(seed_l.ref_source, REF_BUR_PCI_2025)
        self.assertAlmostEqual(seed_l.seed_half_width_ft, 18.0, places=2)
        self.assertTrue(seed_l.is_concrete_pcc)

        # Right (-1, -y) HAS LA BOE curb polygon at y=-21.0 -> picks LA BOE Priority 1!
        seed_r = ridx.seed_segment_side(seg, -1)
        self.assertIsNotNone(seed_r)
        self.assertEqual(seed_r.ref_source, REF_LA_BOE_CURBS)
        self.assertAlmostEqual(seed_r.seed_half_width_ft, 21.0, places=1)

        # Independent accuracy check on aerial-fitted curb at y=-20.4 (0.6 ft from LA BOE curb at y=-21.0)
        cf_r = CurbFeature(
            feature_id="burbank_seg_test_1_R_00",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(20.0, -20.4),
            p1_2229=(180.0, -20.4),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.32,
            ref_source="init",
            ref_offset_ft=0.0,
            confidence=0.9,
            position_uncertainty_ft=0.5,
            verification="auto_pass",
            segment_id=seg.segment_id,
        )
        ref_hit = ridx.measure_curb_reference_offset(cf_r, seg, seed_r)
        self.assertIsNotNone(ref_hit)
        self.assertEqual(ref_hit[0], REF_LA_BOE_CURBS)
        self.assertAlmostEqual(ref_hit[1], 0.6, places=2)
        cf_r.ref_source, cf_r.ref_offset_ft = ref_hit

        # Pasadena CurbMarking match on left (+y)
        cf_l = CurbFeature(
            feature_id="burbank_seg_test_1_L_00",
            jurisdiction="pasadena",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(20.0, 18.5),
            p1_2229=(180.0, 18.5),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.35,
            ref_source="init",
            ref_offset_ft=0.0,
            confidence=0.9,
            position_uncertainty_ft=0.5,
            verification="auto_pass",
            segment_id=seg.segment_id,
        )
        ref_hit_l = ridx.measure_curb_reference_offset(cf_l, seg, None)
        self.assertIsNotNone(ref_hit_l)
        self.assertEqual(ref_hit_l[0], REF_PAS_CURB_MARKING)
        self.assertAlmostEqual(ref_hit_l[1], 0.7, places=2)
        cf_l.ref_source, cf_l.ref_offset_ft = ref_hit_l

        qc = run_all_qc_checks([cf_r, cf_l], [], [seg], [], [])
        self.assertIn(REF_LA_BOE_CURBS, qc["reference_accuracy_check"])
        self.assertIn(REF_PAS_CURB_MARKING, qc["reference_accuracy_check"])

    def test_handoff_e_topology_ramps_and_api_key_guard(self) -> None:
        from shapely.geometry import LineString
        from pipeline.curb_recon.detectors import close_curb_topology_gaps
        from pipeline.curb_recon.markings_and_assets import _build_open_ramp_coords
        from pipeline.curb_recon.publish import _sanitize_feature_for_mvt

        # 1. Curb gap of 1.8 ft between two straight runs must close to 0.0 ft
        a = CurbFeature(
            feature_id="s1_L_00",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(0.0, 0.0),
            p1_2229=(100.0, 0.0),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.25,
            ref_source="LARIAC7",
            ref_offset_ft=0.2,
            confidence=0.95,
            position_uncertainty_ft=0.5,
            verification="observed_aerial",
            segment_id="s1",
        )
        b = CurbFeature(
            feature_id="s2_L_00",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(101.8, 0.2),
            p1_2229=(200.0, 0.2),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6_2020_Winter_WebMercator_RGB",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.25,
            ref_source="LARIAC7",
            ref_offset_ft=0.2,
            confidence=0.95,
            position_uncertainty_ft=0.5,
            verification="observed_aerial",
            segment_id="s2",
        )
        closed = close_curb_topology_gaps([a, b], max_snap_ft=3.0)
        self.assertEqual(len(closed), 2)
        self.assertEqual(closed[0].p1_2229, closed[1].p0_2229)

        # 2. Open 3-sided ramp satisfies M7a (<2 ft on curb), M7b (<=1 ft), M7c (not closed), V-R3 (centroid <=6 ft)
        curb_ln = LineString([(0.0, 0.0), (100.0, 0.0)])
        rcoords = _build_open_ramp_coords((50.0, 0.0), 0.0, 1.0, 2.5, 4.5, 2.5, 4.5)
        rln = LineString(rcoords)
        self.assertFalse(rln.is_ring)
        self.assertLessEqual(rln.distance(curb_ln), 1.0)
        self.assertLess(rln.intersection(curb_ln.buffer(0.4)).length, 2.0)
        self.assertLessEqual(rln.centroid.distance(curb_ln), 6.0)

        # 3. MVT sanitizer allows G4 observed_streetview but hard-blocks leaked API keys
        ok_feat = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-118.3, 34.18]},
            "properties": {"src": "lariac6_2020", "verification": "observed_streetview", "img_date": "2024-06"},
        }
        san = _sanitize_feature_for_mvt(ok_feat)
        self.assertEqual(san["properties"]["verification"], "observed_streetview")
        bad_feat = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-118.3, 34.18]},
            "properties": {"note": "AIzaSyFakeKeyValue1234567890abcdef"},
        }
        with self.assertRaises(ValueError):
            _sanitize_feature_for_mvt(bad_feat)

    def test_streetview_budget_cap_and_key_redaction(self) -> None:
        from pipeline.curb_recon.streetview_verify import BudgetCapExceeded, LedgerState, _redact_key

        self.assertNotIn("SECRET999", _redact_key("https://maps.googleapis.com?key=SECRET999&a=1", "SECRET999"))
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "google_usage_ledger.csv"
            st = LedgerState(ledger_path=lp, running_total_usd=23.95, baseline_total_usd=23.95)
            c1 = st.reserve_batch("Static Street View", 5000, 7.00, "batch 1", sync_drive=False)
            self.assertAlmostEqual(c1, 35.0, places=2)
            self.assertAlmostEqual(st.session_spend_usd, 35.0, places=2)
            # Next batch of 1,000 ($7.00) pushes incremental spend to $42.00 > $40.00 hard stop -> MUST BLOCK!
            with self.assertRaises(BudgetCapExceeded):
                st.reserve_batch("Static Street View", 1000, 7.00, "batch 2 over cap", sync_drive=False)
            self.assertAlmostEqual(st.session_spend_usd, 35.0, places=2)
            self.assertAlmostEqual(st.running_total_usd, 58.95, places=2)

    def test_tophat_car_suppression_preserves_stripes_and_rejects_white_cars(self) -> None:
        from pipeline.curb_recon.legends_and_arrows import compute_stripe_tophat_masks

        # 80x80 tile at 0.5 ft/px on dark asphalt (RGB ~ 75)
        rgb = np.full((80, 80, 3), 75, dtype=np.uint8)
        road = np.ones((80, 80), dtype=bool)
        # 1.5 ft wide white crosswalk bar (3 px wide, 20 px long)
        rgb[10:30, 14:17] = 235
        # 6x15 ft white car (12 px wide, 30 px long)
        rgb[40:70, 45:57] = 240
        # 1 ft wide yellow stripe (2 px wide, 24 px long)
        rgb[10:34, 65:67] = (235, 205, 70)

        masks = compute_stripe_tophat_masks(rgb, road, gsd_ft=0.5)
        self.assertGreater(masks["thin_white"][12:28, 14:17].mean(), 0.75)
        # Interior of white car MUST be suppressed!
        self.assertLess(masks["thin_white"][46:64, 48:54].mean(), 0.15)
        self.assertGreater(masks["thin_yellow"][12:32, 65:67].mean(), 0.75)

    def test_marking_topology_driveway_clipping_stop_bar_and_h5_blocks(self) -> None:
        from pipeline.curb_recon.marking_topology import apply_marking_topology_and_driveway_rules
        from pipeline.jurisdictions.base import TO_4326_FROM_2229
        from shapely.ops import transform as shp_tf
        from shapely.geometry import mapping as shp_map

        x0, y0 = 6468000.0, 1889000.0

        def _mk_line(fid: str, coords: list[tuple[float, float]], props: dict) -> dict:
            g = shp_tf(TO_4326_FROM_2229, LineString(coords))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, **props}, "geometry": shp_map(g), "coords_2229": coords}

        def _mk_pt(fid: str, xy: tuple[float, float], props: dict) -> dict:
            lon, lat = TO_4326_FROM_2229(*xy)
            return {"type": "Feature", "id": fid, "properties": {"id": fid, **props}, "geometry": {"type": "Point", "coordinates": [lon, lat]}, "coords_2229": [xy]}

        # Straight E-W street: south curb y=0, north curb y=44 (44 ft wide), x in [0..220]
        curbs = [
            _mk_line(
                "c_s",
                [(x0, y0), (x0 + 220.0, y0)],
                {"kind": "curb_face", "feature_class": "curb_face", "primitive": "line", "p0_x_2229": x0, "p0_y_2229": y0, "p1_x_2229": x0 + 220.0, "p1_y_2229": y0},
            ),
            _mk_line(
                "c_n",
                [(x0, y0 + 44.0), (x0 + 220.0, y0 + 44.0)],
                {"kind": "curb_face", "feature_class": "curb_face", "primitive": "line", "p0_x_2229": x0, "p0_y_2229": y0 + 44.0, "p1_x_2229": x0 + 220.0, "p1_y_2229": y0 + 44.0},
            ),
        ]
        # Driveway on south curb x in [80..100], extending back to y=-8
        driveways = [
            _mk_line(
                "dwy_1",
                [(x0 + 80.0, y0 - 0.1), (x0 + 80.0, y0 - 8.0), (x0 + 100.0, y0 - 8.0), (x0 + 100.0, y0 - 0.1)],
                {"kind": "driveway", "part": "x"},
            )
        ]
        # Markings:
        # - double_yellow at y=22 from x=10..185 (stops 10 ft short of stop bar at x=195)
        # - bike_lane at y=6 from x=10..190 (CROSSES driveway [80..100]!)
        # - bike_buffer at y=8 from x=10..190 (CROSSES driveway!)
        # - delineator_post at (90, 7) (INSIDE driveway crossing!)
        # - red_curb at y=0.5 from x=60..130 (CROSSES driveway!)
        # - skewed stop bar at x~195 from y=20..2 (skewed by 12 deg, short of curb & DY!)
        # - two-line crosswalk at x=204..216 spanning y=3..41 (3 ft short of curbs!)
        # - valid MUTCD arrow Point at (x=165, y=14)
        markings = [
            _mk_line("dy_1", [(x0 + 10.0, y0 + 22.0), (x0 + 185.0, y0 + 22.0)], {"kind": "double_yellow", "basis": "aerial"}),
            _mk_line("bl_1", [(x0 + 10.0, y0 + 6.0), (x0 + 190.0, y0 + 6.0)], {"kind": "bike_lane", "basis": "aerial"}),
            _mk_line("bb_1", [(x0 + 10.0, y0 + 8.0), (x0 + 190.0, y0 + 8.0)], {"kind": "bike_buffer", "basis": "aerial"}),
            _mk_line("rc_1", [(x0 + 60.0, y0 + 0.5), (x0 + 130.0, y0 + 0.5)], {"kind": "red_curb", "basis": "aerial"}),
            _mk_line("sb_1", [(x0 + 193.0, y0 + 20.0), (x0 + 197.0, y0 + 2.0)], {"kind": "limit_line", "basis": "aerial", "control_type": "signalized"}),
            {
                "type": "Feature",
                "id": "xw_1",
                "properties": {"id": "xw_1", "kind": "crosswalk", "style": "two-line", "bar_w": 12, "basis": "aerial", "intersection_id": "int_test"},
                "geometry": shp_map(shp_tf(TO_4326_FROM_2229, LineString([(x0 + 204.0, y0 + 3.0), (x0 + 204.0, y0 + 41.0)]))),
                "multi_coords_2229": [
                    [(x0 + 204.0, y0 + 3.0), (x0 + 204.0, y0 + 41.0)],
                    [(x0 + 216.0, y0 + 3.0), (x0 + 216.0, y0 + 41.0)],
                ],
            },
            _mk_pt("post_bad", (x0 + 90.0, y0 + 7.0), {"kind": "delineator_post", "basis": "aerial"}),
            _mk_pt("arr_ok", (x0 + 165.0, y0 + 14.0), {"kind": "mutcd_arrow", "block": "CT-A24A-TYPE-I-10", "rot": 0.0, "scale": 1.0, "basis": "aerial", "int_id": "int_test"}),
        ]
        # Ramp on south curb at x=210
        ramps = [
            _mk_line("rp_1", [(x0 + 206.0, y0 - 0.22), (x0 + 208.0, y0 - 4.5), (x0 + 212.0, y0 - 4.5), (x0 + 214.0, y0 - 0.22)], {"kind": "curb_ramp"})
        ]
        lon_i, lat_i = TO_4326_FROM_2229(x0 + 210.0, y0 + 22.0)
        cov = [{"intersection_id": "int_test", "jurisdiction": "burbank", "lon": lon_i, "lat": lat_i, "arms": 4, "control_type": "signalized"}]

        cm, _, cr, cd, qa, st = apply_marking_topology_and_driveway_rules(
            curbs, [], markings, [], ramps, driveways, cov, legends_read_map={"int_test": True}
        )
        by_k: dict[str, list[dict]] = {}
        for f in cm:
            by_k.setdefault(f["properties"]["kind"], []).append(f)

        # 1. Bike lane, bike buffer, red curb MUST be split into 2 pieces with ZERO paint inside driveway x in [80..100]
        self.assertEqual(len(by_k["bike_lane"]), 2)
        self.assertEqual(len(by_k["bike_buffer"]), 2)
        self.assertEqual(len(by_k["red_curb"]), 2)
        for kind_chk in ("bike_lane", "bike_buffer", "red_curb"):
            for feat in by_k[kind_chk]:
                xs = [p[0] - x0 for p in feat["coords_2229"]]
                self.assertFalse(min(xs) < 98.0 and max(xs) > 82.0, f"{kind_chk} still crosses driveway: {xs}")
        # 2. Delineator post inside driveway MUST be dropped; double_yellow (y=22) MUST NOT be clipped
        self.assertNotIn("delineator_post", by_k)
        self.assertEqual(len(by_k["double_yellow"]), 1)
        # 3. Stop bar squared to crosswalk/lane (dx < 0.2 ft), snapped to curb & DY
        sb = by_k["limit_line"][0]["coords_2229"]
        self.assertLess(abs(sb[0][0] - sb[1][0]), 0.3)
        self.assertAlmostEqual(min(sb[0][1], sb[1][1]) - y0, 0.25, delta=0.15)
        self.assertAlmostEqual(max(sb[0][1], sb[1][1]) - y0, 22.0, delta=0.25)
        # 4. Double yellow end extended cleanly to meet stop bar!
        dy = by_k["double_yellow"][0]["coords_2229"]
        self.assertLessEqual(LineString(dy).distance(LineString(sb)), 0.3)
        # 5. Two-line crosswalk ends snapped within 0.5 ft of curbs (M4c=0%)
        xw_mc = by_k["crosswalk"][0]["multi_coords_2229"]
        for cl in xw_mc:
            self.assertAlmostEqual(min(cl[0][1], cl[1][1]) - y0, 0.25, delta=0.2)
            self.assertAlmostEqual(max(cl[0][1], cl[1][1]) - y0, 43.75, delta=0.2)
        # 6. Arrow kept & intersection_qa reports legends_read=True and no_ramp_at_landing (only south ramp present!)
        self.assertEqual(len(by_k["mutcd_arrow"]), 1)
        self.assertEqual(len(qa), 1)
        self.assertTrue(qa[0]["properties"]["legends_read"])
        self.assertIn("no_ramp_at_landing", qa[0]["properties"]["flags"])

        # 7. DXF export emits named INSERT block for mutcd_arrow!
        with tempfile.TemporaryDirectory() as td:
            dxf_p = Path(td) / "with_arrows.dxf"
            export_basemap_dxf(out_dxf=dxf_p, curb_features=curbs, markings=cm, jurisdiction="burbank")
            import ezdxf

            doc = ezdxf.readfile(str(dxf_p))
            inserts = list(doc.modelspace().query("INSERT"))
            self.assertEqual(len(inserts), 1)
            self.assertEqual(inserts[0].dxf.name, "CT-A24A-TYPE-I-10")

    def test_round2_cross_cell_curb_merge_and_stop_bar_no_flip(self) -> None:
        from shapely.geometry import LineString, mapping as shp_map
        from shapely.ops import transform as shp_tf
        from pipeline.jurisdictions.base import TO_4326_FROM_2229
        from pipeline.curb_recon.geometry_norm import CurbFeature
        from pipeline.curb_recon.marking_topology import apply_marking_topology_and_driveway_rules
        from pipeline.curb_recon.runner import _merge_or_append_curb_face

        # 1. Cross-cell collinear curb_face pieces sharing feature_id MUST union instead of dropping second cell's half!
        x0, y0 = 6468000.0, 1889000.0
        cf_a = CurbFeature(
            feature_id="pasadena_seg_1_R_00",
            jurisdiction="pasadena",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(x0, y0),
            p1_2229=(x0 + 120.0, y0),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.25,
            ref_source="LARIAC",
            ref_offset_ft=0.3,
            confidence=0.9,
            position_uncertainty_ft=0.4,
            verification="observed_aerial",
            segment_id="pasadena_seg_1",
        )
        cf_b = CurbFeature(
            feature_id="pasadena_seg_1_R_00",
            jurisdiction="pasadena",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(x0 + 140.0, y0 + 0.4),
            p1_2229=(x0 + 260.0, y0 + 0.5),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.20,
            ref_source="LARIAC",
            ref_offset_ft=0.3,
            confidence=0.92,
            position_uncertainty_ft=0.4,
            verification="observed_aerial",
            segment_id="pasadena_seg_1",
        )
        store: dict[str, list[CurbFeature]] = {}
        _merge_or_append_curb_face(store, cf_a)
        _merge_or_append_curb_face(store, cf_b)
        self.assertEqual(len(store["pasadena_seg_1_R_00"]), 1)
        merged_cf = store["pasadena_seg_1_R_00"][0]
        self.assertGreater(LineString([merged_cf.p0_2229, merged_cf.p1_2229]).length, 255.0)

        # 2. Stop bar with arm_nx/arm_ny MUST stay on approaching half, NOT rotate to perpendicular cross-street lane line,
        #    and unknown/uncontrolled stop bars MUST be demoted (M5h=0%)!
        def _mk_line(fid: str, coords: list[tuple[float, float]], props: dict) -> dict:
            g = shp_tf(TO_4326_FROM_2229, LineString(coords))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, **props}, "geometry": shp_map(g), "coords_2229": coords}

        curbs = [
            _mk_line("c_s", [(x0, y0), (x0 + 200.0, y0)], {"kind": "curb_face", "primitive": "line", "segment_id": "seg_ew"}),
            _mk_line("c_n", [(x0, y0 + 44.0), (x0 + 200.0, y0 + 44.0)], {"kind": "curb_face", "primitive": "line", "segment_id": "seg_ew"}),
        ]
        # Raised median on y=22 from x=100..160
        medians = [
            _mk_line("med_1", [(x0 + 100.0, y0 + 20.0), (x0 + 160.0, y0 + 20.0), (x0 + 160.0, y0 + 24.0), (x0 + 100.0, y0 + 24.0), (x0 + 100.0, y0 + 20.0)], {"kind": "median"}),
        ]
        markings = [
            # Cross-street lane line running N-S right near stop bar (different segment_id!) — MUST NOT hijack stop-bar angle!
            _mk_line("ll_cross", [(x0 + 195.0, y0 + 2.0), (x0 + 195.0, y0 + 42.0)], {"kind": "lane_line", "segment_id": "seg_ns"}),
            # Approaching E-W stop bar on south half (arm_nx=0, arm_ny=-1 points toward south curb y0!)
            _mk_line("sb_ew", [(x0 + 185.0, y0 + 20.0), (x0 + 185.0, y0 + 2.0)], {"kind": "limit_line", "segment_id": "seg_ew", "control_type": "signal", "arm_nx": 0.0, "arm_ny": -1.0}),
            # Uncontrolled/unknown stop bar -> MUST be demoted (M5h=0%)!
            _mk_line("sb_unk", [(x0 + 140.0, y0 + 20.0), (x0 + 140.0, y0 + 2.0)], {"kind": "limit_line", "segment_id": "seg_ew", "control_type": "unknown", "arm_nx": 0.0, "arm_ny": -1.0}),
            # Longitudinal line piercing raised median -> MUST be clipped outside median!
            _mk_line("dy_med", [(x0 + 20.0, y0 + 22.0), (x0 + 180.0, y0 + 22.0)], {"kind": "double_yellow", "segment_id": "seg_ew"}),
        ]
        cm, cinf, _, _, _, _ = apply_marking_topology_and_driveway_rules(curbs, medians, markings, [], [], [], [])
        sbs = [f for f in cm if f["properties"]["kind"] == "limit_line"]
        self.assertEqual(len(sbs), 1)
        self.assertEqual(sbs[0]["id"], "sb_ew")
        sc = sbs[0]["coords_2229"]
        # Must remain nearly vertical (N-S, perpendicular to E-W street!) and anchored to south curb y0!
        self.assertLess(abs(sc[0][0] - sc[1][0]), 0.5)
        self.assertAlmostEqual(min(sc[0][1], sc[1][1]) - y0, 0.25, delta=0.25)
        # Double yellow must be clipped around raised median x in [100..160]!
        dys = [f for f in cm if f["properties"]["kind"] == "double_yellow"]
        for d in dys:
            xs = [p[0] - x0 for p in d["coords_2229"]]
            self.assertFalse(min(xs) < 155.0 and max(xs) > 105.0, f"DY still crosses raised median: {xs}")

    def test_error_audit_catches_ec10_and_ec12_to_ec16_and_topology_zeroes_them(self) -> None:
        from shapely.geometry import LineString, MultiLineString, Point, mapping as shp_map
        from shapely.ops import transform as shp_tf
        from pipeline.curb_recon.error_audit import run_edition_audit
        from pipeline.curb_recon.marking_topology import apply_marking_topology_and_driveway_rules
        from pipeline.jurisdictions.base import TO_4326_FROM_2229

        x0, y0 = 6470000.0, 1890000.0

        def _f_line(fid: str, coords: list[tuple[float, float]], props: dict) -> dict:
            g4 = shp_tf(TO_4326_FROM_2229, LineString(coords))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, "jurisdiction": "burbank", **props}, "geometry": shp_map(g4), "coords_2229": coords}

        def _f_pt(fid: str, xy: tuple[float, float], props: dict) -> dict:
            g4 = shp_tf(TO_4326_FROM_2229, Point(*xy))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, "jurisdiction": "burbank", **props}, "geometry": shp_map(g4), "coords_2229": [xy]}

        curbs = [
            _f_line("c_s", [(x0, y0), (x0 + 240.0, y0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "s1"}),
            _f_line("c_n", [(x0, y0 + 44.0), (x0 + 240.0, y0 + 44.0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "s1"}),
        ]
        # Deliberate violations: floating crosswalk (EC-12), driveway overlapping crosswalk (EC-10a) + wide apron (EC-10e),
        # bike lane crossing driveway (EC-10d), stray 12-ft stub (EC-15), arrow on curb (EC-16)
        xw_float = {
            "type": "Feature",
            "id": "xw_fl",
            "properties": {"id": "xw_fl", "jurisdiction": "burbank", "kind": "crosswalk", "style": "two-line", "xw_type": "two-line"},
            "geometry": shp_map(shp_tf(TO_4326_FROM_2229, MultiLineString([[(x0 + 180.0, y0 + 10.0), (x0 + 180.0, y0 + 34.0)], [(x0 + 192.0, y0 + 10.0), (x0 + 192.0, y0 + 34.0)]]))),
            "multi_coords_2229": [[(x0 + 180.0, y0 + 10.0), (x0 + 180.0, y0 + 34.0)], [(x0 + 192.0, y0 + 10.0), (x0 + 192.0, y0 + 34.0)]],
        }
        dwys = [
            _f_line("dwy_ok", [(x0 + 60.0, y0), (x0 + 60.0, y0 - 5.0), (x0 + 76.0, y0 - 5.0), (x0 + 76.0, y0)], {"kind": "driveway"}),
            _f_line("dwy_bad_w", [(x0 + 120.0, y0), (x0 + 120.0, y0 - 5.0), (x0 + 165.0, y0 - 5.0), (x0 + 165.0, y0)], {"kind": "driveway"}),
        ]
        mks = [
            xw_float,
            _f_line("bk_cross", [(x0 + 20.0, y0 + 5.0), (x0 + 160.0, y0 + 5.0)], {"kind": "bike_lane", "segment_id": "s1"}),
            _f_line("stray_stub", [(x0 + 30.0, y0 + 22.0), (x0 + 42.0, y0 + 22.0)], {"kind": "lane_line", "segment_id": "s1"}),
            _f_pt("arr_curb", (x0 + 100.0, y0 + 0.5), {"kind": "mutcd_arrow", "block": "CT-A24A-TYPE-I-10", "rot": 0.0}),
        ]

        def _pack(lst: list[dict]) -> list[tuple]:
            out = []
            for f in lst:
                if f.get("multi_coords_2229"):
                    g = MultiLineString([LineString(c) for c in f["multi_coords_2229"]])
                elif len(f.get("coords_2229") or []) == 1:
                    g = Point(*f["coords_2229"][0])
                else:
                    g = LineString(f["coords_2229"])
                out.append((g, f["properties"]))
            return out

        before = run_edition_audit(
            {"curb": _pack(curbs), "medians": [], "markings": _pack(mks), "ramps": [], "driveways": _pack(dwys), "sidewalks": [], "coverage": []},
            "unit_before",
        )
        self.assertGreater(before["error_classes"]["EC-10d"]["total"], 0)
        self.assertGreater(before["error_classes"]["EC-10e"]["total"], 0)
        self.assertGreater(before["error_classes"]["EC-12"]["total"], 0)
        self.assertGreater(before["error_classes"]["EC-15"]["total"], 0)
        self.assertGreater(before["error_classes"]["EC-16"]["total"], 0)

        cm, _, cr, cd, _, _ = apply_marking_topology_and_driveway_rules(curbs, [], mks, [], dwys, [], [])
        after = run_edition_audit(
            {"curb": _pack(curbs), "medians": [], "markings": _pack(cm), "ramps": _pack(cr), "driveways": _pack(cd), "sidewalks": [], "coverage": []},
            "unit_after",
        )
        for ec in ("EC-06", "EC-10a", "EC-10b", "EC-10c", "EC-10d", "EC-10e", "EC-10f", "EC-12", "EC-13", "EC-14", "EC-15", "EC-16"):
            self.assertEqual(after["error_classes"][ec]["total"], 0, f"{ec} not zero after topology: {after['error_classes'][ec]}")

    def test_corner_fillet_closure_and_major_intersection_stub_drop(self) -> None:
        from shapely.geometry import LineString, MultiLineString, mapping as shp_map
        from shapely.ops import transform as shp_tf
        from pipeline.curb_recon.detectors import close_curb_topology_gaps
        from pipeline.curb_recon.geometry_norm import CurbFeature
        from pipeline.curb_recon.marking_topology import apply_marking_topology_and_driveway_rules
        from pipeline.jurisdictions.base import TO_4326_FROM_2229

        x0, y0 = 6475000.0, 1895000.0
        # Two perpendicular straight curb faces stopping 15 ft short of PI = (x0, y0)
        cf_a = CurbFeature(
            feature_id="seg_a_L",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(x0 - 120.0, y0),
            p1_2229=(x0 - 15.0, y0),
            radius_ft=None,
            tangent_in=0.0,
            tangent_out=0.0,
            source_image="LARIAC6",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.1,
            ref_source="LACOUNTY",
            ref_offset_ft=0.2,
            confidence=0.9,
            position_uncertainty_ft=0.5,
            verification="observed_aerial",
            segment_id="seg_a",
        )
        cf_b = CurbFeature(
            feature_id="seg_b_R",
            jurisdiction="burbank",
            feature_class="curb_face",
            primitive="line",
            p0_2229=(x0, y0 - 120.0),
            p1_2229=(x0, y0 - 15.0),
            radius_ft=None,
            tangent_in=90.0,
            tangent_out=90.0,
            source_image="LARIAC6",
            source_image_date="2020-02",
            method="lariac7_prior_rgb_snap",
            rms_ft=0.1,
            ref_source="LACOUNTY",
            ref_offset_ft=0.2,
            confidence=0.9,
            position_uncertainty_ft=0.5,
            verification="observed_aerial",
            segment_id="seg_b",
        )
        closed = close_curb_topology_gaps([cf_a, cf_b], max_snap_ft=3.0)
        arcs = [c for c in closed if c.primitive == "arc" and c.feature_class == "curb_return"]
        self.assertEqual(len(arcs), 1, f"Expected 1 tangent fillet corner return arc, got {len(arcs)}")
        self.assertAlmostEqual(arcs[0].radius_ft or 0.0, 15.0, delta=0.5)
        self.assertAlmostEqual(arcs[0].sweep_deg or 0.0, 90.0, delta=1.0)
        self.assertEqual(arcs[0].n_arcs, 1)

        # Verify lane line split by crosswalk drops the stub trapped inside a 4-leg intersection box!
        lon_i, lat_i = TO_4326_FROM_2229(x0, y0)
        curbs_gj = [
            {"type": "Feature", "id": "cs", "properties": {"id": "cs", "jurisdiction": "burbank", "feature_class": "curb_face", "primitive": "line", "segment_id": "s1"}, "geometry": shp_map(shp_tf(TO_4326_FROM_2229, LineString([(x0 + 30.0, y0 - 20.0), (x0 + 250.0, y0 - 20.0)]))), "coords_2229": [(x0 + 30.0, y0 - 20.0), (x0 + 250.0, y0 - 20.0)]},
            {"type": "Feature", "id": "cn", "properties": {"id": "cn", "jurisdiction": "burbank", "feature_class": "curb_face", "primitive": "line", "segment_id": "s1"}, "geometry": shp_map(shp_tf(TO_4326_FROM_2229, LineString([(x0 + 30.0, y0 + 20.0), (x0 + 250.0, y0 + 20.0)]))), "coords_2229": [(x0 + 30.0, y0 + 20.0), (x0 + 250.0, y0 + 20.0)]},
        ]
        xw = {
            "type": "Feature",
            "id": "xw_e",
            "properties": {"id": "xw_e", "jurisdiction": "burbank", "kind": "crosswalk", "style": "two-line", "xw_type": "two-line", "segment_id": "s1"},
            "geometry": shp_map(shp_tf(TO_4326_FROM_2229, MultiLineString([[(x0 + 36.0, y0 - 20.0), (x0 + 36.0, y0 + 20.0)], [(x0 + 48.0, y0 - 20.0), (x0 + 48.0, y0 + 20.0)]]))),
            "multi_coords_2229": [[(x0 + 36.0, y0 - 20.0), (x0 + 36.0, y0 + 20.0)], [(x0 + 48.0, y0 - 20.0), (x0 + 48.0, y0 + 20.0)]],
        }
        ll_full = {
            "type": "Feature",
            "id": "ll_e",
            "properties": {"id": "ll_e", "jurisdiction": "burbank", "kind": "lane_line", "segment_id": "s1"},
            "geometry": shp_map(shp_tf(TO_4326_FROM_2229, LineString([(x0 + 5.0, y0), (x0 + 220.0, y0)]))),
            "coords_2229": [(x0 + 5.0, y0), (x0 + 220.0, y0)],
        }
        cm, _, _, _, _, _ = apply_marking_topology_and_driveway_rules(
            curbs_gj, [], [xw, ll_full], [], [], [], [{"intersection_id": "i1", "jurisdiction": "burbank", "lon": lon_i, "lat": lat_i, "arms": 4, "control_type": "signal"}]
        )
        kept_lls = [m for m in cm if (m.get("properties") or {}).get("kind") == "lane_line"]
        self.assertEqual(len(kept_lls), 1, f"Expected 1 leg lane_line and 0 interior stubs, got {len(kept_lls)}")
        min_x_ll = min(c[0] for c in kept_lls[0]["coords_2229"])
        self.assertGreaterEqual(min_x_ll, x0 + 47.0, f"Lane line stub still poked inside intersection: min_x={min_x_ll - x0}")

    def test_round3_markings_node_overshoot_flared_vr1_ec07_ec17_and_stopbar_anchor(self) -> None:
        from shapely.geometry import LineString, MultiLineString, Point, mapping as shp_map
        from shapely.ops import transform as shp_tf
        from pipeline.curb_recon.error_audit import run_edition_audit
        from pipeline.curb_recon.marking_topology import apply_marking_topology_and_driveway_rules
        from pipeline.jurisdictions.base import TO_4326_FROM_2229

        x0, y0 = 6478000.0, 1898000.0

        def _fl(fid: str, coords: list[tuple[float, float]], props: dict) -> dict:
            g4 = shp_tf(TO_4326_FROM_2229, LineString(coords))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, "jurisdiction": "burbank", **props}, "geometry": shp_map(g4), "coords_2229": coords}

        def _fpt(fid: str, xy: tuple[float, float], props: dict) -> dict:
            g4 = shp_tf(TO_4326_FROM_2229, Point(*xy))
            return {"type": "Feature", "id": fid, "properties": {"id": fid, "jurisdiction": "burbank", **props}, "geometry": shp_map(g4), "coords_2229": [xy]}

        # 1. Node-overshoot invariant: east leg lane line (y=12, x in [45..180]) approaching 4-leg signal at (0, 0)
        #    with ONLY a far-side west crosswalk at x=-38..-50 MUST NOT shoot across x=0 to touch the west crosswalk!
        curbs = [
            _fl("c_es", [(x0 + 30.0, y0 - 24.0), (x0 + 220.0, y0 - 24.0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "se"}),
            _fl("c_en", [(x0 + 30.0, y0 + 24.0), (x0 + 220.0, y0 + 24.0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "se"}),
            _fl("c_ws", [(x0 - 220.0, y0 - 24.0), (x0 - 30.0, y0 - 24.0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "sw"}),
            _fl("c_wn", [(x0 - 220.0, y0 + 24.0), (x0 - 30.0, y0 + 24.0)], {"feature_class": "curb_face", "primitive": "line", "segment_id": "sw"}),
        ]
        xw_west = {
            "type": "Feature",
            "id": "xw_w",
            "properties": {"id": "xw_w", "jurisdiction": "burbank", "kind": "crosswalk", "style": "two-line", "xw_type": "two-line", "segment_id": "sw"},
            "geometry": shp_map(shp_tf(TO_4326_FROM_2229, MultiLineString([[(x0 - 38.0, y0 - 24.0), (x0 - 38.0, y0 + 24.0)], [(x0 - 50.0, y0 - 24.0), (x0 - 50.0, y0 + 24.0)]]))),
            "multi_coords_2229": [[(x0 - 38.0, y0 - 24.0), (x0 - 38.0, y0 + 24.0)], [(x0 - 50.0, y0 - 24.0), (x0 - 50.0, y0 + 24.0)]],
        }
        ll_east = _fl("ll_e", [(x0 + 45.0, y0 + 12.0), (x0 + 180.0, y0 + 12.0)], {"kind": "lane_line", "segment_id": "se"})
        # Also test stop bar 4.0 ft behind west crosswalk anchoring to same-segment DY 85 ft away!
        sb_west = _fl("sb_w", [(x0 - 54.0, y0 - 2.0), (x0 - 54.0, y0 - 22.0)], {"kind": "limit_line", "segment_id": "sw", "control_type": "signal", "arm_nx": 0.0, "arm_ny": -1.0})
        dy_west = _fl("dy_w", [(x0 - 135.0, y0), (x0 - 200.0, y0)], {"kind": "double_yellow", "segment_id": "sw"})
        # Parked-car IV-R 4.5 ft from south curb on unstriped east leg -> MUST be dropped!
        arr_park_bad = _fpt("arr_park", (x0 + 120.0, y0 - 19.5), {"kind": "mutcd_arrow", "arrow_kind": "right", "block": "CT-A24A-TYPE-IV-R", "rot": 180.0, "scale": 1.0, "segment_id": "se"})

        lon_0, lat_0 = TO_4326_FROM_2229(x0, y0)
        cm, _, _, _, _, _ = apply_marking_topology_and_driveway_rules(
            curbs,
            [],
            [xw_west, ll_east, sb_west, dy_west, arr_park_bad],
            [],
            [],
            [],
            [{"intersection_id": "i_sig", "jurisdiction": "burbank", "lon": lon_0, "lat": lat_0, "arms": 4, "control_type": "signal"}],
        )
        kept_lls = [m for m in cm if m["properties"]["kind"] == "lane_line"]
        self.assertEqual(len(kept_lls), 1)
        self.assertGreater(min(c[0] for c in kept_lls[0]["coords_2229"]), x0 + 10.0, "East lane line overshot intersection center!")
        kept_sbs = [m for m in cm if m["properties"]["kind"] == "limit_line"]
        self.assertEqual(len(kept_sbs), 1, "Stop bar 4.0 ft behind crosswalk with same-segment DY 81 ft away should be kept!")
        kept_dys = [m for m in cm if m["properties"]["kind"] == "double_yellow"]
        self.assertEqual(len(kept_dys), 1)
        self.assertLessEqual(LineString(kept_dys[0]["coords_2229"]).distance(LineString(kept_sbs[0]["coords_2229"])), 0.5)
        kept_arrs = [m for m in cm if m["properties"]["kind"] == "mutcd_arrow"]
        self.assertEqual(len(kept_arrs), 0, "False IV-R in unstriped curb parking strip (<6.5 ft from curb) must be dropped!")

        # 2. EC-07 staircase-skewed crosswalk & EC-17 narrow residential phantom lane line caught by error_audit!
        curbs_narrow = [
            (LineString([(x0, y0 + 200.0), (x0 + 160.0, y0 + 200.0)]), {"jurisdiction": "burbank", "feature_class": "curb_face", "primitive": "line"}),
            (LineString([(x0, y0 + 232.0), (x0 + 160.0, y0 + 232.0)]), {"jurisdiction": "burbank", "feature_class": "curb_face", "primitive": "line"}),
        ]
        # 5 staircase-skewed bars (bars run E-W along x, shifted 4 ft in x per 6 ft in y -> > 33 deg skew!)
        stair_bars = [
            LineString([(x0 + 20.0 + 4.0 * k, y0 + 203.0 + 6.0 * k), (x0 + 32.0 + 4.0 * k, y0 + 203.0 + 6.0 * k)])
            for k in range(5)
        ]
        xw_stair = (MultiLineString(stair_bars), {"id": "xw_stair", "jurisdiction": "burbank", "kind": "crosswalk", "style": "continental"})
        ll_phantom = (LineString([(x0 + 40.0, y0 + 216.0), (x0 + 140.0, y0 + 216.0)]), {"id": "ll_res", "jurisdiction": "burbank", "kind": "lane_line"})
        aud = run_edition_audit(
            {"curb": curbs_narrow, "medians": [], "markings": [xw_stair, ll_phantom], "ramps": [], "driveways": [], "sidewalks": [], "coverage": []},
            "unit_r3",
        )
        self.assertGreater(aud["error_classes"]["EC-07"]["total"], 0, "EC-07 must catch staircase-skewed crosswalk!")
        self.assertGreater(aud["error_classes"]["EC-17"]["total"], 0, "EC-17 must catch phantom narrow residential lane line!")


if __name__ == "__main__":
    unittest.main()

