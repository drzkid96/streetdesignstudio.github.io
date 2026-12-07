# Corridor CAD Topology & Inspector Rules Playbook

**Applies to:** Street Design Studio existing-conditions CAD extraction, LADOT/LA BOE corridor overhauls, `/poc/` datasets, and citywide basemap regeneration (`pipeline/asset_inventory/`).  
**Governing standards:** LADOT CAD Standards (Feb 2005, Plates 8–16), LA BOE Standard Plans (`S-410`, `S-442-4`, `S-481.0`, `S-481.1`), CA MUTCD (2026 / 2014 Rev. 8), and ADA Chapter 4.

---

## 1. Plain-Language Engineering & Inspector Invariants (Zero-Tolerance Rules)

Every corridor or intersection GeoJSON and `.DXF` produced by SDS must pass **all 28 hard cross-asset checks** in `pipeline/asset_inventory/topology_audit.py` with **0 violations** before release:

| # | Rule | Why It Matters on a Real Plan Sheet | Hard Audit Limit |
| :-: | :--- | :--- | :---: |
| 1 | **Back of sidewalk never crosses a curb line** | Property/back-of-sidewalk (`E-PL`) sits behind the sidewalk; crossing a curb (`E-CURB`) puts the property line in the street. | `0` crossings |
| 2 | **Curb lines are continuous** | Tile boundaries and tiny GIS breaks (`0.3–8.0 ft`) must stitch into continuous curb runs with `0.5 ft`-rounded circular curb return arcs. | `0` seam gaps |
| 3 | **Back-of-sidewalk lines are continuous & corners meet cleanly** | Collinear gaps stitch continuously (without ever bridging across a curb), and corner lines extend to meet cleanly behind curb returns only when neither ray crosses a curb. | `0` seam gaps |
| 4 | **Zero duplicate curb segments** | Overlapping Z16 vector tile curb segments must be collapsed before export. | `0` duplicate segments |
| 5 | **Zero duplicate back-of-sidewalk segments** | Overlapping or double-digitized back-of-sidewalk segments must be collapsed before export. | `0` duplicate segments |
| 6 | **Zero duplicate curb ramps** | Curb ramps within `8.0 ft` of an already-placed ramp collapse to a single clean ramp. | `0` duplicates |
| 7 | **Curb ramps reach the curb line (0.0 ft gap)** | Front lip and flared wing corners project directly onto the curb face polyline so ramps never float in the sidewalk or poke into the gutter. | `0` floating ramps |
| 8 | **Curb ramps never cross back of sidewalk** | Ramp run depth steps down and scales inward if needed so zero segments clip the `E-PL` line. | `0` SW crossings |
| 9 | **Curb ramps are proportionally to scale (LA BOE S-442-4 / ADA Ch. 4)** | `4.0 ft` clear throat; run depth (`2.5–6.5 ft`) scales to real local sidewalk width (`6.0 ft` standard 1:12 run on sidewalks `≥ 10 ft`) with proportional flared wings. | `0` out-of-scale |
| 10 | **Curb ramps clear of active 90° driveways** | No curb ramp lip overlaps a rebuilt driveway apron; conflicting ramps shift cleanly along the curb face outside the driveway wings. | `0` overlaps |
| 11 | **Driveways are straight 90° curb-to-sidewalk connections** | Rebuilt perpendicular to the curb face (`90.0°`) directly to the back-of-sidewalk line with LADOT Plate 13 bowtie diagonals and zero duplicates (`< 10 ft`). | `0` duplicates |
| 12 | **Same-code MUTCD sign deduplication (`≤ 18 ft`)** | Multi-source duplicate signs merge post-snap, keeping official LADOT codes/text while preserving Mapillary `streetview_url` links. | `0` duplicates |
| 13 | **No striping crosses another line perpendicularly** | Stop bars have zero gaps; DYCL never ends in a gap; no lane line or DYCL crosses perpendicularly (`≥ 40°`) through another stripe. | `0` stripe×stripe |
| 14 | **No striping crosses a curb line** | Lane lines, DYCL, and stop bars trim cleanly before every curb face (`E-CURB`) with angle-aware perpendicular clearance (`≥ 0.65 ft`) and 6-decimal rounding guard. | `0` stripe×curb |
| 15 | **Crosswalks verified against ADA curb ramps** | Every kept crosswalk records `ramp_status` (`both_ends`, `missing_one_end`, or `missing_both_ends`). Aerial/official crossings with missing ramps get explicit `ADA_MISSING_RAMP_*` inspector flags; unverified 0-ramp Mapillary-only phantoms are dropped. Connected ramps back-link via `crosswalk_id`. | `0` unverified 0-ramp Mapillary phantoms |
| 16 | **Crosswalks stay inside the street roadway** | Crosswalks off the street (in sidewalk/private property) are nudged back to roadway or dropped; ends clip `1.0 ft` inside opposite curb faces. | `0` off-road crosswalks |
| 17 | **At most 1 crosswalk per intersection leg** | Multi-pass detections collapse cleanly (`25 ft` any angle / `43 ft` parallel `≤ 29°`), preferring aerial/official + 2-ramp crossings. | `0` stacked legs |
| 18 | **Roadside furniture sits in parkways, never travel lanes** | Hydrants, streetlights, utility poles, cabinets, ped signals, signposts, and signs `≤ 26 ft` into travel lanes snap cleanly onto `sidewalk_parkway`; Mapillary points `> 26 ft` out in wide lanes drop. | `0` items in lanes |
| 19 | **Roadside furniture clear of 90° driveway aprons** | Any furniture landing inside a driveway apron shifts cleanly past the driveway edge (both directions tested across `driveway_zones`). | `0` items in driveways |
| 20 | **Signal equipment anchored to real intersections** | Cabinets (`≤ 85 ft`, 1 per `65 ft` post-snap, audited on both Point & Polygon), ped signals (`≤ 85 ft` of signal or `≤ 25 ft` of crosswalk), and mast-arm signal heads (`≤ 95 ft`) reject midblock CV false alarms. | `0` orphaned equipment |
| 21 | **Pavement arrows/symbols inside lanes with zero stacked collisions** | Off-road sidewalk symbols drop; stacked CV symbols within `16 ft` collapse (`7.5 ft` global min), preferring compound `through_left`/`through_right` arrows. | `0` off-road / stacked |
| 22 | **Global `0.5 / 0.0 ft` rounding** | Every normalized length, width, depth, span, and curb-return radius rounds to the nearest `0.5 ft` (`0.0` or `0.5`). | `0` unrounded dimensions |
| 23 | **No unflagged `R1-1` Stop signs on signalized approaches** | Mapillary CV `R1-1` bleed inside `55 ft` of a signal pole drops; agency `R1-1` records near a signal receive explicit `CONTROL_CONFLICT_STOP_AT_SIGNAL` flags. | `0` unflagged conflicts |
| 24 | **No false stop bars on free-flowing TWSC major or yield approaches** | Stop bars are gated by per-leg `approach_control` and suppressed on `free_flow` and `yield` approaches. | `0` false stop bars |
| 25 | **No Double-Yellow Centerlines (DYCL) on one-way / divided carriageways** | Confirmed one-way legs (`R6-1`, one-way ADT, or median-separated divided carriageways) emit only white lane markings. | `0` one-way DYCLs |
| 26 | **Minimum `7.5 ft` spacing between interior travel-lane lines** | Eliminates impossible narrow phantom travel lanes (`< 7.5 ft`) while allowing corroborated `4.5–8.5 ft` curb-edge bike/parking lanes. | `0` narrow lanes |
| 27 | **Lane configuration fits inside real LA BOE curb-to-curb envelope** | Every classified leg's allocated cross-section (`travel lanes + turn pocket + bike + parking`) fits within `curb_to_curb_ft + 3.5 ft`. | `0` over-allocated legs |
| 28 | **Complete weighted control & lane classification** | Every classified intersection records canonical `control_type`, weighted `source_scores` (GIS vs. Street CV vs. Aerial CV), and per-leg `lane_configurations`. | `0` incomplete records |

