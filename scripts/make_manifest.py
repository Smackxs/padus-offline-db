#!/usr/bin/env python3
"""
make_manifest.py - Validate a freshly built PAD-US database, gzip it, and write
the manifest.json that the Android app polls to decide whether to download.

Fails (exit 1) if the database looks broken or suspiciously smaller than the
previous release, so a bad monthly build never gets published.

Usage:
  python scripts/make_manifest.py --db dist/padus_parks_wilderness.db \
         --out dist --tag data-2026-12 --repo Smackxs/padus-offline-db \
         --prev docs/manifest.json
"""
import argparse
import datetime
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys

REQUIRED_CLASSES = ["WILDERNESS", "NATIONAL_PARK", "STATE_PARK"]
DB_NAME = "padus_parks_wilderness.db"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def content_hash(conn):
    """Hash of the actual polygon data, independent of build timestamps."""
    h = hashlib.sha256()
    for oid, cls, geom in conn.execute(
            "SELECT objectid, cls, geom FROM areas ORDER BY objectid"):
        h.update(f"{oid}|{cls}|".encode())
        h.update(geom.encode())
    return h.hexdigest()


def fail(msg):
    print(f"VALIDATION FAILED: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tag", required=True, help="GitHub release tag, e.g. data-2026-12")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                    help="owner/name (defaults to $GITHUB_REPOSITORY)")
    ap.add_argument("--prev", help="previous manifest.json to compare against")
    ap.add_argument("--min-ratio", type=float, default=0.8,
                    help="fail if new row count < ratio * previous (default 0.8)")
    args = ap.parse_args()
    if not args.repo:
        fail("no --repo and $GITHUB_REPOSITORY not set")

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)

    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        fail(f"integrity_check returned {ok}")

    n_areas = conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0]
    n_idx = conn.execute("SELECT COUNT(*) FROM areas_idx").fetchone()[0]
    if n_areas == 0 or n_areas != n_idx:
        fail(f"areas={n_areas}, areas_idx={n_idx}")

    counts = dict(conn.execute("SELECT cls, COUNT(*) FROM areas GROUP BY cls"))
    for cls in REQUIRED_CLASSES:
        if counts.get(cls, 0) == 0:
            fail(f"no rows for required class {cls}")

    if args.prev and os.path.exists(args.prev):
        try:
            prev_total = json.load(open(args.prev))["total_rows"]
            if n_areas < args.min_ratio * prev_total:
                fail(f"row count dropped from {prev_total} to {n_areas} "
                     f"(below {args.min_ratio:.0%}); refusing to publish")
        except (KeyError, ValueError):
            print("note: previous manifest unreadable; skipping comparison")

    meta = dict(conn.execute("SELECT key, value FROM meta"))
    chash = content_hash(conn)
    conn.close()

    os.makedirs(args.out, exist_ok=True)
    gz_name = DB_NAME + ".gz"
    gz_path = os.path.join(args.out, gz_name)
    with open(args.db, "rb") as src, gzip.open(gz_path, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)

    now = datetime.datetime.now(datetime.timezone.utc)
    base = f"https://github.com/{args.repo}/releases"
    manifest = {
        "schema_version": 1,
        "dataset": "padus_parks_wilderness",
        "version": now.strftime("%Y.%m"),
        "built_utc": now.isoformat(timespec="seconds"),
        "content_sha256": chash,           # the app compares THIS to decide to update
        "total_rows": n_areas,
        "row_counts": counts,
        "states": meta.get("states", "").split(","),
        "tolerance_deg": meta.get("tolerance_deg"),
        "files": {
            "db_gz": {
                "name": gz_name,
                "url": f"{base}/download/{args.tag}/{gz_name}",
                "size_bytes": os.path.getsize(gz_path),
                "sha256": sha256_file(gz_path),
            },
            "db": {
                "name": DB_NAME,
                "size_bytes": os.path.getsize(args.db),
                "sha256": sha256_file(args.db),
            },
        },
        "attribution": "USGS Gap Analysis Project, PAD-US (public domain)",
    }
    out_path = os.path.join(args.out, "manifest.json")
    with open(out_path, "w") as f:
        json.dump(manifest, f, indent=2)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
