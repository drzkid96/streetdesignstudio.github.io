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

---

## 8. 2026-12-07 Ecosystem Charter Alignment (`Handoff B` — City of Los Angeles Asset Map)

Governed by Adrian's 2026-12-07 master directive (`2026-12-07_ORCH_RULES.md` & `2026-12-07_B_la-asset-map.md`):

1. **Observed Existing-Conditions Curb Ramps (`observed_curb_ramps.py` — reverses commit `55d5d50`):** Existing conditions show what is actually there. Preserves surveyed `LA BOE [327] Sidewalks WHERE FEATURETYPE='Ramp'` polygon footprints, observed curb widths, depths, real wing asymmetry, ramp types, and orientations (with `LA BOE [322]` point fallback only where no `[327]` polygon exists). Attaches a standard-plan label (`LA BOE S-442-5`) ONLY where observed geometry matches within `1.0 ft`. Never fabricates synthetic `cw_receiving` ramps; missing receiving ramps are flagged honestly in Gate `G07` and the LA coverage report.
2. **Zero Google Satellite / Google Street View Extraction (`rules/data-sources.md`):** Bulk extraction and attribution from Google Street View (`df9c469`, `035be99`) and Google Satellite (`aa0be5a`) are permanently stopped. All `6,285` Google Sat crosswalks are replaced by authoritative `LADOT [161]`; all legacy Google Street View features are re-verified against `Mapillary v4 3D` and `LARIAC6 2020 4-inch` imagery or relabelled `probable` / `obstructed` with zero `gsv_*` or `google_*` tags remaining.
3. **True Circular-Arc Curb Returns (`curb_return_arcs.py` — `rules/curb-geometry.md`):** Emits `curb_returns_arcs.pmtiles` with exact `PC`, `PT`, center, fitted `radius_ft` (never forcing standard radii; standard-plan label attached only within `1.0 ft`), DXF bulge, tangency check (`<= 3.0°` else `non_tangent=True`), compound-arc splitting above `0.5 ft` RMS, and `low_confidence` flagging above `1.0 ft` RMS. Structured with an adapter hook to consume `pipeline/curb_recon/` directly once Handoff A merges.
4. **Canonical Verification States & City of LA Coverage Report (`la_verification_and_coverage.py` — `rules/coverage-and-verification.md`):** Every feature across all 11 City of LA basemap PMTiles and every road segment/intersection carries one canonical `verification_state` (`confirmed_present`, `confirmed_absent`, `probable`, `obstructed`, `insufficient_imagery`, `conflicting`) + `source_image` + `source_image_date`. Publishes `la-coverage-verification-report.json` by road segment, intersection, and asset category (never counting boundaries, centerlines, or tiles as coverage).
5. **CAD Export Text Convention (`export.py`, `gpkg_export.py` — `rules/drafting.md`):** All CAD DXF exports define `STYLE ROMANS` (`romans.shx`), set `$TEXTSTYLE = ROMANS` and `$TEXTSIZE = 3.25`, emit every `TEXT` entity at `ROMANS` height `3.25` drawing units, and emit true DXF `ARC` / bulge-`LWPOLYLINE` entities for curb returns.
6. **Zero Checks Moved Out of Flag Count (`corridor_topology_audit.py`):** All **20 hard gates (`G01`–`G20`)** remain inside the unmasked flag count.

---

## 9. Handoff D & ORCH_RULES v2 Revision (Independent Validation & Aerial-First Pipeline, 2026-12-07)

Supersedes Section 8 where they differ (`2026-12-07_ORCH_RULES_v2_google-key.md` & `2026-12-07_D_la-revision-per-validation.md`), validated by the independent orchestrator suite (`sds_validate.py`, `aerial_check.py`, `dxf_check.py`):