---

## 1B. Weighted Multi-Source Control & Lane Configuration Rules (`corridor_priors.py`)

SDS separates **what authoritative data sources say a street is supposed to look like (`prior`)** from **what overhead & street-level cameras actually see (`image_evidence`)**, fusing them with explicit domain weights:

- **Intersection Control Weights (`CONTROL_SOURCE_WEIGHTS`):** LADOT/County Signal GIS **`0.95`** · LADOT Stop/Yield GIS with `facing` bearing **`0.88`** · Mapillary 3D Signal CV **`0.72`** · OSM Control **`0.65`** · Mapillary 3D Sign CV **`0.60`** · OpenCV Z20 Aerial CV **`0.45`**.
  - **7 Canonical Types:** `signalized`, `pedestrian_signal` (HAWK / midblock), `all_way_stop` (AWSC), `two_way_stop` (TWSC — minor stop, major free-flow), `yield_controlled`, `roundabout`, `uncontrolled`.
- **Lane Configuration Weights (`LANE_SOURCE_WEIGHTS`):** OpenCV Z20 Road-Frame Aerial CV **`0.90`** · LA BOE Curb-to-Curb Width **`0.88`** · Mapillary 3D Arrows & Signs (`R3-17`, `R3-5..8`, `R6-1`) **`0.78`** · LADOT Parking Meters (`8 ft` parking prior) **`0.75`** · LADOT WalkBike **`0.70`** · LADOT ADT / TMC / Speeds **`0.65`** · LA Metro / LADOT Transit Routes **`0.55`** · LA County CAMS Street Class **`0.50`**.
  - Divided boulevards separated by raised median curbs keep BOTH parallel carriageways distinct (`divided_carriageway: true`) rather than collapsing them.

