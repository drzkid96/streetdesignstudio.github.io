"""Pure-Python OGC GeoPackage 1.3 (.gpkg), GeoJSON, CSV (WGS84 + EPSG:2229), and DXF Exporter.

Zero external GDAL / Fiona / GeoPandas dependencies — relies strictly on Python 3.12 stdlib
(sqlite3, struct, csv, json) + existing pipeline.asset_inventory.geo projection math.
Produces valid OGC GeoPackage 1.3 files that open natively in QGIS, ArcGIS Pro,
AutoCAD Civil 3D / Map 3D, and SQLite.
"""
from __future__ import annotations

import csv
import json
import sqlite3
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .geo import round_half, wgs84_to_epsg2229

GPKG_APPLICATION_ID = 0x47504B47  # 'GPKG'
GPKG_USER_VERSION = 10300       # GeoPackage 1.3.0

WGS84_WKT = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
    'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433],AUTHORITY["EPSG","4326"]]'
)
EPSG2229_WKT = (
    'PROJCS["NAD83 / California zone 5 (ftUS)",GEOGCS["NAD83",DATUM["North_American_Datum_1983",'
    'SPHEROID["GRS 1980",6378137,298.257222101]],PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]],'
    'PROJECTION["Lambert_Conformal_Conic_2SP"],PARAMETER["standard_parallel_1",35.46666666666667],'
    'PARAMETER["standard_parallel_2",34.03333333333333],PARAMETER["latitude_of_origin",33.5],'
    'PARAMETER["central_meridian",-118],PARAMETER["false_easting",6561666.667],'
    'PARAMETER["false_northing",1640416.667],UNIT["US survey foot",0.3048006096012192],AUTHORITY["EPSG","2229"]]'
)


def _wkb_point(lon: float, lat: float) -> bytes:
    return struct.pack("<BIdd", 1, 1, float(lon), float(lat))


def _wkb_linestring(coords: list[list[float]]) -> bytes:
    out = bytearray(struct.pack("<BII", 1, 2, len(coords)))
    for c in coords:
        out.extend(struct.pack("<dd", float(c[0]), float(c[1])))
    return bytes(out)


def _wkb_multilinestring(lines: list[list[list[float]]]) -> bytes:
    out = bytearray(struct.pack("<BII", 1, 5, len(lines)))
    for ln in lines:
        out.extend(_wkb_linestring(ln))
    return bytes(out)


def _wkb_polygon(rings: list[list[list[float]]]) -> bytes:
    out = bytearray(struct.pack("<BII", 1, 3, len(rings)))
    for ring in rings:
        out.extend(struct.pack("<I", len(ring)))
        for c in ring:
            out.extend(struct.pack("<dd", float(c[0]), float(c[1])))
    return bytes(out)


def geojson_to_gpkg_geom(geom: dict[str, Any] | None, srs_id: int = 4326) -> bytes | None:
    """Encode a GeoJSON geometry dict into an OGC GeoPackage Standard Binary Geometry BLOB."""
    if not geom or not isinstance(geom, dict):
        return None
    gt = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return None

    wkb: bytes | None = None
    xs: list[float] = []
    ys: list[float] = []

    if gt == "Point":
        wkb = _wkb_point(coords[0], coords[1])
        xs = [float(coords[0])]
        ys = [float(coords[1])]
    elif gt == "LineString":
        wkb = _wkb_linestring(coords)
        xs = [float(c[0]) for c in coords]
        ys = [float(c[1]) for c in coords]
    elif gt == "MultiLineString":
        wkb = _wkb_multilinestring(coords)
        for ln in coords:
            for c in ln:
                xs.append(float(c[0]))
                ys.append(float(c[1]))
    elif gt == "Polygon":
        wkb = _wkb_polygon(coords)
        for ring in coords:
            for c in ring:
                xs.append(float(c[0]))
                ys.append(float(c[1]))
    else:
        return None

    if not xs or not ys:
        return None
    # GeoPackage header: magic 'GP', version 0, flags=0x03 (little-endian + XY envelope), srs_id, envelope (minx,maxx,miny,maxy)
    header = struct.pack(
        "<2sBBidddd",
        b"GP",
        0,
        0x03,
        int(srs_id),
        min(xs),
        max(xs),
        min(ys),
        max(ys),
    )
    return header + wkb


