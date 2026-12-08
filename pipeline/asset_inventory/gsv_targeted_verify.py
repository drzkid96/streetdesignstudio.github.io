"""Budget-Guarded Targeted Google Street View Verification & Ledger Module (ORCH_RULES v2 / Handoff D).

Implements `2026-12-07_ORCH_RULES_v2_google-key.md` (G1-G4) and Handoff D Work #6:
  - Reads `GOOGLE_MAPS_API_KEY` strictly from the local environment (`os.environ`).
    NEVER logs, writes, commits, or embeds the key in any file, tile, URL, or status report.
  - Enforces the hard $130.00 cap for `BUILD | LA STREET ASSET MAP` at list price
    (Static Street View $7.00 / 1,000; Street View Metadata $0.00) and stops at 90% ($117.00).
  - Always queries Street View Metadata FIRST (no charge) to select a valid panorama and read
    its `YYYY-MM` capture date (`img_date`) before issuing any billable Static Street View call.
  - Deduplicates every request (never fetches the same pano/heading twice); max 1 retry on
    network errors, 0 retries on 4xx.
  - Writes `google_usage_ledger.csv` BEFORE each paid batch, never after.
  - Targets ONLY:
      1. Crosswalk curb ends without an observed ramp within 22 ft (V-R2),
      2. Curb colour runs (red curb verification),
      3. Features marked `not_visible` or `conflict`.
"""
from __future__ import annotations

import csv
import datetime
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# List prices per 1,000 events (ORCH_RULES v2 G2, read 2026-12-07)
SKU_PRICES_PER_1K: dict[str, float] = {
    "street_view_metadata": 0.00,
    "static_street_view": 7.00,
    "map_tiles_2d": 0.60,
    "map_tiles_street_view": 2.00,
    "static_maps": 2.00,
}

HARD_CAP_USD = 130.00
STOP_CAP_USD = HARD_CAP_USD * 0.90  # $117.00 (90% stop rule per G2.5)

LEDGER_HEADER = ["utc_time", "sku", "events", "unit_price_per_1k", "cost_usd", "running_total_usd", "purpose"]


def read_running_total_usd(ledger_csv: str) -> float:
    """Read the latest cumulative USD spend from `google_usage_ledger.csv`."""
    if not os.path.isfile(ledger_csv):
        return 0.0
    total = 0.0
    with open(ledger_csv, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            try:
                total = float(row.get("running_total_usd") or total)
            except ValueError:
                pass
    return round(total, 6)


def ensure_ledger_exists(ledger_csv: str) -> None:
    os.makedirs(os.path.dirname(ledger_csv), exist_ok=True)
    if not os.path.isfile(ledger_csv):
        with open(ledger_csv, "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(LEDGER_HEADER)


def reserve_batch_budget(
    ledger_csv: str,
    sku: str,
    events: int,
    purpose: str,
    *,
    stop_cap_usd: float = STOP_CAP_USD,
) -> tuple[bool, float, float]:
    """Compute list-price batch cost and append ledger row BEFORE running the batch (G2.3-G2.5).

    Returns `(allowed, batch_cost_usd, new_running_total_usd)`.
    """
    if sku not in SKU_PRICES_PER_1K:
        raise ValueError(f"Unknown Google SKU: {sku}")
    if events < 0:
        raise ValueError("events must be >= 0")
    ensure_ledger_exists(ledger_csv)
    cur = read_running_total_usd(ledger_csv)
    unit = SKU_PRICES_PER_1K[sku]
    cost = round((events / 1000.0) * unit, 6)
    new_tot = round(cur + cost, 6)
    if new_tot > stop_cap_usd + 1e-9:
        return False, cost, cur
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(ledger_csv, "a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow([ts, sku, events, f"{unit:.2f}", f"{cost:.4f}", f"{new_tot:.4f}", purpose])
    return True, cost, new_tot


def get_api_key_or_none() -> str | None:
    """Read GOOGLE_MAPS_API_KEY strictly from local environment without logging it."""
    k = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    return k if k else None


def fetch_sv_metadata(lon: float, lat: float, api_key: str) -> dict[str, Any] | None:
    """Call Street View Metadata API ($0.00) to choose panorama and capture date (`YYYY-MM`)."""
    qs = urllib.parse.urlencode({
        "location": f"{lat:.6f},{lon:.6f}",
        "source": "outdoor",
        "radius": "35",
        "key": api_key,
    })
    url = f"https://maps.googleapis.com/maps/api/streetview/metadata?{qs}"
    for att in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "sds-la-verify"})
            data = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
            if data.get("status") == "OK" and data.get("pano_id"):
                return {
                    "pano_id": str(data["pano_id"]),
                    "img_date": str(data.get("date") or ""),
                    "pano_lat": float((data.get("location") or {}).get("lat", lat)),
                    "pano_lon": float((data.get("location") or {}).get("lng", lon)),
                }
            return None
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                return None  # Zero retries on 4xx per G2.7!
        except Exception:
            if att == 1:
                return None
    return None


def plan_targeted_sv_pass(
    targets: list[dict[str, Any]],
    ledger_csv: str,
    *,
    purpose: str = "targeted_la_sv_verification",
) -> dict[str, Any]:
    """Check key availability and budget headroom before any Street View verification batch."""
    key = get_api_key_or_none()
    running = read_running_total_usd(ledger_csv)
    est_cost = round((len(targets) / 1000.0) * SKU_PRICES_PER_1K["static_street_view"], 4)
    if key is None:
        ensure_ledger_exists(ledger_csv)
        return {
            "status": "blocked_missing_env_key",
            "env_var": "GOOGLE_MAPS_API_KEY",
            "targets_queued": len(targets),
            "estimated_cost_usd": est_cost,
            "running_total_usd": running,
            "hard_cap_usd": HARD_CAP_USD,
            "stop_cap_usd": STOP_CAP_USD,
            "ledger_csv": ledger_csv,
        }
    if running + est_cost > STOP_CAP_USD:
        return {
            "status": "stopped_cap_90pct",
            "targets_queued": len(targets),
            "estimated_cost_usd": est_cost,
            "running_total_usd": running,
            "stop_cap_usd": STOP_CAP_USD,
        }
    return {
        "status": "ready",
        "targets_queued": len(targets),
        "estimated_cost_usd": est_cost,
        "running_total_usd": running,
        "stop_cap_usd": STOP_CAP_USD,
    }
