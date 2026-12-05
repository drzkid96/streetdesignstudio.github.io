# Frontend and build follow-up — 2026-11-30

## Outcome

Generated map, catalog and concept source pages passed targeted structural checks. The current Node suites passed **17 map-policy tests** and **13 concept-geometry tests**. All map JavaScript parsed successfully; the map and concept CSS parsed successfully.

**A complete local Astro build is not verified.** The final attempt completed reference preparation and reached Astro content synchronization, then the process was killed with exit code 137. Full retries stopped at that local resource boundary. The normal GitHub workflow remains the required full-build and browser-verification gate. No browser runtime was launched locally.

## Build attempts and retained evidence

The local build workspace retains the following logs; the GitHub workflow is the portable full-build record.

| Attempt | Result | Preserved log |
| --- | --- | --- |
| v1 | The regional PDF `ProcessPoolExecutor` failed with `BrokenProcessPool`; no completed Astro output. | `sss_build_v1.log` |
| v2 | Regional rendering used a sequential path. Missing transit source files were retrieved; the process was killed before preparation completed. | `sss_build_v2.log` |
| ICTC cache preparation | The existing publication-preparation function completed the remaining ICTC PDF in a small isolated process. Output: 6,117,798 bytes. | `sss_transit_ictc_prepare_v1.log` |
| v3 | All operator page-image sets completed. Preparation then failed explicitly because `public/api/v2/home-map.json` was absent from the local hydrated API. | `sss_build_v3.log` |
| v4 | Reference preparation completed, including the native map, unified catalog, regional profiles and canonical sheets. Astro content synchronization was killed with exit 137. | `sss_build_v4.log` |

Each full attempt used a new `sss-site-build-20261130-vN` output directory. No previous build log or output was replaced. The logs identify process termination; they do not establish an exact memory peak or a defect in the new map code.

The missing homepage asset was restored from the already published SSS API, validated against all seven expected county identifiers, and created only while its local target was absent:

- URL: `https://streetdesignstudio.github.io/api/v2/home-map.json`
- Length: **21,883 bytes**
- SHA-256: `aa874b9f317bf05e5b42fc5c8810662bd99983f0317c529836c0fe3c1725c7f7`

The local transit source caches match their pinned hashes. These cache restorations are build inputs/derived assets, not additional PR source changes. Incidental generated sign-index, sign-SVG and plan-face files are excluded by the integrating agent.

## Narrow renderer option

`pipeline/render_regionals.py` now accepts `SSS_RENDER_WORKERS`:

- The default worker count remains `min(5, os.cpu_count() or 1)`.
- A worker count of `1` renders sequentially without a process pool.
- Other positive integers use the existing separate-process rendering approach.
- Invalid or nonpositive values raise a clear error.

Mock-based checks verified that the sequential path creates no worker pool, that the default and an explicit parallel count are respected, and that four invalid values are rejected. No other publication-pipeline source code was changed for these attempts.

## Reference default state

The renderer now honors `defaultLayers` from the engineering reference manifest when `r` is omitted. It does not hard-code a County-road ID. An explicit `r=none` preserves an all-off reference state; an explicitly empty `r` has the same meaning. Turning off the final active reference writes `r=none`. Back/forward restoration calls `references.restore()` so omitted `r` consistently restores the declared defaults.

Unpublished themes remain disabled. The renderer does not create tile URLs or turn a download-only theme into a published layer. The Minimal basemap remains the default; there is no automatic imagery-provider change.

## Targeted generated-page checks

Checks used the files produced by the completed reference-preparation stage:

- `.standards/docs/map/index.md`
- `.standards/docs/map/data/index.md`
- `.standards/docs/map/concept.md`

The generated Markdown and its embedded HTML were parsed/read directly. This is not a claim that the final Astro HTML or visual layout was rendered.

| Check | Result |
| --- | --- |
| Native map structure | One map mount, one unified controller entry, 37 unique element IDs, all required controls present, no iframe or sign-inventory controls. |
| Default basemap | Minimal is the first/default choice. |
| Street catalog | 22 unique source rows with **292,045** total source records; expected GeoJSON, GeoPackage, Shapefile and DXF links present. |
| Combined download | Generated catalog contains the verified repaired 22-layer GeoPackage link and completeness-report link. |
| Engineering catalog | All 35 master-layer entries appear exactly once; source-vintage and Drive-permission statements remain present. |
| Local links | Every local link found in the three pages resolves to an existing generated page or public file. |
| Concept controls | Import, saved-sketch loading, metadata, summary, table and export controls are present; exports start disabled. |
| CSS | Map CSS parsed: **589 declarations and 4 media rules**. Concept inline CSS parsed. Albert Sans and vertically centered table rules are present. |
| Source syntax | All map JavaScript modules and the changed Python files passed syntax/AST checks. |
| Pure behavior suites | **17/17 map-policy tests** and **13/13 concept-geometry tests** passed on the current sources. |

Machine-readable evidence is retained at `/home/agent/sss_consolidation/sss_generated_markup_checks_v1.json`.

## CI screenshots

The existing Selenium/Chrome harness now captures review images through that same CI browser session; it does not introduce another browser path or runtime. Screenshot files are written to `artifacts/unified-map/`:

1. `desktop1440-map-context.png`
2. `desktop1440-engineering-layers.png`
3. `mobile390-map-context.png`
4. `mobile390-engineering-layers.png`
5. `desktop1440-concept.png`
6. `mobile390-concept.png`

If a test fails, the harness also attempts `failure-current-page.png`. Images include the full page, capped at 6,000 pixels high, after fonts and a bounded map-settling wait. Screenshot code passed Python AST validation; **no screenshot result is claimed before CI executes it**.

The integrating agent owns the `if: always()` artifact-upload step, full workflow result and visual inspection of those images and the deployed site. The local checks establish that the generated map/catalog structures and pure data policies are consistent; they do not replace those remaining gates.
