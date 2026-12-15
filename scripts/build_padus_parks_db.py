#!/usr/bin/env python3
"""
build_padus_parks_db.py - Build an offline, Android-friendly SQLite database of
USGS PAD-US land designations (Wilderness, National Parks, State Parks,
State Forests) for use with osmdroid. State park agency land is also matched by owner (Own_Name 'SPR') because some state parks are mis-coded in PAD-US. National Forest (USFS) land is
deliberately excluded to keep the file small; Wilderness areas inside
national forests are still included because they are selected by
designation (Des_Tp = 'WA'), not by manager.

Output is a plain SQLite file with an R-tree spatial index (Android's SQLite
supports R-tree), so the app can query by map bounding box with no extra libs.

Two data sources:

  1) ONLINE (default): pages through the USGS PAD-US ArcGIS FeatureServer.
       pip install requests
       python build_padus_parks_db.py --states OR WA CA ID NV AZ UT MT WY CO NM SD ND -o padus_parks_wilderness.db

  2) LOCAL FILE: read the national PAD-US GeoPackage / File Geodatabase you
     downloaded from USGS (better for a one-off, no rate limits).
       pip install geopandas pyogrio shapely
       python build_padus_parks_db.py --from-file PADUS4_1_Geodatabase.gdb \
              --layer <layer-name> --states OR WA CA ID NV AZ UT MT WY CO NM SD ND -o padus_parks_wilderness.db
     (omit --layer to list layer names)

Schema
------
areas(id, objectid, cls, z, des_tp, mang_name, unit_nm, own_type, geom)
    cls  : WILDERNESS | NATIONAL_PARK | STATE_PARK | STATE_FOREST
    z    : draw order (higher = drawn on top)
    geom : GeoJSON geometry text (Polygon / MultiPolygon, WGS84 lon/lat)
areas_idx : R-tree (id, min_lon, max_lon, min_lat, max_lat)
meta(key, value)

Android query for the current map view:
    SELECT a.* FROM areas a JOIN areas_idx r ON a.id = r.id
    WHERE r.max_lon >= ? AND r.min_lon <= ?     -- west, east
      AND r.max_lat >= ? AND r.min_lat <= ?     -- south, north
    ORDER BY a.z;
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import sys
import time

SERVICE = ("https://services.arcgis.com/v01gqwM5QqNysAAi/ArcGIS/rest/services/"
           "Manager_Name_PADUS/FeatureServer/0")

# Padded state bounding boxes (min_lon, min_lat, max_lon, max_lat), WGS84.
STATE_BBOX = {
    "OR": (-124.7, 41.9, -116.4, 46.35),
    "WA": (-124.9, 45.5, -116.9, 49.05),
    "CA": (-124.5, 32.5, -114.1, 42.05),
    "ID": (-117.3, 41.9, -111.0, 49.05),
    "NV": (-120.05, 34.95, -114.0, 42.05),
    "AZ": (-114.85, 31.3, -109.0, 37.05),
    "UT": (-114.1, 36.95, -109.0, 42.05),
    "MT": (-116.1, 44.35, -104.0, 49.05),
    "WY": (-111.1, 40.95, -104.0, 45.05),
    "CO": (-109.1, 36.95, -102.0, 41.05),
    "NM": (-109.1, 31.3, -103.0, 37.05),
    "SD": (-104.1, 42.45, -96.4, 45.98),
    "ND": (-104.1, 45.9, -96.5, 49.05),
}

# Priority / draw order: restrictive designations on top.
CLASS_Z = {
    "STATE_FOREST": 0,
    "STATE_PARK": 1,
    "NATIONAL_PARK": 2,
    "WILDERNESS": 3,
}

# Own_Name = 'SPR' (State Park and Recreation agencies) is included because some
# state parks are mis-coded in PAD-US, e.g. Silver Falls SP (OR) is Des_Tp 'LP'
# and Mang_Name 'CITY', but its owner is correctly 'SPR'.
WHERE_ONLINE = ("Des_Tp IN ('NP','WA','SP','SF') "
                "OR Own_Name = 'SPR' OR Mang_Name = 'SPR' "
                "OR Unit_Nm LIKE '%State Park%'")


def classify(des_tp, mang_name, own_name=None, unit_nm=None):
    des_tp = (des_tp or "").strip()
    mang_name = (mang_name or "").strip()
    own_name = (own_name or "").strip()
    if des_tp == "WA":
        return "WILDERNESS"
    if des_tp == "NP":
        return "NATIONAL_PARK"
    if des_tp == "SP":
        return "STATE_PARK"
    if des_tp == "SF":
        return "STATE_FOREST"
    if own_name == "SPR" or mang_name == "SPR":
        return "STATE_PARK"       # state park agency land with a missing/wrong Des_Tp
    if "state park" in (unit_nm or "").lower():
        return "STATE_PARK"       # park coded wrong, but named as a state park
    return None


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def init_db(path, keep=False):
    if os.path.exists(path) and not keep:
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.executescript("""
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS areas (
            id        INTEGER PRIMARY KEY,
            objectid  INTEGER UNIQUE,
            cls       TEXT NOT NULL,
            z         INTEGER NOT NULL,
            des_tp    TEXT,
            mang_name TEXT,
            unit_nm   TEXT,
            own_type  TEXT,
            geom      TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS areas_idx USING rtree(
            id, min_lon, max_lon, min_lat, max_lat
        );
        CREATE INDEX IF NOT EXISTS idx_areas_cls ON areas(cls);
    """)
    return conn


def _walk(coords, acc):
    """Collect min/max lon/lat from nested GeoJSON coordinate arrays."""
    if coords and isinstance(coords[0], (int, float)):
        lon, lat = coords[0], coords[1]
        acc[0] = min(acc[0], lon)
        acc[1] = max(acc[1], lon)
        acc[2] = min(acc[2], lat)
        acc[3] = max(acc[3], lat)
    else:
        for c in coords:
            _walk(c, acc)


def geom_bbox(geom):
    acc = [180.0, -180.0, 90.0, -90.0]  # min_lon, max_lon, min_lat, max_lat
    _walk(geom["coordinates"], acc)
    return acc


def insert_features(conn, features):
    """Insert GeoJSON-like feature dicts. Returns number inserted."""
    n = 0
    cur = conn.cursor()
    for f in features:
        geom = f.get("geometry")
        props = f.get("properties") or {}
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        cls = classify(props.get("Des_Tp"), props.get("Mang_Name"),
                       props.get("Own_Name"), props.get("Unit_Nm"))
        if cls is None:
            continue
        objectid = props.get("OBJECTID", f.get("id"))
        cur.execute(
            "INSERT OR IGNORE INTO areas "
            "(objectid, cls, z, des_tp, mang_name, unit_nm, own_type, geom) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (objectid, cls, CLASS_Z[cls], props.get("Des_Tp"),
             props.get("Loc_Mang") or props.get("Mang_Name"),
             props.get("Unit_Nm"),
             props.get("Own_Type"),
             json.dumps(geom, separators=(",", ":"))))
        if cur.rowcount == 0:      # duplicate objectid (overlapping bboxes)
            continue
        min_lon, max_lon, min_lat, max_lat = geom_bbox(geom)
        cur.execute(
            "INSERT INTO areas_idx (id, min_lon, max_lon, min_lat, max_lat) "
            "VALUES (?,?,?,?,?)",
            (cur.lastrowid, min_lon, max_lon, min_lat, max_lat))
        n += 1
    conn.commit()
    return n


def finish_db(conn, meta):
    for k, v in meta.items():
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))
    conn.commit()
    counts = conn.execute(
        "SELECT cls, COUNT(*) FROM areas GROUP BY cls ORDER BY z DESC").fetchall()
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("VACUUM")
    conn.close()
    return counts


# --------------------------------------------------------------------------
# Source 1: ArcGIS FeatureServer
# --------------------------------------------------------------------------
class ArcGISError(Exception):
    pass


_last_call = 0.0
MIN_INTERVAL = 1.5   # seconds between requests (server quota: 60 big requests/min)


def arcgis_get(session, url, params, retries=10, post=False):
    """Rate-limited request with proper handling of the 429 quota error."""
    global _last_call
    last = None
    for attempt in range(retries):
        gap = MIN_INTERVAL - (time.time() - _last_call)
        if gap > 0:
            time.sleep(gap)
        _last_call = time.time()
        try:
            r = (session.post(url, data=params, timeout=300) if post
                 else session.get(url, params=params, timeout=300))
            if r.status_code == 429:
                raise ArcGISError({"code": 429, "message": "HTTP 429"})
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                raise ArcGISError(data["error"])
            return data
        except ArcGISError as e:
            err = e.args[0]
            text = json.dumps(err)
            if err.get("code") == 429 or "quota" in text.lower():
                m = re.search(r"[Rr]etry after (\d+) sec", text)
                wait = (int(m.group(1)) if m else 60) + 5
                print(f"    rate limited by server; pausing {wait}s ...",
                      file=sys.stderr)
                time.sleep(wait)
                continue
            last = e
        except Exception as e:  # network, HTTP, JSON
            last = e
        wait = min(2 ** attempt, 60)
        print(f"    request failed ({last}); retry in {wait}s", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError(f"giving up after {retries} attempts: {last}")


def check_fields(session):
    meta = arcgis_get(session, SERVICE, {"f": "pjson"})
    names = {f["name"] for f in meta.get("fields", [])}
    print(f"Layer: {meta.get('name')}  ({len(names)} fields)")
    missing = {"Mang_Name", "Des_Tp", "Own_Name"} - names
    if missing:
        sys.exit(f"ERROR: service lacks required field(s) {sorted(missing)}.\n"
                 f"Open {SERVICE}?f=pjson and check whether USGS renamed or "
                 f"republished the layer, then update SERVICE in this script.")
    want = ["OBJECTID", "Mang_Name", "Des_Tp", "Unit_Nm", "Own_Type",
            "Own_Name", "Loc_Mang"]
    return [f for f in want if f in names]


def fetch_online(conn, states, tolerance_deg, page_size):
    import requests
    session = requests.Session()
    session.headers["User-Agent"] = "padus-offline-builder/1.0"
    out_fields = check_fields(session)
    have = {r[0] for r in conn.execute("SELECT objectid FROM areas")}
    if have:
        print(f"Resuming: {len(have)} features already in database")
    total = 0
    for st in states:
        minx, miny, maxx, maxy = STATE_BBOX[st]
        print(f"[{st}] listing features in bbox {minx},{miny},{maxx},{maxy}")
        data = arcgis_get(session, SERVICE + "/query", {
            "where": WHERE_ONLINE,
            "geometry": f"{minx},{miny},{maxx},{maxy}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
            "returnIdsOnly": "true",
            "f": "json",
        }, post=True)
        ids = sorted(data.get("objectIds") or [])
        new_ids = [i for i in ids if i not in have]
        print(f"[{st}] {len(ids)} features, {len(new_ids)} not yet downloaded")
        st_new = 0
        for k in range(0, len(new_ids), page_size):
            chunk = new_ids[k:k + page_size]
            data = arcgis_get(session, SERVICE + "/query", {
                "objectIds": ",".join(map(str, chunk)),
                "outFields": ",".join(out_fields),
                "returnGeometry": "true",
                "outSR": 4326,
                "geometryPrecision": 5,
                "maxAllowableOffset": tolerance_deg,
                "f": "geojson",
            }, post=True)
            feats = data.get("features", [])
            st_new += insert_features(conn, feats)
            for f in feats:
                oid = (f.get("properties") or {}).get("OBJECTID", f.get("id"))
                if oid is not None:
                    have.add(oid)
            if len(feats) < len(chunk):
                print(f"    WARNING: asked for {len(chunk)}, got {len(feats)}; "
                      f"re-run with --resume to fetch the rest", file=sys.stderr)
            done = min(k + page_size, len(new_ids))
            print(f"    {done}/{len(new_ids)} downloaded")
        print(f"[{st}] new rows: {st_new}")
        total += st_new
    return total


# --------------------------------------------------------------------------
# Source 2: local GeoPackage / File Geodatabase
# --------------------------------------------------------------------------
def fetch_local(conn, path, layer, states, tolerance_deg):
    try:
        import geopandas as gpd
        import pyogrio
        from shapely.geometry import mapping
    except ImportError:
        sys.exit("Local mode needs: pip install geopandas pyogrio shapely")

    if not layer:
        print("Layers in file (pass one with --layer):")
        for name, gtype in pyogrio.list_layers(path):
            print(f"   {name}   [{gtype}]")
        sys.exit(0)

    state_list = ",".join(f"'{s}'" for s in states)
    where = (f"({WHERE_ONLINE}) AND State_Nm IN ({state_list})")
    print(f"Reading {layer} where {where}")
    gdf = gpd.read_file(path, layer=layer, engine="pyogrio", where=where)
    print(f"  {len(gdf)} rows read; CRS={gdf.crs}")
    gdf = gdf.to_crs(4326)
    gdf["geometry"] = gdf.geometry.make_valid().simplify(
        tolerance_deg, preserve_topology=True)

    total = 0
    batch = []
    for i, row in enumerate(gdf.itertuples(index=False), 1):
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        g = mapping(geom)
        if g["type"] not in ("Polygon", "MultiPolygon"):
            continue
        r = row._asdict()
        batch.append({
            "id": i,
            "geometry": json.loads(json.dumps(g)),   # tuples -> lists
            "properties": {
                "OBJECTID": r.get("OBJECTID", i),
                "Mang_Name": r.get("Mang_Name"),
                "Own_Name": r.get("Own_Name"),
                "Loc_Mang": r.get("Loc_Mang"),
                "Des_Tp": r.get("Des_Tp"),
                "Unit_Nm": r.get("Unit_Nm"),
                "Own_Type": r.get("Own_Type"),
            },
        })
        if len(batch) >= 500:
            total += insert_features(conn, batch)
            batch = []
    total += insert_features(conn, batch)
    return total


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--output", default="padus_parks_wilderness.db")
    ap.add_argument("--states", nargs="+", default=list(STATE_BBOX),
                    choices=sorted(STATE_BBOX), help="default: all 13 states")
    ap.add_argument("--tolerance", type=float, default=0.0002,
                    help="simplification tolerance in degrees (~22 m at 0.0002). "
                         "Larger = smaller file, rougher edges. Default 0.0002")
    ap.add_argument("--page-size", type=int, default=1000,
                    help="features per request (server max is 2000)")
    ap.add_argument("--resume", action="store_true",
                    help="keep the existing database and only download "
                         "features it doesn't have yet")
    ap.add_argument("--from-file", help="local PAD-US .gdb or .gpkg path")
    ap.add_argument("--layer", help="layer name inside --from-file")
    args = ap.parse_args()

    conn = init_db(args.output, keep=args.resume)
    t0 = time.time()
    if args.from_file:
        total = fetch_local(conn, args.from_file, args.layer, args.states,
                            args.tolerance)
        source = f"file:{os.path.basename(args.from_file)}:{args.layer}"
    else:
        total = fetch_online(conn, args.states, args.tolerance, args.page_size)
        source = SERVICE

    counts = finish_db(conn, {
        "source": source,
        "dataset": "USGS PAD-US (Gap Analysis Project), public domain",
        "states": ",".join(args.states),
        "tolerance_deg": args.tolerance,
        "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "row_count": total,
    })
    size_mb = os.path.getsize(args.output) / 1e6
    print(f"\nDone in {time.time() - t0:.0f}s -> {args.output} ({size_mb:.1f} MB)")
    for cls, n in counts:
        print(f"  {cls:<14} {n}")


if __name__ == "__main__":
    main()
