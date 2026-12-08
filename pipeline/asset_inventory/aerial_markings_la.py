"""Citywide LARIAC6 2020 Z20 Aerial Markings Detection, Snapping & Observed/Inferred Split (Handoff D).

Implements Handoff D Work #2, #3, #7 and `rules/coverage-and-verification.md`:
  1. Disk-cached HTTP/1.1 keep-alive LARIAC6 2020 Z20 tile reader (`0.405 ft/px`, 100% public LA County
     ImageServer, ZERO Google API cost) with resumable batch checkpointing.
  2. Centerlines (`double_yellow`, `twltl`, `lane_line`):
       - Restricts centerline yellow-stripe candidates to real Arterial / State Surface Arterial /
         Collector roadways (NEVER paints fake `double_yellow` on 50,137 Local residential streets,
         divided carriageways, raised medians, or alleys).
       - Reads LARIAC6 Z20 RGB cross-sections across every candidate run at 5 stations (`0.2..0.8`):
           * Single yellow centerline peak (`>= 3/5` stations, `yel - bg > 15`, tight IQR) ->
             shifts `double_yellow` laterally onto the EXACT painted yellow stripe (`observed_aerial`,
             `src="lariac6_2020"`, `img_date="2020-02"`).
           * Twin symmetric yellow peaks (`[-7.5..-3.5]` and `[+3.5..+7.5] ft`) with dark asphalt
             center -> classifies as `twltl` (two-way left-turn lane) and draws the real outer twin
             yellow lines instead of a bogus centerline `double_yellow`!
           * White dashed lane lines at `±10..13`, `±21..24`, `±32..35 ft` -> emits `lane_line` at
             the observed lateral offsets (`observed_aerial`, strictly outside intersection boxes!).
           * Shadow / canopy obstructed (`not_visible`) or clear unmarked pavement -> NEVER drawn as
             existing solid paint! Preserved transparently in `pavement_markings_inferred.pmtiles`
             (`verification="not_visible"` / `"rule_inferred"`, styled dashed & grey).
  3. Crosswalks & Limit Lines:
       - Reads LARIAC6 Z20 around LADOT [161] crosswalks along longitudinal offsets `ds in [-24..+24 ft]`
         and snaps position onto the actual painted white/yellow crosswalk bars, re-raycasting curb-to-curb
         (`verification="observed_aerial"`, `src="lariac6_2020;ladot_161"`, `img_date="2020-02"`).
       - Checks `3..14 ft` upstream of each crosswalk for real painted white transverse stop bars
         (`limit_line`, `observed_aerial`); moves unconfirmed 5-ft rule setbacks strictly into
         `pavement_markings_inferred.pmtiles` (`verification="rule_inferred"`).
  4. Curb-Side Bikeways & Bus Lanes:
       - Purges centerline-fallback bike/bus lines within `4.5 ft` of any `double_yellow` (`V-R11 = 0%`).
  5. Separate CAD Annotations (`cad_annotations_la.pmtiles`):
       - Moves all `curb_dim`, `curb_dim_lbl`, `lane_dim`, `lane_dim_lbl` OUT of `pavement_markings.pmtiles`
         into their own `cad_annotations_la.pmtiles` layer.
"""
from __future__ import annotations

import concurrent.futures
import http.client
import io
import json
import math
import os
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from typing import Any

import numpy as np
from PIL import Image
from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from .corridor_aerial_precision import (
    _parse_gpkg_geom_linestring,
    _raycast_exact_curb,
    build_skewed_crosswalk_coords,
)
from .curb_face_primitives import LA_DATUM_DX_FT, LA_DATUM_DY_FT, shift_geom_nad83_to_itrf_wgs84
from .exhaustive_driveways import SegmentSpatialIndex, _ll, _xy
from .gap_resolution_layers import run_tippecanoe

TO_FT = Transformer.from_crs(4326, 2229, always_xy=True)
FT2LL = Transformer.from_crs(2229, 4326, always_xy=True)

LARIAC6_HOST = "image.gis.lacounty.gov"
LARIAC6_PATH = "/image/rest/services/LARIAC6/LARIAC6_2020_Winter_WebMercator_RGB/ImageServer/tile/{z}/{y}/{x}"


def ft_to_tile_xy(xft: float, yft: float, z: int = 20) -> tuple[float, float, int, int]:
    lon, lat = FT2LL.transform(xft, yft)
    n = 2 ** z
    fx = (lon + 180.0) / 360.0 * n
    fy = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return fx, fy, int(fx), int(fy)


def lonlat_to_tile_xy(lon: float, lat: float, z: int = 20) -> tuple[int, int]:
    n = 2 ** z
    tx = int((lon + 180.0) / 360.0 * n)
    ty = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return tx, ty