---

## 2. Shared Spatial Classifier & Exact LADOT CAD Layers

- **`classify_point_zone(pt, curb_segs, curb_grid, sw_segs, sw_grid)`** (`normalize.py`): Pairs `pt`'s nearest curb projection `c_proj` (`≤ 55 ft`) ONLY with the nearest same-block back-of-sidewalk `s_proj` within `1.5–28.0 ft` of `c_proj` (never crossing another curb segment), classifying `"roadway"`, `"sidewalk_parkway"`, `"private_property"`, or `"unknown"`. Both `normalize.py` and `topology_audit.py` call this exact shared function.

| Asset Category | LADOT Layer | Color / ACI | Linetype |
| :--- | :--- | :--- | :--- |
| Concrete curb, curb returns, 90° driveways, curb ramps | `E-CURB` | Cyan (`#00FFFF`, ACI 4) / White (ACI 7) for driveways & ramps | `CONTINUOUS` |
| Back of sidewalk / property line | `E-PL` | Yellow (`#FFFF00`, ACI 2) | `CONTINUOUS` |
| Striping (DYCL, lane lines, stop bars, crosswalks, arrows) | `E-STRP` | Magenta (`#FF00FF`, ACI 6) | `CONTINUOUS` / `LANELN` / `BIKELN` |
| Traffic signs & signposts | `E-SIGN` | White (`#FFFFFF`, ACI 7) | `CONTINUOUS` |
| Traffic signal poles, mast arms, heads, ped signals, cabinets | `E-SIGEQ` | Blue-Cyan (`#00A5FF`, ACI 140) | `CONTINUOUS` |
| Streetlights, utility poles, fire hydrants | `E-SIGCIVIL` | White (`#FFFFFF`, ACI 7) | `CONTINUOUS` |

---

## 3. Mandatory Topological Execution Order (`normalize_assets`)

Never reorder these passes — downstream passes depend on clean upstream geometry:

1. **Pre-deduplicate & bridge striping:** Bridge faded solid markings and merge pre-snap duplicate signs (`≤ 19 ft`), curb ramps (`< 8.5 ft`), and driveways (`< 10.5 ft`).
2. **Curb continuity & arcs FIRST:** Remove duplicate curb segments, stitch open curb endpoints (`≤ 8.5 ft`), fit `0.5 ft`-rounded circular curb returns, and index `curb_segs`, `curb_grid`.
3. **Curb-guarded back-of-sidewalk overhaul:** Split/trim any raw GIS back-of-sidewalk segment crossing a curb `1.5 ft` clear; remove duplicate segments; stitch open endpoints (`≤ 8.5 ft`) without crossing curbs; close perpendicular corners only when curb-clear; final zero-crossing sweep. Index `sw_segs`, `sw_grid`.
4. **Derived 90° driveways & cleared curb ramps:** Rebuild 90° driveways curb-to-sidewalk returning `driveway_zones`; snap S-442 curb ramps onto curb lines, clear any ramp overlapping a driveway apron, enforce zero back-of-sidewalk crossings, and record `_curb_lip_xy`.
5. **Crosswalk ↔ Curb Ramp Inspector pass (`_validate_and_align_crosswalks`):** Enforce roadway containment (nudge `16 ft` off sidewalk), test primary & perpendicular `90°` orientations between opposite curbs (`14–92 ft`), align longitudinally to matched ramps (`≤ 28 ft`), drop intersection-box (`< 18 ft`) and unverified `0-ramp` Mapillary phantoms, stamp `ADA_MISSING_RAMP_*` on aerial/official crossings missing ramps, collapse stacked crossings to 1 per leg, and back-link `crosswalk_id` onto ramps.
6. **Roadside Parkway, Driveway & Signal Inspector pass (`_enforce_inspector_placement_rules`):** Guard signal head proximity (`≤ 95 ft`); snap `ROADSIDE_TYPES` `≤ 26 ft` inside lanes onto parkways (drop Mapillary `> 26 ft`), clear driveway aprons across `driveway_zones`, re-check post-snap signal proximity/cabinet dedup (`≤ 65 ft`), clamp cabinets to `_sw_max_w`, re-dedupe post-snap signs (`≤ 19 ft`), validate stop bars/aerial striping, drop off-road symbols, and collapse stacked CV arrows (`≤ 16 ft`, compound-preferred).
7. **Non-crossing striping & final normalizers:** Snap stop bars cleanly to DYCL; trim striping at curbs and perpendicular stripes (`stop_bar > double_yellow > solid > broken`); assign final `normalized` CAD metadata (all dimensions rounded to `0.5 ft`); strip transient internal fields (`_curb_lip_xy`, `_sw_max_w`).

---

## 4. Imagery Computer Vision Fusion & Viewer Legibility

- **Street-level 3D CV (`pipeline/asset_inventory/mapillary_cv.py`):**
  - Requires `MAPILLARY_ACCESS_TOKEN` in environment only (never committed or logged).
  - Pulls `mly_map_feature_traffic_sign`, `mly_map_feature_point`, and `image` layer (`only_layers`) across Z14 tiles. Drops duplicate `"object--traffic-sign--front"` signpost emission (retaining `"object--support--traffic-sign-frame"`).
  - Physical clustering radii: `mutcd_sign` `26 ft`, `signpost` `24 ft`, `traffic_signal_head` `28 ft`, `pedestrian_signal_equipment` `24 ft`, `traffic_signal_cabinet` `42 ft`, `fire_hydrant` `45 ft`, `streetlight` `40 ft`, `utility_pole` `35 ft`, `pavement_marking` `24 ft`, `crosswalk` `38 ft`.
