"""End-to-end Chromium QA for the LA Street Inventory Proof of Concept (/poc/) covering:
  - Sunset Blvd (Full LA Corridor)
  - Westwood Blvd (Full LA Corridor)
  - Cesar Chavez Ave (Full LA Corridor)
  - 1st St & Spring St (All 16 Types + LADOT Striping/Topology Rules)
  - 1-click handoff into BlockLab CAD Workspace (/blocklab/#workspace&import=map)
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import socketserver
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POC_DIR = ROOT / "public/poc"
CHROME_PATH = "/usr/bin/google-chrome"


class PocWorkbenchBrowserTests(unittest.TestCase):
    def test_all_four_poc_datasets_and_three_la_corridors_exist(self):
        # 1. Corridor index + all 3 full LA corridors
        idx_path = POC_DIR / "corridors-index.json"
        self.assertTrue(idx_path.is_file(), "Missing public/poc/corridors-index.json")
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        slugs = [c["slug"] for c in idx["corridors"]]
        self.assertEqual(slugs, ["sunset-blvd", "westwood-blvd", "cesar-chavez-ave"])

        for c in idx["corridors"]:
            cdir = POC_DIR / c["slug"]
            for fname in (
                "raw-observations.geojson",
                "existing-conditions.geojson",
                "existing-conditions.dxf",
                "blocklab-transfer.json",
                "corridor-overview.geojson",
                "qa-report.json",
            ):
                p = cdir / fname
                self.assertTrue(p.is_file() and p.stat().st_size > 100, f"Missing/empty {p}")
            fc = c["full_corridor_counts"]
            fq = c["full_corridor_overhaul_qa"]
            icv = c.get("imagery_cv_summary") or {}
            self.assertTrue(c.get("full_corridor_overhauled"), f"{c['corridor']} not full-corridor overhauled")
            self.assertGreater(c["corridor_length_miles"], 2.0, f"{c['corridor']} length too short")
            self.assertEqual((c["corridor_length_miles"] * 2.0) % 1.0, 0.0, f"{c['corridor']} length not rounded to 0.5")
            self.assertGreater(fc["curb_lines"], 40)
            self.assertGreater(fc["back_of_sidewalk_lines"], 40)
            self.assertGreaterEqual(fq["back_of_sidewalk_corners_closed"], 15)
            self.assertGreater(fq["driveways_rebuilt_90deg"], 20)
            self.assertGreater(fq["curb_ramps_snapped_to_curb"], 40)
            self.assertGreater(c["signalized_intersections_total"], 15)
            # Real street-level + aerial computer vision coverage assertions
            self.assertGreater(icv.get("mapillary_streetview_photos_indexed", 0), 500, f"{c['corridor']} missing real Mapillary streetview photos")
            self.assertGreater(icv.get("mapillary_3d_cv_features", 0), 200, f"{c['corridor']} missing Mapillary 3D CV features")
            self.assertGreater(icv.get("aerial_z20_tiles_processed", 0), 20, f"{c['corridor']} missing Z20 aerial CV tiles")
            self.assertGreaterEqual(c.get("asset_types_covered", 0), 13, f"{c['corridor']} covered too few priority asset types")
            # Hard 28-invariant LADOT / LA BOE Inspector topology audit gate (zero tolerance)
            from pipeline.asset_inventory.topology_audit import audit_geojson
            corridor_fc = json.loads((cdir / "existing-conditions.geojson").read_text(encoding="utf-8"))
            corridor_qa = json.loads((cdir / "qa-report.json").read_text(encoding="utf-8"))
            audit_rep = audit_geojson(
                corridor_fc,
                label=c["slug"],
                intersection_controls=corridor_qa.get("intersections"),
            )
            self.assertEqual(audit_rep["invariants_total"], 28)
            self.assertTrue(audit_rep["passed"], f"{c['slug']} failed topology audit: {audit_rep['violations']}")
            insp_json = c.get("inspector_audit") or {}
            self.assertTrue(insp_json.get("passed"), f"{c['slug']} qa inspector_audit failed: {insp_json}")
            self.assertEqual(insp_json.get("invariants_total"), 28)
            self.assertEqual(insp_json.get("violations_total"), 0)
            self.assertIn("intersection_control", corridor_qa.get("source_weights") or {})
            self.assertIn("lane_configuration", corridor_qa.get("source_weights") or {})
            self.assertGreater(len(corridor_qa.get("intersections") or []), 20)

        # 2. Detailed 16-asset + LADOT striping rules intersection
        dtla_dir = POC_DIR / "la-existing-conditions"
        for fname in (
            "raw-observations.geojson",
            "existing-conditions.geojson",
            "existing-conditions.dxf",
            "blocklab-transfer.json",
            "qa-report.json",
        ):
            p = dtla_dir / fname
            self.assertTrue(p.is_file() and p.stat().st_size > 200, f"Missing/empty {p}")
        qa = json.loads((dtla_dir / "qa-report.json").read_text(encoding="utf-8"))
        self.assertEqual(qa["priority_asset_types_covered"], 16)
        for arc in qa["fitted_curb_returns"]:
            self.assertEqual((arc["radius_ft"] * 2.0) % 1.0, 0.0, f"Arc radius not 0.5 ft rounded: {arc}")
        acts = qa["normalization_actions"]
        self.assertGreaterEqual(acts.get("back_of_sidewalk_corner_closed", 0), 2)
        from pipeline.asset_inventory.topology_audit import audit_geojson
        dtla_fc = json.loads((dtla_dir / "existing-conditions.geojson").read_text(encoding="utf-8"))
        dtla_rep = audit_geojson(dtla_fc, label="la-existing-conditions")
        self.assertEqual(dtla_rep["invariants_total"], 28)
        self.assertTrue(dtla_rep["passed"], f"la-existing-conditions violations: {dtla_rep['violations']}")
        self.assertEqual(acts.get("driveway_rebuilt_90deg_curb_to_sidewalk", 0), 3)
        self.assertEqual(acts.get("curb_ramp_snapped_to_curb_line", 0), 5)
        self.assertGreaterEqual(acts.get("dycl_terminated_cleanly_no_gap", 0), 2)
        self.assertGreaterEqual(acts.get("trimmed_at_perpendicular_line", 0), 3)

    def test_poc_interactive_corridors_plain_language_and_blocklab_handoff(self):
        from playwright.sync_api import sync_playwright

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        socketserver.TCPServer.allow_reuse_address = True
        httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT / "public")))
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        shot_dir = Path(os.environ.get("SDS_POC_QA_SHOT_DIR", "")) if os.environ.get("SDS_POC_QA_SHOT_DIR") else None
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)

        poc_console_errors: list[str] = []
        page_errors: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=CHROME_PATH if Path(CHROME_PATH).is_file() else None,
                    headless=True,
                    args=["--no-sandbox"],
                )
                try:
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    on_poc = [True]
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("console", lambda m: poc_console_errors.append(m.text) if (m.type == "error" and on_poc[0]) else None)

                    page.goto(f"http://127.0.0.1:{port}/poc/", wait_until="networkidle")
                    page.wait_for_timeout(900)

                    # 1. Default Sunset Blvd full corridor loaded cleanly on a single-row header
                    bar_h = page.locator(".poc-bar").bounding_box()["height"]
                    self.assertLessEqual(bar_h, 54, f"Header wrapped onto multiple rows (height={bar_h}px)")
                    sunset_body = page.locator("#inspectorBody").inner_text()
                    self.assertIn("Sunset Blvd", sunset_body)
                    self.assertIn("100% Full Corridor", sunset_body)
                    self.assertIn("inspector audit", sunset_body.lower())
                    self.assertIn("28/28", sunset_body)
                    self.assertIn("control & lane config", sunset_body.lower())
                    self.assertIn("weighted evidence", sunset_body.lower())
                    self.assertIn("Mapillary", sunset_body)
                    inter_opts = page.locator("#intersectionSelect option").count()
                    self.assertGreater(inter_opts, 80, f"Sunset Blvd intersection jumper too small: {inter_opts}")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_sunset_blvd.png"))

                    # Toggle Aerial Photo backdrop on & jump to another real intersection along Sunset Blvd
                    mid_val = page.locator("#intersectionSelect option").nth(inter_opts // 2).get_attribute("value")
                    page.select_option("#intersectionSelect", mid_val)
                    page.locator("#btnAerialMode").click()
                    page.wait_for_timeout(900)
                    self.assertIn("active", page.locator("#btnAerialMode").get_attribute("class") or "")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_sunset_aerial_overlay.png"))
                    page.locator("#btnAerialMode").click()

                    # Click Full Corridor overview & verify clean zoom-out
                    page.locator("#btnFullCorridor").click()
                    page.wait_for_timeout(300)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_sunset_full_overview.png"))

                    # 2. Switch to Westwood Blvd & verify real CV + Aerial overlay
                    page.select_option("#corridorSelect", "westwood-blvd")
                    page.wait_for_timeout(700)
                    self.assertIn("Westwood Blvd", page.locator("#inspectorBody").inner_text())
                    self.assertGreater(page.locator("#intersectionSelect option").count(), 15)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_westwood_blvd.png"))

                    # 3. Switch to Cesar Chavez Ave & verify
                    page.select_option("#corridorSelect", "cesar-chavez-ave")
                    page.wait_for_timeout(700)
                    self.assertIn("Cesar Chavez Ave", page.locator("#inspectorBody").inner_text())
                    self.assertGreater(page.locator("#intersectionSelect option").count(), 20)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_cesar_chavez.png"))

                    # 4. Switch to 1st & Spring detailed 16-asset & LADOT striping view
                    page.select_option("#corridorSelect", "la-existing-conditions")
                    page.wait_for_timeout(450)
                    self.assertEqual(page.locator("#assetCoverageBadge").inner_text().strip(), "16/16 Types")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_1st_spring_ladot.png"))

                    # Verify 0.5 ft rounded curb radius (20.0 ft, never 19.88)
                    page.locator('[data-jump="curb_arc"]').click()
                    page.wait_for_timeout(200)
                    arc_txt = page.locator("#inspectorBody").inner_text()
                    self.assertTrue(
                    "20.0 ft" in arc_txt or "25.0 ft" in arc_txt,
                    f"Expected 0.5-ft rounded curb return radius (20.0 ft or 25.0 ft), got: {arc_txt}",
                )
                    self.assertNotIn("19.88", arc_txt)

                    # Verify rebuilt 90° driveway inspection
                    page.locator('[data-jump="driveway"]').click()
                    page.wait_for_timeout(200)
                    dwy_txt = page.locator("#inspectorBody").inner_text()
                    self.assertIn("90.0°", dwy_txt)
                    self.assertIn("E-CURB", dwy_txt)

                    # Verify curb ramp reaching curb line (0.0 ft gap)
                    page.locator('[data-jump="curb_ramp"]').click()
                    page.wait_for_timeout(200)
                    ramp_txt = page.locator("#inspectorBody").inner_text()
                    self.assertIn("0.0 ft", ramp_txt)

                    # Verify Light Sheet toggle
                    page.locator("#btnPaperMode").click()
                    page.wait_for_timeout(200)
                    self.assertIn("paper", page.locator("#canvasWrap").get_attribute("class") or "")

                    # 5. Mobile 390x844 check (zero horizontal overflow)
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.wait_for_timeout(250)
                    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    self.assertLessEqual(overflow, 2, f"Mobile horizontal overflow: {overflow}px")

                    # 6. 1-click Open View in CAD Workspace handoff into BlockLab (fit full 1st & Spring first)
                    page.set_viewport_size({"width": 1440, "height": 900})
                    page.locator("#btnFullCorridor").click()
                    page.wait_for_timeout(200)
                    on_poc[0] = False
                    page.locator("#btnOpenBlockLab").click()
                    page.wait_for_url("**/blocklab/#workspace&import=map", timeout=10000)
                    page.wait_for_timeout(600)

                    bl_state = page.evaluate("""() => ({
                      count: ws.items.length,
                      arcBulges: ws.items.filter(it => it.kind === 'polygon' && Array.isArray(it.bulges) && it.bulges.some(b => Math.abs(b) > 0.2)).length,
                      layers: ws.layers.map(l => l.name),
                      crs: ws.mapAttribution?.crs,
                      coordText: document.getElementById('sbCoords')?.textContent || '',
                    })""")
                    self.assertGreaterEqual(bl_state["count"], 95)
                    self.assertEqual(bl_state["arcBulges"], 4)
                    self.assertEqual(bl_state["crs"], "EPSG:2229")
                    for lyr in ("E-CURB", "E-PL", "E-STRP", "E-SIGN", "E-SIGEQ", "E-SIGCIVIL"):
                        self.assertIn(lyr, bl_state["layers"])
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "poc_blocklab_ladot_handoff.png"))

                    self.assertEqual(poc_console_errors, [], f"POC console errors: {poc_console_errors}")
                    self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
