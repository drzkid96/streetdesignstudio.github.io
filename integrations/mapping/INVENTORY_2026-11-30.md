# Mapping integration inventory — 2026-11-30

This inventory records the datasets and tools verified for the SSS map consolidation. Counts refer
to saved records at the stated snapshot. They do not imply a complete physical inventory, current
field conditions, or independent survey verification. Existing producer repositories and earlier
deliverables remain preserved.

Current execution scope: consolidate the available basemap and non-sign reference layers. Signs
are deferred by the current user direction. The historical sign, scan and model audit is retained
in full below; its inclusion here does not reactivate sign integration or publication.

## 1. Existing municipal standards atlas

The published [SSS geographic API](https://streetdesignstudio.github.io/api/v2/layers.json)
declares snapshot **2026-11-26**, version 2 and EPSG:4326. Its live layer manifest and places list
were cached and checked for this inventory. Summing the seven county records gives:

| Content | Verified records | Meaning |
|---|---:|---|
| Incorporated municipalities | 209 | `kind=city` entries; seven additional county entries make 216 place records |
| Road intersections | 415,477 | TIGER/Line topological road-node crossing records |
| Road ownership paths | 200,245 | HPMS-derived ownership/classification paths |
| Transit stops | 49,014 | Caltrans statewide stop-inventory records assigned to these counties |
| Pasadena road context | 4,216 | City GIS street records used as contextual lookup geometry |

Coverage is Imperial, Los Angeles, Orange, Riverside, San Bernardino, San Diego and Ventura
counties. The source set is CDT/CDTFA city and county boundaries, 2025 Census TIGER/Line road
topology, 2024 FHWA/BTS HPMS, Caltrans transit stops and State Highway Network postmiles, plus the
Pasadena street inventory. Exact publisher URLs are in the API manifest's `sources` and
`roadContext.sources` objects.

The atlas owns jurisdiction identity, municipal standards lookup, regional street/intersection
search and the HPMS ownership reference. Ownership classification is contextual road information;
it does not establish legal right-of-way boundaries. Stop and intersection records are source
records, not deduplicated counts of physical platforms or field-confirmed junctions. The atlas's
existing worker and partitioned SQLite contracts remain the data lookup mechanism.

## 2. LA available-street-basemap collection

The completed **2026-11-30** compilation contains **35 GIS layers and 5,787,745 feature rows**,
**10 current CAD products**, and **29 logical Shapefile products**. Transport splitting produces
more files than logical products: the SHP delivery comprises 34 files, including byte parts and
two transport manifests. The current CAD set is nine v2 DXF bundles plus the separately verified
ramp POINT product. Earlier CAD versions remain retained.

The master is `LA_COUNTY_AVAILABLE_BASEMAP_EPSG2229_2026-11-30.gpkg`, 2,555,060,224 bytes, SHA-256:

```text
22125f9fbac152e19db97978baf1c36b39e1400e85a0e4e7dc992d9d98217e9e
```

Its coordinates are **NAD83 / California zone 5, EPSG:2229, US survey feet**. CAD uses unshifted
XY, Z=0 and `INSUNITS=21`. CAD readback, matched SHP checks and the independent curb/backwalk
network tests passed. No DWG conversion or AutoCAD-engine validation is represented by these
deliverables. The raw master exceeds GitHub's per-release-asset limit; publish its compressed
archive or verified transport parts rather than committing the raw GeoPackage to Git.

### Main geometry products

| Product | Main geometry | Retained uncertainty or distinction |
|---|---:|---|
| Inferred curb face | 42,904 globally joined lines; 76,782 accepted CAD arcs | 41,450 review fragments, OFF in CAD |
| Inferred back of sidewalk | 97,827 joined lines; 41,078 accepted CAD arcs | 230,007 review fragments, OFF in CAD |
| Driveway symbols | 357,842 accepted bowties, each with two diagonals and two side legs | 21,706 rejected-symbol outlines, OFF; 35,375 accepted oriented-box symbols remain ON with their method flag |
| Culver / West LA pavement boundaries | 154 area features | Polygon rings include holes and mapped closures; separate from physical curb faces |
| Parkways | 676,277 areas | Area boundaries; no claim that every edge is curb |
| Alley sidewalks | 14,539 areas | Area boundaries |
| County CAMS roads | 384,782 source features | Addressing/cartographic centerlines |
| OSM kerbs | 1,965 lines | Supplemental mapped kerbs, retained as a separate provider |
| Pasadena curb markings | 280 lines | Geographically partial curb-color pilot |
| Ramp inventory | 91,759 points | 79,527 recorded presence points and 12,232 `HASRAMP=No` points; not 91,759 existing ramps |

Main curb and backwalk CAD arcs are certified within 0.02 foot of their input linework, with
tangency within 3 degrees. The CAD-matched SHP represents the same primitives with circular chord
error at most 0.005 foot. These processing tolerances do not describe positional accuracy. The
GeoPackage contains the globally joined lines before CAD fitting, so use the CAD-matched SHP
when exact agreement with the drawing primitives is required.

The 35 layers cover original/cleaned areas, inferred drafting lines, explicit review and opposite
boundary diagnostics, street/block context, OSM transport areas and kerbs, boundaries, Pasadena
curb markings, NOAA tile indices, Culver context areas and municipal/grid coverage tables. The
master retains a selected harmonized attribute set. Complete original provider fields and
geometries remain in the archived source snapshots.

### Source vintage and completeness

The six [City BOE mapped-area layers](https://services5.arcgis.com/7nsPwEMP38bSkCjy/arcgis/rest/services/Sidewalks_Mapped_Areas/FeatureServer)
supplied 3,857,392 records. Their documented mapping basis is **2014 LARIAC imagery, digitized in
2017**. Detailed curb, sidewalk and driveway coverage is concentrated in the City of Los Angeles.
Downloading and packaging in 2026 does not change that source vintage. The map keeps these in a
historical/reference family with separate source and extraction dates.

All ten extracted City/NavigateLA service layers reconciled with their recorded source ID
inventories and stable counts, totaling 5,614,553 downloaded rows including overlaps. These were
independent service snapshots. BOE curb records have priority by `CURB_ID`; the alternate 1,664,918
NavigateLA curb rows remain archived. Compliance parcels contain 7,025 rows but 7,017 distinct
provider OIDs, so provider OID alone cannot identify every retained row.

Supplemental sources include the Culver open-data archive; County CAMS roads and municipal land
parts; Pasadena's partial curb-color pilot; and a complete response to a specifically bounded
OSM county/tag query. That OSM query returned 3,617 unique source objects. Two invalid relations
remain raw exceptions; 1,965 kerbs and 1,672 transport areas were emitted, with 22 objects serving
both roles. Transport areas include pedestrian/cycle surfaces and islands.

NOAA contributes **13,810 LiDAR tile-index polygons and 13,810 DEM tile-index polygons** with URLs
and metadata. The advertised 335 GB point-cloud and 29 GB DEM payloads were not downloaded.
No Nearmap dataset or public vector layer for the documented LARIAC5 EOP/back-of-curb pilot was
recovered. These are explicit availability limits, not missing work relabeled as completed data.

### Published web geometry

The final locally validated set contains **20 logical source layers, 19 display themes and
21 PMTiles archives**, totaling **297,361,420 bytes**. All 21 archives are below **65,000,000 bytes**.
The archives are now published through [FP data PR 2](https://github.com/drzkid96/fp-sign-inventory/pull/2)
(merged at `f16579f5997cafe0bdfba5582df908f3eb7552dc`). Full-file SHA-256 verification passed in CI,
and 63 live HTTP range checks across all 21 archives verified byte equality, total lengths and CORS.
The original snapshot manifest retains its preparation-time status; the separate
[hosting receipt](https://drzkid96.github.io/fp-sign-inventory/data/basemap/publication-verified-20261130.json)
records live publication. SSS interface deployment is a separate gate.

The thematic combined download was also repaired through
[FP data PR 1](https://github.com/drzkid96/fp-sign-inventory/pull/1), now merged. Its
[versioned release](https://github.com/drzkid96/fp-sign-inventory/releases/tag/data-repair-46457491265-1)
contains all 22 indexed layers and 292,045 records, including 122,986 retained OSM records with their
2026-07-24 source date unchanged. The historical source audit below describes the earlier snapshot.

| Logical source layer | Input records | Archives | PMTiles bytes | Actual minimum / maximum zoom |
|---|---:|---:|---:|---|
| `curb_face` | 42,904 | 1 | 38,874,781 | 13 / 17 |
| `back_sidewalk` | 97,827 | 1 | 43,279,102 | 14 / 17 |
| `driveway_x` | 357,842 | 1 | 38,569,195 | 15 / 17 |
| `driveway_sides` | 357,842 | 1 | 37,249,809 | 15 / 17 |
| `ramp_inventory` | 91,759 | 1 | 4,809,622 | 13 / 16 |
| `county_street_centerlines` | 384,782 | 2 | 119,381,767 | 8 / 15 |
| `pavement_areas` | 154 | 1 | 2,662,796 | 11 / 16 |
| `osm_kerbs` | 1,965 | 1 | 808,340 | 13 / 17 |
| `osm_transport_areas` | 1,672 | 1 | 736,530 | 12 / 16 |
| `pasadena_curb_markings` | 280 | 1 | 82,552 | 13 / 17 |
| `alley_sidewalk_areas` | 14,539 | 1 | 2,993,599 | 14 / 17 |
| `sidewalk_inventory_areas` | 12 | 1 | 328,394 | 13 / 16 |
| `sidewalk_compliance_parcels` | 7,025 | 1 | 1,401,324 | 13 / 16 |
| `block_areas` | 756 | 1 | 233,816 | 11 / 15 |
| `culver_freeway_areas` | 2 | 1 | 41,206 | 11 / 15 |
| `culver_water_areas` | 3 | 1 | 9,903 | 9 / 14 |
| `culver_state_park_areas` | 1 | 1 | 2,611 | 9 / 14 |
| `noaa_lidar_tile_index` | 13,810 | 1 | 2,952,073 | 9 / 13 |
| `noaa_dem_tile_index` | 13,810 | 1 | 2,093,825 | 9 / 13 |
| `coverage_main_grid` | 4,845 | 1 | 850,175 | 8 / 12 |

The **1,391,830** summed input rows include both the X and side-line roles for each of the
357,842 driveway symbols. They are not a count of unique physical assets. The two driveway
source layers form one display theme.

**Curb-face and back-of-sidewalk tiles use the CAD-matched SHP inputs.** They do not use the
pre-fit joined curb/backwalk lines in the GeoPackage. Their matched SHP curve chords preserve
the documented 0.005-foot processing agreement before additional web generalization. The other
18 logical source layers use their named layers in the preserved GIS master.

The original 113,337,871-byte CAMS archive remains preserved. The selected web delivery replaces
that single transport unit with north and south archives of **62,000,885** and **57,380,882** bytes.
The split uses each full source geometry's WGS84 centroid latitude at **34.09°N**. North contains
**170,471** records and south **214,311**, preserving all **384,782** records exactly once. Both
archives retain vector source-layer `county_street_centerlines`. Full geometries, feature IDs and
property IDs remain unchanged. Geographic bounds can overlap at the split; record-ID sets are
disjoint. The map must load both archives for that logical source layer.

Checks passed for source/input/metadata counts, SHA-256 and exact bytes, PMTiles v3 headers,
source-layer names, actual zoom ranges, geographic bounds, directory references and tile-entry
counts. A maximum-zoom tile was decoded from every selected archive, covering point, line and
polygon geometry. The centerline partition union matched the original ID sets, and every input
record was verified byte-for-byte. Repeated source-OID display IDs in pavement areas and
compliance parcels were qualified by feature FID without removing retained geometries.

The FP snapshot metadata is `data/basemap/2026-11-30/manifest.json`, with 21 canonical archive
paths and hashes, 20 logical mappings and 19 themes. It contains source provenance without local
workspace paths. Its README distinguishes source vintage, extraction, generation, validation and
staged publication. Temporary upload transport parts are excluded from this canonical snapshot.
Publication must assign the metadata and all canonical PMTiles paths together before the SSS
registry treats the planned URLs as live.

`pipeline/build_basemap_web.py` accepts explicit master and matched-SHP paths.
`pipeline/partition_basemap_web.py` accepts a preserved WGS84 GeoJSON sequence, split latitude,
source-layer name, zooms, expected count and executable paths. Both require new output directories.
The partition builder verifies unchanged records and the exact ID union; independent decoded-tile
checks remain part of publication validation.

Vector tiles are EPSG:3857 display data from WGS84 input and can simplify, quantize, clip, split or
drop source features by zoom. Structural validation does not establish survey accuracy or complete
countywide detailed coverage. CAD, matched SHP and the pre-fit GIS master retain their separate
engineering roles. **Signs remain deferred in the current requested integration scope.** The full
verified historical sign/scan/model inventory below remains preserved for continuity.

## 3. FP sign inventory and 22 thematic layers

The independent producer is [fp-sign-inventory](https://github.com/drzkid96/fp-sign-inventory),
audited at commit `9e506cc444e417c5c68ee252b1920313d13d925f`. Its current registry has **22 layers,
292,045 summed layer records**, and PMTiles for all 22. Records overlap. Preserve the existing
producer's refresh workflow; the SSS adapter supplies one map instance, one layer panel, common
selection handling and configured data/icon/source URL bases.

| Registry ID | Records | Principal date meaning |
|---|---:|---|
| `caltrans_aadt` | 1,571 | 2023 AADT |
| `lacounty_adt` | 2,769 | 2021–2026 counts |
| `glendale_adt` | 466 | 2024 ADT |
| `lacity_adt` | 692 | 2021–2026 counts |
| `lacity_tmc` | 432 | 2021–2026 counts with report links |
| `speed_surveys` | 57 | Manhattan Beach 2022 observations |
| `lacity_speeds` | 24 | 2021–2023 observations |
| `ladot_walkbike` | 248 | 2021, 2023 and 2025 observations |
| `osm_control` | 122,986 | Source as-of 2026-07-24; last good build 2026-11-28 |
| `ladot_signals` | 5,593 | Retrieved 2026-11-29 |
| `ladot_stop_yield` | 52,825 | Retrieved 2026-11-29 |
| `county_signals` | 2,259 | Retrieved 2026-11-29 |
| `transit_routes` | 856 | Retrieved 2026-11-29; feed service dates retained separately |
| `transit_stops` | 28,887 | Retrieved 2026-11-29 |
| `ladot_meters` | 35,042 | Retrieved 2026-11-29 |
| `smgov_meters` | 5,710 | Saved source year 2026 |
| `pasadena_meters` | 897 | Agency update 2023-03-22 |
| `pasadena_meter_districts` | 6 | Agency update 2026-10-21 |
| `smgov_preferential` | 1,647 | Agency update 2026-07-23 |
| `sweeping_la` | 871 | Agency update 2026-10-19 |
| `sweeping_county` | 27,871 | Agency update 2026-11-05 |
| `sweeping_longbeach` | 336 | Agency update 2024-11-08 |

The County base separately holds **159,823 located signs**, ten unlocated records and 2,259
signals. Current base striping/marking counts are zero. The reduced County sign schema drops
original agency OIDs, so the current sign layer must not be described as preserving an agency ID
for every record. Its summary contains 399 saved raw code keys, not a verified complete canonical
sign-code census.

### Scanned areas and evidence

| Area | Sign observations | Street-name records | Signs captured in 2021 or later | Retained PDF evidence |
|---|---:|---:|---:|---|
| Huntington Dr S / El Sereno | 223 | 64 | 137 | 25 pages |
| Downtown Culver City | 163 | 43 | 123 | 14 pages |
| Burbank / Glenoaks | 510 | 337 | 19 | Current 115-page output and preserved older 66-page output |

The combined scanned base has **896 sign observations plus 444 street-name records**, 1,340
features total. The current observation-date filter displays **279** non-name signs captured in
2021 or later. Most Glenoaks photographs are from 2017–2019; a November 2026 output date is not
their capture date. Retained evidence includes 1,000 JPEGs, four 17×11-inch PDFs and five JSON
files. Qualify repeated area-local IDs, such as `S-001`, with the area key.

The repository also has a 54-class ONNX model, a 53-code trust table, 1,226 PNG artwork entries,
266 aliases and **79** supplemental artwork catalog entries. Those are different metrics. The
trust table comes from these scanned areas and is not independent field ground truth. The
8,717 priority grid cells rank future work; they are not completed survey coverage.

### Current publication and source limits

The public `data-latest` release has 133 assets. Its actual combined GeoPackage contains **21
layers / 169,059 records**, omitting all 122,986 `osm_control` rows after a failed refresh even
though older OSM PMTiles and individual exports remain available. A separately prepared fix has
been tested against the actual published data: **22 layers / 292,045 records**, with the OSM
source date preserved. That verified local result is not yet a published replacement. Keep the
old combined download labeled incomplete until a verified new publication manifest exists.

The GTFS registry attempted 46 feed entries with 45 distinct names. Forty-five feed entries
succeeded, representing 44 distinct names; Glendale Beeline failed. Thirty successful feeds have
service-end dates before the 2026-11-29 download date. These are retrieved feed inventories,
not a guarantee of currently operating service or every trip pattern. Qualify feed-local IDs by
a stable feed identifier.

NavigateLA reports 11,943 candidate locations, 5,449 unvisited pages, 1,210 eligible files and 62
unread/error files. Undated records are excluded from current measurement data. The parser reads
at most the first six PDF pages. Speed-survey geometry is derived by matching reports to streets;
the 57-segment set is specifically the supplied Manhattan Beach table.

The generic geographic filter checks the first coordinate against a broad rectangle, rather than
intersecting every geometry with the County polygon. Display grouping merges signs by proximity
and code family without comparing facing. It is not authoritative deduplication. PMTiles and
viewport CSVs represent display/rendered records; full exports are the download authority.

## 4. Canonical ownership and duplicate handling

The integration uses one default display owner for each duplicated theme. This contract preserves
alternate source records and distinct roles; it does not authorize deleting source material.

| Theme | Canonical owner | Treatment of overlapping copies |
|---|---|---|
| County traffic signals | FP registry `county_signals` | Do not also draw the `agency.pmtiles` signal copy as a second default layer. Preserve the base source. |
| Transit route/stop overlay | FP `transit_routes` and `transit_stops` | Keep atlas stop records for regional lookup/fallback, labeled by source. Do not sum or render both inventories as one deduplicated stop count. |
| Municipality and county identity/boundaries | SSS atlas CDT/CDTFA source | Keep the LA collection's 281 County municipal land parts as attributed reference/download data. One boundary renderer supplies the default map. |
| Canonical sign artwork and standard-detail links | SSS sign catalog | Preserve FP extra/alias/object-marker artwork and source IDs until hash and semantic comparison proves equivalence. Do not bulk rename sign assets during this integration. |
| LA mapped curb, sidewalk and driveway geometry | Dated LA basemap collection | Keep pre-fit master, CAD-matched SHP, OSM supplements and review geometry separate by role. |
| Municipal standards/road ownership lookup | SSS atlas | CAMS centerlines, HPMS ownership and physical curb/pavement geometry remain distinct datasets. |

Source-qualified identifiers are required for joins: provider + dataset + source ID, with snapshot
version separate. CAD entity IDs are scoped by source file hash and layer where the original
export used a local FID. Screen groups, tile feature counts and viewport query IDs do not replace
those identifiers.

## 5. Drafting and analysis tools

### Existing-conditions basemap kit

The additive portion of [PR 53](https://github.com/StreetDesignStudio/streetdesignstudio.github.io/pull/53) supplies
`data/reference/basemap/`, the checker/page/template generators, its synthetic test and
`BASEMAP-EXISTING.dwt`. It is a distinct drafting profile. The template uses international feet
(`INSUNITS=2`), `SSS_BASEMAP` metadata and a 0.05-degree curb-angle check. These assumptions differ
from the LA collection's survey-foot coordinates, `LA_PVMT` provenance and conservative 3-degree
fit acceptance. [PROFILE.md](../../data/reference/basemap/PROFILE.md) documents the separation and
known checker limits. The synthetic test passes a clean approach and detects 15 planted faults.

The handed-sign renaming portion of PR 53 is excluded: it changes 13 existing sign-name mappings,
the normalizer and binary sign-cell/master data. The basemap import does not approve those changes.

### Sign matching

[PR 52](https://github.com/StreetDesignStudio/streetdesignstudio.github.io/pull/52) parks a Python sign matcher and
optional ONNX model under `integrations/sign-match/`. It was not wired into site startup at the
audited snapshot. Its reported matching scores are author-reported test results, not a new
independent validation performed for this inventory. Browser inference and an independently
validated photo workflow remain separate work.

### Pure geometry concept bridge

`public/js/map/concept-geometry.js` and the `/map/concept/` page export the unified map's sketch as
GeoJSON or the versioned `sss.street-concept.sketch.v1` JSON envelope. The bridge uses
`window.SSSMap.getSketch()`, `sss-map-sketch-v1` local storage and the `sss:map-sketch` event.
It checks coordinate/feature structure, preserves IDs/properties/coordinates, and records explicit
spherical horizontal length/bearing assumptions. Thirteen geometry tests pass. It applies no
design widths, snapping, curve fitting or projection changes and makes no provider requests.

The envelope is an integration-neutral bridge, not a claim of compatibility with every legacy
Street Concept project field. The existing `street-concept-app` provider bootstrap selects Google
imagery/Street View and can initialize a tile session at startup. That bootstrap, provider
configuration, imagery helpers and the old app startup are excluded. Source review did not run
the app or call those providers.

## 6. PR and deployment snapshot

| PR | Audited head | Observed status on 2026-11-30 |
|---|---|---|
| [52](https://github.com/StreetDesignStudio/streetdesignstudio.github.io/pull/52) | `1194879bd2a15e20d90d285443ea7eb74d192f4b` | Open, mergeable; build run 46406525021 succeeded; PR deploy skipped |
| [53](https://github.com/StreetDesignStudio/streetdesignstudio.github.io/pull/53) | `3c983ebf30e6d1e843b4f8c288f1fcf3f780c066` | Open, mergeable; build run 46416142873 succeeded; PR deploy skipped |
| 9 | Not inspected for this task | Left untouched |

These are audited statuses, not promises that the PR state will remain unchanged. This inventory
does not claim either PR was merged or that the new unified map was already deployed.

The audited main site occupied 983.5 MB of its 1,000 MB Pages budget, with media sharding skipped
because `MEDIA_TOKEN` was unavailable. The two configured sibling repositories were not available
through the connection, and their public manifests returned 404. The storage changes use
immutable release-asset names, fast-forward shard history, retained prior paths and a separate
credential-free `--plan` mode. [STORAGE.md](../../pipeline/STORAGE.md) contains the exact free-account
setup, permissions, size limits and deployment checks. A successful plan is not a live publication.

## 7. Attribution and interpretation

Retain original publisher URLs, source dates, retrieval times, exact snapshot hashes and source
license statements. OSM content requires OpenStreetMap attribution and its ODbL terms. FP GTFS
layers state each operator's terms; other registry layers carry agency open-data/public-record
labels. Those labels are source metadata, not an independently established blanket redistribution
license. No universal permission for all source imagery or model-training artwork is asserted.

A 2021 observation filter applies to measurements and photo captures. It does not convert older
mapped geometry into a current observation by changing its year. Source-vintage, agency-update,
retrieval and packaging dates remain separate fields. Empty or partial coverage, retained failed
refreshes, inferred curb selection and symbolic driveway geometry remain visible qualifications.

Primary source locations:

- [SSS geographic manifest](https://streetdesignstudio.github.io/api/v2/layers.json)
- [SSS places](https://streetdesignstudio.github.io/api/v2/places.json)
- [FP source snapshot](https://github.com/drzkid96/fp-sign-inventory/tree/9e506cc444e417c5c68ee252b1920313d13d925f)
- [FP thematic registry](https://drzkid96.github.io/fp-sign-inventory/data/layers.json)
- [FP publication index](https://drzkid96.github.io/fp-sign-inventory/data/layers/index.json)
- [FP existing release](https://github.com/drzkid96/fp-sign-inventory/releases/tag/data-latest)
- [City BOE mapped areas](https://services5.arcgis.com/7nsPwEMP38bSkCjy/arcgis/rest/services/Sidewalks_Mapped_Areas/FeatureServer)
- [Culver City open GIS data](https://www.culvercity.gov/Explore/City-Maps/Open-GIS-Data)
- [OSM attribution and license](https://www.openstreetmap.org/copyright)