def init_geopackage(gpkg_path: Path) -> sqlite3.Connection:
    """Create or open a standards-compliant OGC GeoPackage 1.3 SQLite database."""
    gpkg_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(gpkg_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA application_id = {GPKG_APPLICATION_ID}")
    conn.execute(f"PRAGMA user_version = {GPKG_USER_VERSION}")

    conn.executescript("""
    CREATE TABLE IF NOT EXISTS gpkg_spatial_ref_sys (
        srs_name TEXT NOT NULL,
        srs_id INTEGER NOT NULL PRIMARY KEY,
        organization TEXT NOT NULL,
        organization_coordsys_id INTEGER NOT NULL,
        definition TEXT NOT NULL,
        description TEXT
    );
    CREATE TABLE IF NOT EXISTS gpkg_contents (
        table_name TEXT NOT NULL PRIMARY KEY,
        data_type TEXT NOT NULL,
        identifier TEXT UNIQUE,
        description TEXT DEFAULT '',
        last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        min_x DOUBLE,
        min_y DOUBLE,
        max_x DOUBLE,
        max_y DOUBLE,
        srs_id INTEGER,
        CONSTRAINT fk_gc_r_srs_id FOREIGN KEY (srs_id) REFERENCES gpkg_spatial_ref_sys(srs_id)
    );
    CREATE TABLE IF NOT EXISTS gpkg_geometry_columns (
        table_name TEXT NOT NULL,
        column_name TEXT NOT NULL,
        geometry_type_name TEXT NOT NULL,
        srs_id INTEGER NOT NULL,
        z TINYINT NOT NULL,
        m TINYINT NOT NULL,
        CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name),
        CONSTRAINT uk_gc_table_name UNIQUE (table_name),
        CONSTRAINT fk_gc_tn FOREIGN KEY (table_name) REFERENCES gpkg_contents(table_name),
        CONSTRAINT fk_gc_srs FOREIGN KEY (srs_id) REFERENCES gpkg_spatial_ref_sys(srs_id)
    );
    """)

    srs_rows = [
        ("Undefined Cartesian SRS", -1, "NONE", -1, "undefined", "undefined cartesian coordinate reference system"),
        ("Undefined Geographic SRS", 0, "NONE", 0, "undefined", "undefined geographic coordinate reference system"),
        ("WGS 84", 4326, "EPSG", 4326, WGS84_WKT, "WGS 84 geographic longitude/latitude"),
        ("NAD83 / California zone 5 (ftUS)", 2229, "EPSG", 2229, EPSG2229_WKT, "California State Plane Zone 5 US Survey Feet"),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO gpkg_spatial_ref_sys (srs_name, srs_id, organization, organization_coordsys_id, definition, description) VALUES (?, ?, ?, ?, ?, ?)",
        srs_rows,
    )
    conn.commit()
    return conn


def register_gpkg_feature_table(
    conn: sqlite3.Connection,
    table_name: str,
    geometry_type: str,
    columns: list[tuple[str, str]],
    *,
    description: str = "",
    bbox: tuple[float, float, float, float] | None = None,
    srs_id: int = 4326,
    replace: bool = False,
) -> None:
    """Create and register a GeoPackage feature table in gpkg_contents & gpkg_geometry_columns."""
    if replace:
        conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
    col_defs = ["fid INTEGER PRIMARY KEY AUTOINCREMENT", "geom BLOB"]
    col_defs.extend(f'"{cname}" {ctype}' for cname, ctype in columns)
    conn.execute(f'CREATE TABLE IF NOT EXISTS "{table_name}" ({", ".join(col_defs)})')

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    minx, miny, maxx, maxy = bbox if bbox else (-118.67, 33.70, -118.15, 34.34)
    conn.execute(
        """INSERT OR REPLACE INTO gpkg_contents
           (table_name, data_type, identifier, description, last_change, min_x, min_y, max_x, max_y, srs_id)
           VALUES (?, 'features', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (table_name, table_name, description, now, minx, miny, maxx, maxy, srs_id),
    )
    conn.execute(
        """INSERT OR REPLACE INTO gpkg_geometry_columns
           (table_name, column_name, geometry_type_name, srs_id, z, m)
           VALUES (?, 'geom', ?, ?, 0, 0)""",
        (table_name, geometry_type, srs_id),
    )
    conn.commit()


def export_points_csv_dual_crs(
    rows: Iterable[dict[str, Any]],
    csv_path: Path,
    fieldnames: list[str],
) -> int:
    """Export point/intersection/asset records to CSV with both WGS84 (lon, lat) and EPSG:2229 (easting_ft, northing_ft)."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    full_fields = list(fieldnames)
    for col in ("lon", "lat", "easting_ft_2229", "northing_ft_2229"):
        if col not in full_fields:
            full_fields.append(col)
    count = 0
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=full_fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            out = dict(r)
            lon = out.get("lon")
            lat = out.get("lat")
            if lon is not None and lat is not None:
                ex, ny = wgs84_to_epsg2229(float(lon), float(lat))
                out["easting_ft_2229"] = round(ex, 2)
                out["northing_ft_2229"] = round(ny, 2)
            writer.writerow(out)
            count += 1
    return count


def export_network_dxf(
    segments: list[dict[str, Any]],
    intersections: list[dict[str, Any]],
    dxf_path: Path,
    *,
    region_filter: str | None = None,
) -> dict[str, int]:
    """Write a clean, AutoCAD-ready layered R2010 DXF in EPSG:2229 US Survey Feet."""
    dxf_path.parent.mkdir(parents=True, exist_ok=True)
    layers = [
        ("C-ROAD-CNTR-BLVD", 1),
        ("C-ROAD-CNTR-AVE", 3),
        ("C-ROAD-CNTR-COLL", 4),
        ("C-ROAD-CNTR-LOCAL", 8),
        ("C-ROAD-CNTR-STATE", 6),
        ("C-ROAD-BIKE", 94),
        ("C-ROAD-BUS", 20),
        ("C-TRAF-SIGNAL", 5),
        ("C-TRAF-STOP", 1),
        ("C-TRAF-INTX-LBL", 7),
    ]
    lines_out: list[str] = [
        "0", "SECTION", "2", "HEADER",
        "9", "$ACADVER", "1", "AC1024",
        "9", "$INSUNITS", "70", "2",
        "9", "$TEXTSTYLE", "7", "ROMANS",
        "9", "$TEXTSIZE", "40", "3.2500",
        "0", "ENDSEC",
        "0", "SECTION", "2", "TABLES",
        "0", "TABLE", "2", "STYLE", "70", "1",
        "0", "STYLE",
        "2", "ROMANS",
        "70", "0",
        "40", "0.0",
        "41", "1.0",
        "50", "0.0",
        "71", "0",
        "42", "3.2500",
        "3", "romans.shx",
        "4", "",
        "0", "ENDTAB",
        "0", "TABLE", "2", "LAYER", "70", str(len(layers)),
    ]
    for lname, color in layers:
        lines_out.extend([
            "0", "LAYER",
            "2", lname,
            "70", "0",
            "62", str(color),
            "6", "CONTINUOUS",
        ])
    lines_out.extend(["0", "ENDTAB", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"])

    seg_count = 0
    for seg in segments:
        p = seg.get("properties") or {}
        if region_filter and p.get("region") != region_filter:
            continue
        g = seg.get("geometry") or {}
        gt = g.get("type")
        parts = [g["coordinates"]] if gt == "LineString" else (g["coordinates"] if gt == "MultiLineString" else [])
        desig = str(p.get("designation") or "")
        if p.get("state_route"):
            layer = "C-ROAD-CNTR-STATE"
        elif p.get("functional_class") == "Local" or "Local" in desig or desig in ("Alley", "Modified Alley", "Unidentified"):
            layer = "C-ROAD-CNTR-LOCAL"
        elif "Collector" in desig or p.get("functional_class") == "Collector":
            layer = "C-ROAD-CNTR-COLL"
        elif "Boulevard" in desig:
            layer = "C-ROAD-CNTR-BLVD"
        else:
            layer = "C-ROAD-CNTR-AVE"
        for part in parts:
            if len(part) < 2:
                continue
            pts = [wgs84_to_epsg2229(float(c[0]), float(c[1])) for c in part]
            lines_out.extend([
                "0", "LWPOLYLINE",
                "8", layer,
                "90", str(len(pts)),
                "70", "0",
            ])
            for x, y in pts:
                lines_out.extend(["10", f"{x:.3f}", "20", f"{y:.3f}"])
            seg_count += 1

    intx_count = 0
    for itx in intersections:
        if region_filter and itx.get("region") != region_filter:
            continue
        lon = itx.get("lon")
        lat = itx.get("lat")
        if lon is None or lat is None:
            continue
        x, y = wgs84_to_epsg2229(float(lon), float(lat))
        ctrl = str(itx.get("control_type") or "")
        layer = "C-TRAF-SIGNAL" if ctrl == "signalized" else "C-TRAF-STOP"
        lines_out.extend([
            "0", "CIRCLE",
            "8", layer,
            "10", f"{x:.3f}",
            "20", f"{y:.3f}",
            "40", "14.0",
        ])
        lbl = str(itx.get("label") or itx.get("id") or "")[:48]
        if lbl:
            lines_out.extend([
                "0", "TEXT",
                "8", "C-TRAF-INTX-LBL",
                "7", "ROMANS",
                "10", f"{x + 18.0:.3f}",
                "20", f"{y + 18.0:.3f}",
                "40", "3.2500",
                "1", lbl,
            ])
        intx_count += 1

    lines_out.extend(["0", "ENDSEC", "0", "EOF"])
    dxf_path.write_text("\n".join(lines_out) + "\n", encoding="utf-8")
    return {"segments_written": seg_count, "intersections_written": intx_count}
