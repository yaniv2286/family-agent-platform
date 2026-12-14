"""Stream Google Takeout zips into a tiny SQLite photo catalog.

Keeps per photo: sha256, a 64-bit dHash, a 128px sharpness score, EXIF/sidecar
metadata and junk heuristics. Photo bytes are hashed and thumbnailed in memory
then discarded - cataloging a 500GB library costs <2GB of disk.

Usage:
    python photo_catalog.py D:\\takeout            # ingest every .zip in the dir
    python photo_catalog.py D:\\takeout --report   # also write reports/*.csv

Re-running is incremental: zips already in the `zips` table are skipped.
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import zipfile
from pathlib import Path

from PIL import Image

Image.MAX_IMAGE_PIXELS = 300_000_000  # guard against decompression bombs, not real photos

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff", ".bmp"}
UNSUPPORTED_IMAGE_EXTS = {".heic", ".heif", ".dng", ".cr2", ".nef", ".arw"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".webm"}
MAX_IMAGE_BYTES = 80 * 1024 * 1024
THUMB = 128
NEAR_DUP_HAMMING = 8
BURST_GAP_SECONDS = 4

JUNK_NAME_RE = re.compile(
    r"^(screenshot|screen_shot|img-\d{8}-wa\d+|vid-\d{8}-wa\d+|ptt-\d{8}-wa\d+|"
    r"fb_img_|received_|mmexport|signal-|savefrom|snapchat|sticker|"
    r"video-\d{8}-wa\d+|aud-\d{8}-wa\d+)",
    re.I,
)
JUNK_PATH_RE = re.compile(
    r"whatsapp|telegram|screenshots|snapchat|wechat|messenger|viber|downloads",
    re.I,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS zips (
    name TEXT PRIMARY KEY,
    size INTEGER,
    processed_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    zip_name TEXT,
    path TEXT,
    filename TEXT,
    ext TEXT,
    size INTEGER,
    sha256 TEXT,
    dhash INTEGER,
    sharpness REAL,
    luminance REAL,
    taken_time TEXT,
    camera TEXT,
    media_kind TEXT,
    junk_hint TEXT
);
CREATE INDEX IF NOT EXISTS idx_photos_sha ON photos(sha256);
CREATE INDEX IF NOT EXISTS idx_photos_dhash ON photos(dhash);
CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_time);
"""