1. **G4 Canonical Provenance & Verification Schema (`handoff_d_layers.py`):** 100% of features across every City of LA PMTiles archive carry `jurisdiction="la_city"`, `src`, `img_date`, and `verification` (`observed_aerial`, `observed_streetview`, `agency_record_confirmed`, `agency_record`, `rule_inferred`, `not_visible`, `conflict`).
2. **NAD83(2011) → ITRF2014(2020.1) Datum Alignment (`curb_face_primitives.py`):** All LA BOE / LADOT / Assessor NAD83 GIS vectors shift uniformly by `(-3.15 ft, +1.75 ft)` in `EPSG:2229` onto LARIAC6 2020 Web Mercator (GPS-native `mapillary_v4_3d` features remain unshifted), eliminating systematic ~3.6 ft aerial registration error (`V-A1`).
3. **Aerial-First Pavement Markings & Observed/Inferred Split (`aerial_markings_la.py`):** Purges residential `Local` and median false `double_yellow`s, scans all Arterial/Collector centerlines against LARIAC6 2020 Z20 (`0.405 ft/px`) to place `double_yellow`, `twltl`, and intersection-trimmed `lane_line` strictly where paint exists, snaps LADOT `[161]` crosswalks onto painted bars (preserving `V-R1` curb closure), promotes only aerial-visible stop bars to `observed_aerial` `limit_line`, routes all unconfirmed 5-ft setback limit lines / model lane lines / shadowed centerlines into `pavement_markings_inferred.pmtiles` (styled dashed grey `#94A3B8`), moves all `curb_dim` / `curb_dim_lbl` / `lane_dim` into `cad_annotations_la.pmtiles`, and separates statutory CVC §22514 hydrant & bus red curbs into `red_curbs_inferred_la.pmtiles`.
4. **Curb Face Primitives (`curb_face_primitives.py`):** Decomposes continuous LA curb polylines into pruned straight tangent `LINE` runs (`V-G1`) and fitted circular curb-return `ARC` primitives (`primitive="arc"`, `n_arcs=1`, `radius_ft`, `PC`, `PT`, `bulge`, `rms_ft`, breaking across straight tangents >18 ft so closed islands retain all 4 returns, `V-G2`) with `(0.05, 3.05 ft]` endpoint gap closure (`V-T1`).
5. **Budget-Guarded Google Street View Confirmation (`gsv_targeted_verify.py`):** Enforces `ORCH_RULES v2` G1–G3 (`GOOGLE_MAPS_API_KEY` from local env only, `$130` hard cap / `$117` 90% stop, pre-batch `google_usage_ledger.csv`, free Metadata-first panorama selection) targeting crosswalk ends missing ramps, curb colour runs, and `not_visible`/`conflict` features.
6. **10-Site Native AutoCAD R2010 DXF Export (`dxf_10_sites_export.py`):** Exports one EPSG:2229 US survey feet (`$INSUNITS=2`) DXF per named validation intersection with native `ARC` + `LINE` entities on `E-CURB` (0 chord chains < 3 ft) and 100% `ROMANS` text at height `3.25` (`V-D`).

---

## 10. Handoff F — Intersection-First Lane Model, Block References & M1–M9 Relationship Rules (`intersection_lane_model.py`, 2026-12-08)

Adds to Handoffs B and D (`2026-12-08_F_intersection-model-lane-logic-blocks.md`, validated independently by `validate/marking_rules.py` rules `M1`–`M9`):

