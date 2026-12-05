"""Real-Chromium Playwright QA for Street Map Workbench, LineLab, and CTB Studio."""
from __future__ import annotations

import functools
import http.server
import json
import os
import socketserver
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CHROME_PATH = "/usr/bin/google-chrome"
SHOT_DIR = Path(os.environ.get("SDS_CYCLE2_QA_SHOT_DIR", "")) if os.environ.get("SDS_CYCLE2_QA_SHOT_DIR") else None


def build_map_html() -> bytes:
    raw = (ROOT / "src/map/unified.html").read_text(encoding="utf-8").replace("%%BASE%%", "")
    # Point inventoryBase at local origin so offline fixtures serve deterministically
    raw = raw.replace(
        'data-inventory-base="https://streetdesignstudio.github.io/streetdesign-map-data/"',
        'data-inventory-base="/"',
    )
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Street Map · Street Design Studio</title>
  <style>
    body {{ margin: 0; font-family: 'Albert Sans', system-ui, sans-serif; background: #fff; color: #00242E; }}
    main {{ padding: .75rem 1rem; max-width: 100%; }}
  </style>
</head>
<body>
  <main>{raw}</main>
</body>
</html>"""
    return html.encode("utf-8")


class Cycle2WorkbenchBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        map_html = build_map_html()
        counties = json.loads((ROOT / "data/reference/regional/counties.geojson").read_text(encoding="utf-8"))
        basemap = (ROOT / "data/reference/map/basemap-layers-20261130.json").read_bytes()
        street_snap = json.loads((ROOT / "data/reference/map/street-layer-snapshot-20261205.json").read_text(encoding="utf-8"))
        places = [
            {"id": "06037", "kind": "county", "county": "06037", "name": "Los Angeles", "center": [-118.25, 34.05], "bbox": [-118.95, 33.70, -117.64, 34.82]},
            {"id": "0644000", "kind": "city", "county": "06037", "name": "Los Angeles", "center": [-118.25, 34.05], "bbox": [-118.67, 33.70, -118.15, 34.34]},
            {"id": "0656000", "kind": "city", "county": "06037", "name": "Pasadena", "center": [-118.144, 34.147], "bbox": [-118.20, 34.11, -118.06, 34.25]},
            {"id": "0670000", "kind": "city", "county": "06037", "name": "Santa Monica", "center": [-118.491, 34.019], "bbox": [-118.52, 33.99, -118.44, 34.05]},
        ]
        empty_fc = json.dumps({"type": "FeatureCollection", "features": []}).encode("utf-8")
        maplibre_shim = b"""
window.maplibregl = {
  addProtocol() {},
  NavigationControl: class {},
  GeolocateControl: class {},
  ScaleControl: class {},
  AttributionControl: class {},
  Marker: class { constructor(){ this._el=document.createElement('div'); } setLngLat(){return this;} addTo(){return this;} remove(){} },
  Map: class {
    constructor(opts) {
      this._container = opts.container;
      this._center = { lng: opts.center[0], lat: opts.center[1] };
      this._zoom = opts.zoom || 9.3;
      this._sources = new Map();
      this._layers = new Map();
      this._images = new Set();
      this._events = new Map();
      this._canvas = document.createElement('canvas');
      this._canvas.className = 'maplibregl-canvas';
      this._canvas.style.cssText = 'width:100%;height:100%;display:block;background:#e9f0ee';
      this._container.appendChild(this._canvas);
      setTimeout(() => this._emit('load', {}), 30);
    }
    _emit(type, ev) { for (const fn of (this._events.get(type) || [])) fn(ev); }
    on(t, fn) { if (!this._events.has(t)) this._events.set(t, []); this._events.get(t).push(fn); }
    once(t, fn) { const w = ev => { this.off(t, w); fn(ev); }; this.on(t, w); }
    off(t, fn) { this._events.set(t, (this._events.get(t) || []).filter(f => f !== fn)); }
    addControl() {}
    addSource(id, src) { this._sources.set(id, { ...src, setData() {} }); }
    getSource(id) { return this._sources.get(id); }
    addLayer(layer) { this._layers.set(layer.id, { ...layer, layout: layer.layout || {} }); }
    getLayer(id) { return this._layers.get(id); }
    setLayoutProperty(id, k, v) { const l = this._layers.get(id); if (l) l.layout[k] = v; }
    getLayoutProperty(id, k) { return this._layers.get(id)?.layout?.[k] ?? 'visible'; }
    setPaintProperty() {}
    setFilter() {}
    hasImage(k) { return this._images.has(k); }
    addImage(k) { this._images.add(k); }
    getCenter() { return this._center; }
    getZoom() { return this._zoom; }
    getBounds() {
      const w=this._center.lng-0.2, s=this._center.lat-0.2, e=this._center.lng+0.2, n=this._center.lat+0.2;
      return { getWest:()=>w, getSouth:()=>s, getEast:()=>e, getNorth:()=>n, contains:p=>Array.isArray(p)&&p[0]>=w&&p[0]<=e&&p[1]>=s&&p[1]<=n };
    }
    getCanvas() { return this._canvas; }
    project([lng, lat]) { return { x: (lng + 118.25) * 1000, y: (34.05 - lat) * 1000 }; }
    queryRenderedFeatures() { return []; }
    fitBounds() { this._emit('moveend', {}); }
    jumpTo({center, zoom}) { if (center) this._center = { lng: center[0], lat: center[1] }; if (zoom) this._zoom = zoom; this._emit('moveend', {}); }
    resize() {}
    remove() {}
  }
};
"""
        pmtiles_shim = b"window.pmtiles = { Protocol: class { tile(){} add(){} get(){} }, FetchSource: class { constructor(u){this.u=u;} getKey(){return this.u;} }, PMTiles: class { constructor(s){this.source=s;} } };"
        fixtures = {
            "/map/": ("text/html; charset=utf-8", map_html),
            "/api/v2/places.json": ("application/json", json.dumps(places).encode("utf-8")),
            "/api/v2/profiles.json": ("application/json", b"{}"),
            "/api/v2/topics.json": ("application/json", json.dumps({"bikeways": "Bikeways", "crosswalks": "Crosswalks", "signals": "Signals"}).encode("utf-8")),
            "/api/v2/counties.geojson": ("application/json", json.dumps(counties).encode("utf-8")),
            "/api/v2/municipalities.geojson": ("application/json", empty_fc),
            "/data/basemap-layers.json": ("application/json", basemap),
            "/data/street-layer-snapshot.json": ("application/json", json.dumps(street_snap).encode("utf-8")),
            "/data/layers.json": ("application/json", json.dumps(street_snap["registry"]).encode("utf-8")),
            "/data/layers/index.json": ("application/json", json.dumps(street_snap["index"]).encode("utf-8")),
        }
        if not (ROOT / "public/vendor/map/maplibre-gl.js").is_file():
            fixtures["/vendor/map/maplibre-gl.js"] = ("application/javascript", maplibre_shim)
            fixtures["/vendor/map/maplibre-gl.css"] = ("text/css", b"")
            fixtures["/vendor/map/pmtiles.js"] = ("application/javascript", pmtiles_shim)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self):
                clean_path = self.path.split("?", 1)[0]
                if clean_path in fixtures:
                    ctype, body = fixtures[clean_path]
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                super().do_GET()

            def log_message(self, format, *args):
                pass

        handler = functools.partial(Handler, directory=str(ROOT / "public"))
        socketserver.TCPServer.allow_reuse_address = True
        cls.httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_map_workbench_hud_flows_and_query_deeplink(self):
        errors: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=CHROME_PATH if Path(CHROME_PATH).is_file() else None,
                headless=True,
                args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader"],
            )
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
                # Block external tile/font fetches so offline Chromium stays instant and deterministic
                page.route("https://**", lambda route: route.abort())

                page.goto(f"http://127.0.0.1:{self.port}/map/?q=Pasadena", wait_until="domcontentloaded")
                page.wait_for_selector("[data-unified-map][data-ready='true']", timeout=15000)
                page.wait_for_selector("#map-spatial-hud", timeout=5000)

                # 1. Verify ?q=Pasadena auto-populated location search
                self.assertEqual(page.locator("#atlas-query").input_value(), "Pasadena")

                # 2. Verify SDS Emerald flow bar, always-visible jurisdiction picker, and enabled Traffic signals preset
                active_bg = page.evaluate("getComputedStyle(document.querySelector('.esri-flow-btn.active')).backgroundColor")
                self.assertEqual(active_bg, "rgb(0, 87, 74)", f"Expected SDS emerald active tab, got {active_bg}")
                self.assertTrue(page.locator(".um-place-controls").is_visible(), "Jurisdiction controls must stay visible in Data flow")
                self.assertFalse(page.locator("[data-map-task='signals']").is_disabled(), "Traffic signals preset must be enabled")

                # 3. Verify Live Spatial Coordinate HUD shows WGS84 + CA State Plane Zone 5 ft
                hud_text = page.locator("#map-spatial-hud").inner_text()
                self.assertIn("CA Z5 E ", hud_text)
                self.assertIn("ft", hud_text)
                self.assertIn("Z", hud_text)

                # 4. Verify zero horizontal overflow
                overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                self.assertLessEqual(overflow, 1, f"Map desktop overflow: {overflow}")

                if SHOT_DIR:
                    SHOT_DIR.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(SHOT_DIR / "map_desktop_1440.png"))

                # 5. Switch to Export .DWG flow and verify CAD panel opens cleanly
                page.click(".esri-flow-btn[data-flow='export']")
                page.wait_for_selector("#map-cad-panel:not([hidden])", timeout=3000)
                self.assertFalse(page.locator(".um-place-controls").is_visible())

                # 6. Mobile 390x844 check
                page.set_viewport_size({"width": 390, "height": 844})
                page.click(".esri-flow-btn[data-flow='data']")
                page.wait_for_timeout(200)
                mob_overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                self.assertLessEqual(mob_overflow, 1, f"Map mobile overflow: {mob_overflow}")
                if SHOT_DIR:
                    page.screenshot(path=str(SHOT_DIR / "map_mobile_390.png"))

                self.assertEqual(errors, [], f"Map pageerrors: {errors}")
            finally:
                browser.close()

    def test_linelab_and_ctb_studio_render_cleanly(self):
        errors: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=CHROME_PATH if Path(CHROME_PATH).is_file() else None,
                headless=True,
                args=["--no-sandbox"],
            )
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))

                # LineLab check
                page.goto(f"http://127.0.0.1:{self.port}/cad/linelab/", wait_until="networkidle")
                bg = page.evaluate("getComputedStyle(document.querySelector('.preview-wrap')).backgroundColor")
                self.assertEqual(bg, "rgb(33, 40, 48)", f"LineLab dark canvas must match AutoCAD #212830, got {bg}")
                self.assertEqual(page.locator(".sds-pills").count(), 0, "LineLab must not render duplicate nav pills")
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 1)
                if SHOT_DIR:
                    SHOT_DIR.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(SHOT_DIR / "linelab_desktop_1440.png"))

                # CTB Studio check
                page.goto(f"http://127.0.0.1:{self.port}/cad/ctb/", wait_until="networkidle")
                self.assertGreaterEqual(page.locator(".aci-cell").count(), 200)
                self.assertEqual(page.locator(".sds-pills").count(), 0, "CTB Studio must not render duplicate nav pills")
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 1)
                if SHOT_DIR:
                    page.screenshot(path=str(SHOT_DIR / "ctb_desktop_1440.png"))

                self.assertEqual(errors, [], f"CAD studio pageerrors: {errors}")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