def dhash64(img: Image.Image) -> int:
    g = img.convert("L").resize((9, 8), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits


def sharpness(img: Image.Image) -> float:
    g = img.convert("L").resize((THUMB, THUMB), Image.LANCZOS)
    px = list(g.getdata())
    total = n = 0
    for y in range(1, THUMB - 1):
        base = y * THUMB
        for x in range(1, THUMB - 1):
            i = base + x
            gx = px[i + 1] - px[i - 1]
            gy = px[i + THUMB] - px[i - THUMB]
            total += gx * gx + gy * gy
            n += 1
    return total / n if n else 0.0


def luminance(img: Image.Image) -> float:
    g = img.convert("L").resize((16, 16), Image.LANCZOS)
    return sum(g.getdata()) / 256.0


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def sidecar_key(name: str) -> str:
    n = name
    if n.lower().endswith(".json"):
        n = n[:-5]
    n = re.sub(r"\.supplemental-metadata$", "", n, flags=re.I)
    n = re.sub(r"\.supplemental-meta.*$", "", n, flags=re.I)
    return n


def ingest_zip(db: sqlite3.Connection, zip_path: Path) -> None:
    sidecars: dict[str, dict] = {}
    rows = []
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        for info in infos:
            low = info.filename.lower()
            if low.endswith(".json"):
                try:
                    with zf.open(info) as fh:
                        sidecars[sidecar_key(info.filename)] = json.load(fh)
                except Exception:
                    pass
        done = 0
        for info in infos:
            name = info.filename
            ext = os.path.splitext(name)[1].lower()
            media = None
            if ext in IMAGE_EXTS or ext in UNSUPPORTED_IMAGE_EXTS:
                media = "image"
            elif ext in VIDEO_EXTS:
                media = "video"
            else:
                continue
            filename = os.path.basename(name)
            sha = hashlib.sha256()
            dhash = sharp = lum = None
            camera = ""
            raw = b""
            if media == "image" and ext in IMAGE_EXTS and info.file_size <= MAX_IMAGE_BYTES:
                with zf.open(info) as fh:
                    raw = fh.read()
                sha.update(raw)
            else:
                with zf.open(info) as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        sha.update(chunk)
            if raw:
                try:
                    img = Image.open(io.BytesIO(raw))
                    img.load()
                    dhash = dhash64(img)
                    sharp = sharpness(img)
                    lum = luminance(img)
                    try:
                        exif = img.getexif()
                        make = str(exif.get(271, "")).strip()
                        model = str(exif.get(272, "")).strip()
                        camera = " ".join(p for p in (make, model) if p)
                    except Exception:
                        pass
                except Exception:
                    pass
            meta = sidecars.get(name) or sidecars.get(sidecar_key(name)) or {}
            taken = ""
            for key in ("photoTakenTime", "creationTime"):
                ts = (meta.get(key) or {}).get("timestamp")
                if ts:
                    from datetime import datetime, timezone
                    taken = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                    break
            junk = []
            if JUNK_NAME_RE.search(filename):
                junk.append("name")
            if JUNK_PATH_RE.search(name):
                junk.append("path")
            if media == "image" and ext == ".png" and not camera:
                junk.append("png_no_camera")
            if ext in UNSUPPORTED_IMAGE_EXTS:
                junk.append("unreadable_format")
            if dhash is not None and dhash >= (1 << 63):
                dhash -= 1 << 64  # store as signed int64 for SQLite
            rows.append((
                zip_path.name, name, filename, ext, info.file_size,
                sha.hexdigest(), dhash, sharp, lum, taken, camera,
                media, ",".join(junk),
            ))
            done += 1
            if done % 500 == 0:
                print(f"  {zip_path.name}: {done} media files...", flush=True)
    db.executemany(
        "INSERT INTO photos (zip_name, path, filename, ext, size, sha256, dhash,"
        " sharpness, luminance, taken_time, camera, media_kind, junk_hint)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    db.execute(
        "INSERT OR REPLACE INTO zips (name, size) VALUES (?,?)",
        (zip_path.name, zip_path.stat().st_size),
    )
    db.commit()
    print(f"  {zip_path.name}: done, {done} media files", flush=True)


def find_near_dupes(rows):
    """LSH on 16-bit dhash chunks -> union-find clusters of near-duplicates."""
    buckets = [dict() for _ in range(4)]
    for idx, (_, _, _, dh) in enumerate(rows):
        if dh is None:
            continue
        for c in range(4):
            buckets[c].setdefault((dh >> (c * 16)) & 0xFFFF, []).append(idx)
    parent = list(range(len(rows)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for bucket in buckets:
        for ids in bucket.values():
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    if hamming(rows[ids[i]][3], rows[ids[j]][3]) <= NEAR_DUP_HAMMING:
                        union(ids[i], ids[j])
    clusters: dict[int, list[int]] = {}
    for i in range(len(rows)):
        r = find(i)
        clusters.setdefault(r, []).append(i)
    return [ids for ids in clusters.values() if len(ids) >= 2]


def write_report(db: sqlite3.Connection, out_dir: Path) -> None:
    rep = out_dir / "reports"
    rep.mkdir(exist_ok=True)
    rows = db.execute(
        "SELECT id, path, filename, dhash, sharpness, luminance, taken_time,"
        " camera, size, sha256, ext, junk_hint FROM photos WHERE media_kind='image'"
    ).fetchall()
    cols = ["id", "path", "filename", "dhash", "sharpness", "luminance",
            "taken_time", "camera", "size", "sha256", "ext", "junk_hint"]
    R = [dict(zip(cols, r)) for r in rows]

    def dump(name, header, data):
        with open(rep / name, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(data)
        return len(data)

    by_sha: dict[str, list] = {}
    for r in R:
        by_sha.setdefault(r["sha256"], []).append(r)
    n = dump("exact_dupes.csv", ["keep", "path", "filename", "taken_time"],
             [(i == 0, g["path"], g["filename"], g["taken_time"])
              for grp in by_sha.values() if len(grp) > 1
              for i, g in enumerate(grp)])

    for r in R:
        r["sharp"] = r["sharpness"] if r["sharpness"] is not None else -1.0
    by_id = {r["id"]: r for r in R}
    hash_rows = [(r["id"], r["path"], r["filename"], r["dhash"] & 0xFFFFFFFFFFFFFFFF)
                 for r in R if r["dhash"] is not None]
    clusters = find_near_dupes(hash_rows)
    near_rows = []
    for ids in clusters:
        group = [by_id[hash_rows[i][0]] for i in ids]
        best = max(group, key=lambda g: g["sharp"])
        for g in group:
            near_rows.append((g is best, g["path"], g["filename"],
                              g["taken_time"], round(g["sharp"], 1)))
    n2 = dump("near_dupes.csv", ["keep", "path", "filename", "taken_time", "sharpness"], near_rows)

    timed = [r for r in R if r["taken_time"]]
    timed.sort(key=lambda r: r["taken_time"])
    bursts = []
    cur = []
    prev_ts = None
    from datetime import datetime

    def parse(t):
        return datetime.fromisoformat(t).timestamp()

    for r in timed:
        ts = parse(r["taken_time"])
        if prev_ts is None or ts - prev_ts <= BURST_GAP_SECONDS:
            cur.append(r)
        else:
            if len(cur) >= 3:
                bursts.append(cur)
            cur = [r]
        prev_ts = ts
    if len(cur) >= 3:
        bursts.append(cur)
    burst_rows = []
    for b in bursts:
        best = max(b, key=lambda g: g["sharp"])
        for g in b:
            burst_rows.append((g is best, g["path"], g["filename"], g["taken_time"]))
    n3 = dump("bursts.csv", ["keep", "path", "filename", "taken_time"], burst_rows)

    n4 = dump("app_junk.csv", ["path", "filename", "taken_time", "hint"],
              [(r["path"], r["filename"], r["taken_time"], r["junk_hint"])
               for r in R if r["junk_hint"]])

    sharps = sorted(r["sharp"] for r in R if r["sharp"] >= 0)
    if sharps:
        cutoff = sharps[int(len(sharps) * 0.03)]
        n5 = dump("blurry_candidates.csv", ["path", "filename", "taken_time", "sharpness"],
                  [(r["path"], r["filename"], r["taken_time"], round(r["sharp"], 1))
                   for r in R if 0 <= r["sharp"] <= cutoff])
    else:
        n5 = 0

    vids = db.execute(
        "SELECT path, filename, size FROM photos WHERE media_kind='video'"
        " ORDER BY size DESC"
    ).fetchall()
    n6 = dump("videos_by_size.csv", ["path", "filename", "size_mb"],
              [(p, f, round(s / 1e6, 1)) for p, f, s in vids])

    print(f"\n=== Catalog summary ===")
    print(f"photos cataloged : {len(R)}")
    print(f"exact dupes      : {n} rows")
    print(f"near-dupes       : {n2} rows")
    print(f"burst members    : {n3} rows")
    print(f"app-junk flagged : {n4} rows")
    print(f"blurry bottom-3% : {n5} rows")
    print(f"videos (by size) : {n6} rows")
    print(f"reports written to {rep}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("zip_dir", help="folder containing Takeout .zip files")
    ap.add_argument("--db", default=None, help="catalog sqlite path (default: <zip_dir>/photo_catalog.sqlite)")
    ap.add_argument("--report", action="store_true", help="write reports/*.csv after ingesting")
    args = ap.parse_args()

    zdir = Path(args.zip_dir)
    db_path = Path(args.db) if args.db else zdir / "photo_catalog.sqlite"
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    done = {r[0] for r in db.execute("SELECT name FROM zips")}
    zips = sorted(zdir.glob("*.zip"), key=lambda p: p.stat().st_size)
    todo = [z for z in zips if z.name not in done]
    print(f"{len(zips)} zips found, {len(todo)} to ingest")
    for z in todo:
        try:
            ingest_zip(db, z)
        except zipfile.BadZipFile:
            print(f"  SKIP {z.name}: not a valid zip")
    if args.report or not todo:
        write_report(db, Path(zdir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