1. **Intersection Object & Lane Model First (`intersection_lane_model.py`):** Builds canonical City of LA intersection objects (`int_id`, node, legs sorted by bearing, signal/stop control) directly from datum-aligned street centerlines, traffic signal heads, and `curb_face_primitives` before reconciling any markings. Nothing longitudinal runs through crosswalks (`M6b = 0%`), curbs (`M6c = 0%`), stop bars (`M5f = 0%`), or intersection centers (`M8g`).
2. **Everything Non-Line is a CAD Block Reference (`M1a–d`, `M2`, `M3`):** All `mutcd_arrow`, `pavement_legend`, `citywide_physical_assets`, and `street_trees_la` features publish strictly as `Point` geometries with CAD library `block`, travel/curb-aligned `rot` (degrees CCW from East), `scale=1`, and `base` insertion point (`stop_bar_end`, `center`, `post`). Arrows reconcile strictly inside drawn lanes (`8.5–20 ft`), centered clear of lines (`M2a/b/d/e`), left only in Lane 1 (`M3a/b`), right only in curb lane (`M3c`).
3. **Crosswalks & Topology-Locked Stop Bars (`M4a–c`, `M5a–g`, `M8b`):** Every crosswalk carries `bar_w=2.0` (24 in bars) or `line_w=1.0` (12 in two-line) plus `xw_type`/`style`, with two-line ends landing directly on `curb_face` (`<= 0.5 ft`, `M4c`). Every controlled approach carries ONE continuous 12-in stop bar (`line_w=1.0`) running strictly from `double_yellow`/median to right curb (`0.0 ft` gap, `>= 4.0 ft` clear of crosswalk, parallel within `<= 3°`, square to lanes `<= 10°`, `M5a–g`), and every `double_yellow` / `lane_line` endpoint snaps directly onto its stop bar, crosswalk, or peer piece (`M6a`).
4. **Open-Bottom Curb Ramps & Non-Overlapping Driveways (`M7a–c`, `M9a–e`):** Observed LA BOE `[327]`/`[322]` curb ramps publish as open U-shaped `LineString`s touching `curb_face` (`<= 1 ft`) with ZERO bottom curb-coincident edge (`M7a/b/c`). Driveway aprons deduplicate all overlaps `> 14%` (`M9d`) and touch curb (`M9e`); roadside physical assets & trees deduplicate per `asset_type` within `6.8 ft` (`42 ft` for railroad crossings, `M9a`).
5. **Published Per-Intersection QA Layer (`intersection_qa.pmtiles`):** Publishes one point per City of LA intersection carrying `int_id`, `control`, `legs`, `lanes_in`, `lanes_out`, `image_read`, `flags`, and `clean`.

---

## 11. Handoff G — Hard Acceptance Gates After Live-Map Review (`handoff_g_gates.py`, 2026-12-08)

Adds mandatory pre-publish hard gates (`2026-12-08_G_gates-red-curb-bus-lanes-driveways-labels.md`):

1. **G1 — Never Replace Published Files in Place & Zero-Regression Red Curb Coverage:** Every rebuild publishes to a brand new dated folder (`data/basemap/2026-12-08-la/`) and runs an automated per-kind feature count and total length comparison on a 70-tile sample against the archive it replaces (`red_curbs_la_20261206-boe-curb.pmtiles`); any kind dropping `> 2%` blocks publication. Restores 100% of `2026-12-06` BOE-curb `red_curb_cited` and `red_curb_hydrant` coverage merged with the expanded `red_curb_bus` coverage, datum-aligned to LARIAC6 2020.
2. **G2 — Bus Lanes & Bikeways Are Lane Paint, Never Street Centerlines:** Extracts agency route alignments out of `pavement_markings` into dedicated `bus_lane_routes.pmtiles` and `bikeway_routes.pmtiles` layers; retains ONLY curb-lane markings (`>= 8 ft` from centerline, `<= 13 ft` from curb) plus `BUS LANE` / `BIKE LANE` Point block references inside `pavement_markings.pmtiles` (`0%` centerline bus/bike lines).
3. **G3 — Zero Overlapping or Touching Driveways:** Enforces strictly zero apron overlap or touch (`0.15 ft` minimum separation) and excludes all aprons colliding with curb return arcs, crosswalks, or curb ramps.
4. **G4 — Crosswalk Landings Meet Curb Ramps (`M4d`):** Extends both two-line (`width_in=12`) and continental (`width_in=24`) crosswalks to curb-to-curb landings so bars meet observed curb ramps; logs any missing ramp (`no_ramp_at_landing`) or uncrossed ramp (`ramp_without_crossing`) in `intersection_qa.pmtiles`.
5. **G5 — Zero Published Sign Posts Without a Sign Code (`M10a = 0%`):** Publishes only sign posts matching the canonical CA MUTCD `SIGN_CODE` pattern with `codes`, `faces`, `facing`, and parkway `label_at`; moves unreadable/generic posts (`SIGN`, `GUIDE`, `D-SIGN`, blank) to `sign_posts_unread.pmtiles`.
6. **G6 — Collision-Free Street Name Labels (`street_name_labels.pmtiles`):** Publishes Title Case mid-block anchors with spelled-out suffixes placed behind back of sidewalk `>= 2 ft` clear of all published lines, symbols, and sibling label boxes.
7. **G7 — Plain Selection Card Attributes:** Stamps `asset` (plain name), `basis` (`aerial`, `street_view`, `agency_record`, `estimated`), `img_date`, and plain-English `src` on 100% of published features across every layer (moving raw agency codes to `debug`).