- **Overhead Aerial CV — Curb-Bounded Road-Frame `(s, n)` Image Reader (`pipeline/asset_inventory/aerial_cv.py`):**
  - Scans **100% of all signalized intersections** along every corridor (main street + ALL intersecting cross-street legs + `30–75 ft` offset T-legs) using live Esri World Imagery Z20 (`~0.40 ft/px`) with thread-safe tile caching and dynamic per-leg `s_max_ft` capping (`0.48 × distance` to adjacent signal) so midblock striping never overlaps.
  - Rectifies each outgoing street leg into a metric Road-Frame `(s, n)` strip bounded by exact LA BOE curb faces (`n_left`..`n_right`).
  - Uses **luminance-first paint scoring** (`dL + 1.5·max(0, dB)`, rejecting green foliage & vivid red/blue cars) with **`4.5×6.5 ft` morphological vehicle-blob suppression** + **`3.2 ft` horizontal top-hat** so parked or moving cars never generate striping noise.
  - Detects **White AND School-Yellow Continental/Ladder crosswalks** (skew-aware `-28°..+28°`, comparing 8-ft bar core against true outside asphalt `8–15 ft` out, preserving `bar_bearing_deg` parallel to travel lanes and styling School Yellow in `#FACC15` / ACI 2 on `E-STRP`), **Skew-aware 2-line Transverse crosswalks** (`-16°..+16°`), **Skew-aware Stop Bars** (`2–24 ft` upstream of crosswalk back edge on approaching half), **Double-Yellow Centerlines (DYCL)** via post-detection LAB yellow check, **White Solid & Broken Lane Lines**, and **Red Curb Paint**.
  - Road-Frame crosswalks clamp longitudinal curb-ramp alignment shift to `≤ 2.5 ft` in `normalize.py` so pixel-verified crossings stay dead-on the painted aerial bars while still linking ADA ramps within `28 ft`.
- **Browser CAD Viewer (`/poc/index.html`):**
  - Renders **Inspector Audit (22/22 Hard Checks)** scorecard card + Quick Inspect buttons (`Crosswalk Linked to Both Ramps`, `Crosswalk Flagged Missing Ramp`) + ADA warning badges + `100%` Road-Frame intersection/leg coverage metrics + per-frame **screen-space label collision avoidance (`placedLabels`)** with dark/light legibility pills on Aerial Photo mode.

---

## 5. Reproducible Commands to Scale & Verify

```bash
# 1. Regenerate 1st & Spring + all 3 flagship LA corridors with real imagery CV
python3 -m pipeline.asset_inventory.poc_la_corridor
MAPILLARY_ACCESS_TOKEN="<token>" python3 -m pipeline.asset_inventory.la_corridors_poc

# 2. Rebuild any arbitrary LA corridor / bounding box using the reusable CLI
python3 -m pipeline.asset_inventory.rebuild_basemap_overhaul --bbox <minLon,minLat,maxLon,maxLat> --out out.geojson

# 3. Run the hard 22-invariant LADOT/LA BOE Inspector Audit Gate (must exit 0!)
python3 -m pipeline.asset_inventory.topology_audit --all-corridors

# 4. Run unit tests + real-Chromium visual QA (inspect screenshots!)
python3 -m unittest pipeline/test_asset_inventory.py -v
SDS_POC_QA_SHOT_DIR=/tmp/sds_qa python3 -m unittest pipeline/test_poc_browser.py -v
```

**Never skip visual inspection:** Automated 22-invariant checks prove zero geometric/cross-asset violations, while Chromium screenshots with **Aerial Photo** toggled ON prove real-world alignment and drawing legibility.

---

## 6. Citywide PMTiles Master Corridor Spine Rules (R1–R8, 2026-12-07)

Citywide LA basemap PMTiles MUST NOT be generated as independent GIS/CV point and polygon drops. Every curbside regulation, driveway, curb ramp, crossing, dimension, and roadside physical asset MUST be derived from and validated against a single shared topological spine (**`curb_face.pmtiles` ↔ `back_sidewalk_normalized.pmtiles`**) via `pipeline/asset_inventory/master_corridor_spine.py` and audited by `pipeline/asset_inventory/corridor_topology_audit.py`:

1. **R1 — Single Master Curb Spine (1D Linear Referencing):** `curb_face.pmtiles` is the sole geometry source for all linear curbside regulations (`red_curb`, `meter`, `tans`). Every painted or regulated curb segment is sub-sliced directly from exact `curb_face` polyline vertices over station interval `[s0, s1]` (`0.000 ft` offset, zero parallel step-jogs or connected meter-GPS polylines).
2. **R2 — Strict Curb Mutual Exclusivity & Priority Hierarchy:** Every linear foot `s` of `curb_face` carries at most one physical curb-paint/parking state: **(1) Driveway opening (unpainted cut)** → **(2) Curb ramp lip** → **(3) Active Parking Meter / TANS bay (`PM ± 10 ft`, carving out over-broad `Red_Curbs_GC` block polygons)** → **(4) 24/7 Solid Red Curb (verified cited red curb, statutory CVC §22514 15-ft hydrant clearance, transit bus zones)**. Peak-hour `TANS` renders as a dashed amber overlay (`#D97706`, `dasharray: [4, 2.5]`) on `curb_face`, never as a second solid red line competing with 24/7 red curb.
3. **R3 — Driveway Exclusion Zones & Strict `[Curb, BSW]` Containment:** Hard ban on driveways where local curb Menger radius `R ≤ 50 ft` (curved corner returns, LADOT MPP §321), chord sag `> 0.65 ft`, within `16 ft` of a verified crosswalk curb landing, or within `14 ft` of a curb ramp. Both front corners `(C1, C2)` sit flush on `curb_face` (`0.00 ft` gutter overhang) and both back corners `(B1, B2)` sit flush at `min(d_left, d_mid, d_right)` to `back_sidewalk` (`0.00 ft` parcel overshoot).
4. **R4 — Standardized Symmetric S-442-5 Curb Ramps + 100% Crosswalk Endpoint Coverage:** Zero independent 4-vertex curb snapping (`0.0%` asymmetric wings or skewed flares). Every ramp uses one of 3 finite symmetric templates (`RMP-DIAG-CORNER`, `RMP-PERP-SINGLE/DUAL`, `RMP-PARALLEL`). Every verified crosswalk curb landing (`57,292` endpoints) with a real sidewalk behind curb must have a standardized curb ramp within **`13.5 ft`** (`src="cw_receiving"` where added).
5. **R5 — Continuous Gap-Free Back-of-Sidewalk:** Zero open degree-1 `back_sidewalk` breaks around curb ramps or driveways; micro-cracks (`≤ 4.5 ft`), collinear driveway/ramp gaps (`≤ 68 ft`), L-corners (`≤ 55 ft`), chamfered corners, and T-junctions are healed globally strictly behind `curb_face` (`0` curb crossings).
6. **R6 — Curb-to-Curb Crosswalks & Curb-Anchored Limit Lines:** Verified crosswalks raycast perpendicular to actual `curb_face` on both sides (`1.5 ft` LADOT S-481.0 gutter clearance); approach limit lines extend cleanly to the right curb face (`-1.2 ft`).
7. **R7 — Hard Right-of-Way Spatial Zoning for ALL Physical Assets:** Every physical asset is zoned strictly against `(roadway | curb_face | sidewalk_parkway | private_parcel)`:
   - **Private parcel (`> 1.5 ft` behind `back_sidewalk`):** Forbidden for all public ROW assets (`SIGN`, `GUIDE`, `SIG-HD`, `PED`, `CAB`, `SL`, `FH`, `UP`, `PM`, `CB`). Snap into parkway if within `12 ft` of `back_sidewalk`, else drop as SfM triangulation scatter.
   - **Live travel lanes (`> 1.0 ft` street-side of `curb_face`):** Allowed ONLY for `sewer_manhole (MH)` and `storm_manhole (SD-MH)`. Roadside assets inside lanes snap into parkway (`+2.0 ft` behind curb, cleared outside driveways & ramps) if within `38 ft`, else drop.
   - **Catch Basins (`CB`) vs. Storm Manholes (`SD-MH`):** Structures `≤ 8.5 ft` from `curb_face` snap strictly flush onto `curb_face` (`CB`, outside driveways & ramps); structures `> 8.5 ft` inside travel lanes reclassify cleanly to `storm_manhole (SD-MH)`.
   - **Signal Hardware (`SIG-HD`, `PED`):** Raw Mapillary 3D viewing-angle clouds collapse (`28 ft` corner clustering) onto at most 1 clean corner signal assembly per signalized corner parkway (within `75 ft` of a confirmed signalized intersection, strictly inside `[curb_face, back_sidewalk]`), storing `obs_heads` provenance while eliminating live-lane/building blue confetti.