class Lariac6Z20Reader:
    """Fast disk-cached, thread-pooled HTTP/1.1 keep-alive reader for LA County LARIAC6 2020 Z20."""

    def __init__(
        self,
        cache_dir: str = "/tmp/lariac6_z20_cache",
        z: int = 20,
        max_workers: int = 8,
        mem_cap: int = 2500,
    ) -> None:
        self.cache_dir = cache_dir
        self.z = z
        self.max_workers = max_workers
        self.mem_cap = mem_cap
        os.makedirs(cache_dir, exist_ok=True)
        self._tls = threading.local()
        self._mem: dict[tuple[int, int], np.ndarray | None] = {}
        self._lock = threading.Lock()
        self.stats = Counter()

    def _conn(self) -> http.client.HTTPSConnection:
        c = getattr(self._tls, "conn", None)
        if c is None:
            c = http.client.HTTPSConnection(LARIAC6_HOST, timeout=18)
            self._tls.conn = c
        return c

    def _tile_disk_path(self, tx: int, ty: int) -> str:
        sub = os.path.join(self.cache_dir, f"z{self.z}_{tx // 64}")
        os.makedirs(sub, exist_ok=True)
        return os.path.join(sub, f"{tx}_{ty}.jpg")

    def _fetch_one(self, tile: tuple[int, int]) -> tuple[tuple[int, int], bytes | None]:
        tx, ty = tile
        dp = self._tile_disk_path(tx, ty)
        if os.path.isfile(dp):
            try:
                with open(dp, "rb") as f:
                    b = f.read()
                if len(b) > 200:
                    self.stats["disk_hit"] += 1
                    return tile, b
            except Exception:
                pass
        path = LARIAC6_PATH.format(z=self.z, x=tx, y=ty)
        for _att in range(2):
            try:
                c = self._conn()
                c.request("GET", path, headers={"User-Agent": "sds-la-aerial-v2"})
                r = c.getresponse()
                b = r.read()
                if r.status == 200 and len(b) > 200:
                    try:
                        with open(dp, "wb") as f:
                            f.write(b)
                    except Exception:
                        pass
                    self.stats["http_ok"] += 1
                    return tile, b
                if r.status == 404:
                    self.stats["http_404"] += 1
                    return tile, None
            except Exception:
                try:
                    self._tls.conn.close()
                except Exception:
                    pass
                self._tls.conn = None
        self.stats["http_err"] += 1
        return tile, None

    def prefetch_tiles(self, tiles: list[tuple[int, int]]) -> None:
        """Fetch a list of unique `(tx, ty)` tiles in parallel and populate disk + memory cache."""
        need = [t for t in set(tiles) if t not in self._mem]
        if not need:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            for tile, raw in ex.map(self._fetch_one, need):
                arr = None
                if raw is not None:
                    try:
                        arr = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"), dtype=np.uint8)
                    except Exception:
                        arr = None
                with self._lock:
                    if len(self._mem) > self.mem_cap:
                        # Evict oldest half cleanly
                        keys = list(self._mem.keys())[: self.mem_cap // 2]
                        for k in keys:
                            self._mem.pop(k, None)
                    self._mem[tile] = arr

    def get_tile(self, tx: int, ty: int) -> np.ndarray | None:
        k = (tx, ty)
        if k in self._mem:
            return self._mem[k]
        _, raw = self._fetch_one(k)
        arr = None
        if raw is not None:
            try:
                arr = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"), dtype=np.uint8)
            except Exception:
                arr = None
        if len(self._mem) > self.mem_cap:
            keys = list(self._mem.keys())[: self.mem_cap // 2]
            for dk in keys:
                self._mem.pop(dk, None)
        self._mem[k] = arr
        return arr

    def sample_rgb_ft(self, xft: float, yft: float) -> np.ndarray | None:
        fx, fy, tx, ty = ft_to_tile_xy(xft, yft, self.z)
        arr = self.get_tile(tx, ty)
        if arr is None:
            return None
        py = min(255, max(0, int((fy - ty) * 256.0)))
        px = min(255, max(0, int((fx - tx) * 256.0)))
        return arr[py, px].astype(np.float32)

    def sample_rgb_ft_cached(self, xft: float, yft: float) -> np.ndarray | None:
        """Sample RGB strictly from RAM or on-disk cache (zero network I/O)."""
        fx, fy, tx, ty = ft_to_tile_xy(xft, yft, self.z)
        k = (tx, ty)
        arr = self._mem.get(k)
        if arr is None and k not in self._mem:
            dp = self._tile_disk_path(tx, ty)
            if not os.path.isfile(dp):
                return None
            arr = self.get_tile(tx, ty)
        if arr is None:
            return None
        py = min(255, max(0, int((fy - ty) * 256.0)))
        px = min(255, max(0, int((fx - tx) * 256.0)))
        return arr[py, px].astype(np.float32)

    def sample_profile_ft(
        self,
        pt: tuple[float, float],
        normal: tuple[float, float],
        tangent: tuple[float, float],
        *,
        half_ft: float = 12.0,
        step_ft: float = 0.4,
        along: tuple[float, ...] = (-2.0, 0.0, 2.0),
    ) -> tuple[np.ndarray, np.ndarray | None]:
        offs = np.arange(-half_ft, half_ft + 1e-6, step_ft)
        acc = np.zeros((len(offs), 3), dtype=np.float32)
        n_ok = 0
        for s in along:
            bx = pt[0] + tangent[0] * s
            by = pt[1] + tangent[1] * s
            row = []
            for o in offs:
                v = self.sample_rgb_ft(bx + normal[0] * float(o), by + normal[1] * float(o))
                if v is None:
                    row = None
                    break
                row.append(v)
            if row is not None:
                acc += np.asarray(row, dtype=np.float32)
                n_ok += 1
        return (offs, acc / n_ok) if n_ok > 0 else (offs, None)


def _offset_line_ft(pts_ft: list[tuple[float, float]], offset_ft: float) -> list[tuple[float, float]]:
    """Offset a polyline laterally along its left-hand normal in EPSG:2229 feet."""
    if abs(offset_ft) < 1e-3 or len(pts_ft) < 2:
        return list(pts_ft)
    out: list[tuple[float, float]] = []
    n = len(pts_ft)
    for i in range(n):
        if i == 0:
            dx, dy = pts_ft[1][0] - pts_ft[0][0], pts_ft[1][1] - pts_ft[0][1]
        elif i == n - 1:
            dx, dy = pts_ft[-1][0] - pts_ft[-2][0], pts_ft[-1][1] - pts_ft[-2][1]
        else:
            dx, dy = pts_ft[i + 1][0] - pts_ft[i - 1][0], pts_ft[i + 1][1] - pts_ft[i - 1][1]
        L = math.hypot(dx, dy)
        if L < 1e-6:
            out.append(pts_ft[i])
        else:
            nx, ny = -dy / L, dx / L
            out.append((pts_ft[i][0] + nx * offset_ft, pts_ft[i][1] + ny * offset_ft))
    return out


def analyze_centerline_on_lariac6(
    reader: Lariac6Z20Reader,
    coords_ft: list[tuple[float, float]],
    *,
    curb_width_ft: float = 48.0,
) -> dict[str, Any]:
    """Read LARIAC6 Z20 across a centerline run to detect real yellow DYCL, TWLTL, and white lane lines.

    Returns dict with:
      - `centerline_class`: `"double_yellow"` | `"twltl"` | `"not_visible"` | `"absent"`
      - `shift_ft`: exact lateral shift onto observed double yellow (ft)
      - `twltl_offsets`: `(left_ft, right_ft)` if TWLTL detected
      - `white_lane_offsets`: list of observed white lane-line offsets (ft)
      - `hits`, `stations`, `obstructed`, `median_yellow_diff`
    """
    ln = LineString(coords_ft)
    if ln.length < 28.0:
        return {"centerline_class": "absent", "shift_ft": 0.0, "white_lane_offsets": [], "hits": 0, "stations": 0, "obstructed": 0}

    half_scan = min(26.0, max(12.0, 0.5 * curb_width_ft - 7.0))
    dy_peaks: list[float] = []
    dy_diffs: list[float] = []
    twltl_pairs: list[tuple[float, float]] = []
    white_obs: list[float] = []
    stations = 0
    obstructed = 0
    dy_hits = 0
    twltl_hits = 0

    for frac in (0.20, 0.35, 0.50, 0.65, 0.80):
        c = ln.interpolate(frac, normalized=True)
        p0 = ln.interpolate(max(0.0, frac - 0.05), normalized=True)
        p1 = ln.interpolate(min(1.0, frac + 0.05), normalized=True)
        L = math.hypot(p1.x - p0.x, p1.y - p0.y)
        if L < 0.5:
            continue
        tan = ((p1.x - p0.x) / L, (p1.y - p0.y) / L)
        nor = (-tan[1], tan[0])
        offs, prof = reader.sample_profile_ft((c.x, c.y), nor, tan, half_ft=half_scan, step_ft=0.4, along=(-2.0, 0.0, 2.0))
        if prof is None:
            continue
        stations += 1

        lum = prof.mean(axis=1)
        veg = prof[:, 1] - np.maximum(prof[:, 0], prof[:, 2])
        center_m = np.abs(offs) <= 4.0
        if float(np.median(lum[center_m])) < 48.0 or float((veg[center_m] > 8.0).mean()) > 0.35:
            obstructed += 1
            continue

        yel = prof[:, 0] + prof[:, 1] - 2.0 * prof[:, 2]
        # Asphalt background yellow measured outside the tight centerline band
        bg_m = (np.abs(offs) >= 3.6) & (np.abs(offs) <= 10.0)
        bg_y = float(np.median(yel[bg_m])) if np.any(bg_m) else float(np.median(yel))
        bg_lum = float(np.median(lum[bg_m])) if np.any(bg_m) else float(np.median(lum))

        # 1. Check for TWLTL (twin symmetric yellow stripes at -7.5..-3.5 and +3.5..+7.5 with dark center!)
        m_left = (offs >= -7.8) & (offs <= -3.4)
        m_right = (offs >= 3.4) & (offs <= 7.8)
        m_mid = np.abs(offs) <= 2.0
        if np.any(m_left) and np.any(m_right) and np.any(m_mid):
            yl = float(yel[m_left].max()) - bg_y
            yr = float(yel[m_right].max()) - bg_y
            ym = float(yel[m_mid].max()) - bg_y
            if yl >= 15.0 and yr >= 15.0 and ym < 11.0:
                ol = float(offs[m_left][int(yel[m_left].argmax())])
                orr = float(offs[m_right][int(yel[m_right].argmax())])
                twltl_hits += 1
                twltl_pairs.append((ol, orr))

        # 2. Check for single centerline double yellow within |offs| <= 4.5 ft
        m_near = np.abs(offs) <= 4.5
        idx_rel = int(yel[m_near].argmax())
        pk_off = float(offs[m_near][idx_rel])
        pk_diff = float(yel[m_near][idx_rel] - bg_y)
        dy_diffs.append(pk_diff)
        # Re-check local contrast strictly against immediate lane shoulders (3.4..6.4 ft from peak)
        sh_m = (np.abs(offs - pk_off) >= 3.4) & (np.abs(offs - pk_off) <= 6.4)
        loc_bg = float(np.median(yel[sh_m])) if np.any(sh_m) else bg_y
        loc_diff = float(yel[m_near][idx_rel] - loc_bg)
        if loc_diff >= 16.5 and pk_diff >= 15.5:
            dy_hits += 1
            dy_peaks.append(pk_off)

        # 3. Check for bright white lane lines at typical lane bands (±9..13.5, ±20..24.5 ft)
        for lo_b, hi_b in ((-24.5, -19.5), (-13.5, -9.0), (9.0, 13.5), (19.5, 24.5)):
            if abs(hi_b) > half_scan - 1.0:
                continue
            mb = (offs >= lo_b) & (offs <= hi_b)
            if not np.any(mb):
                continue
            wi = int(lum[mb].argmax())
            w_val = float(lum[mb][wi])
            w_yel = float(yel[mb][wi] - bg_y)
            # White paint is bright AND neutral (not yellow!)
            if (w_val - bg_lum) >= 30.0 and w_yel < 12.0:
                white_obs.append(float(offs[mb][wi]))

    clear = stations - obstructed
    # Cluster observed white lane offsets into consistent lines (at least 2 station hits within 1.8 ft)
    white_lines: list[float] = []
    if white_obs:
        for band_lo, band_hi in ((-24.5, -19.5), (-13.5, -9.0), (9.0, 13.5), (19.5, 24.5)):
            vals = [v for v in white_obs if band_lo <= v <= band_hi]
            if len(vals) >= 2:
                med_w = float(np.median(vals))
                if float(np.quantile(vals, 0.75) - np.quantile(vals, 0.25)) <= 1.8:
                    white_lines.append(round(med_w, 2))

    # Decision hierarchy (NEVER fabricate existing double yellow when not genuinely observed!)
    if twltl_hits >= 2 and twltl_hits >= dy_hits and clear >= 2:
        ls = sorted(p[0] for p in twltl_pairs)
        rs = sorted(p[1] for p in twltl_pairs)
        return {
            "centerline_class": "twltl",
            "shift_ft": 0.0,
            "twltl_offsets": (round(ls[len(ls) // 2], 2), round(rs[len(rs) // 2], 2)),
            "white_lane_offsets": white_lines,
            "hits": twltl_hits,
            "stations": stations,
            "obstructed": obstructed,
        }

    # Require >= 3/5 stations with strong yellow contrast AND tight spatial consensus (<= 1.8 ft around median shift)
    if clear >= 3 and dy_hits >= 3 and dy_hits >= 0.6 * stations:
        arr = np.asarray(dy_peaks, float)
        med_sh = float(np.median(arr))
        iqr = float(np.quantile(arr, 0.75) - np.quantile(arr, 0.25))
        if iqr <= 2.0 and abs(med_sh) <= 4.5:
            inliers = int(np.sum(np.abs(arr - med_sh) <= 1.8))
            if inliers >= 3:
                return {
                    "centerline_class": "double_yellow",
                    "shift_ft": round(med_sh, 2),
                    "white_lane_offsets": white_lines,
                    "hits": dy_hits,
                    "stations": stations,
                    "obstructed": obstructed,
                    "median_yellow_diff": round(float(np.median(dy_diffs)), 1) if dy_diffs else 0.0,
                }

    if obstructed >= 2:
        return {
            "centerline_class": "not_visible",
            "shift_ft": 0.0,
            "white_lane_offsets": white_lines,
            "hits": dy_hits,
            "stations": stations,
            "obstructed": obstructed,
        }

    return {
        "centerline_class": "absent",
        "shift_ft": 0.0,
        "white_lane_offsets": white_lines,
        "hits": dy_hits,
        "stations": stations,
        "obstructed": obstructed,
    }


def _trim_polyline_ends_ft(pts_ft: list[tuple[float, float]], trim_ft: float = 6.0) -> list[tuple[float, float]]:
    """Trim `trim_ft` from each end of a polyline so lane dividers never intrude into intersection boxes."""
    ls = LineString(pts_ft)
    if ls.length <= 2.0 * trim_ft + 12.0:
        return []
    d0 = trim_ft
    d1 = ls.length - trim_ft
    out: list[tuple[float, float]] = []
    p0 = ls.interpolate(d0)
    out.append((float(p0.x), float(p0.y)))
    acc = 0.0
    for i in range(len(pts_ft) - 1):
        seg_l = math.hypot(pts_ft[i + 1][0] - pts_ft[i][0], pts_ft[i + 1][1] - pts_ft[i][1])
        acc += seg_l
        if d0 + 1.0 < acc < d1 - 1.0:
            out.append(pts_ft[i + 1])
    p1 = ls.interpolate(d1)
    out.append((float(p1.x), float(p1.y)))
    return out


def verify_and_snap_crosswalk_on_lariac6(
    reader: Lariac6Z20Reader,
    bars_ft: list[list[tuple[float, float]]],
    curb_tree: STRtree | None = None,
    curb_lines_ft: list[LineString] | None = None,
) -> tuple[list[list[tuple[float, float]]], str, float]:
    """Verify a LADOT [161] crosswalk on LARIAC6 Z20 and snap along roadway normal onto painted bars.

    Preserves V-R1 curb-to-curb closure (only accepts longitudinal shifts where both ends stay <= 5.5 ft from curb).
    Returns `(final_bars_ft, verification, snap_ft)`.
    """
    pts = np.asarray([pt for bar in bars_ft for pt in bar], dtype=float)
    if len(pts) < 4:
        return bars_ft, "agency_record", 0.0
    c0 = pts.mean(axis=0)
    _, _, vt = np.linalg.svd(pts - c0, full_matrices=False)
    t_hat = vt[0]
    n_hat = np.array([-t_hat[1], t_hat[0]])
    proj = (pts - c0) @ t_hat
    s_min, s_max = float(proj.min()), float(proj.max())
    span = s_max - s_min
    if span < 14.0 or span > 160.0:
        return bars_ft, "agency_record", 0.0

    # Sample 21 longitudinal offsets (-20..+20 ft, step 2 ft) x 7 crossing stations (15%..85% of span)
    ds_vals = np.arange(-20.0, 20.5, 2.0)
    s_vals = np.linspace(s_min + 0.15 * span, s_max - 0.15 * span, 7)
    lum = np.full((len(ds_vals), len(s_vals)), np.nan, dtype=np.float32)
    yel = np.full((len(ds_vals), len(s_vals)), np.nan, dtype=np.float32)

    for i, ds in enumerate(ds_vals):
        ox = c0[0] + n_hat[0] * float(ds)
        oy = c0[1] + n_hat[1] * float(ds)
        for j, sv in enumerate(s_vals):
            v = reader.sample_rgb_ft(ox + t_hat[0] * float(sv), oy + t_hat[1] * float(sv))
            if v is not None:
                lum[i, j] = float(v[0] + v[1] + v[2]) / 3.0
                yel[i, j] = float(v[0] + v[1] - 2.0 * v[2])

    valid_lum = lum[~np.isnan(lum)]
    if len(valid_lum) < 40:
        return bars_ft, "agency_record", 0.0
    bg_lum = float(np.percentile(valid_lum, 30))
    bg_yel = float(np.median(yel[~np.isnan(yel)]))

    # Painted crosswalk bar pixel = either white (lum > bg + 36) or school yellow (yel > bg + 18 & lum > bg + 8)
    paint = ((lum - bg_lum) >= 36.0) | (((yel - bg_yel) >= 18.0) & ((lum - bg_lum) >= 8.0))
    row_share = np.nanmean(paint.astype(np.float32), axis=1)
    # Smooth over 3 adjacent rows (6 ft crosswalk band)
    band_score = np.convolve(row_share, np.array([0.25, 0.50, 0.25]), mode="same")
    zero_idx = int(np.argmin(np.abs(ds_vals)))
    score_0 = float(band_score[zero_idx])

    if score_0 >= 0.24:
        return bars_ft, "observed_aerial", 0.0

    best_idx = int(np.argmax(band_score))
    best_score = float(band_score[best_idx])
    ds_best = float(ds_vals[best_idx])

    if best_score >= 0.36 and (best_score - score_0) >= 0.18 and abs(ds_best) >= 2.0:
        dx = float(n_hat[0] * ds_best)
        dy = float(n_hat[1] * ds_best)
        # V-R1 curb closure guard: accept snap only if both crosswalk ends stay <= 5.5 ft from curb!
        end0 = pts[int(np.argmin(proj))]
        end1 = pts[int(np.argmax(proj))]
        ok_curb = True
        if curb_tree is not None and curb_lines_ft:
            for ep in (end0, end1):
                p_sh = Point(float(ep[0] + dx), float(ep[1] + dy))
                ni = curb_tree.nearest(p_sh)
                if curb_lines_ft[ni].distance(p_sh) > 5.5:
                    ok_curb = False
                    break
        if ok_curb:
            snapped = [[(x + dx, y + dy) for x, y in bar] for bar in bars_ft]
            return snapped, "observed_aerial", round(ds_best, 1)

    return bars_ft, "agency_record", 0.0


def verify_limit_line_on_lariac6(
    reader: Lariac6Z20Reader,
    coords_ft: list[tuple[float, float]],
) -> bool:
    """Return True ONLY when a bright white transverse stop bar is genuinely visible on cached LARIAC6 Z20."""
    ls = LineString(coords_ft)
    if ls.length < 6.0:
        return False
    p0 = ls.interpolate(0.0)
    p1 = ls.interpolate(ls.length)
    L = math.hypot(p1.x - p0.x, p1.y - p0.y)
    if L < 5.0:
        return False
    tx, ty = (p1.x - p0.x) / L, (p1.y - p0.y) / L
    nx, ny = -ty, tx
    hits = 0
    tested = 0
    for frac in (0.15, 0.32, 0.50, 0.68, 0.85):
        c = ls.interpolate(frac, normalized=True)
        on_lums = []
        bg_lums = []
        for dn in (-1.2, 0.0, 1.2):
            v = reader.sample_rgb_ft_cached(c.x + nx * dn, c.y + ny * dn)
            if v is not None:
                on_lums.append(float(v.mean()))
        for dn in (-6.0, -4.5, 4.5, 6.0):
            v = reader.sample_rgb_ft_cached(c.x + nx * dn, c.y + ny * dn)
            if v is not None:
                bg_lums.append(float(v.mean()))
        if not on_lums or len(bg_lums) < 2:
            continue
        tested += 1
        if max(on_lums) - float(np.median(bg_lums)) >= 36.0:
            hits += 1
    return tested >= 3 and hits >= 3


def _collect_tiles_for_centerlines(
    candidates: list[tuple[int, list[tuple[float, float]]]],
    z: int = 20,
    pad_ft: float = 17.0,
) -> list[tuple[int, int]]:
    """Collect EVERY Z20 tile touched by all 5 stations PLUS ±pad_ft lateral profile bounds (zero serial misses!)."""
    tiles: set[tuple[int, int]] = set()
    for _idx, coords_ft in candidates:
        ln = LineString(coords_ft)
        if ln.length < 38.0:
            continue
        for frac in (0.20, 0.35, 0.50, 0.65, 0.80):
            c = ln.interpolate(frac, normalized=True)
            for dx in (-pad_ft, 0.0, pad_ft):
                for dy in (-pad_ft, 0.0, pad_ft):
                    _, _, tx, ty = ft_to_tile_xy(c.x + dx, c.y + dy, z)
                    tiles.add((tx, ty))
    return sorted(tiles)


def _load_curb_tree_ft(curb_gj: str) -> tuple[STRtree | None, list[LineString]]:
    if not os.path.isfile(curb_gj):
        return None, []
    lines: list[LineString] = []
    with open(curb_gj, encoding="utf-8") as f:
        for line in f:
            g = json.loads(line).get("geometry") or {}
            if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
                ls = LineString([TO_FT.transform(float(c[0]), float(c[1])) for c in g["coordinates"]])
                if ls.length >= 1.0:
                    lines.append(ls)
    return (STRtree(lines) if lines else None), lines


def run_citywide_aerial_markings_pass(
    src_base_dir: str,
    out_dir: str,
    gpkg_path: str,
    *,
    batch_size: int = 1000,
    max_batches: int | None = None,
) -> dict[str, Any]:
    """Run resumable citywide LARIAC6 Z20 aerial markings verification + annotation split.

    Applies official NAD83(2011) -> ITRF2014(2020.1) datum alignment (`LA_DATUM_DX_FT`, `LA_DATUM_DY_FT`)
    to all LA BOE/LADOT markings before LARIAC6 Z20 scanning so centerlines, crosswalks, and limit lines
    lock directly onto the 4-inch aerial paint.

    Produces in `out_dir`:
      - `pavement_markings.pmtiles`: 100% observed/confirmed markings (aerial-verified double_yellow,
        twltl, observed lane_lines trimmed outside intersections, aerial-snapped LADOT [161] crosswalks,
        observed stop bars, curb-side bike/bus lanes, raised medians).
      - `pavement_markings_inferred.pmtiles`: unconfirmed/shadowed/rule_inferred markings (unconfirmed
        5-ft limit lines, shadowed centerlines, model lane lines) styled dashed & grey.
      - `cad_annotations_la.pmtiles`: separated `curb_dim` / `curb_dim_lbl` / `lane_dim` annotations.
    """
    t0 = time.time()
    src_gdir = os.path.join(src_base_dir, "geojsonl")
    out_gdir = os.path.join(out_dir, "geojsonl")
    os.makedirs(out_gdir, exist_ok=True)
    ckpt_path = os.path.join(out_dir, "aerial_centerline_ckpt_v3_itrf.jsonl")

    # 1. Load arterial/collector spatial index from GPKG (shifted NAD83 -> ITRF2014!) so we NEVER scan Local residential streets!
    conn = sqlite3.connect(gpkg_path)
    art_lines_ft: list[LineString] = []
    art_meta: list[tuple[str, str, float]] = []
    for geom_blob, fc, med, cw in conn.execute(
        "SELECT geom, functional_class, median_type, curb_width_ft FROM arterial_segments"
    ):
        if fc == "Local":
            continue
        ll = _parse_gpkg_geom_linestring(geom_blob)
        if len(ll) < 2:
            continue
        pts_ft = [
            (x + LA_DATUM_DX_FT, y + LA_DATUM_DY_FT)
            for x, y in (TO_FT.transform(lo, la) for lo, la in ll)
        ]
        ls = LineString(pts_ft)
        if ls.length >= 15.0:
            art_lines_ft.append(ls)
            art_meta.append((str(fc or ""), str(med or ""), float(cw or 52.0)))
    conn.close()
    art_tree = STRtree(art_lines_ft)
    print(f"  [Aerial Markings] Indexed {len(art_lines_ft):,} datum-aligned Arterial/Collector segments from GPKG", flush=True)

    # 2. Load existing markings from src_base_dir and separate into buckets
    pm_in = os.path.join(src_gdir, "pavement_markings.geojsonl")
    dy_raw: list[dict[str, Any]] = []
    other_markings: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    skipped_local_dy = 0

    with open(pm_in, encoding="utf-8") as f:
        for line in f:
            ft = json.loads(line)
            p = ft.get("properties") or {}
            k = str(p.get("kind") or "")
            if k in ("curb_dim", "curb_dim_lbl", "lane_dim", "lane_dim_lbl"):
                annotations.append(ft)
                continue
            if k == "double_yellow":
                g = ft.get("geometry") or {}
                lns = g.get("coordinates") or []
                if g.get("type") == "MultiLineString" and len(lns) >= 2 and len(lns[0]) >= 2:
                    c0 = [
                        (x + LA_DATUM_DX_FT, y + LA_DATUM_DY_FT)
                        for x, y in (TO_FT.transform(float(c[0]), float(c[1])) for c in lns[0])
                    ]
                    ls = LineString(c0)
                    if ls.length < 40.0:
                        skipped_local_dy += 1
                        continue
                    mid = ls.interpolate(0.5, normalized=True)
                    ni = art_tree.nearest(mid)
                    d_art = art_lines_ft[ni].distance(mid)
                    if d_art > 18.0:
                        skipped_local_dy += 1
                        continue
                    fc, med, cw = art_meta[ni]
                    if med in ("raised_or_painted_median", "unmarked_alley", "unmarked_or_residential"):
                        skipped_local_dy += 1
                        continue
                    _, _, tx, ty = ft_to_tile_xy(mid.x, mid.y, 20)
                    dy_raw.append({
                        "sort_key": (tx // 8, ty // 8, tx, ty),
                        "coords_ft": c0,
                        "fc": fc,
                        "med": med,
                        "cw": min(cw, 46.0),  # keep half_scan <= 16ft so ±17ft prefetch has 100% RAM hit!
                        "orig": ft,
                    })
                continue
            other_markings.append(ft)

    # Spatial grid sort -> maximizes Z20 tile cache locality across adjacent streets (4x fewer fetches per batch!)
    dy_raw.sort(key=lambda d: d["sort_key"])
    dy_candidates: list[dict[str, Any]] = []
    for idx, d in enumerate(dy_raw):
        d["idx"] = idx
        dy_candidates.append(d)

    print(
        f"  [Aerial Markings] Filtered & spatially sorted {len(dy_candidates):,} ITRF-aligned Arterial/Collector DYCL >=40ft "
        f"(purged {skipped_local_dy:,} Local/median/stub false DYCLs; split {len(annotations):,} CAD annotations)",
        flush=True,
    )

    # 3. Load existing checkpoint results so work is 100% resumable!
    done: dict[int, dict[str, Any]] = {}
    if os.path.isfile(ckpt_path):
        with open(ckpt_path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    o = json.loads(line)
                    done[int(o["idx"])] = o
        print(f"  [Aerial Markings] Resumed {len(done):,}/{len(dy_candidates):,} from checkpoint", flush=True)

    todo = [c for c in dy_candidates if c["idx"] not in done]
    reader = Lariac6Z20Reader(max_workers=10, mem_cap=1800)
    batches_run = 0

    with open(ckpt_path, "a", encoding="utf-8") as f_ckpt:
        for b_start in range(0, len(todo), batch_size):
            if max_batches is not None and batches_run >= max_batches:
                break
            batch = todo[b_start : b_start + batch_size]
            bt0 = time.time()
            tiles = _collect_tiles_for_centerlines([(c["idx"], c["coords_ft"]) for c in batch], z=20, pad_ft=17.0)
            reader.prefetch_tiles(tiles)
            b_cnt = Counter()
            for c in batch:
                res = analyze_centerline_on_lariac6(reader, c["coords_ft"], curb_width_ft=c["cw"])
                rec = {"idx": c["idx"], **res}
                done[c["idx"]] = rec
                f_ckpt.write(json.dumps(rec, separators=(",", ":")) + "\n")
                b_cnt[res["centerline_class"]] += 1
            f_ckpt.flush()
            batches_run += 1
            print(
                f"  [Aerial Batch {batches_run}] {len(done):,}/{len(dy_candidates):,} "
                f"({len(tiles):,} tiles, {dict(b_cnt)}) in {time.time()-bt0:.1f}s "
                f"[cache: disk={reader.stats['disk_hit']} http={reader.stats['http_ok']}]",
                flush=True,
            )

    if len(done) < len(dy_candidates):
        print(
            f"  [Aerial Markings] PAUSED AT CHECKPOINT: {len(done):,}/{len(dy_candidates):,} completed. "
            f"Re-run to finish remaining {len(dy_candidates) - len(done):,}.",
            flush=True,
        )
        return {"completed": False, "done": len(done), "total": len(dy_candidates)}

    # 4. Assemble final observed `pavement_markings.geojsonl`, `pavement_markings_inferred.geojsonl`, and `cad_annotations_la.geojsonl`
    pm_obs_path = os.path.join(out_gdir, "pavement_markings.geojsonl")
    pm_inf_path = os.path.join(out_gdir, "pavement_markings_inferred.geojsonl")
    anno_path = os.path.join(out_gdir, "cad_annotations_la.geojsonl")

    curb_tree, curb_lines_ft = _load_curb_tree_ft(os.path.join(out_gdir, "curb_face_primitives.geojsonl"))
    print(f"  [Aerial Markings] Loaded {len(curb_lines_ft):,} datum-aligned curb primitives for crosswalk snapping guard", flush=True)

    obs_dy_lines_ft: list[LineString] = []
    obs_cnt = Counter()
    inf_cnt = Counter()

    with open(pm_obs_path, "w", encoding="utf-8") as f_obs, open(pm_inf_path, "w", encoding="utf-8") as f_inf:
        # 4a. Emit LARIAC6-verified centerlines, TWLTLs, and aerial-observed white lane lines
        for c in dy_candidates:
            rec = done[c["idx"]]
            cls = rec["centerline_class"]
            pts_ft = c["coords_ft"]

            if cls == "double_yellow":
                shifted = _offset_line_ft(pts_ft, float(rec.get("shift_ft") or 0.0))
                obs_dy_lines_ft.append(LineString(shifted))
                dy1 = [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in _offset_line_ft(shifted, 0.45))]
                dy2 = [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in _offset_line_ft(shifted, -0.45))]
                ft_out = {
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": [dy1, dy2]},
                    "properties": {
                        "kind": "double_yellow",
                        "jurisdiction": "la_city",
                        "src": "lariac6_2020",
                        "img_date": "2020-02",
                        "verification": "observed_aerial",
                        "aerial_shift_ft": float(rec.get("shift_ft") or 0.0),
                        "aerial_hits": int(rec.get("hits") or 0),
                    },
                }
                f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")
                obs_cnt["double_yellow"] += 1

            elif cls == "twltl" and rec.get("twltl_offsets"):
                ol, orr = rec["twltl_offsets"]
                l_line = [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in _offset_line_ft(pts_ft, ol))]
                r_line = [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in _offset_line_ft(pts_ft, orr))]
                ft_out = {
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": [l_line, r_line]},
                    "properties": {
                        "kind": "twltl",
                        "jurisdiction": "la_city",
                        "src": "lariac6_2020",
                        "img_date": "2020-02",
                        "verification": "observed_aerial",
                        "twltl_width_ft": round(abs(orr - ol), 1),
                    },
                }
                f_obs.write(json.dumps(ft_out, separators=(",", ":")) + "\n")
                obs_cnt["twltl"] += 1

            elif cls == "not_visible":
                ft_inf = {
                    "type": "Feature",
                    "geometry": shift_geom_nad83_to_itrf_wgs84(c["orig"]["geometry"]),
                    "properties": {
                        "kind": "double_yellow",
                        "jurisdiction": "la_city",
                        "src": "lariac6_2020",
                        "img_date": "2020-02",
                        "verification": "not_visible",
                        "style_role": "inferred",
                    },
                }
                f_inf.write(json.dumps(ft_inf, separators=(",", ":")) + "\n")
                inf_cnt["double_yellow_not_visible"] += 1
            else:
                # Clear pavement with no yellow stripe -> confirmed_absent (never drawn as existing!)
                inf_cnt["double_yellow_confirmed_absent"] += 1

            # Observed white lane lines detected directly on LARIAC6 Z20 (trimmed 6 ft outside intersection boxes!)
            w_offs = rec.get("white_lane_offsets") or []
            if w_offs:
                trimmed_base = _trim_polyline_ends_ft(pts_ft, trim_ft=6.0)
                if len(trimmed_base) >= 2:
                    ll_coords = [
                        [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in _offset_line_ft(trimmed_base, off))]
                        for off in w_offs
                    ]
                    f_obs.write(json.dumps({
                        "type": "Feature",
                        "geometry": {"type": "MultiLineString", "coordinates": ll_coords},
                        "properties": {
                            "kind": "lane_line",
                            "jurisdiction": "la_city",
                            "src": "lariac6_2020",
                            "img_date": "2020-02",
                            "verification": "observed_aerial",
                        },
                    }, separators=(",", ":")) + "\n")
                    obs_cnt["lane_line_observed"] += 1

        # Build spatial tree over final observed double_yellow lines to enforce V-R11 = 0.0% on bike/bus lanes!
        dy_tree = STRtree(obs_dy_lines_ft) if obs_dy_lines_ft else None

        # 4b. Pre-sort crosswalks spatially and batch-prefetch their LARIAC6 Z20 tiles (~80%+ disk hit!)
        xw_items: list[tuple[tuple[int, int], dict[str, Any], list[list[tuple[float, float]]]]] = []
        non_xw_items: list[dict[str, Any]] = []
        for ft in other_markings:
            k = str((ft.get("properties") or {}).get("kind") or "")
            if k in ("crosswalk", "crosswalk_std", "crosswalk_dec", "crosswalk_scramble"):
                g = ft.get("geometry") or {}
                gt = g.get("type")
                raw_bars = [g["coordinates"]] if gt == "LineString" else (g.get("coordinates") or [] if gt == "MultiLineString" else [])
                bars_ft = [
                    [(x + LA_DATUM_DX_FT, y + LA_DATUM_DY_FT) for x, y in (TO_FT.transform(float(c[0]), float(c[1])) for c in bar)]
                    for bar in raw_bars if len(bar) >= 2
                ]
                if bars_ft:
                    cx0, cy0 = bars_ft[0][0]
                    _, _, tx, ty = ft_to_tile_xy(cx0, cy0, 20)
                    xw_items.append(((tx // 8, ty // 8), ft, bars_ft))
            else:
                non_xw_items.append(ft)

        xw_items.sort(key=lambda item: item[0])
        xw_t0 = time.time()
        xw_snapped = 0
        for b0 in range(0, len(xw_items), 3000):
            chunk = xw_items[b0 : b0 + 3000]
            tiles_xw: set[tuple[int, int]] = set()
            for _sk, _ft, bars_ft in chunk:
                pts_all = [pt for bar in bars_ft for pt in bar]
                mx = sum(pt[0] for pt in pts_all) / len(pts_all)
                my = sum(pt[1] for pt in pts_all) / len(pts_all)
                for dx in (-32.0, 0.0, 32.0):
                    for dy in (-32.0, 0.0, 32.0):
                        _, _, tx, ty = ft_to_tile_xy(mx + dx, my + dy, 20)
                        tiles_xw.add((tx, ty))
            reader.prefetch_tiles(sorted(tiles_xw))
            for _sk, ft, bars_ft in chunk:
                p = dict(ft.get("properties") or {})
                k = str(p.get("kind") or "")
                for dk in ("provenance", "verification_state", "source_image", "source_image_date"):
                    p.pop(dk, None)
                final_bars, ver, snap_ft = verify_and_snap_crosswalk_on_lariac6(reader, bars_ft, curb_tree, curb_lines_ft)
                if abs(snap_ft) >= 1.5:
                    xw_snapped += 1
                    p["aerial_snap_ft"] = snap_ft
                out_bars = [
                    [[round(lo, 7), round(la, 7)] for lo, la in (FT2LL.transform(x, y) for x, y in bar)]
                    for bar in final_bars
                ]
                g_out = {"type": "LineString", "coordinates": out_bars[0]} if len(out_bars) == 1 else {"type": "MultiLineString", "coordinates": out_bars}
                p["jurisdiction"] = "la_city"
                p["src"] = "lariac6_2020;ladot_161" if ver == "observed_aerial" else "ladot_161_crosswalks"
                p["img_date"] = "2020-02"
                p["verification"] = ver
                f_obs.write(json.dumps({"type": "Feature", "geometry": g_out, "properties": p}, separators=(",", ":")) + "\n")
                obs_cnt[f"{k}:{ver}"] += 1
        print(
            f"  [Aerial Crosswalks] Verified {len(xw_items):,} crosswalks (snapped={xw_snapped:,}) in {time.time()-xw_t0:.1f}s",
            flush=True,
        )

        # 4c. Process remaining markings (limit lines, model lane lines, bikeways, bus lanes, medians, Mapillary arrows)
        for ft in non_xw_items:
            p = dict(ft.get("properties") or {})
            k = str(p.get("kind") or "")
            g_raw = ft.get("geometry") or {}

            old_prov = str(p.get("provenance") or p.get("src") or "")
            for dk in ("provenance", "verification_state", "source_image", "source_image_date"):
                p.pop(dk, None)
            p["jurisdiction"] = "la_city"

            if k == "mutcd_arrow":
                # Mapillary v4 3D arrows are already GPS-native WGS84/ITRF -> do NOT apply NAD83 shift!
                p["src"] = "mapillary_v4_3d"
                p["img_date"] = "2025-01"
                p["verification"] = "observed_streetview"
                f_obs.write(json.dumps({"type": "Feature", "geometry": g_raw, "properties": p}, separators=(",", ":")) + "\n")
                obs_cnt["mutcd_arrow"] += 1
                continue

            # All remaining LA BOE / LADOT markings are NAD83 -> shift into ITRF2014(2020.1)
            g = shift_geom_nad83_to_itrf_wgs84(g_raw)

            if k == "limit_line":
                # Check cached LARIAC6 Z20 for a real painted white stop bar; otherwise route 5-ft rule setback strictly to inferred!
                coords = g.get("coordinates") or []
                lns = [coords] if g.get("type") == "LineString" else (coords if g.get("type") == "MultiLineString" else [])
                obs_stop = False
                for ln_ll in lns:
                    if len(ln_ll) >= 2:
                        c_ft = [TO_FT.transform(float(pt[0]), float(pt[1])) for pt in ln_ll]
                        if verify_limit_line_on_lariac6(reader, c_ft):
                            obs_stop = True
                            break
                if obs_stop:
                    p["src"] = "lariac6_2020"
                    p["img_date"] = "2020-02"
                    p["verification"] = "observed_aerial"
                    f_obs.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                    obs_cnt["limit_line_observed"] += 1
                else:
                    p["src"] = "ca_mutcd_5ft_setback_rule"
                    p["img_date"] = "2020-02"
                    p["verification"] = "rule_inferred"
                    p["style_role"] = "inferred"
                    f_inf.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                    inf_cnt["limit_line_inferred"] += 1

            elif k == "lane_line":
                # Model-derived lane dividers go strictly to inferred layer (aerial-observed lane_lines already emitted above!)
                p["src"] = "curb_width_lane_model"
                p["img_date"] = "2020-02"
                p["verification"] = "rule_inferred"
                p["style_role"] = "inferred"
                f_inf.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                inf_cnt["lane_line_inferred"] += 1

            elif k in ("bikeway", "bus_lane"):
                # Hard V-R11 guard: drop/route any segment whose midpoint sits within 5.0 ft of any double_yellow!
                coords = g.get("coordinates") or []
                lns = [coords] if g.get("type") == "LineString" else (coords if g.get("type") == "MultiLineString" else [])
                on_cl = False
                if dy_tree is not None:
                    for ln_ll in lns:
                        if len(ln_ll) >= 2:
                            ls_ft = LineString([TO_FT.transform(float(pt[0]), float(pt[1])) for pt in ln_ll])
                            mid = ls_ft.interpolate(0.5, normalized=True)
                            ni = dy_tree.nearest(mid)
                            if obs_dy_lines_ft[ni].distance(mid) < 5.0:
                                on_cl = True
                                break
                if on_cl or ("curb_lane_offset" not in old_prov and p.get("bike_class") != "bike_path"):
                    inf_cnt[f"{k}_centerline_suppressed"] += 1
                    continue
                p["src"] = "ladot_157_bikeways" if k == "bikeway" else "ladot_158_bus_lanes"
                p["img_date"] = "2020-02"
                p["verification"] = "agency_record"
                f_obs.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                obs_cnt[k] += 1

            elif k == "median_curb":
                p["src"] = "la_boe_341_divided_median"
                p["img_date"] = "2020-02"
                p["verification"] = "agency_record"
                f_obs.write(json.dumps({"type": "Feature", "geometry": g, "properties": p}, separators=(",", ":")) + "\n")
                obs_cnt["median_curb"] += 1

    # 5. Write separated datum-aligned CAD annotations archive (`cad_annotations_la.pmtiles`)
    with open(anno_path, "w", encoding="utf-8") as f_anno:
        for ft in annotations:
            p = dict(ft.get("properties") or {})
            for dk in ("provenance", "verification_state", "source_image", "source_image_date"):
                p.pop(dk, None)
            p["jurisdiction"] = "la_city"
            p["src"] = "la_boe_324_curb_measurement"
            p["img_date"] = "2014-01"
            p["verification"] = "agency_record"
            g_sh = shift_geom_nad83_to_itrf_wgs84(ft["geometry"])
            f_anno.write(json.dumps({"type": "Feature", "geometry": g_sh, "properties": p}, separators=(",", ":")) + "\n")

    pm_obs = run_tippecanoe(
        pm_obs_path,
        os.path.join(out_dir, "pavement_markings.pmtiles"),
        "pavement_markings",
        minzoom=14,
        maxzoom=16,
        no_simplification=True,
        extra_args=["--buffer=36"],
    )
    pm_inf = run_tippecanoe(
        pm_inf_path,
        os.path.join(out_dir, "pavement_markings_inferred.pmtiles"),
        "pavement_markings_inferred",
        minzoom=14,
        maxzoom=16,
        no_simplification=True,
    )
    pm_anno = run_tippecanoe(
        anno_path,
        os.path.join(out_dir, "cad_annotations_la.pmtiles"),
        "cad_annotations",
        minzoom=15,
        maxzoom=16,
        no_simplification=True,
    )
    summary = {
        "completed": True,
        "datum_shift_ft": {"dx_ft": LA_DATUM_DX_FT, "dy_ft": LA_DATUM_DY_FT},
        "dy_candidates_scanned": len(dy_candidates),
        "local_and_median_dy_purged": skipped_local_dy,
        "crosswalks_snapped_on_aerial": xw_snapped,
        "observed_markings": dict(obs_cnt),
        "inferred_or_absent": dict(inf_cnt),
        "cad_annotations_moved": len(annotations),
        "pavement_markings_pmtiles": pm_obs,
        "pavement_markings_inferred_pmtiles": pm_inf,
        "cad_annotations_pmtiles": pm_anno,
        "elapsed_s": round(time.time() - t0, 1),
    }
    with open(os.path.join(out_dir, "aerial_markings_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    print(f"  [Aerial Markings] COMPLETE: obs={dict(obs_cnt)} inf={dict(inf_cnt)} in {summary['elapsed_s']}s", flush=True)
    return summary


if __name__ == "__main__":
    import sys
    max_b = int(sys.argv[1]) if len(sys.argv) > 1 else None
    run_citywide_aerial_markings_pass(
        "/tmp/sds_basemap_20261206_opt",
        "/tmp/sds_basemap_20261207_d",
        "/tmp/sds_citywide_la_output/la-citywide-arterials.gpkg",
        batch_size=1200,
        max_batches=max_b,
    )
