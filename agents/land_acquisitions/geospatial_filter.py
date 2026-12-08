"""Deterministic GIS filtering: parcels, FEMA flood, NWI wetlands, EPQS slope."""
import concurrent.futures
import csv
import difflib
import json
import math
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests

from . import config
from .config import BuyBox, FLOOD_VETO_ZONES, SUN_N_LAKE_SID_NOTE
from .finance import compute_offer


class GisLookupError(Exception):
    pass


def normalize_parcel_id(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s or "").upper()


def format_highlands_parcel(par: str) -> str:
    par = normalize_parcel_id(par)
    if len(par) != 18:
        return par
    # 1-2-2-2-3-4-4 -> C-15-35-30-060-0DD0-0180
    segs = [par[0:1], par[1:3], par[3:5], par[5:7], par[7:10],
            par[10:14], par[14:18]]
    return "-".join(segs)


class GisCache:
    """sqlite3 cache keyed (county, par, kind) storing JSON payloads."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS gis_cache ("
            "county TEXT NOT NULL, par TEXT NOT NULL, kind TEXT NOT NULL, "
            "payload TEXT NOT NULL, fetched_at TEXT NOT NULL, "
            "PRIMARY KEY (county, par, kind))")

    def get(self, county: str, par: str, kind: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT payload FROM gis_cache WHERE county=? AND par=? AND kind=?",
            (county, par, kind)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, county: str, par: str, kind: str, payload: dict) -> None:
        from datetime import datetime, timezone
        self.conn.execute(
            "INSERT OR REPLACE INTO gis_cache "
            "(county, par, kind, payload, fetched_at) VALUES (?,?,?,?,?)",
            (county, par, kind, json.dumps(payload),
             datetime.now(timezone.utc).isoformat()))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


class GisClient:
    USER_AGENT = "koko-land-acquisitions/1.0 (family land research)"

    def __init__(self, session=None, sleep=time.sleep, min_interval=0.25,
                 retries=3, backoff=1.0, timeout=45):
        self.session = session or requests.Session()
        self.sleep = sleep
        self.min_interval = min_interval
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout
        self._last_call: Dict[str, float] = {}
        self._polite_lock = threading.Lock()
        # Per-run circuit breaker: once the FEMA primary exhausts retries it
        # is skipped for the rest of this client's run.
        self.fema_primary_dead = False

    def _polite(self, url: str) -> None:
        host = urlparse(url).netloc
        with self._polite_lock:
            last = self._last_call.get(host)
            now = time.monotonic()
            wait = self.min_interval - (now - last) \
                if last is not None else 0.0
            # reserve the slot so concurrent callers queue behind us
            self._last_call[host] = max(now, now + wait)
        if wait > 0:
            self.sleep(wait)

    def _get_json(self, url: str, params: dict, method: str = "GET") -> dict:
        last_err = None
        for attempt in range(self.retries):
            try:
                self._polite(url)
                if method == "POST":
                    resp = self.session.post(
                        url, data=params, timeout=self.timeout,
                        headers={"User-Agent": self.USER_AGENT})
                else:
                    resp = self.session.get(
                        url, params=params, timeout=self.timeout,
                        headers={"User-Agent": self.USER_AGENT})
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and data.get("error"):
                    raise GisLookupError(f"ArcGIS error: {data['error']}")
                return data
            except Exception as e:  # noqa: BLE001 - retries below
                last_err = e
                self.sleep(self.backoff * (2 ** attempt))
        raise GisLookupError(f"{url} failed after {self.retries} tries: {last_err}")

    # --- lookups -------------------------------------------------------

    def lookup_parcels(self, county: str, pars: List[str]) -> Dict[str, dict]:
        co_no = config.COUNTY_CO_NO.get((county or "").strip().lower())
        if co_no is None:
            raise GisLookupError(f"unknown county {county!r}")
        out: Dict[str, dict] = {}
        pars = [normalize_parcel_id(p) for p in pars]
        for i in range(0, len(pars), 50):
            batch = pars[i:i + 50]
            in_list = ",".join(f"'{p}'" for p in batch)
            data = self._get_json(config.PARCELS_URL, {
                "where": f"CO_NO={co_no} AND PARCEL_ID IN ({in_list})",
                "outFields": "PARCEL_ID,LND_SQFOOT,PHY_ADDR1,PHY_CITY,"
                             "PHY_ZIPCD,DOR_UC,JV",
                "returnCentroid": "true",
                "returnGeometry": "false",
                "outSR": "4326",
                "f": "json",
            }, method="POST")
            for feat in data.get("features", []):
                attr = feat.get("attributes", {})
                pid = normalize_parcel_id(attr.get("PARCEL_ID", ""))
                centroid = feat.get("centroid") or {}
                out[pid] = {
                    "lat": centroid.get("y"),
                    "lng": centroid.get("x"),
                    "lnd_sqft": attr.get("LND_SQFOOT"),
                    "phy_addr": attr.get("PHY_ADDR1"),
                    "phy_city": attr.get("PHY_CITY"),
                    "phy_zip": attr.get("PHY_ZIPCD"),
                    "dor_uc": attr.get("DOR_UC"),
                    "jv": attr.get("JV"),
                }
        return out

    def _flood_query(self, url: str, lat: float, lng: float) -> dict:
        data = self._get_json(url, {
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "FLD_ZONE,ZONE_SUBTY,SFHA_TF",
            "returnGeometry": "false",
            "f": "json",
        })
        zones, sfha = [], False
        for feat in data.get("features", []):
            attr = feat.get("attributes", {})
            zone = (attr.get("FLD_ZONE") or "").strip().upper()
            if zone:
                zones.append(zone)
            if str(attr.get("SFHA_TF", "")).strip().upper() in ("T", "TRUE", "Y"):
                sfha = True
        return {"zones": zones, "sfha": sfha}

    def flood_zone(self, lat: float, lng: float) -> dict:
        if not self.fema_primary_dead:
            try:
                res = self._flood_query(config.FEMA_PRIMARY_URL, lat, lng)
                res["source"] = "fema_nfhl"
                return res
            except GisLookupError:
                self.fema_primary_dead = True
        res = self._flood_query(config.fema_fallback_url(), lat, lng)
        res["source"] = "esri_nfhl_mirror"
        return res

    def wetland(self, lat: float, lng: float) -> dict:
        data = self._get_json(config.NWI_URL, {
            "geometry": f"{lng},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "WETLAND_TYPE,ATTRIBUTE",
            "returnGeometry": "false",
            "f": "json",
        })
        types = []
        for feat in data.get("features", []):
            attr = feat.get("attributes", {})
            t = (attr.get("WETLAND_TYPE") or "").strip()
            if t:
                types.append(t)
        return {"intersects": bool(types), "types": types}

    def _elevation(self, lat: float, lng: float) -> float:
        data = self._get_json(config.EPQS_URL, {
            "x": lng, "y": lat, "units": "Meters", "wkid": "4326",
            "includeDate": "false",
        })
        try:
            value = float(data.get("value"))
        except (TypeError, ValueError):
            raise GisLookupError(f"EPQS non-numeric value: {data!r}")
        if value <= -10000:
            raise GisLookupError(f"EPQS missing value: {value}")
        return value

    def slope_pct(self, lat: float, lng: float) -> float:
        dlat = 15.0 / 111320.0
        dlng = 15.0 / (111320.0 * math.cos(math.radians(lat)))
        pts = [(lat + dlat, lng), (lat - dlat, lng),
               (lat, lng + dlng), (lat, lng - dlng), (lat, lng)]
        # EPQS takes ~15s per call even concurrently; fetch all 5 at once.
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            vals = list(ex.map(lambda p: self._elevation(*p), pts))
        e_n, e_s, e_e, e_w, _c = vals
        slope = math.sqrt(((e_e - e_w) / 30.0) ** 2
                          + ((e_n - e_s) / 30.0) ** 2) * 100.0
        return slope


# --- parcel evaluation -------------------------------------------------

@dataclass
class ParcelVerdict:
    status: str  # PASS | REJECTED | UNVERIFIED
    reasons: List[str] = field(default_factory=list)
    unverified: List[str] = field(default_factory=list)
    lat: Optional[float] = None
    lng: Optional[float] = None
    fld_zone: Optional[str] = None
    wetland_type: Optional[str] = None
    slope_pct: Optional[float] = None
    acres: Optional[float] = None
    flood_source: Optional[str] = None
    phy_addr: Optional[str] = None
    errors: List[str] = field(default_factory=list)


def evaluate_parcel(county: str, par: str, client: GisClient,
                    cache: Optional[GisCache], box: BuyBox) -> ParcelVerdict:
    county_key = (county or "").strip().lower()
    par = normalize_parcel_id(par)
    verdict = ParcelVerdict(status="PASS")

    def cached(kind):
        return cache.get(county_key, par, kind) if cache else None

    def store(kind, payload):
        if cache:
            cache.put(county_key, par, kind, payload)

    # Step 0: parcel centroid
    info = cached("parcel")
    if info is None:
        try:
            info = client.lookup_parcels(county, [par]).get(par)
            if info is None or info.get("lat") is None:
                raise GisLookupError(f"parcel {par} not found")
            store("parcel", info)
        except GisLookupError as e:
            verdict.unverified.append("parcel")
            verdict.errors.append(f"parcel: {e}")
            verdict.status = "UNVERIFIED"
            return verdict
    verdict.lat = info["lat"]
    verdict.lng = info["lng"]
    verdict.phy_addr = info.get("phy_addr")
    sqft = info.get("lnd_sqft")
    try:
        verdict.acres = float(sqft) / 43560.0 if sqft is not None else None
    except (TypeError, ValueError):
        verdict.acres = None
    lat, lng = info["lat"], info["lng"]

    # Step 1: FEMA flood + NWI wetland (both always attempted)
    flood = cached("flood")
    if flood is None:
        try:
            flood = client.flood_zone(lat, lng)
            store("flood", flood)
        except GisLookupError as e:
            flood = None
            verdict.errors.append(f"flood: {e}")
    if flood is None:
        verdict.unverified.append("flood")
    else:
        verdict.fld_zone = ",".join(flood.get("zones") or []) or None
        verdict.flood_source = flood.get("source")
        zones = set(flood.get("zones") or [])
        if zones & FLOOD_VETO_ZONES or flood.get("sfha"):
            verdict.reasons.append("flood")

    wet = cached("wetland")
    if wet is None:
        try:
            wet = client.wetland(lat, lng)
            store("wetland", wet)
        except GisLookupError as e:
            wet = None
            verdict.errors.append(f"wetland: {e}")
    if wet is None:
        verdict.unverified.append("wetland")
    else:
        verdict.wetland_type = ",".join(wet.get("types") or []) or None
        if wet.get("intersects"):
            verdict.reasons.append("wetland")

    if verdict.reasons:
        verdict.status = "REJECTED"
        return verdict  # Step 2 (EPQS) is not called on a veto.

    # Step 2: slope via EPQS
    slope = cached("slope")
    if slope is None:
        try:
            slope = {"slope_pct": client.slope_pct(lat, lng)}
            store("slope", slope)
        except GisLookupError as e:
            slope = None
            verdict.errors.append(f"slope: {e}")
    if slope is None:
        verdict.unverified.append("slope")
    else:
        verdict.slope_pct = slope["slope_pct"]
        if verdict.slope_pct > box.max_slope_pct:
            verdict.reasons.append("slope")
            verdict.status = "REJECTED"
            return verdict

    if verdict.unverified:
        verdict.status = "UNVERIFIED"
    return verdict


# --- owner dedup ---------------------------------------------------------

def _norm_addr(row: dict) -> str:
    parts = [row.get(k, "") for k in ("addr1", "addr2", "city", "state")]
    zip5 = re.sub(r"\D", "", str(row.get("zip", "")))[:5]
    text = " ".join(parts) + " " + zip5
    text = unicodedata.normalize("NFKD", text).upper()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_owner(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "").upper()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"[\s+&]+$", "", text)
    return re.sub(r"\s+", " ", text).strip()


def dedupe_owners(rows: List[dict]) -> List[dict]:
    """Group same owner at the same mailing address into one row."""
    clusters: List[dict] = []  # {addr, names:[rep], rows:[...]}

    for row in rows:
        addr = _norm_addr(row)
        owner = _norm_owner(row.get("owner", ""))
        placed = False
        for cl in clusters:
            if cl["addr"] != addr:
                continue
            if any(difflib.SequenceMatcher(None, owner, rep).ratio() >= 0.85
                   for rep in cl["names"]):
                cl["rows"].append(row)
                placed = True
                break
        if not placed:
            clusters.append({"addr": addr, "names": [owner], "rows": [row]})

    out = []
    for cl in clusters:
        first = dict(cl["rows"][0])
        first["parcel_count"] = len(cl["rows"])
        first["all_parcels"] = ";".join(str(r.get("par", "")) for r in cl["rows"])
        total = 0.0
        for r in cl["rows"]:
            try:
                total += float(str(r.get("just", "0")).replace(",", "") or 0)
            except ValueError:
                pass
        first["total_just_value"] = total
        out.append(first)
    return out


# --- on-market listing buy box -------------------------------------------

_SUN_N_LAKE_RE = re.compile(r"SUN.?N.?LAKE", re.IGNORECASE)


def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


def _num(v):
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def check_listing_buy_box(listing: dict, box: BuyBox):
    """Returns (status, reasons, unverified) for an on-market listing."""
    reasons: List[str] = []
    unverified: List[str] = []

    acres = _num(listing.get("acres"))
    if acres is None:
        unverified.append("lot_size")
    elif not (box.acres_min <= acres <= box.acres_max):
        reasons.append("lot_size")

    hoa = listing.get("hoa_annual")
    if _blank(hoa):
        unverified.append("hoa")
    else:
        hoa_v = _num(hoa)
        if hoa_v is None:
            unverified.append("hoa")
        elif hoa_v > box.max_hoa_annual:
            reasons.append("hoa")

    sid_text = " ".join(str(listing.get(k, ""))
                        for k in ("address", "city_state_zip", "subdivision",
                                  "listing_notes"))
    sid_mandatory = str(listing.get("sid_cdd_mandatory", "")).strip().upper()
    sun_n_lake = bool(_SUN_N_LAKE_RE.search(sid_text))
    if sid_mandatory == "Y" or sun_n_lake:
        sid_price = _num(listing.get("sid_cdd_annual"))
        if sid_price is None:
            reasons.append("sid_unpriced")
            if sun_n_lake:
                reasons.append(SUN_N_LAKE_SID_NOTE)
    elif _blank(sid_mandatory) and not sun_n_lake:
        unverified.append("sid")

    tap = listing.get("tap_septic_cost")
    if _blank(tap):
        unverified.append("tap_septic")
    else:
        tap_v = _num(tap)
        if tap_v is None:
            unverified.append("tap_septic")
        elif tap_v > box.max_tap_septic:
            reasons.append("tap_septic")

    for key, bad_val, code in (
            ("paved_road", "N", "paved_road"),
            ("power_at_street", "N", "power"),
            ("land_bank_on_block", "Y", "land_bank")):
        v = str(listing.get(key, "")).strip().upper()
        if not v:
            unverified.append(key)
        elif v == bad_val:
            reasons.append(code)

    mhv = listing.get("median_home_value_half_mile")
    if _blank(mhv):
        unverified.append("median_home_value")
    else:
        mhv_v = _num(mhv)
        if mhv_v is None:
            unverified.append("median_home_value")
        elif mhv_v < box.min_median_home_value:
            reasons.append("median_home_value")

    asking = _num(listing.get("asking_price"))
    fmv = _num(listing.get("lot_fmv"))
    if asking is None:
        unverified.append("asking_price")
    if fmv is None:
        unverified.append("lot_fmv")
    if asking is not None and fmv is not None:
        offer = compute_offer(fmv, asking, box)
        if not offer.ok:
            reasons.extend(offer.reasons)

    if reasons:
        return "REJECTED", reasons, unverified
    if unverified:
        return "UNVERIFIED", reasons, unverified
    return "PASS", reasons, unverified


# --- Highlands pre-mail filter -------------------------------------------

MAIL_COLS = ["par", "nbr", "sid", "owner", "addr1", "addr2", "city",
             "state", "zip", "just", "bought", "paid", "yrs", "score"]
_CLEAN_EXTRA = ["parcel_count", "all_parcels", "total_just_value", "lat",
                "lng", "acres", "fld_zone", "slope_pct", "situs_address"]
_AUDIT_EXTRA = ["status", "reasons", "unverified", "lat", "lng", "acres",
                "fld_zone", "wetland_type", "slope_pct", "flood_source",
                "situs_address"]


def _resolvable_from_cache(county: str, par: str, cache, box) -> bool:
    """True when the parcel's verdict needs no network: cached parcel info
    decides it via lot-size, or cached flood+wetland either veto or clear it
    with slope also cached."""
    if cache is None:
        return False
    info = cache.get(county, par, "parcel")
    if info is None:
        return False
    sqft = info.get("lnd_sqft")
    try:
        acres = float(sqft) / 43560.0 if sqft is not None else None
    except (TypeError, ValueError):
        acres = None
    if acres is None or not (box.acres_min <= acres <= box.acres_max):
        return True
    flood = cache.get(county, par, "flood")
    wet = cache.get(county, par, "wetland")
    if flood is None or wet is None:
        return False
    if (set(flood.get("zones") or []) & FLOOD_VETO_ZONES
            or flood.get("sfha") or wet.get("intersects")):
        return True
    return cache.get(county, par, "slope") is not None


def run_highlands_filter(input_csv=None, limit=None, client=None,
                         cache=None, time_budget_s=None,
                         now=time.monotonic) -> dict:
    input_path = Path(input_csv) if input_csv else (
        config.SEED_DIR / "highlands_mail_pilot_nonsid_400.csv")
    box = config.get_buy_box("highlands")
    client = client or GisClient()
    if cache is None:
        cache = GisCache(config.gis_cache_db_path())
    out_dir = config.output_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    county = "highlands"
    deadline = now() + time_budget_s if time_budget_s else None

    counts = {"scanned": 0, "passed": 0, "rejected_flood": 0,
              "rejected_wetland": 0, "rejected_slope": 0,
              "rejected_other": 0, "unverified": 0, "deduped_owners": 0,
              "time_budget_hit": False}

    with open(input_path, newline="", encoding="utf-8",
              errors="replace") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        input_cols = reader.fieldnames or MAIL_COLS
    if limit:
        rows = rows[: int(limit)]

    # Batch pre-fetch parcel centroids for non-SID pars missing from the
    # cache (~50 per request). Failed batches fall back to the per-parcel
    # path inside evaluate_parcel.
    pending, seen = [], set()
    for row in rows:
        if str(row.get("sid", "")).strip().upper() == "Y":
            continue
        par = normalize_parcel_id(row.get("par", ""))
        if not par or par in seen:
            continue
        seen.add(par)
        if cache is None or cache.get(county, par, "parcel") is None:
            pending.append(par)
    for i in range(0, len(pending), 50):
        if deadline is not None and now() > deadline:
            counts["time_budget_hit"] = True
            break
        try:
            fetched = client.lookup_parcels(county, pending[i:i + 50])
            for par, info in fetched.items():
                if info.get("lat") is not None and cache is not None:
                    cache.put(county, par, "parcel", info)
        except GisLookupError:
            pass

    audit_rows = []
    pass_rows = []
    for row in rows:
        counts["scanned"] += 1
        par = normalize_parcel_id(row.get("par", ""))
        verdict = None
        if str(row.get("sid", "")).strip().upper() == "Y":
            verdict = ParcelVerdict(status="REJECTED", reasons=["sid"])
        elif deadline is not None and now() > deadline \
                and not _resolvable_from_cache(county, par, cache, box):
            info = cache.get(county, par, "parcel") if cache else None
            verdict = ParcelVerdict(
                status="UNVERIFIED", unverified=["time_budget"],
                lat=(info or {}).get("lat"), lng=(info or {}).get("lng"))
            counts["time_budget_hit"] = True
        else:
            info = cache.get(county, par, "parcel") if cache else None
            if info is not None:
                # lot-size check first: no FEMA/NWI/EPQS calls when the
                # acreage already disqualifies the parcel.
                sqft = info.get("lnd_sqft")
                try:
                    acres = float(sqft) / 43560.0 if sqft is not None else None
                except (TypeError, ValueError):
                    acres = None
                if acres is None:
                    verdict = ParcelVerdict(
                        status="UNVERIFIED", unverified=["lot_size"],
                        lat=info.get("lat"), lng=info.get("lng"),
                        phy_addr=info.get("phy_addr"))
                elif not (box.acres_min <= acres <= box.acres_max):
                    verdict = ParcelVerdict(
                        status="REJECTED", reasons=["lot_size"],
                        lat=info.get("lat"), lng=info.get("lng"),
                        acres=acres, phy_addr=info.get("phy_addr"))
            if verdict is None:
                verdict = evaluate_parcel(county, par, client, cache, box)
        status, reasons, unver = (verdict.status, list(verdict.reasons),
                                  list(verdict.unverified))
        if status == "PASS":
            counts["passed"] += 1
            pass_rows.append((row, verdict))
        elif status == "UNVERIFIED":
            counts["unverified"] += 1
        else:
            if "flood" in reasons:
                counts["rejected_flood"] += 1
            elif "wetland" in reasons:
                counts["rejected_wetland"] += 1
            elif "slope" in reasons:
                counts["rejected_slope"] += 1
            else:
                counts["rejected_other"] += 1
        audit = dict(row)
        audit.update({
            "status": status,
            "reasons": ";".join(reasons),
            "unverified": ";".join(unver)
            + ((" | " + "; ".join(verdict.errors)) if verdict.errors else ""),
            "lat": verdict.lat if verdict.lat is not None else "",
            "lng": verdict.lng if verdict.lng is not None else "",
            "acres": verdict.acres if verdict.acres is not None else "",
            "fld_zone": verdict.fld_zone or "",
            "wetland_type": verdict.wetland_type or "",
            "slope_pct": verdict.slope_pct
            if verdict.slope_pct is not None else "",
            "flood_source": verdict.flood_source or "",
            "situs_address": verdict.phy_addr or "",
        })
        audit_rows.append(audit)

    deduped = dedupe_owners([r for r, _ in pass_rows])
    counts["deduped_owners"] = len(deduped)
    by_par = {normalize_parcel_id(v_row.get("par", "")): v
              for v_row, v in pass_rows}

    clean_path = out_dir / "highlands_pilot_nonsid_clean.csv"
    with open(clean_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(input_cols) + _CLEAN_EXTRA,
                           extrasaction="ignore")
        w.writeheader()
        for d in deduped:
            v = by_par.get(normalize_parcel_id(d.get("par", "")))
            d = dict(d)
            if v:
                d.update({"lat": v.lat, "lng": v.lng, "acres": v.acres,
                          "fld_zone": v.fld_zone, "slope_pct": v.slope_pct,
                          "situs_address": v.phy_addr or ""})
            w.writerow(d)

    audit_path = out_dir / "highlands_pilot_nonsid_filter_audit.csv"
    with open(audit_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(input_cols) + _AUDIT_EXTRA,
                           extrasaction="ignore")
        w.writeheader()
        w.writerows(audit_rows)

    counts["clean_csv"] = str(clean_path)
    counts["audit_csv"] = str(audit_path)
    return counts