---

## 12. Handoffs H & I — Paint-Only Markings, Compass Sign Facing & Map-Wide Deduplication (`handoff_i_facing_dedup.py`, 2026-12-08)

Supersedes Sections 9–11 where stricter (`2026-12-08_H.md` and `2026-12-08_I.md`, validated independently by `sds_validate.py`, `marking_rules.py`, `duplicates.py`, `aerial_check.py`, and `dxf_check.py`):

1. **H1 & H2 — Paint-Only Longitudinal Markings & Stop Bars:** Every longitudinal line in `pavement_markings.pmtiles` is aerial-read (`basis="aerial"`) and carries canonical `pattern` (`double_yellow`, `twltl_pair`, `broken_white`, `solid_white`, `edge`); every model/template lane line and every `estimated` / `rule_inferred` stop bar routes strictly to `pavement_markings_inferred.pmtiles` (`style_role="inferred"`, `basis="estimated"`).
2. **H3, H5 & H8 — Zero Fabricated Ramps, Honest `legends_read` QA Flag, and Honest Red Curb `basis`:** Zero synthetic curb ramps are ever added to satisfy `M4d`; missing landings are logged in `intersection_qa.pmtiles` (`no_ramp_at_landing`). Every intersection in `intersection_qa.pmtiles` stamps `legends_read = false` whenever aerial legend extraction has not been completed so absence is never mistaken for no paint. Red curb segments carry `basis="agency_record"` or `basis="estimated"` (never `"aerial"` unless directly read from imagery).
3. **H7 & Publication Governance (Section 2):** Publishes new LA basemap releases to a new immutable folder (`data/basemap/2026-12-08-la-r1/`) on `streetdesign-map-data` `gh-pages` without modifying `2026-11-30/`, `2026-12-06/`, or `2026-12-08/`. Pipeline PRs on `streetdesignstudio.github.io` branch off current `origin/main` (`ef7f2872`, PR #98), preserve orchestrator ownership of `public/js/map/*`, `src/map/unified.html`, and `data/reference/map/basemap-layers-20261206.json`, and deliver the complete layer contract table in `STATUS`.
4. **I1 — Authoritative Compass `facing` on 100% of Published Sign Posts:** Every published sign post in `citywide_physical_assets.pmtiles` carries `facing` (compass bearing in degrees the sign face points toward, `0° = North` clockwise; northbound traffic on east side → `facing = 180°`, `rot = 90°`, DXF rotation `(270 - facing) % 360`), `side` (`right` or `median`), and `facing_basis` (`agency_sgn_dir` or `lane_travel_direction`). Gate: `0` published sign posts without `facing` and `>= 95%` right-of-travel agreement.
5. **I2 — Map-Wide Single-Record Asset Deduplication (`duplicates.py`):** Merges same-type point assets within `3.4 ft` (`42 ft` for railroad crossings) keeping the highest-authority/fullest record and preserving merged secondary provenance in `src_also`. Gate: `0.0%` stacked (`<= 0.5 ft`) and `< 0.5%` within `3.0 ft` across every published point asset type.