8. **R8 — Collision-Free CAD Dimensions:** Any `curb_dim` (`C-C`) dimension line within `8.5 ft` of a `limit_line` or `crosswalk` shifts cleanly `12 ft` away from the intersection along the straight approach leg (re-raycasting exact curb-to-curb width at the clear station).

---

## 7. Aerial-Precision Corridor Rules & Mandatory LARIAC6 Verification (`corridor_aerial_precision.py`, 2026-12-07)

Never declare a basemap clean from blank-canvas CAD plots or masked metrics. Every citywide PMTiles build MUST additionally satisfy Rules **R9–R12** and pass **all 16 unmasked hard gates** in `pipeline/asset_inventory/corridor_topology_audit.py` plus direct **LA County LARIAC6 4-inch ortho overlay visual QA**:

1. **R9 — Unified Divided-Boulevard Envelopes & Raised Medians:** Parallel dual-carriageway arterials in LA BOE `[341]` (e.g., Santa Monica Blvd, Sepulveda Blvd, San Vicente Blvd, Victory Blvd) and their short internal connector stubs merge into ONE unified intersection envelope. Zero `double_yellow` centerlines on one-way carriageways or internal stubs; wide divided corridors (`≥ 76 ft` C–C) emit curb-centered rounded-nose `median_curb` loops terminating clear of crosswalks.
2. **R10 — Authoritative LADOT `[161]` Crosswalk Styles, Skew Alignment & Pedestrian Scrambles:** Every crosswalk honors exact LADOT `[161]` attributes (`Standard` → `crosswalk_std`, `Continental`/`Ladder` → `crosswalk`, `Decorative`/`Pavers` → `crosswalk_dec`, `Scramble` → diagonal `"X"` `crosswalk_scramble`, `Color=1` → yellow school crossings). Crosswalks align parallel to the actual cross-street curb axis (`cross_dir`) connecting corner-to-corner with BOTH ends landing within `≤ 5.0 ft` of LA BOE `curb_face` and a receiving S-442-5 curb ramp within `≤ 18.0 ft` (BOTH enforced as hard unmasked fail gates — never demoted to notes). Approach limit lines sit `5.0 ft` behind final crosswalks on external approaches only; zero DYCL or lane lines may cut through any crosswalk or intersection box.
3. **R11 — Curb-Side Bus Priority Lanes & Class II/IV Bike Lanes (Zero Centerline Stripes):** All 31 LADOT `[158]` Bus Priority Lanes offset strictly to their active directional outer curb lane (`5.5 ft` inward from `curb_face` along BSW-verified inward roadway normals). All LADOT `[157]` Class II/IV bike lanes offset strictly to outer curb-side bike lanes (`4.8 ft` inward, or `11.5 ft` beside metered bays); Class III unstriped `Route`/`Sharrow` centerlines are suppressed from solid painted striping.
4. **R12 — Authoritative LA BOE `[327]` Drive-Sidewalks, Stale Roadway Parcel Purge & Curb-Edge Parking Labels:** Commercial and arterial driveways ingest all 119,785 authoritative LA BOE `[327]` `Drive-Sidewalk` polygons + `[323]` Alleys + `[325]` Driveways with exact measured curb openings (purging unverified Mapillary 3D driveway guesses that hallucinate `X`s on solid building fronts). Stale assessor ROW/street-bed parcels overlapping active street centerlines are purged from `parcels_la` and `parcel_labels_la`, and all parking/sweeping text labels relocate strictly onto the sidewalk parkway (`+2.5 ft` behind curb, zero labels in travel lanes).
5. **Mandatory LARIAC6 4-Inch Ortho Visual Sign-Off:** Every complex intersection review sheet MUST display razor-sharp CAD vectors overlaid directly on LA County LARIAC6 4-inch orthophotography side-by-side with the clean CAD basemap, inspected visually element-by-element before merge.


