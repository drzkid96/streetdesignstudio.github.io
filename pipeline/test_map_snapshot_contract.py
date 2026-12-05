"""Verify geospatial snapshot contract between streetdesign-map-data and SDS map consumers."""
from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_DATA_REPO = ROOT.parent / "streetdesign-map-data"


def canonical_json(value) -> str:
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(k) + ":" + canonical_json(value[k]) for k in sorted(value)
        ) + "}"
    return json.dumps(value, separators=(",", ":"))


def load_consumer_records() -> tuple[str, dict[str, dict]]:
    src = (ROOT / "public/js/map/cad-source-snapshots.js").read_text(encoding="utf-8")
    sha_match = re.search(r"STREET_CATALOG_SHA256\s*=\s*'([0-9a-f]{64})'", src)
    assert sha_match, "STREET_CATALOG_SHA256 constant missing"
    rec_match = re.search(r"const RECORDS\s*=\s*(\{.*?\n\});", src, re.S)
    assert rec_match, "RECORDS table missing from cad-source-snapshots.js"
    return sha_match.group(1), json.loads(rec_match.group(1))


class MapSnapshotContractTests(unittest.TestCase):
    def test_street_catalog_sha256_and_layer_integrity(self):
        expected_sha, records = load_consumer_records()
        street = json.loads(
            (ROOT / "data/reference/map/street-layer-snapshot-20261205.json").read_text(encoding="utf-8")
        )
        computed = hashlib.sha256(canonical_json(street["index"]).encode("utf-8")).hexdigest()
        self.assertEqual(computed, expected_sha)

        registry_ids = {row["id"] for row in street["registry"]["layers"]}
        self.assertEqual(len(registry_ids), 28)
        self.assertEqual(registry_ids, set(street["index"].keys()))

        for layer_id, meta in street["index"].items():
            tiles_path = meta["tiles"]
            self.assertEqual(tiles_path, f"data/layers/{layer_id}.pmtiles")
            self.assertIn(tiles_path, records, f"Missing consumer snapshot record for {tiles_path}")
            self.assertGreater(meta["count"], 0)
            self.assertGreater(records[tiles_path]["bytes"], 0)

    def test_basemap_layers_reference_pinned_pmtiles(self):
        _, records = load_consumer_records()
        basemap = json.loads(
            (ROOT / "data/reference/map/basemap-layers-20261130.json").read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(len(basemap["layers"]), 10)
        prefix = "https://streetdesignstudio.github.io/streetdesign-map-data/"
        for layer in basemap["layers"]:
            self.assertTrue(layer.get("source"), f"Basemap layer {layer.get('id')} missing provenance source")
            tile_list = layer.get("tiles") or []
            self.assertTrue(tile_list, f"Basemap layer {layer.get('id')} has no tile archives")
            for tile in tile_list:
                url = tile["url"] if isinstance(tile, dict) else tile
                self.assertTrue(url.startswith(prefix), f"Unexpected tile root: {url}")
                rel = url.removeprefix(prefix)
                self.assertIn(rel, records, f"Unpinned basemap PMTiles archive: {rel}")
                if isinstance(tile, dict):
                    self.assertEqual(tile["sha256"], records[rel]["sha256"], f"SHA mismatch for {rel}")
                    self.assertEqual(tile["bytes"], records[rel]["bytes"], f"Byte mismatch for {rel}")

    def test_cross_repo_map_data_manifest_parity(self):
        manifest_path = MAP_DATA_REPO / "data/snapshot-20261205.json"
        if not manifest_path.is_file():
            self.skipTest("Sibling streetdesign-map-data checkout not present in this environment")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "sds.map-snapshot.v1")
        pmtiles_rows = {
            row["path"]: row for row in manifest["files"] if row["path"].endswith(".pmtiles")
        }
        self.assertEqual(len(pmtiles_rows), 49)
        _, records = load_consumer_records()
        self.assertEqual(set(records.keys()), set(pmtiles_rows.keys()))
        for path, row in pmtiles_rows.items():
            rec = records[path]
            self.assertEqual(rec["bytes"], row["bytes"], f"Byte mismatch for {path}")
            self.assertEqual(rec["sha256"], row["sha256"], f"SHA-256 mismatch for {path}")
            self.assertEqual(rec["gitBlobSha"], row["gitBlobSha"], f"Git blob mismatch for {path}")


if __name__ == "__main__":
    unittest.main()
